import json
from datetime import UTC, datetime

import httpx
import openai
import pytest

from memrise.integrations.qwen import providers
from memrise.ports.providers import RerankCandidate
from memrise.runtime.settings import MemorySettings


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture request bodies from the real OpenAI client without a network."""
    bodies: list[dict[str, object]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        message = {"role": "assistant", "content": "{}"}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx.Response(200, json={**body, "choices": [choice]})

    real_client = openai.AsyncOpenAI
    transport = httpx.MockTransport(reply)
    monkeypatch.setattr(
        providers,
        "AsyncOpenAI",
        lambda **options: real_client(
            **options, http_client=httpx.AsyncClient(transport=transport)
        ),
    )
    return bodies


async def _call_every_prompt(settings: MemorySettings) -> None:
    completion = providers.QwenCompletionProvider(settings)
    pair: dict[str, object] = {"left_id": "a", "right_id": "b"}
    await completion.judge_duplicate_pairs(pairs=[pair], context={})
    await completion.answer_question(
        query="q", context="", memories=[], asked_at=datetime(2023, 5, 30, 23, 40, tzinfo=UTC)
    )
    candidate = RerankCandidate.model_construct(memory_version_id="v", content="c")
    await providers.QwenMemoryReranker(settings).rerank(query="q", candidates=[candidate])


@pytest.mark.parametrize("enabled", [False, True])
async def test_every_chat_call_states_the_thinking_mode(
    sent: list[dict[str, object]], enabled: bool
) -> None:
    settings = MemorySettings.model_validate(
        {"ALIBABA_CLOUD_API_KEY": "test", "QWEN_ENABLE_THINKING": enabled}
    )
    await _call_every_prompt(settings)

    assert [body["enable_thinking"] for body in sent] == [enabled] * 3
    messages = sent[1]["messages"]
    assert isinstance(messages, list)
    assert json.loads(messages[1]["content"])["current_time"] == "Tuesday 2023-05-30 23:40 UTC"


def test_thinking_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QWEN_ENABLE_THINKING", raising=False)
    assert MemorySettings(_env_file=None).qwen_enable_thinking is False  # type: ignore[call-arg]
