"""Modal-style ``Secret`` references, inline secret bundles, and workspace secret helpers."""

from __future__ import annotations

import os
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ._http import _api_request, _generated_sandboxes_client, _to_dict
from .errors import SandboxStreamError

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_List = list


def _resolve_async_client(client: AsyncHedra | None) -> AsyncHedra:
    if client is not None:
        return client
    from ..client import AsyncHedra

    return AsyncHedra()


def _resolve_sync_client(client: Hedra | None) -> Hedra:
    if client is not None:
        return client
    from .sync import _resolve_sync_client as _shared_resolve_sync_client

    return _shared_resolve_sync_client(None)


_DOTENV_ESCAPES: dict[str, str] = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}
_DOTENV_ESCAPE_RE = re.compile(r'\\([nrt"\\])')


def _parse_dotenv_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export ") or stripped.startswith("export\t"):
        stripped = stripped[6:].lstrip()
    if "=" not in stripped:
        raise ValueError("invalid .env line (missing '='); multi-line values are not supported")
    raw_key, raw_val = stripped.split("=", 1)
    key = raw_key.strip()
    if not key:
        raise ValueError("invalid .env line (empty key)")
    val = raw_val.strip()
    if val and val[0] == '"':
        idx = 1
        closed = False
        while idx < len(val):
            ch = val[idx]
            if ch == "\\" and idx + 1 < len(val):
                idx += 2
                continue
            if ch == '"':
                closed = True
                break
            idx += 1
        if not closed:
            raise ValueError(f"invalid .env line for key {key!r} (unterminated double quote)")
        trailing = val[idx + 1 :].strip()
        if trailing and not trailing.startswith("#"):
            raise ValueError(f"invalid .env line for key {key!r} (unexpected trailing characters after quote)")
        inner = _DOTENV_ESCAPE_RE.sub(lambda m: _DOTENV_ESCAPES[m.group(1)], val[1:idx])
        return key, inner
    if val and val[0] == "'":
        close_idx = val.find("'", 1)
        if close_idx < 0:
            raise ValueError(f"invalid .env line for key {key!r} (unterminated single quote)")
        trailing = val[close_idx + 1 :].strip()
        if trailing and not trailing.startswith("#"):
            raise ValueError(f"invalid .env line for key {key!r} (unexpected trailing characters after quote)")
        return key, val[1:close_idx]
    # Strip unquoted trailing inline comment (`VALUE # comment`)
    comment_idx = val.find(" #")
    if comment_idx >= 0:
        val = val[:comment_idx].rstrip()
    return key, val


