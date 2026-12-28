from datetime import datetime
from typing import Protocol

from memrise.core.enums import CandidateStageStatus, FeedbackOutcome, FeedbackSource, JobType
from memrise.core.models import (
    ApplyCandidateOutcome,
    BackgroundJob,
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
from memrise.ports.providers import (
    EmbeddingVector,
    ExtractedGraphRelation,
    ExtractedMemoryCandidate,
)


class MemoryStore(Protocol):
    async def save_episode(self, episode: Episode) -> EpisodeSaveOutcome: ...

    async def get_episode(self, episode_id: str) -> Episode | None: ...

    async def list_session_episodes(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        session_id: str,
    ) -> list[Episode]: ...

    async def list_active_memories(
        self,
        *,
        scope: Scope,
        include_contested: bool = False,
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]: ...

    async def list_memory_history(self, memory_id: str) -> list[CanonicalMemory]: ...

    async def list_active_scopes(self) -> list[Scope]: ...

    async def list_critical_memories(
        self,
        *,
        scope: Scope,
        limit: int,
    ) -> list[CanonicalMemory]: ...

    async def search_structured(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[CanonicalMemory]: ...

    async def get_memories_by_version_ids(
        self,
        *,
        scope: Scope,
        version_ids: list[str],
        user_id_is_wildcard: bool = False,
        project_id_is_wildcard: bool = False,
    ) -> list[CanonicalMemory]: ...

    async def search_lexical(
        self,
        *,
        scope: Scope,
        query: str,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]: ...

    async def search_semantic(
        self,
        *,
        scope: Scope,
        embedding: EmbeddingVector,
        limit: int,
    ) -> list[tuple[CanonicalMemory, float]]: ...

    async def find_similar_pairs(
        self, *, scope: Scope, floor: float, limit: int
    ) -> list[SimilarPair]:
        """Pairs of active memories in exactly this scope, most similar first."""
        ...

    async def save_distinct_pairs(self, pairs: list[tuple[str, str]], *, now: datetime) -> None:
        """Remember that these versions state different facts. Versions never change wording."""
        ...

    async def supersede_memories_as_duplicates(
        self,
        *,
        survivor_version_id: str,
        duplicate_version_ids: list[str],
        now: datetime,
    ) -> int: ...

    async def find_current_memory(
        self,
        *,
        scope: Scope,
        subject: str,
        key: str,
    ) -> CanonicalMemory | None: ...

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
        """Reconcile a candidate; ``explicit`` writes replace the current value.

        ``occurred_at`` is when the fact was stated, defaulting to now. A candidate older
        than the live value never replaces or contests it.
        """
        ...

    async def list_candidate_stages_for_episode(
        self, episode_id: str
    ) -> list[MemoryCandidateStage]: ...

    async def get_candidate_stage(self, candidate_stage_id: str) -> MemoryCandidateStage | None: ...

    async def save_candidate_stages(self, stages: list[MemoryCandidateStage]) -> list[str]:
        """Save every stage of an episode or none, returning ids in input order."""
        ...

    async def update_candidate_stage(
        self,
        candidate_stage_id: str,
        *,
        status: CandidateStageStatus,
        memory_version_id: str | None = None,
        rejection_reason: str | None = None,
    ) -> None: ...

    async def get_memory_version_by_id(self, memory_version_id: str) -> CanonicalMemory | None: ...

    async def schedule_graph_projection(
        self,
        *,
        memory: CanonicalMemory,
        relations: list[ExtractedGraphRelation],
    ) -> str | None: ...

    async def save_retrieval_trace(
        self,
        trace: RetrievalTrace,
        items: list[RetrievalItem],
    ) -> None: ...

    async def save_feedback(self, feedback: Feedback) -> float | None: ...

    async def retrieval_exists(self, retrieval_id: str) -> bool: ...

    async def get_retrieval_items(self, retrieval_id: str) -> list[RetrievalItem]: ...

    async def list_memory_sources(self, memory_version_id: str) -> list[MemorySource]: ...

    async def list_recent_retrievals(
        self, *, namespace_id: str, limit: int
    ) -> list[RetrievalTrace]: ...

    async def expire_due_memories(self, *, now: datetime) -> int: ...

    async def decay_usefulness(
        self,
        *,
        now: datetime,
        half_life_days: float,
        min_elapsed_seconds: int,
    ) -> int: ...

    async def resolve_contested(self, *, now: datetime, margin: float) -> int: ...


class JobQueue(Protocol):
    async def enqueue(
        self,
        *,
        job_type: JobType,
        payload: dict[str, object],
        dedupe_key: str | None = None,
    ) -> str: ...

    async def claim_next(self, *, worker_id: str) -> BackgroundJob | None: ...

    async def get_job(self, job_id: str) -> BackgroundJob | None: ...

    async def complete(self, job_id: str, *, attempt: int | None = None) -> None:
        """Finish a job; ignored when ``attempt`` is no longer the running one."""
        ...

    async def fail(self, job_id: str, error: str, *, attempt: int | None = None) -> None:
        """Record a failure; ignored when ``attempt`` is no longer the running one."""
        ...


class FeedbackPolicy(Protocol):
    def confidence_for(self, source: FeedbackSource, provided: float | None) -> float: ...

    def usefulness_delta(self, outcome: FeedbackOutcome, confidence: float) -> float: ...
