import hashlib
import json
from datetime import datetime

from memrise.consolidation.dedupe import merge_scope_duplicates
from memrise.core.models import CanonicalMemory, Episode, Scope
from memrise.core.time import describe_moment
from memrise.ports.providers import (
    CompletionProvider,
    EmbeddingProvider,
    ExtractedMemoryCandidate,
)
from memrise.ports.repositories import MemoryStore
from memrise.schemas.requests import ConsolidateRequest
from memrise.write.extraction_validation import (
    MIN_EXTRACTED_CONFIDENCE,
    MIN_EXTRACTED_IMPORTANCE,
    embedding_text_for_candidate,
    evidence_quote_matches,
)
from memrise.write.secret_detection import candidate_contains_secret
from memrise.write.service import WriteService

# Keeps the consolidation prompt bounded however many memories a scope holds.
EXISTING_MEMORY_LIMIT = 100
SESSION_QUERY_CHARACTERS = 6_000


class SessionConsolidationService:
    """Cross-episode consolidation for one session.

    First guarantees every episode went through per-episode extraction (the
    resume path), then asks the consolidation model for session-level
    synthesis: merged paraphrases, conclusions only visible across episodes,
    and end-of-session corrections. Accepted candidates flow through the same
    apply_candidate pipeline as extraction, so reconciliation, near-duplicate
    detection, and graph projection all still apply.
    """

    def __init__(
        self,
        *,
        store: MemoryStore,
        write: WriteService,
        completion_provider: CompletionProvider,
        embedding_provider: EmbeddingProvider,
    ) -> None:
        self._store = store
        self._write = write
        self._completion_provider = completion_provider
        self._embedding_provider = embedding_provider

    async def consolidate_session(self, request: ConsolidateRequest, now: datetime) -> None:
        episodes = await self._store.list_session_episodes(
            namespace_id=request.namespace_id,
            agent_id=request.agent_id,
            session_id=request.session_id,
        )
        by_scope: dict[Scope, list[Episode]] = {}
        for episode in episodes_in_request(episodes, request):
            await self._write.extract_episode(episode.id, now)
            scope = Scope(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                user_id=episode.user_id,
                project_id=episode.project_id,
            )
            by_scope.setdefault(scope, []).append(episode)
        for scope, scope_episodes in by_scope.items():
            await self._consolidate_scope(
                scope, scope_episodes, session_id=request.session_id, now=now
            )

    async def _consolidate_scope(
        self,
        scope: Scope,
        episodes: list[Episode],
        *,
        session_id: str,
        now: datetime,
    ) -> None:
        """Synthesize one user's and project's episodes without exposing any other's."""
        session_text = "\n".join(episode.content for episode in episodes)
        existing = await self._related_memories(scope, session_text)
        result = await self._completion_provider.consolidate_memories(
            episodes=[
                {
                    "id": episode.id,
                    "kind": episode.kind.value,
                    "occurred_at": describe_moment(episode.happened_at),
                    "content": episode.content,
                }
                for episode in episodes
            ],
            existing_memories=[
                {
                    "subject": memory.identity.subject,
                    "key": memory.identity.key,
                    "type": memory.identity.type.value,
                    "content": memory.version.content,
                    "status": memory.version.status.value,
                    "stated_at": describe_moment(memory.version.valid_from),
                }
                for memory in existing
            ],
            context={
                "namespace_id": scope.namespace_id,
                "agent_id": scope.agent_id,
                "session_id": session_id,
                "project_id": scope.project_id,
            },
        )

        source_episode_ids = [episode.id for episode in episodes]
        # The session's conclusions hold from its last episode on.
        occurred_at = max(episode.happened_at for episode in episodes)
        accepted = [
            candidate
            for candidate in result.candidates
            if not _reject_candidate(candidate, session_text=session_text)
        ]
        embeddings = await self._embedding_provider.embed_many(
            [embedding_text_for_candidate(candidate) for candidate in accepted]
        )
        for candidate, embedding in zip(accepted, embeddings, strict=True):
            outcome = await self._store.apply_candidate(
                scope=scope,
                candidate=candidate,
                source_episode_ids=source_episode_ids,
                embedding=embedding,
                occurred_at=occurred_at,
            )
            if outcome.memory is not None:
                await self._store.schedule_graph_projection(
                    memory=outcome.memory,
                    relations=candidate.graph_relations,
                )

        await self.merge_duplicates(scope=scope, now=now)

    async def _related_memories(self, scope: Scope, session_text: str) -> list[CanonicalMemory]:
        """Everything in a small scope; in a large one, what is closest to the session."""
        memories = await self._store.list_active_memories(scope=scope, include_contested=True)
        if len(memories) <= EXISTING_MEMORY_LIMIT:
            return memories
        embedding = await self._embedding_provider.embed(session_text[:SESSION_QUERY_CHARACTERS])
        nearest = await self._store.search_semantic(
            scope=scope, embedding=embedding, limit=EXISTING_MEMORY_LIMIT
        )
        return [memory for memory, _ in nearest]

    async def merge_duplicates(self, *, scope: Scope, now: datetime) -> int:
        """Collapse near-duplicate active memories into one survivor each.

        Reconciliation only compares a candidate against the single memory sharing
        its subject/key, so restatements under different subjects/keys accumulate as
        separate memories (e.g. three phrasings of the same lockfile rule). This
        semantic pass groups same-scope active memories by embedding similarity and
        supersedes the weaker members into the strongest. Returns how many memories
        were superseded.
        """
        return await merge_scope_duplicates(self._store, scope=scope, now=now)


def consolidation_job_key(request: ConsolidateRequest, session_episodes: list[Episode]) -> str:
    """Same scope and same episodes give the same job; new episodes give a new one."""
    episodes = episodes_in_request(session_episodes, request)
    state = [request.model_dump(), len(episodes), episodes[-1].id if episodes else None]
    digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return f"consolidate:{digest}"


def episodes_in_request(episodes: list[Episode], request: ConsolidateRequest) -> list[Episode]:
    """Episodes matching the user and project the request names; an omitted one matches any."""
    return [
        episode
        for episode in episodes
        if request.user_id in (None, episode.user_id)
        and request.project_id in (None, episode.project_id)
    ]


def _reject_candidate(candidate: ExtractedMemoryCandidate, *, session_text: str) -> bool:
    """Deterministic guardrails: consolidation output gets no more trust than extraction."""
    if candidate.confidence < MIN_EXTRACTED_CONFIDENCE:
        return True
    if candidate.importance < MIN_EXTRACTED_IMPORTANCE:
        return True
    if not evidence_quote_matches(session_text, candidate.evidence_quote):
        return True
    return candidate_contains_secret(candidate)
