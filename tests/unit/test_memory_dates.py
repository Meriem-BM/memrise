"""When something happened must survive from capture to the answer."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from memrise.core.enums import EpisodeKind, MemoryType
from memrise.core.models import Episode
from memrise.core.time import describe_moment, utc_now
from memrise.ports.providers import ExtractedMemoryCandidate
from memrise.read.packing import context_line
from memrise.schemas.requests import AgentRespondRequest, CaptureEvent
from tests.mocks.memory_store import MemoryStoreStub, make_memory
from tests.mocks.providers import MockCompletionProvider, single_candidate_result
from tests.unit.test_write_service import _service

SAID_AT = datetime(2023, 5, 30, 23, 40, tzinfo=UTC)


def _episode() -> Episode:
    return Episode(
        id="episode_test",
        namespace_id="ns",
        agent_id="agent",
        session_id="session",
        kind=EpisodeKind.USER_MESSAGE,
        content="I moved to Paris yesterday.",
        created_at=utc_now(),
        occurred_at=SAID_AT,
    )


async def test_extraction_sees_the_date_and_the_memory_keeps_it() -> None:
    store = MemoryStoreStub()
    await store.save_episode(_episode())
    completion = MockCompletionProvider(
        result=single_candidate_result(
            ExtractedMemoryCandidate.model_validate(
                {
                    "type": MemoryType.FACT,
                    "subject": "user",
                    "key": "home_city",
                    "content": "The user moved to Paris on 2023-05-29.",
                    "confidence": 0.9,
                    "importance": 0.8,
                    "criticality": "normal",
                    "evidence_quote": "I moved to Paris yesterday.",
                }
            )
        )
    )

    await _service(store, completion).extract_episode("episode_test", utc_now())

    assert completion.captured[0][1]["occurred_at"] == "Tuesday 2023-05-30 23:40 UTC"
    (memory,) = store.memories
    assert memory.version.valid_from == SAID_AT


def test_context_line_starts_with_the_date() -> None:
    memory = make_memory(content="The user moved to Paris.", valid_from=SAID_AT)
    assert context_line(memory) == "- [2023-05-30] The user moved to Paris."


def test_moments_are_described_in_utc() -> None:
    assert describe_moment(SAID_AT) == "Tuesday 2023-05-30 23:40 UTC"


def test_capture_event_date_needs_a_timezone_and_cannot_be_in_the_future() -> None:
    event = {"kind": "user_message", "content": "hello"}
    offset = CaptureEvent.model_validate({**event, "occurred_at": "2023-05-30T23:40:00+02:00"})
    assert offset.occurred_at == datetime(2023, 5, 30, 21, 40, tzinfo=UTC)
    for invalid in ("2023-05-30T23:40:00", (utc_now() + timedelta(hours=1)).isoformat()):
        with pytest.raises(ValidationError):
            CaptureEvent.model_validate({**event, "occurred_at": invalid})


def test_respond_accepts_the_time_of_the_question() -> None:
    request = AgentRespondRequest.model_validate(
        {"namespace_id": "ns", "agent_id": "a", "query": "q", "asked_at": "2023-06-01T00:00:00Z"}
    )
    assert request.asked_at == datetime(2023, 6, 1, tzinfo=UTC)
