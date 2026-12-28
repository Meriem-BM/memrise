from memrise.core.graph import (
    GraphClaim,
    GraphClaimPersistenceResult,
    GraphEdgeCandidate,
    GraphNodeCandidate,
    GraphProjection,
)
from memrise.core.models import CanonicalMemory
from memrise.graph.claims import persist_graph_claims
from memrise.graph.entities import EntityResolver, GraphEndpointRole, resolve_graph_node_type
from memrise.graph.relations import (
    functional_relations_for_routes,
    prepare_relations,
    schema_version_label,
)
from memrise.graph.types import coerce_relation
from memrise.ports.graph_repository import GraphRepository
from memrise.ports.graph_store import GraphClaimStore
from memrise.ports.providers import ExtractedGraphRelation
from memrise.ports.schema_registry import GraphSchemaRegistry


def build_graph_projection(
    *,
    memory: CanonicalMemory,
    relations: list[ExtractedGraphRelation],
    min_confidence: float,
) -> GraphProjection | None:
    if memory.version.confidence < min_confidence:
        return None
    if not relations:
        return None

    node_candidates: dict[str, GraphNodeCandidate] = {}
    edge_candidates: list[GraphEdgeCandidate] = []

    for relation in relations:
        relation_type = coerce_relation(relation.relation)
        endpoint_specs: tuple[tuple[str, str | None, GraphEndpointRole], ...] = (
            (relation.source, relation.source_type, "source"),
            (relation.target, relation.target_type, "target"),
        )
        for temporary_id, declared_type, role in endpoint_specs:
            if temporary_id not in node_candidates:
                node_type = resolve_graph_node_type(
                    name=temporary_id,
                    declared_type=declared_type,
                    memory=memory,
                    role=role,
                )
                node_candidates[temporary_id] = GraphNodeCandidate(
                    temporary_id=temporary_id,
                    node_type=node_type,
                    name=temporary_id.strip(),
                )
        edge_candidates.append(
            GraphEdgeCandidate(
                source=relation.source,
                relation=relation_type,
                target=relation.target,
            )
        )

    return GraphProjection(
        memory_version_id=memory.version.id,
        namespace_id=memory.identity.namespace_id,
        confidence=memory.version.confidence,
        valid_from=memory.version.valid_from,
        supersedes_version_id=memory.version.supersedes_version_id,
        nodes=tuple(node_candidates.values()),
        edges=tuple(edge_candidates),
    )


def build_graph_projection_from_claims(
    *,
    memory: CanonicalMemory,
    persisted: GraphClaimPersistenceResult,
    projection: GraphProjection,
) -> GraphProjection:
    entity_name_by_id = {entity.id: entity.canonical_name for entity in persisted.entities}
    temp_id_by_entity_id = {
        entity.id: candidate.temporary_id
        for entity, candidate in zip(persisted.entities, projection.nodes, strict=True)
    }

    nodes = tuple(
        GraphNodeCandidate(
            temporary_id=temp_id_by_entity_id[entity.id],
            node_type=entity.core_type,
            name=entity.canonical_name,
        )
        for entity in persisted.entities
    )
    edges = tuple(
        GraphEdgeCandidate(
            source=temp_id_by_entity_id.get(
                claim.subject_entity_id,
                entity_name_by_id.get(claim.subject_entity_id, claim.subject_entity_id),
            ),
            relation=claim.predicate,
            target=temp_id_by_entity_id.get(
                claim.object_entity_id,
                entity_name_by_id.get(claim.object_entity_id, claim.object_entity_id),
            ),
            claim_id=claim.id,
            usefulness_score=claim.usefulness_score,
        )
        for claim in persisted.claims
    )
    return GraphProjection(
        memory_version_id=memory.version.id,
        namespace_id=memory.identity.namespace_id,
        confidence=memory.version.confidence,
        valid_from=memory.version.valid_from,
        supersedes_version_id=memory.version.supersedes_version_id,
        nodes=nodes,
        edges=edges,
    )


def build_projection_from_active_claims(
    *,
    memory: CanonicalMemory,
    claims: list[GraphClaim],
    entity_name_by_id: dict[str, str],
    entity_type_by_id: dict[str, str],
) -> GraphProjection | None:
    if not claims:
        return None
    node_candidates: dict[str, GraphNodeCandidate] = {}
    edge_candidates: list[GraphEdgeCandidate] = []
    for claim in claims:
        for entity_id in (claim.subject_entity_id, claim.object_entity_id):
            name = entity_name_by_id.get(entity_id)
            core_type = entity_type_by_id.get(entity_id)
            if name is None or core_type is None:
                continue
            if entity_id not in node_candidates:
                node_candidates[entity_id] = GraphNodeCandidate(
                    temporary_id=entity_id,
                    node_type=core_type,
                    name=name,
                )
        source = node_candidates.get(claim.subject_entity_id)
        target = node_candidates.get(claim.object_entity_id)
        if source is None or target is None:
            continue
        edge_candidates.append(
            GraphEdgeCandidate(
                source=source.temporary_id,
                relation=claim.predicate,
                target=target.temporary_id,
                claim_id=claim.id,
                usefulness_score=claim.usefulness_score,
            )
        )
    if not edge_candidates:
        return None
    return GraphProjection(
        memory_version_id=memory.version.id,
        namespace_id=memory.identity.namespace_id,
        confidence=memory.version.confidence,
        valid_from=memory.version.valid_from,
        supersedes_version_id=memory.version.supersedes_version_id,
        nodes=tuple(node_candidates.values()),
        edges=tuple(edge_candidates),
    )


class GraphProjectionService:
    def __init__(
        self,
        *,
        graph_repository: GraphRepository,
        graph_claim_store: GraphClaimStore,
        schema_registry: GraphSchemaRegistry,
        min_confidence: float = 0.5,
    ) -> None:
        self._graph_repository = graph_repository
        self._graph_claim_store = graph_claim_store
        self._schema_registry = schema_registry
        self._entity_resolver = EntityResolver(claim_store=graph_claim_store)
        self._min_confidence = min_confidence

    async def project_memory(
        self,
        *,
        memory: CanonicalMemory,
        relations: list[ExtractedGraphRelation],
        extractor_version: str | None = None,
    ):
        routes, validated = await prepare_relations(
            self._schema_registry,
            memory=memory,
            model_relations=relations,
        )
        if not validated:
            return None
        projection = build_graph_projection(
            memory=memory,
            relations=[
                ExtractedGraphRelation(
                    source=item.source,
                    source_type=item.source_type,
                    relation=item.relation,
                    target=item.target,
                    target_type=item.target_type,
                )
                for item in validated
            ],
            min_confidence=self._min_confidence,
        )
        if projection is None:
            return None
        persisted = await persist_graph_claims(
            store=self._graph_claim_store,
            entity_resolver=self._entity_resolver,
            memory=memory,
            projection=projection,
            validated_relations=validated,
            schema_version=schema_version_label(routes),
            extractor_version=extractor_version,
            functional_relations=functional_relations_for_routes(routes),
        )
        age_projection = build_graph_projection_from_claims(
            memory=memory,
            persisted=persisted,
            projection=projection,
        )
        return await self._project_to_age(age_projection)

    async def project_from_claims(
        self,
        *,
        memory: CanonicalMemory,
        projection: GraphProjection,
    ):
        return await self._project_to_age(projection)

    async def _project_to_age(self, projection: GraphProjection):
        if not await self._graph_repository.is_available():
            msg = "apache age is unavailable for graph projection"
            raise RuntimeError(msg)
        return await self._graph_repository.project(projection)
