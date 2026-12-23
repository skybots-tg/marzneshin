"""What the archive reads from the database and what it changes there."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import Node, NodeUsage
from app.models.node import NodeStatus
from app.services import node_archive


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    for table in (Node.__table__, NodeUsage.__table__):
        table.create(engine)
    make = sessionmaker(engine)
    monkeypatch.setattr(node_archive, "GetDB", make)
    with make() as db:
        for node_id in (10, 14):
            db.add(Node(id=node_id, name=f"n{node_id}", address=f"192.0.2.{node_id}", port=1,
                        connection_backend="grpclib", status=NodeStatus.unhealthy,
                        created_at=datetime(2026, 1, 1)))
        db.commit()
        yield db


def _hour(node_id, when, used):
    return NodeUsage(node_id=node_id, created_at=when, uplink=used, downlink=used)


def test_life_is_the_last_hour_with_traffic_or_the_day_it_was_added(session):
    session.add_all([
        _hour(14, datetime(2026, 12, 1, 5), 10),
        _hour(14, datetime(2026, 12, 2, 5), 0),     # rows are written for silence too
    ])
    session.commit()
    alive = node_archive.last_seen_alive({10, 14, 99})
    assert alive == {10: 1767225600.0, 14: 1796101200.0}


def test_archive_and_back(session):
    node_archive.archive([10])
    assert node_archive.archived_ids() == {10}
    session.expire_all()
    assert session.get(Node, 10).status == NodeStatus.unhealthy, "only the mark changes"
    node_archive.restore([10])
    assert node_archive.archived_ids() == set()
