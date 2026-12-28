from datetime import datetime, timedelta

from sqlalchemy import extract, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import MemoryStatus
from memrise.core.models import Scope
from memrise.integrations.postgres.schema.models import MemoryRow, MemoryVersionRow
from memrise.integrations.postgres.session import session_scope
from memrise.integrations.postgres.store.queries import LIVE_STATUSES, is_live
from memrise.integrations.postgres.store.version_changes import (
    link_replacement,
    retire_live_versions,
)
from memrise.learning.lifecycle import LiveVersion, contest_winner


class PostgresMemoryLifecycleRepository:
    """Periodic sweeps over every scope."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def expire_due_memories(self, *, now: datetime) -> int:
        async with session_scope(self._session_factory) as session:
            result = await session.execute(
                update(MemoryVersionRow)
                .where(
                    MemoryVersionRow.status.in_(LIVE_STATUSES),
                    MemoryVersionRow.valid_until.is_not(None),
                    MemoryVersionRow.valid_until <= now,
                )
                .values(status=MemoryStatus.EXPIRED.value, updated_at=now)
            )
            return int(getattr(result, "rowcount", 0) or 0)

    async def decay_usefulness(
        self,
        *,
        now: datetime,
        half_life_days: float,
        min_elapsed_seconds: int,
    ) -> int:
        cutoff = now - timedelta(seconds=min_elapsed_seconds)
        elapsed_seconds = extract("epoch", now - MemoryVersionRow.updated_at)
        factor = func.power(0.5, elapsed_seconds / (half_life_days * 86_400.0))
        async with session_scope(self._session_factory) as session:
            result = await session.execute(
                update(MemoryVersionRow)
                .where(
                    MemoryVersionRow.status.in_(LIVE_STATUSES),
                    MemoryVersionRow.updated_at <= cutoff,
                    func.abs(MemoryVersionRow.usefulness_score - 0.5) > 0.0001,
                )
                .values(
                    usefulness_score=0.5 + (MemoryVersionRow.usefulness_score - 0.5) * factor,
                    updated_at=now,
                )
            )
            return int(getattr(result, "rowcount", 0) or 0)

    async def resolve_contested(self, *, now: datetime, margin: float) -> int:
        async with session_scope(self._session_factory) as session:
            contested = select(MemoryVersionRow.memory_id).where(
                MemoryVersionRow.status == MemoryStatus.CONTESTED.value
            )
            rows = (
                await session.execute(
                    select(
                        MemoryVersionRow.memory_id,
                        MemoryVersionRow.id,
                        MemoryVersionRow.version_number,
                        MemoryVersionRow.status,
                        MemoryVersionRow.usefulness_score + MemoryVersionRow.confidence,
                    )
                    .where(
                        MemoryVersionRow.memory_id.in_(contested),
                        MemoryVersionRow.status.in_(LIVE_STATUSES),
                    )
                    .with_for_update()
                )
            ).all()
            by_memory: dict[str, list[LiveVersion]] = {}
            for memory_id, version_id, number, status, strength in rows:
                by_memory.setdefault(memory_id, []).append(
                    LiveVersion(version_id, number, MemoryStatus(status), strength)
                )
            resolved = 0
            for memory_id, versions in by_memory.items():
                winner_id = contest_winner(versions, margin=margin)
                if winner_id is None:
                    continue
                retired_ids = await retire_live_versions(
                    session, memory_id=memory_id, keep_id=winner_id, now=now
                )
                await link_replacement(session, retired_ids, replacement_id=winner_id)
                await session.execute(
                    update(MemoryVersionRow)
                    .where(MemoryVersionRow.id == winner_id)
                    .values(
                        status=MemoryStatus.ACTIVE.value,
                        superseded_by_version_id=None,
                        updated_at=now,
                    )
                )
                resolved += 1
            return resolved

    async def list_active_scopes(self) -> list[Scope]:
        """Distinct scopes that currently hold live memories, for per-scope sweeps."""
        async with self._session_factory() as session:
            rows = await session.execute(
                select(
                    MemoryRow.namespace_id,
                    MemoryRow.agent_id,
                    MemoryRow.user_id,
                    MemoryRow.project_id,
                )
                .join(MemoryVersionRow, MemoryVersionRow.memory_id == MemoryRow.id)
                .where(*is_live())
                .distinct()
            )
            return [Scope(*row) for row in rows]
