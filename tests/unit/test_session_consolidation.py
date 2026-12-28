from dataclasses import replace
from datetime import UTC, datetime

from memrise.consolidation.session_consolidation import (
    EXISTING_MEMORY_LIMIT,
    SessionConsolidationService,
)
from memrise.core.enums import Criticality, EpisodeKind, MemoryType
from memrise.core.models import Episode
from memrise.ports.providers import ConsolidationResult, ExtractedMemoryCandidate
from memrise.runtime.ids import UuidGenerator
from memrise.schemas.requests import ConsolidateRequest
from memrise.write.importance import ImportanceGate
from memrise.write.service import WriteService
from tests.mocks.memory_store import MemoryStoreStub, make_memory
from tests.mocks.providers import (
    MockCompletionProvider,
    MockEmbeddingProvider,
    no_memory_result,
)

NOW = datetime(2026, 7, 3, tzinfo=UTC)


class JobQueueStub:
    async def enqueue(self, **kwargs: object) -> str:
        del kwargs
        return "job-1"

    async def claim_next(self, *, worker_id: str):
        del worker_id
        return None

    async def get_job(self, job_id: str):
        del job_id
        return None

    async def complete(self, job_id: str, *, attempt: int | None = None) -> None:
        del job_id

    async def fail(self, job_id: str, error: str, *, attempt: int | None = None) -> None:
        del job_id, error


def _episode(episode_id: str, content: str) -> Episode:
    return Episode(
        id=episode_id,
        namespace_id="ns",
        agent_id="agent",
        user_id="user",
        session_id="session-1",
        project_id="atlas",
        kind=EpisodeKind.USER_MESSAGE,
        content=content,
        created_at=NOW,
    )


def _candidate(
    *, content: str, evidence_quote: str, key: str = "deploy_lesson"
) -> ExtractedMemoryCandidate:
    return ExtractedMemoryCandidate(
        type=MemoryType.LESSON,
        subject="Atlas",
        key=key,
        content=content,
        confidence=0.9,
        importance=0.8,
        criticality=Criticality.NORMAL,
        evidence_quote=evidence_quote,
    )


def _service(
    store: MemoryStoreStub, provider: MockCompletionProvider
) -> SessionConsolidationService:
    embedding_provider = MockEmbeddingProvider()
    write = WriteService(
        store=store,
        jobs=JobQueueStub(),
        completion_provider=provider,
        embedding_provider=embedding_provider,
        importance_gate=ImportanceGate(),
        id_generator=UuidGenerator(),
    )
    return SessionConsolidationService(
        store=store,
        write=write,
        completion_provider=provider,
        embedding_provider=embedding_provider,
    )


def _request() -> ConsolidateRequest:
    return ConsolidateRequest(
        namespace_id="ns",
        agent_id="agent",
        session_id="session-1",
        user_id="user",
        project_id="atlas",
    )


async def test_consolidation_applies_synthesized_candidate() -> None:
    store = MemoryStoreStub()
    episode_a = _episode("ep_1", "Deploy failed because the cache was stale.")
    episode_b = _episode("ep_2", "Clearing the cache before deploy fixed it.")
    store.episodes = {episode.id: episode for episode in (episode_a, episode_b)}
    provider = MockCompletionProvider(
        result=no_memory_result(),
        consolidation=ConsolidationResult(
            candidates=[
                _candidate(
                    content="Clear the cache before deploying Atlas.",
                    evidence_quote="Clearing the cache before deploy fixed it.",
                )
            ],
            model_name="mock",
            prompt_version="consolidation_v1",
        ),
    )

    await _service(store, provider).consolidate_session(_request(), NOW)

    assert provider.consolidation_calls, "consolidation model was not invoked"
    contents = [memory.version.content for memory in store.memories]
    assert "Clear the cache before deploying Atlas." in contents


async def test_consolidation_rejects_candidate_without_session_evidence() -> None:
    store = MemoryStoreStub()
    episode = _episode("ep_1", "Deploy failed because the cache was stale.")
    store.episodes = {episode.id: episode}
    provider = MockCompletionProvider(
        result=no_memory_result(),
        consolidation=ConsolidationResult(
            candidates=[
                _candidate(
                    content="Atlas requires Kubernetes 1.30.",
                    evidence_quote="Atlas requires Kubernetes 1.30.",
                )
            ],
            model_name="mock",
            prompt_version="consolidation_v1",
        ),
    )

    await _service(store, provider).consolidate_session(_request(), NOW)

    assert store.memories == []


