"""Path parameters must stay inside their own URL path segment.

An ID such as "../keys/k" must not re-route the authenticated request to a
different endpoint. Lives under tests/custom/ so Fern preserves it and a
regeneration that drops the encoding fails CI.
"""

import asyncio

import httpx
import pytest

from hedra import AsyncHedra, Hedra


def _client(captured: list) -> Hedra:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    return Hedra(api_key="test-key", httpx_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_job_delete_percent_encodes_traversal() -> None:
    captured: list = []
    _client(captured).jobs.delete("../keys/k")

    (request,) = captured
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/v3/jobs/..%2Fkeys%2Fk"


@pytest.mark.parametrize("value", ["a?b=c", "a#b", "a b", "a%2Fb"])
def test_reserved_characters_are_encoded(value: str) -> None:
    captured: list = []
    _client(captured).keys.revoke(value)

    (request,) = captured
    assert request.url.raw_path.startswith(b"/v3/keys/")
    assert request.url.query == b""
    assert request.url.fragment == ""
    segment = request.url.raw_path[len(b"/v3/keys/") :]
    assert b"/" not in segment
    assert httpx.URL("https://x/" + segment.decode()).path == "/" + value


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_dot_and_empty_segments_are_rejected(value: str) -> None:
    captured: list = []
    client = _client(captured)
    with pytest.raises(ValueError):
        client.jobs.get(value)
    with pytest.raises(ValueError):
        client.log_drains.delete_log_drain(value)
    assert captured == []


def test_async_client_percent_encodes_traversal() -> None:
    captured: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    client = AsyncHedra(api_key="test-key", httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    asyncio.run(client.jobs.delete("../keys/k"))

    (request,) = captured
    assert request.url.raw_path == b"/v3/jobs/..%2Fkeys%2Fk"
