"""End-to-end engine behaviour on PostgreSQL with scripted model providers."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from memrise.core.enums import FeedbackOutcome, FeedbackSource, MemoryType
from memrise.core.errors import MemoryRejectedError, RetrievalNotFoundError
from memrise.integrations.apache_age.repository import AgeGraphRepository
from memrise.integrations.postgres import make_session_factory
from memrise.runtime import bootstrap
from memrise.runtime.ids import UuidGenerator
from memrise.runtime.memory import Memrise
from memrise.runtime.settings import MemorySettings
from tests.integration.db import database_url
from tests.mocks.providers import MockCompletionProvider, MockEmbeddingProvider, no_memory_result

pytestmark = pytest.mark.asyncio


class _Engine:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.completion = MockCompletionProvider(result=no_memory_result())
        self.embedding = MockEmbeddingProvider(vector=[0.1] * 1024)
        monkeypatch.setattr(bootstrap, "QwenCompletionProvider", lambda _: self.completion)
        monkeypatch.setattr(bootstrap, "QwenEmbeddingProvider", lambda _: self.embedding)
        settings = MemorySettings.model_validate({"DATABASE_URL": database_url()})
        self.memory: Memrise = bootstrap.build_postgres_memory(settings)
        self.namespace = f"it-correct-{uuid4().hex}"
        self.sessions = make_session_factory(database_url())
        self.graph = AgeGraphRepository(self.sessions, id_generator=UuidGenerator())

    async def sql(self, statement: str, **params: object):
        async with self.sessions() as session, session.begin():
            return await session.scalar(text(statement), params)

    async def remember(self, content: str, **overrides: object):
        values: dict[str, object] = {
            "namespace_id": self.namespace,
            "agent_id": "agent",
            "subject": "Atlas",
            "key": "package_manager",
            "content": content,
            "type": MemoryType.FACT,
        }
        return await self.memory.remember(**{**values, **overrides})  # type: ignore[arg-type]

    async def drain_own_jobs(self) -> None:
        """Run only this namespace's jobs; other tests share the queue."""
        while job_id := await self.sql(
            "select id from jobs where status in ('pending','retryable') "
            "and payload->>'namespace_id' = :ns limit 1",
            ns=self.namespace,
        ):
            job = await self.memory.jobs.get_job(job_id)
            assert job is not None
            await self.memory.process_job(job)
            await self.memory.jobs.complete(job_id)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    return _Engine(monkeypatch)


async def test_remember_replaces_value_and_keeps_applicability(engine: _Engine) -> None:
    await engine.remember("Atlas uses npm")
    await engine.remember("Atlas uses pnpm")
    restored = await engine.remember("Atlas uses npm", applicability={"task_types": ["deploy"]})

    assert restored.memory.content == "Atlas uses npm"
    listed = await engine.memory.list_memories(namespace_id=engine.namespace, agent_id="agent")
    assert [item.content for item in listed] == ["Atlas uses npm"]
    stored = await engine.memory.store.get_memory_version_by_id(restored.memory.memory_version_id)
    assert stored is not None
    assert stored.version.applicability == {"task_types": ["deploy"]}


async def test_remember_accepts_long_content(engine: _Engine) -> None:
    response = await engine.remember("x" * 9_000)
    assert len(response.memory.content) == 9_000


async def test_remember_rejects_secrets_and_ended_validity(engine: _Engine) -> None:
    with pytest.raises(MemoryRejectedError):
        await engine.remember("The DB_PASSWORD=hunter2-prod")
    with pytest.raises(MemoryRejectedError):
        await engine.remember("Atlas is frozen", valid_until="2020-01-01T00:00:00Z")


async def test_feedback_on_old_memory_survives_next_sweep(engine: _Engine) -> None:
    created = await engine.remember("Atlas uses pnpm")
    version_id = created.memory.memory_version_id
    await engine.sql(
        "update memory_versions set updated_at = now() - interval '120 days' "
        "where id = :id returning id",
        id=version_id,
    )
    found = await engine.memory.retrieve(
        namespace_id=engine.namespace, agent_id="agent", query="Atlas package manager"
    )
    feedback = await engine.memory.feedback(
        found.retrieval_id,
        outcome=FeedbackOutcome.HELPFUL,
        source=FeedbackSource.USER,
        memory_version_id=version_id,
    )
    await engine.memory.run_lifecycle()

    score = await engine.sql(
        "select usefulness_score from memory_versions where id = :id", id=version_id
    )
    assert score == pytest.approx(feedback.usefulness_score)


async def test_unknown_retrieval_is_reported(engine: _Engine) -> None:
    with pytest.raises(RetrievalNotFoundError):
        await engine.memory.get_retrieval("missing")
    with pytest.raises(RetrievalNotFoundError):
        await engine.memory.feedback(
            "missing", outcome=FeedbackOutcome.HELPFUL, source=FeedbackSource.USER
        )


async def _remember_database(engine: _Engine, content: str, target: str | None) -> None:
    relations = (
        [
            {
                "source": "Atlas",
                "relation": "USES",
                "target": target,
                "source_type": "Project",
                "target_type": "Technology",
            }
        ]
        if target
        else []
    )
    await engine.remember(content, key="database", user_id="alice", graph_relations=relations)
    await engine.drain_own_jobs()


async def _graph_names(engine: _Engine, *, agent_id: str, user_id: str | None) -> set[str]:
    graph = await engine.memory.graph_neighborhood(
        namespace_id=engine.namespace, agent_id=agent_id, user_id=user_id, query="atlas"
    )
    return {node.canonical_name for node in graph.nodes}


async def test_graph_neighborhood_respects_scope(engine: _Engine) -> None:
    await _remember_database(engine, "Atlas uses PostgreSQL", "PostgreSQL")

    assert await _graph_names(engine, agent_id="agent", user_id="alice") == {"Atlas", "PostgreSQL"}
    assert await _graph_names(engine, agent_id="agent", user_id=None) == {"Atlas", "PostgreSQL"}
    assert await _graph_names(engine, agent_id="agent", user_id="bob") == set()
    assert await _graph_names(engine, agent_id="other", user_id="alice") == set()


async def test_superseded_fact_leaves_the_graph(engine: _Engine) -> None:
    await _remember_database(engine, "Atlas uses MySQL", "MySQL")
    await _remember_database(engine, "Atlas no longer uses MySQL", None)

    assert await _graph_names(engine, agent_id="agent", user_id="alice") == set()
    await engine.memory.run_lifecycle()
    active_claims = await engine.sql(
        "select count(*) from graph_claims where namespace_id = :ns and status = 'active'",
        ns=engine.namespace,
    )
    assert active_claims == 0
    version_id = await engine.sql(
        "select supporting_memory_version_id from graph_claims where namespace_id = :ns",
        ns=engine.namespace,
    )
    edges = await engine.graph.list_edges_for_memory_version(
        namespace_id=engine.namespace, memory_version_id=str(version_id)
    )
    assert [edge.status for edge in edges] == ["superseded"]


async def test_new_episodes_allow_another_consolidation(engine: _Engine) -> None:
    async def capture(content: str) -> None:
        await engine.memory.capture(
            namespace_id=engine.namespace,
            agent_id="agent",
            session_id="session",
            events=[{"kind": "user_message", "content": content}],
        )

    async def consolidate() -> str:
        response = await engine.memory.consolidate(
            namespace_id=engine.namespace, agent_id="agent", session_id="session"
        )
        return response.job_id

    await capture("Atlas uses pnpm for installs")
    first = await consolidate()
    assert await consolidate() == first
    await capture("Atlas deploys on Friday only")
    assert await consolidate() != first
