from dataclasses import dataclass
from datetime import datetime

from memrise.core.enums import CandidateStageStatus, EpisodeKind, JobType
from memrise.core.errors import MemoryRejectedError
from memrise.core.models import (
    ApplyCandidateOutcome,
    CanonicalMemory,
    Episode,
    MemoryCandidateStage,
    Scope,
)
from memrise.core.time import describe_moment
from memrise.graph.relations import route_schema_packs
from memrise.graph.schema import InMemoryGraphSchemaRegistry, schema_pack_context
from memrise.ports.ids import IdGenerator
from memrise.ports.providers import (
    CompletionProvider,
    EmbeddingProvider,
    ExtractedGraphRelation,
    ExtractedMemoryCandidate,
    ExtractionResult,
)
from memrise.ports.repositories import JobQueue, MemoryStore
from memrise.ports.schema_registry import GraphSchemaRegistry
from memrise.schemas.requests import RememberRequest
from memrise.write.extraction_validation import (
    SECRET_REJECTION,
    CandidatePromotionDecision,
    ExtractionValidationPolicy,
    embedding_text_for_candidate,
)
from memrise.write.importance import ImportanceGate
from memrise.write.secret_detection import candidate_contains_secret, contains_secret_like_text

# Matches the longest evidence quote a candidate accepts.
EVIDENCE_LIMIT = 2_000
RESUMABLE_STAGES = {CandidateStageStatus.STAGED, CandidateStageStatus.FAILED}


@dataclass(frozen=True, slots=True)
class ExtractionOutcome:
    created_memory_version_ids: list[str]
    graph_projection_job_ids: list[str]


