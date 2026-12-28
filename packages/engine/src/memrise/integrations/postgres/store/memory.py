from datetime import datetime, timedelta

from sqlalchemy import extract, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.consolidation.duplicates import MERGE_SIMILARITY_THRESHOLD
from memrise.core.enums import MemoryStatus
from memrise.core.models import (
    ApplyCandidateOutcome,
    CanonicalMemory,
    MemorySource,
    Scope,
)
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
    find_current_memory_in_session,
    find_latest_memory_in_session,
    find_matching_historical_memory_in_session,
    find_similar_neighbours_in_session,
    get_memories_by_version_ids_in_session,
    list_active_scopes_in_session,
    list_critical_memories_in_session,
    lock_logical_memory_in_session,
    search_lexical_in_session,
    search_semantic_in_session,
    search_structured_in_session,
)
from memrise.learning.apply import MemoryApplyService
from memrise.learning.lifecycle import LiveVersion, contest_winner
from memrise.learning.reconciliation import (
    candidate_has_explicit_change,
    restates_neighbour,
    same_memory_value,
)
from memrise.ports.providers import EmbeddingVector, ExtractedMemoryCandidate
from memrise.write.extraction_validation import embedding_text_for_candidate

LIVE_STATUSES = (MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)


class PostgresMemoryRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        apply_service: MemoryApplyService,
        hnsw_iterative_scan: str = "relaxed_order",
        hnsw_ef_search: int = 100,
    ) -> None:
        self._session_factory = session_factory
        self._apply_service = apply_service
        self._hnsw_iterative_scan = hnsw_iterative_scan
        self._hnsw_ef_search = hnsw_ef_search

    async def list_active_memories(
        self,
        *,
        scope: Scope,
        include_contested: bool = False,
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        statuses = [MemoryStatus.ACTIVE.value]
        if include_contested:
            statuses.append(MemoryStatus.CONTESTED.value)
        now = utc_now()
        filters = [
            MemoryRow.namespace_id == scope.namespace_id,
            MemoryRow.agent_id == scope.agent_id,
            MemoryVersionRow.status.in_(statuses),
            MemoryVersionRow.valid_from <= now,
            or_(MemoryVersionRow.valid_until.is_(None), MemoryVersionRow.valid_until > now),
        ]
        if not user_id_is_wildcard:
            filters.append(or_(MemoryRow.user_id.is_(None), MemoryRow.user_id == scope.user_id))
        if not project_id_is_wildcard:
            filters.append(
                or_(MemoryRow.project_id.is_(None), MemoryRow.project_id == scope.project_id)
            )
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(MemoryRow, MemoryVersionRow)
                    .join(MemoryVersionRow, MemoryVersionRow.memory_id == MemoryRow.id)
                    .where(*filters)
                )
            ).all()
            return [canonical_from_rows(memory, version) for memory, version in rows]

    async def expire_due_memories(self, *, now: datetime) -> int:
        async with session_scope(self._session_factory) as session:
            result = await session.execute(
                update(MemoryVersionRow)
                .where(
                    MemoryVersionRow.status.in_(
                        [MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value]
                    ),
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
                    MemoryVersionRow.status.in_(
                        [MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value]
                    ),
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
                retired_ids = await _retire_live_versions(
                    session, memory_id=memory_id, keep_id=winner_id, now=now
                )
                await _link_replacement(session, retired_ids, replacement_id=winner_id)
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
        async with self._session_factory() as session:
            return await list_active_scopes_in_session(session)

    async def list_critical_memories(
        self,
        *,
        scope: Scope,
        limit: int,
    ) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await list_critical_memories_in_session(session, scope=scope, limit=limit)

    async def search_structured(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await search_structured_in_session(
                session, scope=scope, query=query, limit=limit
            )

    async def get_memories_by_version_ids(
        self,
        *,
        scope: Scope,
        version_ids: list[str],
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            return await get_memories_by_version_ids_in_session(
                session,
                scope=scope,
                version_ids=version_ids,
                any_user=user_id_is_wildcard,
                any_project=project_id_is_wildcard,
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
                    MemoryVersionRow.status.in_(
                        [MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value]
                    ),
                )
                .values(
                    status=MemoryStatus.SUPERSEDED.value,
                    valid_until=now,
                    superseded_by_version_id=survivor_version_id,
                    updated_at=now,
                )
            )
            return int(getattr(result, "rowcount", 0) or 0)

    async def search_lexical(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]:
        async with self._session_factory() as session:
            return await search_lexical_in_session(session, scope=scope, query=query, limit=limit)

    async def search_semantic(
        self,
        *,
        scope: Scope,
        embedding: EmbeddingVector,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]:
        async with self._session_factory() as session:
            return await search_semantic_in_session(
                session,
                scope=scope,
                embedding=embedding,
                limit=limit,
                iterative_scan=self._hnsw_iterative_scan,
                ef_search=self._hnsw_ef_search,
            )

    async def list_memory_history(self, memory_id: str) -> list[CanonicalMemory]:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(MemoryRow, MemoryVersionRow)
                    .join(MemoryVersionRow, MemoryVersionRow.memory_id == MemoryRow.id)
                    .where(MemoryRow.id == memory_id)
                    .order_by(MemoryVersionRow.version_number)
                )
            ).all()
            return [canonical_from_rows(memory, version) for memory, version in rows]

    async def find_current_memory(
        self,
        *,
        scope: Scope,
        subject: str,
        key: str,
    ) -> CanonicalMemory | None:
        async with self._session_factory() as session:
            return await find_current_memory_in_session(
                session,
                scope=scope,
                subject=subject,
                key=key,
                include_contested=True,
            )

    async def get_memory_version_by_id(self, memory_version_id: str) -> CanonicalMemory | None:
        async with self._session_factory() as session:
            version_row = await session.get(MemoryVersionRow, memory_version_id)
            if version_row is None:
                return None
            memory_row = await session.get(MemoryRow, version_row.memory_id)
            if memory_row is None:
                return None
            return canonical_from_rows(memory_row, version_row)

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

    async def apply_candidate(
        self,
        *,
        scope: Scope,
        candidate: ExtractedMemoryCandidate,
        source_episode_ids: list[str],
        embedding: EmbeddingVector,
        explicit: bool = False,
    ) -> ApplyCandidateOutcome:
        now = utc_now()
        async with session_scope(self._session_factory) as session:
            await lock_logical_memory_in_session(
                session,
                scope=scope,
                subject=candidate.subject,
                key=candidate.key,
            )
            existing = await find_current_memory_in_session(
                session,
                scope=scope,
                subject=candidate.subject,
                key=candidate.key,
                include_contested=True,
            )
            if (
                not explicit
                and existing is not None
                and not same_memory_value(existing, candidate)
                and not candidate_has_explicit_change(candidate)
            ):
                historical_duplicate = await find_matching_historical_memory_in_session(
                    session,
                    scope=scope,
                    candidate=candidate,
                )
                if historical_duplicate is not None:
                    return ApplyCandidateOutcome(
                        skip_reason="reconcile:historical_duplicate",
                    )
            restates_existing = False
            if existing is None and not explicit:
                neighbours = await find_similar_neighbours_in_session(
                    session,
                    scope=scope,
                    subject=candidate.subject,
                    key=candidate.key,
                    embedding=embedding,
                    threshold=MERGE_SIMILARITY_THRESHOLD,
                )
                existing = next(
                    (item for item in neighbours if restates_neighbour(item, candidate)), None
                )
                restates_existing = existing is not None
            if existing is None:
                existing = await find_latest_memory_in_session(
                    session,
                    scope=scope,
                    subject=candidate.subject,
                    key=candidate.key,
                )
            latest_version_number = 0
            if existing is not None:
                latest_version_number = await session.scalar(
                    select(func.max(MemoryVersionRow.version_number)).where(
                        MemoryVersionRow.memory_id == existing.identity.id
                    )
                )
            plan = self._apply_service.plan_candidate(
                scope=scope,
                candidate=candidate,
                existing=existing,
                source_episode_ids=source_episode_ids,
                embedding=embedding,
                now=now,
                latest_version_number=latest_version_number or 0,
                restates_existing=restates_existing,
                explicit=explicit,
            )
            if plan is None:
                return ApplyCandidateOutcome(
                    skip_reason=self._apply_service.noop_skip_reason(
                        candidate=candidate,
                        existing=existing,
                        now=now,
                    ),
                )
            if plan.reinforce is not None:
                reinforce = plan.reinforce
                await session.execute(
                    update(MemoryVersionRow)
                    .where(MemoryVersionRow.id == reinforce.version_id)
                    .values(
                        usefulness_score=reinforce.usefulness_score,
                        confidence=reinforce.confidence,
                        updated_at=now,
                    )
                )
                for episode_id in reinforce.source_episode_ids:
                    await session.merge(
                        MemorySourceRow(
                            memory_version_id=reinforce.version_id,
                            episode_id=episode_id,
                            relation="reinforced_by",
                        )
                    )
                # Reload by the reinforced memory's own identity, which may differ
                # from the candidate's subject/key when a cross-subject duplicate was
                # matched.
                reinforced = existing
                memory = (
                    await find_current_memory_in_session(
                        session,
                        scope=scope,
                        subject=reinforced.identity.subject,
                        key=reinforced.identity.key,
                        include_contested=True,
                    )
                    if reinforced is not None
                    else None
                )
                return ApplyCandidateOutcome(memory=memory)

            new_version = plan.new_version
            if new_version is None:
                return ApplyCandidateOutcome(skip_reason="reconcile:noop")
            if existing is None:
                memory_row = MemoryRow(
                    id=new_version.memory_id,
                    namespace_id=scope.namespace_id,
                    agent_id=scope.agent_id,
                    user_id=scope.user_id,
                    project_id=scope.project_id,
                    type=new_version.candidate.type.value,
                    subject=new_version.candidate.subject,
                    key=new_version.candidate.key,
                    normalized_subject=normalize_lookup(new_version.candidate.subject),
                    normalized_key=normalize_lookup(new_version.candidate.key),
                    created_at=now,
                )
                session.add(memory_row)
                await session.flush()
            else:
                memory_row = await session.get(MemoryRow, existing.identity.id)
                if memory_row is None:
                    return ApplyCandidateOutcome(skip_reason="reconcile:deleted")
                if new_version.supersede_existing_status == MemoryStatus.CONTESTED:
                    await session.execute(
                        update(MemoryVersionRow)
                        .where(MemoryVersionRow.id == new_version.supersede_existing_version_id)
                        .values(status=MemoryStatus.CONTESTED.value, updated_at=now)
                    )
            retired_ids: list[str] = []
            if new_version.supersede_existing_status == MemoryStatus.SUPERSEDED:
                # Before the insert: only one version of a memory may be active.
                retired_ids = await _retire_live_versions(
                    session, memory_id=memory_row.id, keep_id=None, now=now
                )
            version_row = MemoryVersionRow(
                id=self._apply_service.new_version_id(),
                memory_id=memory_row.id,
                version_number=new_version.version_number,
                content=new_version.candidate.content,
                structured_value=dict(new_version.candidate.structured_value),
                applicability=dict(new_version.candidate.applicability),
                status=new_version.new_version_status.value,
                confidence=new_version.candidate.confidence,
                importance=new_version.candidate.importance,
                criticality=new_version.candidate.criticality.value,
                usefulness_score=0.5,
                valid_from=now,
                valid_until=new_version.valid_until,
                supersedes_version_id=new_version.supersedes_version_id,
                embedding=embedding.values,
                embedding_model=embedding.model,
                embedding_dimensions=embedding.dimensions,
                embedding_text=embedding_text_for_candidate(new_version.candidate),
                search_text=new_version.candidate.search_text,
                created_at=now,
                updated_at=now,
            )
            session.add(version_row)
            await session.flush()
            await _link_replacement(session, retired_ids, replacement_id=version_row.id)
            for episode_id in new_version.source_episode_ids:
                session.add(
                    MemorySourceRow(
                        memory_version_id=version_row.id,
                        episode_id=episode_id,
                        relation="derived_from",
                    )
                )
            await session.flush()
            return ApplyCandidateOutcome(memory=canonical_from_rows(memory_row, version_row))


async def _retire_live_versions(
    session: AsyncSession,
    *,
    memory_id: str,
    keep_id: str | None,
    now: datetime,
) -> list[str]:
    """Supersede every live version of a memory except ``keep_id``; return their ids."""
    retired = await session.scalars(
        update(MemoryVersionRow)
        .where(
            MemoryVersionRow.memory_id == memory_id,
            MemoryVersionRow.id.is_distinct_from(keep_id),
            MemoryVersionRow.status.in_(LIVE_STATUSES),
            or_(MemoryVersionRow.valid_until.is_(None), MemoryVersionRow.valid_until > now),
        )
        .values(status=MemoryStatus.SUPERSEDED.value, valid_until=now, updated_at=now)
        .returning(MemoryVersionRow.id)
    )
    return list(retired.all())


async def _link_replacement(
    session: AsyncSession, version_ids: list[str], *, replacement_id: str
) -> None:
    if version_ids:
        await session.execute(
            update(MemoryVersionRow)
            .where(MemoryVersionRow.id.in_(version_ids))
            .values(superseded_by_version_id=replacement_id)
        )
