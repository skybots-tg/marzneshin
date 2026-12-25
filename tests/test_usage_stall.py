"""#UsageStalled: one message when counting stops, one when it is back.

25.12.2026 nothing was recorded for 13 hours; the channel got thirty messages
about silent nodes and not one about the recording.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from app import marznode
from app.tasks import node_traffic_collapse as collapse
from app.tasks import node_traffic_monitor as silence
from app.tasks import record_usages
from app.tasks import usage_stall_monitor as m

MIN, HOUR = 60, 3600


class Panel:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.said: list[tuple] = []
        self.delivers = True

    def boot(self):
        m._started = self.now
        m._recorded_at = m._steady_since = m._last_error = None

    def run(self, seconds, recording, step=60):
        async def turns():
            end = self.now + seconds
            while self.now < end:
                self.now += step
                if recording:
                    m.note_recorded()
                await m.check_usage_recording()

        asyncio.run(turns())
        return self.said


@pytest.fixture
def panel(tmp_path, monkeypatch):
    p = Panel()
    clock = SimpleNamespace(monotonic=lambda: p.now, time=lambda: p.now)
    monkeypatch.setattr(m, "time", clock)
    monkeypatch.setattr(m, "NOTIFIED_PATH", str(tmp_path / "usage_stall.json"))
    for name in ("_started", "_recorded_at", "_steady_since", "_last_error"):
        monkeypatch.setattr(m, name, None)

    async def stalled(seconds, error, reminder=False):
        if p.delivers:
            p.said.append(("remind" if reminder else "stalled", round(seconds / MIN), error))
        return p.delivers

    async def back(seconds):
        p.said.append(("back", round(seconds / MIN)))
        return True

    monkeypatch.setattr(m, "notify_stalled", stalled)
    monkeypatch.setattr(m, "notify_back", back)
    p.boot()
    return p


def test_healthy_recording_says_nothing(panel):
    assert panel.run(6 * HOUR, recording=True) == []
    assert not m.recording_stalled() and not m.history_disturbed()


def test_a_short_pause_says_nothing(panel):
    panel.run(HOUR, recording=True)
    panel.run(4 * MIN, recording=False)
    assert panel.run(HOUR, recording=True) == []


def test_stall_is_told_once_reminded_and_closed(panel):
    panel.run(HOUR, recording=True)
    assert panel.run(2 * HOUR, recording=False) == [("stalled", 5, None)]
    panel.run(2 * HOUR, recording=False)
    assert [s[0] for s in panel.said] == ["stalled", "remind"]
    assert m.recording_stalled() and m.history_disturbed()

    panel.run(HOUR, recording=True)
    assert [s[0] for s in panel.said] == ["stalled", "remind", "back"]
    assert panel.said[-1][1] == pytest.approx(4 * 60, abs=2)
    # Recording is fine, the last hours in the database are not.
    assert not m.recording_stalled() and m.history_disturbed()
    panel.run(3 * HOUR, recording=True)
    assert not m.history_disturbed()


def test_never_started_after_a_reboot_is_a_stall(panel):
    """The way it was on 25.12: not one good tick since the start."""
    assert panel.run(10 * MIN, recording=False) == [("stalled", 5, None)]


def test_panel_restart_keeps_the_episode(panel):
    panel.run(HOUR, recording=False)
    panel.boot()
    panel.run(HOUR, recording=False)
    assert [s[0] for s in panel.said] == ["stalled"]
    panel.boot()
    panel.run(10 * MIN, recording=True)
    assert [s[0] for s in panel.said] == ["stalled", "back"]
    assert panel.said[-1][1] == pytest.approx(2 * 60, abs=2)


def test_undelivered_message_is_tried_again(panel):
    panel.delivers = False
    panel.run(10 * MIN, recording=False)
    panel.delivers = True
    panel.run(5 * MIN, recording=False)
    assert len(panel.said) == 1


def test_message_texts_name_the_cause(monkeypatch):
    sent = []

    async def send(text):
        sent.append(text)
        return True

    monkeypatch.setattr(m, "_send", send)
    asyncio.run(m.notify_stalled(13 * HOUR + 5 * MIN, "OperationalError: <gone>"))
    asyncio.run(m.notify_stalled(400, None, reminder=True))
    asyncio.run(m.notify_back(13 * HOUR))
    assert "13 ч 5 мин" in sent[0] and "&lt;gone&gt;" in sent[0]
    assert "не выполняется" in sent[1]
    assert "снова пишется" in sent[2]


# --- the per-node alarms while nothing is being read -----------------------

def test_silence_alarm_leaves_a_stall_alone(panel, monkeypatch):
    said = []

    async def say(node_id, **_):
        said.append(node_id)

    monkeypatch.setattr(silence, "time", SimpleNamespace(monotonic=lambda: panel.now))
    monkeypatch.setattr(silence, "_context", lambda: ({50: 6e9}, {50}))
    monkeypatch.setattr(silence, "node_registry", SimpleNamespace(
        list_ids=lambda: [50], get=lambda _id: None))
    monkeypatch.setattr(silence, "registered_node_name", lambda _id: "node")
    monkeypatch.setattr(silence, "notify_node_traffic_silence", say)
    for name in ("_last_traffic_ts", "_last_alert_ts", "_silent_since", "_back_since"):
        monkeypatch.setattr(silence, name, {})

    def run(minutes, recording):
        for _ in range(minutes // 2):
            panel.now += 2 * MIN
            if recording:
                m.note_recorded()
            asyncio.run(silence.check_node_traffic_silence())

    run(10, recording=True)
    said.clear()
    silence._last_traffic_ts[50] = panel.now
    run(120, recording=False)
    assert said == []
    # The recording is back and this node still brings nothing: now it is news.
    run(20, recording=True)
    assert said == [50]


def test_collapse_alarm_waits_for_whole_hours(panel, monkeypatch):
    asked = []
    monkeypatch.setattr(collapse, "traffic_vs_baseline",
                        lambda **_: asked.append(1) or {})
    monkeypatch.setattr(collapse, "_streak", {5: 1})
    panel.run(10 * MIN, recording=False)
    asyncio.run(collapse.check_node_traffic_collapse())
    assert asked == [] and collapse._streak == {}


# --- what counts as a tick that got through --------------------------------

class _Node:
    usage_coefficient = 1

    def __init__(self, fails=False):
        self.fails, self.asked = fails, 0

    async def fetch_users_stats(self):
        self.asked += 1
        if self.fails:
            raise ConnectionError("no route")
        return []


@pytest.fixture
def tick(panel, monkeypatch):
    stored = []
    monkeypatch.setattr(record_usages, "_check_database", lambda: None)
    monkeypatch.setattr(record_usages, "_stats_failed", set())
    monkeypatch.setattr(
        record_usages, "store_usages",
        lambda params, _c: stored.append(params) or record_usages.UsageOutcome())

    def run(**nodes):
        fleet = {int(k[1:]): v for k, v in nodes.items()}
        monkeypatch.setattr(marznode, "nodes", fleet)
        monkeypatch.setattr(marznode, "node_registry", fleet)
        asyncio.run(record_usages.record_user_usages())
        return stored

    return run


def test_one_answering_node_is_enough(tick):
    assert tick(n7=_Node(), n8=_Node(fails=True)) == [{7: [], 8: []}]
    assert m._recorded_at is not None


def test_no_node_answering_is_not_a_recording(tick):
    assert tick(n7=_Node(fails=True), n8=_Node(fails=True)) == []
    assert m._recorded_at is None
    assert "ни одна нода" in m._last_error


def test_counters_stay_on_the_nodes_while_the_database_is_down(tick, monkeypatch):
    def down():
        raise OperationalError("SELECT 1", {}, Exception("gone away"))

    monkeypatch.setattr(record_usages, "_check_database", down)
    node = _Node()
    with pytest.raises(OperationalError):
        tick(n7=node)
    assert node.asked == 0
    assert m._recorded_at is None and "OperationalError" in m._last_error
