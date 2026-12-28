from memrise.core.enums import Criticality, RetrievalSourceType
from memrise.core.models import CanonicalMemory, Scope
from memrise.read.retrieval import RetrievalService
from memrise.runtime.ids import UuidGenerator
from memrise.runtime.token_counter import ApproximateTokenCounter
from tests.mocks.graph_repository import GraphRepositoryStub
from tests.mocks.memory_store import MemoryStoreStub, make_memory
from tests.mocks.providers import MockEmbeddingProvider

SCOPE = Scope(namespace_id="ns", agent_id="agent", user_id="user", project_id="atlas")


def _memory(name: str, words: int, *, critical: bool = True) -> CanonicalMemory:
    return make_memory(
        memory_id=f"mem_{name}",
        version_id=name,
        key=name,
        content=" ".join(["deploy", *["word"] * (words - 1)]),
        criticality=Criticality.MUST_INCLUDE if critical else Criticality.NORMAL,
    )


async def _retrieve(memories: list[CanonicalMemory], *, budget: int = 100, query: str = "deploy"):
    store = MemoryStoreStub(memories=memories)
    service = RetrievalService(
        store=store,
        graph_repository=GraphRepositoryStub(available=False),
        embedding_provider=MockEmbeddingProvider(),
        token_counter=ApproximateTokenCounter(),
        ids=UuidGenerator(),
    )
    retrieval_id, critical, normal, context, used = await service.retrieve(
        scope=SCOPE, query=query, task_type=None, token_budget=budget, limit=10, graph_hops=1
    )
    assert used == ApproximateTokenCounter().count(context)
    assert used <= budget
    return (
        [memory.version.id for memory in critical],
        [memory.version.id for memory in normal],
        store.retrieval_items[retrieval_id],
    )


async def test_rule_larger_than_reservation_still_fits_general_budget() -> None:
    critical, _, _ = await _retrieve([_memory("rule", 40)])
    assert critical == ["rule"]


async def test_large_rule_does_not_hide_smaller_ones() -> None:
    critical, _, _ = await _retrieve([_memory("large", 200), _memory("small", 10)])
    assert critical == ["small"]


async def test_overflowing_rules_leave_room_for_normal_memories() -> None:
    rules = [_memory(f"rule{index}", 15) for index in range(10)]
    critical, normal, _ = await _retrieve([*rules, _memory("fact", 20, critical=False)])
    assert normal == ["fact"]
    assert len(critical) >= 3


async def test_trace_records_selected_and_omitted_rules() -> None:
    _, _, items = await _retrieve([_memory("large", 200), _memory("small", 10)])
    traced = {
        item.memory_version_id: item.selected_for_context
        for item in items
        if item.source_type == RetrievalSourceType.CRITICAL
    }
    assert traced == {"large": False, "small": True}


async def test_context_never_exceeds_budget() -> None:
    await _retrieve([_memory(f"fact{index}", 9, critical=False) for index in range(20)], budget=64)
