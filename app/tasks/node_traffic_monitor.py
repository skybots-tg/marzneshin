"""Alert when a node goes quiet at an hour it is normally busy.

Runs periodically alongside record_user_usages, tracking when each registered
node last reported non-zero traffic. The gap alone is not the alarm, and
treating it as one is what made this alert unreadable: ten minutes of silence
is an outage at eight in the evening and the most ordinary thing in the world
at four in the morning, so a fixed threshold fired every night on nodes that
were perfectly fine. Two questions are asked before the gap is believed at all.

*Can this node carry traffic?* A node whose every host is hidden moves nothing
by construction — the audit hid them — and complaining about its silence is
the loop that kept TR and NL-2 out of the catalogue for days while sending
forty messages each per day about it.

*Is this hour normally busy for it?* The node's own traffic during this clock
hour on each of the past days answers that (``node_traffic_profile``). Below
the floor there, silence is the norm and nothing is said.

*Has the silence cost anything yet?* Ten empty minutes on an exit that moves
gigabytes an hour is an outage; on an entry that moves a hundred megabytes an
hour it is the gap between two people's connections. Nodes 30, 41 and 47 went
quiet for 10-16 minutes dozens of times a day in perfect health and sent a
hundred messages a day between them (20-21.12.2026). So the wait is measured in
traffic, not minutes: the alarm speaks once the node has failed to move
``MISSED_BYTES`` it would normally have moved by now.

What is left is a node that has subscribers, normally moves real traffic at
this time of day, and has stopped. That is worth a message -- one when it
starts, a reminder twice a day while it lasts, and one when it ends.
"""

import logging
import time

from app.marznode import downtime
from app.marznode.database import node_name as registered_node_name
from app.marznode.registry import node_registry
from app.tasks import usage_stall_monitor
from app.utils.node_traffic_profile import (
    BASELINE_FLOOR_BYTES_PER_HOUR,
    expected_now,
    nodes_with_visible_hosts,
)

logger = logging.getLogger(__name__)

TRAFFIC_SILENCE_THRESHOLD = 600  # seconds (10 min): never sooner than this
# Usual traffic a silence has to swallow before it is believed: 10 minutes at
# 1.5 GB/h, an hour at 256 MB/h, four hours at the 64 MB/h floor.
MISSED_BYTES = 256 << 20
TRAFFIC_REMIND_EVERY = 12 * 3600  # seconds between reminders in one episode
# A dead gateway still lets a stray probe through now and then. The episode is
# over when the node has gone this long without another silence, not at the
# first byte.
TRAFFIC_BACK_FOR = 1800  # seconds
# The profile moves once an hour; the check runs every two minutes. Re-reading
# it every tick would be two pointless queries a minute against node_usages.
PROFILE_TTL = 300  # seconds

_last_traffic_ts: dict[int, float] = {}
# Open episodes: node -> when it was last mentioned, and when it went quiet.
_last_alert_ts: dict[int, float] = {}
_silent_since: dict[int, float] = {}
_back_since: dict[int, float] = {}
_profile: tuple[float, dict[int, float], set[int]] | None = None


def _context() -> tuple[dict[int, float], set[int]]:
    """(expected bytes this hour per node, nodes with a visible host)."""
    global _profile
    now = time.monotonic()
    if _profile is None or now - _profile[0] > PROFILE_TTL:
        _profile = (now, expected_now(), nodes_with_visible_hosts())
    return _profile[1], _profile[2]


def record_node_activity(node_id: int, had_traffic: bool) -> None:
    """Called from record_user_usages after collecting stats for a node."""
    if had_traffic:
        _last_traffic_ts[node_id] = time.monotonic()


def silence_reported(node_id: int) -> bool:
    """This alarm has an open episode for the node."""
    return node_id in _last_alert_ts


def silence_needed(expected: float) -> float:
    """Seconds of silence that are news for a node usually this busy."""
    return max(TRAFFIC_SILENCE_THRESHOLD, MISSED_BYTES / expected * 3600)


