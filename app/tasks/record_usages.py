import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import and_, select, insert, text, update, bindparam

from app import marznode
from app.db import GetDB
from app.db.models import NodeUsage, NodeUserUsage, User
from app.marznode import MarzNodeBase, downtime
from app.models.notification import UserNotification
from app.models.user import UserResponse
from app.notification.notifiers import notify
from app.tasks.data_usage_percent_reached import data_usage_percent_reached
from app.config.env import DISABLE_RECORDING_NODE_USAGE
from app.utils.async_utils import fire_and_forget
from app.utils.device_tracker import track_user_connection
from app.tasks import usage_stall_monitor
from app.tasks.node_traffic_monitor import record_node_activity

logger = logging.getLogger(__name__)


def _get_hour_bucket():
    return datetime.fromisoformat(
        datetime.utcnow().strftime("%Y-%m-%dT%H:00:00")
    )


def _do_record_usage_logs(db, params, node_id, consumption_factor, created_at):
    """Core logic for recording usage logs into an existing session."""
    select_stmt = select(NodeUserUsage.user_id).where(
        and_(
            NodeUserUsage.node_id == node_id,
            NodeUserUsage.created_at == created_at,
        )
    )
    existing_set = set(r[0] for r in db.execute(select_stmt).fetchall())
    uids_to_insert = set()

    for p in params:
        uid = p["uid"]
        if uid not in existing_set:
            uids_to_insert.add(uid)

    if uids_to_insert:
        stmt = insert(NodeUserUsage).values(
            user_id=bindparam("uid"),
            created_at=created_at,
            node_id=node_id,
            used_traffic=0,
        )
        db.execute(stmt, [{"uid": uid} for uid in uids_to_insert])

    stmt = (
        update(NodeUserUsage)
        .values(
            used_traffic=NodeUserUsage.used_traffic + bindparam("value")
        )
        .where(
            and_(
                NodeUserUsage.user_id == bindparam("uid"),
                NodeUserUsage.node_id == node_id,
                NodeUserUsage.created_at == created_at,
            )
        )
    )
    db.connection().execute(
        stmt,
        [
            {**usage, "value": int(usage["value"] * consumption_factor)}
            for usage in params
        ],
        execution_options={"synchronize_session": None},
    )


def record_user_usage_logs(
    params: list, node_id: int, consumption_factor: int = 1, db=None
):
    """Record user usage logs. Accepts optional db session to avoid opening new connections."""
    if not params:
        return

    created_at = _get_hour_bucket()

    if db is not None:
        _do_record_usage_logs(db, params, node_id, consumption_factor, created_at)
    else:
        with GetDB() as own_db:
            _do_record_usage_logs(own_db, params, node_id, consumption_factor, created_at)
            own_db.commit()


def record_all_node_stats(node_usages: dict[int, int], db):
    """Record stats for ALL nodes in batch (2 queries total instead of 2 per node)."""
    if DISABLE_RECORDING_NODE_USAGE:
        return
    if not node_usages:
        return

    created_at = _get_hour_bucket()
    active_ids = list(node_usages.keys())

    existing_ids = set(
        r[0]
        for r in db.execute(
            select(NodeUsage.node_id).where(
                and_(
                    NodeUsage.node_id.in_(active_ids),
                    NodeUsage.created_at == created_at,
                )
            )
        ).fetchall()
    )

    to_insert = [nid for nid in active_ids if nid not in existing_ids]
    if to_insert:
        db.execute(
            insert(NodeUsage),
            [
                {"created_at": created_at, "node_id": nid, "uplink": 0, "downlink": 0}
                for nid in to_insert
            ],
        )

    for nid, usage in node_usages.items():
        if not usage:
            continue
        db.execute(
            update(NodeUsage)
            .values(downlink=NodeUsage.downlink + usage)
            .where(
                and_(
                    NodeUsage.node_id == nid,
                    NodeUsage.created_at == created_at,
                )
            )
        )


# uid a node has already been scolded about.  Stats arrive every
# ``record_user_usages_interval`` seconds, so without this the same orphan
# would print a warning ~2880 times a day.
_unknown_uids_logged: dict[int, set[int]] = defaultdict(set)


def drop_unknown_users(
    db, api_params: dict[int, list[dict]]
) -> dict[int, list[dict]]:
    """Drop stats rows whose ``uid`` has no row in ``users``.

    A node reports everything xray counted for it, including traffic it
    could not attribute to anybody — that arrives as uid 0.  Such a uid
    fails the foreign key on ``users.id`` in both ``node_user_usages`` and
    ``user_devices``: the INSERT raises, every other row of the same batch
    is lost with it, and the session stays unusable for the rest of the
    loop.  One lookup per tick is cheaper than that.
    """
    uids = {p["uid"] for params in api_params.values() for p in params}
    if not uids:
        return api_params

    known = set(db.scalars(select(User.id).where(User.id.in_(uids))).all())
    if len(known) == len(uids):
        return api_params

    filtered: dict[int, list[dict]] = {}
    for node_id, params in api_params.items():
        filtered[node_id] = [p for p in params if p["uid"] in known]
        orphans = {p["uid"] for p in params if p["uid"] not in known}
        if not orphans:
            continue
        first_time = orphans - _unknown_uids_logged[node_id]
        _unknown_uids_logged[node_id] |= orphans
        log = logger.warning if first_time else logger.debug
        log(
            "[Node %s] Dropped stats for %d uid(s) missing from users: %s",
            node_id,
            len(orphans),
            ", ".join(str(uid) for uid in sorted(orphans)),
        )
    return filtered


