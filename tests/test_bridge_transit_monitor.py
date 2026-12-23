"""What #BridgeTransit says, and how often.

Moves, give-backs and rollbacks go into one summary a day. An exit no relay can
reach is told at once and once, however many legs run out of paths after it.
Nothing is said twice, not after a panel restart either; what was in the status
before the alarm first ran is history.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from app.tasks import bridge_transit_monitor as m


def event(n, kind="moved", **extra):
    e = {"id": f"{1000 + n}-0-leg{n}", "ts": 1000 + n, "kind": kind,
         "leg": f"178.57.222.142>132.243.204.182:{44443 + n}",
         "src": "47 🇷🇺 IHC RU-1", "tag": "fr-out", "dst": "17 🇫🇷 FR",
         "from": "direct", "to": "185.179.189.226",
         "from_name": "direct", "to_name": "50 🇷🇺 Webhost1.ru RU-2",
         "before": 0.0, "after": 1.0}
    e.update(extra)
    return e


@pytest.fixture
def alarm(tmp_path, monkeypatch):
    sent = {"no_path": [], "digest": [], "stale": []}
    clock = {"now": 1_797_800_000 - 1_797_800_000 % 86400 + 10 * 3600}  # 10:00 UTC

    async def fake_no_path(events):
        sent["no_path"].append([e["id"] for e in events])
        return True

    async def fake_digest(events):
        sent["digest"].append([e["id"] for e in events])
        return True

    async def fake_stale(minutes):
        sent["stale"].append(minutes)

    status = tmp_path / "bridge_transit.status"
    monkeypatch.setattr(m, "STATUS_PATH", str(status))
    monkeypatch.setattr(m, "NOTIFIED_PATH", str(tmp_path / "notified.json"))
    monkeypatch.setattr(m, "notify_no_path", fake_no_path)
    monkeypatch.setattr(m, "notify_digest", fake_digest)
    monkeypatch.setattr(m, "notify_stale", fake_stale)
    monkeypatch.setattr(m, "_last_stale_alert_ts", float("-inf"))
    monkeypatch.setattr(m.time, "time", lambda: clock["now"])

    def tick(events, updated_at=None, hours=0.0):
        clock["now"] += int(hours * 3600)
        for e in events:  # an event happens when it is first seen
            if e["ts"] < 1_000_000:
                e["ts"] = clock["now"]
        status.write_text(json.dumps({"updated_at": updated_at or clock["now"],
                                      "events": events}))
        asyncio.run(m.check_bridge_transit())
        return sent

    tick.clock = clock
    tick.notified = tmp_path / "notified.json"
    return tick


def cut(n, src="47", dst="132.243.204.182"):
    return event(n, kind="no_path", share=0.0, best=0.25, leg=f"{src}>{dst}:44443")


def test_what_was_there_before_the_alarm_is_history(alarm):
    sent = alarm([cut(1), cut(2)])
    assert sent["no_path"] == []
    sent = alarm([cut(1), cut(2), cut(3)])
    assert sent["no_path"] == [[cut(3)["id"]]]


def test_moves_wait_for_the_daily_summary(alarm):
    alarm([])
    a, b = event(1), event(2, kind="returned")
    sent = alarm([a], hours=1)
    sent = alarm([a, b], hours=1)
    assert sent["digest"] == [] and sent["no_path"] == []
    sent = alarm([a, b], hours=3.1)  # 15:06 UTC
    assert sent["digest"] == [[a["id"], b["id"]]]
    sent = alarm([a, b], hours=1)
    assert len(sent["digest"]) == 1
    sent = alarm([a, b], hours=24)  # a day with nothing new says nothing
    assert len(sent["digest"]) == 1


def test_an_exit_cut_leg_by_leg_is_told_once(alarm):
    alarm([])
    first, more = cut(1, src="43"), cut(2, src="25")
    sent = alarm([first])
    sent = alarm([first, more], hours=0.5)
    assert sent["no_path"] == [[first["id"]]]
    other = cut(3, src="25", dst="85.204.107.56")
    sent = alarm([first, more, other], hours=0.5)
    assert sent["no_path"][1:] == [[other["id"]]]
    again = cut(4, src="50")
    sent = alarm([first, more, other, again], hours=12)
    assert sent["no_path"][2:] == [[again["id"]]]


def test_events_told_by_an_older_panel_are_not_summed_up_again(alarm):
    old = event(1, ts=alarm.clock["now"] - 3600)
    alarm.notified.write_text(json.dumps({"told": [old["id"]]}))
    alarm([old])
    sent = alarm([old], hours=6)
    assert sent["digest"] == []


def test_a_silent_timer_is_reported_once_per_cooldown(alarm):
    old = alarm.clock["now"] - m.STALE_SEC - 600
    alarm([], updated_at=old)
    sent = alarm([], updated_at=old)
    assert len(sent["stale"]) == 1


def test_the_messages_name_the_leg_the_relay_and_the_shares(monkeypatch):
    texts = []

    async def fake_send(text):
        texts.append(text)
        return True

    monkeypatch.setattr(m, "_send", fake_send)
    monkeypatch.setattr(m, "_admin_tags", lambda: "\nADMINS")
    asyncio.run(m.notify_digest([event(1), event(2, kind="returned")]))
    assert "переведено через релей: 1" in texts[0]
    assert "вернулось на свой путь: 1" in texts[0]
    assert "47 IHC RU-1 → <code>fr-out</code> (17 FR)" in texts[0]
    assert "напрямую → 50 Webhost1.ru RU-2, было 0%, стало 100%" in texts[0]
    assert "ADMINS" not in texts[0]
    asyncio.run(m.notify_no_path([cut(3, src="43"), cut(4, src="25")]))
    assert "17 FR" in texts[1] and "уже 2, лучший релей 25%" in texts[1]
    assert texts[1].endswith("ADMINS")


def test_a_leg_that_came_back_is_not_listed_as_moved(monkeypatch):
    texts = []

    async def fake_send(text):
        texts.append(text)
        return True

    monkeypatch.setattr(m, "_send", fake_send)
    leg = "a>1.1.1.1:1"
    asyncio.run(m.notify_digest([event(1, leg=leg), event(2, leg=leg, kind="returned")]))
    assert "Сейчас через релей" not in texts[0]
