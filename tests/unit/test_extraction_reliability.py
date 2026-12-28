from datetime import UTC, datetime
from typing import Any

import pytest

from memrise.core.enums import CandidateStageStatus, Criticality, EpisodeKind, MemoryType
from memrise.core.models import ApplyCandidateOutcome, Episode
from memrise.ports.providers import (
    EpisodeClassification,
    EpisodeDurability,
    ExtractedMemoryCandidate,
    ExtractionResult,
)
from memrise.runtime.ids import UuidGenerator
from memrise.write.importance import ImportanceGate
from memrise.write.service import WriteService
from tests.mocks.memory_store import MemoryStoreStub
from tests.mocks.providers import MockCompletionProvider, MockEmbeddingProvider
from tests.unit.test_capture_idempotency import DedupingJobQueueStub, _episode, _write_service

NOW = datetime(2026, 7, 3, tzinfo=UTC)
FACTS = {
    "package_manager": "Atlas uses pnpm for all installs",
    "deploy_day": "Atlas deploys to production on Friday",
}


class FlakyStore(MemoryStoreStub):
    """Fails the first apply of one key, like a dropped database connection."""

    fail_key: str | None = "package_manager"

    async def apply_candidate(self, **kwargs: Any) -> ApplyCandidateOutcome:
        if kwargs["candidate"].key == self.fail_key:
            self.fail_key = None
            raise ConnectionError("database went away")
        return await super().apply_candidate(**kwargs)


def _candidate(key: str, content: str = "", **overrides: object) -> ExtractedMemoryCandidate:
    values: dict[str, object] = {
        "type": MemoryType.FACT,
        "subject": "Atlas",
        "key": key,
        "content": content,
        "confidence": 0.9,
        "importance": 0.8,
        "criticality": Criticality.NORMAL,
        "evidence_quote": content,
    }
    return ExtractedMemoryCandidate.model_validate({**values, **overrides})


def _service(store: MemoryStoreStub, candidates: list[ExtractedMemoryCandidate]) -> WriteService:
    result = ExtractionResult(
        classification=EpisodeClassification(
            should_extract=True, durability=EpisodeDurability.DURABLE
        ),
        candidates=candidates,
        model_name="mock",
        prompt_version="memory_extraction_v1",
    )
    return WriteService(
        store=store,
        jobs=DedupingJobQueueStub(),
        completion_provider=MockCompletionProvider(result=result),
        # A zero vector: similarity never links the two facts.
        embedding_provider=MockEmbeddingProvider(vector=[0.0]),
        importance_gate=ImportanceGate(),
        id_generator=UuidGenerator(),
    )


async def _save(store: MemoryStoreStub, content: str) -> str:
    episode = Episode(
        id="episode",
        namespace_id="ns",
        agent_id="agent",
        session_id="session",
        kind=EpisodeKind.USER_MESSAGE,
        content=content,
        created_at=NOW,
    )
    await store.save_episode(episode)
    return episode.id


async def test_transient_failure_is_retried_without_losing_memories() -> None:
    store = FlakyStore()
    episode_id = await _save(store, ". ".join(FACTS.values()))
    service = _service(store, [_candidate(key, content) for key, content in FACTS.items()])

    with pytest.raises(ConnectionError):
        await service.extract_episode(episode_id, NOW)
    assert [memory.identity.key for memory in store.memories] == ["deploy_day"]

    await service.extract_episode(episode_id, NOW)

    assert {memory.version.content for memory in store.memories} == set(FACTS.values())
    assert {stage.status for stage in store.candidate_stages.values()} == {
        CandidateStageStatus.PROMOTED
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"content": "The prod password: hunter2-prod"},
        {"search_text": "DB_PASSWORD=hunter2-prod"},
        {"structured_value": {"password": "hunter2-prod"}},
        {"structured_value": {"db": {"url": "postgres://app:hunter2@db.internal/app"}}},
        {"embedding_text": "ghp_0123456789abcdefghijABCDEFGHIJ012345"},
    ],
)
async def test_secret_is_rejected_and_not_staged(overrides: dict[str, object]) -> None:
    store = MemoryStoreStub()
    quote = "Atlas has a production database"
    episode_id = await _save(store, quote)
    candidate = _candidate("database", **{"content": quote, "evidence_quote": quote, **overrides})

    await _service(store, [candidate]).extract_episode(episode_id, NOW)

    assert store.memories == []
    (stage,) = store.candidate_stages.values()
    assert stage.rejection_reason == "candidate:possible_secret"
    assert stage.candidate == {}
    assert "hunter2" not in repr(stage)


async def test_rule_about_secrets_is_still_remembered() -> None:
    store = MemoryStoreStub()
    rule = "Never commit API keys or a password to the Atlas repository"
    episode_id = await _save(store, rule)

    await _service(store, [_candidate("secret_rule", rule)]).extract_episode(episode_id, NOW)

    assert [memory.version.content for memory in store.memories] == [rule]


async def test_capture_replay_queues_extraction_lost_in_a_crash() -> None:
    store = MemoryStoreStub()
    jobs = DedupingJobQueueStub()
    await store.save_episode(_episode())  # crashed before its job was enqueued

    _, job_id = await _write_service(store, jobs).capture_episode(_episode(episode_id="retry"))

    assert job_id is not None
    assert list(jobs.jobs) == ["extract:episode_a"]