# Nodes whose last answer was an error, so that a failing one is told once and
# not every tick.
_stats_failed: set[int] = set()


async def get_users_stats(
    node_id: int, node: MarzNodeBase
) -> tuple[int, list[dict] | None]:
    """What the node counted since the last call; None when it did not answer."""
    try:
        params = list()
        for stat in await asyncio.wait_for(node.fetch_users_stats(), 10):
            if stat.usage:
                uplink = getattr(stat, "uplink", 0)
                downlink = getattr(stat, "downlink", 0)
                
                if uplink == 0 and downlink == 0 and stat.usage > 0:
                    downlink = stat.usage
                
                params.append({
                    "uid": stat.uid,
                    "value": stat.usage,
                    "uplink": uplink,
                    "downlink": downlink,
                    "remote_ip": getattr(stat, "remote_ip", None) or None,
                    "client_name": getattr(stat, "client_name", None) or None,
                    "user_agent": getattr(stat, "user_agent", None) or None,
                })
        _stats_failed.discard(node_id)
        return node_id, params
    except Exception as exc:
        # A node the panel is not connected to is reported elsewhere.
        if node_id not in _stats_failed and not downtime.is_down(node_id):
            logger.warning(
                "[Node %s] No usage stats: %s", node_id,
                str(exc) or type(exc).__name__,
            )
        _stats_failed.add(node_id)
        return node_id, None


@dataclass
class UsageOutcome:
    """What the database pass of one tick leaves for the event loop.

    Pydantic models and plain values only: the session that produced them
    is closed by the time the loop reads this.
    """

    node_updates: list[tuple[int, dict]] = field(default_factory=list)
    notifications: list[tuple[UserNotification.Action, UserResponse]] = (
        field(default_factory=list)
    )
    details: str = ""


