from sqlalchemy import func, or_, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import Criticality
from memrise.core.models import CanonicalMemory, Scope
from memrise.core.text import search_terms
from memrise.integrations.postgres.schema.mappers import canonical_from_rows
from memrise.integrations.postgres.schema.models import MemoryRow, MemoryVersionRow
from memrise.integrations.postgres.store.queries import (
    fetch_memories,
    is_live,
    select_memories,
    visible_to,
)
from memrise.ports.providers import EmbeddingVector

_STRONGEST_FIRST = (
    (MemoryVersionRow.usefulness_score + MemoryVersionRow.confidence).desc(),
    MemoryVersionRow.updated_at.desc(),
)


class PostgresSearchRepository:
    """Bounded candidate lookups, one per retrieval channel."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        hnsw_iterative_scan: str = "relaxed_order",
        hnsw_ef_search: int = 100,
    ) -> None:
        if hnsw_iterative_scan not in {"off", "strict_order", "relaxed_order"}:
            raise ValueError(f"unsupported HNSW iterative scan mode: {hnsw_iterative_scan}")
        if hnsw_ef_search < 1:
            raise ValueError("HNSW ef_search must be positive")
        self._session_factory = session_factory
        self._hnsw_iterative_scan = hnsw_iterative_scan
        self._hnsw_ef_search = hnsw_ef_search

    async def list_critical_memories(self, *, scope: Scope, limit: int) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await fetch_memories(
                session,
                select_memories()
                .where(
                    *visible_to(scope),
                    *is_live(),
                    MemoryVersionRow.criticality == Criticality.MUST_INCLUDE.value,
                )
                .order_by(*_STRONGEST_FIRST)
                .limit(limit),
            )

    async def search_structured(
        self, *, scope: Scope, query: str, limit: int
    ) -> list[CanonicalMemory]:
        """Memories whose normalized subject or key contains a query term.

        Exact structured scoring stays in the read service; this only bounds the pool.
        """
        patterns = [f"%{_escape_like(term)}%" for term in search_terms(query) if term]
        if not patterns:
            return []
        matches = [
            column.like(pattern, escape="\\")
            for pattern in patterns
            for column in (MemoryRow.normalized_subject, MemoryRow.normalized_key)
        ]
        async with self._session_factory() as session:
            return await fetch_memories(
                session,
                select_memories()
                .where(*visible_to(scope), *is_live(), or_(*matches))
                .order_by(*_STRONGEST_FIRST)
                .limit(limit),
            )

    async def search_lexical(
        self, *, scope: Scope, query: str, limit: int
    ) -> list[tuple[CanonicalMemory, float]]:
        lexical_text = (
            func.coalesce(MemoryVersionRow.content, "")
            .op("||")(" ")
            .op("||")(func.coalesce(MemoryVersionRow.search_text, ""))
        )
        # BM25 distances are negative, and the most negative one is the best match.
        rank = lexical_text.op("<@>")(func.to_bm25query(query, "ix_memory_versions_lexical_bm25"))
        async with self._session_factory() as session:
            rows = await session.execute(
                select_memories(rank.label("rank"))
                .where(*visible_to(scope), *is_live(), rank < 0)
                .order_by(rank.asc())
                .limit(limit)
            )
            return [
                (canonical_from_rows(memory, version), -float(score))
                for memory, version, score in rows
            ]

    async def search_semantic(
        self, *, scope: Scope, embedding: EmbeddingVector, limit: int
    ) -> list[tuple[CanonicalMemory, float]]:
        if not embedding.values:
            return []
        distance = MemoryVersionRow.embedding.cosine_distance(embedding.values)
        async with self._session_factory() as session:
            await session.execute(
                text(f"SET LOCAL hnsw.iterative_scan = '{self._hnsw_iterative_scan}'")
            )
            await session.execute(text(f"SET LOCAL hnsw.ef_search = {self._hnsw_ef_search:d}"))
            rows = await session.execute(
                select_memories(distance.label("distance"))
                .where(
                    *visible_to(scope),
                    *is_live(),
                    MemoryVersionRow.embedding.is_not(None),
                    or_(
                        MemoryVersionRow.embedding_model.is_(None),
                        MemoryVersionRow.embedding_model == embedding.model,
                    ),
                )
                .order_by(distance)
                .limit(limit)
            )
            return [
                (canonical_from_rows(memory, version), max(0.0, 1.0 - float(score)))
                for memory, version, score in rows
            ]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
