"""Path parameters must stay inside their resource's URL path.

An ID such as "../keys/k" must not re-route the authenticated request to a
different endpoint. Lives under tests/custom/ so Fern preserves it and a
regeneration that drops the encoding fails CI.
"""

from urllib.parse import unquote

import httpx
import pytest

from hedra import AsyncHedra, Hedra
from hedra.core.api_error import ApiError

KEYS_PREFIX = b"/v3/keys/"


def _client_with_capture(captured: list[httpx.Request]) -> Hedra:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    return Hedra(api_key="test-key", httpx_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_job_delete_percent_encodes_traversal() -> None:
    captured: list[httpx.Request] = []
    _client_with_capture(captured).jobs.delete("../keys/k")

    (request,) = captured
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/v3/jobs/..%2Fkeys%2Fk"


@pytest.mark.parametrize("value", ["a?b=c", "a#b", "a b", "a%2Fb"])
def test_reserved_characters_are_encoded(value: str) -> None:
    captured: list[httpx.Request] = []
    _client_with_capture(captured).keys.revoke(value)

    (request,) = captured
    assert request.url.raw_path.startswith(KEYS_PREFIX)
    assert request.url.query == b""
    assert request.url.fragment == ""
    segment = request.url.raw_path[len(KEYS_PREFIX) :]
    assert b"/" not in segment
    assert unquote(segment.decode()) == value


def test_legacy_org_name_model_id_is_encoded_not_rejected() -> None:
    # Chat models' legacy_public_id contains "/" (served by GET /v3/models/{org}/{name}).
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(418, text="not json")

    client = Hedra(api_key="test-key", httpx_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ApiError):
        client.models.get("zai-org/glm-5.3")

    (request,) = captured
    assert request.url.raw_path == b"/v3/models/zai-org%2Fglm-5.3"


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_dot_and_empty_segments_are_rejected(value: str) -> None:
    captured: list[httpx.Request] = []
    client = _client_with_capture(captured)
    with pytest.raises(ValueError):
        client.jobs.get(value)
    with pytest.raises(ValueError):
        client.log_drains.delete_log_drain(value)
    with pytest.raises(ValueError):
        client.models.list_model_jobs(value)
    assert captured == []


async def test_async_client_percent_encodes_traversal() -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as httpx_client:
        client = AsyncHedra(api_key="test-key", httpx_client=httpx_client)
        await client.jobs.delete("../keys/k")

    (request,) = captured
    assert request.url.raw_path == b"/v3/jobs/..%2Fkeys%2Fk"
