"""The front report is written once a day; reading it hourly is not news."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from app.tasks import reality_front_monitor as m


@pytest.fixture
def fronts(tmp_path, monkeypatch):
    sent: list[list[int]] = []
    clock = {"now": 50.0}  # a host that has just booted

    async def take(broken):
        sent.append(sorted(f["node_id"] for f in broken))

    status = tmp_path / "reality_fronts.status"
    monkeypatch.setattr(m, "STATUS_PATH", str(status))
    monkeypatch.setattr(m, "_told", {})
    monkeypatch.setattr(m, "notify_front_broken", take)
    monkeypatch.setattr(m.time, "monotonic", lambda: clock["now"])

    def run(hours, *broken):
        status.write_text(json.dumps({"generated_at": int(time.time()), "fronts": [
            {"node_id": n, "front": f"front{n}", "usable": n not in broken}
            for n in (14, 23, 48)]}))
        for _ in range(hours):
            asyncio.run(m.check_reality_fronts())
            clock["now"] += 3600
        return sent

    return run


def test_a_broken_front_is_told_once_a_day(fronts):
    assert fronts(23, 14) == [[14]]
    assert fronts(3, 14) == [[14], [14]]


def test_a_second_front_does_not_wait_for_the_first(fronts):
    fronts(2, 14)
    assert fronts(5, 14, 23) == [[14], [14, 23]]


def test_a_front_that_broke_again_is_news(fronts):
    fronts(1, 14)
    fronts(1)
    assert fronts(1, 14) == [[14], [14]]
