from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import CandidateStageStatus
from memrise.core.models import (
    ApplyCandidateOutcome,
    CanonicalMemory,
    Episode,
    EpisodeSaveOutcome,
    Feedback,
    MemoryCandidateStage,
    MemorySource,
    RetrievalItem,
    RetrievalTrace,
    Scope,
    SimilarPair,
)
from memrise.integrations.postgres.store.candidate import PostgresCandidateRepository
from memrise.integrations.postgres.store.duplicates import PostgresDuplicateRepository
from memrise.integrations.postgres.store.episode import PostgresEpisodeRepository
from memrise.integrations.postgres.store.graph_projection import PostgresGraphProjectionRepository
from memrise.integrations.postgres.store.memory import PostgresMemoryRepository
from memrise.integrations.postgres.store.memory_lifecycle import PostgresMemoryLifecycleRepository
from memrise.integrations.postgres.store.reconciliation import PostgresReconciliationRepository
from memrise.integrations.postgres.store.retrieval import PostgresRetrievalRepository
from memrise.integrations.postgres.store.search import PostgresSearchRepository
from memrise.learning.apply import MemoryApplyService
from memrise.learning.policy import DefaultFeedbackPolicy
from memrise.learning.reconciliation import Reconciler
from memrise.ports.ids import IdGenerator
from memrise.ports.providers import (
    EmbeddingVector,
    ExtractedGraphRelation,
    ExtractedMemoryCandidate,
)


