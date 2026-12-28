from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.models import CanonicalMemory, MemorySource, Scope
from memrise.integrations.postgres.schema.models import (
    MemoryRow,
    MemorySourceRow,
    MemoryVersionRow,
)
from memrise.integrations.postgres.store.queries import (
    ACTIVE_ONLY,
    LIVE_STATUSES,
    fetch_memories,
    find_current_memory,
    is_live,
    select_memories,
    visible_to,
)


class PostgresMemoryRepository:
    """Direct reads of memories by scope or identity."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def list_active_memories(
        self,
        *,
        scope: Scope,
        include_contested: bool = False,
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await fetch_memories(
                session,
                select_memories().where(
                    *visible_to(
                        scope, any_user=user_id_is_wildcard, any_project=project_id_is_wildcard
                    ),
                    *is_live(LIVE_STATUSES if include_contested else ACTIVE_ONLY),
                ),
            )

    async def get_memories_by_version_ids(
        self,
        *,
        scope: Scope,
        version_ids: list[str],
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        """Live versions among ``version_ids`` that the scope may see."""
        if not version_ids:
            return []
        async with self._session_factory() as session:
            return await fetch_memories(
                session,
                select_memories().where(
                    *visible_to(
                        scope, any_user=user_id_is_wildcard, any_project=project_id_is_wildcard
                    ),
                    *is_live(),
                    MemoryVersionRow.id.in_(version_ids),
                ),
            )

    async def list_memory_history(self, memory_id: str) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await fetch_memories(
                session,
                select_memories()
                .where(MemoryRow.id == memory_id)
                .order_by(MemoryVersionRow.version_number),
            )

    async def find_current_memory(
        self, *, scope: Scope, subject: str, key: str
    ) -> CanonicalMemory | None:
        async with self._session_factory() as session:
            return await find_current_memory(session, scope=scope, subject=subject, key=key)

    async def get_memory_version_by_id(self, memory_version_id: str) -> CanonicalMemory | None:
        async with self._session_factory() as session:
            found = await fetch_memories(
                session, select_memories().where(MemoryVersionRow.id == memory_version_id)
            )
            return found[0] if found else None

    async def list_memory_sources(self, memory_version_id: str) -> list[MemorySource]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(MemorySourceRow).where(
                        MemorySourceRow.memory_version_id == memory_version_id
                    )
                )
            ).all()
            return [
                MemorySource(
                    memory_version_id=row.memory_version_id,
                    episode_id=row.episode_id,
                    relation=row.relation,
                )
                for row in rows
            ]
