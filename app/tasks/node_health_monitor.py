"""Tell the admins when a node drops off the panel, and when it is back.

This used to be sent from the connection loop itself, on every failed attempt
with a three-hour cooldown per node. Two things came of it. A marznode restart,
over in ten seconds, was "СРОЧНО" every time. And a node that had been dead
since October went on being "СРОЧНО" eight times a day: five of them made forty
messages a day (21-23.12.2026), with no visible host between them.

So an outage is an episode. It opens once the node has been gone for
``DOWN_FOR`` and is told once, together with whatever else went down with it;
it closes when the node has stayed back for ``BACK_FOR``, so a flapping link is
one episode and not a message per flap. In between there is one reminder after a
day and then one a week, naming every node still down in a single message.

Episodes are kept in a file: a panel restart in the middle of one is not news.
Nodes that were already down when this first ran are taken as known.

A node with no contact and no traffic for two weeks and no host a subscriber can
see goes to the archive (``app.services.node_archive``), said once, and nothing
more is heard of it until it answers again. Then it is taken out by itself.
"""

import asyncio
import html
import logging
import os
import time

from app.marznode import downtime
from app.marznode.registry import node_registry
from app.services import node_archive
from app.services.bridge_health_service import DATA_DIR
from app.utils import alert_memory

logger = logging.getLogger(__name__)

NOTIFIED_PATH = os.path.join(DATA_DIR, "node_health.notified.json")

# A reboot takes a hoster three to six minutes. Ten is an outage.
DOWN_FOR = 600
BACK_FOR = 1800
FIRST_REMINDER = 24 * 3600
REMIND_EVERY = 7 * 24 * 3600
# After a start the registry fills up and every node gets its first attempts;
# until then "not registered" and "not down long enough" mean nothing.
WARMUP = 900
ARCHIVE_EVERY = 3600
SHOWN = 20

_started = time.monotonic()
_archive_looked_at = float("-inf")


def _warming_up() -> bool:
    return time.monotonic() - _started < WARMUP


async def check_node_health() -> None:
    saved = alert_memory.load(NOTIFIED_PATH)
    settled = not _warming_up()
    if saved is None and not settled:
        return
    try:
        archived = await asyncio.to_thread(node_archive.archived_ids)
    except Exception:
        # Without the list every archived node would look like a new outage.
        logger.exception("cannot read the node archive, skipping this turn")
        return
    now = time.time()
    episodes = {int(k): dict(v) for k, v in ((saved or {}).get("open") or {}).items()}
    before = {k: dict(v) for k, v in episodes.items()}

    registered = set(node_registry.list_ids())
    if settled:
        # Removed or switched off in the panel: the operator knows.
        for node_id in [n for n in episodes if n not in registered]:
            episodes.pop(node_id)
            downtime.forget(node_id)

    contacts = {n: c for n in registered if (c := downtime.contact(n))}
    new = {n: c for n, c in contacts.items()
           if not c.up and n not in episodes and n not in archived
           and now - c.since >= DOWN_FOR}
    if saved is None:
        for node_id in new:
            episodes[node_id] = {"since": None, "remind_at": now + REMIND_EVERY}
        logger.info("node health: already down, taken as known: %s", sorted(new))
    elif new:
        logger.warning("node health: down %s", ", ".join(
            f"{n} ({c.error})" for n, c in sorted(new.items())))
        if await notify_down({n: (now - c.since, c.error) for n, c in new.items()}):
            for node_id, c in new.items():
                episodes[node_id] = {"since": c.since, "remind_at": now + FIRST_REMINDER}

    back = {n: c for n in episodes
            if (c := contacts.get(n)) and c.up and now - c.since >= BACK_FOR}
    if back:
        logger.info("node health: back %s", sorted(back))
        lasted = {n: c.since - episodes[n]["since"] if episodes[n].get("since") else None
                  for n, c in back.items()}
        if await notify_back(lasted):
            for node_id in back:
                episodes.pop(node_id)

    revived = [n for n in archived
               if (c := contacts.get(n)) and c.up and now - c.since >= BACK_FOR]
    if revived:
        await _restore(revived)
    if settled:
        await _review_archive(episodes, archived & registered, now)

    # A node on its way back is not worth a reminder.
    still = {n: e for n, e in episodes.items() if downtime.is_down(n)}
    if any(now >= e["remind_at"] for e in still.values()):
        if await notify_still_down(
                {n: now - e["since"] if e.get("since") else None for n, e in still.items()}):
            for e in still.values():
                e["remind_at"] = now + REMIND_EVERY

    if saved is None or episodes != before:
        alert_memory.save(NOTIFIED_PATH, {"open": {str(n): e for n, e in episodes.items()}})


async def _restore(node_ids: list[int]) -> None:
    try:
        await asyncio.to_thread(node_archive.restore, node_ids)
    except Exception:
        logger.exception("cannot take nodes out of the archive: %s", node_ids)
        return
    logger.info("node health: answers again, out of the archive: %s", sorted(node_ids))
    await notify_restored(node_ids)