class Secret:
    """Immutable secret reference or redacted inline secret bundle.

    ``repr(secret)`` and ``str(secret)`` NEVER print secret values — only the
    secret name or environment variable keys.
    """

    __slots__ = ("_name", "_env_var", "_values", "_kind")

    def __init__(
        self,
        *,
        name: str | None = None,
        env_var: str | None = None,
        values: tuple[tuple[str, str], ...] | None = None,
        kind: Literal["secret", "config", "inline"] | None = None,
    ) -> None:
        if (name is None) == (values is None):
            raise ValueError("Secret requires either a workspace name or inline values")
        if name is not None:
            resolved_kind: Literal["secret", "config", "inline"] = "secret" if kind is None else kind
            if resolved_kind not in ("secret", "config"):
                raise ValueError(f"named Secret kind must be 'secret' or 'config', got {kind!r}")
        else:
            resolved_kind = "inline" if kind is None else kind
            if resolved_kind != "inline":
                raise ValueError(f"inline Secret kind must be 'inline', got {kind!r}")
        self._name = name
        self._env_var = env_var
        self._values = values
        self._kind: Literal["secret", "config", "inline"] = resolved_kind

    # ------------------------------------------------------------ constructors

    @classmethod
    def from_name(cls, name: str, *, env_var: str | None = None) -> Secret:
        """Reference a workspace secret stored in Hedra (``{"ref": name}``)."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("secret name must be a non-empty string")
        clean_name = name.strip()
        clean_env_var: str | None = None
        if env_var is not None:
            if not isinstance(env_var, str) or not env_var.strip() or "=" in env_var:
                raise ValueError(f"invalid env_var {env_var!r}")
            clean_env_var = env_var.strip()
        return cls(name=clean_name, env_var=clean_env_var, kind="secret")

    @classmethod
    def from_config(cls, name: str, *, env_var: str | None = None) -> Secret:
        """Reference a non-sensitive workspace Config variable stored in Hedra (``{"ref": name}``).

        Works on both CPU MicroVM and GPU sandboxes at create time.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("config variable name must be a non-empty string")
        clean_name = name.strip()
        clean_env_var: str | None = None
        if env_var is not None:
            if not isinstance(env_var, str) or not env_var.strip() or "=" in env_var:
                raise ValueError(f"invalid env_var {env_var!r}")
            clean_env_var = env_var.strip()
        return cls(name=clean_name, env_var=clean_env_var, kind="config")

    @classmethod
    def from_dict(cls, values: Mapping[str, str]) -> Secret:
        """Create a redacted inline secret bundle from a key-value mapping."""
        if not isinstance(values, Mapping):
            raise TypeError(f"values must be a Mapping[str, str], not {type(values).__name__}")
        items: list[tuple[str, str]] = []
        for k, v in values.items():
            if not isinstance(k, str) or not k or "=" in k:
                raise ValueError(f"secret key must be a non-empty string without '=': {k!r}")
            if not isinstance(v, str):
                raise TypeError(f"secret value for {k!r} must be a str, not {type(v).__name__}")
            items.append((k, v))
        return cls(values=tuple(items))

    @classmethod
    def from_local_environ(
        cls,
        names: Sequence[str],
        *,
        allow_missing: bool = False,
    ) -> Secret:
        """Capture environment variables from ``os.environ`` into a redacted ``Secret``."""
        if isinstance(names, (str, bytes)):
            raise TypeError("names must be a sequence of variable names, not str/bytes")
        captured: dict[str, str] = {}
        for var in names:
            if not isinstance(var, str) or not var:
                raise ValueError(f"invalid environment variable name: {var!r}")
            val = os.environ.get(var)
            if val is None:
                if allow_missing:
                    continue
                raise KeyError(f"environment variable {var!r} is not set")
            captured[var] = val
        return cls.from_dict(captured)

    @classmethod
    def from_dotenv(cls, path: str | os.PathLike[str] = ".env") -> Secret:
        """Parse a ``.env`` file into a redacted ``Secret`` bundle.

        Supported line grammar (one ``KEY=VALUE`` per line; multi-line values
        are not supported):

        - Blank lines and ``#`` comment lines are ignored; optional leading
          ``export `` / ``export\\t`` is stripped.
        - Double-quoted values (``"..."``) decode ``\\n``, ``\\r``, ``\\t``,
          ``\\"``, and ``\\\\`` in a single left-to-right pass, and allow only
          whitespace or a ``#`` comment after the closing quote.
        - Single-quoted values (``'...'``) are literal (no escape processing or
          embedded single quotes), and allow only whitespace or a ``#`` comment
          after the closing quote.
        - Unquoted values strip trailing inline `` #`` comments.
        - Unterminated quotes or unexpected characters after a closing quote
          raise ``ValueError`` without echoing the secret value.
        """
        text = Path(path).read_text(encoding="utf-8")
        parsed: dict[str, str] = {}
        for line in text.splitlines():
            pair = _parse_dotenv_line(line)
            if pair is not None:
                k, v = pair
                parsed[k] = v
        return cls.from_dict(parsed)

    # ------------------------------------------------------------ properties

    @property
    def name(self) -> str | None:
        return self._name

    @property
    def env_var(self) -> str | None:
        return self._env_var

    @property
    def kind(self) -> Literal["secret", "config", "inline"]:
        """Reference kind: ``"secret"``, ``"config"``, or ``"inline"``."""
        return self._kind

    @property
    def is_named(self) -> bool:
        return self._name is not None

    @property
    def keys(self) -> tuple[str, ...]:
        if self._name is not None:
            return (self._env_var or self._name,)
        assert self._values is not None
        return tuple(k for k, _ in self._values)

    def _as_inline_items(self) -> tuple[tuple[str, str], ...]:
        if self._values is None:
            return ()
        return self._values

    def to_env_entries(self) -> dict[str, Any]:
        """Serialize into ``CreateSandboxRequest.env`` entries."""
        if self._name is not None:
            return {self._env_var or self._name: {"ref": self._name}}
        assert self._values is not None
        return dict(self._values)

    # ------------------------------------------------------------ workspace management (async)

    @classmethod
    async def aset(
        cls,
        name: str,
        value: str,
        *,
        client: AsyncHedra | None = None,
    ) -> dict[str, Any]:
        """Create or replace a workspace secret via ``POST /sandboxes/environment-variables``."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("secret name must be a non-empty string")
        if not isinstance(value, str) or not value:
            raise ValueError("secret value must be a non-empty string")
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "set_env_var", None) or getattr(raw, "set_environment_variable", None)
        payload = {"name": name.strip(), "type": "secret", "value": value}
        if callable(fn):
            return _to_dict(await fn(**payload))
        _, data = await _api_request(
            resolved,
            "POST",
            "sandboxes/environment-variables",
            json=payload,
        )
        return _to_dict(data)

    @classmethod
    async def adelete(
        cls,
        name: str,
        *,
        client: AsyncHedra | None = None,
    ) -> None:
        """Delete a workspace secret via ``DELETE /sandboxes/environment-variables/{name}`` (idempotent on 404)."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("secret name must be a non-empty string")
        resolved = _resolve_async_client(client)
        clean = name.strip()
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "delete_env_var", None) or getattr(raw, "delete_environment_variable", None)
        try:
            if callable(fn):
                await fn(clean)
                return
            quoted = urllib.parse.quote(clean, safe="")
            await _api_request(resolved, "DELETE", f"sandboxes/environment-variables/{quoted}")
        except SandboxStreamError as exc:
            if exc.code == "not_found" or (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                return
            raise

    @classmethod
    async def alist(
        cls,
        *,
        client: AsyncHedra | None = None,
    ) -> _List[dict[str, Any]]:
        """List workspace secret metadata via ``GET /sandboxes/environment-variables?type=secret``."""
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "list_env_vars", None) or getattr(raw, "list_environment_variables", None)
        results: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        while True:
            if callable(fn):
                kwargs: dict[str, Any] = {"type": "secret"}
                if cursor is not None:
                    kwargs["cursor"] = cursor
                resp = await fn(**kwargs)
                if isinstance(resp, list):
                    results.extend(_to_dict(item) for item in resp)
                    return results
                dumped = _to_dict(resp)
            else:
                params: dict[str, Any] = {"type": "secret"}
                if cursor is not None:
                    params["cursor"] = cursor
                _, data = await _api_request(
                    resolved,
                    "GET",
                    "sandboxes/environment-variables",
                    params=params,
                )
                if isinstance(data, list):
                    results.extend(_to_dict(item) for item in data)
                    return results
                dumped = _to_dict(data)

            items = dumped.get("data", [])
            results.extend(_to_dict(item) for item in items)
            next_cursor = dumped.get("next_cursor")
            if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                return results
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    # ------------------------------------------------------------ workspace management (sync)

    @classmethod
    def set(
        cls,
        name: str,
        value: str,
        *,
        client: Hedra | None = None,
    ) -> dict[str, Any]:
        """Synchronously create or replace a workspace secret."""
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(cls.aset(name, value, client=async_client))

    @classmethod
    def delete(
        cls,
        name: str,
        *,
        client: Hedra | None = None,
    ) -> None:
        """Synchronously delete a workspace secret (idempotent on 404)."""
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        runner.run(cls.adelete(name, client=async_client))

    @classmethod
    def list(
        cls,
        *,
        client: Hedra | None = None,
    ) -> _List[dict[str, Any]]:
        """Synchronously list workspace secret metadata."""
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(cls.alist(client=async_client))

    # ------------------------------------------------------------ redaction & value semantics

    def __repr__(self) -> str:
        if self._name is not None:
            ctor = "Secret.from_config" if self._kind == "config" else "Secret.from_name"
            if self._env_var is not None:
                return f"{ctor}({self._name!r}, env_var={self._env_var!r})"
            return f"{ctor}({self._name!r})"
        return f"Secret(keys={list(self.keys)!r}, values=<redacted>)"

    def __str__(self) -> str:
        return repr(self)

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Secret)
            and self._name == other._name
            and self._env_var == other._env_var
            and self._values == other._values
            and self._kind == other._kind
        )

    def __hash__(self) -> int:
        return hash(("Secret", self._name, self._env_var, self._values, self._kind))


