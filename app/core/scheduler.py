import logging
import os
import tempfile
from functools import wraps

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.settings import settings
from app.tasks import (
    aggregate_old_usages,
    check_pool_health,
    cleanup_ai_backups,
    record_user_usages,
    reset_user_data_usage,
    review_users,
    expire_days_reached,
)
from app.tasks.bridge_transit_monitor import check_bridge_transit
from app.tasks.bridge_watchdog_monitor import check_bridge_watchdog
from app.tasks.front_reach_monitor import check_front_reach
from app.tasks.node_drift import check_node_drift
from app.tasks.node_health_monitor import check_node_health
from app.tasks.node_traffic_collapse import check_node_traffic_collapse
from app.tasks.node_traffic_monitor import check_node_traffic_silence
from app.tasks.reality_front_monitor import check_reality_fronts

logger = logging.getLogger(__name__)

_LOCK_DIR = os.path.join(tempfile.gettempdir(), "marzneshin_locks")
os.makedirs(_LOCK_DIR, exist_ok=True)


def single_instance(func):
    """Prevent concurrent execution across workers using an exclusive file lock.

    When multiple Uvicorn workers run the same scheduled task, only one
    acquires the lock; the others skip that tick silently.
    """
    lock_path = os.path.join(_LOCK_DIR, f"{func.__name__}.lock")

    @wraps(func)
    async def wrapper(*args, **kwargs):
        fd = None
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return
        except OSError as exc:
            logger.debug("Lock acquire failed for %s: %s", func.__name__, exc)
            return
        try:
            return await func(*args, **kwargs)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(lock_path)
            except OSError:
                pass

    return wrapper


_record_user_usages = single_instance(record_user_usages)
_review_users = single_instance(review_users)
_expire_days_reached = single_instance(expire_days_reached)
_reset_user_data_usage = single_instance(reset_user_data_usage)
_aggregate_old_usages = single_instance(aggregate_old_usages)
_cleanup_ai_backups = single_instance(cleanup_ai_backups)
_check_node_traffic = single_instance(check_node_traffic_silence)
_check_bridge_watchdog = single_instance(check_bridge_watchdog)
_check_traffic_collapse = single_instance(check_node_traffic_collapse)
_check_reality_fronts = single_instance(check_reality_fronts)
_check_front_reach = single_instance(check_front_reach)
_check_bridge_transit = single_instance(check_bridge_transit)
_check_node_drift = single_instance(check_node_drift)
_check_node_health = single_instance(check_node_health)


def create_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="UTC")

    scheduler.add_job(
        _record_user_usages,
        "interval",
        coalesce=True,
        seconds=settings.tasks.record_user_usages_interval,
        max_instances=1,
    )
    scheduler.add_job(
        _review_users,
        "interval",
        seconds=settings.tasks.review_users_interval,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _expire_days_reached,
        "interval",
        seconds=settings.tasks.expire_days_reached_interval,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _reset_user_data_usage,
        "interval",
        seconds=settings.tasks.reset_user_data_usage,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        check_pool_health,
        "interval",
        seconds=15,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _aggregate_old_usages,
        "cron",
        hour=3,
        minute=0,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _cleanup_ai_backups,
        "cron",
        hour=4,
        minute=0,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _check_node_traffic,
        "interval",
        seconds=120,
        coalesce=True,
        max_instances=1,
    )
    # Two minutes, so nodes that went down together land in one message.
    scheduler.add_job(
        _check_node_health,
        "interval",
        seconds=120,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _check_bridge_watchdog,
        "interval",
        seconds=900,
        coalesce=True,
        max_instances=1,
    )
    # Half an hour, and two of them before it speaks: the thing it watches for
    # took three days to notice by hand, so minutes of latency cost nothing,
    # while a tighter loop would catch every xray restart mid-deploy.
    scheduler.add_job(
        _check_traffic_collapse,
        "interval",
        seconds=1800,
        coalesce=True,
        max_instances=1,
    )
    # Only reads a file the host-side timer writes once a day; the hour here
    # decides how soon a broken front is reported, not how often it is probed.
    scheduler.add_job(
        _check_reality_fronts,
        "interval",
        seconds=3600,
        coalesce=True,
        max_instances=1,
    )
    # Reads what marz-front-reach.timer writes every five minutes. The host
    # side already waits for two bad runs, so the tick here only adds up to
    # one more interval on top of its ten minutes.
    scheduler.add_job(
        _check_front_reach,
        "interval",
        seconds=120,
        coalesce=True,
        max_instances=1,
    )
    # Reads what marz-bridge-transit.timer writes every 30 minutes: one
    # message per run that moved something, a few minutes after it lands.
    scheduler.add_job(
        _check_bridge_transit,
        "interval",
        seconds=120,
        coalesce=True,
        max_instances=1,
    )
    # Отпечаток стоит один хэш, так что частота здесь ограничена не ценой
    # запроса, а тем, что расхождение подтверждается двумя тиками подряд:
    # пять минут дают реакцию за десять. Обновление, пойманное на лету,
    # столько не живёт.
    scheduler.add_job(
        _check_node_drift,
        "interval",
        seconds=300,
        coalesce=True,
        max_instances=1,
    )

    return scheduler
