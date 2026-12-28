import asyncio
from pathlib import Path

from scripts.longmemeval.proxy import SpendingProxy

CHAT: dict[str, object] = {"model": "qwen3.6-flash", "messages": []}


class _Upstream:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(
        self, endpoint: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        self.calls += 1
        await asyncio.sleep(0)
        return 200, {"usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}}


async def test_identical_requests_are_paid_once_even_across_runs(tmp_path: Path) -> None:
    upstream = _Upstream()
    proxy = SpendingProxy(upstream=upstream, cache_dir=tmp_path, max_usd=1)
    await asyncio.gather(*(proxy.call("chat/completions", CHAT) for _ in range(3)))
    await proxy.call("chat/completions", CHAT)

    restarted = SpendingProxy(upstream=upstream, cache_dir=tmp_path, max_usd=1)
    await restarted.call("chat/completions", CHAT)

    assert upstream.calls == 1
    assert restarted.spent == proxy.spent == 0.25


async def test_cap_refuses_before_paying(tmp_path: Path) -> None:
    upstream = _Upstream()
    proxy = SpendingProxy(upstream=upstream, cache_dir=tmp_path, max_usd=0.26)
    assert (await proxy.call("chat/completions", CHAT))[0] == 200
    assert (await proxy.call("chat/completions", {**CHAT, "seed": 1}))[0] == 402
    assert upstream.calls == 1


async def test_unknown_model_is_refused(tmp_path: Path) -> None:
    upstream = _Upstream()
    proxy = SpendingProxy(upstream=upstream, cache_dir=tmp_path, max_usd=1)
    assert (await proxy.call("chat/completions", {"model": "other"}))[0] == 400
    assert upstream.calls == 0
