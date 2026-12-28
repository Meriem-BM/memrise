from asyncio import gather
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from memrise.core.enums import Criticality, MemoryStatus, RetrievalSourceType
from memrise.core.graph import GraphSearchRequest, clamp_graph_depth
from memrise.core.models import CanonicalMemory, RetrievalItem, RetrievalTrace, Scope
from memrise.core.text import search_terms
from memrise.core.time import utc_now
from memrise.graph.retrieval import GraphTraversalService, should_use_graph_retrieval
from memrise.ports.graph_repository import GraphRepository
from memrise.ports.graph_store import GraphClaimStore
from memrise.ports.ids import IdGenerator
from memrise.ports.providers import (
    EmbeddingProvider,
    RerankCandidate,
    Reranker,
    RerankerError,
    TokenCounter,
)
from memrise.ports.repositories import MemoryStore
from memrise.read.query_embedding_cache import QueryEmbeddingCache
from memrise.read.ranking import RankingConfig, normalized_rrf_score

# Per-channel candidate cap for the SQL-backed lexical and semantic searches.
CHANNEL_LIMIT = 50
# must_include memories are packed first within a small reservation. Relevant ones that
# overflow it may use up to the second share, which keeps room for normal memories.
CRITICAL_RESERVED_SHARE = 0.2
CRITICAL_RESERVED_COUNT = 3
CRITICAL_RELEVANT_SHARE = 0.5
# Bounded pool of must_include memories considered for the critical reservation.
CRITICAL_CHANNEL_LIMIT = 20


@dataclass(frozen=True, slots=True)
class RetrievalCandidate:
    memory: CanonicalMemory
    source_type: RetrievalSourceType
    rank: int
    score: float
    graph_edge_id: str | None = None


def reciprocal_rank_fusion(
    candidates: list[RetrievalCandidate],
    *,
    config: RankingConfig | None = None,
) -> dict[str, float]:
    ranking = config or RankingConfig()
    sources_by_version: dict[str, list[tuple[RetrievalSourceType, int]]] = defaultdict(list)
    for candidate in candidates:
        sources_by_version[candidate.memory.version.id].append(
            (candidate.source_type, candidate.rank)
        )
    return {
        version_id: normalized_rrf_score(sources, config=ranking)
        for version_id, sources in sources_by_version.items()
    }


def _term_overlap(query: str, text: str) -> float:
    query_terms = search_terms(query)
    if not query_terms:
        return 0.0
    return len(query_terms & search_terms(text)) / len(query_terms)


def lexical_score(query: str, memory: CanonicalMemory) -> float:
    return _term_overlap(
        query, f"{memory.identity.subject} {memory.identity.key} {memory.version.content}"
    )


def structured_score(query: str, memory: CanonicalMemory) -> float:
    return _term_overlap(query, f"{memory.identity.subject} {memory.identity.key}")


def scope_specificity(
    memory: CanonicalMemory,
    *,
    config: RankingConfig | None = None,
) -> float:
    ranking = config or RankingConfig()
    score = 0.0
    if memory.identity.user_id is not None:
        score += ranking.user_scope_boost
    if memory.identity.project_id is not None:
        score += ranking.project_scope_boost
    return score


def task_type_matches(memory: CanonicalMemory, task_type: str | None) -> bool | None:
    """Tri-state applicability check.

    Returns None when the memory declares no task types (always retrievable),
    True on a declared match (ranking boost), False on a declared mismatch
    (excluded for this task).
    """
    declared = _declared_task_types(memory.version.applicability)
    if not declared:
        return None
    if task_type is None:
        return None
    return task_type.strip().lower() in declared


def _declared_task_types(applicability: dict) -> frozenset[str]:
    raw = applicability.get("task_types", applicability.get("task_type"))
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list):
        values = [item for item in raw if isinstance(item, str)]
    else:
        return frozenset()
    return frozenset(value.strip().lower() for value in values if value.strip())


