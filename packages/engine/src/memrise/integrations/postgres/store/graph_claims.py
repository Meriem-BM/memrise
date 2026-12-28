from datetime import datetime

from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.dialects.postgresql import insert

from memrise.core.enums import GraphClaimStatus, MemoryStatus
from memrise.core.graph import GraphClaim
from memrise.integrations.postgres.schema.models import (
    GraphClaimRow,
    MemoryVersionRow,
)
from memrise.integrations.postgres.session import session_scope
from memrise.integrations.postgres.store.graph_entities import PostgresGraphEntityStore


def _claim_from_row(row: GraphClaimRow) -> GraphClaim:
    return GraphClaim(
        id=row.id,
        namespace_id=row.namespace_id,
        subject_entity_id=row.subject_entity_id,
        predicate=row.predicate,
        object_entity_id=row.object_entity_id,
        supporting_memory_version_id=row.supporting_memory_version_id,
        evidence_text=row.evidence_text,
        confidence=row.confidence,
        usefulness_score=row.usefulness_score,
        status=GraphClaimStatus(row.status),
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        superseded_by_claim_id=row.superseded_by_claim_id,
        schema_version=row.schema_version,
        extractor_version=row.extractor_version,
        extracted_at=row.extracted_at,
    )


class PostgresGraphClaimStore(PostgresGraphEntityStore):
    """Claims, plus the entities they connect."""

    async def insert_claim_if_absent(
        self,
        *,
        claim_id: str,
        namespace_id: str,
        subject_entity_id: str,
        predicate: str,
        object_entity_id: str,
        supporting_memory_version_id: str,
        evidence_text: str | None,
        confidence: float,
        valid_from: datetime,
        schema_version: str,
        extractor_version: str | None,
        extracted_at: datetime,
    ) -> GraphClaim:
        async with session_scope(self._session_factory) as session:
            await session.execute(
                insert(GraphClaimRow)
                .values(
                    id=claim_id,
                    namespace_id=namespace_id,
                    subject_entity_id=subject_entity_id,
                    predicate=predicate,
                    object_entity_id=object_entity_id,
                    supporting_memory_version_id=supporting_memory_version_id,
                    evidence_text=evidence_text,
                    confidence=confidence,
                    usefulness_score=0.5,
                    status=GraphClaimStatus.ACTIVE.value,
                    valid_from=valid_from,
                    valid_until=None,
                    superseded_by_claim_id=None,
                    schema_version=schema_version,
                    extractor_version=extractor_version,
                    extracted_at=extracted_at,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        "subject_entity_id",
                        "predicate",
                        "object_entity_id",
                        "supporting_memory_version_id",
                    ]
                )
            )
            row = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.subject_entity_id == subject_entity_id,
                        GraphClaimRow.predicate == predicate,
                        GraphClaimRow.object_entity_id == object_entity_id,
                        GraphClaimRow.supporting_memory_version_id == supporting_memory_version_id,
                    )
                )
            ).one()
            return _claim_from_row(row)

    async def supersede_claims_for_memory_version(
        self,
        *,
        namespace_id: str,
        memory_version_id: str,
        valid_until: datetime,
        superseded_by_claim_ids: dict[str, str] | None = None,
    ) -> int:
        async with session_scope(self._session_factory) as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.namespace_id == namespace_id,
                        GraphClaimRow.supporting_memory_version_id == memory_version_id,
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    )
                )
            ).all()
            if not rows:
                return 0
            for row in rows:
                replacement_id = None
                if superseded_by_claim_ids is not None:
                    replacement_id = superseded_by_claim_ids.get(row.id)
                row.status = GraphClaimStatus.SUPERSEDED.value
                row.valid_until = valid_until
                if replacement_id is not None:
                    row.superseded_by_claim_id = replacement_id
            return len(rows)

    async def mark_claims_contradicted(
        self,
        *,
        namespace_id: str,
        claim_ids: list[str],
    ) -> int:
        if not claim_ids:
            return 0
        async with session_scope(self._session_factory) as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.namespace_id == namespace_id,
                        GraphClaimRow.id.in_(claim_ids),
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    )
                )
            ).all()
            for row in rows:
                row.status = GraphClaimStatus.CONTRADICTED.value
            return len(rows)

    async def update_claim_usefulness(self, *, claim_id: str, usefulness_score: float) -> None:
        async with session_scope(self._session_factory) as session:
            row = await session.get(GraphClaimRow, claim_id)
            if row is None:
                return
            row.usefulness_score = usefulness_score

    async def expire_due_claims(self, *, now: datetime) -> int:
        async with session_scope(self._session_factory) as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                        GraphClaimRow.valid_until.is_not(None),
                        GraphClaimRow.valid_until <= now,
                    )
                )
            ).all()
            for row in rows:
                row.status = GraphClaimStatus.EXPIRED.value
            # A claim cannot outlive the memory version that supports it.
            retired = await session.execute(
                sa_update(GraphClaimRow)
                .where(
                    GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    GraphClaimRow.supporting_memory_version_id.in_(
                        select(MemoryVersionRow.id).where(
                            MemoryVersionRow.status.in_(
                                [
                                    MemoryStatus.SUPERSEDED.value,
                                    MemoryStatus.EXPIRED.value,
                                    MemoryStatus.DELETED.value,
                                ]
                            )
                        )
                    ),
                )
                .values(status=GraphClaimStatus.SUPERSEDED.value, valid_until=now)
                .execution_options(synchronize_session=False)
            )
            return len(rows) + int(getattr(retired, "rowcount", 0) or 0)

    async def list_ended_claim_ids(self, *, since: datetime) -> list[str]:
        async with self._session_factory() as session:
            ids = await session.scalars(
                select(GraphClaimRow.id)
                .where(
                    GraphClaimRow.status.in_(
                        [GraphClaimStatus.SUPERSEDED.value, GraphClaimStatus.EXPIRED.value]
                    ),
                    GraphClaimRow.valid_until >= since,
                )
                .order_by(GraphClaimRow.id)
            )
            return list(ids)

    async def list_active_claims_by_subject_predicate(
        self,
        *,
        namespace_id: str,
        subject_entity_id: str,
        predicate: str,
    ) -> list[GraphClaim]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.namespace_id == namespace_id,
                        GraphClaimRow.subject_entity_id == subject_entity_id,
                        GraphClaimRow.predicate == predicate,
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    )
                )
            ).all()
            return [_claim_from_row(row) for row in rows]

    async def supersede_claims_by_ids(
        self,
        *,
        namespace_id: str,
        claim_ids: list[str],
        valid_until: datetime,
        superseded_by_claim_id: str,
    ) -> int:
        if not claim_ids:
            return 0
        async with session_scope(self._session_factory) as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.namespace_id == namespace_id,
                        GraphClaimRow.id.in_(claim_ids),
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    )
                )
            ).all()
            for row in rows:
                row.status = GraphClaimStatus.SUPERSEDED.value
                row.valid_until = valid_until
                row.superseded_by_claim_id = superseded_by_claim_id
            return len(rows)

    async def list_conflicting_active_claims(
        self,
        *,
        namespace_id: str,
        subject_entity_id: str,
        predicate: str,
        object_entity_id: str,
        excluding_memory_version_id: str,
    ) -> list[GraphClaim]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(
                        GraphClaimRow.namespace_id == namespace_id,
                        GraphClaimRow.subject_entity_id == subject_entity_id,
                        GraphClaimRow.predicate == predicate,
                        GraphClaimRow.object_entity_id == object_entity_id,
                        GraphClaimRow.supporting_memory_version_id != excluding_memory_version_id,
                        GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
                    )
                )
            ).all()
            return [_claim_from_row(row) for row in rows]

    async def list_active_claims(
        self,
        *,
        namespace_id: str,
        memory_version_id: str | None = None,
    ) -> list[GraphClaim]:
        filters = [
            GraphClaimRow.namespace_id == namespace_id,
            GraphClaimRow.status == GraphClaimStatus.ACTIVE.value,
        ]
        if memory_version_id is not None:
            filters.append(GraphClaimRow.supporting_memory_version_id == memory_version_id)
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(GraphClaimRow).where(*filters).order_by(GraphClaimRow.id)
                )
            ).all()
            return [_claim_from_row(row) for row in rows]
