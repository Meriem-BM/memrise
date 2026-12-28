from asyncio import gather

from memrise.core.enums import Criticality, MemoryStatus, RetrievalSourceType
from memrise.core.models import CanonicalMemory, RetrievalItem, RetrievalTrace, Scope
from memrise.core.time import utc_now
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
from memrise.read.channels import RetrievalChannels, is_live
from memrise.read.packing import ContextPacker, context_line
from memrise.read.ranking import RankingConfig
from memrise.read.scoring import (
    RetrievalCandidate,
    reciprocal_rank_fusion,
    scope_specificity,
    task_type_matches,
)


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
        self._ranking = ranking_config or RankingConfig()
        self._channels = RetrievalChannels(
            store=store,
            graph_repository=graph_repository,
            graph_claim_store=graph_claim_store,
            embedding_provider=embedding_provider,
            minimum_semantic_score=self._ranking.minimum_semantic_score,
        )
        self._packer = ContextPacker(token_counter)
        self._token_counter = token_counter
        self._ids = ids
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
                is_live(memory)
                and task_type_matches(memory, task_type) is not False
                and memory.version.criticality != Criticality.MUST_INCLUDE
            )

        # The channels are independent bounded lookups and each store call opens its
        # own SQLAlchemy session (no shared session is passed across tasks), so they
        # run concurrently to cut read latency. See #14 for candidate bounding.
        critical_pool, structured, lexical, semantic, graph = await gather(
            self._channels.critical(scope=scope, task_type=task_type),
            self._channels.structured(scope=scope, query=query, admit=admissible),
            self._channels.lexical(scope=scope, query=query, admit=admissible),
            self._channels.semantic(scope=scope, query=query, admit=admissible),
            self._channels.graph(scope=scope, query=query, graph_hops=graph_hops, admit=admissible),
        )
        critical, critical_overflow = self._packer.order_critical(
            critical_pool, query, token_budget
        )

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

        def rank_by(reranked: dict[str, float]) -> list[CanonicalMemory]:
            return sorted(
                normal_pool,
                key=lambda memory: self._ranking_score(
                    memory,
                    task_type=task_type,
                    fused_scores=fused_scores,
                    reranker_scores=reranked,
                ),
                reverse=True,
            )

        original_rank = {
            memory.version.id: rank for rank, memory in enumerate(rank_by({}), start=1)
        }
        ranked = rank_by(reranker_scores)
        selected = self._packer.pack([*critical, *ranked[:limit], *critical_overflow], token_budget)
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
        items = [
            *self._critical_items(retrieval_id, [*critical, *critical_overflow], selected_ids),
            *self._ranked_items(
                retrieval_id,
                ranked,
                selected_ids,
                original_rank=original_rank,
                channel_hits=[*lexical, *structured, *semantic, *graph],
            ),
        ]
        await self._store.save_retrieval_trace(trace, items)
        context = "\n".join(context_line(memory) for memory in selected)
        used_tokens = self._token_counter.count(context)
        selected_critical = [
            memory for memory in selected if memory.version.criticality == Criticality.MUST_INCLUDE
        ]
        selected_normal = [
            memory for memory in selected if memory.version.criticality != Criticality.MUST_INCLUDE
        ]
        return retrieval_id, selected_critical, selected_normal, context, used_tokens

    def _critical_items(
        self, retrieval_id: str, memories: list[CanonicalMemory], selected_ids: set[str]
    ) -> list[RetrievalItem]:
        return [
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
            for rank, memory in enumerate(memories, start=1)
        ]

    def _ranked_items(
        self,
        retrieval_id: str,
        ranked: list[CanonicalMemory],
        selected_ids: set[str],
        *,
        original_rank: dict[str, int],
        channel_hits: list[RetrievalCandidate],
    ) -> list[RetrievalItem]:
        best_source = _best_source_by_version(channel_hits)
        lexical_scores = _scores(channel_hits, RetrievalSourceType.LEXICAL)
        semantic_scores = _scores(channel_hits, RetrievalSourceType.SEMANTIC)
        items: list[RetrievalItem] = []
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
                    original_rank=original_rank[memory.version.id],
                    final_rank=rank,
                    lexical_score=lexical_scores.get(memory.version.id),
                    semantic_score=semantic_scores.get(memory.version.id),
                    graph_score=candidate.score if is_graph and candidate is not None else None,
                    usefulness_score=memory.version.usefulness_score,
                    selected_for_context=memory.version.id in selected_ids,
                    token_count=self._token_counter.count(memory.version.content),
                )
            )
        return items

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


def _scores(
    candidates: list[RetrievalCandidate], source_type: RetrievalSourceType
) -> dict[str, float]:
    return {
        candidate.memory.version.id: candidate.score
        for candidate in candidates
        if candidate.source_type == source_type
    }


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
