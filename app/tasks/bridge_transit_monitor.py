"""Tell the admins what bridge_transit moved, and when it could not.

``tools/bridge_transit.py`` runs on the host every 30 minutes and sends RU legs
that Russia cut through a Russian relay that still gets through. It records
every move, give-back and rollback in ``bridge_transit.status``; this turns the
new ones into #BridgeTransit messages. A move is news, not a call to act -- the
hosts on it come back by themselves once the audit sees two clean runs -- and
legs flap all day: told one run at a time, that was 8-13 messages a day nobody
had anything to do about. So moves, give-backs and rollbacks wait for one daily
summary, and only an exit no relay can reach is told at once. Once per exit: when
an exit is cut, its ten legs run out of paths over several runs, and each run
used to say so again.

Like #FrontReach, it remembers what it has told in a file next to the status,
so a panel restart does not repeat a message, and the events that were already
there when the alarm first ran are history, not news.
"""

import html
import json
import logging
import os
import time

from app.services.bridge_health_service import DATA_DIR

logger = logging.getLogger(__name__)

STATUS_PATH = os.path.join(DATA_DIR, "bridge_transit.status")
NOTIFIED_PATH = os.path.join(DATA_DIR, "bridge_transit.notified.json")
# The timer fires every 30 minutes and a run may skip itself while a hand run
# of the relay installer holds the lock; two hours of silence is a stopped
# timer.
STALE_SEC = 2 * 3600
STALE_ALERT_COOLDOWN = 24 * 3600
SHOWN = 12
# 18:00 in Moscow, next to the host-health summary.
DIGEST_HOUR_UTC = 15
NO_PATH_REPEAT = 12 * 3600

# Not 0.0: monotonic starts at boot, and a zero reads as "told just now" for
# the whole first cooldown after the host comes up.
_last_stale_alert_ts: float = float("-inf")


