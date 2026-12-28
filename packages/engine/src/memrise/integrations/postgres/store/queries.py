"""Building blocks shared by every query over memories and their versions."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from memrise.core.enums import MemoryStatus
from memrise.core.models import CanonicalMemory, Scope
from memrise.core.text import normalize_lookup
from memrise.core.time import utc_now
from memrise.integrations.postgres.schema.mappers import canonical_from_rows
from memrise.integrations.postgres.schema.models import MemoryRow, MemoryVersionRow

ACTIVE_ONLY = (MemoryStatus.ACTIVE.value,)
LIVE_STATUSES = (MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)


def select_memories(*extra: ColumnElement[Any]) -> Select[Any]:
    return select(MemoryRow, MemoryVersionRow, *extra).join(
        MemoryVersionRow, MemoryVersionRow.memory_id == MemoryRow.id
    )


async def fetch_memories(session: AsyncSession, statement: Select[Any]) -> list[CanonicalMemory]:
    rows = (await session.execute(statement)).all()
    return [canonical_from_rows(row[0], row[1]) for row in rows]


def owned_by(scope: Scope) -> list[ColumnElement[bool]]:
    """Memories written in exactly this scope, as reconciliation needs."""
    # "= value" and "is null" rather than "is not distinct from", which cannot use an index.
    return [
        MemoryRow.namespace_id == scope.namespace_id,
        MemoryRow.agent_id == scope.agent_id,
        MemoryRow.user_id == scope.user_id
        if scope.user_id is not None
        else MemoryRow.user_id.is_(None),
        MemoryRow.project_id == scope.project_id
        if scope.project_id is not None
        else MemoryRow.project_id.is_(None),
    ]


def visible_to(
    scope: Scope, *, any_user: bool = False, any_project: bool = False
) -> list[ColumnElement[bool]]:
    """Memories a reader in this scope may see: its own plus those shared more widely."""
    filters = [
        MemoryRow.namespace_id == scope.namespace_id,
        MemoryRow.agent_id == scope.agent_id,
    ]
    if not any_user:
        filters.append(or_(MemoryRow.user_id.is_(None), MemoryRow.user_id == scope.user_id))
    if not any_project:
        filters.append(
            or_(MemoryRow.project_id.is_(None), MemoryRow.project_id == scope.project_id)
        )
    return filters


def named(subject: str, key: str) -> list[ColumnElement[bool]]:
    return [
        MemoryRow.normalized_subject == normalize_lookup(subject),
        MemoryRow.normalized_key == normalize_lookup(key),
    ]


def is_live(statuses: Sequence[str] = LIVE_STATUSES) -> list[ColumnElement[bool]]:
    now = utc_now()
    return [
        MemoryVersionRow.status.in_(statuses),
        MemoryVersionRow.valid_from <= now,
        or_(MemoryVersionRow.valid_until.is_(None), MemoryVersionRow.valid_until > now),
    ]


async def find_current_memory(
    session: AsyncSession, *, scope: Scope, subject: str, key: str
) -> CanonicalMemory | None:
    """The newest live version, contested or not, stored under this subject and key."""
    found = await fetch_memories(
        session,
        select_memories()
        .where(*owned_by(scope), *named(subject, key), *is_live())
        .order_by(MemoryVersionRow.version_number.desc())
        .limit(1),
    )
    return found[0] if found else None
