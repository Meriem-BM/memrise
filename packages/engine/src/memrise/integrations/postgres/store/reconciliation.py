from datetime import datetime

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.consolidation.duplicates import MERGE_SIMILARITY_THRESHOLD
from memrise.core.enums import MemoryStatus
from memrise.core.models import ApplyCandidateOutcome, CanonicalMemory, Scope
from memrise.core.text import normalize_lookup
from memrise.core.time import utc_now
from memrise.integrations.postgres.schema.mappers import canonical_from_rows
from memrise.integrations.postgres.schema.models import (
    MemoryRow,
    MemorySourceRow,
    MemoryVersionRow,
)
from memrise.integrations.postgres.session import session_scope
from memrise.integrations.postgres.store.queries import (
    fetch_memories,
    find_current_memory,
    is_live,
    named,
    owned_by,
    select_memories,
)
from memrise.integrations.postgres.store.version_changes import (
    link_replacement,
    retire_live_versions,
)
from memrise.learning.apply import MemoryApplyService, NewVersionPlan, ReinforcePlan
from memrise.learning.reconciliation import (
    candidate_has_explicit_change,
    restates_neighbour,
    same_memory_value,
)
from memrise.ports.providers import EmbeddingVector, ExtractedMemoryCandidate
from memrise.write.extraction_validation import embedding_text_for_candidate

HISTORICAL_STATUSES = (
    MemoryStatus.SUPERSEDED.value,
    MemoryStatus.EXPIRED.value,
    MemoryStatus.DELETED.value,
)
NEIGHBOUR_LIMIT = 5