class PostgresMemoryStore:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        id_generator: IdGenerator,
        hnsw_iterative_scan: str = "relaxed_order",
        hnsw_ef_search: int = 100,
    ) -> None:
        apply_service = MemoryApplyService(
            reconciler=Reconciler(),
            feedback_policy=DefaultFeedbackPolicy(),
            id_generator=id_generator,
        )
        self._episodes = PostgresEpisodeRepository(session_factory)
        self._memories = PostgresMemoryRepository(session_factory)
        self._search = PostgresSearchRepository(
            session_factory,
            hnsw_iterative_scan=hnsw_iterative_scan,
            hnsw_ef_search=hnsw_ef_search,
        )
        self._reconciliation = PostgresReconciliationRepository(
            session_factory, apply_service=apply_service
        )
        self._duplicates = PostgresDuplicateRepository(session_factory)
        self._lifecycle = PostgresMemoryLifecycleRepository(session_factory)
        self._candidates = PostgresCandidateRepository(session_factory)
        self._retrievals = PostgresRetrievalRepository(session_factory, apply_service=apply_service)
        self._graph_projection = PostgresGraphProjectionRepository(
            session_factory,
            id_generator=id_generator,
        )

    async def save_episode(self, episode: Episode) -> EpisodeSaveOutcome:
        return await self._episodes.save_episode(episode)

    async def get_episode(self, episode_id: str) -> Episode | None:
        return await self._episodes.get_episode(episode_id)

    async def list_session_episodes(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        session_id: str,
    ) -> list[Episode]:
        return await self._episodes.list_session_episodes(
            namespace_id=namespace_id,
            agent_id=agent_id,
            session_id=session_id,
        )

    async def list_active_memories(
        self,
        *,
        scope: Scope,
        include_contested: bool = False,
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        return await self._memories.list_active_memories(
            scope=scope,
            include_contested=include_contested,
            user_id_is_wildcard=user_id_is_wildcard,
            project_id_is_wildcard=project_id_is_wildcard,
        )

    async def list_memory_history(self, memory_id: str) -> list[CanonicalMemory]:
        return await self._memories.list_memory_history(memory_id)

    async def list_active_scopes(self) -> list[Scope]:
        return await self._lifecycle.list_active_scopes()

    async def list_critical_memories(
        self,
        *,
        scope: Scope,
        limit: int,
    ) -> list[CanonicalMemory]:
        return await self._search.list_critical_memories(scope=scope, limit=limit)

    async def search_structured(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[CanonicalMemory]:
        return await self._search.search_structured(scope=scope, query=query, limit=limit)

    async def get_memories_by_version_ids(
        self,
        *,
        scope: Scope,
        version_ids: list[str],
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]:
        return await self._memories.get_memories_by_version_ids(
            scope=scope,
            version_ids=version_ids,
            user_id_is_wildcard=user_id_is_wildcard,
            project_id_is_wildcard=project_id_is_wildcard,
        )

    async def find_similar_pairs(
        self, *, scope: Scope, floor: float, limit: int
    ) -> list[SimilarPair]:
        return await self._duplicates.find_similar_pairs(scope=scope, floor=floor, limit=limit)

    async def save_distinct_pairs(self, pairs: list[tuple[str, str]], *, now: datetime) -> None:
        await self._duplicates.save_distinct_pairs(pairs, now=now)

    async def supersede_memories_as_duplicates(
        self,
        *,
        survivor_version_id: str,
        duplicate_version_ids: list[str],
        now: datetime,
    ) -> int:
        return await self._duplicates.supersede_memories_as_duplicates(
            survivor_version_id=survivor_version_id,
            duplicate_version_ids=duplicate_version_ids,
            now=now,
        )

    async def search_lexical(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]:
        return await self._search.search_lexical(scope=scope, query=query, limit=limit)

    async def search_semantic(
        self,
        *,
        scope: Scope,
        embedding: EmbeddingVector,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]:
        return await self._search.search_semantic(scope=scope, embedding=embedding, limit=limit)

    async def find_current_memory(
        self,
        *,
        scope: Scope,
        subject: str,
        key: str,
    ) -> CanonicalMemory | None:
        return await self._memories.find_current_memory(
            scope=scope,
            subject=subject,
            key=key,
        )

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
        return await self._reconciliation.apply_candidate(
            scope=scope,
            candidate=candidate,
            source_episode_ids=source_episode_ids,
            embedding=embedding,
            explicit=explicit,
            occurred_at=occurred_at,
        )

    async def list_candidate_stages_for_episode(
        self, episode_id: str
    ) -> list[MemoryCandidateStage]:
        return await self._candidates.list_candidate_stages_for_episode(episode_id)

    async def get_candidate_stage(self, candidate_stage_id: str) -> MemoryCandidateStage | None:
        return await self._candidates.get_candidate_stage(candidate_stage_id)

    async def save_candidate_stages(self, stages: list[MemoryCandidateStage]) -> list[str]:
        return await self._candidates.save_candidate_stages(stages)

    async def update_candidate_stage(
        self,
        candidate_stage_id: str,
        *,
        status: CandidateStageStatus,
        memory_version_id: str | None = None,
        rejection_reason: str | None = None,
    ) -> None:
        await self._candidates.update_candidate_stage(
            candidate_stage_id,
            status=status,
            memory_version_id=memory_version_id,
            rejection_reason=rejection_reason,
        )

    async def get_memory_version_by_id(self, memory_version_id: str) -> CanonicalMemory | None:
        return await self._memories.get_memory_version_by_id(memory_version_id)

    async def schedule_graph_projection(
        self,
        *,
        memory: CanonicalMemory,
        relations: list[ExtractedGraphRelation],
    ) -> str | None:
        return await self._graph_projection.schedule_graph_projection(
            memory=memory,
            relations=relations,
        )

    async def save_retrieval_trace(
        self,
        trace: RetrievalTrace,
        items: list[RetrievalItem],
    ) -> None:
        await self._retrievals.save_retrieval_trace(trace, items)

    async def save_feedback(self, feedback: Feedback) -> float | None:
        return await self._retrievals.save_feedback(feedback)

    async def retrieval_exists(self, retrieval_id: str) -> bool:
        return await self._retrievals.retrieval_exists(retrieval_id)

    async def get_retrieval_items(self, retrieval_id: str) -> list[RetrievalItem]:
        return await self._retrievals.get_retrieval_items(retrieval_id)

    async def list_memory_sources(self, memory_version_id: str) -> list[MemorySource]:
        return await self._memories.list_memory_sources(memory_version_id)

    async def list_recent_retrievals(
        self, *, namespace_id: str, limit: int
    ) -> list[RetrievalTrace]:
        return await self._retrievals.list_recent_retrievals(
            namespace_id=namespace_id,
            limit=limit,
        )

    async def expire_due_memories(self, *, now: datetime) -> int:
        return await self._lifecycle.expire_due_memories(now=now)

    async def decay_usefulness(
        self,
        *,
        now: datetime,
        half_life_days: float,
        min_elapsed_seconds: int,
    ) -> int:
        return await self._lifecycle.decay_usefulness(
            now=now,
            half_life_days=half_life_days,
            min_elapsed_seconds=min_elapsed_seconds,
        )

    async def resolve_contested(self, *, now: datetime, margin: float) -> int:
        return await self._lifecycle.resolve_contested(now=now, margin=margin)
