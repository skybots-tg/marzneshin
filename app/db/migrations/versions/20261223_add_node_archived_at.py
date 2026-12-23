"""add nodes.archived_at (nodes gone for good, kept out of sight)

NULL is an ordinary node. Set and cleared by the panel itself, see
``app.services.node_archive``.

Revision ID: 20261223_node_archived_at
Revises: 20260616_node_coeff_zero
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op

revision = "20261223_node_archived_at"
down_revision = "20260616_node_coeff_zero"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("nodes", sa.Column("archived_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("nodes", "archived_at")