async def check_node_traffic_silence() -> None:
    """Check all registered nodes for traffic silence and alert."""
    # Here, not at the top: the collapse alarm imports this module.
    from app.tasks.node_traffic_collapse import collapse_reported

    now = time.monotonic()
    registered_ids = node_registry.list_ids()

    if usage_stall_monitor.recording_stalled():
        # Nobody is reading the counters: that is one outage and it has its own
        # alarm, not a silence of every node. The clocks start over after it.
        for node_id in registered_ids:
            if node_id not in _last_alert_ts:
                _last_traffic_ts[node_id] = now
        return

    usual, reachable = _context()

    for node_id in registered_ids:
        last_seen = _last_traffic_ts.get(node_id)

        if last_seen is None:
            _last_traffic_ts[node_id] = now
            continue

        if downtime.is_down(node_id) and node_id not in _last_alert_ts:
            # Traffic is read over the same connection: no connection, no
            # reading. That outage is node_health_monitor's to tell, and the
            # clock starts over when the node is back.
            _last_traffic_ts[node_id] = now
            continue

        silence_seconds = now - last_seen

        if silence_seconds < TRAFFIC_SILENCE_THRESHOLD:
            if node_id in _last_alert_ts:
                back = _back_since.setdefault(node_id, now)
                if now - back >= TRAFFIC_BACK_FOR:
                    since = _silent_since.get(node_id, back)
                    _forget_episode(node_id)
                    await notify_node_traffic_back(
                        node_id, *_identity(node_id), int((back - since) / 60))
            continue
        _back_since.pop(node_id, None)

        if node_id not in reachable:
            continue  # every host hidden: it cannot be carrying anything

        expected = usual.get(node_id, 0.0)
        if expected < BASELINE_FLOOR_BYTES_PER_HOUR:
            continue  # this hour is normally quiet for this node

        if silence_seconds < silence_needed(expected):
            continue  # too little traffic is missing to call it an outage

        last_alert = _last_alert_ts.get(node_id)
        if last_alert is None:
            if collapse_reported(node_id):
                continue  # the same fault, already told
        elif now - last_alert < TRAFFIC_REMIND_EVERY:
            continue

        _last_alert_ts[node_id] = now
        _silent_since.setdefault(node_id, last_seen)

        address, name = _identity(node_id)
        silence_min = int(silence_seconds / 60)
        logger.warning(
            "Node %d (%s %s): no traffic for %d minutes, "
            "this hour usually carries %.1f MB",
            node_id, name or "?", address, silence_min, expected / (1 << 20),
        )

        await notify_node_traffic_silence(
            node_id=node_id,
            address=address,
            silence_minutes=silence_min,
            node_name=name,
            expected_mb=expected / (1 << 20),
        )

    stale = set(_last_traffic_ts.keys()) - set(registered_ids)
    for nid in stale:
        _last_traffic_ts.pop(nid, None)
        _forget_episode(nid)


def _forget_episode(node_id: int) -> None:
    for episode in (_last_alert_ts, _silent_since, _back_since):
        episode.pop(node_id, None)


def _identity(node_id: int) -> tuple[str, str | None]:
    node = node_registry.get(node_id)
    address = getattr(node, "_address", "unknown") if node else "unknown"
    return address, registered_node_name(node_id)


def _duration(minutes: int) -> str:
    hours, rest = divmod(max(0, minutes), 60)
    return f"{hours} ч {rest} мин" if hours else f"{rest} мин"


async def notify_node_traffic_back(
    node_id: int,
    address: str,
    node_name: str | None,
    silent_minutes: int,
) -> None:
    """Close the thread the silence alert opened."""
    from app.notification.node_alerts import build_node_lines
    from app.notification.telegram import send_message

    logger.info("Node %d: traffic is back after %d minutes",
                node_id, silent_minutes)
    text = (
        f"✅ <b>#TrafficSilence — трафик вернулся</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"{build_node_lines(node_id, address, node_name)}\n"
        f"<b>Молчала:</b> {_duration(silent_minutes)}"
    )
    try:
        await send_message(text)
    except Exception:
        logger.exception("Failed to send traffic-back note for node %d", node_id)


async def notify_node_traffic_silence(
    node_id: int,
    address: str,
    silence_minutes: int,
    node_name: str | None = None,
    expected_mb: float = 0.0,
) -> None:
    """Send Telegram alert about traffic silence on a node."""
    from app.config.env import TELEGRAM_ADMIN_ID
    from app.notification.node_alerts import build_node_lines
    from app.notification.telegram import send_message

    admin_tags = ""
    if TELEGRAM_ADMIN_ID:
        tags = " ".join(
            f'<a href="tg://user?id={uid}">admin</a>'
            for uid in TELEGRAM_ADMIN_ID
        )
        admin_tags = f"\n{tags}"

    text = (
        f"⚠️ <b>#TrafficSilence — нет трафика</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"{build_node_lines(node_id, address, node_name)}\n"
        f"<b>Молчит:</b> {_duration(silence_minutes)}\n"
        f"<b>Обычно в этот час:</b> {expected_mb:.0f} МБ\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"Короткие паузы на малонагруженных нодах сюда не попадают. "
        f"Пока нода молчит, напомню раз в 12 часов, вернётся трафик — напишу.\n"
        f"Возможные причины:\n"
        f"• Marznode упал или завис\n"
        f"• gRPC-соединение разорвано\n"
        f"• Xray-процесс на ноде не работает\n"
        f"• Сломался фронт маскировки (dest не отвечает)"
        f"{admin_tags}"
    )

    try:
        await send_message(text)
    except Exception:
        logger.exception(
            "Failed to send traffic-silence alert for node %d", node_id
        )