async def test_consolidation_passes_existing_memories_to_model() -> None:
    store = MemoryStoreStub(memories=[make_memory()])
    episode = _episode("ep_1", "Deploy failed because the cache was stale.")
    store.episodes = {episode.id: episode}
    provider = MockCompletionProvider(result=no_memory_result())

    await _service(store, provider).consolidate_session(_request(), NOW)

    call = provider.consolidation_calls[0]
    existing = call["existing_memories"]
    assert isinstance(existing, list) and len(existing) == 1


async def test_consolidation_keeps_users_apart() -> None:
    store = MemoryStoreStub()
    alice = replace(_episode("ep_a", "Alice prefers dark mode."), user_id="alice")
    bob = replace(_episode("ep_b", "Bob prefers light mode."), user_id="bob")
    store.episodes = {episode.id: episode for episode in (alice, bob)}
    provider = MockCompletionProvider(result=no_memory_result())
    service = _service(store, provider)

    def sent() -> list[list[str]]:
        calls: list[list[str]] = []
        for call in provider.consolidation_calls:
            episodes = call["episodes"]
            assert isinstance(episodes, list)
            calls.append([str(episode["id"]) for episode in episodes])
        return calls

    await service.consolidate_session(_request().model_copy(update={"user_id": "bob"}), NOW)
    assert sent() == [["ep_b"]]

    provider.consolidation_calls.clear()
    await service.consolidate_session(_request().model_copy(update={"user_id": None}), NOW)
    assert sent() == [["ep_a"], ["ep_b"]]


async def test_consolidated_memory_belongs_to_the_episode_user() -> None:
    store = MemoryStoreStub()
    episode = _episode("ep_1", "Clearing the cache before deploy fixed it.")
    store.episodes = {episode.id: episode}
    provider = MockCompletionProvider(
        result=no_memory_result(),
        consolidation=ConsolidationResult(
            candidates=[_candidate(content=episode.content, evidence_quote=episode.content)],
            model_name="mock",
            prompt_version="consolidation_v1",
        ),
    )
    request = _request().model_copy(update={"user_id": None, "project_id": None})

    await _service(store, provider).consolidate_session(request, NOW)

    assert [memory.identity.user_id for memory in store.memories] == ["user"]


async def test_large_scope_sends_only_related_memories() -> None:
    memories = [
        make_memory(
            memory_id=f"mem_{index}",
            version_id=f"v{index}",
            key=f"k{index}",
            embedding=[0.1, 0.2, 0.3 + index / 1000],
            embedding_model="mock-embedding",
        )
        for index in range(EXISTING_MEMORY_LIMIT + 20)
    ]
    store = MemoryStoreStub(memories=memories)
    store.episodes = {"ep_1": _episode("ep_1", "Clearing the cache fixed it.")}
    provider = MockCompletionProvider(result=no_memory_result())

    await _service(store, provider).consolidate_session(_request(), NOW)

    (call,) = provider.consolidation_calls
    sent = call["existing_memories"]
    assert isinstance(sent, list)
    assert 0 < len(sent) <= EXISTING_MEMORY_LIMIT


async def test_consolidation_dates_episodes_and_conclusions() -> None:
    said_at = datetime(2023, 5, 30, tzinfo=UTC)
    store = MemoryStoreStub()
    quote = "Clearing the cache fixed it."
    store.episodes = {"ep_1": replace(_episode("ep_1", quote), occurred_at=said_at)}
    provider = MockCompletionProvider(
        result=no_memory_result(),
        consolidation=ConsolidationResult(
            candidates=[_candidate(content="Clear the cache first.", evidence_quote=quote)],
            model_name="mock",
            prompt_version="consolidation_v2",
        ),
    )

    await _service(store, provider).consolidate_session(_request(), NOW)

    (sent,) = provider.consolidation_calls[0]["episodes"]  # type: ignore[misc]
    assert sent["occurred_at"] == "Tuesday 2023-05-30 00:00 UTC"
    assert [memory.version.valid_from for memory in store.memories] == [said_at]
