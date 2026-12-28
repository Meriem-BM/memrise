from memrise.core.graph import GraphPath, GraphSearchRequest, clamp_graph_depth
from memrise.core.models import Scope
from memrise.ports.graph_repository import GraphRepository
from memrise.ports.repositories import MemoryStore

# Scan more paths than are returned, because some belong to other agents or users.
SCAN_LIMIT = 100
PATH_LIMIT = 20


class GraphNeighborhoodService:
    """Graph paths around a node or name, limited to what the caller may see."""

    def __init__(self, *, store: MemoryStore, graph_repository: GraphRepository) -> None:
        self._store = store
        self._graph_repository = graph_repository

    async def find_paths(
        self,
        *,
        namespace_id: str,
        agent_id: str,
        user_id: str | None,
        project_id: str | None,
        query: str,
        hops: int,
    ) -> list[GraphPath]:
        depth = clamp_graph_depth(hops)
        if query.startswith("node-"):
            paths = await self._graph_repository.get_neighborhood(
                node_uid=query,
                namespace_id=namespace_id,
                depth=depth,
            )
        else:
            paths = await self._graph_repository.search(
                GraphSearchRequest(
                    namespace_id=namespace_id,
                    query=query,
                    depth=depth,
                    max_paths=SCAN_LIMIT,
                )
            )
        # Graph nodes are shared across a namespace, so visibility comes from the live
        # memories behind each path, not from the graph itself.
        visible = await self._store.get_memories_by_version_ids(
            scope=Scope(
                namespace_id=namespace_id,
                agent_id=agent_id,
                user_id=user_id,
                project_id=project_id,
            ),
            version_ids=sorted({vid for path in paths for vid in path.source_memory_version_ids}),
            user_id_is_wildcard=user_id is None,
            project_id_is_wildcard=project_id is None,
        )
        visible_ids = {memory.version.id for memory in visible}
        return [path for path in paths if visible_ids.issuperset(path.source_memory_version_ids)][
            :PATH_LIMIT
        ]
