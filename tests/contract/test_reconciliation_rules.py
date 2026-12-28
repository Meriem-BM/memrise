"""Reconciliation rules every MemoryStore implementation must share."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import sqrt

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import Criticality, MemoryStatus, MemoryType
from memrise.core.errors import IdempotencyConflictError
from memrise.core.models import CanonicalMemory, Scope
from memrise.core.time import utc_now
from memrise.ports.providers import EmbeddingVector, ExtractedMemoryCandidate
from memrise.ports.repositories import MemoryStore
from tests.builders.memory import contract_scope

pytestmark = pytest.mark.asyncio

StoreFixture = tuple[MemoryStore, str, async_sessionmaker[AsyncSession] | None]


def _vector(similarity: float = 1.0) -> EmbeddingVector:
    values = [similarity, sqrt(1 - similarity**2)] + [0.0] * 1022
    return EmbeddingVector(values=values, model="mock-embedding", dimensions=1024)


async def _apply(
    store: MemoryStore,
    scope: Scope,
    content: str,
    *,
    subject: str = "Atlas",
    key: str = "package_manager",
    similarity: float = 0.0,
    explicit: bool = False,
    confidence: float = 0.9,
    criticality: Criticality = Criticality.NORMAL,
    occurred_at: datetime | None = None,
) -> CanonicalMemory | None:
    outcome = await store.apply_candidate(
        scope=scope,
        candidate=ExtractedMemoryCandidate(
            type=MemoryType.FACT,
            subject=subject,
            key=key,
            content=content,
            confidence=confidence,
            importance=0.8,
            criticality=criticality,
            evidence_quote=content,
        ),
        source_episode_ids=[],
        embedding=_vector(similarity),
        explicit=explicit,
        occurred_at=occurred_at,
    )
    return outcome.memory


async def _live(store: MemoryStore, scope: Scope) -> list[CanonicalMemory]:
    return await store.list_active_memories(scope=scope, include_contested=True)


async def test_update_after_older_version_wins_contest(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    first = await _apply(store, scope, "Atlas uses pnpm", similarity=1.0)
    await _apply(store, scope, "Atlas uses npm", confidence=0.5)
    assert first is not None
    await store.resolve_contested(now=utc_now(), margin=0.15)
    winner = await store.get_memory_version_by_id(first.version.id)
    assert winner is not None
    assert winner.version.status == MemoryStatus.ACTIVE
    assert winner.version.superseded_by_version_id is None

    updated = await _apply(store, scope, "Atlas now uses yarn instead of pnpm")

    assert updated is not None
    assert updated.version.version_number == 3
    assert [m.version.content for m in await _live(store, scope)] == [updated.version.content]


async def test_correction_retires_every_contested_version(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas uses npm", similarity=1.0)
    await _apply(store, scope, "Atlas uses bun")
    corrected = await _apply(store, scope, "Correction: Atlas uses pnpm")

    live = await _live(store, scope)
    assert corrected is not None
    assert [m.version.id for m in live] == [corrected.version.id]


async def test_three_way_contest_resolves_to_one_winner(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas uses npm", similarity=1.0, confidence=0.95)
    await _apply(store, scope, "Atlas uses bun", confidence=0.4)
    await _apply(store, scope, "Atlas uses yarn", similarity=0.5, confidence=0.4)

    await store.resolve_contested(now=utc_now(), margin=0.15)

    live = await _live(store, scope)
    assert [(m.version.content, m.version.status) for m in live] == [
        ("Atlas uses npm", MemoryStatus.ACTIVE)
    ]


async def test_similar_fact_about_other_subject_is_kept_apart(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Billing timeout is 30 seconds", subject="Billing", similarity=1.0)
    stored = await _apply(
        store, scope, "Search timeout is 30 seconds", subject="Search", similarity=0.87
    )

    assert stored is not None
    assert stored.identity.subject == "Search"
    live = await _live(store, scope)
    assert {(m.identity.subject, m.version.status) for m in live} == {
        ("Billing", MemoryStatus.ACTIVE),
        ("Search", MemoryStatus.ACTIVE),
    }


async def test_changed_number_is_not_treated_as_paraphrase(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas timeout is 30 seconds", similarity=1.0)
    stored = await _apply(store, scope, "Atlas timeout is 60 seconds", similarity=0.97)

    assert stored is not None
    assert stored.version.content == "Atlas timeout is 60 seconds"
    assert len(await _live(store, scope)) == 2


async def test_explicit_write_restores_an_old_value(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas uses npm", similarity=1.0, explicit=True)
    await _apply(store, scope, "Atlas uses pnpm", explicit=True)
    restored = await _apply(store, scope, "Atlas uses npm", similarity=1.0, explicit=True)

    assert restored is not None
    assert restored.version.content == "Atlas uses npm"
    assert restored.version.version_number == 3
    assert [m.version.id for m in await _live(store, scope)] == [restored.version.id]


async def test_explicit_write_updates_criticality(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Never deploy on Friday", similarity=1.0)
    updated = await _apply(
        store,
        scope,
        "Never deploy on Friday",
        similarity=1.0,
        explicit=True,
        criticality=Criticality.MUST_INCLUDE,
    )

    assert updated is not None
    assert updated.version.criticality == Criticality.MUST_INCLUDE
    assert len(await _live(store, scope)) == 1


async def test_session_episodes_are_listed_in_order(memory_store: StoreFixture) -> None:
    from tests.builders.memory import capture_episode

    store, _, _ = memory_store
    scope = contract_scope()
    late = capture_episode(scope=scope, episode_id=f"{scope.namespace_id}-a", idempotency_key=None)
    early = capture_episode(scope=scope, episode_id=f"{scope.namespace_id}-b", idempotency_key=None)
    object.__setattr__(early, "created_at", late.created_at - timedelta(minutes=5))
    await store.save_episode(late)
    await store.save_episode(early)

    episodes = await store.list_session_episodes(
        namespace_id=scope.namespace_id, agent_id=scope.agent_id, session_id="session"
    )
    assert [episode.id for episode in episodes] == [early.id, late.id]


MARCH = datetime(2023, 3, 1, tzinfo=UTC)
MAY = datetime(2023, 5, 1, tzinfo=UTC)


async def test_replaced_fact_ends_when_the_new_one_began(memory_store: StoreFixture) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    old = await _apply(store, scope, "Atlas uses npm", explicit=True, occurred_at=MARCH)
    new = await _apply(store, scope, "Atlas uses pnpm", explicit=True, occurred_at=MAY)

    assert old is not None and new is not None
    assert (old.version.valid_from, new.version.valid_from) == (MARCH, MAY)
    retired = await store.get_memory_version_by_id(old.version.id)
    assert retired is not None
    assert retired.version.status == MemoryStatus.SUPERSEDED
    assert retired.version.valid_until == MAY


async def test_late_import_of_an_older_fact_keeps_the_newer_one(
    memory_store: StoreFixture,
) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas uses pnpm", occurred_at=MAY)

    assert (
        await _apply(store, scope, "Atlas now uses npm", similarity=0.5, occurred_at=MARCH) is None
    )
    assert [m.version.content for m in await _live(store, scope)] == ["Atlas uses pnpm"]


async def test_two_values_from_the_same_moment_can_replace_each_other(
    memory_store: StoreFixture,
) -> None:
    store, _, _ = memory_store
    scope = contract_scope()
    await _apply(store, scope, "Atlas uses npm", explicit=True, occurred_at=MAY)
    await _apply(store, scope, "Atlas uses pnpm", explicit=True, occurred_at=MAY)

    assert [m.version.content for m in await _live(store, scope)] == ["Atlas uses pnpm"]


async def test_imported_episodes_keep_their_date_and_order(memory_store: StoreFixture) -> None:
    from tests.builders.memory import capture_episode

    store, _, _ = memory_store
    scope = contract_scope()
    for name, occurred_at in (("a", MAY), ("b", MARCH)):
        episode = capture_episode(
            scope=scope, episode_id=f"{scope.namespace_id}-{name}", idempotency_key=name
        )
        await store.save_episode(replace(episode, occurred_at=occurred_at))

    episodes = await store.list_session_episodes(
        namespace_id=scope.namespace_id, agent_id=scope.agent_id, session_id="session"
    )
    assert [episode.occurred_at for episode in episodes] == [MARCH, MAY]
    with pytest.raises(IdempotencyConflictError):
        await store.save_episode(replace(episodes[0], occurred_at=MAY))
