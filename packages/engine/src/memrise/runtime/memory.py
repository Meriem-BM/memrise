from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from memrise.consolidation.session_consolidation import consolidation_job_key
from memrise.core.enums import (
    Criticality,
    FeedbackOutcome,
    FeedbackSource,
    JobStatus,
    JobType,
    MemoryStatus,
    MemoryType,
)
from memrise.core.errors import RetrievalNotFoundError
from memrise.core.models import BackgroundJob, CanonicalMemory, Episode, Feedback, Scope
from memrise.core.time import utc_now
from memrise.graph.projection import GraphProjectionService
from memrise.graph.rebuild import GraphRebuildService
from memrise.ports.graph_repository import GraphRepository
from memrise.ports.graph_store import GraphClaimStore
from memrise.ports.providers import (
    CompletionProvider,
    EmbeddingProvider,
    Reranker,
    TokenCounter,
)
from memrise.ports.repositories import FeedbackPolicy, JobQueue, MemoryStore
from memrise.ports.schema_registry import GraphSchemaRegistry
from memrise.read.graph_neighborhood import GraphNeighborhoodService
from memrise.read.ranking import RankingConfig
from memrise.runtime.factory import build_runtime_services
from memrise.runtime.mappers import (
    build_graph_neighborhood_response,
    retrieval_item_to_summary,
    to_job_summary,
    to_retrieved_memory,
)
from memrise.runtime.settings import MemorySettings
from memrise.schemas.mappers import (
    candidate_stage_to_summary,
    episode_to_summary,
    memory_to_summary,
)
from memrise.schemas.requests import (
    AgentRespondRequest,
    CaptureEvent,
    CaptureRequest,
    ConsolidateRequest,
    FeedbackRequest,
    RememberRequest,
    RetrieveRequest,
)
from memrise.schemas.responses import (
    AgentRespondResponse,
    CandidateStageSummary,
    CaptureResponse,
    ConsolidateResponse,
    EpisodeSummary,
    FeedbackResponse,
    GraphNeighborhoodResponse,
    JobSummary,
    LifecycleRunResponse,
    MemoryExplanation,
    MemorySummary,
    RememberResponse,
    RetrievalDetail,
    RetrievalTraceSummary,
    RetrievedMemory,
    RetrieveResponse,
)