async def _review_archive(episodes: dict[int, dict], archived: set[int], now: float) -> None:
    """Once an hour: who is dead for good, and who was put away by mistake."""
    global _archive_looked_at

    down = {n for n in episodes if downtime.is_down(n)}
    if not (down or archived) or time.monotonic() - _archive_looked_at < ARCHIVE_EVERY:
        return
    _archive_looked_at = time.monotonic()
    try:
        visible = await asyncio.to_thread(_visible_hosts)
        alive_at = await asyncio.to_thread(node_archive.last_seen_alive, down - visible)
        dead = [n for n, seen in alive_at.items()
                if now - max(seen, episodes[n].get("since") or 0) >= node_archive.ARCHIVE_AFTER]
        if dead:
            await asyncio.to_thread(node_archive.archive, dead)
        # Somebody gave it a visible host while it was put away: subscribers
        # see it again, so its being down is news again.
        shown = [n for n in archived & visible if downtime.is_down(n)]
        if shown:
            await asyncio.to_thread(node_archive.restore, shown)
    except Exception:
        logger.exception("node archive review failed")
        return
    for node_id in shown:
        logger.warning("node health: node %d is dead but has visible hosts, "
                       "out of the archive", node_id)
        episodes[node_id] = {"since": None, "remind_at": now}
    if dead:
        logger.info("node health: to the archive: %s", sorted(dead))
        for node_id in dead:
            episodes.pop(node_id)
        await notify_archived(dead)


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "давно"
    minutes = max(0, int(seconds)) // 60
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    if days:
        return f"{days} д {hours} ч"
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


def _visible_hosts() -> set[int]:
    from app.utils.node_traffic_profile import nodes_with_visible_hosts

    return nodes_with_visible_hosts()


def _visible(node_ids) -> set[int]:
    """Which of these a subscriber still has in the list. Unknown counts as yes."""
    try:
        return _visible_hosts() & set(node_ids)
    except Exception:
        logger.exception("cannot tell which nodes have visible hosts")
        return set(node_ids)


def _name(node_id: int) -> str:
    from app.marznode.database import node_name

    node = node_registry.get(node_id)
    address = getattr(node, "_address", None) or "unknown"
    name = html.escape(node_name(node_id) or "без имени")
    return f"<b>{name}</b> (id {node_id}, <code>{html.escape(address)}</code>)"


def _listed(lines: list[str]) -> str:
    more = [f"…и ещё {len(lines) - SHOWN}"] if len(lines) > SHOWN else []
    return "\n".join(lines[:SHOWN] + more)


async def _send(text: str) -> bool:
    from app.notification.telegram import send_message

    try:
        return await send_message(text)
    except Exception:
        logger.exception("Failed to send node-health message")
        return False


async def notify_down(down: dict[int, tuple[float, str | None]]) -> bool:
    """node -> (seconds down, last error)."""
    from app.notification.node_alerts import build_admin_tags

    visible = _visible(down)
    lines = []
    for node_id, (seconds, error) in sorted(down.items()):
        lines.append(f"• {_name(node_id)}: {_duration(seconds)}")
        if error:
            lines.append(f"   <code>{html.escape(error[:200])}</code>")
        lines.append("   хосты видны клиентам" if node_id in visible
                     else "   видимых хостов нет, клиентов не касается")
    mark = "🚨" if visible else "⚠️"
    title = "нода недоступна" if len(down) == 1 else f"недоступны ноды: {len(down)}"
    return await _send(
        f"{mark} <b>#NodeUnhealthy — {title}</b>\n➖➖➖➖➖➖➖➖➖\n"
        + "\n".join(lines[:SHOWN * 3]) + "\n➖➖➖➖➖➖➖➖➖\n"
        "Панель не может подключиться к marznode. Напишу, когда связь вернётся, "
        "напомню через сутки."
        + (build_admin_tags() if visible else "")
    )


async def notify_back(lasted: dict[int, float | None]) -> bool:
    """node -> how long it was away, None when nobody knows."""
    return await _send(
        "✅ <b>#NodeUnhealthy — нода снова на связи</b>\n➖➖➖➖➖➖➖➖➖\n"
        + _listed([f"• {_name(n)}: не было {_duration(s)}" if s is not None
                   else f"• {_name(n)}" for n, s in sorted(lasted.items())])
    )


async def notify_still_down(down: dict[int, float | None]) -> bool:
    """Everything still down, in one message."""
    return await _send(
        "⚠️ <b>#NodeUnhealthy — до сих пор недоступны</b>\n➖➖➖➖➖➖➖➖➖\n"
        + _listed([f"• {_name(n)}: {_duration(s)}" for n, s in sorted(down.items())])
        + "\n➖➖➖➖➖➖➖➖➖\n"
        "Напоминаю раз в неделю. Нода без связи, без трафика и без видимых хостов "
        "через 14 дней сама уйдёт в архив."
    )


async def notify_archived(node_ids) -> bool:
    return await _send(
        "🗄 <b>#NodeArchive — убрал в архив</b>\n➖➖➖➖➖➖➖➖➖\n"
        + _listed([f"• {_name(n)}" for n in sorted(node_ids)])
        + "\n➖➖➖➖➖➖➖➖➖\n"
        "Две недели нет ни связи, ни трафика, видимых хостов тоже нет. Ничего не "
        "удалено: панель продолжает проверять связь и вернёт ноду сама, когда та "
        "оживёт. До этого больше о ней не пишу."
    )


async def notify_restored(node_ids) -> bool:
    return await _send(
        "♻️ <b>#NodeArchive — нода ожила, вернул из архива</b>\n➖➖➖➖➖➖➖➖➖\n"
        + _listed([f"• {_name(n)}" for n in sorted(node_ids)])
        + "\n➖➖➖➖➖➖➖➖➖\n"
        "Связь держится полчаса. Скрытые хосты аудит мостов проверит и вернёт сам."
    )
