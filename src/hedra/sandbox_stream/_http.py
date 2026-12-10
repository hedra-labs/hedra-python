"""Internal REST helpers for sandbox control-plane calls on ``AsyncHedra``."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn

import httpx
from .errors import SandboxStreamError, SandboxUnreachableError

_UNAVAILABLE_404_PHRASES: tuple[str, ...] = (
    "are not available",
    "is not available",
    "not enabled",
    "disabled",
    "unhandled",
)


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        secs = float(val)
    except ValueError:
        pass
    else:
        if math.isfinite(secs) and secs >= 0:
            return secs
        return None
    try:
        dt = parsedate_to_datetime(val)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def _is_feature_unavailable_404_message(message: str) -> bool:
    msg_lower = message.strip().lower()
    if msg_lower == "not found":
        return True
    return any(tok in msg_lower for tok in _UNAVAILABLE_404_PHRASES)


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
    retry_after = _parse_retry_after(response)
    has_envelope = isinstance(body, dict) and isinstance(body.get("error"), dict)
    if has_envelope:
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
    else:
        code = "internal"
        message = f"{method} /{path}: HTTP {response.status_code}"
        details = {"http_status": response.status_code}
        if isinstance(body, dict) and isinstance(body.get("detail"), str):
            message = body["detail"]

    if retry_after is not None:
        details["retry_after"] = retry_after

    if response.status_code in (405, 501):
        code = "unimplemented"
    elif response.status_code == 404:
        if not has_envelope or _is_feature_unavailable_404_message(message):
            code = "unimplemented"

    raise SandboxStreamError(code, message, details)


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
    """Return a sandboxes client injected via ``client.sandboxes = ...``, never the generated one.

    The generated ``sandboxes`` client takes different arguments and raises
    ``hedra.errors.ApiError`` subclasses, so the internal helpers always go
    through ``_api_request`` unless a client was injected.
    """
    return getattr(client, "_sandboxes_generated_override", None)


__all__ = [
    "_UNAVAILABLE_404_PHRASES",
    "_api_request",
    "_generated_sandboxes_client",
    "_is_feature_unavailable_404_message",
    "_raise_for_http_error",
    "_to_dict",
]
