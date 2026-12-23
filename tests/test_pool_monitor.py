"""Pool pressure is told as an episode, not as a reading every fifteen seconds."""

from __future__ import annotations

import asyncio

import pytest

from app.tasks import pool_monitor as m

MIN = 60


@pytest.fixture
def pool(monkeypatch):
    clock = {"now": 1000.0}
    said: list[str] = []

    async def pressure(level, *_):
        said.append({m.WARNING: "warning", m.CRITICAL: "critical"}[level])

    async def calm(seconds, peak):
        said.append(f"calm {peak:.0f}%")

    monkeypatch.setattr(m, "_episode", None)
    monkeypatch.setattr(m.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(m, "notify_pressure", pressure)
    monkeypatch.setattr(m, "notify_calm", calm)

    def run(percent, seconds):
        stats = {"checked_out": percent, "max_connections": 100}
        for _ in range(int(seconds / 15)):
            clock["now"] += 15
            asyncio.run(m._track(percent, stats))
        return said

    return run


def test_a_burst_is_not_news(pool):
    for _ in range(10):
        pool(85, MIN)
        pool(20, MIN)
    assert pool(20, 10 * MIN) == []


def test_a_bad_quarter_of_an_hour_is_two_messages(pool):
    pool(80, 15 * MIN)
    assert pool(20, 10 * MIN) == ["warning", "calm 80%"]


def test_it_speaks_again_when_it_turns_critical(pool):
    pool(80, 5 * MIN)
    pool(97, 5 * MIN)
    pool(80, 5 * MIN)
    assert pool(20, 10 * MIN) == ["warning", "critical", "calm 97%"]


def test_an_exhausted_pool_does_not_wait_two_minutes(pool):
    assert pool(100, MIN) == ["critical"]


def test_a_dip_does_not_split_the_episode(pool):
    for _ in range(5):
        pool(80, 5 * MIN)
        pool(40, 2 * MIN)
    assert pool(40, 10 * MIN) == ["warning", "calm 80%"]


def test_an_hour_of_it_is_reminded(pool):
    assert pool(80, 130 * MIN) == ["warning"] * 3


def test_the_real_message_builds(monkeypatch):
    sent = []

    async def take(text):
        sent.append(text)

    monkeypatch.setattr(m, "_send", take)
    stats = {"checked_out": 95, "max_connections": 130, "checked_in": 5,
             "overflow": 45, "max_overflow": 80, "total_connections": 100}
    asyncio.run(m.notify_pressure(m.WARNING, 73.0, stats, 125))
    asyncio.run(m.notify_calm(600, 91))
    assert "WARNING" in sent[0] and "95/130" in sent[0] and "2 мин" in sent[0]
    assert "10 мин" in sent[1] and "91%" in sent[1]