class PostgresReconciliationRepository:
    """Applies one candidate to memory in a single transaction."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        apply_service: MemoryApplyService,
    ) -> None:
        self._session_factory = session_factory
        self._apply_service = apply_service

    async def apply_candidate(
        self,
        *,
        scope: Scope,
        candidate: ExtractedMemoryCandidate,
        source_episode_ids: list[str],
        embedding: EmbeddingVector,
        explicit: bool = False,
        occurred_at: datetime | None = None,
    ) -> ApplyCandidateOutcome:
        now = utc_now()
        subject, key = candidate.subject, candidate.key
        async with session_scope(self._session_factory) as session:
            await _lock_identity(session, scope=scope, subject=subject, key=key)
            existing = await find_current_memory(session, scope=scope, subject=subject, key=key)
            if (
                not explicit
                and existing is not None
                and not same_memory_value(existing, candidate)
                and not candidate_has_explicit_change(candidate)
                and await _repeats_history(session, scope=scope, candidate=candidate)
            ):
                return ApplyCandidateOutcome(skip_reason="reconcile:historical_duplicate")

            restates_existing = False
            if existing is None and not explicit:
                existing = await _find_restated_neighbour(
                    session, scope=scope, candidate=candidate, embedding=embedding
                )
                restates_existing = existing is not None
            if existing is None:
                existing = await _find_latest_version(
                    session, scope=scope, subject=subject, key=key
                )

            plan = self._apply_service.plan_candidate(
                scope=scope,
                candidate=candidate,
                existing=existing,
                source_episode_ids=source_episode_ids,
                embedding=embedding,
                now=now,
                latest_version_number=await _latest_version_number(session, existing),
                restates_existing=restates_existing,
                explicit=explicit,
                occurred_at=occurred_at,
            )
            if plan is None:
                return ApplyCandidateOutcome(
                    skip_reason=self._apply_service.noop_skip_reason(
                        candidate=candidate, existing=existing, now=now, explicit=explicit
                    ),
                )
            if plan.reinforce is not None and existing is not None:
                await _reinforce(session, plan.reinforce, now=now)
                # The reinforced memory may have another subject and key than the candidate.
                return ApplyCandidateOutcome(
                    memory=await find_current_memory(
                        session,
                        scope=scope,
                        subject=existing.identity.subject,
                        key=existing.identity.key,
                    )
                )
            if plan.new_version is None:
                return ApplyCandidateOutcome(skip_reason="reconcile:noop")
            return await self._insert_version(
                session,
                plan.new_version,
                scope=scope,
                existing=existing,
                embedding=embedding,
                now=now,
            )

    async def _insert_version(
        self,
        session: AsyncSession,
        plan: NewVersionPlan,
        *,
        scope: Scope,
        existing: CanonicalMemory | None,
        embedding: EmbeddingVector,
        now: datetime,
    ) -> ApplyCandidateOutcome:
        candidate = plan.candidate
        if existing is None:
            memory_row = MemoryRow(
                id=plan.memory_id,
                namespace_id=scope.namespace_id,
                agent_id=scope.agent_id,
                user_id=scope.user_id,
                project_id=scope.project_id,
                type=candidate.type.value,
                subject=candidate.subject,
                key=candidate.key,
                normalized_subject=normalize_lookup(candidate.subject),
                normalized_key=normalize_lookup(candidate.key),
                created_at=now,
            )
            session.add(memory_row)
            await session.flush()
        else:
            memory_row = await session.get(MemoryRow, existing.identity.id)
            if memory_row is None:
                return ApplyCandidateOutcome(skip_reason="reconcile:deleted")

        # Before the insert: only one version of a memory may be active.
        retired_ids: list[str] = []
        if plan.supersede_existing_status == MemoryStatus.SUPERSEDED:
            retired_ids = await retire_live_versions(
                session,
                memory_id=memory_row.id,
                keep_id=None,
                now=now,
                ended_at=plan.valid_from,
            )
        elif plan.supersede_existing_status == MemoryStatus.CONTESTED:
            await session.execute(
                update(MemoryVersionRow)
                .where(MemoryVersionRow.id == plan.supersede_existing_version_id)
                .values(status=MemoryStatus.CONTESTED.value, updated_at=now)
            )
        version_row = MemoryVersionRow(
            id=self._apply_service.new_version_id(),
            memory_id=memory_row.id,
            version_number=plan.version_number,
            content=candidate.content,
            structured_value=dict(candidate.structured_value),
            applicability=dict(candidate.applicability),
            status=plan.new_version_status.value,
            confidence=candidate.confidence,
            importance=candidate.importance,
            criticality=candidate.criticality.value,
            usefulness_score=0.5,
            valid_from=plan.valid_from,
            valid_until=plan.valid_until,
            supersedes_version_id=plan.supersedes_version_id,
            embedding=embedding.values,
            embedding_model=embedding.model,
            embedding_dimensions=embedding.dimensions,
            embedding_text=embedding_text_for_candidate(candidate),
            search_text=candidate.search_text,
            created_at=now,
            updated_at=now,
        )
        session.add(version_row)
        await session.flush()
        await link_replacement(session, retired_ids, replacement_id=version_row.id)
        session.add_all(
            MemorySourceRow(
                memory_version_id=version_row.id, episode_id=episode_id, relation="derived_from"
            )
            for episode_id in plan.source_episode_ids
        )
        await session.flush()
        return ApplyCandidateOutcome(memory=canonical_from_rows(memory_row, version_row))


async def _lock_identity(session: AsyncSession, *, scope: Scope, subject: str, key: str) -> None:
    """Serialize writers of one logical memory until the transaction ends."""
    lock_key = ":".join(
        [
            scope.namespace_id,
            scope.agent_id,
            scope.user_id or "",
            scope.project_id or "",
            normalize_lookup(subject),
            normalize_lookup(key),
        ]
    )
    await session.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": lock_key},
    )


async def _repeats_history(
    session: AsyncSession, *, scope: Scope, candidate: ExtractedMemoryCandidate
) -> bool:
    history = await fetch_memories(
        session,
        select_memories().where(
            *owned_by(scope),
            *named(candidate.subject, candidate.key),
            MemoryVersionRow.status.in_(HISTORICAL_STATUSES),
        ),
    )
    return any(same_memory_value(memory, candidate) for memory in history)


async def _find_restated_neighbour(
    session: AsyncSession,
    *,
    scope: Scope,
    candidate: ExtractedMemoryCandidate,
    embedding: EmbeddingVector,
) -> CanonicalMemory | None:
    """A live memory under another subject/key that already says the same thing.

    Extraction names keys inconsistently ("package_manager", "preferred_package_manager"),
    so restatements would pile up if only the candidate's own identity were compared.
    """
    if not embedding.values:
        return None
    distance = MemoryVersionRow.embedding.cosine_distance(embedding.values)
    neighbours = await fetch_memories(
        session,
        select_memories()
        .where(
            *owned_by(scope),
            *is_live(),
            or_(
                MemoryRow.normalized_subject != normalize_lookup(candidate.subject),
                MemoryRow.normalized_key != normalize_lookup(candidate.key),
            ),
            MemoryVersionRow.embedding.is_not(None),
            or_(
                MemoryVersionRow.embedding_model.is_(None),
                MemoryVersionRow.embedding_model == embedding.model,
            ),
            distance <= 1.0 - MERGE_SIMILARITY_THRESHOLD,
        )
        .order_by(distance)
        .limit(NEIGHBOUR_LIMIT),
    )
    return next((item for item in neighbours if restates_neighbour(item, candidate)), None)


async def _find_latest_version(
    session: AsyncSession, *, scope: Scope, subject: str, key: str
) -> CanonicalMemory | None:
    """The newest version in any status, so a returning fact continues its history."""
    found = await fetch_memories(
        session,
        select_memories()
        .where(*owned_by(scope), *named(subject, key))
        .order_by(MemoryVersionRow.version_number.desc())
        .limit(1),
    )
    return found[0] if found else None


async def _latest_version_number(session: AsyncSession, existing: CanonicalMemory | None) -> int:
    if existing is None:
        return 0
    latest = await session.scalar(
        select(func.max(MemoryVersionRow.version_number)).where(
            MemoryVersionRow.memory_id == existing.identity.id
        )
    )
    return latest or 0


async def _reinforce(session: AsyncSession, plan: ReinforcePlan, *, now: datetime) -> None:
    await session.execute(
        update(MemoryVersionRow)
        .where(MemoryVersionRow.id == plan.version_id)
        .values(usefulness_score=plan.usefulness_score, confidence=plan.confidence, updated_at=now)
    )
    for episode_id in plan.source_episode_ids:
        await session.merge(
            MemorySourceRow(
                memory_version_id=plan.version_id, episode_id=episode_id, relation="reinforced_by"
            )
        )