class Memrise:
    def __init__(
        self,
        *,
        store: MemoryStore,
        jobs: JobQueue,
        graph_repository: GraphRepository,
        graph_projection: GraphProjectionService,
        graph_claim_store: GraphClaimStore | None = None,
        graph_rebuild: GraphRebuildService | None = None,
        schema_registry: GraphSchemaRegistry | None = None,
        completion_provider: CompletionProvider,
        embedding_provider: EmbeddingProvider,
        token_counter: TokenCounter,
        feedback_policy: FeedbackPolicy,
        usefulness_half_life_days: float = 30.0,
        ranking_config: RankingConfig | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        self._store = store
        self._jobs = jobs
        self._graph_repository = graph_repository
        self._graph_claim_store = graph_claim_store
        self._feedback_policy = feedback_policy
        self._token_counter = token_counter
        self._completion_provider = completion_provider
        services = build_runtime_services(
            store=store,
            jobs=jobs,
            graph_repository=graph_repository,
            graph_projection=graph_projection,
            graph_claim_store=graph_claim_store,
            graph_rebuild=graph_rebuild,
            schema_registry=schema_registry,
            completion_provider=completion_provider,
            embedding_provider=embedding_provider,
            token_counter=token_counter,
            usefulness_half_life_days=usefulness_half_life_days,
            ranking_config=ranking_config,
            reranker=reranker,
        )
        self._write = services.write
        self._retrieval = services.retrieval
        self._explain = services.explain
        self._job_processor = services.job_processor
        self._clock = services.clock
        self._ids = services.ids
        self._lifecycle = services.lifecycle
        self._graph_neighborhood = GraphNeighborhoodService(
            store=store, graph_repository=graph_repository
        )

    @classmethod
    def from_env(cls) -> Memrise:
        settings = MemorySettings()
        if settings.database_url:
            from memrise.runtime.bootstrap import build_postgres_memory

            return build_postgres_memory(settings)
        msg = "DATABASE_URL is required; Memrise no longer ships an in-memory runtime fallback"
        raise ValueError(msg)

    @property
    def store(self) -> MemoryStore:
        return self._store

    @property
    def jobs(self) -> JobQueue:
        return self._jobs

    async def capture(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        session_id: str,
        events: list[CaptureEvent | dict[str, Any]],
        user_id: str | None = None,
        project_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> CaptureResponse:
        request = CaptureRequest.model_validate(
            {
                "namespace_id": namespace_id,
                "agent_id": agent_id,
                "session_id": session_id,
                "events": events,
                "user_id": user_id,
                "project_id": project_id,
                "idempotency_key": idempotency_key,
            }
        )
        episode_ids: list[str] = []
        job_ids: list[str] = []
        for event in request.events:
            episode = Episode(
                id=self._ids.new_id("episode"),
                namespace_id=request.namespace_id,
                agent_id=request.agent_id,
                user_id=request.user_id,
                session_id=request.session_id,
                project_id=request.project_id,
                kind=event.kind,
                content=event.content,
                metadata=event.metadata,
                occurred_at=event.occurred_at,
                created_at=self._clock.now(),
                idempotency_key=request.idempotency_key,
            )
            saved_episode, job_id = await self._write.capture_episode(episode)
            episode_ids.append(saved_episode.id)
            if job_id:
                job_ids.append(job_id)
        return CaptureResponse(episode_ids=episode_ids, job_ids=job_ids)

    async def remember(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        subject: str,
        key: str,
        content: str,
        type: MemoryType,
        user_id: str | None = None,
        project_id: str | None = None,
        structured_value: dict[str, Any] | None = None,
        confidence: float = 0.9,
        importance: float = 0.7,
        criticality: Criticality = Criticality.NORMAL,
        applicability: dict[str, Any] | None = None,
        source_episode_content: str | None = None,
        source_episode_metadata: dict[str, Any] | None = None,
        graph_relations: list[dict[str, object]] | None = None,
        valid_until: str | None = None,
        occurred_at: datetime | None = None,
    ) -> RememberResponse:
        request = RememberRequest.model_validate(
            {
                "namespace_id": namespace_id,
                "agent_id": agent_id,
                "subject": subject,
                "key": key,
                "content": content,
                "type": type,
                "user_id": user_id,
                "project_id": project_id,
                "structured_value": structured_value or {},
                "confidence": confidence,
                "importance": importance,
                "criticality": criticality,
                "applicability": applicability or {},
                "source_episode_content": source_episode_content,
                "source_episode_metadata": source_episode_metadata or {},
                "graph_relations": graph_relations or [],
                "valid_until": valid_until,
                "occurred_at": occurred_at,
            }
        )
        memory, source_episode_id = await self._write.remember(request, self._clock.now())
        return RememberResponse(
            memory=memory_to_summary(memory), source_episode_id=source_episode_id
        )

    async def retrieve(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        query: str,
        user_id: str | None = None,
        project_id: str | None = None,
        task_type: str | None = None,
        token_budget: int = 800,
        limit: int = 10,
        graph_hops: int = 1,
    ) -> RetrieveResponse:
        request = RetrieveRequest.model_validate(
            {
                "namespace_id": namespace_id,
                "agent_id": agent_id,
                "query": query,
                "user_id": user_id,
                "project_id": project_id,
                "task_type": task_type,
                "token_budget": token_budget,
                "limit": limit,
                "graph_hops": graph_hops,
            }
        )
        scope = Scope(
            namespace_id=request.namespace_id,
            agent_id=request.agent_id,
            user_id=request.user_id,
            project_id=request.project_id,
        )
        retrieval_id, critical, memories, context, used_tokens = await self._retrieval.retrieve(
            scope=scope,
            query=request.query,
            task_type=request.task_type,
            token_budget=request.token_budget,
            limit=request.limit,
            graph_hops=request.graph_hops,
        )
        return RetrieveResponse(
            retrieval_id=retrieval_id,
            query=request.query,
            token_budget=request.token_budget,
            used_tokens=used_tokens,
            critical=await self._retrieved_memories(critical),
            memories=await self._retrieved_memories(memories),
            context=context,
        )

    async def respond(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        query: str,
        user_id: str | None = None,
        project_id: str | None = None,
        task_type: str | None = None,
        token_budget: int = 800,
        limit: int = 10,
        graph_hops: int = 1,
        use_memory: bool = True,
        asked_at: datetime | None = None,
    ) -> AgentRespondResponse:
        request = AgentRespondRequest.model_validate(
            {
                "namespace_id": namespace_id,
                "agent_id": agent_id,
                "query": query,
                "user_id": user_id,
                "project_id": project_id,
                "task_type": task_type,
                "token_budget": token_budget,
                "limit": limit,
                "graph_hops": graph_hops,
                "use_memory": use_memory,
                "asked_at": asked_at,
            }
        )
        asked = request.asked_at or self._clock.now()
        if not request.use_memory:
            answer = await self._completion_provider.answer_question(
                query=request.query,
                context="",
                memories=[],
                asked_at=asked,
            )
            return AgentRespondResponse(
                answer=answer.answer,
                model_name=answer.model_name,
                prompt_version=answer.prompt_version,
                memory_enabled=False,
                retrieval=None,
            )
        retrieval = await self.retrieve(**request.model_dump(exclude={"use_memory", "asked_at"}))
        answer = await self._completion_provider.answer_question(
            query=retrieval.query,
            context=retrieval.context,
            memories=[
                memory.model_dump(mode="json")
                for memory in [*retrieval.critical, *retrieval.memories]
            ],
            asked_at=asked,
        )
        return AgentRespondResponse(
            answer=answer.answer,
            model_name=answer.model_name,
            prompt_version=answer.prompt_version,
            memory_enabled=True,
            retrieval=retrieval,
        )

    async def feedback(
        self,
        retrieval_id: str,
        *,
        outcome: FeedbackOutcome,
        source: FeedbackSource,
        memory_version_id: str | None = None,
        graph_edge_id: str | None = None,
        confidence: float | None = None,
        task_type: str | None = None,
    ) -> FeedbackResponse:
        request = FeedbackRequest.model_validate(
            {
                "outcome": outcome,
                "source": source,
                "memory_version_id": memory_version_id,
                "graph_edge_id": graph_edge_id,
                "confidence": confidence,
                "task_type": task_type,
            }
        )
        confidence = self._feedback_policy.confidence_for(request.source, request.confidence)
        feedback = Feedback(
            id=self._ids.new_id("feedback"),
            retrieval_id=retrieval_id,
            outcome=request.outcome,
            source=request.source,
            confidence=confidence,
            created_at=self._clock.now(),
            memory_version_id=request.memory_version_id,
            graph_edge_id=request.graph_edge_id,
            task_type=request.task_type,
        )
        score = await self._store.save_feedback(feedback)
        if feedback.graph_edge_id is not None and score is not None:
            claim_id = await self._graph_repository.update_edge_usefulness(
                feedback.graph_edge_id,
                score,
            )
            if claim_id is not None and self._graph_claim_store is not None:
                await self._graph_claim_store.update_claim_usefulness(
                    claim_id=claim_id,
                    usefulness_score=score,
                )
        return FeedbackResponse(
            feedback_id=feedback.id,
            updated_memory_version_id=request.memory_version_id,
            updated_graph_edge_id=request.graph_edge_id,
            usefulness_score=score,
        )

    async def consolidate(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        session_id: str,
        user_id: str | None = None,
        project_id: str | None = None,
    ) -> ConsolidateResponse:
        request = ConsolidateRequest.model_validate(
            {
                "namespace_id": namespace_id,
                "agent_id": agent_id,
                "session_id": session_id,
                "user_id": user_id,
                "project_id": project_id,
            }
        )
        episodes = await self._store.list_session_episodes(
            namespace_id=request.namespace_id,
            agent_id=request.agent_id,
            session_id=request.session_id,
        )
        job_id = await self._jobs.enqueue(
            job_type=JobType.CONSOLIDATE_SESSION,
            payload=request.model_dump(exclude_none=True),
            dedupe_key=consolidation_job_key(request, episodes),
        )
        return ConsolidateResponse(job_id=job_id, accepted=True)

    async def list_memories(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        user_id: str | None = None,
        project_id: str | None = None,
        status: MemoryStatus | None = None,
    ) -> list[MemorySummary]:
        memories = await self._store.list_active_memories(
            scope=Scope(
                namespace_id=namespace_id,
                agent_id=agent_id,
                user_id=user_id,
                project_id=project_id,
            ),
            include_contested=status is not None,
            user_id_is_wildcard=user_id is None,
            project_id_is_wildcard=project_id is None,
        )
        if status is not None:
            memories = [memory for memory in memories if memory.version.status == status]
        return [memory_to_summary(memory) for memory in memories]

    async def get_memory(self, memory_id: str) -> MemorySummary | None:
        explanation = await self.explain(memory_id)
        return explanation.current_version

    async def explain(self, memory_id: str) -> MemoryExplanation:
        return await self._explain.explain(memory_id)

    async def list_retrievals(
        self,
        *,
        namespace_id: str,
        limit: int = 20,
    ) -> list[RetrievalTraceSummary]:
        traces = await self._store.list_recent_retrievals(namespace_id=namespace_id, limit=limit)
        return [
            RetrievalTraceSummary(
                id=trace.id,
                namespace_id=trace.namespace_id,
                agent_id=trace.agent_id,
                query=trace.query,
                task_type=trace.task_type,
                project_id=trace.project_id,
                token_budget=trace.token_budget,
                created_at=trace.created_at,
            )
            for trace in traces
        ]

    async def get_retrieval(self, retrieval_id: str) -> RetrievalDetail:
        if not await self._store.retrieval_exists(retrieval_id):
            raise RetrievalNotFoundError(retrieval_id)
        items = await self._store.get_retrieval_items(retrieval_id)
        return RetrievalDetail(
            retrieval_id=retrieval_id,
            items=[retrieval_item_to_summary(item) for item in items],
        )

    async def list_session_episodes(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        session_id: str,
    ) -> list[EpisodeSummary]:
        episodes = await self._store.list_session_episodes(
            namespace_id=namespace_id,
            agent_id=agent_id,
            session_id=session_id,
        )
        return [episode_to_summary(episode) for episode in episodes]

    async def list_episode_candidates(self, episode_id: str) -> list[CandidateStageSummary]:
        stages = await self._store.list_candidate_stages_for_episode(episode_id)
        summaries: list[CandidateStageSummary] = []
        for stage in stages:
            memory_id: str | None = None
            if stage.memory_version_id is not None:
                memory = await self._store.get_memory_version_by_id(stage.memory_version_id)
                memory_id = memory.identity.id if memory else None
            summaries.append(candidate_stage_to_summary(stage, memory_id=memory_id))
        return summaries

    async def run_lifecycle(self) -> LifecycleRunResponse:
        result = await self._lifecycle.run(utc_now())
        return LifecycleRunResponse(
            expired_memory_versions=result.expired_memory_versions,
            decayed_versions=result.decayed_versions,
            resolved_contested=result.resolved_contested,
            expired_claims=result.expired_claims,
            expired_edges=result.expired_edges,
        )

    async def graph_neighborhood(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        query: str | None = None,
        user_id: str | None = None,
        project_id: str | None = None,
        hops: int = 1,
    ) -> GraphNeighborhoodResponse:
        paths = await self._graph_neighborhood.find_paths(
            namespace_id=namespace_id,
            agent_id=agent_id,
            user_id=user_id,
            project_id=project_id,
            query=query or "",
            hops=hops,
        )
        return build_graph_neighborhood_response(paths, project_id=project_id)

    async def wait_for_job(
        self,
        job_id: str,
        *,
        timeout_seconds: float = 30.0,
        poll_seconds: float = 0.2,
    ) -> JobSummary:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            job = await self._jobs.get_job(job_id)
            if job is None:
                msg = f"job {job_id!r} not found"
                raise KeyError(msg)
            if job.status in (JobStatus.COMPLETED, JobStatus.FAILED):
                return to_job_summary(job)
            if asyncio.get_running_loop().time() >= deadline:
                return to_job_summary(job)
            await asyncio.sleep(poll_seconds)

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> Memrise:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def process_job_once(self, worker_id: str = "inline-worker") -> bool:
        return await self._job_processor.process_once(self._jobs, worker_id=worker_id)

    async def process_job(self, job: BackgroundJob) -> None:
        await self._job_processor.process(job)

    async def _retrieved_memories(self, memories: list[CanonicalMemory]) -> list[RetrievedMemory]:
        return list(
            await asyncio.gather(
                *(
                    to_retrieved_memory(
                        memory=memory,
                        store=self._store,
                        token_counter=self._token_counter,
                        selected=True,
                    )
                    for memory in memories
                )
            )
        )


__all__ = ["Memrise", "to_job_summary"]