def _read(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return None


def _write(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


async def check_bridge_transit() -> None:
    status = _read(STATUS_PATH)
    if status is None:
        return  # the host-side timer was never installed here
    await _check_stale(status)
    await _check_events(status)


async def _check_events(status: dict) -> None:
    notified = _read(NOTIFIED_PATH)
    first_run = notified is None
    notified = notified or {}
    now = int(time.time())
    told = set(notified.get("told") or [])
    # What a panel older than the summary has already told is not told again.
    digest_at = int(notified.get("digest_at") or now)
    exits = {ip: int(ts) for ip, ts in (notified.get("no_path_exits") or {}).items()
             if now - int(ts) < NO_PATH_REPEAT}
    events = [e for e in status.get("events") or [] if e.get("id")]
    if first_run:
        told |= {e["id"] for e in events}
    new = [e for e in events if e["id"] not in told]
    if new:
        logger.info("bridge transit: %s", ", ".join(
            f"{e.get('kind')} {e.get('leg')}" for e in new))
    cut = [e for e in new if e.get("kind") == "no_path" and _exit(e) not in exits]
    if not cut or await notify_no_path(cut):
        told |= {e["id"] for e in new}
        exits.update({_exit(e): now for e in cut})
    if _digest_due(digest_at, now):
        day = [e for e in events if int(e.get("ts") or 0) > digest_at]
        if not day or await notify_digest(day):
            digest_at = now
    live = {e["id"] for e in events}
    state = {"told": sorted(told & live), "digest_at": digest_at,
             "no_path_exits": exits}
    if first_run or state != notified:
        try:
            _write(NOTIFIED_PATH, state)
        except OSError:
            logger.exception("cannot save %s", NOTIFIED_PATH)


def _exit(e: dict) -> str:
    """'45.81.33.150>132.243.204.182:44443' -> '132.243.204.182'."""
    return str(e.get("leg") or "").split(">")[-1].split(":")[0]


def _digest_due(last: int, now: int) -> bool:
    """The summary hour has struck since the last summary."""
    struck = now - (now - DIGEST_HOUR_UTC * 3600) % 86400
    return last < struck


async def _check_stale(status: dict) -> None:
    global _last_stale_alert_ts

    age = int(time.time()) - int(status.get("updated_at") or 0)
    if age <= STALE_SEC:
        return
    now = time.monotonic()
    if now - _last_stale_alert_ts < STALE_ALERT_COOLDOWN:
        return
    _last_stale_alert_ts = now
    logger.warning("bridge transit status is %d min old", age // 60)
    await notify_stale(age // 60)


def _pct(share) -> str:
    return "—" if share is None else f"{round(float(share) * 100)}%"


def _short(name) -> str:
    """'50 🇷🇺 Webhost1.ru RU-2' -> '50 Webhost1.ru RU-2'; 'direct' -> 'напрямую'."""
    name = str(name or "")
    if name == "direct":
        return "напрямую"
    return " ".join(p for p in name.split() if not all(0x1F1E6 <= ord(c) <= 0x1F1FF for c in p))


def _leg(e: dict) -> str:
    return (f"{html.escape(_short(e.get('src')))} → <code>{html.escape(str(e.get('tag') or ''))}</code>"
            + (f" ({html.escape(_short(e.get('dst')))})" if e.get("dst") else ""))


def _move(e: dict) -> str:
    return (f"• {_leg(e)}: {html.escape(_short(e.get('from_name') or e.get('from')))} → "
            f"{html.escape(_short(e.get('to_name') or e.get('to')))}, "
            f"было {_pct(e.get('before'))}, стало {_pct(e.get('after'))}")


def _admin_tags() -> str:
    from app.config.env import TELEGRAM_ADMIN_ID

    if not TELEGRAM_ADMIN_ID:
        return ""
    return "\n" + " ".join(
        f'<a href="tg://user?id={uid}">admin</a>' for uid in TELEGRAM_ADMIN_ID
    )


async def _send(text: str) -> bool:
    from app.notification.telegram import send_message

    try:
        return await send_message(text)
    except Exception:
        logger.exception("Failed to send bridge-transit message")
        return False


def _section(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more = [f"…и ещё {len(lines) - SHOWN}"] if len(lines) > SHOWN else []
    return [f"<b>{title}</b>", *lines[:SHOWN], *more]


async def notify_no_path(events: list[dict]) -> bool:
    """An exit Russia cut that no relay reaches: the one thing worth a call."""
    by_exit: dict[str, list[dict]] = {}
    for e in events:
        by_exit.setdefault(_exit(e), []).append(e)
    lines = []
    for ip, legs in by_exit.items():
        name = html.escape(_short(legs[0].get("dst")) or ip)
        best = max((float(e.get("best") or 0) for e in legs), default=0.0)
        lines.append(f"• <b>{name}</b> <code>{html.escape(ip)}</code>: "
                     f"входов без пути — уже {len(legs)}, лучший релей {_pct(best)}")
    text = (
        "⚠️ <b>#BridgeTransit — выход отрезан от РФ</b>\n➖➖➖➖➖➖➖➖➖\n"
        + "\n".join(lines) + "\n➖➖➖➖➖➖➖➖➖\n"
        "Обходного пути через релеи нет. Хосты на этом выходе аудит прячет сам и "
        "вернёт, когда путь появится. По этому выходу больше не пишу 12 часов.\n"
        "<code>python3 /opt/marzneshin/tools/bridge_transit.py status</code>"
        + _admin_tags()
    )
    return await _send(text)


async def notify_digest(events: list[dict]) -> bool:
    """A day of moves in one message: how many, and where each leg ended up."""
    by_kind: dict[str, list[dict]] = {}
    last: dict[str, dict] = {}
    for e in events:
        by_kind.setdefault(e.get("kind"), []).append(e)
        last[str(e.get("leg"))] = e
    titles = (("moved", "переведено через релей"), ("returned", "вернулось на свой путь"),
              ("rolled_back", "откачено"), ("no_path", "осталось без пути"),
              ("gone", "ушло из конфига"))
    counts = [f"{title}: {len(by_kind[kind])}" for kind, title in titles if by_kind.get(kind)]
    if not counts:
        return True
    ended: dict[str, list[dict]] = {}
    for e in last.values():
        ended.setdefault(e.get("kind"), []).append(e)
    body = (
        _section("Сейчас через релей:", [_move(e) for e in ended.get("moved", [])])
        + _section("Без пути:", [f"• {_leg(e)}" for e in ended.get("no_path", [])])
    )
    text = (
        "🔀 <b>#BridgeTransit — сводка за сутки</b>\n➖➖➖➖➖➖➖➖➖\n"
        + "\n".join(counts + body) + "\n➖➖➖➖➖➖➖➖➖\n"
        "Делать ничего не нужно: пути перестраиваются сами."
    )
    return await _send(text)


async def notify_stale(stale_minutes: int) -> None:
    text = (
        f"⚠️ <b>#BridgeTransit — автотранзит не работает</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"<b>Последний прогон:</b> {stale_minutes} мин назад\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"Пока он стоит, перерезанные плечи RU-нод никто не переводит через релей.\n"
        f"<code>systemctl status marz-bridge-transit.timer</code>\n"
        f"<code>tail -50 /var/lib/marzneshin/bridge_transit.log</code>"
    )
    await _send(text)
