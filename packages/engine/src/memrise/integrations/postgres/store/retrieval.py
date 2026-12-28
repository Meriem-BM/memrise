from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import FeedbackOutcome, MemoryStatus
from memrise.core.errors import MemoryVersionNotFoundError, RetrievalNotFoundError
from memrise.core.models import Feedback, RetrievalItem, RetrievalTrace
from memrise.core.time import utc_now
from memrise.integrations.postgres.schema.mappers import (
    retrieval_item_from_row,
    retrieval_trace_from_row,
)
from memrise.integrations.postgres.schema.models import (
    MemoryVersionRow,
    RetrievalFeedbackRow,
    RetrievalItemRow,
    RetrievalTraceRow,
)
from memrise.integrations.postgres.session import session_scope
from memrise.learning.apply import MemoryApplyService
from memrise.learning.lifecycle import HARMFUL_ARCHIVE_THRESHOLD


class PostgresRetrievalRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        apply_service: MemoryApplyService,
    ) -> None:
        self._session_factory = session_factory
        self._apply_service = apply_service

    async def save_retrieval_trace(
        self,
        trace: RetrievalTrace,
        items: list[RetrievalItem],
    ) -> None:
        async with session_scope(self._session_factory) as session:
            session.add(
                RetrievalTraceRow(
                    id=trace.id,
                    namespace_id=trace.namespace_id,
                    agent_id=trace.agent_id,
                    query=trace.query,
                    task_type=trace.task_type,
                    project_id=trace.project_id,
                    token_budget=trace.token_budget,
                    created_at=trace.created_at,
                )
            )
            await session.flush()
            for item in items:
                session.add(
                    RetrievalItemRow(
                        retrieval_id=item.retrieval_id,
                        memory_version_id=item.memory_version_id,
                        graph_edge_id=item.graph_edge_id,
                        source_type=item.source_type.value,
                        original_rank=item.original_rank,
                        final_rank=item.final_rank,
                        lexical_score=item.lexical_score,
                        semantic_score=item.semantic_score,
                        graph_score=item.graph_score,
                        usefulness_score=item.usefulness_score,
                        selected_for_context=item.selected_for_context,
                        token_count=item.token_count,
                    )
                )

    async def save_feedback(self, feedback: Feedback) -> float | None:
        async with session_scope(self._session_factory) as session:
            if await session.get(RetrievalTraceRow, feedback.retrieval_id) is None:
                raise RetrievalNotFoundError(feedback.retrieval_id)
            version: MemoryVersionRow | None = None
            if feedback.memory_version_id is not None:
                # Locked so concurrent feedback adds up instead of overwriting.
                version = await session.get(
                    MemoryVersionRow, feedback.memory_version_id, with_for_update=True
                )
                if version is None:
                    raise MemoryVersionNotFoundError(feedback.memory_version_id)
            session.add(
                RetrievalFeedbackRow(
                    id=feedback.id,
                    retrieval_id=feedback.retrieval_id,
                    memory_version_id=feedback.memory_version_id,
                    graph_edge_id=feedback.graph_edge_id,
                    outcome=feedback.outcome.value,
                    source=feedback.source.value,
                    confidence=feedback.confidence,
                    task_type=feedback.task_type,
                    created_at=feedback.created_at,
                )
            )
            if version is None:
                return None
            now = utc_now()
            score = self._apply_service.updated_usefulness_score(
                feedback=feedback,
                current_score=version.usefulness_score,
            )
            version.usefulness_score = score
            # Decay is measured from this timestamp, so fresh feedback starts undecayed.
            version.updated_at = now
            if (
                feedback.outcome == FeedbackOutcome.HARMFUL
                and score <= HARMFUL_ARCHIVE_THRESHOLD
                and version.status in (MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)
            ):
                version.status = MemoryStatus.EXPIRED.value
                version.valid_until = now
            return score

    async def retrieval_exists(self, retrieval_id: str) -> bool:
        async with self._session_factory() as session:
            return await session.get(RetrievalTraceRow, retrieval_id) is not None

    async def get_retrieval_items(self, retrieval_id: str) -> list[RetrievalItem]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(RetrievalItemRow).where(RetrievalItemRow.retrieval_id == retrieval_id)
                )
            ).all()
            return [retrieval_item_from_row(row) for row in rows]

    async def list_recent_retrievals(
        self, *, namespace_id: str, limit: int
    ) -> list[RetrievalTrace]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(RetrievalTraceRow)
                    .where(RetrievalTraceRow.namespace_id == namespace_id)
                    .order_by(RetrievalTraceRow.created_at.desc())
                    .limit(limit)
                )
            ).all()
            return [retrieval_trace_from_row(row) for row in rows]
