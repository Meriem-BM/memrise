"""drop the model_invocations table, which nothing ever wrote to

Revision ID: 0016_drop_model_invocations
Revises: 0015_episode_occurred_at
Create Date: 2026-12-28 20:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_drop_model_invocations"
down_revision: str | None = "0015_episode_occurred_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("model_invocations")


def downgrade() -> None:
    op.create_table(
        "model_invocations",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("purpose", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(128), nullable=False),
        sa.Column("model", sa.String(256), nullable=False),
        sa.Column("prompt_version", sa.String(128), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(64), nullable=False),
        sa.Column("error_code", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status in ('succeeded','failed','retryable')",
            name="ck_model_invocations_status",
        ),
    )
    op.create_index("ix_model_invocations_purpose", "model_invocations", ["purpose", "created_at"])
