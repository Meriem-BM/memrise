from copy import deepcopy
from datetime import timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from memrise.core.enums import JobStatus, JobType
from memrise.core.models import BackgroundJob
from memrise.core.time import utc_now
from memrise.integrations.postgres.schema.mappers import job_from_row
from memrise.integrations.postgres.schema.models import JobRow
from memrise.integrations.postgres.session import session_scope
from memrise.ports.ids import IdGenerator

# A running job older than this belongs to a worker that crashed or lost its connection.
DEFAULT_JOB_LEASE_SECONDS = 900.0


class PostgresJobQueue:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        id_generator: IdGenerator,
        lease_seconds: float = DEFAULT_JOB_LEASE_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._ids = id_generator
        self._lease = timedelta(seconds=lease_seconds)

    async def enqueue(
        self,
        *,
        job_type: JobType,
        payload: dict[str, object],
        dedupe_key: str | None = None,
    ) -> str:
        """Add a job, or return the one already holding ``dedupe_key``.

        A failed holder is revived: asking for the work again is a request to retry it.
        """
        async with session_scope(self._session_factory) as session:
            now = utc_now()
            job_id = self._ids.new_id("job")
            if dedupe_key:
                job_values: dict[str, object] = {
                    "id": job_id,
                    "type": job_type.value,
                    "payload": deepcopy(payload),
                    "status": JobStatus.PENDING.value,
                    "attempts": 0,
                    "max_attempts": 3,
                    "run_at": now,
                    "locked_at": None,
                    "locked_by": None,
                    "last_error": None,
                    "dedupe_key": dedupe_key,
                    "created_at": now,
                    "updated_at": now,
                }
                inserted_id = await session.scalar(
                    insert(JobRow)
                    .values(job_values)
                    .on_conflict_do_update(
                        index_elements=["dedupe_key"],
                        set_={
                            "payload": deepcopy(payload),
                            "status": JobStatus.PENDING.value,
                            "attempts": 0,
                            "run_at": now,
                            "last_error": None,
                            "updated_at": now,
                        },
                        where=JobRow.status == JobStatus.FAILED.value,
                    )
                    .returning(JobRow.id)
                )
                if inserted_id is not None:
                    return inserted_id
                existing = await session.scalar(
                    select(JobRow.id).where(JobRow.dedupe_key == dedupe_key)
                )
                if existing is None:
                    msg = f"job dedupe conflict could not be resolved for key {dedupe_key!r}"
                    raise RuntimeError(msg)
                return existing

            row = JobRow(
                id=job_id,
                type=job_type.value,
                payload=deepcopy(payload),
                status=JobStatus.PENDING.value,
                attempts=0,
                max_attempts=3,
                run_at=now,
                locked_at=None,
                locked_by=None,
                last_error=None,
                dedupe_key=None,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            return row.id

    async def claim_next(self, *, worker_id: str) -> BackgroundJob | None:
        async with session_scope(self._session_factory) as session:
            now = utc_now()
            abandoned = and_(
                JobRow.status == JobStatus.RUNNING.value,
                JobRow.locked_at < now - self._lease,
            )
            await session.execute(
                update(JobRow)
                .where(abandoned, JobRow.attempts >= JobRow.max_attempts)
                .values(
                    status=JobStatus.FAILED.value,
                    locked_by=None,
                    locked_at=None,
                    last_error="worker stopped responding on the final attempt",
                    updated_at=now,
                )
            )
            row = (
                await session.scalars(
                    select(JobRow)
                    .where(
                        or_(
                            and_(
                                JobRow.status.in_(
                                    [JobStatus.PENDING.value, JobStatus.RETRYABLE.value]
                                ),
                                JobRow.run_at <= now,
                            ),
                            abandoned,
                        )
                    )
                    .order_by(JobRow.run_at, JobRow.created_at)
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
            ).first()
            if row is None:
                return None
            row.status = JobStatus.RUNNING.value
            row.attempts += 1
            row.locked_by = worker_id
            row.locked_at = now
            row.updated_at = now
            return job_from_row(row)

    async def get_job(self, job_id: str) -> BackgroundJob | None:
        async with self._session_factory() as session:
            row = await session.get(JobRow, job_id)
            return job_from_row(row) if row is not None else None

    async def complete(self, job_id: str, *, attempt: int | None = None) -> None:
        async with session_scope(self._session_factory) as session:
            row = await session.get(JobRow, job_id, with_for_update=True)
            if row is None or not _owns_attempt(row, attempt):
                return
            row.status = JobStatus.COMPLETED.value
            row.locked_by = None
            row.locked_at = None
            row.updated_at = utc_now()

    async def fail(self, job_id: str, error: str, *, attempt: int | None = None) -> None:
        async with session_scope(self._session_factory) as session:
            row = await session.get(JobRow, job_id, with_for_update=True)
            if row is None or not _owns_attempt(row, attempt):
                return
            now = utc_now()
            row.status = (
                JobStatus.FAILED.value
                if row.attempts >= row.max_attempts
                else JobStatus.RETRYABLE.value
            )
            row.locked_by = None
            row.locked_at = None
            row.last_error = error[:4000]
            row.run_at = now + timedelta(seconds=2 ** max(0, row.attempts - 1))
            row.updated_at = now


def _owns_attempt(row: JobRow, attempt: int | None) -> bool:
    """False when the caller lost its lease and another worker took the job over."""
    if attempt is None:
        return True
    return row.status == JobStatus.RUNNING.value and row.attempts == attempt
