"""Status changes that several write paths apply to memory versions."""

from datetime import datetime

from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from memrise.core.enums import MemoryStatus
from memrise.integrations.postgres.schema.models import MemoryVersionRow
from memrise.integrations.postgres.store.queries import LIVE_STATUSES


async def retire_live_versions(
    session: AsyncSession,
    *,
    memory_id: str,
    keep_id: str | None,
    now: datetime,
) -> list[str]:
    """Supersede every live version of a memory except ``keep_id``; return their ids."""
    retired = await session.scalars(
        update(MemoryVersionRow)
        .where(
            MemoryVersionRow.memory_id == memory_id,
            MemoryVersionRow.id.is_distinct_from(keep_id),
            MemoryVersionRow.status.in_(LIVE_STATUSES),
            or_(MemoryVersionRow.valid_until.is_(None), MemoryVersionRow.valid_until > now),
        )
        .values(status=MemoryStatus.SUPERSEDED.value, valid_until=now, updated_at=now)
        .returning(MemoryVersionRow.id)
    )
    return list(retired.all())


async def link_replacement(
    session: AsyncSession, version_ids: list[str], *, replacement_id: str
) -> None:
    if version_ids:
        await session.execute(
            update(MemoryVersionRow)
            .where(MemoryVersionRow.id.in_(version_ids))
            .values(superseded_by_version_id=replacement_id)
        )
