"""Native gRPC ``Fs*`` filesystem client (``sb.fs.*`` and ``sb.open()``)."""

from __future__ import annotations

import asyncio
import contextlib
import math
import posixpath
import re
import time
from collections.abc import AsyncIterator, Coroutine, Generator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, NoReturn

from ._grpc import require_grpc, require_proto
from .errors import (
    _CORE_WRITE_FAILURE_DETAILS,
    SandboxStreamError,
    SandboxUnreachableError,
    _from_rpc,
    _from_rpc_parts,
    _unmask_status,
    _watch_first_status,
)
from .session import AsyncSandboxSessionManager, _is_auth_error

_FS_WRITE_CHUNK = 256 << 10
# How long a failed FsWrite keeps re-reading the call's status while it is still grpc.aio's
# failed-write INTERNAL: the broker's own status can land on the call just after it.
_FS_WRITE_STATUS_SETTLE_SECONDS = 1.0
_FS_WRITE_STATUS_POLL_SECONDS = 0.02
_VALID_OPEN_MODES = frozenset({"r", "rb", "w", "wb", "a", "ab"})

# Proto3 enum wire values matching hedra.sandbox.v1.FsFileType / FsWatchEventType
# so importing this module never pulls in google.protobuf or grpc eagerly.
_FILE_TYPE_TO_STR: dict[int, str] = {
    0: "unspecified",
    1: "file",
    2: "directory",
    3: "symlink",
    4: "other",
}

_WATCH_EVENT_TO_STR: dict[int, str] = {
    0: "unspecified",
    1: "create",
    2: "modify",
    3: "delete",
    4: "rename",
    5: "overflow",
}

_STR_TO_WATCH_EVENT: dict[str, int] = {
    "create": 1,
    "modify": 2,
    "delete": 3,
    "rename": 4,
    "overflow": 5,
}


def _ts_to_datetime(ts: Any) -> datetime | None:
    if ts is None:
        return None
    seconds = int(getattr(ts, "seconds", 0))
    nanos = int(getattr(ts, "nanos", 0))
    if seconds == 0 and nanos == 0:
        return None
    return datetime.fromtimestamp(seconds + nanos / 1_000_000_000.0, tz=timezone.utc)


def _file_info_from_pb(pb: Any) -> FileInfo:
    has_mtime = pb.HasField("modified_time") if hasattr(pb, "HasField") else False
    modified = _ts_to_datetime(pb.modified_time) if has_mtime else None
    symlink_target = str(pb.symlink_target) if pb.symlink_target else None
    return FileInfo(
        path=str(pb.path),
        name=str(pb.name),
        file_type=_FILE_TYPE_TO_STR.get(int(pb.type), "unspecified"),
        size=int(pb.size),
        mode=int(pb.mode),
        modified_time=modified,
        symlink_target=symlink_target,
    )


def _watch_event_from_pb(pb: Any) -> FileWatchEvent:
    has_at = pb.HasField("at") if hasattr(pb, "HasField") else False
    at = _ts_to_datetime(pb.at) if has_at else None
    return FileWatchEvent(
        event_type=_WATCH_EVENT_TO_STR.get(int(pb.type), "unspecified"),
        paths=tuple(str(p) for p in pb.paths),
        at=at,
    )


def _check_abs_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"sandbox filesystem path must be absolute, got {path!r}")
    if "\x00" in path:
        raise ValueError("sandbox filesystem path must not contain NUL bytes")
    return path


@dataclass(frozen=True)
class FileInfo:
    """Metadata for a file, directory, or symlink inside a sandbox."""

    path: str
    name: str
    file_type: str
    size: int
    mode: int
    modified_time: datetime | None = None
    symlink_target: str | None = None

    @property
    def is_file(self) -> bool:
        return self.file_type == "file"

    @property
    def is_dir(self) -> bool:
        return self.file_type == "directory"

    @property
    def is_symlink(self) -> bool:
        return self.file_type == "symlink"


@dataclass(frozen=True)
class FileWatchEvent:
    """One filesystem mutation event yielded by ``AsyncSandboxFilesystem.watch``."""

    event_type: str
    paths: tuple[str, ...]
    at: datetime | None = None