def _merge_create_env_and_secrets(
    env: Mapping[str, str | Mapping[str, str] | Secret] | None,
    secrets: Sequence[Secret | str] | None,
) -> dict[str, Any] | None:
    """Merge ``secrets`` and ``env`` into ``CreateSandboxRequest.env`` entries.

    Explicit ``env`` entries win over keys supplied via ``secrets``.
    """
    if env is None and not secrets:
        return None

    merged: dict[str, Any] = {}
    if secrets is not None:
        if isinstance(secrets, (str, bytes)):
            raise TypeError("secrets must be a sequence of Secret or str, not str/bytes")
        for item in secrets:
            sec = Secret.from_name(item) if isinstance(item, str) else item
            if not isinstance(sec, Secret):
                raise TypeError(f"secrets entries must be Secret or str, got {type(item).__name__}")
            merged.update(sec.to_env_entries())

    if env is not None:
        for k, v in env.items():
            if isinstance(v, Secret):
                if not v.is_named or v.name is None:
                    raise ValueError(
                        f"env[{k!r}] only accepts named Secret.from_name(...) / Secret.from_config(...) "
                        "references; pass inline Secret.from_dict(...) via secrets=[...]"
                    )
                merged[k] = {"ref": v.name}
            elif isinstance(v, Mapping):
                merged[k] = dict(v)
            else:
                merged[k] = v

    return merged


