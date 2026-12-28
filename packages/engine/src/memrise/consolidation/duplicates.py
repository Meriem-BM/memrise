from collections.abc import Callable, Iterable
from dataclasses import dataclass

from memrise.core.models import CanonicalMemory, SimilarPair
from memrise.learning.restatement import Statement, facts_may_differ, numbers_differ

# Pairs whose cosine sits in this band are too close to be clearly distinct but
# too far to auto-merge, so an LLM equivalence judge decides. text-embedding-v4
# compresses paraphrases (differently phrased rules can score ~0.60), so the floor
# is deliberately low; the judge, not the embedding, is the precision layer here.
JUDGE_CANDIDATE_FLOOR = 0.45
# Cap LLM work per scope per run so the judge stays cheap regardless of scope size.
MAX_JUDGE_PAIRS = 40
# Bounds memory use per scope. The most similar pairs come first, so none that matter are cut
# unless a scope holds this many near-identical memories.
MAX_SIMILAR_PAIRS = 100_000

# Above this cosine similarity, two same-scope memories are treated as saying the
# same thing and merged into one survivor. Tuned against real text-embedding-v4
# vectors, whose paraphrase similarities are compressed: clean paraphrases land
# ~0.85-0.90 while distinct same-topic facts top out ~0.72, so this sits in that
# gap. It errs toward precision: hard paraphrases the model scores low (e.g.
# differently phrased rules at ~0.60) are left for the LLM equivalence judge.
# Single-linkage bridges paraphrases individually just under the bar.
MERGE_SIMILARITY_THRESHOLD = 0.85


@dataclass(frozen=True, slots=True)
class DuplicateCluster:
    survivor: CanonicalMemory
    duplicates: list[CanonicalMemory]


def _strength(memory: CanonicalMemory) -> tuple[float, int]:
    version = memory.version
    return (version.usefulness_score + version.confidence, version.version_number)


def _statement(memory: CanonicalMemory) -> Statement:
    return Statement(subject=memory.identity.subject, content=memory.version.content)


def _may_differ(a: CanonicalMemory, b: CanonicalMemory) -> bool:
    return facts_may_differ(_statement(a), _statement(b))


def merge_clusters(
    memories: list[CanonicalMemory],
    pairs: list[SimilarPair],
) -> list[DuplicateCluster]:
    """Clusters the embedding alone is allowed to merge."""
    return cluster_duplicates(
        memories,
        links=[
            (pair.left_id, pair.right_id)
            for pair in pairs
            if pair.similarity >= MERGE_SIMILARITY_THRESHOLD
        ],
        distinct=known_distinct_pairs(pairs),
        conflicts=_may_differ,
    )


def cluster_duplicates(
    memories: list[CanonicalMemory],
    *,
    links: Iterable[tuple[str, str]],
    distinct: set[frozenset[str]],
    conflicts: Callable[[CanonicalMemory, CanonicalMemory], bool] = lambda _a, _b: False,
) -> list[DuplicateCluster]:
    """Group linked memories; the strongest of each group survives.

    Uses single-linkage: a memory joins when it is linked to ANY member. Real paraphrases
    need this, because A~B and B~C can both clear the bar while A~C sits just under it.
    A memory that conflicts with any member never joins.
    """
    by_id = {memory.version.id: memory for memory in memories}
    neighbours: dict[str, list[str]] = {}
    for left, right in links:
        if left in by_id and right in by_id:
            neighbours.setdefault(left, []).append(right)
            neighbours.setdefault(right, []).append(left)

    assigned: set[str] = set()
    clusters: list[DuplicateCluster] = []
    for seed_id in sorted(neighbours, key=lambda item: _strength(by_id[item]), reverse=True):
        if seed_id in assigned:
            continue
        members = [seed_id]
        for member in members:  # grows while iterating, so links are followed transitively
            for other in neighbours[member]:
                if other in assigned or other in members:
                    continue
                if any(
                    frozenset((existing, other)) in distinct
                    or conflicts(by_id[existing], by_id[other])
                    for existing in members
                ):
                    continue
                members.append(other)
        if len(members) > 1:
            assigned.update(members)
            clusters.append(
                DuplicateCluster(
                    survivor=by_id[seed_id],
                    duplicates=[by_id[member] for member in members[1:]],
                )
            )
    return clusters


def pairs_to_judge(
    memories: list[CanonicalMemory],
    pairs: list[SimilarPair],
    *,
    limit: int = MAX_JUDGE_PAIRS,
) -> list[tuple[CanonicalMemory, CanonicalMemory]]:
    """The most similar pairs the embedding cannot settle, for the LLM equivalence judge.

    Pairs above the merge threshold qualify only when their wording may state another fact.
    Pairs with different numbers are never duplicates, and settled pairs are not asked twice.
    """
    by_id = {memory.version.id: memory for memory in memories}
    selected: list[tuple[CanonicalMemory, CanonicalMemory]] = []
    for pair in pairs:
        left, right = by_id.get(pair.left_id), by_id.get(pair.right_id)
        if left is None or right is None or pair.known_distinct:
            continue
        if numbers_differ(left.version.content, right.version.content):
            continue
        if pair.similarity >= MERGE_SIMILARITY_THRESHOLD and not _may_differ(left, right):
            continue
        selected.append((left, right))
        if len(selected) == limit:
            break
    return selected


def known_distinct_pairs(pairs: list[SimilarPair]) -> set[frozenset[str]]:
    return {frozenset((pair.left_id, pair.right_id)) for pair in pairs if pair.known_distinct}
