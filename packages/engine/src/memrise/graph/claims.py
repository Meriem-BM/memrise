"""Record graph claims for an accepted memory version. Claims are the source of truth."""

from memrise.core.enums import MemoryStatus
from memrise.core.graph import GraphClaim, GraphClaimPersistenceResult, GraphProjection
from memrise.core.models import CanonicalMemory
from memrise.core.time import utc_now
from memrise.graph.entities import EntityMention, EntityResolver
from memrise.graph.identity import stable_claim_id
from memrise.graph.relations import ValidatedGraphRelation
from memrise.graph.types import normalize_entity_name
from memrise.ports.graph_store import GraphClaimStore

DEFAULT_SCHEMA_VERSION = "core@1.0"


async def persist_graph_claims(
    *,
    store: GraphClaimStore,
    entity_resolver: EntityResolver,
    memory: CanonicalMemory,
    projection: GraphProjection,
    validated_relations: list[ValidatedGraphRelation],
    schema_version: str = DEFAULT_SCHEMA_VERSION,
    extractor_version: str | None = None,
    functional_relations: frozenset[str] = frozenset(),
) -> GraphClaimPersistenceResult:
    extracted_at = utc_now()

    entity_by_temp_id: dict[str, str] = {}
    entities = []
    for candidate in projection.nodes:
        resolution = await entity_resolver.resolve(
            mention=EntityMention(name=candidate.name, type_hint=candidate.node_type),
            namespace_id=projection.namespace_id,
            core_type=candidate.node_type,
            user_id=memory.identity.user_id,
            project_id=memory.identity.project_id,
        )
        if resolution.status == "ambiguous":
            await store.record_ambiguous_mention(
                namespace_id=projection.namespace_id,
                name=candidate.name,
                core_type=candidate.node_type,
                memory_version_id=projection.memory_version_id,
                candidate_entity_ids=resolution.candidates,
            )
            continue
        if resolution.status == "rejected" or resolution.entity_id is None:
            continue
        entity = await store.upsert_entity(
            entity_id=resolution.entity_id,
            namespace_id=projection.namespace_id,
            core_type=resolution.core_type or candidate.node_type,
            canonical_name=resolution.canonical_name or candidate.name.strip(),
            normalized_name=normalize_entity_name(candidate.name),
            aliases=(candidate.name.strip(),),
            user_id=memory.identity.user_id,
            project_id=memory.identity.project_id,
        )
        entity_by_temp_id[candidate.temporary_id] = entity.id
        entities.append(entity)

    evidence_text = memory.version.content
    claims: list[GraphClaim] = []
    for relation in validated_relations:
        subject_entity_id = entity_by_temp_id.get(relation.source)
        object_entity_id = entity_by_temp_id.get(relation.target)
        if subject_entity_id is None or object_entity_id is None:
            continue
        if relation.is_weak and relation.relation not in {
            "CO_OCCURS_WITH",
            "MENTIONED_WITH",
            "POSSIBLY_RELATED",
            "RELATED_TO",
        }:
            continue
        claim = await store.insert_claim_if_absent(
            claim_id=stable_claim_id(
                subject_entity_id=subject_entity_id,
                predicate=relation.relation,
                object_entity_id=object_entity_id,
                memory_version_id=projection.memory_version_id,
            ),
            namespace_id=projection.namespace_id,
            subject_entity_id=subject_entity_id,
            predicate=relation.relation,
            object_entity_id=object_entity_id,
            supporting_memory_version_id=projection.memory_version_id,
            evidence_text=evidence_text,
            confidence=projection.confidence,
            valid_from=projection.valid_from,
            schema_version=schema_version,
            extractor_version=extractor_version,
            extracted_at=extracted_at,
        )
        claims.append(claim)

        if memory.version.status == MemoryStatus.CONTESTED:
            conflicts = await store.list_conflicting_active_claims(
                namespace_id=projection.namespace_id,
                subject_entity_id=subject_entity_id,
                predicate=relation.relation,
                object_entity_id=object_entity_id,
                excluding_memory_version_id=projection.memory_version_id,
            )
            if conflicts:
                await store.mark_claims_contradicted(
                    namespace_id=projection.namespace_id,
                    claim_ids=[item.id for item in conflicts],
                )

        if relation.relation in functional_relations:
            rivals = [
                rival
                for rival in await store.list_active_claims_by_subject_predicate(
                    namespace_id=projection.namespace_id,
                    subject_entity_id=subject_entity_id,
                    predicate=relation.relation,
                )
                if rival.object_entity_id != object_entity_id
                and rival.supporting_memory_version_id != projection.memory_version_id
            ]
            newer = [rival for rival in rivals if rival.valid_from > projection.valid_from]
            if newer and memory.version.status != MemoryStatus.CONTESTED:
                # This statement was imported late; a later one already took its place.
                latest = max(newer, key=lambda rival: rival.valid_from)
                await store.supersede_claims_by_ids(
                    namespace_id=projection.namespace_id,
                    claim_ids=[claim.id],
                    valid_until=extracted_at,
                    superseded_by_claim_id=latest.id,
                )
            elif rivals:
                rival_ids = [rival.id for rival in rivals]
                if memory.version.status == MemoryStatus.CONTESTED:
                    await store.mark_claims_contradicted(
                        namespace_id=projection.namespace_id,
                        claim_ids=rival_ids,
                    )
                else:
                    # Single-valued predicate: the newest active statement wins.
                    await store.supersede_claims_by_ids(
                        namespace_id=projection.namespace_id,
                        claim_ids=rival_ids,
                        valid_until=extracted_at,
                        superseded_by_claim_id=claim.id,
                    )

    superseded_by_map: dict[str, str] = {}
    if projection.supersedes_version_id is not None and claims:
        old_claims = await store.list_active_claims(
            namespace_id=projection.namespace_id,
            memory_version_id=projection.supersedes_version_id,
        )
        for old_claim in old_claims:
            for new_claim in claims:
                if (
                    old_claim.subject_entity_id == new_claim.subject_entity_id
                    and old_claim.predicate == new_claim.predicate
                    and old_claim.object_entity_id == new_claim.object_entity_id
                ):
                    superseded_by_map[old_claim.id] = new_claim.id

    superseded_claim_count = 0
    if projection.supersedes_version_id is not None:
        superseded_claim_count = await store.supersede_claims_for_memory_version(
            namespace_id=projection.namespace_id,
            memory_version_id=projection.supersedes_version_id,
            valid_until=extracted_at,
            superseded_by_claim_ids=superseded_by_map or None,
        )

    return GraphClaimPersistenceResult(
        memory_version_id=projection.memory_version_id,
        namespace_id=projection.namespace_id,
        entities=tuple(entities),
        claims=tuple(claims),
        superseded_claim_count=superseded_claim_count,
    )