class WriteService:
    def __init__(
        self,
        *,
        store: MemoryStore,
        jobs: JobQueue,
        completion_provider: CompletionProvider,
        embedding_provider: EmbeddingProvider,
        importance_gate: ImportanceGate,
        id_generator: IdGenerator,
        schema_registry: GraphSchemaRegistry | None = None,
    ) -> None:
        self._store = store
        self._jobs = jobs
        self._completion_provider = completion_provider
        self._embedding_provider = embedding_provider
        self._importance_gate = importance_gate
        self._extraction_validation = ExtractionValidationPolicy()
        self._ids = id_generator
        self._schema_registry = schema_registry or InMemoryGraphSchemaRegistry()

    async def remember(
        self, request: RememberRequest, now: datetime
    ) -> tuple[CanonicalMemory, str | None]:
        """Store a fact exactly as told, returning it with its source episode id, if any."""
        candidate = ExtractedMemoryCandidate(
            type=request.type,
            subject=request.subject,
            key=request.key,
            content=request.content,
            structured_value=request.structured_value,
            confidence=request.confidence,
            importance=request.importance,
            criticality=request.criticality,
            valid_until=request.valid_until,
            evidence_quote=(request.source_episode_content or request.content)[:EVIDENCE_LIMIT],
            applicability=request.applicability,
            graph_relations=[
                ExtractedGraphRelation(
                    source=relation.source,
                    relation=relation.relation,
                    target=relation.target,
                    source_type=relation.source_type,
                    target_type=relation.target_type,
                )
                for relation in request.graph_relations
            ],
        )
        if candidate_contains_secret(candidate) or contains_secret_like_text(
            request.source_episode_content or ""
        ):
            raise MemoryRejectedError(SECRET_REJECTION)
        embedding = await self._embedding_provider.embed(embedding_text_for_candidate(candidate))
        source_episode_id: str | None = None
        if request.source_episode_content:
            source_episode_id = self._ids.new_id("episode")
            await self._store.save_episode(
                Episode(
                    id=source_episode_id,
                    namespace_id=request.namespace_id,
                    agent_id=request.agent_id,
                    user_id=request.user_id,
                    session_id=f"structured:{source_episode_id}",
                    project_id=request.project_id,
                    kind=EpisodeKind.ENVIRONMENT_OBSERVATION,
                    content=request.source_episode_content,
                    metadata=request.source_episode_metadata,
                    created_at=now,
                    occurred_at=request.occurred_at,
                )
            )
        outcome = await self._store.apply_candidate(
            scope=Scope(
                namespace_id=request.namespace_id,
                agent_id=request.agent_id,
                user_id=request.user_id,
                project_id=request.project_id,
            ),
            candidate=candidate,
            source_episode_ids=[source_episode_id] if source_episode_id else [],
            embedding=embedding,
            explicit=True,
            occurred_at=request.occurred_at,
        )
        memory = outcome.memory
        if memory is None:
            raise MemoryRejectedError(outcome.skip_reason or "reconcile:noop")
        await self._store.schedule_graph_projection(
            memory=memory, relations=candidate.graph_relations
        )
        return memory, source_episode_id

    async def capture_episode(self, episode: Episode) -> tuple[Episode, str | None]:
        outcome = await self._store.save_episode(episode)
        episode = outcome.episode
        if not self._importance_gate.should_extract(episode.content):
            return episode, None
        # Also on replay: the first attempt may have crashed before queueing the job, and
        # the dedupe key returns the existing job when it did not.
        job_id = await self._jobs.enqueue(
            job_type=JobType.EXTRACT_EPISODE,
            payload={"episode_id": episode.id},
            dedupe_key=f"extract:{episode.id}",
        )
        return episode, job_id

    async def extract_episode(self, episode_id: str, now: datetime) -> ExtractionOutcome:
        episode = await self._store.get_episode(episode_id)
        if episode is None:
            return ExtractionOutcome(created_memory_version_ids=[], graph_projection_job_ids=[])

        existing_stages = await self._store.list_candidate_stages_for_episode(episode_id)
        if existing_stages:
            return await self._resume_extraction(episode, existing_stages)

        extraction = await self._completion_provider.extract_memories(
            text=episode.content,
            context=await self._extraction_context(episode),
        )

        decisions = self._extraction_validation.decisions_for_episode(
            extraction=extraction,
            episode_content=episode.content,
        )
        return await self._process_decisions(
            episode=episode,
            extraction_metadata=extraction,
            decisions=decisions,
            now=now,
        )

    async def _resume_extraction(
        self,
        episode: Episode,
        stages: list[MemoryCandidateStage],
    ) -> ExtractionOutcome:
        created: list[str] = []
        pending: list[tuple[str, ExtractedMemoryCandidate]] = []
        for stage in stages:
            if stage.status == CandidateStageStatus.PROMOTED and stage.memory_version_id:
                created.append(stage.memory_version_id)
            elif stage.status in RESUMABLE_STAGES and stage.candidate:
                candidate = ExtractedMemoryCandidate.model_validate(stage.candidate)
                # Stages written before secrets were always checked may still hold one.
                if not candidate_contains_secret(candidate):
                    pending.append((stage.id, candidate))
        outcome = await self._apply_candidates(episode, pending)
        return ExtractionOutcome(
            created_memory_version_ids=[*created, *outcome.created_memory_version_ids],
            graph_projection_job_ids=outcome.graph_projection_job_ids,
        )

    async def _process_decisions(
        self,
        *,
        episode: Episode,
        extraction_metadata: ExtractionResult,
        decisions: list[CandidatePromotionDecision],
        now: datetime,
    ) -> ExtractionOutcome:
        stage_ids = await self._store.save_candidate_stages(
            [self._stage(episode, extraction_metadata, decision, now=now) for decision in decisions]
        )
        promotable = [
            (stage_id, decision.candidate)
            for stage_id, decision in zip(stage_ids, decisions, strict=True)
            if decision.should_promote and decision.candidate is not None
        ]
        return await self._apply_candidates(episode, promotable)

    def _stage(
        self,
        episode: Episode,
        extraction: ExtractionResult,
        decision: CandidatePromotionDecision,
        *,
        now: datetime,
    ) -> MemoryCandidateStage:
        # Keep the audit record of a rejected secret, but never its text.
        redacted = decision.rejection_reason == SECRET_REJECTION
        candidate = None if redacted else decision.candidate
        return MemoryCandidateStage(
            id=self._ids.new_id("cand"),
            episode_id=episode.id,
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            user_id=episode.user_id,
            project_id=episode.project_id,
            candidate_index=decision.candidate_index,
            schema_version=extraction.schema_version,
            model_name=extraction.model_name,
            prompt_version=extraction.prompt_version,
            classification=extraction.classification.model_dump(mode="json"),
            candidate=candidate.model_dump(mode="json") if candidate is not None else {},
            memory_type=candidate.type.value if candidate is not None else None,
            subject=candidate.subject if candidate is not None else None,
            key=candidate.key if candidate is not None else None,
            evidence_quote=candidate.evidence_quote if candidate is not None else None,
            status=decision.status,
            promotion_score=decision.promotion_score,
            rejection_reason=decision.rejection_reason,
            created_at=now,
            updated_at=now,
        )

    async def _apply_candidates(
        self,
        episode: Episode,
        pending: list[tuple[str, ExtractedMemoryCandidate]],
    ) -> ExtractionOutcome:
        """Apply staged candidates independently, then raise the first failure.

        A failed stage stays resumable, so the job retry picks up exactly what is missing.
        """
        scope = Scope(
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            user_id=episode.user_id,
            project_id=episode.project_id,
        )
        # One provider round trip. A failure here raises before any candidate is applied.
        embeddings = await self._embedding_provider.embed_many(
            [embedding_text_for_candidate(candidate) for _, candidate in pending]
        )
        created: list[str] = []
        graph_jobs: list[str] = []
        first_error: Exception | None = None
        for (stage_id, candidate), embedding in zip(pending, embeddings, strict=True):
            try:
                apply_outcome = await self._store.apply_candidate(
                    scope=scope,
                    candidate=candidate,
                    source_episode_ids=[episode.id],
                    embedding=embedding,
                    occurred_at=episode.happened_at,
                )
                version_id, job_id = await self._finalize_candidate_stage(
                    stage_id=stage_id,
                    apply_outcome=apply_outcome,
                    memory=apply_outcome.memory,
                    relations=candidate.graph_relations,
                )
            except Exception as exc:
                first_error = first_error or exc
                await self._store.update_candidate_stage(
                    stage_id,
                    status=CandidateStageStatus.FAILED,
                    rejection_reason=f"extraction:{type(exc).__name__}",
                )
                continue
            if version_id is not None:
                created.append(version_id)
            if job_id is not None:
                graph_jobs.append(job_id)
        if first_error is not None:
            raise first_error
        return ExtractionOutcome(
            created_memory_version_ids=created,
            graph_projection_job_ids=graph_jobs,
        )

    async def _extraction_context(self, episode: Episode) -> dict[str, object]:
        routes = await route_schema_packs(
            self._schema_registry,
            namespace_id=episode.namespace_id,
            project_id=episode.project_id,
            text=episode.content,
        )
        return {
            "namespace_id": episode.namespace_id,
            "agent_id": episode.agent_id,
            "session_id": episode.session_id,
            "project_id": episode.project_id,
            "occurred_at": describe_moment(episode.happened_at),
            "active_schema_packs": schema_pack_context([route.pack for route in routes]),
        }

    async def _finalize_candidate_stage(
        self,
        *,
        stage_id: str,
        apply_outcome: ApplyCandidateOutcome,
        memory: CanonicalMemory | None,
        relations: list[ExtractedGraphRelation],
    ) -> tuple[str | None, str | None]:
        if memory is None:
            stage = await self._store.get_candidate_stage(stage_id)
            if stage is not None and stage.status == CandidateStageStatus.PROMOTED:
                return stage.memory_version_id, None
            await self._store.update_candidate_stage(
                stage_id,
                status=CandidateStageStatus.REJECTED,
                rejection_reason=apply_outcome.skip_reason or "candidate:no_memory_applied",
            )
            return None, None
        await self._store.update_candidate_stage(
            stage_id,
            status=CandidateStageStatus.PROMOTED,
            memory_version_id=memory.version.id,
        )
        job_id = await self._store.schedule_graph_projection(
            memory=memory,
            relations=relations,
        )
        return memory.version.id, job_id