def store_usages(
    api_params: dict[int, list[dict]], coefficients: dict[int, float]
) -> UsageOutcome:
    """Write one tick of node stats to the database.

    Blocking: runs in a worker thread, never on the event loop. Split into
    short DB sessions per phase to avoid holding connections for the
    entire duration of the task (which caused 15+ second holds).

    ``coefficients`` maps node id to its ``usage_coefficient``; a node
    missing from it counts at 1.
    """
    outcome = UsageOutcome()

    # Orphan uids poison every phase below (device rows, usage logs and
    # the traffic UPDATE all key on users.id), so weed them out first.
    with GetDB() as db:
        api_params = drop_unknown_users(db, api_params)

    users_usage = defaultdict(int)
    bucket_start = datetime.utcnow()
    node_usages: dict[int, int] = {}

    # Phase 1: Device tracking — one short session PER NODE so the
    # connection returns to the pool between nodes.
    phase1_t0 = time.monotonic()
    for node_id, params in api_params.items():
        coefficient = coefficients.get(node_id, 1)
        node_usage = 0
        node_tracked = 0

        with GetDB() as db:
            for param in params:
                users_usage[param["uid"]] += int(param["value"] * coefficient)
                node_usage += param["value"]

                if param.get("remote_ip"):
                    try:
                        device_id, _ = track_user_connection(
                            db=db,
                            user_id=param["uid"],
                            node_id=node_id,
                            remote_ip=param["remote_ip"],
                            client_name=param.get("client_name"),
                            user_agent=param.get("user_agent"),
                            upload_bytes=param.get("uplink", 0),
                            download_bytes=param.get("downlink", param["value"]),
                            bucket_start=bucket_start,
                            auto_commit=False,
                        )
                        if device_id:
                            node_tracked += 1
                    except Exception as e:
                        logger.warning(f"[Node {node_id}] Failed to track device for user {param['uid']}: {e}")

            node_usages[node_id] = node_usage
            # One dict store, like every touch of that dict by the silence
            # monitor on the loop; the GIL keeps each of them whole.
            record_node_activity(node_id, had_traffic=bool(node_usage))
            db.commit()

        if params:
            tracking_rate = (node_tracked / len(params)) * 100 if node_tracked else 0
            if node_tracked == 0:
                logger.warning(
                    f"[Node {node_id}] Device tracking: 0/{len(params)} (0%). "
                    f"This node is NOT sending remote_ip data."
                )
            else:
                logger.debug(
                    f"[Node {node_id}] Device tracking: {node_tracked}/{len(params)} ({tracking_rate:.1f}%)"
                )

    phase1_dur = time.monotonic() - phase1_t0

    # Phase 2: Node stats + user usage logs — separate short session.
    phase2_t0 = time.monotonic()
    with GetDB() as db:
        record_all_node_stats(node_usages, db)
        db.commit()

        for node_id, params in api_params.items():
            record_user_usage_logs(
                params, node_id, coefficients.get(node_id, 1), db=db
            )
        db.commit()
    phase2_dur = time.monotonic() - phase2_t0

    users_usage = list(
        {"id": uid, "value": value} for uid, value in users_usage.items()
    )
    if not users_usage:
        outcome.details = (
            f"phase1={phase1_dur:.1f}s phase2={phase2_dur:.1f}s "
            f"nodes={len(api_params)} (no usage)"
        )
        return outcome

    # Phase 3: Update user traffic totals — separate short session.
    #
    # Hot path (runs every record_user_usages_interval seconds for ~all
    # online users). We avoid materialising full ORM ``User`` rows for the
    # whole batch: a full load eager-joins services and previously dragged in
    # correlated COUNT/SUM column-properties, pinning the DB. Instead we:
    #   1. read only (id, used_traffic, data_limit) to find who will cross
    #      their data limit on this tick;
    #   2. apply the bulk UPDATE for everyone;
    #   3. materialise ORM objects ONLY for the few users that just hit the
    #      limit (needed to push to marznode + notify).
    phase3_t0 = time.monotonic()
    with GetDB() as db:
        for user in data_usage_percent_reached(db, users_usage):
            outcome.notifications.append(
                (UserNotification.Action.reached_usage_percent, user)
            )

        usage_by_id = {u["id"]: u["value"] for u in users_usage}
        user_ids = list(usage_by_id.keys())

        pre_rows = db.execute(
            select(User.id, User.used_traffic, User.data_limit).where(
                and_(
                    User.id.in_(user_ids),
                    User.data_limit.isnot(None),
                )
            )
        ).all()
        newly_reached_ids = [
            uid
            for uid, used_traffic, data_limit in pre_rows
            if used_traffic < data_limit
            and used_traffic + usage_by_id.get(uid, 0) >= data_limit
        ]

        stmt = update(User).values(
            used_traffic=User.used_traffic + bindparam("value"),
            lifetime_used_traffic=User.lifetime_used_traffic
            + bindparam("value"),
            online_at=datetime.utcnow(),
        )

        db.execute(
            stmt, users_usage, execution_options={"synchronize_session": None}
        )
        db.commit()

        if newly_reached_ids:
            for user in db.query(User).filter(User.id.in_(newly_reached_ids)):
                if user.data_limit_reached:
                    outcome.node_updates.extend(
                        marznode.operations.plan_user_update(user, db=db)
                    )
                    outcome.notifications.append(
                        (
                            UserNotification.Action.data_limit_exhausted,
                            UserResponse.model_validate(user),
                        )
                    )
    phase3_dur = time.monotonic() - phase3_t0

    outcome.details = (
        f"phase1_devices={phase1_dur:.1f}s phase2_logs={phase2_dur:.1f}s "
        f"phase3_traffic={phase3_dur:.1f}s nodes={len(api_params)} users={len(users_usage)}"
    )
    return outcome


def _check_database() -> None:
    with GetDB() as db:
        db.execute(text("SELECT 1"))


async def record_user_usages():
    """Scheduler entry point: one tick, and a mark whether it got through.

    The mark is what ``usage_stall_monitor`` watches. A tick that raises is
    logged by the scheduler; its reason is kept for the alarm.
    """
    try:
        await _record_tick()
    except Exception as exc:
        usage_stall_monitor.note_failure(f"{type(exc).__name__}: {exc}")
        raise


async def _record_tick():
    """Collect the stats and store them.

    Stats are collected from the nodes on the event loop; the database
    pass (``store_usages``) runs in a worker thread. On prod it took
    0.5–1.8 s every tick, and on the loop it froze the whole API for that
    long. Node pushes and notifications it asks for go out from here,
    back on the loop.
    """
    from app.core.perf_logger import log_task_duration

    task_t0 = time.monotonic()

    # Asking a node for its stats resets them. With the database down the
    # answer would have nowhere to go; left on the node, it waits.
    await asyncio.to_thread(_check_database)

    results = await asyncio.gather(
        *[
            get_users_stats(node_id, node)
            for node_id, node in marznode.nodes.items()
        ]
    )
    answered = {n: params for n, params in results if params is not None}
    if results and not answered:
        usage_stall_monitor.note_failure("ни одна нода не отдала статистику")
        return
    api_params = {node_id: params or [] for node_id, params in results}
    coefficients = {
        node_id: node.usage_coefficient
        for node_id, node in marznode.node_registry.items()
    }
    stats_dur = time.monotonic() - task_t0

    outcome = await asyncio.to_thread(store_usages, api_params, coefficients)
    usage_stall_monitor.note_recorded()

    marznode.operations.send_user_update(outcome.node_updates)
    for action, user in outcome.notifications:
        fire_and_forget(notify(action=action, user=user))

    log_task_duration(
        "record_user_usages", time.monotonic() - task_t0,
        details=f"stats={stats_dur:.1f}s {outcome.details}",
    )
