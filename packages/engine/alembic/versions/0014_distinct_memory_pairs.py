"""remember which memory pairs were judged to state different facts

Revision ID: 0014_distinct_memory_pairs
Revises: 0013_bm25_hnsw
Create Date: 2026-12-28 14:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_distinct_memory_pairs"
down_revision: str | None = "0013_bm25_hnsw"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "distinct_memory_pairs",
        *(
            sa.Column(
                name,
                sa.String(length=80),
                sa.ForeignKey("memory_versions.id", ondelete="CASCADE"),
                primary_key=True,
            )
            for name in ("left_version_id", "right_version_id")
        ),
        sa.Column("judged_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            'left_version_id collate "C" < right_version_id collate "C"',
            name="ck_distinct_memory_pairs_order",
        ),
    )
    op.create_index(
        "ix_distinct_memory_pairs_right_version_id",
        "distinct_memory_pairs",
        ["right_version_id"],
    )


def downgrade() -> None:
    op.drop_table("distinct_memory_pairs")