def _has_named_workspace_secret_ref(
    env: Mapping[str, str | Mapping[str, str] | Secret] | None,
    secrets: Sequence[Secret | str] | None,
) -> bool:
    """Return ``True`` if ``env`` or ``secrets`` contains any workspace Secret ref (``kind == "secret"``)."""
    if secrets is not None and not isinstance(secrets, (str, bytes)):
        for item in secrets:
            if isinstance(item, str):
                return True
            if isinstance(item, Secret) and item.is_named and item.kind == "secret":
                return True
    if env is not None:
        for val in env.values():
            if isinstance(val, Secret) and val.is_named and val.kind == "secret":
                return True
    return False


def _merge_exec_env_and_secrets(
    env: Mapping[str, str] | None,
    secret_names: Sequence[str] | None,
    secrets: Sequence[Secret | str] | None,
) -> tuple[dict[str, str], list[str]]:
    """Merge ``secrets`` into ``ExecStart.env`` (inline) and ``ExecStart.secret_names`` (named)."""
    merged_env: dict[str, str] = {}
    names: list[str] = []
    seen: set[str] = set()

    if secret_names:
        for name in secret_names:
            if name not in seen:
                seen.add(name)
                names.append(name)

    if secrets is not None:
        if isinstance(secrets, (str, bytes)):
            raise TypeError("secrets must be a sequence of Secret or str, not str/bytes")
        for item in secrets:
            sec = Secret.from_name(item) if isinstance(item, str) else item
            if not isinstance(sec, Secret):
                raise TypeError(f"secrets entries must be Secret or str, got {type(item).__name__}")
            if sec.is_named and sec.name is not None:
                if sec.env_var is not None and sec.env_var != sec.name:
                    raise ValueError(
                        f"Secret {sec.name!r} with env_var={sec.env_var!r} is only supported at "
                        "sandbox create; exec/spawn secrets are exposed under their own name"
                    )
                if sec.name not in seen:
                    seen.add(sec.name)
                    names.append(sec.name)
            else:
                for k, v in sec._as_inline_items():
                    merged_env[k] = v

    if env:
        merged_env.update(env)

    return merged_env, names


__all__ = [
    "Secret",
    "_has_named_workspace_secret_ref",
    "_merge_create_env_and_secrets",
    "_merge_exec_env_and_secrets",
]
