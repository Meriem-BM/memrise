from datetime import datetime

from memrise.consolidation.duplicates import (
    JUDGE_CANDIDATE_FLOOR,
    MAX_SIMILAR_PAIRS,
    MERGE_SIMILARITY_THRESHOLD,
    DuplicateCluster,
    cluster_duplicates,
    known_distinct_pairs,
    merge_clusters,
    pairs_to_judge,
)
from memrise.core.models import CanonicalMemory, Scope, SimilarPair
from memrise.ports.providers import CompletionProvider
from memrise.ports.repositories import MemoryStore


async def _supersede_clusters(
    store: MemoryStore, clusters: list[DuplicateCluster], *, now: datetime
) -> int:
    superseded = 0
    for cluster in clusters:
        superseded += await store.supersede_memories_as_duplicates(
            survivor_version_id=cluster.survivor.version.id,
            duplicate_version_ids=[duplicate.version.id for duplicate in cluster.duplicates],
            now=now,
        )
    return superseded


async def _load_pairs(
    store: MemoryStore, scope: Scope, *, floor: float
) -> tuple[list[CanonicalMemory], list[SimilarPair]]:
    pairs = await store.find_similar_pairs(scope=scope, floor=floor, limit=MAX_SIMILAR_PAIRS)
    ids = {version_id for pair in pairs for version_id in (pair.left_id, pair.right_id)}
    return await store.get_memories_by_version_ids(scope=scope, version_ids=sorted(ids)), pairs


async def merge_scope_duplicates(store: MemoryStore, *, scope: Scope, now: datetime) -> int:
    """Embedding-only merge of near-duplicate active memories in one scope."""
    memories, pairs = await _load_pairs(store, scope, floor=MERGE_SIMILARITY_THRESHOLD)
    return await _supersede_clusters(store, merge_clusters(memories, pairs), now=now)


class MemoryDedupeService:
    """Periodic safety net: sweep every active scope and merge near-duplicates.

    Two tiers. First, an embedding auto-merge collapses memories the model scores
    as clearly the same. Then, when a completion provider is configured, an LLM
    equivalence judge decides the ambiguous middle band where embeddings are
    unreliable (text-embedding-v4 compresses paraphrases), catching duplicates
    like differently phrased rules that cosine alone cannot separate from distinct
    facts. Write-time prevention still stops most duplicates before they are ever
    created; this cleans up the rest, including pre-existing backlog. Pairs the judge
    calls distinct are remembered, so each is paid for once and later runs move on.
    """

    def __init__(
        self,
        *,
        store: MemoryStore,
        completion_provider: CompletionProvider | None = None,
    ) -> None:
        self._store = store
        self._completion_provider = completion_provider

    async def run(self, now: datetime) -> int:
        total = 0
        for scope in await self._store.list_active_scopes():
            total += await self._dedupe_scope(scope, now)
        return total

    async def _dedupe_scope(self, scope: Scope, now: datetime) -> int:
        if self._completion_provider is None:
            return await merge_scope_duplicates(self._store, scope=scope, now=now)
        memories, pairs = await _load_pairs(self._store, scope, floor=JUDGE_CANDIDATE_FLOOR)
        clusters = merge_clusters(memories, pairs)
        superseded = await _supersede_clusters(self._store, clusters, now=now)
        merged = {duplicate.version.id for cluster in clusters for duplicate in cluster.duplicates}
        remaining = [memory for memory in memories if memory.version.id not in merged]
        return superseded + await self._judge_and_merge(scope, remaining, pairs, now=now)

    async def _judge_and_merge(
        self,
        scope: Scope,
        memories: list[CanonicalMemory],
        pairs: list[SimilarPair],
        *,
        now: datetime,
    ) -> int:
        assert self._completion_provider is not None
        candidates = pairs_to_judge(memories, pairs)
        if not candidates:
            return 0
        result = await self._completion_provider.judge_duplicate_pairs(
            pairs=[
                {
                    "left_id": left.version.id,
                    "left_content": left.version.content,
                    "right_id": right.version.id,
                    "right_content": right.version.content,
                }
                for left, right in candidates
            ],
            context={
                "namespace_id": scope.namespace_id,
                "agent_id": scope.agent_id,
                "project_id": scope.project_id,
            },
        )
        # The model may only settle pairs it was asked about.
        asked = {frozenset((left.version.id, right.version.id)) for left, right in candidates}
        verdicts = [
            verdict
            for verdict in result.verdicts
            if frozenset((verdict.left_id, verdict.right_id)) in asked
        ]
        rejected = [(item.left_id, item.right_id) for item in verdicts if not item.equivalent]
        await self._store.save_distinct_pairs(rejected, now=now)
        clusters = cluster_duplicates(
            memories,
            links=[(item.left_id, item.right_id) for item in verdicts if item.equivalent],
            distinct=known_distinct_pairs(pairs) | {frozenset(pair) for pair in rejected},
        )
        return await _supersede_clusters(self._store, clusters, now=now)
