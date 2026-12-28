"""Free replies shaped like the real ones, to test the harness and count calls."""

import hashlib
import json
import random


async def dry_run_upstream(
    endpoint: str, payload: dict[str, object]
) -> tuple[int, dict[str, object]]:
    # About four characters per token, for estimates only.
    prompt_tokens = len(json.dumps(payload, ensure_ascii=False)) // 4
    if endpoint == "embeddings":
        texts = payload["input"]
        assert isinstance(texts, list)
        return 200, {
            "object": "list",
            "model": payload["model"],
            "data": [
                {"object": "embedding", "index": index, "embedding": _vector(str(text))}
                for index, text in enumerate(texts)
            ],
            "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
        }
    messages = payload["messages"]
    assert isinstance(messages, list)
    return 200, {
        "id": "dry-run",
        "object": "chat.completion",
        "created": 0,
        "model": payload["model"],
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": _reply(messages[-1]["content"])},
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 0},
    }


def _reply(content: str) -> str:
    try:
        text = json.loads(content).get("text")
    except ValueError, AttributeError:
        return "no"
    if not text:
        return "I do not know."
    quote = " ".join(text.split()[:25])
    return json.dumps(
        {
            "schema_version": "memory_extraction_v1",
            "classification": {
                "should_extract": True,
                "durability": "durable",
                "knowledge_classes": ["fact"],
                "reason_codes": ["dry_run"],
                "sensitivity": "normal",
            },
            "candidates": [
                {
                    "type": "fact",
                    "subject": "user",
                    "key": f"k{hashlib.sha256(text.encode()).hexdigest()[:12]}",
                    "content": quote,
                    "confidence": 0.9,
                    "importance": 0.8,
                    "criticality": "normal",
                    "evidence_quote": quote,
                }
            ],
            "model_name": "dry-run",
            "prompt_version": "memory_extraction_v1",
        }
    )


def _vector(text: str) -> list[float]:
    rng = random.Random(text)
    return [rng.gauss(0, 1) for _ in range(1024)]
