"""When #TrafficSilence speaks: one message per outage, none per pause.

On 20-21.12.2026 it sent about a hundred messages a day: small entries go quiet
for 10-16 minutes between two people's connections, and each pause was told as
an outage, every half hour.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.tasks import node_traffic_collapse as collapse
from app.tasks import node_traffic_monitor as m
from app.utils import node_traffic_profile as profile

MB = 1 << 20
MIN = 60


@pytest.fixture
def fleet(monkeypatch):
    clock = {"now": 100_000.0}
    usual = {30: 260 * MB, 41: 90 * MB, 49: 76 * MB, 50: 6000 * MB}
    said = []

    async def silence(node_id, silence_minutes, **_):
        said.append(("silent", node_id, silence_minutes))

    async def back(node_id, address, name, minutes):
        said.append(("back", node_id, minutes))

    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(m, "_context", lambda: (usual, set(usual)))
    monkeypatch.setattr(m, "node_registry", SimpleNamespace(
        list_ids=lambda: list(usual), get=lambda _id: None))
    monkeypatch.setattr(m, "registered_node_name", lambda _id: "node")
    monkeypatch.setattr(m, "notify_node_traffic_silence", silence)
    monkeypatch.setattr(m, "notify_node_traffic_back", back)
    for name in ("_last_traffic_ts", "_last_alert_ts", "_silent_since", "_back_since"):
        monkeypatch.setattr(m, name, {})
    monkeypatch.setattr(collapse, "_alerted", {})
    monkeypatch.setattr(collapse, "_streak", {})

    def run(minutes, busy=(), every=2):
        for _ in range(int(minutes / every)):
            clock["now"] += every * MIN
            for node_id in busy:
                m.record_node_activity(node_id, True)
            asyncio.run(m.check_node_traffic_silence())
        return said

    run(2, busy=usual)
    return run


def test_pauses_on_small_nodes_say_nothing(fleet):
    for _ in range(20):
        fleet(16, busy=[50])
        said = fleet(4, busy=[30, 41, 49, 50])
    assert said == []


def test_a_busy_exit_is_told_in_ten_minutes(fleet):
    said = fleet(12, busy=[30, 41, 49])
    assert said == [("silent", 50, 10)]


def test_a_dead_small_node_is_told_once_then_twice_a_day(fleet):
    others = [30, 41, 50]
    said = fleet(3 * 60, busy=others)
    assert said == []
    said = fleet(60, busy=others)
    assert [s[:2] for s in said] == [("silent", 49)]
    said = fleet(11 * 60, busy=others)
    assert len(said) == 1
    said = fleet(2 * 60, busy=others)
    assert len(said) == 2


def test_a_stray_probe_does_not_close_the_episode(fleet):
    others = [30, 41, 50]
    fleet(5 * 60, busy=others)
    fleet(2, busy=[49, *others])
    said = fleet(60, busy=others)
    assert [s[0] for s in said] == ["silent"]


def test_the_return_is_told_once(fleet):
    others = [30, 41, 50]
    fleet(5 * 60, busy=others)
    said = fleet(60, busy=[49, *others])
    assert [s[0] for s in said] == ["silent", "back"]
    assert abs(said[-1][2] - 5 * 60) <= 4


def test_a_collapse_already_told_is_not_told_as_silence(fleet):
    collapse._alerted[49] = 1.0
    assert fleet(6 * 60, busy=[30, 41, 50]) == []


def test_silence_already_told_is_not_told_as_a_collapse(fleet, monkeypatch):
    fleet(5 * 60, busy=[30, 41, 50])
    told = []

    async def note(node_id, *_):
        told.append(node_id)

    reading = profile.Reading(49, 0.0, 100.0 * MB)
    healthy = profile.Reading(50, 6000.0 * MB, 6000.0 * MB)
    monkeypatch.setattr(collapse, "traffic_vs_baseline",
                        lambda **_: {49: reading, 50: healthy})
    monkeypatch.setattr(collapse, "nodes_with_visible_hosts", lambda: {49, 50})
    monkeypatch.setattr(collapse, "node_registry", m.node_registry)
    monkeypatch.setattr(collapse, "_notify_collapse", note)
    for _ in range(3):
        asyncio.run(collapse.check_node_traffic_collapse())
    assert told == []
    m._forget_episode(49)
    asyncio.run(collapse.check_node_traffic_collapse())
    assert told == [49]


def test_one_day_of_gigabytes_is_not_the_usual(monkeypatch):
    rows = [(14, d, 5 * MB) for d in range(6)] + [(14, 6, 900 * MB)]
    rows += [(23, 0, 700 * MB)]  # six days with no row at all
    monkeypatch.setattr(profile, "_rows", lambda sql, params: rows)
    assert profile.expected_now() == {14: 5 * MB, 23: 0.0}


def test_a_node_the_panel_cannot_reach_is_not_silent(fleet, monkeypatch):
    """No connection, no reading: node_health_monitor tells that one."""
    monkeypatch.setattr(m.downtime, "_contacts", {})
    m.downtime.note(49, False, "connection refused")
    assert fleet(6 * 60, busy=[30, 41, 50]) == []
    m.downtime.note(49, True)
    assert fleet(4, busy=[30, 41, 50]) == []        # the clock starts over
    said = fleet(5 * 60, busy=[30, 41, 50])
    assert [s[0] for s in said] == ["silent"]
