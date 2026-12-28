from memrise.core.graph import GraphClaim, GraphRebuildResult
from memrise.graph.projection import GraphProjectionService, build_projection_from_active_claims
from memrise.ports.graph_store import GraphClaimStore
from memrise.ports.repositories import MemoryStore


class GraphRebuildService:
    def __init__(
        self,
        *,
        claim_store: GraphClaimStore,
        memory_store: MemoryStore,
        graph_projection: GraphProjectionService,
    ) -> None:
        self._claim_store = claim_store
        self._memory_store = memory_store
        self._graph_projection = graph_projection

    async def rebuild_namespace(self, namespace_id: str) -> GraphRebuildResult:
        claims = await self._claim_store.list_active_claims(namespace_id=namespace_id)
        if not claims:
            return GraphRebuildResult(
                namespace_id=namespace_id,
                projected_memory_version_count=0,
                projected_claim_count=0,
            )

        entity_ids = {
            entity_id
            for claim in claims
            for entity_id in (claim.subject_entity_id, claim.object_entity_id)
        }
        entity_name_by_id: dict[str, str] = {}
        entity_type_by_id: dict[str, str] = {}
        for entity_id in entity_ids:
            entity = await self._claim_store.get_entity_by_id(entity_id)
            if entity is None:
                continue
            entity_name_by_id[entity_id] = entity.canonical_name
            entity_type_by_id[entity_id] = entity.core_type

        claims_by_memory_version: dict[str, list[GraphClaim]] = {}
        for claim in claims:
            claims_by_memory_version.setdefault(claim.supporting_memory_version_id, []).append(
                claim
            )

        projected_memory_version_count = 0
        projected_claim_count = 0
        for memory_version_id, version_claims in claims_by_memory_version.items():
            memory = await self._memory_store.get_memory_version_by_id(memory_version_id)
            if memory is None:
                continue
            projection = build_projection_from_active_claims(
                memory=memory,
                claims=version_claims,
                entity_name_by_id=entity_name_by_id,
                entity_type_by_id=entity_type_by_id,
            )
            if projection is None:
                continue
            await self._graph_projection.project_from_claims(
                memory=memory,
                projection=projection,
            )
            projected_memory_version_count += 1
            projected_claim_count += len(version_claims)

        return GraphRebuildResult(
            namespace_id=namespace_id,
            projected_memory_version_count=projected_memory_version_count,
            projected_claim_count=projected_claim_count,
        )
