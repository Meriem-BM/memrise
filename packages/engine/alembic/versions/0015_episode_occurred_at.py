"""record when an episode happened, separately from when it was stored

Revision ID: 0015_episode_occurred_at
Revises: 0014_distinct_memory_pairs
Create Date: 2026-12-28 18:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_episode_occurred_at"
down_revision: str | None = "0014_distinct_memory_pairs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Null means the caller gave no date, so the storage time is the best one known.
    op.add_column("episodes", sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("episodes", "occurred_at")
