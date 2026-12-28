"""The bounded lookups that feed ranking, one method per retrieval channel."""

from collections.abc import Callable

from memrise.core.enums import MemoryStatus, RetrievalSourceType
from memrise.core.graph import GraphSearchRequest, clamp_graph_depth
from memrise.core.models import CanonicalMemory, Scope
from memrise.core.time import utc_now
from memrise.graph.retrieval import GraphTraversalService, should_use_graph_retrieval
from memrise.ports.graph_repository import GraphRepository
from memrise.ports.graph_store import GraphClaimStore
from memrise.ports.providers import EmbeddingProvider
from memrise.ports.repositories import MemoryStore
from memrise.read.query_embedding_cache import QueryEmbeddingCache
from memrise.read.scoring import (
    RetrievalCandidate,
    graph_score,
    structured_score,
    task_type_matches,
)

# Per-channel candidate cap for the SQL-backed lexical and semantic searches.
CHANNEL_LIMIT = 50
# Bounded pool of must_include memories considered for the critical reservation.
CRITICAL_CHANNEL_LIMIT = 20


class RetrievalChannels:
    def __init__(
        self,
        *,
        store: MemoryStore,
        graph_repository: GraphRepository,
        graph_claim_store: GraphClaimStore | None,
        embedding_provider: EmbeddingProvider,
        minimum_semantic_score: float,
    ) -> None:
        self._store = store
        self._graph_repository = graph_repository
        self._graph_traversal = (
            GraphTraversalService(
                graph_repository=graph_repository,
                claim_store=graph_claim_store,
            )
            if graph_claim_store is not None
            else None
        )
        self._query_embeddings = QueryEmbeddingCache(embedding_provider)
        self._minimum_semantic_score = minimum_semantic_score

    async def critical(
        self,
        *,
        scope: Scope,
        task_type: str | None,
    ) -> list[CanonicalMemory]:
        return [
            memory
            for memory in await self._store.list_critical_memories(
                scope=scope, limit=CRITICAL_CHANNEL_LIMIT
            )
            if is_live(memory) and task_type_matches(memory, task_type) is not False
        ]

    async def structured(
        self,
        *,
        scope: Scope,
        query: str,
        admit: Callable[[CanonicalMemory], bool],
    ) -> list[RetrievalCandidate]:
        pool = [
            memory
            for memory in await self._store.search_structured(
                scope=scope, query=query, limit=CHANNEL_LIMIT
            )
            if admit(memory) and structured_score(query, memory) > 0.0
        ]
        scores = {memory.version.id: structured_score(query, memory) for memory in pool}
        return _ranked_candidates(
            pool,
            source_type=RetrievalSourceType.STRUCTURED,
            score_by_version_id=scores,
        )

    async def lexical(
        self,
        *,
        scope: Scope,
        query: str,
        admit: Callable[[CanonicalMemory], bool],
    ) -> list[RetrievalCandidate]:
        hits = await self._store.search_lexical(scope=scope, query=query, limit=CHANNEL_LIMIT)
        return _channel_candidates(hits, source_type=RetrievalSourceType.LEXICAL, admit=admit)

    async def semantic(
        self,
        *,
        scope: Scope,
        query: str,
        admit: Callable[[CanonicalMemory], bool],
    ) -> list[RetrievalCandidate]:
        query_embedding = await self._query_embeddings.embed_query(query)
        hits = await self._store.search_semantic(
            scope=scope, embedding=query_embedding, limit=CHANNEL_LIMIT
        )
        return _channel_candidates(
            [(memory, score) for memory, score in hits if score >= self._minimum_semantic_score],
            source_type=RetrievalSourceType.SEMANTIC,
            admit=admit,
        )

    async def graph(
        self,
        *,
        scope: Scope,
        query: str,
        graph_hops: int,
        admit: Callable[[CanonicalMemory], bool],
    ) -> list[RetrievalCandidate]:
        if not should_use_graph_retrieval(query):
            return []
        if not await self._graph_repository.is_available():
            return []
        depth = clamp_graph_depth(graph_hops)
        if self._graph_traversal is not None:
            paths = await self._graph_traversal.traverse_for_query(
                namespace_id=scope.namespace_id,
                query=query,
                depth=depth,
                project_id=scope.project_id,
            )
        else:
            paths = await self._graph_repository.search(
                GraphSearchRequest(
                    namespace_id=scope.namespace_id,
                    query=query,
                    depth=depth,
                )
            )
        path_version_ids: list[str] = []
        for path in paths:
            for memory_version_id in path.source_memory_version_ids:
                if memory_version_id not in path_version_ids:
                    path_version_ids.append(memory_version_id)
        hydrated = await self._store.get_memories_by_version_ids(
            scope=scope, version_ids=path_version_ids
        )
        memory_by_version_id = {memory.version.id: memory for memory in hydrated if admit(memory)}
        candidates: list[RetrievalCandidate] = []
        seen_versions: set[str] = set()
        for index, path in enumerate(paths, start=1):
            for memory_version_id in path.source_memory_version_ids:
                if memory_version_id in seen_versions:
                    continue
                memory = memory_by_version_id.get(memory_version_id)
                if memory is None:
                    continue
                candidates.append(
                    RetrievalCandidate(
                        memory,
                        RetrievalSourceType.GRAPH,
                        index,
                        graph_score(
                            seed_match_score=path.seed_match_score,
                            path_confidence=path.path_confidence,
                            path_length=path.path_length,
                        ),
                        graph_edge_id=path.edges[-1].uid if path.edges else None,
                    )
                )
                seen_versions.add(memory_version_id)
        return candidates


def is_live(memory: CanonicalMemory) -> bool:
    version = memory.version
    now = utc_now()
    if version.status not in (MemoryStatus.ACTIVE, MemoryStatus.CONTESTED):
        return False
    if version.valid_from > now:
        return False
    if version.valid_until is not None and version.valid_until <= now:
        return False
    return True


def _ranked_candidates(
    memories: list[CanonicalMemory],
    *,
    source_type: RetrievalSourceType,
    score_by_version_id: dict[str, float],
) -> list[RetrievalCandidate]:
    ordered = sorted(
        memories,
        key=lambda memory: score_by_version_id.get(memory.version.id, 0.0),
        reverse=True,
    )
    return [
        RetrievalCandidate(
            memory,
            source_type,
            rank,
            score_by_version_id.get(memory.version.id, 0.0),
        )
        for rank, memory in enumerate(ordered, start=1)
    ]


def _channel_candidates(
    hits: list[tuple[CanonicalMemory, float]],
    *,
    source_type: RetrievalSourceType,
    admit: Callable[[CanonicalMemory], bool],
) -> list[RetrievalCandidate]:
    candidates: list[RetrievalCandidate] = []
    rank = 1
    for memory, score in hits:
        if not admit(memory):
            continue
        candidates.append(RetrievalCandidate(memory, source_type, rank, score))
        rank += 1
    return candidates
