import logging
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient

from memrise.core.errors import MemoryRejectedError, RetrievalNotFoundError

pytestmark = pytest.mark.asyncio

REMEMBER = {
    "namespace_id": "ns",
    "agent_id": "agent",
    "subject": "Atlas",
    "key": "pm",
    "content": "Atlas uses pnpm",
    "type": "fact",
}


def _raise(error: Exception):
    async def method(*_: object, **__: object) -> None:
        raise error

    return method


async def test_unexpected_error_is_logged(
    client: AsyncClient, auth_headers, mock_memory, caplog: pytest.LogCaptureFixture
) -> None:
    mock_memory.get_retrieval = _raise(RuntimeError("boom"))
    with caplog.at_level(logging.ERROR):
        response = await client.get("/v1/retrievals/r1", headers=auth_headers)

    assert response.status_code == 500
    assert "boom" not in response.text
    record = next(record for record in caplog.records if record.exc_info)
    assert response.json()["error"]["request_id"] in record.getMessage()


async def test_engine_errors_map_to_status_codes(
    client: AsyncClient, auth_headers, mock_memory
) -> None:
    mock_memory.get_retrieval = _raise(RetrievalNotFoundError("r1"))
    mock_memory.remember = _raise(MemoryRejectedError("candidate:possible_secret"))

    missing = await client.get("/v1/retrievals/r1", headers=auth_headers)
    rejected = await client.post("/v1/memories", json=REMEMBER, headers=auth_headers)

    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "memory_rejected"


@pytest.mark.parametrize("valid_until", ["tomorrow", "2027-01-01T00:00:00"])
async def test_malformed_validity_is_a_client_error(
    client: AsyncClient, auth_headers, valid_until: str
) -> None:
    response = await client.post(
        "/v1/memories", json={**REMEMBER, "valid_until": valid_until}, headers=auth_headers
    )
    assert response.status_code == 422


async def test_chunked_body_is_limited(client: AsyncClient, auth_headers) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b" " * 600_000

    response = await client.post("/v1/memories", content=chunks(), headers=auth_headers)
    assert response.status_code == 413
    assert response.json()["error"]["request_id"]


async def test_chunked_body_within_limit_is_accepted(client: AsyncClient, auth_headers) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"query": "atlas",'
        yield b'"namespace_id": "ns", "agent_id": "agent"}'

    response = await client.post(
        "/v1/agent/respond",
        content=chunks(),
        headers={**auth_headers, "content-type": "application/json"},
    )
    assert response.status_code == 201


async def test_unauthorized_response_has_request_id(client: AsyncClient) -> None:
    response = await client.get("/v1/jobs/x", headers={"x-api-key": "wrong"})
    assert response.status_code == 401
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


async def test_non_ascii_key_is_unauthorized(client: AsyncClient) -> None:
    response = await client.get("/v1/jobs/x", headers={b"x-api-key": "clé".encode("latin-1")})
    assert response.status_code == 401
