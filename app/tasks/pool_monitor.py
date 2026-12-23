"""Tell the admins when the database pool is running out, and when it let go.

Pressure is an episode, not a reading. Checked every fifteen seconds and told on
the first high one, a burst of subscriptions was a message, and a bad quarter of
an hour was a message every minute. Now the pool has to stay high for a while,
the episode is told once, again only if it turns critical or lasts an hour, and
its end closes it.
"""

import logging
import time
from dataclasses import dataclass

from app.db.base import get_pool_stats

logger = logging.getLogger(__name__)

_POOL_WARN_PERCENT = 70
_POOL_CRIT_PERCENT = 90
# Seconds the pool has to stay there before it is worth a message. Critical is
# short: at 100% requests are already waiting ten seconds and failing.
WARN_FOR = 120
CRIT_FOR = 30
CALM_FOR = 300
REMIND_EVERY = 3600

WARNING = 1
CRITICAL = 2
_TITLES = {WARNING: "\U0001f7e1 WARNING", CRITICAL: "\U0001f534 CRITICAL"}


@dataclass
class _Episode:
    since: float
    peak: float = 0.0
    crit_since: float | None = None
    calm_since: float | None = None
    told: int = 0
    told_at: float = 0.0


_episode: _Episode | None = None


def _get_node_db_info() -> str:
    """Best-effort fetch of node-DB throttle stats."""
    try:
        from app.marznode.database import get_node_db_pressure
        info = get_node_db_pressure()
        return (
            f"<b>Node DB throttle:</b> "
            f"<code>waiting={info['waiting']}, max={info['max_concurrent']}</code>\n"
        )
    except Exception:
        return ""


async def check_pool_health():
    """Periodic check of DB connection pool; sends Telegram alert when pressure is high."""
    try:
        stats = get_pool_stats()
    except Exception as e:
        logger.error("Failed to get pool stats: %s", e)
        return

    checked_out = stats["checked_out"]
    max_connections = stats["max_connections"]
    if max_connections == 0:
        return

    utilization = (checked_out / max_connections) * 100

    if utilization >= 50:
        logger.info(
            "Pool utilization %.0f%%: checked_out=%d, checked_in=%d, overflow=%d, max=%d",
            utilization, checked_out, stats["checked_in"],
            stats["overflow"], max_connections,
        )
        if utilization >= 60:
            from app.core.perf_logger import log_pool_pressure
            log_pool_pressure(
                "periodic_check", checked_out, max_connections,
                checked_in=stats["checked_in"], overflow=stats["overflow"],
                utilization=f"{utilization:.0f}%",
            )

    await _track(utilization, stats)


async def _track(utilization: float, stats: dict) -> None:
    global _episode

    now = time.monotonic()
    if utilization < _POOL_WARN_PERCENT:
        if _episode is None:
            return
        if not _episode.told:
            _episode = None  # a burst, over before it was worth a word
            return
        _episode.crit_since = None
        if _episode.calm_since is None:
            _episode.calm_since = now
        if now - _episode.calm_since >= CALM_FOR:
            ended, _episode = _episode, None
            await notify_calm(ended.calm_since - ended.since, ended.peak)
        return

    if _episode is None:
        _episode = _Episode(since=now)
    ep = _episode
    ep.calm_since = None
    ep.peak = max(ep.peak, utilization)
    if utilization < _POOL_CRIT_PERCENT:
        ep.crit_since = None
    elif ep.crit_since is None:
        ep.crit_since = now

    if ep.crit_since is not None and now - ep.crit_since >= CRIT_FOR:
        level = CRITICAL
    elif now - ep.since >= WARN_FOR:
        level = WARNING
    else:
        return
    if level <= ep.told and now - ep.told_at < REMIND_EVERY:
        return
    ep.told = max(ep.told, level)
    ep.told_at = now
    logger.warning("Pool alert: %d/%d connections active (%.0f%%)",
                   stats["checked_out"], stats["max_connections"], utilization)
    await notify_pressure(level, utilization, stats, now - ep.since)


async def _send(text: str) -> None:
    from app.notification.telegram import send_message

    try:
        await send_message(text)
    except Exception as e:
        logger.error("Failed to send pool alert: %s", e)


async def notify_pressure(level: int, utilization: float, stats: dict,
                          seconds: float) -> None:
    from app.notification.node_alerts import build_admin_tags

    top = stats["max_connections"]
    await _send(
        f"{_TITLES[level]} <b>#PoolAlert</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"<b>DB Connection Pool под нагрузкой уже {_minutes(seconds)}</b>\n\n"
        f"<b>Active (checked out):</b> <code>{stats['checked_out']}/{top}</code>"
        f" ({utilization:.0f}%)\n"
        f"<b>Idle (checked in):</b> <code>{stats['checked_in']}</code>\n"
        f"<b>Overflow:</b> <code>{stats['overflow']}/{stats['max_overflow']}</code>\n"
        f"<b>Total connections:</b> <code>{stats['total_connections']}/{top}</code>\n"
        f"{_get_node_db_info()}"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"Напомню через час, если не отпустит, и напишу, когда отпустит."
        f"{build_admin_tags()}"
    )


async def notify_calm(seconds: float, peak: float) -> None:
    await _send(
        f"✅ <b>#PoolAlert — пул отпустило</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"<b>Длилось:</b> {_minutes(seconds)}\n"
        f"<b>Пик:</b> {peak:.0f}%"
    )


def _minutes(seconds: float) -> str:
    return f"{max(1, round(seconds / 60))} мин"
