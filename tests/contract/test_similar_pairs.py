"""Duplicate search every MemoryStore implementation must share."""

from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.models import Scope
from memrise.core.time import utc_now
from memrise.ports.providers import EmbeddingVector, ExtractedMemoryCandidate
from memrise.ports.repositories import MemoryStore
from tests.builders.memory import contract_scope, npm_candidate

pytestmark = pytest.mark.asyncio

StoreFixture = tuple[MemoryStore, str, async_sessionmaker[AsyncSession] | None]


async def _add(
    store: MemoryStore, scope: Scope, key: str, x: float, y: float, *, model: str = "m"
) -> str:
    candidate: ExtractedMemoryCandidate = npm_candidate().model_copy(
        # A number in the wording keeps write-time deduplication out of the way.
        update={"subject": key, "key": key, "content": f"Fact {key}"}
    )
    outcome = await store.apply_candidate(
        scope=scope,
        candidate=candidate,
        source_episode_ids=[],
        embedding=EmbeddingVector(values=[x, y, *[0.0] * 1022], model=model, dimensions=1024),
    )
    assert outcome.memory is not None
    return outcome.memory.version.id


async def test_pairs_are_ranked_and_bounded(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    a = await _add(store, scope, "1", 1.0, 0.0)
    b = await _add(store, scope, "2", 0.9, 0.43589)
    c = await _add(store, scope, "3", 0.6, 0.8)
    await _add(store, scope, "4", -1.0, 0.0)

    pairs = await store.find_similar_pairs(scope=scope, floor=0.5, limit=10)

    assert [{pair.left_id, pair.right_id} for pair in pairs] == [{a, b}, {b, c}, {a, c}]
    assert pairs[0].similarity == pytest.approx(0.9, abs=0.002)
    assert len(await store.find_similar_pairs(scope=scope, floor=0.5, limit=1)) == 1


async def test_pairs_stay_within_one_scope_and_model(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _add(store, scope, "1", 1.0, 0.0)
    await _add(store, scope, "2", 1.0, 0.0, model="other")
    await _add(store, replace(scope, user_id=None), "3", 1.0, 0.0)
    await _add(store, replace(scope, project_id="other"), "4", 1.0, 0.0)

    assert await store.find_similar_pairs(scope=scope, floor=0.5, limit=10) == []


async def test_distinct_verdict_is_remembered(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    a = await _add(store, scope, "1", 1.0, 0.0)
    b = await _add(store, scope, "2", 0.9, 0.43589)

    for pair in ((b, a), (a, b)):
        await store.save_distinct_pairs([pair], now=utc_now())

    (found,) = await store.find_similar_pairs(scope=scope, floor=0.5, limit=10)
    assert found.known_distinct


async def test_superseded_memories_are_not_paired(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    a = await _add(store, scope, "1", 1.0, 0.0)
    b = await _add(store, scope, "2", 0.9, 0.43589)
    await store.supersede_memories_as_duplicates(
        survivor_version_id=a, duplicate_version_ids=[b], now=utc_now()
    )
    assert await store.find_similar_pairs(scope=scope, floor=0.5, limit=10) == []
