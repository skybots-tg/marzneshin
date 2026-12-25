"""The lock of a scheduled task must not outlive the process that took it.

25.12.2026: the server was rebooted in the middle of ``record_user_usages``,
the lock file stayed in the container's /tmp, and every tick for the next 13
hours returned without a word.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import textwrap

import pytest

from app.core import single_instance as m

needs_flock = pytest.mark.skipif(m.fcntl is None, reason="no flock here")


@pytest.fixture
def lock_dir(tmp_path, monkeypatch):
    path = tmp_path / "locks"
    monkeypatch.setattr(m, "LOCK_DIR", str(path))
    return path


def _task(calls):
    @m.single_instance
    async def job():
        calls.append(1)
        return "done"

    return job


def test_runs_every_time_and_returns_the_result(lock_dir):
    calls = []
    job = _task(calls)
    assert [asyncio.run(job()) for _ in range(3)] == ["done"] * 3
    assert len(calls) == 3


def test_file_left_by_a_killed_process_does_not_block(lock_dir):
    lock_dir.mkdir()
    (lock_dir / "job.lock").touch()
    calls = []
    asyncio.run(_task(calls)())
    assert calls == [1]


def test_failed_task_releases_the_lock(lock_dir):
    @m.single_instance
    async def job():
        raise RuntimeError("boom")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            asyncio.run(job())


def test_without_a_place_for_locks_the_task_still_runs(lock_dir, monkeypatch, caplog):
    def refuse(path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(m, "_acquire", refuse)
    calls = []
    with caplog.at_level(logging.WARNING, logger=m.logger.name):
        asyncio.run(_task(calls)())
    assert calls == [1]
    assert "running without it" in caplog.text


HOLDER = textwrap.dedent("""
    import sys, time
    from app.core import single_instance as m
    assert m._acquire(sys.argv[1]) is not None
    print("held", flush=True)
    time.sleep(60)
""")


@needs_flock
def test_live_process_blocks_and_a_killed_one_does_not(lock_dir, monkeypatch, caplog):
    path = str(lock_dir / "job.lock")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, path], stdout=subprocess.PIPE,
        text=True, cwd=root, env={**os.environ, "PYTHONPATH": root},
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        clock = {"now": 1000.0}
        monkeypatch.setattr(m.time, "monotonic", lambda: clock["now"])
        calls = []
        job = _task(calls)

        async def ticks(n, step=60):
            for _ in range(n):
                await job()
                clock["now"] += step

        with caplog.at_level(logging.WARNING, logger=m.logger.name):
            asyncio.run(ticks(5))
            assert calls == [] and caplog.text == ""  # a neighbour's turn
            asyncio.run(ticks(20))
        assert calls == []
        assert caplog.text.count("another process holds") == 1
    finally:
        holder.kill()  # SIGKILL: no cleanup of any kind, as in a power cut
        holder.wait()

    assert os.path.exists(path)
    asyncio.run(job())
    assert calls == [1]


def test_every_scheduled_task_uses_this_lock():
    from app.core import scheduler

    assert scheduler.single_instance is m.single_instance