class AsyncSandboxFile:
    """Async file-like handle backed by native ``FsRead`` / ``FsWrite`` RPCs."""

    def __init__(
        self,
        fs: AsyncSandboxFilesystem,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> None:
        if mode not in _VALID_OPEN_MODES:
            raise ValueError(f"unsupported file mode {mode!r}; expected one of {sorted(_VALID_OPEN_MODES)}")
        self._fs = fs
        self._path = _check_abs_path(path)
        self._mode = mode
        self._binary = "b" in mode
        self._readable = "r" in mode
        self._writable = "w" in mode or "a" in mode
        self._append = "a" in mode
        self._encoding = encoding
        self._create_parents = create_parents
        self._closed = False

        # Read state
        self._byte_pos = 0
        self._text_buf: str | None = None
        self._text_pos = 0

        # Write state
        self._write_buf = bytearray()
        self._flushed_once = False
        self._flush_failed = False
        self._flush_lock = asyncio.Lock()
        self._append_error: BaseException | None = None

    def _raise_append_error(self) -> NoReturn:
        cause = self._append_error
        assert cause is not None
        if isinstance(cause, SandboxUnreachableError):
            raise SandboxUnreachableError(cause.message, dict(cause.details)) from cause
        if isinstance(cause, SandboxStreamError):
            raise SandboxStreamError(cause.code, cause.message, dict(cause.details)) from cause
        raise SandboxStreamError(
            "internal",
            f"previous append flush to {self._path!r} failed: {cause}",
        ) from cause

    @property
    def path(self) -> str:
        return self._path

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("I/O operation on closed sandbox file")

    async def read(self, size: int = -1) -> str | bytes:
        """Read up to ``size`` bytes (binary mode) or characters (text mode), or to EOF if ``size < 0``."""
        self._ensure_open()
        if not self._readable:
            raise OSError(f"file {self._path!r} is not open for reading (mode={self._mode!r})")

        if self._binary:
            if size == 0:
                return b""
            length = 0 if size < 0 else size
            data = await self._fs.read_bytes(self._path, offset=self._byte_pos, length=length)
            self._byte_pos += len(data)
            return data

        if self._text_buf is None:
            raw = await self._fs.read_bytes(self._path)
            self._text_buf = raw.decode(self._encoding)
            self._text_pos = 0

        if size == 0:
            return ""
        if size < 0:
            out = self._text_buf[self._text_pos :]
            self._text_pos = len(self._text_buf)
            return out
        end = self._text_pos + size
        out = self._text_buf[self._text_pos : end]
        self._text_pos = min(end, len(self._text_buf))
        return out

    async def write(self, data: str | bytes | bytearray | memoryview) -> int:
        """Buffer data to be written to the remote file on ``flush()`` / ``aclose()``."""
        self._ensure_open()
        if not self._writable:
            raise OSError(f"file {self._path!r} is not open for writing (mode={self._mode!r})")
        if self._append_error is not None:
            self._raise_append_error()

        if self._binary:
            if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError(f"a bytes-like object is required, not {type(data).__name__}")
            raw = bytes(data)
            self._write_buf.extend(raw)
            return len(raw)

        if not isinstance(data, str):
            raise TypeError(f"write() argument must be str, not {type(data).__name__}")
        self._write_buf.extend(data.encode(self._encoding))
        return len(data)

    async def flush(self) -> None:
        """Flush buffered write data to the sandbox via ``FsWrite``."""
        async with self._flush_lock:
            self._ensure_open()
            if not self._writable:
                return
            if self._append_error is not None:
                self._raise_append_error()
            if not self._write_buf and (self._flushed_once or self._append):
                return
            payload = bytes(self._write_buf)
            use_append = self._append or self._flushed_once
            try:
                await self._fs.write_bytes(
                    self._path,
                    payload,
                    create_parents=self._create_parents,
                    append=use_append,
                )
            except BaseException as exc:
                self._flush_failed = True
                if use_append and getattr(exc, "_hedra_write_sent_data", True):
                    # An interrupted or failed append after data started sending may have written
                    # part of payload on the broker; never silently succeed or blindly re-append.
                    del self._write_buf[: len(payload)]
                    self._append_error = (
                        exc
                        if isinstance(exc, Exception)
                        else SandboxStreamError(
                            "cancelled",
                            f"append flush to {self._path!r} was interrupted; partial data may have been written",
                        )
                    )
                raise
            del self._write_buf[: len(payload)]
            self._flushed_once = True
            self._flush_failed = False

    async def aclose(self) -> None:
        """Flush pending writes (if any) and close the file handle."""
        if self._closed:
            return
        try:
            if self._writable:
                if self._append_error is not None:
                    self._raise_append_error()
                await self.flush()
        finally:
            self._closed = True

    async def __aenter__(self) -> AsyncSandboxFile:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if exc_type is not None and (
            self._flush_failed
            or self._append_error is not None
            or issubclass(exc_type, (asyncio.CancelledError, KeyboardInterrupt))
        ):
            self._closed = True
            return
        await self.aclose()


class _AsyncFileOpenContext:
    """Awaitable and async context manager returned by ``fs.open(...)`` / ``sb.open(...)``."""

    def __init__(self, coro: Coroutine[Any, Any, AsyncSandboxFile]) -> None:
        self._coro = coro
        self._file: AsyncSandboxFile | None = None

    def __await__(self) -> Generator[Any, None, AsyncSandboxFile]:
        return self._coro.__await__()

    async def __aenter__(self) -> AsyncSandboxFile:
        self._file = await self._coro
        return await self._file.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._file is not None:
            await self._file.__aexit__(exc_type, exc_val, exc_tb)


class AsyncSandboxFilesystem:
    """Native gRPC ``SessionService.Fs*`` client bound to one sandbox replica."""

    def __init__(
        self,
        manager: AsyncSandboxSessionManager,
        sandbox: str,
        *,
        replica: int = 0,
    ) -> None:
        self._manager = manager
        self._sandbox = sandbox
        self._replica = replica

    async def _get_stub(
        self,
        *,
        force_refresh: bool = False,
        stale_token: str | None = None,
    ) -> tuple[Any, tuple[tuple[str, str], ...], str]:
        _, session_pb2_grpc = require_proto()
        channel, creds = await self._manager.get_session(
            self._sandbox,
            self._replica,
            force_refresh=force_refresh,
            stale_token=stale_token,
        )
        return (
            session_pb2_grpc.SessionServiceStub(channel),
            (("authorization", f"Bearer {creds.token}"),),
            creds.token,
        )

    async def stat(self, path: str) -> FileInfo:
        """Inspect ``path`` inside the sandbox (``lstat`` semantics)."""
        clean = _check_abs_path(path)
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsStatRequest(path=clean)
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            try:
                resp = await stub.FsStat(req, metadata=metadata)
                return _file_info_from_pb(resp.info)
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
        raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

    async def exists(self, path: str) -> bool:
        """Return ``True`` if ``path`` exists inside the sandbox, ``False`` only on ``not_found``."""
        try:
            await self.stat(path)
            return True
        except SandboxStreamError as exc:
            if exc.code == "not_found":
                return False
            raise

    async def list_files(
        self,
        path: str,
        *,
        recursive: bool = False,
        max_entries: int = 0,
    ) -> list[FileInfo]:
        """List directory entries under ``path``."""
        clean = _check_abs_path(path)
        if max_entries < 0:
            raise ValueError("max_entries must be >= 0")
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsListRequest(
            path=clean,
            recursive=recursive,
            max_entries=max_entries,
        )
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            call = stub.FsList(req, metadata=metadata)
            entries: list[FileInfo] = []
            try:
                while True:
                    chunk = await call.read()
                    if chunk == grpc_aio.EOF:
                        return entries
                    for entry in chunk.entries:
                        entries.append(_file_info_from_pb(entry))
            except asyncio.CancelledError:
                call.cancel()
                raise
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and not entries and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
        raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

    async def read_bytes(
        self,
        path: str,
        *,
        offset: int = 0,
        length: int = 0,
    ) -> bytes:
        """Read bytes from ``path`` starting at ``offset`` (``length=0`` reads to EOF)."""
        clean = _check_abs_path(path)
        if offset < 0 or length < 0:
            raise ValueError("offset and length must be >= 0")
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsReadRequest(path=clean, offset=offset, length=length)
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            call = stub.FsRead(req, metadata=metadata)
            buf = bytearray()
            try:
                while True:
                    chunk = await call.read()
                    if chunk == grpc_aio.EOF:
                        return bytes(buf)
                    if chunk.data:
                        buf.extend(chunk.data)
            except asyncio.CancelledError:
                call.cancel()
                raise
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and not buf and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
        raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

    async def read_text(self, path: str, *, encoding: str = "utf-8") -> str:
        """Read a UTF-8 (or ``encoding``) text file from the sandbox."""
        return (await self.read_bytes(path)).decode(encoding)

    @staticmethod
    async def _read_call_status(call: Any, timeout: float) -> tuple[Any, str, Any]:
        """The call's ``(code, details, trailing)``, or ``(None, "", None)`` if it can't be read in time."""

        async def read() -> tuple[Any, str, Any]:
            code = await call.code()
            details = (await call.details()) or ""
            trailing = await call.trailing_metadata()
            return code, details, trailing

        try:
            return await asyncio.wait_for(read(), timeout=max(timeout, 0.0))
        except asyncio.CancelledError:
            raise
        except Exception:
            return None, "", None

    @classmethod
    async def _settled_write_status(cls, call: Any, exc: BaseException, first_status: Any) -> tuple[Any, str, Any]:
        """The status a failed ``FsWrite`` ended with, past grpc.aio's failed-write ``INTERNAL``.

        A broker that answers before the upload is done (a refusal, or a status
        it sends once the file is written) can reach the call just after the
        write failed. Its status then shows up on the call a moment later, so it
        is re-read for up to ``_FS_WRITE_STATUS_SETTLE_SECONDS``.
        """
        grpc, grpc_aio = require_grpc()
        deadline = time.monotonic() + _FS_WRITE_STATUS_SETTLE_SECONDS
        if isinstance(exc, grpc_aio.AioRpcError):
            status: tuple[Any, str, Any] = (exc.code(), exc.details() or "", exc.trailing_metadata())
        else:
            status = await cls._read_call_status(call, deadline - time.monotonic())
        code, details, trailing = _unmask_status(*status, first_status)

        def masked() -> bool:
            return code is None or (code == grpc.StatusCode.INTERNAL and details == _CORE_WRITE_FAILURE_DETAILS)

        while masked() and time.monotonic() < deadline:
            await asyncio.sleep(_FS_WRITE_STATUS_POLL_SECONDS)
            status = await cls._read_call_status(call, deadline - time.monotonic())
            if status[0] is not None:
                code, details, trailing = _unmask_status(*status, first_status)
        return code, details, trailing

    async def write_bytes(
        self,
        path: str,
        data: bytes | bytearray | memoryview,
        *,
        create_parents: bool = True,
        mode: int = 0,
        append: bool = False,
        atomic: bool = False,
    ) -> FileInfo:
        """Stream bytes into ``path`` inside the sandbox via ``FsWrite``.

        An expired session token is refreshed and the write retried once, except
        for an ``append`` that may already have written part of ``data``: that
        one raises ``SandboxStreamError("unauthenticated")`` so the bytes are
        never appended twice.
        """
        clean = _check_abs_path(path)
        if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"data must be bytes-like, not {type(data).__name__}")
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        raw = bytes(data)
        header = session_pb2.FsWriteHeader(
            path=clean,
            create_parents=create_parents,
            mode=mode,
            append=append,
            atomic=atomic,
        )

        grpc, _ = require_grpc()
        stale_token: str | None = None
        for attempt in range(2):
            try:
                stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    setattr(exc, "_hedra_write_sent_data", False)
                raise
            call = stub.FsWrite(metadata=metadata)
            first_status = _watch_first_status(call)
            sent_data = False
            try:
                await call.write(session_pb2.FsWriteChunk(header=header))
                for offset in range(0, len(raw), _FS_WRITE_CHUNK):
                    sent_data = True
                    await call.write(session_pb2.FsWriteChunk(data=raw[offset : offset + _FS_WRITE_CHUNK]))
                await call.write(session_pb2.FsWriteChunk(finish=True))
                await call.done_writing()
                resp = await call
                if resp.HasField("info"):
                    return _file_info_from_pb(resp.info)
                name = clean.rsplit("/", 1)[-1] or "/"
                return FileInfo(
                    path=clean,
                    name=name,
                    file_type="file",
                    size=int(resp.bytes_written),
                    mode=mode or 0o644,
                )
            except asyncio.CancelledError as exc:
                call.cancel()
                with contextlib.suppress(Exception):
                    setattr(exc, "_hedra_write_sent_data", sent_data)
                raise
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError) as exc:
                # The broker can answer before the upload is done; its status may then be hidden behind
                # grpc.aio's failed-write INTERNAL, or the next write raises InvalidStateError.
                code, details, trailing = await self._settled_write_status(call, exc, first_status)
                if attempt == 0 and code == grpc.StatusCode.UNAUTHENTICATED:
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    if append and sent_data:
                        # Sending again from the start would append any bytes the broker already wrote twice.
                        err = SandboxStreamError(
                            "unauthenticated",
                            f"the session expired during the append to {clean}; it was not retried "
                            "because part of the data may already be appended",
                        )
                        setattr(err, "_hedra_write_sent_data", True)
                        raise err from None
                    continue
                if (
                    code is None
                    or code == grpc.StatusCode.OK
                    or (code == grpc.StatusCode.INTERNAL and details == _CORE_WRITE_FAILURE_DETAILS)
                ):
                    err = SandboxStreamError(
                        "internal",
                        f"the sandbox ended the write to {clean} before all data was sent; "
                        "the file may be partly written",
                    )
                    setattr(err, "_hedra_write_sent_data", sent_data)
                    raise err from None
                mapped = _from_rpc_parts(code, details, trailing)
                setattr(mapped, "_hedra_write_sent_data", sent_data)
                raise mapped from None
        unauth_err = SandboxStreamError("unauthenticated", "authentication failed after session refresh")
        setattr(unauth_err, "_hedra_write_sent_data", False)
        raise unauth_err

    async def write_text(
        self,
        path: str,
        text: str,
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
        mode: int = 0,
        append: bool = False,
        atomic: bool = False,
    ) -> FileInfo:
        """Encode ``text`` and write it to ``path`` inside the sandbox."""
        if not isinstance(text, str):
            raise TypeError(f"text must be str, not {type(text).__name__}")
        return await self.write_bytes(
            path,
            text.encode(encoding),
            create_parents=create_parents,
            mode=mode,
            append=append,
            atomic=atomic,
        )

    async def mkdir(
        self,
        path: str,
        *,
        create_parents: bool = True,
        mode: int = 0,
    ) -> FileInfo:
        """Create directory ``path`` inside the sandbox."""
        clean = _check_abs_path(path)
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsMkdirRequest(
            path=clean,
            create_parents=create_parents,
            mode=mode,
        )
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            try:
                resp = await stub.FsMkdir(req, metadata=metadata)
                return _file_info_from_pb(resp.info)
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
        raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

    async def remove(self, path: str, *, recursive: bool = False) -> None:
        """Remove file, symlink, or directory ``path`` inside the sandbox."""
        clean = _check_abs_path(path)
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsRemoveRequest(path=clean, recursive=recursive)
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            try:
                await stub.FsRemove(req, metadata=metadata)
                return
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
        raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

    async def rename(self, old_path: str, new_path: str) -> FileInfo | None:
        """Rename/move ``old_path`` to ``new_path`` inside the sandbox via ``Exec`` (``sh`` + ``mv``) + ``FsStat``.

        Requires the ``sandboxes:exec`` scope and ``sh`` in the sandbox image.
        ``new_path`` is the final path, never a directory to move into: an
        existing file or symlink there is replaced (a symlink to a directory
        included, which plain ``mv`` would follow), and an existing directory is
        refused with ``SandboxStreamError("invalid_argument", ...)`` rather than
        nesting the source inside it. A directory source cannot replace a file,
        a symlink to a file or a dangling symlink (also ``invalid_argument``),
        and moving a directory into itself is refused the same way. As with
        ``rename(2)``, a failed rename leaves both paths as they were. Replacing a
        symlink to a directory takes two steps through a ``.hedra-rename-<pid>``
        entry next to ``new_path``. ``SIGHUP``, ``SIGINT`` or ``SIGTERM`` during
        them either puts both paths back (exit 1) or lets a finished move stand,
        but ``SIGKILL`` can leave that entry (holding the source) behind. A call
        that is cancelled or times out ends that way: the sandbox kills the
        command's process group. Returns ``None`` if the move succeeded but the
        follow-up ``stat`` fails.
        """
        clean_old = _check_abs_path(old_path)
        clean_new = _check_abs_path(new_path)
        from .stream import AsyncSandboxStream

        stream = AsyncSandboxStream(self._manager, self._sandbox, replica=self._replica)
        res = await stream.exec(["sh", "-c", _RENAME_SCRIPT, "hedra-rename", clean_old, clean_new])
        if res.exit_code != 0:
            err_msg = res.stderr.decode("utf-8", errors="replace").strip() or f"mv exited with code {res.exit_code}"
            if res.exit_code in (46, 47):
                # Name the caller's paths, not the staging entry: it stands for new_path in the
                # first step (46) and holds old_path's entry in the last one (47).
                staging = re.compile(re.escape(posixpath.dirname(clean_new)) + r"/\.hedra-rename-\d+")
                err_msg = staging.sub(clean_new if res.exit_code == 46 else clean_old, err_msg)
            raise SandboxStreamError(_rename_error_code(res.exit_code, err_msg), err_msg)
        try:
            return await self.stat(clean_new)
        except SandboxStreamError:
            # The move already happened; a failed follow-up stat must not report it as failed.
            return None

    async def watch(
        self,
        path: str,
        *,
        recursive: bool = False,
        filter: Sequence[str] | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
    ) -> AsyncIterator[FileWatchEvent]:
        """Yield live ``FileWatchEvent`` notifications under ``path``."""
        clean = _check_abs_path(path)
        if timeout is not None and timeout_seconds is not None:
            raise ValueError("specify either 'timeout' or 'timeout_seconds', not both")
        effective_timeout = 0
        if timeout is not None:
            if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
                raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")
            effective_timeout = 0 if timeout == 0 else max(1, int(math.ceil(float(timeout))))
        elif timeout_seconds is not None:
            if isinstance(timeout_seconds, bool) or timeout_seconds < 0:
                raise ValueError("timeout_seconds must be >= 0")
            effective_timeout = timeout_seconds

        enum_filter: list[int] = []
        if filter is not None:
            for item in filter:
                key = item.strip().lower()
                if key not in _STR_TO_WATCH_EVENT:
                    raise ValueError(f"unknown watch filter {item!r}; expected one of {sorted(_STR_TO_WATCH_EVENT)}")
                enum_filter.append(_STR_TO_WATCH_EVENT[key])

        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        req = session_pb2.FsWatchRequest(
            path=clean,
            recursive=recursive,
            filter=enum_filter,
            timeout_seconds=effective_timeout,
        )
        stale_token: str | None = None
        for attempt in range(2):
            stub, metadata, token = await self._get_stub(force_refresh=(attempt > 0), stale_token=stale_token)
            call = stub.FsWatch(req, metadata=metadata)
            yielded_any = False
            try:
                while True:
                    event_pb = await call.read()
                    if event_pb == grpc_aio.EOF:
                        return
                    yielded_any = True
                    yield _watch_event_from_pb(event_pb)
            except asyncio.CancelledError:
                call.cancel()
                raise
            except GeneratorExit:
                call.cancel()
                return
            except grpc_aio.AioRpcError as exc:
                if attempt == 0 and not yielded_any and _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=token)
                    stale_token = token
                    continue
                raise _from_rpc(exc) from None
            finally:
                with contextlib.suppress(Exception):
                    call.cancel()

    def open(
        self,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> _AsyncFileOpenContext:
        """Open a file inside the sandbox.

        Supports ``async with await sb.open(path, "r") as f:`` as well as
        ``async with sb.open(path, "r") as f:`` and ``f = await sb.open(path, "r")``.

        When exiting an ``async with`` block for a writable handle, buffered
        writes are flushed like built-in ``open()`` (including on normal
        exceptions, ``SystemExit``, and ``GeneratorExit``), except when a prior
        ``flush()`` already failed or the block exited due to
        ``asyncio.CancelledError`` or ``KeyboardInterrupt``.
        """

        async def _open() -> AsyncSandboxFile:
            return AsyncSandboxFile(
                self,
                path,
                mode=mode,
                encoding=encoding,
                create_parents=create_parents,
            )

        return _AsyncFileOpenContext(_open())


# `sh -c` body of `fs.rename`; $1 is the source and $2 the final path (both absolute).
_RENAME_SCRIPT = (
    'if [ ! -e "$1" ] && [ ! -L "$1" ]; then echo "$1: No such file or directory" >&2; exit 44; fi; '
    'if [ "$1" = "$2" ]; then exit 0; fi; '
    'mkdir -p -- "$(dirname "$2")" || exit 1; '
    # A symlink to a directory is replaced, as rename(2) does, which no mv (GNU or busybox, with or
    # without -T) does. The source is first moved to a staging name next to the link, so the link
    # is removed only once the move can no longer fail, and it is put back if the last step fails.
    'if [ -L "$2" ] && [ -d "$2" ]; then '
    'link=$(readlink "$2") || exit 1; '
    'tmp="$(dirname "$2")/.hedra-rename-$$"; '
    'if [ -e "$tmp" ] || [ -L "$tmp" ]; then echo "$tmp: File exists" >&2; exit 1; fi; '
    # Installed before the first step, the trap judges by what is on disk: with the staging entry
    # there, the source goes back and the link is restored (exit 1); without it, the source still
    # in place means nothing moved (exit 1), and the source gone means the last step finished
    # (exit 0). A signal can land during either `mv`, which still completes. SIGKILL can't be caught.
    'trap \'if [ -e "$tmp" ] || [ -L "$tmp" ]; then '
    '{ [ -e "$1" ] || [ -L "$1" ]; } || mv -f -- "$tmp" "$1"; '
    '[ -e "$2" ] || [ -L "$2" ] || ln -s -- "$link" "$2"; exit 1; fi; '
    '{ [ -e "$1" ] || [ -L "$1" ]; } && exit 1; exit 0\' HUP INT TERM; '
    'err=$(mv -f -- "$1" "$tmp" 2>&1) || { printf "%s\\n" "$err" >&2; exit 46; }; '
    'if ! rm -f -- "$2"; then mv -f -- "$tmp" "$1"; exit 1; fi; '
    'err=$(mv -f -- "$tmp" "$2" 2>&1) && exit 0; '
    'ln -s -- "$link" "$2"; mv -f -- "$tmp" "$1"; printf "%s\\n" "$err" >&2; exit 47; '
    "fi; "
    'if [ -d "$2" ] && [ ! -L "$2" ]; then echo "$2: Is a directory" >&2; exit 45; fi; '
    'err=$(mv -fT -- "$1" "$2" 2>&1) && exit 0; '
    'case "$err" in '
    '*"invalid option"*|*"unrecognized option"*|*"illegal option"*|*"Usage:"*|*"usage:"*) '
    'mv -f -- "$1" "$2" ;; '
    '*) printf "%s\\n" "$err" >&2; exit 1 ;; '
    "esac"
)

# mv / rename(2) messages (GNU coreutils and busybox, matched case-insensitively) for a move the
# caller asked for that cannot happen.
_RENAME_INVALID_PHRASES = (
    "is a directory",
    "cannot overwrite directory",
    "cannot overwrite non-directory",
    "not a directory",
    "subdirectory of itself",
    "invalid argument",
)


def _rename_error_code(exit_code: int, message: str) -> str:
    if exit_code == 44:
        return "not_found"
    lowered = message.lower()
    if exit_code == 45 or any(phrase in lowered for phrase in _RENAME_INVALID_PHRASES):
        return "invalid_argument"
    if "No such file" in message:
        return "not_found"
    if "Permission denied" in message or "Operation not permitted" in message or "Read-only file system" in message:
        return "permission_denied"
    return "internal"


__all__ = [
    "AsyncSandboxFile",
    "AsyncSandboxFilesystem",
    "FileInfo",
    "FileWatchEvent",
    "_AsyncFileOpenContext",
]
