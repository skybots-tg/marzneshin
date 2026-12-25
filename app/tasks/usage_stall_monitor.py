"""Alert when nobody's traffic is being counted.

``record_user_usages`` runs every 30 seconds and is the only thing that charges
traffic to people: limits, boosts and the paid reserve all stand on it. On
25.12.2026 it stopped for 13 hours over a leftover lock file
(``app.core.single_instance``). What the channel got was thirty "node N has gone
quiet" messages, one per node, about nodes that were all carrying traffic. The
one sentence that mattered, "nothing is being recorded", nobody said.

So the recording leaves a mark each time it gets through, and this checks how
old the mark is. The cause does not matter: a lock, a hung query, a database
that is down, nodes that do not answer.

While the recording stands still the per-node alarms have nothing to read and
keep quiet (``recording_stalled``). The one that compares the last two hours
with the past week also waits until those hours are whole again
(``history_disturbed``): xray keeps its counters, so the first tick after a
stall brings all of the missed traffic in a single hour.

One message when it starts, a reminder every few hours, one when it is over.
The episode is kept in a file: restarting the panel is the first thing anybody
tries, and it must neither close the episode nor open it anew.
"""

import html
import logging
import os
import time

from app.services.bridge_health_service import DATA_DIR
from app.utils import alert_memory

logger = logging.getLogger(__name__)

NOTIFIED_PATH = os.path.join(DATA_DIR, "usage_stall.notified.json")

# Ten missed ticks. Below the ten minutes after which a node counts as silent,
# so the per-node alarms are held back before the first of them can speak.
STALLED_AFTER = 300  # seconds
BACK_FOR = 300
REMIND_EVERY = 3 * 3600
# The collapse alarm looks at two whole hours; add the one still being written.
DISTURBED_FOR = 3 * 3600

_started = time.monotonic()
_recorded_at: float | None = None  # monotonic: the last tick that got through
_steady_since: float | None = None  # when the current run of good ticks began
_last_error: str | None = None


def note_recorded() -> None:
    """A tick collected stats and wrote them down."""
    global _recorded_at, _steady_since, _last_error
    now = time.monotonic()
    if _recorded_at is None or now - _recorded_at >= STALLED_AFTER:
        _steady_since = now
    _recorded_at = now
    _last_error = None


def note_failure(reason: str) -> None:
    """A tick ran and could not do its job; the reason goes into the alarm."""
    global _last_error
    _last_error = reason


def _quiet_for() -> float:
    """Seconds since the last good tick, or since the start when none was."""
    last = _started if _recorded_at is None else _recorded_at
    return time.monotonic() - last


def recording_stalled() -> bool:
    return _quiet_for() >= STALLED_AFTER


def history_disturbed() -> bool:
    """The last hours in ``node_usages`` are not what the nodes carried."""
    if recording_stalled():
        return True
    saved = alert_memory.load(NOTIFIED_PATH) or {}
    if saved.get("open"):
        return True
    return time.time() - (saved.get("ended_at") or 0) < DISTURBED_FOR


async def check_usage_recording() -> None:
    saved = alert_memory.load(NOTIFIED_PATH) or {}
    episode = saved.get("open")
    now = time.time()

    if recording_stalled():
        if episode is None:
            since = now - _quiet_for()
            logger.error(
                "usage recording: nothing written for %d minutes (%s)",
                _quiet_for() / 60, _last_error or "the task does not run",
            )
            if await notify_stalled(now - since, _last_error):
                alert_memory.save(NOTIFIED_PATH, {
                    "open": {"since": since, "remind_at": now + REMIND_EVERY}})
        elif now >= episode["remind_at"]:
            if await notify_stalled(
                    now - episode["since"], _last_error, reminder=True):
                alert_memory.save(NOTIFIED_PATH, {
                    "open": {**episode, "remind_at": now + REMIND_EVERY}})
        return

    if episode is None or _recorded_at is None:
        return
    if time.monotonic() - _steady_since < BACK_FOR:
        return
    back_at = now - (time.monotonic() - _steady_since)
    logger.info("usage recording: back after %d minutes",
                (back_at - episode["since"]) / 60)
    if await notify_back(back_at - episode["since"]):
        alert_memory.save(NOTIFIED_PATH, {"open": None, "ended_at": back_at})


def _duration(seconds: float) -> str:
    hours, minutes = divmod(max(0, int(seconds)) // 60, 60)
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


async def _send(text: str) -> bool:
    from app.notification.telegram import send_message

    try:
        return await send_message(text)
    except Exception:
        logger.exception("Failed to send usage-recording message")
        return False


async def notify_stalled(
    seconds: float, error: str | None, reminder: bool = False
) -> bool:
    from app.notification.node_alerts import build_admin_tags

    title = ("расход до сих пор не пишется" if reminder
             else "расход не пишется ни у кого")
    cause = (f"<b>Ошибка:</b> <code>{html.escape(error[:300])}</code>" if error
             else "<b>Ошибок нет:</b> задача record_user_usages не выполняется")
    return await _send(
        f"🚨 <b>#UsageStalled — {title}</b>\n➖➖➖➖➖➖➖➖➖\n"
        f"<b>Уже:</b> {_duration(seconds)}\n"
        f"{cause}\n➖➖➖➖➖➖➖➖➖\n"
        "VPN у людей работает, но трафик не списывается: лимиты, бусты и "
        "резерв стоят. Счётчики копятся на нодах, поэтому xray на нодах лучше "
        "не перезапускать, иначе этот расход пропадёт.\n"
        "Тревоги о тишине отдельных нод до починки молчат."
        + build_admin_tags()
    )


async def notify_back(seconds: float) -> bool:
    return await _send(
        "✅ <b>#UsageStalled — расход снова пишется</b>\n➖➖➖➖➖➖➖➖➖\n"
        f"<b>Не писался:</b> {_duration(seconds)}\n"
        "Накопленное на нодах записано одним куском в час, когда учёт ожил."
    )
