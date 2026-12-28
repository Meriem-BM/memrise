"""Fit memories into a token budget, with must_include rules first."""

from dataclasses import dataclass

from memrise.core.models import CanonicalMemory
from memrise.ports.providers import TokenCounter
from memrise.read.scoring import lexical_score

# must_include memories are packed first within a small reservation. Relevant ones that
# overflow it may use up to the second share, which keeps room for normal memories.
CRITICAL_RESERVED_SHARE = 0.2
CRITICAL_RESERVED_COUNT = 3
CRITICAL_RELEVANT_SHARE = 0.5


@dataclass(frozen=True, slots=True)
class ContextPacker:
    token_counter: TokenCounter

    def order_critical(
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
            cost = self._cost(memory)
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

    def pack(self, ordered: list[CanonicalMemory], token_budget: int) -> list[CanonicalMemory]:
        selected: list[CanonicalMemory] = []
        seen: set[str] = set()
        used = 0
        for memory in ordered:
            cost = self._cost(memory)
            if memory.version.id in seen or used + cost > token_budget:
                continue
            selected.append(memory)
            seen.add(memory.version.id)
            used += cost
        return selected

    def _cost(self, memory: CanonicalMemory) -> int:
        return self.token_counter.count(context_line(memory))


def context_line(memory: CanonicalMemory) -> str:
    """One memory with the UTC day it was stated, so the reader can place it in time."""
    return f"- [{memory.version.valid_from:%Y-%m-%d}] {memory.version.content}"
