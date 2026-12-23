"""Nodes that have been gone for good, put out of sight without being deleted.

``nodes.archived_at`` is set and cleared by ``app.tasks.node_health_monitor``
and by nobody else. An archived node keeps its row, its hosts and its place in
the registry: the panel goes on trying to connect, and a node that answers comes
back by itself. What the archive takes away is the noise -- reminders, the red
badge in the list, the count of unhealthy nodes.

Same rule and same term as the server archive in vpn_project
(``services/server_archive.py``): nothing a subscriber can still see goes in.
"""

from datetime import datetime, timezone

from sqlalchemy import func

from app.db import GetDB
from app.db.models import Node, NodeUsage

ARCHIVE_AFTER = 14 * 24 * 3600


def _timestamp(value: datetime | None) -> float:
    return value.replace(tzinfo=timezone.utc).timestamp() if value else 0.0


def archived_ids() -> set[int]:
    with GetDB() as db:
        rows = db.query(Node.id).filter(Node.archived_at.isnot(None)).all()
    return {row[0] for row in rows}


def last_seen_alive(node_ids) -> dict[int, float]:
    """Unix time of the last sign of life the database has for each node.

    The last hour with traffic; none in the hourly table, which holds a month,
    leaves the day the node was added.
    """
    with GetDB() as db:
        traffic = dict(
            db.query(NodeUsage.node_id, func.max(NodeUsage.created_at))
            .filter(NodeUsage.node_id.in_(list(node_ids)),
                    NodeUsage.uplink + NodeUsage.downlink > 0)
            .group_by(NodeUsage.node_id).all()
        )
        created = dict(
            db.query(Node.id, Node.created_at).filter(Node.id.in_(list(node_ids))).all()
        )
    return {
        node_id: max(_timestamp(added), _timestamp(traffic.get(node_id)))
        for node_id, added in created.items()
    }


def _mark(node_ids, when: datetime | None) -> None:
    with GetDB() as db:
        db.query(Node).filter(Node.id.in_(list(node_ids))).update(
            {Node.archived_at: when}, synchronize_session=False
        )
        db.commit()


def archive(node_ids) -> None:
    _mark(node_ids, datetime.now(timezone.utc).replace(tzinfo=None))


def restore(node_ids) -> None:
    _mark(node_ids, None)
