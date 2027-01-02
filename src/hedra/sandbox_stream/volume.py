"""Modal-style ``Volume`` handle and out-of-band persistent volume file I/O."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import posixpath
import re
import tempfile
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from ._http import _UNAVAILABLE_404_PHRASES, _api_request, _generated_sandboxes_client, _to_dict
from .errors import SandboxStreamError, SandboxUnreachableError

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_List = list
_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_CONTROL_OR_SEP_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
_UNIMPLEMENTED_HTTP_STATUSES = frozenset({404, 405, 501})
_VERIFY_THRESHOLD_BYTES = 8 * 1024 * 1024
_MAX_COMMIT_RETRIES = 3


def _validate_volume_name(name: str) -> str:
    if not isinstance(name, str) or not _VOLUME_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid volume name {name!r}: must match ^[a-z0-9][a-z0-9._-]{{0,62}}$")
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


def _normalize_volume_file_path(remote_path: str) -> str:
    """Validate and canonicalize a relative POSIX path inside a volume."""
    if not isinstance(remote_path, str):
        raise ValueError("volume file path must be a string")
    if "\\" in remote_path or _CONTROL_OR_SEP_RE.search(remote_path):
        raise ValueError(f"invalid volume file path {remote_path!r}")
    stripped = remote_path.lstrip("/")
    if not stripped or stripped.endswith("/"):
        raise ValueError(f"volume file path must name a file, got {remote_path!r}")
    parts = [part for part in stripped.split("/") if part]
    if not parts:
        raise ValueError(f"volume file path must name a file, got {remote_path!r}")
    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"volume file path must not contain '.' or '..': {remote_path!r}")
    return "/".join(parts)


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


def _extract_str_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v is not None}


def _make_blob_http_client() -> httpx.AsyncClient:
    """Create a plain ``httpx.AsyncClient`` for presigned storage requests (NO Hedra auth headers)."""
    return httpx.AsyncClient(timeout=300.0)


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


def _is_cas_conflict(exc: SandboxStreamError) -> bool:
    return exc.details.get("http_status") == 409 or exc.code in (
        "conflict",
        "aborted",
        "failed_precondition",
    )


def _map_unimplemented(
    exc: SandboxStreamError,
    op: str,
    *,
    allow_domain_not_found: bool = False,
) -> SandboxStreamError:
    status = exc.details.get("http_status")
    if status in (405, 501) or exc.code == "unimplemented":
        return SandboxStreamError(
            "unimplemented",
            f"sandbox volumes API ({op}) is not enabled on this server (HTTP {status or 'unknown'})",
            {**exc.details, "operation": op},
        )
    if status == 404:
        if allow_domain_not_found and exc.code == "not_found":
            msg_lower = exc.message.lower()
            if not any(tok in msg_lower for tok in _UNAVAILABLE_404_PHRASES):
                return exc
        return SandboxStreamError(
            "unimplemented",
            f"sandbox volumes API ({op}) is not enabled on this server (HTTP 404)",
            {**exc.details, "operation": op},
        )
    return exc


def _read_local_file_with_mode(local_path: str | os.PathLike[str]) -> tuple[bytes, int]:
    path = Path(local_path)
    st = path.stat()
    raw = path.read_bytes()
    file_mode = (st.st_mode & 0o777) or 0o644
    return raw, file_mode


def _atomic_write_file(local_path: str | os.PathLike[str], data: bytes) -> None:
    target = Path(local_path).resolve()
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".hedra-vol-",
            suffix=".tmp",
            dir=str(parent),
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


@dataclass(frozen=True)
class VolumeFileEntry:
    """One file or directory entry inside a ``Volume``."""

    path: str
    name: str
    size: int = 0
    is_dir: bool = False
    modified_at: datetime | None = None
    mode: int | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class VolumeCommit:
    """One committed generation of a ``Volume``."""

    id: str
    volume_id: str
    generation: int
    parent_generation: int | None = None
    manifest_key: str | None = None
    manifest_sha256: str | None = None
    total_bytes: int = 0
    file_count: int = 0
    committed_by: str | None = None
    created_at: datetime | None = None


def _entry_from_dict(data: Mapping[str, Any]) -> VolumeFileEntry:
    raw_path = str(data.get("path") or data.get("name") or "")
    name = str(data.get("name") or raw_path.rstrip("/").rsplit("/", 1)[-1] or raw_path)
    size_raw = data.get("size_bytes") if "size_bytes" in data else data.get("size", 0)
    mode_raw = data.get("mode")
    sha_raw = data.get("sha256")
    return VolumeFileEntry(
        path=raw_path,
        name=name,
        size=int(size_raw) if size_raw is not None else 0,
        is_dir=bool(data.get("is_dir", data.get("type") == "directory")),
        modified_at=_parse_iso_datetime(data.get("modified_at") or data.get("modified_time")),
        mode=int(mode_raw) if mode_raw is not None else None,
        sha256=str(sha_raw) if sha_raw is not None else None,
    )


def _commit_from_dict(data: Mapping[str, Any]) -> VolumeCommit:
    parent_gen = data.get("parent_generation")
    total_bytes = data.get("total_bytes")
    file_count = data.get("file_count")
    generation = data.get("generation")
    return VolumeCommit(
        id=str(data.get("id") or ""),
        volume_id=str(data.get("volume_id") or ""),
        generation=int(generation) if generation is not None else 0,
        parent_generation=int(parent_gen) if parent_gen is not None else None,
        manifest_key=str(data["manifest_key"]) if data.get("manifest_key") is not None else None,
        manifest_sha256=(str(data["manifest_sha256"]) if data.get("manifest_sha256") is not None else None),
        total_bytes=int(total_bytes) if total_bytes is not None else 0,
        file_count=int(file_count) if file_count is not None else 0,
        committed_by=str(data["committed_by"]) if data.get("committed_by") is not None else None,
        created_at=_parse_iso_datetime(data.get("created_at")),
    )


class Volume:
    """Mountable persistent volume handle."""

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
        self._id: str | None = None
        self._generation: int | None = None
        self._file_count: int | None = None
        self._total_bytes: int | None = None
        self._storage_class: str | None = None
        self._updated_at: datetime | None = None
        self._apply_view(self._data)

    def _apply_view(self, view: Mapping[str, Any]) -> None:
        self._data = dict(view)
        if view.get("id") is not None:
            self._id = str(view["id"])
        if view.get("generation") is not None:
            self._generation = int(view["generation"])
        if view.get("file_count") is not None:
            self._file_count = int(view["file_count"])
        total_val = view.get("total_bytes")
        if total_val is None:
            total_val = view.get("size_bytes")
        if total_val is not None:
            self._total_bytes = int(total_val)
        if view.get("storage_class") is not None:
            self._storage_class = str(view["storage_class"])
        if "updated_at" in view:
            self._updated_at = _parse_iso_datetime(view.get("updated_at"))

    def _apply_commit(self, commit: VolumeCommit) -> None:
        if commit.volume_id:
            self._id = commit.volume_id
            self._data["id"] = commit.volume_id
        self._generation = commit.generation
        self._file_count = commit.file_count
        self._total_bytes = commit.total_bytes
        self._data["generation"] = commit.generation
        self._data["file_count"] = commit.file_count
        self._data["total_bytes"] = commit.total_bytes
        self._data["size_bytes"] = commit.total_bytes
        if commit.created_at is not None:
            self._updated_at = commit.created_at
            self._data["updated_at"] = commit.created_at.isoformat()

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
        return self._id

    @property
    def generation(self) -> int | None:
        return self._generation

    @property
    def file_count(self) -> int | None:
        return self._file_count

    @property
    def total_bytes(self) -> int | None:
        return self._total_bytes

    @property
    def size_bytes(self) -> int | None:
        val = self._data.get("size_bytes")
        if val is not None:
            return int(val)
        return self._total_bytes

    @property
    def storage_class(self) -> str | None:
        return self._storage_class

    @property
    def created_at(self) -> datetime | None:
        return _parse_iso_datetime(self._data.get("created_at"))

    @property
    def updated_at(self) -> datetime | None:
        return self._updated_at

    @property
    def data(self) -> dict[str, Any]:
        return dict(self._data)

    # ------------------------------------------------------------ async lifecycle

    @classmethod
    async def acreate(
        cls,
        name: str,
        *,
        create_if_missing: bool = False,
        storage_class: str = "STANDARD",
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Create a persistent volume via ``POST /sandboxes/volumes``."""
        clean = _validate_volume_name(name)
        resolved = _resolve_async_client(client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "create_volume", None)
        payload = {
            "name": clean,
            "create_if_missing": create_if_missing,
            "storage_class": storage_class,
        }
        try:
            if callable(fn):
                dumped = _to_dict(await fn(**payload))
            else:
                _, data = await _api_request(resolved, "POST", "sandboxes/volumes", json=payload)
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
            raise _map_unimplemented(exc, f"GET /sandboxes/volumes/{clean}", allow_domain_not_found=True) from None
        return cls(str(dumped.get("name") or clean), data=dumped, client=resolved)

    async def _afetch_view(self, resolved: AsyncHedra) -> dict[str, Any]:
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "get_volume", None)
        try:
            if callable(fn):
                return _to_dict(await fn(self._name))
            quoted = urllib.parse.quote(self._name, safe="")
            _, data = await _api_request(resolved, "GET", f"sandboxes/volumes/{quoted}")
            return _to_dict(data)
        except SandboxStreamError as exc:
            raise _map_unimplemented(exc, f"GET /sandboxes/volumes/{self._name}", allow_domain_not_found=True) from None

    async def areload(self, *, client: AsyncHedra | None = None) -> Volume:
        """Reload metadata (``id``, ``generation``, ``file_count``, ``total_bytes``, etc.) from ``GET /sandboxes/volumes/{name}``."""
        resolved = _resolve_async_client(client or self._client)
        dumped = await self._afetch_view(resolved)
        self._apply_view(dumped)
        return self

    @classmethod
    async def aensure(
        cls,
        name: str,
        *,
        storage_class: str = "STANDARD",
        client: AsyncHedra | None = None,
    ) -> Volume:
        """Idempotently get or create a volume by ``name``."""
        clean = _validate_volume_name(name)
        resolved = _resolve_async_client(client)
        try:
            return await cls.acreate(
                clean,
                create_if_missing=True,
                storage_class=storage_class,
                client=resolved,
            )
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
                        return [cls(str(_to_dict(item)["name"]), data=_to_dict(item), client=resolved) for item in resp]
                    dumped = _to_dict(resp)
                else:
                    params = {"cursor": cursor} if cursor is not None else None
                    _, data = await _api_request(resolved, "GET", "sandboxes/volumes", params=params)
                    if isinstance(data, list):
                        return [cls(str(_to_dict(item)["name"]), data=_to_dict(item), client=resolved) for item in data]
                    dumped = _to_dict(data)
            except SandboxStreamError as exc:
                raise _map_unimplemented(exc, "GET /sandboxes/volumes") from None

            items = dumped.get("data")
            if not isinstance(items, list):
                items = dumped.get("volumes")
            if not isinstance(items, list):
                raise SandboxStreamError(
                    "unimplemented",
                    "sandbox volumes API (GET /sandboxes/volumes) is not enabled on this server",
                )
            for item in items:
                item_dict = _to_dict(item)
                results.append(cls(str(item_dict["name"]), data=item_dict, client=resolved))
            next_cursor = dumped.get("next_cursor") or dumped.get("next")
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
            if exc.code == "not_found" or (status == 404 and exc.code != "unimplemented"):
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
            raise _map_unimplemented(
                exc, f"POST /sandboxes/volumes/{self._name}/fork", allow_domain_not_found=True
            ) from None
        return Volume(str(dumped.get("name") or clean_new), data=dumped, client=resolved)

    async def alist_files(
        self,
        path: str = "/",
        *,
        recursive: bool = False,
        generation: int | None = None,
        client: AsyncHedra | None = None,
    ) -> _List[VolumeFileEntry]:
        """List entries under directory prefix ``path`` via ``GET /sandboxes/volumes/{name}/files``.

        ``path`` is treated as a directory prefix (passing a file path returns ``[]``).
        When ``recursive=False`` (default), returns direct child files plus
        synthesized directory entries (``is_dir=True``) for nested prefixes.
        """
        if not path or not path.startswith("/"):
            raise ValueError(f"path must start with '/': {path!r}")
        if generation is not None:
            raise ValueError("list_files(generation=...) is not supported by GET /files")
        resolved = _resolve_async_client(client or self._client)
        raw = _generated_sandboxes_client(resolved)
        fn = getattr(raw, "list_volume_files", None)
        quoted = urllib.parse.quote(self._name, safe="")

        stripped = path.strip("/")
        prefix = f"{stripped}/" if stripped else ""

        results: list[VolumeFileEntry] = []
        seen_dirs: set[str] = set()

        def _collect_entries(entries: _List[VolumeFileEntry]) -> None:
            for entry in entries:
                if recursive:
                    results.append(entry)
                    continue
                raw_path = entry.path
                leading_slash = raw_path.startswith("/")
                rel = raw_path.lstrip("/")
                if prefix and rel.startswith(prefix):
                    rel = rel[len(prefix) :]
                if "/" not in rel:
                    if entry.is_dir:
                        dir_key = raw_path.strip("/")
                        if dir_key in seen_dirs:
                            continue
                        seen_dirs.add(dir_key)
                    results.append(entry)
                else:
                    child_dir = rel.split("/", 1)[0]
                    if not child_dir:
                        continue
                    dir_key = f"{prefix}{child_dir}"
                    if dir_key in seen_dirs:
                        continue
                    seen_dirs.add(dir_key)
                    dir_path = f"/{dir_key}" if leading_slash else dir_key
                    results.append(
                        VolumeFileEntry(
                            path=dir_path,
                            name=child_dir,
                            size=0,
                            is_dir=True,
                        )
                    )

        seen_cursors: set[str] = set()
        cursor: str | None = None

        while True:
            params: dict[str, Any] = {"prefix": prefix}
            if cursor is not None:
                params["after"] = cursor
            try:
                if callable(fn):
                    resp = await fn(self._name, **params)
                    if isinstance(resp, list):
                        entries = [_entry_from_dict(_to_dict(item)) for item in resp]
                        _collect_entries(entries)
                        return results
                    dumped = _to_dict(resp)
                else:
                    _, data = await _api_request(
                        resolved,
                        "GET",
                        f"sandboxes/volumes/{quoted}/files",
                        params=params,
                    )
                    if isinstance(data, list):
                        entries = [_entry_from_dict(_to_dict(item)) for item in data]
                        _collect_entries(entries)
                        return results
                    dumped = _to_dict(data)
            except SandboxStreamError as exc:
                raise _map_unimplemented(
                    exc, f"GET /sandboxes/volumes/{self._name}/files", allow_domain_not_found=True
                ) from None

            items = dumped.get("files")
            if not isinstance(items, list):
                items = dumped.get("data")
            if not isinstance(items, list):
                items = dumped.get("entries")
            if not isinstance(items, list):
                raise SandboxStreamError(
                    "unimplemented",
                    f"sandbox volumes API (GET /sandboxes/volumes/{self._name}/files) is not enabled on this server",
                )
            entries = [_entry_from_dict(_to_dict(item)) for item in items]
            _collect_entries(entries)

            next_cursor = dumped.get("next") or dumped.get("next_cursor")
            if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                return results
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    # ------------------------------------------------------------ out-of-band file I/O (async)

    async def _commit_with_cas_retry(
        self,
        resolved: AsyncHedra,
        *,
        puts: _List[dict[str, Any]],
        deletes: _List[str],
    ) -> VolumeCommit:
        if self._generation is None:
            initial_view = await self._afetch_view(resolved)
            initial_id = initial_view.get("id")
            if self._id is not None and initial_id is not None and str(initial_id) != self._id:
                raise SandboxStreamError(
                    "conflict",
                    f"volume {self._name} was replaced (expected volume id {self._id!r}, got {str(initial_id)!r}); "
                    "reload the handle explicitly to target the replacement volume",
                    {
                        "volume": self._name,
                        "expected_volume_id": self._id,
                        "current_volume_id": str(initial_id),
                    },
                )
            self._apply_view(initial_view)
        pinned_id = self._id
        quoted = urllib.parse.quote(self._name, safe="")

        for attempt in range(_MAX_COMMIT_RETRIES + 1):
            body: dict[str, Any] = {
                "expected_generation": self._generation if self._generation is not None else 0,
                "puts": puts,
                "deletes": deletes,
            }
            if pinned_id is not None:
                body["expected_volume_id"] = pinned_id

            try:
                _, data = await _api_request(
                    resolved,
                    "POST",
                    f"sandboxes/volumes/{quoted}/commit",
                    json=body,
                    max_retries=0,
                )
                commit = _commit_from_dict(_to_dict(data))
                self._apply_commit(commit)
                return commit
            except SandboxStreamError as exc:
                if _is_cas_conflict(exc) and attempt < _MAX_COMMIT_RETRIES:
                    fresh = await self._afetch_view(resolved)
                    fresh_id = fresh.get("id")
                    if pinned_id is not None and fresh_id is not None and str(fresh_id) != pinned_id:
                        raise SandboxStreamError(
                            "conflict",
                            f"volume {self._name} was replaced (expected volume id {pinned_id!r}, got {str(fresh_id)!r}); "
                            "refusing to retry commit against a different volume",
                            {
                                "volume": self._name,
                                "expected_volume_id": pinned_id,
                                "current_volume_id": str(fresh_id),
                            },
                        ) from None
                    self._apply_view(fresh)
                    continue
                raise _map_unimplemented(
                    exc,
                    f"POST /sandboxes/volumes/{self._name}/commit",
                    allow_domain_not_found=True,
                ) from None

        raise SandboxStreamError("conflict", f"volume {self._name} commit failed after CAS retries")

    async def aput_bytes(
        self,
        remote_path: str,
        data: bytes | str,
        *,
        mode: int = 0o644,
        client: AsyncHedra | None = None,
    ) -> VolumeCommit:
        """Upload ``data`` to ``remote_path`` via presigned object storage and commit a new generation."""
        clean_path = _normalize_volume_file_path(remote_path)
        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray, memoryview)):
            raw = bytes(data)
        else:
            raise TypeError(f"data must be bytes or str, not {type(data).__name__}")

        sha256_hex = hashlib.sha256(raw).hexdigest()
        size_bytes = len(raw)
        resolved = _resolve_async_client(client or self._client)
        quoted = urllib.parse.quote(self._name, safe="")

        try:
            _, upload_data = await _api_request(
                resolved,
                "POST",
                f"sandboxes/volumes/{quoted}/files/upload-url",
                json={"sha256": sha256_hex, "size_bytes": size_bytes},
            )
            upload_resp = _to_dict(upload_data)
        except SandboxStreamError as exc:
            raise _map_unimplemented(
                exc,
                f"POST /sandboxes/volumes/{self._name}/files/upload-url",
                allow_domain_not_found=True,
            ) from None

        exists = bool(upload_resp.get("exists", False))
        upload_obj = upload_resp.get("upload")
        if not exists and isinstance(upload_obj, Mapping):
            upload_url = upload_obj.get("url")
            if isinstance(upload_url, str) and upload_url:
                upload_headers = _extract_str_headers(upload_obj.get("headers"))
                try:
                    async with _make_blob_http_client() as blob_client:
                        put_resp = await blob_client.put(
                            upload_url,
                            content=raw,
                            headers=upload_headers,
                        )
                except httpx.HTTPError as exc:
                    raise SandboxUnreachableError(f"failed to upload volume blob: {exc}") from exc
                if put_resp.status_code >= 300:
                    raise SandboxStreamError(
                        "upload_failed",
                        f"volume blob upload refused: HTTP {put_resp.status_code}",
                        {"http_status": put_resp.status_code},
                    )

        if size_bytes > _VERIFY_THRESHOLD_BYTES:
            try:
                await _api_request(
                    resolved,
                    "POST",
                    f"sandboxes/volumes/{quoted}/files/verify",
                    json={"sha256": sha256_hex, "size_bytes": size_bytes},
                )
            except SandboxStreamError as exc:
                raise _map_unimplemented(
                    exc,
                    f"POST /sandboxes/volumes/{self._name}/files/verify",
                    allow_domain_not_found=True,
                ) from None

        return await self._commit_with_cas_retry(
            resolved,
            puts=[
                {
                    "path": clean_path,
                    "sha256": sha256_hex,
                    "size_bytes": size_bytes,
                    "mode": mode,
                }
            ],
            deletes=[],
        )

    async def aput_file(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        mode: int | None = None,
        client: AsyncHedra | None = None,
    ) -> VolumeCommit:
        """Read ``local_path`` from disk and upload it to ``remote_path`` inside the volume."""
        raw, detected_mode = await asyncio.to_thread(_read_local_file_with_mode, local_path)
        effective_mode = detected_mode if mode is None else mode
        return await self.aput_bytes(
            remote_path,
            raw,
            mode=effective_mode,
            client=client,
        )

    async def aread_file(
        self,
        remote_path: str,
        *,
        generation: int | None = None,
        client: AsyncHedra | None = None,
    ) -> bytes:
        """Download ``remote_path`` from the volume via presigned URL and verify its SHA-256 digest."""
        clean_path = _normalize_volume_file_path(remote_path)
        resolved = _resolve_async_client(client or self._client)
        quoted = urllib.parse.quote(self._name, safe="")
        params: dict[str, Any] = {"path": clean_path}
        if generation is not None:
            params["generation"] = generation

        try:
            _, dl_data = await _api_request(
                resolved,
                "GET",
                f"sandboxes/volumes/{quoted}/files/download-url",
                params=params,
            )
            dl_resp = _to_dict(dl_data)
        except SandboxStreamError as exc:
            raise _map_unimplemented(
                exc,
                f"GET /sandboxes/volumes/{self._name}/files/download-url",
                allow_domain_not_found=True,
            ) from None

        download_url: str | None = None
        download_headers: dict[str, str] = {}
        raw_url = dl_resp.get("url")
        if isinstance(raw_url, str):
            download_url = raw_url
            download_headers = _extract_str_headers(dl_resp.get("headers"))
        elif isinstance(raw_url, Mapping):
            u = raw_url.get("url")
            if isinstance(u, str):
                download_url = u
            download_headers = _extract_str_headers(raw_url.get("headers"))

        if not download_url:
            raise SandboxStreamError("internal", "volume download-url response omitted url")

        try:
            async with _make_blob_http_client() as blob_client:
                resp = await blob_client.get(download_url, headers=download_headers)
        except httpx.HTTPError as exc:
            raise SandboxUnreachableError(f"failed to download volume blob: {exc}") from exc

        if resp.status_code >= 300:
            raise SandboxStreamError(
                "internal",
                f"volume blob download failed: HTTP {resp.status_code}",
                {"http_status": resp.status_code},
            )

        content = resp.content
        expected_sha = dl_resp.get("sha256")
        if isinstance(expected_sha, str) and expected_sha.strip():
            expected_clean = expected_sha.strip().lower()
            actual_sha = hashlib.sha256(content).hexdigest()
            if actual_sha != expected_clean:
                raise SandboxStreamError(
                    "internal",
                    f"volume file {clean_path!r} SHA-256 mismatch: expected {expected_clean}, got {actual_sha}",
                    {
                        "path": clean_path,
                        "expected_sha256": expected_clean,
                        "actual_sha256": actual_sha,
                    },
                )
        return content

    async def adownload_file(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        generation: int | None = None,
        client: AsyncHedra | None = None,
    ) -> None:
        """Download and SHA-256 verify ``remote_path``, writing atomically to ``local_path``."""
        content = await self.aread_file(remote_path, generation=generation, client=client)
        await asyncio.to_thread(_atomic_write_file, local_path, content)

    async def aremove_file(
        self,
        remote_path: str,
        *,
        client: AsyncHedra | None = None,
    ) -> VolumeCommit:
        """Remove ``remote_path`` from the volume by committing a new generation (with CAS retry)."""
        clean_path = _normalize_volume_file_path(remote_path)
        resolved = _resolve_async_client(client or self._client)
        return await self._commit_with_cas_retry(resolved, puts=[], deletes=[clean_path])

    async def acommits(
        self,
        *,
        limit: int = 50,
        client: AsyncHedra | None = None,
    ) -> _List[VolumeCommit]:
        """List commit history for this volume via ``GET /sandboxes/volumes/{name}/commits``."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit must be a positive integer, got {limit!r}")
        resolved = _resolve_async_client(client or self._client)
        quoted = urllib.parse.quote(self._name, safe="")
        try:
            _, data = await _api_request(
                resolved,
                "GET",
                f"sandboxes/volumes/{quoted}/commits",
                params={"limit": limit},
            )
        except SandboxStreamError as exc:
            raise _map_unimplemented(
                exc,
                f"GET /sandboxes/volumes/{self._name}/commits",
                allow_domain_not_found=True,
            ) from None

        if isinstance(data, list):
            raw_items = data
        else:
            dumped = _to_dict(data)
            items_val = dumped.get("data")
            if not isinstance(items_val, list):
                items_val = dumped.get("commits", [])
            raw_items = items_val if isinstance(items_val, list) else []
        return [_commit_from_dict(_to_dict(item)) for item in raw_items]

    # ------------------------------------------------------------ sync lifecycle & file I/O

    @classmethod
    def create(
        cls,
        name: str,
        *,
        create_if_missing: bool = False,
        storage_class: str = "STANDARD",
        client: Hedra | None = None,
    ) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(
            cls.acreate(
                name,
                create_if_missing=create_if_missing,
                storage_class=storage_class,
                client=async_client,
            )
        )
        vol._sync_client = resolved
        return vol

    @classmethod
    def get(cls, name: str, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(cls.aget(name, client=async_client))
        vol._sync_client = resolved
        return vol

    def reload(self, *, client: Hedra | None = None) -> Volume:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        runner.run(self.areload(client=async_client))
        return self

    @classmethod
    def ensure(
        cls,
        name: str,
        *,
        storage_class: str = "STANDARD",
        client: Hedra | None = None,
    ) -> Volume:
        resolved = _resolve_sync_client(client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        vol = runner.run(cls.aensure(name, storage_class=storage_class, client=async_client))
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

    def list_files(
        self,
        path: str = "/",
        *,
        recursive: bool = False,
        generation: int | None = None,
        client: Hedra | None = None,
    ) -> _List[VolumeFileEntry]:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(
            self.alist_files(
                path,
                recursive=recursive,
                generation=generation,
                client=async_client,
            )
        )

    def put_bytes(
        self,
        remote_path: str,
        data: bytes | str,
        *,
        mode: int = 0o644,
        client: Hedra | None = None,
    ) -> VolumeCommit:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.aput_bytes(remote_path, data, mode=mode, client=async_client))

    def put_file(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        mode: int | None = None,
        client: Hedra | None = None,
    ) -> VolumeCommit:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.aput_file(local_path, remote_path, mode=mode, client=async_client))

    def read_file(
        self,
        remote_path: str,
        *,
        generation: int | None = None,
        client: Hedra | None = None,
    ) -> bytes:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.aread_file(remote_path, generation=generation, client=async_client))

    def download_file(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        generation: int | None = None,
        client: Hedra | None = None,
    ) -> None:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        runner.run(self.adownload_file(remote_path, local_path, generation=generation, client=async_client))

    def remove_file(
        self,
        remote_path: str,
        *,
        client: Hedra | None = None,
    ) -> VolumeCommit:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.aremove_file(remote_path, client=async_client))

    def commits(
        self,
        *,
        limit: int = 50,
        client: Hedra | None = None,
    ) -> _List[VolumeCommit]:
        resolved = _resolve_sync_client(client or self._sync_client)
        runner, async_client = resolved._get_sandbox_sync_bridge()
        return runner.run(self.acommits(limit=limit, client=async_client))

    # ------------------------------------------------------------ dunder

    def __repr__(self) -> str:
        return f"Volume(name={self._name!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Volume) and self._name == other._name

    def __hash__(self) -> int:
        return hash(("Volume", self._name))


__all__ = ["Volume", "VolumeCommit", "VolumeFileEntry"]
