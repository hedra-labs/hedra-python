"""Path parameters must stay inside their resource's URL path.

An ID such as "../keys/k" must not re-route the authenticated request to a
different endpoint. Lives under tests/custom/ so Fern preserves it and a
regeneration that drops the encoding fails CI.
"""

import ast
import json
from enum import Enum
from pathlib import Path, PurePath
from typing import Any, Optional
from urllib.parse import unquote
from uuid import UUID

import httpx
import pytest

from hedra import AsyncHedra, Hedra
from hedra.core.api_error import ApiError
from hedra.core.jsonable_encoder import quote_path_param

KEYS_PREFIX = b"/v3/keys/"
SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "hedra"
REROUTING_IDS = [
    "",
    ".",
    "..",
    "../keys/k",
    "./k",
    "/k",
    "a/../../keys/k",
    "a/./b",
    "a//b",
    "a/..",
    "a/.",
    "a/",
]


class _TestEnum(Enum):
    NONE = None
    PARENT = ".."
    TRUE = True
    FALSE = False


@pytest.mark.parametrize("value", [None, ..., _TestEnum.NONE])
def test_quote_rejects_none_values(value: Any) -> None:
    with pytest.raises(ValueError, match="None"):
        quote_path_param(value)


@pytest.mark.parametrize("value", [*REROUTING_IDS, _TestEnum.PARENT, PurePath("..")])
def test_quote_rejects_invalid_segments(value: Any) -> None:
    with pytest.raises(ValueError, match="segments are not allowed"):
        quote_path_param(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("org/café%?#", "org%2Fcaf%C3%A9%25%3F%23"),
        (True, "true"),
        (False, "false"),
        (_TestEnum.TRUE, "true"),
        (_TestEnum.FALSE, "false"),
        (42, "42"),
        (UUID("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678"),
        (".a", ".a"),
        ("a.", "a."),
        ("a..b", "a..b"),
    ],
)
def test_quote_encodes_valid_values(value: Any, expected: str) -> None:
    assert quote_path_param(value) == expected


# Land the guard before fern-config#148 regenerates the callers. Only the
# existing generation is exempt. Any subsequent rollback must fail CI.
_metadata = json.loads((SRC_DIR.parents[1] / ".fern/metadata.json").read_text())
requires_regeneration = pytest.mark.skipif(
    _metadata.get("originGitCommit") == "0c3ef64433c1a9b1cd18a44414acadc934e06b56"
    and not (_metadata.get("generatorConfig") or {}).get("encode_path_params"),
    reason="Existing clients predate fern-config#148",
)


def _client_with_capture(captured: list[httpx.Request], status_code: int = 204) -> Hedra:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code, text="not json")

    return Hedra(api_key="test-key", httpx_client=httpx.Client(transport=httpx.MockTransport(handler)))


@requires_regeneration
@pytest.mark.parametrize("value", ["a?b=c", "a#b", "a b", "a%2Fb", "a..b", "..a"])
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


@requires_regeneration
def test_legacy_org_name_model_id_is_encoded_not_rejected() -> None:
    # Chat models' legacy_public_id contains "/" (served by GET /v3/models/{org}/{name}).
    captured: list[httpx.Request] = []
    client = _client_with_capture(captured, status_code=418)
    with pytest.raises(ApiError):
        client.models.get("zai-org/glm-5.3")

    (request,) = captured
    assert request.url.raw_path == b"/v3/models/zai-org%2Fglm-5.3"


@requires_regeneration
@pytest.mark.parametrize("value", REROUTING_IDS)
def test_dot_and_empty_segments_are_rejected(value: str) -> None:
    captured: list[httpx.Request] = []
    client = _client_with_capture(captured)
    with pytest.raises(ValueError, match="segments are not allowed"):
        client.jobs.delete(value)
    with pytest.raises(ValueError):
        client.log_drains.delete_log_drain(value)
    with pytest.raises(ValueError):
        client.models.list_model_jobs(value)
    assert captured == []


@requires_regeneration
def test_none_is_rejected() -> None:
    captured: list[httpx.Request] = []
    with pytest.raises(ValueError, match="None"):
        _client_with_capture(captured).jobs.get(None)  # type: ignore[arg-type]
    assert captured == []


@requires_regeneration
@pytest.mark.parametrize("value", REROUTING_IDS)
async def test_async_client_rejects_dot_and_empty_segments(value: str) -> None:
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as httpx_client:
        client = AsyncHedra(api_key="test-key", httpx_client=httpx_client)
        with pytest.raises(ValueError):
            await client.jobs.delete(value)
        with pytest.raises(ValueError):
            await client.keys.revoke(value)

    assert captured == []


def _path_argument(call: ast.Call) -> Optional[ast.expr]:
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in ("request", "stream")):
        return None
    receiver = func.value
    if not (isinstance(receiver, ast.Attribute) and receiver.attr == "httpx_client"):
        return None
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg == "path":
            return kw.value
    return None


def test_path_argument_extracts_positional_and_keyword_paths() -> None:
    def parse_call(source: str) -> ast.Call:
        expr = ast.parse(source, mode="eval").body
        assert isinstance(expr, ast.Call)
        return expr

    pos = _path_argument(parse_call('self._client_wrapper.httpx_client.request(f"jobs/{id}", method="GET")'))
    assert isinstance(pos, ast.JoinedStr)

    kw_req = _path_argument(parse_call('self._client_wrapper.httpx_client.request(method="GET", path=f"jobs/{id}")'))
    assert isinstance(kw_req, ast.JoinedStr)

    kw_stream = _path_argument(parse_call('self._client_wrapper.httpx_client.stream(path=f"jobs/{id}", method="GET")'))
    assert isinstance(kw_stream, ast.JoinedStr)

    assert _path_argument(parse_call('self._client_wrapper.httpx_client.request(method="GET")')) is None
    assert _path_argument(parse_call('other.request(f"jobs/{id}")')) is None
    assert _path_argument(parse_call('self._client_wrapper.httpx_client.get(f"jobs/{id}")')) is None


@requires_regeneration
def test_every_generated_path_placeholder_uses_quote_path_param() -> None:
    raw_clients = sorted(SRC_DIR.glob("**/raw_client.py"))
    assert raw_clients

    placeholders = 0
    unencoded = []
    for raw_client in raw_clients:
        for node in ast.walk(ast.parse(raw_client.read_text())):
            if not isinstance(node, ast.Call):
                continue
            path = _path_argument(node)
            if not isinstance(path, ast.JoinedStr):
                continue
            for part in path.values:
                if not isinstance(part, ast.FormattedValue):
                    continue
                placeholders += 1
                value = part.value
                if not (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "quote_path_param"
                    and part.conversion == -1
                    and part.format_spec is None
                ):
                    unencoded.append(f"{raw_client.relative_to(SRC_DIR)}:{part.lineno}")

    assert placeholders > 0
    assert unencoded == []
