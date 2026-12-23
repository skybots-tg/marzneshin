"""When a node dropping off the panel is worth a message, and how many times.

Five nodes that had been dead for weeks sent forty "СРОЧНО" a day between them,
and every ten-second marznode restart sent one more.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.marznode import downtime
from app.services import node_archive
from app.tasks import node_health_monitor as m

MIN, HOUR, DAY = 60, 3600, 86400


class _Registry:
    def __init__(self):
        self.ids: set[int] = set()

    def list_ids(self):
        return list(self.ids)

    def get(self, node_id):
        return None


class Fleet:
    """A clock, a registry and everything the alarm said."""

    def __init__(self, path):
        self.now = 1_800_000_000.0
        self.booted = self.now
        self.said: list[tuple] = []
        self.path = path
        self.registry = _Registry()
        self.delivers = True
        self.archived: set[int] = set()
        self.visible: set[int] = {10, 14, 15, 49}
        self.traffic_at: dict[int, float] = {}
        self.db_down = False

    def run(self, seconds, step=120):
        async def turns():
            end = self.now + seconds
            while self.now < end:
                self.now += step
                await m.check_node_health()

        asyncio.run(turns())
        return self.said

    def restart(self):
        downtime._contacts.clear()
        self.booted = self.now

    def down(self, *ids, error="connection refused"):
        for n in ids:
            downtime.note(n, False, error)

    def up(self, *ids):
        for n in ids:
            downtime.note(n, True)


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    f = Fleet(tmp_path / "node_health.notified.json")
    f.registry.ids = {10, 14, 15, 49}
    monkeypatch.setattr(downtime, "_contacts", {})
    monkeypatch.setattr(downtime.time, "time", lambda: f.now)
    monkeypatch.setattr(m, "NOTIFIED_PATH", str(f.path))
    monkeypatch.setattr(m, "node_registry", f.registry)
    monkeypatch.setattr(m, "_warming_up", lambda: f.now - f.booted < m.WARMUP)

    def teller(kind):
        async def tell(nodes):
            if f.delivers:
                f.said.append((kind, sorted(nodes)))
            return f.delivers
        return tell

    def db(answer):
        def ask(*args):
            if f.db_down:
                raise RuntimeError("database is away")
            return answer(*args)
        return ask

    monkeypatch.setattr(m, "_archive_looked_at", float("-inf"))
    monkeypatch.setattr(m.time, "monotonic", lambda: f.now)
    monkeypatch.setattr(m, "_visible_hosts", db(lambda: set(f.visible)))
    monkeypatch.setattr(m, "node_archive", SimpleNamespace(
        ARCHIVE_AFTER=node_archive.ARCHIVE_AFTER,
        archived_ids=db(lambda: set(f.archived)),
        last_seen_alive=db(lambda ids: {n: f.traffic_at.get(n, 0.0) for n in ids}),
        archive=db(lambda ids: f.archived.update(ids)),
        restore=db(lambda ids: f.archived.difference_update(ids)),
    ))

    for kind in ("down", "back", "still_down", "archived", "restored"):
        monkeypatch.setattr(m, f"notify_{kind}", teller(kind))
    return f


@pytest.fixture
def settled(fleet):
    """The alarm has been running for a while and everything was up."""
    fleet.up(*fleet.registry.ids)
    fleet.run(20 * MIN)
    assert fleet.said == []
    return fleet


def test_a_restart_of_marznode_is_not_news(settled):
    settled.down(14)
    settled.run(5 * MIN)
    settled.up(14)
    assert settled.run(2 * HOUR) == []


def test_an_outage_is_told_once_and_closed_once(settled):
    settled.down(49)
    settled.run(3 * HOUR)
    settled.up(49)
    settled.run(3 * HOUR)
    assert settled.said == [("down", [49]), ("back", [49])]


def test_nodes_that_go_together_share_a_message(settled):
    settled.down(10, 14, 49)
    assert settled.run(HOUR) == [("down", [10, 14, 49])]


def test_a_flapping_link_is_one_episode(settled):
    for _ in range(8):
        settled.down(14)
        settled.run(20 * MIN)
        settled.up(14)
        settled.run(10 * MIN)
    settled.run(HOUR)
    assert settled.said == [("down", [14]), ("back", [14])]


def test_a_dead_node_is_mentioned_after_a_day_and_then_weekly(settled):
    settled.down(10)
    settled.run(16 * DAY, step=2 * HOUR)
    assert settled.said == [("down", [10])] + [("still_down", [10])] * 3


def test_reminders_come_as_one_message(settled):
    settled.down(10)
    settled.run(5 * HOUR)
    settled.down(15)
    settled.run(3 * DAY, step=2 * HOUR)
    assert settled.said == [("down", [10]), ("down", [15]), ("still_down", [10, 15])]


def test_nodes_dead_before_the_alarm_existed_are_not_news(fleet):
    fleet.down(10, 15)
    fleet.up(14, 49)
    assert fleet.run(6 * DAY, step=2 * HOUR) == []
    assert set(json.loads(fleet.path.read_text())["open"]) == {"10", "15"}
    fleet.run(2 * DAY, step=2 * HOUR)
    assert fleet.said == [("still_down", [10, 15])]


def test_a_panel_restart_in_the_middle_repeats_nothing(settled):
    settled.down(49)
    settled.run(HOUR)
    settled.restart()
    settled.registry.ids = set()   # the registry fills up after the scheduler starts
    settled.run(4 * MIN)
    settled.registry.ids = {10, 14, 15, 49}
    settled.down(49)
    settled.up(10, 14, 15)
    settled.run(3 * HOUR)
    assert settled.said == [("down", [49])]


def test_a_node_switched_off_in_the_panel_is_dropped_quietly(settled):
    settled.down(49)
    settled.run(HOUR)
    settled.registry.ids = {10, 14, 15}
    settled.run(HOUR)
    settled.registry.ids.add(49)   # switched on again: its old outage is over
    settled.up(49)
    assert settled.run(HOUR) == [("down", [49])]


def test_a_message_telegram_did_not_take_is_sent_again(settled):
    settled.delivers = False
    settled.down(49)
    settled.run(30 * MIN)
    settled.delivers = True
    assert settled.run(HOUR) == [("down", [49])]


def test_a_disk_that_takes_nothing_does_not_make_it_repeat(settled, monkeypatch):
    def full(*_):
        raise OSError("No space left on device")

    monkeypatch.setattr(m.alert_memory, "_unsaved", {})
    monkeypatch.setattr(m.alert_memory.os, "replace", full)
    settled.down(49)
    assert settled.run(3 * HOUR) == [("down", [49])]


def test_the_message_is_escaped_and_says_whether_clients_see_it(monkeypatch):
    sent = []

    async def take(text):
        sent.append(text)
        return True

    monkeypatch.setattr(m, "_send", take)
    monkeypatch.setattr(m, "_visible", lambda ids: {14})
    monkeypatch.setattr(m, "node_registry", _Registry())
    asyncio.run(m.notify_down({14: (720.0, "SSL error: <eof>"), 10: (90000.0, None)}))
    asyncio.run(m.notify_back({14: 7500.0, 10: None}))
    asyncio.run(m.notify_still_down({10: None, 14: 100000.0}))
    down, back, still = sent
    assert down.startswith("🚨") and "&lt;eof&gt;" in down and "12 мин" in down
    assert "хосты видны клиентам" in down and "клиентов не касается" in down
    assert "не было 2 ч 5 мин" in back
    assert "давно" in still and "1 д 3 ч" in still


def test_status_writes_feed_the_clock(monkeypatch):
    """The one hook everything above depends on."""
    from app.marznode import database
    from app.models.node import NodeStatus

    monkeypatch.setattr(downtime, "_contacts", {})
    monkeypatch.setattr(database, "_acquire_node_db", lambda: False)
    node = database.MarzNodeDB()
    node.id = 14
    node.set_status(NodeStatus.unhealthy, "connection refused")
    first = downtime.contact(14)
    node.set_status(NodeStatus.unhealthy, "timeout")
    assert downtime.is_down(14)
    assert downtime.contact(14).since == first.since
    assert downtime.contact(14).error == "timeout"
    node.set_status(NodeStatus.healthy)
    assert not downtime.is_down(14)


def test_a_node_gone_for_two_weeks_is_put_away_once_and_never_mentioned(settled):
    settled.visible = {14, 15, 49}
    settled.down(10)
    settled.run(13 * DAY, step=2 * HOUR)
    assert settled.archived == set()
    settled.run(60 * DAY, step=2 * HOUR)
    assert settled.archived == {10}
    assert settled.said == [("down", [10])] + [("still_down", [10])] * 2 + [("archived", [10])]


def test_nodes_long_dead_go_to_the_archive_in_the_first_review(fleet):
    fleet.visible = {14, 49}
    fleet.traffic_at = {10: fleet.now - 60 * DAY, 15: fleet.now - 3 * DAY}
    fleet.down(10, 15)
    fleet.up(14, 49)
    fleet.run(HOUR)
    assert fleet.archived == {10}
    assert fleet.said == [("archived", [10])]
    fleet.run(12 * DAY, step=2 * HOUR)          # the other one had traffic lately
    assert fleet.archived == {10, 15}


def test_a_node_subscribers_can_see_is_never_put_away(settled):
    settled.down(10)
    settled.run(40 * DAY, step=2 * HOUR)
    assert settled.archived == set()


def test_an_archived_node_that_answers_comes_back_by_itself(settled):
    settled.visible = set()
    settled.down(10)
    settled.run(15 * DAY, step=2 * HOUR)
    settled.said.clear()
    settled.up(10)
    settled.run(20 * MIN)
    assert settled.archived == {10}, "one answer is not a recovery yet"
    settled.run(20 * MIN)
    assert settled.archived == set()
    settled.down(10)                       # and it is watched again from here on
    settled.run(HOUR)
    assert settled.said == [("restored", [10]), ("down", [10])]


def test_a_visible_host_takes_a_dead_node_out_of_the_archive(settled):
    settled.visible = set()
    settled.down(10)
    settled.run(15 * DAY, step=2 * HOUR)
    settled.said.clear()
    settled.visible = {10}
    settled.run(2 * HOUR)
    assert settled.archived == set()
    assert settled.said == [("still_down", [10])]


def test_the_archive_survives_a_panel_restart(settled):
    settled.visible = set()
    settled.down(10)
    settled.run(15 * DAY, step=2 * HOUR)
    settled.said.clear()
    settled.restart()
    settled.up(14, 15, 49)
    settled.down(10)
    assert settled.run(3 * DAY, step=2 * HOUR) == []
    assert settled.archived == {10}


def test_without_the_database_nothing_is_put_away_or_reported(settled):
    settled.visible = set()
    settled.archived = {15}
    settled.db_down = True
    settled.down(10, 15)
    assert settled.run(20 * DAY, step=2 * HOUR) == []
    settled.db_down = False
    settled.run(10 * MIN)
    assert settled.said[0] == ("down", [10])
    assert settled.archived >= {15}
