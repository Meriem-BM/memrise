"""Pure relevance and applicability scores for retrieval candidates."""

from collections import defaultdict
from dataclasses import dataclass

from memrise.core.enums import RetrievalSourceType
from memrise.core.models import CanonicalMemory
from memrise.core.text import search_terms
from memrise.read.ranking import RankingConfig, normalized_rrf_score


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
