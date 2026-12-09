"""Internal REST helpers for sandbox control-plane calls on ``AsyncHedra``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn

import httpx
from .errors import SandboxStreamError, SandboxUnreachableError


def _to_dict(obj: Any) -> dict[str, Any]:
    """Normalize a ``Mapping`` or Pydantic/dataclass model into a plain dict."""
    if isinstance(obj, Mapping):
        return dict(obj)
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json")
        if isinstance(dumped, Mapping):
            return dict(dumped)
    to_dict = getattr(obj, "dict", None)
    if callable(to_dict):
        dumped = to_dict()
        if isinstance(dumped, Mapping):
            return dict(dumped)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    raise SandboxStreamError("internal", f"unexpected sandbox API response type: {type(obj).__name__}")


def _raise_for_http_error(method: str, path: str, response: httpx.Response) -> NoReturn:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = str(err.get("code") or "internal").lower()
        message = str(err.get("message") or f"HTTP {response.status_code}")
        raw_details = err.get("details")
        if isinstance(raw_details, dict):
            details: dict[str, Any] = {**raw_details, "http_status": response.status_code}
        elif raw_details is not None:
            details = {"details": raw_details, "http_status": response.status_code}
        else:
            details = {"http_status": response.status_code}
        raise SandboxStreamError(code, message, details)
    raise SandboxStreamError(
        "internal",
        f"{method} /{path}: HTTP {response.status_code}",
        {"http_status": response.status_code},
    )


async def _api_request(
    client: Any,
    method: str,
    path: str,
    *,
    json: Any = None,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    max_retries: int | None = None,
    timeout: float | None = None,
) -> tuple[int, Any]:
    """Issue a REST call through ``client._client_wrapper.httpx_client``."""
    req_kwargs: dict[str, Any] = {
        "method": method,
        "json": json,
        "params": dict(params) if params is not None else None,
        "headers": dict(headers) if headers is not None else None,
    }
    request_options: dict[str, Any] = {}
    if max_retries is not None:
        request_options["max_retries"] = max_retries
    if timeout is not None:
        request_options["timeout"] = timeout
    if request_options:
        req_kwargs["request_options"] = request_options
    try:
        response = await client._client_wrapper.httpx_client.request(path, **req_kwargs)
    except httpx.HTTPError as exc:
        raise SandboxUnreachableError(f"{method} /{path} failed: {exc}") from exc

    if response.status_code >= 400:
        _raise_for_http_error(method, path, response)

    if not response.content:
        return response.status_code, {}
    try:
        return response.status_code, response.json()
    except ValueError as exc:
        raise SandboxStreamError("internal", f"invalid JSON from {method} /{path}: {exc}") from exc


def _generated_sandboxes_client(client: Any) -> Any:
    """Return a sandboxes client injected via ``client.sandboxes = ...``, never the Fern-generated one.

    The Fern-generated ``sandboxes`` client (fern-config#143) takes different
    arguments and raises ``hedra.errors.ApiError`` subclasses, so the internal
    helpers always go through ``_api_request`` unless a client was injected.
    """
    return getattr(client, "_sandboxes_generated_override", None)


__all__ = ["_api_request", "_generated_sandboxes_client", "_raise_for_http_error", "_to_dict"]
