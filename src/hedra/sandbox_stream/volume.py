"""Modal-style ``Volume`` handle and Tigris volume lifecycle helpers (aligned with ``hedra-compute#1314``)."""

from __future__ import annotations

import posixpath
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ._http import _api_request, _generated_sandboxes_client, _to_dict
from .errors import SandboxStreamError

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_List = list
_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_UNIMPLEMENTED_HTTP_STATUSES = frozenset({404, 405, 501})


def _validate_volume_name(name: str) -> str:
    if not isinstance(name, str) or not _VOLUME_NAME_RE.fullmatch(name):
        raise ValueError(
            f"invalid volume name {name!r}: must match ^[a-z0-9][a-z0-9._-]{{0,62}}$"
        )
    return name


def _validate_mount_path(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path or not path.startswith("/"):
        raise ValueError(f"volume mount path must be an absolute POSIX path starting with '/': {path!r}")
    if ".." in path.split("/"):
        raise ValueError(f"volume mount path must not contain '..': {path!r}")
    clean = posixpath.normpath(path)
    if clean.startswith("//"):
        clean = "/" + clean.lstrip("/")
    if clean == "/":
        raise ValueError("volume mount path cannot be '/'")
    return clean


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _resolve_async_client(client: AsyncHedra | None) -> AsyncHedra:
    if client is not None:
        return client
    from ..client import AsyncHedra

    return AsyncHedra()


def _resolve_sync_client(client: Hedra | None) -> Hedra:
    if client is not None:
        return client
    from ..client import Hedra

    return Hedra()


def _map_unimplemented(exc: SandboxStreamError, op: str) -> SandboxStreamError:
    status = exc.details.get("http_status")
    if status in _UNIMPLEMENTED_HTTP_STATUSES or exc.code == "unimplemented":
        return SandboxStreamError(
            "unimplemented",
            f"sandbox volumes API ({op}) is not enabled on this server (HTTP {status or 'unknown'})",
            {**exc.details, "operation": op},
        )
    return exc


@dataclass(frozen=True)
class VolumeFileEntry:
    """One file or directory entry inside a ``Volume``."""

    path: str
    name: str
    size: int = 0
    is_dir: bool = False
    modified_at: datetime | None = None


def _entry_from_dict(data: Mapping[str, Any]) -> VolumeFileEntry:
    raw_path = str(data.get("path") or data.get("name") or "")
    name = str(data.get("name") or raw_path.rstrip("/").rsplit("/", 1)[-1] or raw_path)
    size_raw = data.get("size", data.get("size_bytes", 0))
    return VolumeFileEntry(
        path=raw_path,
        name=name,
        size=int(size_raw) if size_raw is not None else 0,
        is_dir=bool(data.get("is_dir", data.get("type") == "directory")),
        modified_at=_parse_iso_datetime(data.get("modified_at") or data.get("modified_time")),
    )


class Volume:
    """Mountable persistent volume handle aligned with ``hedra-compute#1314`` Tigris Volumes."""

    def __init__(
        self,
        name: str,
        *,
        data: Mapping[str, Any] | None = None,
        client: AsyncHedra | None = None,
        sync_client: Hedra | None = None,
    ) -> None:
        self._name = _validate_volume_name(name)
        self._data: dict[str, Any] = dict(data) if data is not None else {"name": self._name}
        self._client = client
        self._sync_client = sync_client

    # ------------------------------------------------------------ lazy handle & mount

    @classmethod
    def from_name(
        cls,
        name: str,
        *,
        client: AsyncHedra | None = None,
        sync_client: Hedra | None = None,
    ) -> Volume:
        """Create a lazy mountable ``Volume`` handle with zero network I/O."""
        return cls(name, client=client, sync_client=sync_client)

    def mount(self, path: str) -> dict[str, str]:
        """Return a ``{"name": ..., "path": ...}`` mount specification for ``create(volumes=[...])``."""
        return {"name": self._name, "path": _validate_mount_path(path)}

    # ------------------------------------------------------------ properties

    @property
    def name(self) -> str:
        return self._name

    @property
    def id(self) -> str | None:
        val = self._data.get("id")
        return str(val) if val is not None else None

    @property
    def size_bytes(self) -> int | None:
        val = self._data.get("size_bytes")
        return int(val) if val is not None else None

    @property
    def created_at(self) -> datetime | None:
        return _parse_iso_datetime(self._data.get("created_at"))

    @property
    def data(self) -> dict[str, Any]:
        return dict(self._data)

    # ------------------------------------------------------------ async lifecycle

    @classmethod
    async def acreate(
        cls,
        name: str,
        *,
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Create a persistent volume via ``POST /sandboxes/volumes``."""
        clean = _validate_volume_name(name)
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "create_volume", None)
        try:
            if callable(fn):
                dumped = _to_dict(await fn(name=clean))
            else:
                _, data = await _api_request(resolved, "POST", "sandboxes/volumes", json={"name": clean})
                dumped = _to_dict(data)
        except SandboxStreamError as exc:
            raise _map_unimplemented(exc, "POST /sandboxes/volumes") from None
        return cls(str(dumped.get("name") or clean), data=dumped, client=resolved)

    @classmethod
    async def aget(
        cls,
        name: str,
        *,
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Fetch an existing volume via ``GET /sandboxes/volumes/{name}``."""
        clean = _validate_volume_name(name)
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "get_volume", None)
        try:
            if callable(fn):
                dumped = _to_dict(await fn(clean))
            else:
                quoted = urllib.parse.quote(clean, safe="")
                _, data = await _api_request(resolved, "GET", f"sandboxes/volumes/{quoted}")
                dumped = _to_dict(data)
        except SandboxStreamError as exc:
            status = exc.details.get("http_status")
            if status in (405, 501) or exc.code == "unimplemented":
                raise _map_unimplemented(exc, f"GET /sandboxes/volumes/{clean}") from None
            if status == 404 and exc.code == "internal":
                # Plain framework 404 (route not mounted) -> unimplemented
                raise _map_unimplemented(exc, f"GET /sandboxes/volumes/{clean}") from None
            raise
        return cls(str(dumped.get("name") or clean), data=dumped, client=resolved)

    @classmethod
    async def aensure(
        cls,
        name: str,
        *,
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Idempotently get or create a volume by ``name``."""
        clean = _validate_volume_name(name)
        resolved = _resolve_async_client(client)
        try:
            return await cls.aget(clean, client=resolved)
        except SandboxStreamError as exc:
            if exc.code == "unimplemented":
                raise
            if exc.code != "not_found" and exc.details.get("http_status") != 404:
                raise
        try:
            return await cls.acreate(clean, client=resolved)
        except SandboxStreamError as exc:
            if exc.code in ("conflict", "already_exists") or exc.details.get("http_status") == 409:
                return await cls.aget(clean, client=resolved)
            raise

    @classmethod
    async def alist(
        cls,
        *,
        client: AsyncHedra | None = None,
    ) -> _List[Volume]:
        """List workspace volumes via ``GET /sandboxes/volumes``."""
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "list_volumes", None)
        results: list[Volume] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        while True:
            try:
                if callable(fn):
                    resp = await (fn(cursor=cursor) if cursor is not None else fn())
                    if isinstance(resp, list):
                        return [
                            cls(str(_to_dict(item)["name"]), data=_to_dict(item), client=resolved)
                            for item in resp
                        ]
                    dumped = _to_dict(resp)
                else:
                    params = {"cursor": cursor} if cursor is not None else None
                    _, data = await _api_request(resolved, "GET", "sandboxes/volumes", params=params)
                    if isinstance(data, list):
                        return [
                            cls(str(_to_dict(item)["name"]), data=_to_dict(item), client=resolved)
                            for item in data
                        ]
                    dumped = _to_dict(data)
            except SandboxStreamError as exc:
                raise _map_unimplemented(exc, "GET /sandboxes/volumes") from None

            for item in dumped.get("data", []):
                item_dict = _to_dict(item)
                results.append(cls(str(item_dict["name"]), data=item_dict, client=resolved))
            next_cursor = dumped.get("next_cursor")
            if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                return results
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def adelete(self, *, client: AsyncHedra | None = None) -> None:
        """Delete this volume via ``DELETE /sandboxes/volumes/{name}``."""
        resolved = _resolve_async_client(client or self._client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "delete_volume", None)
        try:
            if callable(fn):
                await fn(self._name)
                return
            quoted = urllib.parse.quote(self._name, safe="")
            await _api_request(resolved, "DELETE", f"sandboxes/volumes/{quoted}")
        except SandboxStreamError as exc:
            status = exc.details.get("http_status")
            if status in (405, 501) or exc.code == "unimplemented":
                raise _map_unimplemented(exc, f"DELETE /sandboxes/volumes/{self._name}") from None
            if status == 404 and exc.code == "internal":
                raise _map_unimplemented(exc, f"DELETE /sandboxes/volumes/{self._name}") from None
            if exc.code == "not_found" or status == 404:
                return
            raise

    async def afork(
        self,
        new_name: str,
        *,
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Clone this volume into ``new_name`` via ``POST /sandboxes/volumes/{name}/fork``."""
        clean_new = _validate_volume_name(new_name)
        resolved = _resolve_async_client(client or self._client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "fork_volume", None)
        try:
            if callable(fn):
                dumped = _to_dict(await fn(self._name, name=clean_new))
            else:
                quoted = urllib.parse.quote(self._name, safe="")
                _, data = await _api_request(
                    resolved,
                    "POST",
                    f"sandboxes/volumes/{quoted}/fork",
                    json={"name": clean_new},
                )
                dumped = _to_dict(data)
        except SandboxStreamError as exc:
            raise _map_unimplemented(exc, f"POST /sandboxes/volumes/{self._name}/fork") from None
        return Volume(str(dumped.get("name") or clean_new), data=dumped, client=resolved)

    async def alist_files(
        self,
        path: str = "/",
        *,
        client: AsyncHedra | None = None,
    ) -> _List[VolumeFileEntry]:
        """List files stored in this volume via ``GET /sandboxes/volumes/{name}/files``."""
        if not path or not path.startswith("/"):
            raise ValueError(f"path must start with '/': {path!r}")
        resolved = _resolve_async_client(client or self._client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "list_volume_files", None)
        try:
            if callable(fn):
                resp = await fn(self._name, path=path)
                items = resp if isinstance(resp, list) else _to_dict(resp).get("data", [])
            else:
                quoted = urllib.parse.quote(self._name, safe="")
                _, data = await _api_request(
                    resolved,
                    "GET",
                    f"sandboxes/volumes/{quoted}/files",
                    params={"path": path},
                )
                items = data if isinstance(data, list) else _to_dict(data).get("data", [])
        except SandboxStreamError as exc:
            raise _map_unimplemented(exc, f"GET /sandboxes/volumes/{self._name}/files") from None
        return [_entry_from_dict(_to_dict(item)) for item in items]

    # ------------------------------------------------------------ sync lifecycle

    @classmethod
    def create(cls, name: str, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(cls.acreate(name, client=async_client))
        vol._sync_client = resolved
        return vol

    @classmethod
    def get(cls, name: str, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(cls.aget(name, client=async_client))
        vol._sync_client = resolved
        return vol

    @classmethod
    def ensure(cls, name: str, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(cls.aensure(name, client=async_client))
        vol._sync_client = resolved
        return vol

    @classmethod
    def list(cls, *, client: Hedra | None = None) -> _List[Volume]:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vols = runner.run(cls.alist(client=async_client))
        for v in vols:
            v._sync_client = resolved
        return vols

    def delete(self, *, client: Hedra | None = None) -> None:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        runner.run(self.adelete(client=async_client))

    def fork(self, new_name: str, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        forked = runner.run(self.afork(new_name, client=async_client))
        forked._sync_client = resolved
        return forked

    def list_files(self, path: str = "/", *, client: Hedra | None = None) -> _List[VolumeFileEntry]:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.alist_files(path, client=async_client))

    # ------------------------------------------------------------ dunder

    def __repr__(self) -> str:
        return f"Volume(name={self._name!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Volume) and self._name == other._name

    def __hash__(self) -> int:
        return hash(("Volume", self._name))


__all__ = ["Volume", "VolumeFileEntry"]