def graph_score(*, seed_match_score: float, path_confidence: float, path_length: int) -> float:
    depth_penalty = 1.0 if path_length <= 1 else 0.8
    return seed_match_score * path_confidence * depth_penalty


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


class RetrievalService:
    def __init__(
        self,
        *,
        store: MemoryStore,
        graph_repository: GraphRepository,
        graph_claim_store: GraphClaimStore | None = None,
        embedding_provider: EmbeddingProvider,
        token_counter: TokenCounter,
        ids: IdGenerator,
        ranking_config: RankingConfig | None = None,
        reranker: Reranker | None = None,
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
        self._token_counter = token_counter
        self._ids = ids
        self._ranking = ranking_config or RankingConfig()
        self._reranker = reranker

    async def retrieve(
        self,
        *,
        scope: Scope,
        query: str,
        task_type: str | None,
        token_budget: int,
        limit: int,
        graph_hops: int,
    ) -> tuple[str, list[CanonicalMemory], list[CanonicalMemory], str, int]:
        def admissible(memory: CanonicalMemory) -> bool:
            return (
                self._is_applicable(memory)
                and task_type_matches(memory, task_type) is not False
                and memory.version.criticality != Criticality.MUST_INCLUDE
            )

        # The channels are independent bounded lookups and each store call opens its
        # own SQLAlchemy session (no shared session is passed across tasks), so they
        # run concurrently to cut read latency. See #14 for candidate bounding.
        critical_pool, structured, lexical, semantic, graph = await gather(
            self._critical_pool(scope=scope, task_type=task_type),
            self._structured_candidates(scope=scope, query=query, admit=admissible),
            self._lexical_candidates(scope=scope, query=query, admit=admissible),
            self._semantic_candidates(scope=scope, query=query, admit=admissible),
            self._graph_candidates(
                scope=scope, query=query, graph_hops=graph_hops, admit=admissible
            ),
        )
        critical, critical_overflow = self._order_critical(critical_pool, query, token_budget)
        lexical_scores = {c.memory.version.id: c.score for c in lexical}
        semantic_scores = {c.memory.version.id: c.score for c in semantic}

        # Bounded ranking pool: the deduped union of channel candidates. Retrieval
        # never materializes the full active scope.
        normal_pool_by_id: dict[str, CanonicalMemory] = {}
        for candidate in [*structured, *lexical, *semantic, *graph]:
            normal_pool_by_id.setdefault(candidate.memory.version.id, candidate.memory)
        normal_pool = list(normal_pool_by_id.values())

        fused_scores = reciprocal_rank_fusion(
            lexical + structured + semantic + graph,
            config=self._ranking,
        )
        reranker_scores = await self._reranker_scores(
            query=query,
            pool=normal_pool,
            fused_scores=fused_scores,
        )
        pre_rerank = sorted(
            normal_pool,
            key=lambda memory: self._ranking_score(
                memory,
                task_type=task_type,
                fused_scores=fused_scores,
                reranker_scores={},
            ),
            reverse=True,
        )
        original_rank_by_version = {
            memory.version.id: rank for rank, memory in enumerate(pre_rerank, start=1)
        }
        ranked = sorted(
            normal_pool,
            key=lambda memory: self._ranking_score(
                memory,
                task_type=task_type,
                fused_scores=fused_scores,
                reranker_scores=reranker_scores,
            ),
            reverse=True,
        )
        selected = self._pack([*critical, *ranked[:limit], *critical_overflow], token_budget)
        selected_ids = {memory.version.id for memory in selected}
        retrieval_id = self._ids.new_id("retrieval")
        trace = RetrievalTrace(
            id=retrieval_id,
            namespace_id=scope.namespace_id,
            agent_id=scope.agent_id,
            query=query,
            task_type=task_type,
            project_id=scope.project_id,
            token_budget=token_budget,
            created_at=utc_now(),
        )
        best_source = _best_source_by_version(lexical + structured + semantic + graph)
        items = [
            RetrievalItem(
                retrieval_id=retrieval_id,
                memory_version_id=memory.version.id,
                source_type=RetrievalSourceType.CRITICAL,
                original_rank=rank,
                final_rank=rank,
                usefulness_score=memory.version.usefulness_score,
                selected_for_context=memory.version.id in selected_ids,
                token_count=self._token_counter.count(memory.version.content),
            )
            for rank, memory in enumerate([*critical, *critical_overflow], start=1)
        ]
        for rank, memory in enumerate(ranked, start=1):
            candidate = best_source.get(memory.version.id)
            is_graph = candidate is not None and candidate.source_type == RetrievalSourceType.GRAPH
            items.append(
                RetrievalItem(
                    retrieval_id=retrieval_id,
                    memory_version_id=memory.version.id,
                    graph_edge_id=candidate.graph_edge_id if candidate is not None else None,
                    source_type=(
                        candidate.source_type
                        if candidate is not None
                        else RetrievalSourceType.LEXICAL
                    ),
                    original_rank=original_rank_by_version[memory.version.id],
                    final_rank=rank,
                    lexical_score=lexical_scores.get(memory.version.id),
                    semantic_score=semantic_scores.get(memory.version.id),
                    graph_score=candidate.score if is_graph and candidate is not None else None,
                    usefulness_score=memory.version.usefulness_score,
                    selected_for_context=memory.version.id in selected_ids,
                    token_count=self._token_counter.count(memory.version.content),
                )
            )
        await self._store.save_retrieval_trace(trace, items)
        context = "\n".join(_context_line(memory) for memory in selected)
        used_tokens = self._token_counter.count(context)
        selected_critical = [
            memory for memory in selected if memory.version.criticality == Criticality.MUST_INCLUDE
        ]
        selected_normal = [
            memory for memory in selected if memory.version.criticality != Criticality.MUST_INCLUDE
        ]
        return retrieval_id, selected_critical, selected_normal, context, used_tokens

    async def _reranker_scores(
        self,
        *,
        query: str,
        pool: list[CanonicalMemory],
        fused_scores: dict[str, float],
    ) -> dict[str, float]:
        if self._reranker is None or not pool:
            return {}
        candidates = sorted(
            pool,
            key=lambda memory: fused_scores.get(memory.version.id, 0.0),
            reverse=True,
        )[: self._ranking.reranker_candidate_limit]
        try:
            result = await self._reranker.rerank(
                query=query,
                candidates=[
                    RerankCandidate(
                        memory_version_id=memory.version.id,
                        subject=memory.identity.subject,
                        key=memory.identity.key,
                        content=memory.version.content,
                    )
                    for memory in candidates
                ],
            )
        except RerankerError:
            return {}
        allowed = {memory.version.id for memory in candidates}
        ordered: list[str] = []
        seen: set[str] = set()
        for version_id in result.ordered_memory_version_ids:
            if version_id in allowed and version_id not in seen:
                ordered.append(version_id)
                seen.add(version_id)
        size = len(ordered)
        if size == 0:
            return {}
        return {version_id: (size - index) / size for index, version_id in enumerate(ordered)}

    def _relevance_score(
        self,
        version_id: str,
        *,
        fused_scores: dict[str, float],
        reranker_scores: dict[str, float],
    ) -> float:
        fused = fused_scores.get(version_id, 0.0)
        reranked = reranker_scores.get(version_id)
        if reranked is None:
            return fused
        weight = self._ranking.reranker_weight
        return fused * (1.0 - weight) + reranked * weight

    def _ranking_score(
        self,
        memory: CanonicalMemory,
        *,
        task_type: str | None,
        fused_scores: dict[str, float],
        reranker_scores: dict[str, float],
    ) -> float:
        return (
            self._relevance_score(
                memory.version.id,
                fused_scores=fused_scores,
                reranker_scores=reranker_scores,
            )
            + memory.version.usefulness_score * self._ranking.usefulness_weight
            + memory.version.confidence * self._ranking.confidence_weight
            + scope_specificity(memory, config=self._ranking)
            + (self._ranking.task_match_boost if task_type_matches(memory, task_type) else 0.0)
            - (
                self._ranking.contested_penalty
                if memory.version.status == MemoryStatus.CONTESTED
                else 0.0
            )
        )

    async def _critical_pool(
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
            if self._is_applicable(memory) and task_type_matches(memory, task_type) is not False
        ]

    async def _structured_candidates(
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

    async def _lexical_candidates(
        self,
        *,
        scope: Scope,
        query: str,
        admit: Callable[[CanonicalMemory], bool],
    ) -> list[RetrievalCandidate]:
        hits = await self._store.search_lexical(scope=scope, query=query, limit=CHANNEL_LIMIT)
        return _channel_candidates(hits, source_type=RetrievalSourceType.LEXICAL, admit=admit)

    async def _semantic_candidates(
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
            [
                (memory, score)
                for memory, score in hits
                if score >= self._ranking.minimum_semantic_score
            ],
            source_type=RetrievalSourceType.SEMANTIC,
            admit=admit,
        )

    async def _graph_candidates(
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

    def _is_applicable(self, memory: CanonicalMemory) -> bool:
        version = memory.version
        now = utc_now()
        if version.status not in (MemoryStatus.ACTIVE, MemoryStatus.CONTESTED):
            return False
        if version.valid_from > now:
            return False
        if version.valid_until is not None and version.valid_until <= now:
            return False
        return True

    def _order_critical(
        self,
        memories: list[CanonicalMemory],
        query: str,
        token_budget: int,
    ) -> tuple[list[CanonicalMemory], list[CanonicalMemory]]:
        """Split critical memories into those packed before and after normal results."""
        first: list[CanonicalMemory] = []
        overflow: list[CanonicalMemory] = []
        used = 0
        for memory in sorted(memories, key=lambda item: lexical_score(query, item), reverse=True):
            cost = self._context_cost(memory)
            reserved = (
                len(first) < CRITICAL_RESERVED_COUNT
                and used + cost <= token_budget * CRITICAL_RESERVED_SHARE
            )
            relevant = (
                lexical_score(query, memory) > 0.0
                and used + cost <= token_budget * CRITICAL_RELEVANT_SHARE
            )
            if reserved or relevant:
                first.append(memory)
                used += cost
            else:
                overflow.append(memory)
        return first, overflow

    def _pack(self, ordered: list[CanonicalMemory], token_budget: int) -> list[CanonicalMemory]:
        selected: list[CanonicalMemory] = []
        seen: set[str] = set()
        used = 0
        for memory in ordered:
            cost = self._context_cost(memory)
            if memory.version.id in seen or used + cost > token_budget:
                continue
            selected.append(memory)
            seen.add(memory.version.id)
            used += cost
        return selected

    def _context_cost(self, memory: CanonicalMemory) -> int:
        return self._token_counter.count(_context_line(memory))


def _context_line(memory: CanonicalMemory) -> str:
    return f"- {memory.version.content}"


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


def _best_source_by_version(
    candidates: list[RetrievalCandidate],
) -> dict[str, RetrievalCandidate]:
    """Pick one attributable source per memory: graph wins, then the best rank."""
    best: dict[str, RetrievalCandidate] = {}
    for candidate in candidates:
        version_id = candidate.memory.version.id
        current = best.get(version_id)
        if current is None:
            best[version_id] = candidate
            continue
        if current.source_type == RetrievalSourceType.GRAPH:
            continue
        if candidate.source_type == RetrievalSourceType.GRAPH or candidate.rank < current.rank:
            best[version_id] = candidate
    return best
