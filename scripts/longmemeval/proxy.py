"""A local stand-in for the Qwen endpoint that caches, meters and caps spending.

The engine is pointed at it through ALIBABA_CLOUD_BASE_URL, so the benchmark runs the
real provider code. Identical requests are paid for once, across runs.
"""

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

# USD per million tokens, Singapore, prompts up to 256K tokens (checked 2026-12-28).
PRICES = {"qwen3.6-flash": (0.25, 1.5), "text-embedding-v4": (0.07, 0.0)}
# Held back per chat call until its real usage is known. Thinking can be long.
RESERVED_OUTPUT_TOKENS = 8_000

Upstream = Callable[[str, dict[str, object]], Awaitable[tuple[int, dict[str, object]]]]


class SpendingProxy:
    def __init__(self, *, upstream: Upstream, cache_dir: Path, max_usd: float) -> None:
        self._upstream = upstream
        self._cache_dir = cache_dir
        self._max_usd = max_usd
        self._reserved = 0.0
        self._inflight: dict[str, asyncio.Task[tuple[int, dict[str, object]]]] = {}
        self.usage: Counter[str] = Counter()
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Everything this cache ever cost, so the cap also holds across runs.
        self.spent = sum(
            json.loads(path.read_text(encoding="utf-8"))["usd"] for path in cache_dir.glob("*.json")
        )
        self.app = FastAPI()
        self.app.post("/v1/{endpoint:path}")(self._handle)

    async def _handle(self, endpoint: str, request: Request) -> JSONResponse:
        status, body = await self.call(endpoint, await request.json())
        return JSONResponse(body, status_code=status)

    async def call(
        self, endpoint: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        canonical = json.dumps([endpoint, payload], sort_keys=True, ensure_ascii=False)
        key = hashlib.sha256(canonical.encode()).hexdigest()
        path = self._cache_dir / f"{key}.json"
        if path.exists():
            self.usage["cache_hits"] += 1
            return 200, json.loads(path.read_text(encoding="utf-8"))["body"]
        # A client that timed out and retries joins the call it already paid for.
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._pay(endpoint, payload, path, len(canonical)))
            self._inflight[key] = task
            task.add_done_callback(lambda _: self._inflight.pop(key, None))
        return await asyncio.shield(task)

    async def _pay(
        self, endpoint: str, payload: dict[str, object], path: Path, characters: int
    ) -> tuple[int, dict[str, object]]:
        model = str(payload.get("model"))
        if model not in PRICES:
            return 400, {"error": {"message": f"no known price for model {model!r}"}}
        input_price, output_price = PRICES[model]
        output = RESERVED_OUTPUT_TOKENS if endpoint == "chat/completions" else 0
        # Two characters per token overestimates English, which is the safe direction.
        reserve = (characters / 2 * input_price + output * output_price) / 1e6
        if self.spent + self._reserved + reserve > self._max_usd:
            self.usage["refused_over_budget"] += 1
            return 402, {"error": {"message": f"spending cap of ${self._max_usd} reached"}}
        self._reserved += reserve
        try:
            status, body = await self._upstream(endpoint, payload)
        finally:
            self._reserved -= reserve
        self.usage[f"{model}:status_{status}"] += 1
        if status != 200:
            return status, body
        usage = body.get("usage")
        counts = usage if isinstance(usage, dict) else {}
        prompt = int(counts.get("prompt_tokens") or counts.get("total_tokens") or 0)
        completion = int(counts.get("completion_tokens") or 0)
        usd = (prompt * input_price + completion * output_price) / 1e6
        self.spent += usd
        self.usage[f"{model}:input_tokens"] += prompt
        self.usage[f"{model}:output_tokens"] += completion
        record = json.dumps({"usd": usd, "body": body})
        await asyncio.to_thread(path.write_text, record, encoding="utf-8")
        return status, body


def paid_upstream(base_url: str, api_key: str) -> Upstream:
    client = httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=180,
    )

    async def send(endpoint: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
        try:
            response = await client.post(endpoint, json=payload)
            return response.status_code, response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return 502, {"error": {"message": type(exc).__name__}}

    return send
