from uuid import uuid4

import pytest
from sqlalchemy import text

from memrise.core.enums import JobStatus, JobType
from memrise.integrations.postgres import PostgresJobQueue, make_session_factory
from memrise.runtime.ids import UuidGenerator
from tests.integration.db import database_url

pytestmark = pytest.mark.asyncio

# Ahead of every job other tests may have left behind.
FRONT = "(select min(run_at) - interval '1 day' from jobs)"


class _Queue:
    def __init__(self) -> None:
        self.sessions = make_session_factory(database_url())
        self.jobs = PostgresJobQueue(self.sessions, id_generator=UuidGenerator())

    async def sql(self, statement: str, **params: object) -> None:
        async with self.sessions() as session, session.begin():
            await session.execute(text(statement), params)

    async def claimed_job(self, *, dedupe_key: str | None = None) -> str:
        """Enqueue a job and put it at the front so this test claims its own job."""
        job_id = await self.jobs.enqueue(
            job_type=JobType.EXPIRE_MEMORIES, payload={}, dedupe_key=dedupe_key
        )
        await self.to_front(job_id)
        claimed = await self.jobs.claim_next(worker_id="first")
        assert claimed is not None and claimed.id == job_id
        return job_id

    async def to_front(self, job_id: str) -> None:
        await self.sql(f"update jobs set run_at = {FRONT} where id = :id", id=job_id)

    async def abandon(self, job_id: str) -> None:
        await self.sql(
            f"update jobs set locked_at = now() - interval '1 day', run_at = {FRONT} "
            "where id = :id",
            id=job_id,
        )

    async def status(self, job_id: str) -> JobStatus:
        job = await self.jobs.get_job(job_id)
        assert job is not None
        return job.status


async def test_job_of_crashed_worker_is_claimed_again() -> None:
    queue = _Queue()
    job_id = await queue.claimed_job()
    await queue.abandon(job_id)

    reclaimed = await queue.jobs.claim_next(worker_id="second")

    assert reclaimed is not None
    assert reclaimed.id == job_id
    assert reclaimed.attempts == 2
    await queue.jobs.complete(job_id)


async def test_running_job_within_lease_is_left_alone() -> None:
    queue = _Queue()
    job_id = await queue.claimed_job()
    other = await queue.jobs.claim_next(worker_id="second")
    assert other is None or other.id != job_id
    await queue.jobs.complete(job_id)


async def test_job_that_keeps_crashing_workers_fails() -> None:
    queue = _Queue()
    job_id = await queue.claimed_job()
    await queue.sql("update jobs set attempts = max_attempts where id = :id", id=job_id)
    await queue.abandon(job_id)

    await queue.jobs.claim_next(worker_id="second")

    assert await queue.status(job_id) == JobStatus.FAILED


async def test_stale_worker_cannot_finish_newer_attempt() -> None:
    queue = _Queue()
    job_id = await queue.claimed_job()
    await queue.abandon(job_id)
    await queue.jobs.claim_next(worker_id="second")

    await queue.jobs.complete(job_id, attempt=1)
    await queue.jobs.fail(job_id, "stale", attempt=1)
    assert await queue.status(job_id) == JobStatus.RUNNING

    await queue.jobs.complete(job_id, attempt=2)
    assert await queue.status(job_id) == JobStatus.COMPLETED


async def test_enqueue_revives_failed_job_only() -> None:
    queue = _Queue()
    key = f"revive-{uuid4().hex}"
    job_id = await queue.claimed_job(dedupe_key=key)
    await queue.sql("update jobs set status = 'failed', attempts = 3 where id = :id", id=job_id)

    assert (
        await queue.jobs.enqueue(job_type=JobType.EXPIRE_MEMORIES, payload={}, dedupe_key=key)
        == job_id
    )
    assert await queue.status(job_id) == JobStatus.PENDING

    await queue.sql("update jobs set status = 'completed' where id = :id", id=job_id)
    await queue.jobs.enqueue(job_type=JobType.EXPIRE_MEMORIES, payload={}, dedupe_key=key)
    assert await queue.status(job_id) == JobStatus.COMPLETED
