from datetime import datetime

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import and_, cast, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import MemoryStatus
from memrise.core.models import Scope, SimilarPair
from memrise.integrations.postgres.schema.models import (
    DistinctMemoryPairRow,
    MemoryRow,
    MemoryVersionRow,
)
from memrise.integrations.postgres.session import session_scope
from memrise.integrations.postgres.store.queries import (
    ACTIVE_ONLY,
    LIVE_STATUSES,
    is_live,
    owned_by,
)


class PostgresDuplicateRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def find_similar_pairs(
        self, *, scope: Scope, floor: float, limit: int
    ) -> list[SimilarPair]:
        """Compare every pair in the scope exactly, inside PostgreSQL.

        Materializing half-precision vectors once keeps them out of TOAST storage. Reading
        the full vectors again for each comparison would dominate the cost.
        """
        vectors = (
            select(
                MemoryVersionRow.id.collate("C").label("id"),
                MemoryVersionRow.embedding_model.label("model"),
                cast(MemoryVersionRow.embedding, HALFVEC(1024)).label("vector"),
            )
            .join(MemoryRow, MemoryRow.id == MemoryVersionRow.memory_id)
            .where(
                *owned_by(scope),
                *is_live(ACTIVE_ONLY),
                MemoryVersionRow.embedding.is_not(None),
            )
            .cte("vectors")
            .prefix_with("MATERIALIZED")
        )
        left, right = vectors.alias("left_vector"), vectors.alias("right_vector")
        distance = left.c.vector.cosine_distance(right.c.vector)
        statement = (
            select(
                left.c.id,
                right.c.id,
                (1.0 - distance).label("similarity"),
                DistinctMemoryPairRow.judged_at.is_not(None),
            )
            .join(
                right,
                and_(left.c.id < right.c.id, left.c.model.is_not_distinct_from(right.c.model)),
            )
            .outerjoin(
                DistinctMemoryPairRow,
                and_(
                    DistinctMemoryPairRow.left_version_id == left.c.id,
                    DistinctMemoryPairRow.right_version_id == right.c.id,
                ),
            )
            .where(distance <= 1.0 - floor)
            .order_by(distance, left.c.id, right.c.id)
            .limit(limit)
        )
        async with self._session_factory() as session:
            return [
                SimilarPair(left_id, right_id, float(similarity), known_distinct=known)
                for left_id, right_id, similarity, known in await session.execute(statement)
            ]

    async def save_distinct_pairs(self, pairs: list[tuple[str, str]], *, now: datetime) -> None:
        if not pairs:
            return
        # Python compares strings by code point, which is the order the table requires.
        ordered = {(min(pair), max(pair)) for pair in pairs}
        async with session_scope(self._session_factory) as session:
            await session.execute(
                insert(DistinctMemoryPairRow)
                .values(
                    [
                        {"left_version_id": left, "right_version_id": right, "judged_at": now}
                        for left, right in sorted(ordered)
                    ]
                )
                .on_conflict_do_nothing()
            )

    async def supersede_memories_as_duplicates(
        self,
        *,
        survivor_version_id: str,
        duplicate_version_ids: list[str],
        now: datetime,
    ) -> int:
        """Merge near-duplicate memories into a survivor by superseding them.

        Duplicates become SUPERSEDED with superseded_by pointing at the survivor,
        so they drop out of live retrieval while remaining fully auditable. Nothing
        is physically deleted, and the survivor is left untouched.
        """
        if not duplicate_version_ids:
            return 0
        async with session_scope(self._session_factory) as session:
            result = await session.execute(
                update(MemoryVersionRow)
                .where(
                    MemoryVersionRow.id.in_(duplicate_version_ids),
                    MemoryVersionRow.id != survivor_version_id,
                    MemoryVersionRow.status.in_(LIVE_STATUSES),
                )
                .values(
                    status=MemoryStatus.SUPERSEDED.value,
                    valid_until=now,
                    superseded_by_version_id=survivor_version_id,
                    updated_at=now,
                )
            )
            return int(getattr(result, "rowcount", 0) or 0)
