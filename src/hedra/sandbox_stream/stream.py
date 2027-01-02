"""Async gRPC ``SessionService`` streaming client: exec, TTY, tar cp, and port-forward."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import errno
import inspect
import io
import logging
import math
import os
import posixpath
import queue
import re
import shutil
import socket
import stat
import struct
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import TracebackType
from typing import IO, Any, NoReturn, cast

from ._grpc import require_grpc, require_proto
from .errors import (
    SandboxDisconnectedError,
    SandboxStreamError,
    SandboxUnreachableError,
    _FirstRpcStatus,
    _from_rpc,
    _from_rpc_parts,
    _unmask_rpc_error,
    _unmask_status,
    _watch_first_status,
)
from .filesystem import AsyncSandboxFilesystem
from .process import (
    AsyncProcess,
    _AsyncProcessSpawnContext,
    _await_exit_frame,
    _client_exec_deadline,
    _mark_exec_timeout_unsupported,
    _timeout_refusal_is_certain,
)
from .secret import Secret, _merge_exec_env_and_secrets
from .session import AsyncSandboxSessionManager, _is_auth_error

_STDIN_CHUNK = 32 << 10
_PORT_CHUNK = 32 << 10
_PORT_AUTH_REPLAY_MAX = 1 << 20
_LOGS_SESSION_SCOPES: tuple[str, ...] = ("sandbox:read",)
_STDERR_MAX = 64 << 10
_PROBE_MAX = 4 << 10
_QUEUE_DEPTH = 16
_GUNZIP_CHUNK_SIZE = 65536
_MAX_EXTRACT_BYTES: int | None = None
_MAX_EXTRACT_MEMBERS: int | None = None
_logger = logging.getLogger(__name__)
# Allow one frame to cross the budget. Include an estimate for the bytes
# object and its queue slot so tiny frames cannot exhaust memory first.
_TTY_READ_AHEAD_BYTES = 16 << 20
_TTY_CHUNK_OVERHEAD = 64

# Tar streaming helper scripts for cp_to / cp_from.
_UPLOAD_SCRIPT = (
    'if [ "${3:-}" = new ]; then mode=new; elif [ -d "$1" ]; then mode=dir; else mode=new; fi && '
    'if [ "$mode" = dir ]; then cd -- "$1"; else cd -- "$2"; fi && '
    'echo "$mode" && exec tar -xf -'
)
_UPLOAD_SCRIPT_GZ = (
    'if [ "${3:-}" = new ]; then mode=new; elif [ -d "$1" ]; then mode=dir; else mode=new; fi && '
    'if [ "$mode" = dir ]; then cd -- "$1"; else cd -- "$2"; fi && '
    'if command -v gzip >/dev/null 2>&1; then echo "${mode}:gz" && exec tar -xzf -; '
    'else echo "${mode}:raw" && exec tar -xf -; fi'
)
_TOTALS_ANNOUNCED = "[hedra-cp] totals"
_LOSS_MARKER = "dropped: the broker stopped reading this sandbox's stream"
_TOTALS_RE = re.compile(rb"Total bytes written: (\d+)")
_DOWNLOAD_SCRIPT = (
    "export LC_ALL=C\n"
    "h=\n"
    'if [ -L "$1/$2" ]; then if [ -d "$1/$2" ]; then set -- "$1" "$2/."; else h=-h; fi; fi\n'
    'case "$(tar --version 2>/dev/null)" in\n'
    f'*GNU*) echo "{_TOTALS_ANNOUNCED}" >&2; '
    'exec tar -cf - -b 64 --totals $h -C "$1" -- "$2" ;;\n'
    '*) exec tar -cf - $h -C "$1" -- "$2" ;;\n'
    "esac"
)
_DOWNLOAD_SCRIPT_GZ = (
    "export LC_ALL=C\n"
    "h=\n"
    'if [ -L "$1/$2" ]; then if [ -d "$1/$2" ]; then set -- "$1" "$2/."; else h=-h; fi; fi\n'
    "gz=0\n"
    "if command -v gzip >/dev/null 2>&1; then gz=1; fi\n"
    'case "$(tar --version 2>/dev/null)" in\n'
    f'*GNU*) echo "{_TOTALS_ANNOUNCED}" >&2; '
    'if [ "$gz" = 1 ]; then exec tar -cf - -b 64 --totals -z $h -C "$1" -- "$2"; '
    'else exec tar -cf - -b 64 --totals $h -C "$1" -- "$2"; fi ;;\n'
    '*) if [ "$gz" = 1 ]; then exec tar -czf - $h -C "$1" -- "$2"; '
    'else exec tar -cf - $h -C "$1" -- "$2"; fi ;;\n'
    "esac"
)
_ERR_NO_TAR = "the image has no `tar`; `cp` needs GNU tar and `sh` in the image"

OutputCallback = Callable[[bytes], Awaitable[None] | None]


def _resolve_workdir(workdir: str | None, cwd: str | None) -> str | None:
    if workdir is not None and cwd is not None:
        raise ValueError("specify either 'workdir' or 'cwd', not both")
    return cwd if cwd is not None else workdir


def _resolve_timeout(
    timeout_seconds: int | None,
    timeout: int | float | None,
) -> tuple[int | None, float | None]:
    """Return ``(proto_timeout_seconds, client_timeout_float)``."""
    if timeout is not None and timeout_seconds is not None:
        raise ValueError("specify either 'timeout' or 'timeout_seconds', not both")
    if timeout is not None:
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")
        if timeout == 0:
            return 0, 0.0
        return max(1, int(math.ceil(float(timeout)))), float(timeout)
    if timeout_seconds is not None:
        if isinstance(timeout_seconds, bool) or timeout_seconds < 0:
            raise ValueError(f"timeout_seconds must be >= 0, got {timeout_seconds!r}")
        return timeout_seconds, float(timeout_seconds)
    return None, None


@dataclass(frozen=True)
class ExecResult:
    """Low-level binary outcome of a command executed over ``AsyncSandboxStream.exec``."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False

    @property
    def stdout_text(self) -> str:
        """UTF-8 decoded ``stdout`` (replacing invalid byte sequences)."""
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def stderr_text(self) -> str:
        """UTF-8 decoded ``stderr`` (replacing invalid byte sequences)."""
        return self.stderr.decode("utf-8", errors="replace")

    @property
    def ok(self) -> bool:
        """``True`` when the command exited with status 0 and did not time out."""
        return self.exit_code == 0 and not self.timed_out

    def raise_for_status(self) -> ExecResult:
        """Raise ``SandboxStreamError`` if the command failed or timed out, else return ``self``."""
        if self.ok:
            return self
        if self.timed_out:
            raise SandboxStreamError(
                "timeout",
                f"command timed out (exit_code={self.exit_code})",
                {"exit_code": self.exit_code, "timed_out": True},
            )
        detail = self.stderr_text.strip()
        suffix = f": {detail}" if detail else ""
        raise SandboxStreamError(
            "command_failed",
            f"command exited with code {self.exit_code}{suffix}",
            {"exit_code": self.exit_code, "timed_out": False},
        )


@dataclass(frozen=True)
class CommandResult:
    """Text-first outcome returned by ``AsyncSandbox.exec`` and ``SyncSandbox.exec``."""

    exit_code: int
    stdout: str
    stderr: str
    stdout_bytes: bytes
    stderr_bytes: bytes
    timed_out: bool = False

    @classmethod
    def from_exec_result(cls, result: ExecResult) -> CommandResult:
        return cls(
            exit_code=result.exit_code,
            stdout=result.stdout_text,
            stderr=result.stderr_text,
            stdout_bytes=result.stdout,
            stderr_bytes=result.stderr,
            timed_out=result.timed_out,
        )

    @property
    def ok(self) -> bool:
        """``True`` when the command exited with status 0 and did not time out."""
        return self.exit_code == 0 and not self.timed_out

    def raise_for_status(self) -> CommandResult:
        """Raise ``SandboxStreamError`` if the command failed or timed out, else return ``self``."""
        if self.ok:
            return self
        if self.timed_out:
            raise SandboxStreamError(
                "timeout",
                f"command timed out (exit_code={self.exit_code})",
                {"exit_code": self.exit_code, "timed_out": True},
            )
        detail = self.stderr.strip()
        suffix = f": {detail}" if detail else ""
        raise SandboxStreamError(
            "command_failed",
            f"command exited with code {self.exit_code}{suffix}",
            {"exit_code": self.exit_code, "timed_out": False},
        )


@dataclass(frozen=True)
class LogChunk:
    """One streamed log chunk returned by ``AsyncSandboxStream.logs(...)``."""

    data: bytes
    stream: str = "stdout"
    at: datetime | None = None
    session_id: str | None = None
    eof: bool = False

    @property
    def text(self) -> str:
        """UTF-8 decoded chunk text (replacing invalid byte sequences)."""
        return self.data.decode("utf-8", errors="replace")


def _pb_stream_name(stream_val: int) -> str:
    # Proto3 enum wire values: STREAM_STDOUT=1, STREAM_STDERR=2.
    if stream_val == 2:
        return "stderr"
    if stream_val == 1:
        return "stdout"
    return "unspecified"


def _log_chunk_from_pb(pb: Any) -> LogChunk:
    at: datetime | None = None
    if pb.HasField("at"):
        ts = pb.at
        at = datetime.fromtimestamp(ts.seconds + ts.nanos / 1_000_000_000.0, tz=timezone.utc)
    sid = str(pb.session_id) if pb.session_id else None
    return LogChunk(
        data=bytes(pb.data),
        stream=_pb_stream_name(int(pb.stream)),
        at=at,
        session_id=sid,
        eof=bool(pb.eof),
    )


class AsyncTTYSession:
    """Interactive PTY session opened by ``AsyncSandboxStream.exec_tty``."""

    def __init__(
        self,
        call: Any,
        *,
        manager: AsyncSandboxSessionManager | None = None,
        sandbox: str = "",
        replica: int = 0,
        token: str | None = None,
        client_timeout: float | None = None,
        start_kwargs: dict[str, Any] | None = None,
        fallback_client_timeout: float | None = None,
        first_status: _FirstRpcStatus | None = None,
        confirm_timeout_unsupported: bool = False,
        auth_retried: bool = False,
    ) -> None:
        self._call = call
        self._first_status = first_status if first_status is not None else _watch_first_status(call)
        # See AsyncProcess: the first frame after a fallback retry confirms the `timeout_seconds` refusal.
        self._confirm_timeout_unsupported = confirm_timeout_unsupported
        self._auth_retried = auth_retried
        self._manager = manager
        self._sandbox = sandbox
        self._replica = replica
        self._token = token
        self._client_deadline: float | None = (
            (time.monotonic() + client_timeout) if client_timeout is not None else None
        )
        self._start_kwargs: dict[str, Any] | None = dict(start_kwargs) if start_kwargs is not None else None
        self._fallback_client_timeout: float | None = fallback_client_timeout
        self._exit_code: int | None = None
        self._timed_out: bool = False
        self._received_any_frame: bool = False
        self._stdin_closed: bool = False
        self._any_input_sent: bool = False
        self._closed: bool = False
        self._write_lock = asyncio.Lock()
        # Read ahead while the queue has room. Once full, the pump cannot see the
        # exit frame until a reader drains output. A late stdin write can then
        # cause grpc.aio to discard the unread tail, including the exit status.
        self._output_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._buffered_bytes = 0
        self._output_drained = asyncio.Event()
        self._error: SandboxStreamError | None = None
        self._pump_task: asyncio.Task[None] = asyncio.create_task(self._pump())

    @property
    def exit_code(self) -> int | None:
        """Command exit code once the PTY session has exited, else ``None``."""
        return self._exit_code

    @property
    def timed_out(self) -> bool:
        """Whether the supervisor or client-side deadline terminated the command due to timeout."""
        return self._timed_out

    def _note_start_refusal(self, err: SandboxStreamError) -> SandboxStreamError:
        """Cache an `unsupported` refusal of `timeout_seconds` that surfaced on a write."""
        if (
            err.code == "unsupported"
            and not self._received_any_frame
            and self._manager is not None
            and _timeout_refusal_is_certain(self._start_kwargs)
        ):
            _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
        return err

    async def _handle_write_error(self, exc: BaseException) -> NoReturn:
        grpc, grpc_aio = require_grpc()
        if self._exit_code is None:
            await _await_exit_frame(self._pump_task, self._call, exc)
        if self._exit_code is not None and not self._timed_out:
            # The read-ahead already has the exit frame: the write failed because the process exited.
            raise SandboxStreamError("failed_precondition", "the PTY process has already exited") from None
        if isinstance(exc, grpc_aio.AioRpcError):
            rpc_exc = _unmask_rpc_error(exc, self._first_status)
            if rpc_exc.code() == grpc.StatusCode.OK:
                raise SandboxStreamError("failed_precondition", "the PTY process has already exited") from None
            if not self._received_any_frame and _is_auth_error(rpc_exc) and self._manager is not None:
                self._manager.invalidate(self._sandbox, self._replica, token=self._token)
            if self._timed_out and rpc_exc.code() == grpc.StatusCode.CANCELLED:
                raise SandboxStreamError("timeout", "the PTY command timed out") from None
            if self._client_deadline is not None and rpc_exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                self._timed_out = True
                self._exit_code = 124
            raise self._note_start_refusal(_from_rpc(rpc_exc)) from None
        if isinstance(exc, asyncio.InvalidStateError):
            done_fn = getattr(self._call, "done", None)
            if callable(done_fn):
                call_done = False
                with contextlib.suppress(Exception):
                    call_done = bool(done_fn())
                if not call_done:
                    raise SandboxStreamError("failed_precondition", "stdin already closed") from None
            code = None
            details = ""
            trailing = None
            with contextlib.suppress(Exception):
                code = await self._call.code()
            with contextlib.suppress(Exception):
                details = (await self._call.details()) or ""
            with contextlib.suppress(Exception):
                trailing = await self._call.trailing_metadata()
            code, details, trailing = _unmask_status(code, details, trailing, self._first_status)
            if code is not None and code != grpc.StatusCode.OK:
                if (
                    code == grpc.StatusCode.UNAUTHENTICATED
                    and not self._received_any_frame
                    and self._manager is not None
                ):
                    self._manager.invalidate(self._sandbox, self._replica, token=self._token)
                if code == grpc.StatusCode.DEADLINE_EXCEEDED and self._client_deadline is not None:
                    self._timed_out = True
                    self._exit_code = 124
                if self._timed_out and code in (grpc.StatusCode.CANCELLED, grpc.StatusCode.DEADLINE_EXCEEDED):
                    raise SandboxStreamError("timeout", "the sandbox did not answer within the deadline") from None
                raise self._note_start_refusal(_from_rpc_parts(code, details, trailing)) from None
            if self._timed_out or (self._client_deadline is not None and time.monotonic() >= self._client_deadline):
                self._timed_out = True
                if self._exit_code is None:
                    self._exit_code = 124
                raise SandboxStreamError("timeout", "the sandbox did not answer within the deadline") from None
            raise SandboxStreamError("failed_precondition", "the PTY process has already exited") from None
        raise exc

    async def send_stdin(self, data: bytes) -> None:
        """Send raw input bytes to the PTY."""
        if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"stdin data must be bytes, not {type(data).__name__}")
        raw = bytes(data)
        if not raw:
            return
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        async with self._write_lock:
            if self._stdin_closed:
                raise SandboxStreamError("failed_precondition", "stdin already closed")
            if self._exit_code is not None and not self._timed_out:
                # The exit frame is in, but the call may still accept a write until its status lands.
                raise SandboxStreamError("failed_precondition", "the PTY process has already exited")
            self._any_input_sent = True
            try:
                for offset in range(0, len(raw), _STDIN_CHUNK):
                    await self._call.write(session_pb2.ExecClientFrame(stdin=raw[offset : offset + _STDIN_CHUNK]))
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError) as exc:
                await self._handle_write_error(exc)

    async def send_eof(self) -> None:
        """Signal end-of-input on the PTY stream."""
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        async with self._write_lock:
            if self._stdin_closed:
                return
            self._stdin_closed = True
            self._any_input_sent = True
            try:
                await self._call.write(session_pb2.ExecClientFrame(stdin_eof=True))
                await self._call.done_writing()
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError) as exc:
                await self._handle_write_error(exc)

    async def resize(self, rows: int, cols: int) -> None:
        """Resize the remote PTY window."""
        if rows <= 0 or cols <= 0:
            raise ValueError("rows and cols must be positive integers")
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        async with self._write_lock:
            if self._stdin_closed:
                raise SandboxStreamError("failed_precondition", "stdin already closed")
            self._any_input_sent = True
            try:
                await self._call.write(session_pb2.ExecClientFrame(resize=session_pb2.ExecResize(rows=rows, cols=cols)))
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError) as exc:
                await self._handle_write_error(exc)

    async def read_output(self) -> AsyncIterator[bytes]:
        """Yield live output chunks from the PTY until the process exits.

        The background reader buffers up to a 16 MiB budget including estimated
        per-chunk overhead. When full, it waits for you to consume output. Until
        then ``exit_code`` can stay unknown after exit, a late stdin write may
        raise ``exit_status_lost``, and the client timeout still runs. Any session
        error is raised after the buffered output has been yielded.
        """
        while True:
            chunk = await self._output_q.get()
            if chunk is None:
                # Leave the end marker for any other reader of this session.
                self._end_output()
                break
            self._buffered_bytes -= len(chunk) + _TTY_CHUNK_OVERHEAD
            if self._buffered_bytes < _TTY_READ_AHEAD_BYTES:
                self._output_drained.set()
            yield chunk
        if self._error is not None:
            raise self._error

    def _end_output(self) -> None:
        """Leave a sentinel for the next reader, including after early close."""
        self._output_q.put_nowait(None)

    async def _next_tty_frame(self) -> Any:
        # Include backpressure in the same deadline as the transport read.
        while self._buffered_bytes >= _TTY_READ_AHEAD_BYTES:
            self._output_drained.clear()
            await self._output_drained.wait()
        return await self._call.read()

    async def _pump(self) -> None:
        try:
            await self._read_frames()
        except asyncio.CancelledError:
            raise
        except SandboxStreamError as exc:
            self._error = exc
        except Exception as exc:  # e.g. a custom session minter raising its own error type
            self._error = SandboxStreamError("internal", f"reading the PTY output failed: {exc!r}")
        finally:
            self._end_output()

    async def _read_frames(self) -> None:
        grpc, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        received_exit_code = False
        dropped_server_timeout = False
        auth_retried = self._auth_retried
        while True:
            try:
                while True:
                    if self._client_deadline is not None:
                        remaining = self._client_deadline - time.monotonic()
                        if remaining <= 0:
                            self._timed_out = True
                            self._exit_code = 124
                            with contextlib.suppress(Exception):
                                self._call.cancel()
                            return
                        try:
                            frame = await asyncio.wait_for(self._next_tty_frame(), timeout=remaining)
                        except asyncio.TimeoutError:
                            self._timed_out = True
                            self._exit_code = 124
                            with contextlib.suppress(Exception):
                                self._call.cancel()
                            return
                    else:
                        frame = await self._next_tty_frame()
                    if frame == grpc_aio.EOF:
                        return
                    self._received_any_frame = True
                    if self._confirm_timeout_unsupported:
                        self._confirm_timeout_unsupported = False
                        _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                    which = frame.WhichOneof("frame")
                    if which == "data":
                        chunk = bytes(frame.data.chunk)
                        if chunk:
                            self._buffered_bytes += len(chunk) + _TTY_CHUNK_OVERHEAD
                            self._output_q.put_nowait(chunk)
                    elif which == "exit_code":
                        self._exit_code = int(frame.exit_code)
                        self._timed_out = bool(frame.exit_timed_out)
                        received_exit_code = True
                        # Exit frame arrived; drop client deadline so a late EOF never overwrites exit code.
                        self._client_deadline = None
            except grpc_aio.AioRpcError as exc:
                exc = _unmask_rpc_error(exc, self._first_status)
                if not self._received_any_frame and _is_auth_error(exc) and self._manager is not None:
                    self._manager.invalidate(self._sandbox, self._replica, token=self._token)
                if received_exit_code or exc.code() == grpc.StatusCode.OK:
                    return
                if self._client_deadline is not None and exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                    self._timed_out = True
                    self._exit_code = 124
                    return
                mapped = _from_rpc(exc)
                if (
                    _is_auth_error(exc)
                    and not auth_retried
                    and not self._received_any_frame
                    and not self._any_input_sent
                    and not self._closed
                    and self._start_kwargs is not None
                    and self._manager is not None
                ):
                    auth_retried = True
                    stale_token = self._token
                    retry_kwargs = dict(self._start_kwargs)
                    retry_timeout: float | None = None
                    if self._client_deadline is not None:
                        retry_timeout = self._client_deadline - time.monotonic()
                        if retry_timeout <= 0:
                            self._timed_out = True
                            self._exit_code = 124
                            return
                    if not await self._reconnect_without_timeout(
                        retry_kwargs,
                        retry_timeout,
                        session_pb2,
                        session_pb2_grpc,
                        force_refresh=True,
                        stale_token=stale_token,
                        error_prefix="reconnecting after auth refresh failed",
                    ):
                        if self._closed or self._timed_out:
                            return
                        raise mapped from None
                    continue
                if (
                    mapped.code == "unsupported"
                    and not dropped_server_timeout
                    and not self._received_any_frame
                    and self._start_kwargs is not None
                    and "timeout_seconds" in self._start_kwargs
                    and self._manager is not None
                ):
                    certain = _timeout_refusal_is_certain(self._start_kwargs)
                    if certain:
                        _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                    if not self._any_input_sent and not self._closed:
                        dropped_server_timeout = True
                        self._confirm_timeout_unsupported = not certain
                        retry_kwargs = dict(self._start_kwargs)
                        retry_kwargs.pop("timeout_seconds", None)
                        self._start_kwargs = retry_kwargs
                        fallback_timeout = self._fallback_client_timeout
                        self._client_deadline = (
                            (time.monotonic() + fallback_timeout)
                            if (fallback_timeout is not None and fallback_timeout > 0)
                            else None
                        )
                        if not await self._reconnect_without_timeout(
                            retry_kwargs, fallback_timeout, session_pb2, session_pb2_grpc
                        ):
                            if self._closed or self._timed_out:
                                return
                            raise mapped from None
                        continue
                raise mapped from None

    async def _reconnect_without_timeout(
        self,
        retry_kwargs: dict[str, Any],
        fallback_timeout: float | None,
        session_pb2: Any,
        session_pb2_grpc: Any,
        *,
        force_refresh: bool = False,
        stale_token: str | None = None,
        error_prefix: str = "reconnecting without timeout_seconds failed",
    ) -> bool:
        """Open a new Exec stream for the ``unsupported`` or auth-refresh retry.

        Returns False if the session was closed or received user input meanwhile,
        and raises a ``SandboxStreamError`` (never a raw ``grpc.aio.AioRpcError``)
        if the reconnect fails.
        """
        grpc, grpc_aio = require_grpc()
        assert self._manager is not None
        new_first_status: _FirstRpcStatus | None = None
        try:
            get_session_awaitable: Awaitable[tuple[Any, Any]] = self._manager.get_session(
                self._sandbox,
                self._replica,
                force_refresh=force_refresh,
                stale_token=stale_token,
            )
            caller_future: asyncio.Future[tuple[Any, Any]] | None = (
                get_session_awaitable if isinstance(get_session_awaitable, asyncio.Future) else None
            )
            if self._client_deadline is not None:
                mint_remaining = self._client_deadline - time.monotonic()
                if mint_remaining <= 0:
                    if inspect.iscoroutine(get_session_awaitable):
                        get_session_awaitable.close()
                    self._timed_out = True
                    self._exit_code = 124
                    return False
                if caller_future is not None:
                    done, _ = await asyncio.wait({caller_future}, timeout=mint_remaining)
                    if not done:
                        self._timed_out = True
                        self._exit_code = 124
                        return False
                    channel, creds = caller_future.result()
                else:
                    mint_task: asyncio.Future[tuple[Any, Any]] = asyncio.ensure_future(get_session_awaitable)
                    try:
                        done, _ = await asyncio.wait({mint_task}, timeout=mint_remaining)
                    except BaseException:
                        if not mint_task.done():
                            mint_task.cancel()
                        await asyncio.gather(mint_task, return_exceptions=True)
                        raise
                    if not done:
                        mint_task.cancel()
                        await asyncio.gather(mint_task, return_exceptions=True)
                        self._timed_out = True
                        self._exit_code = 124
                        return False
                    channel, creds = mint_task.result()
            elif caller_future is not None:
                await asyncio.wait({caller_future})
                channel, creds = caller_future.result()
            else:
                channel, creds = await get_session_awaitable
            if self._closed or self._any_input_sent:
                return False
            effective_timeout = fallback_timeout
            if self._client_deadline is not None:
                effective_timeout = self._client_deadline - time.monotonic()
                if effective_timeout <= 0:
                    self._timed_out = True
                    self._exit_code = 124
                    return False
            stub = session_pb2_grpc.SessionServiceStub(channel)
            call_kwargs: dict[str, Any] = {"metadata": (("authorization", f"Bearer {creds.token}"),)}
            if effective_timeout is not None and effective_timeout > 0:
                call_kwargs["timeout"] = effective_timeout
            async with self._write_lock:
                if self._closed or self._any_input_sent:
                    return False
                new_call = stub.Exec(**call_kwargs)
                new_first_status = _watch_first_status(new_call)
                with contextlib.suppress(Exception):
                    self._call.cancel()
                self._call = new_call
                self._first_status = new_first_status
                self._token = creds.token
                try:
                    await new_call.write(session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**retry_kwargs)))
                except BaseException:
                    with contextlib.suppress(Exception):
                        new_call.cancel()
                    raise
        except grpc_aio.AioRpcError as exc:
            unmasked = _unmask_rpc_error(exc, new_first_status)
            if _is_auth_error(unmasked):
                self._manager.invalidate(self._sandbox, self._replica, token=self._token)
            if self._client_deadline is not None and unmasked.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                self._timed_out = True
                self._exit_code = 124
                return False
            raise _from_rpc(unmasked) from None
        except (SandboxStreamError, asyncio.CancelledError):
            raise
        except Exception as exc:  # e.g. a custom session minter raising its own error type
            raise SandboxStreamError("internal", f"{error_prefix}: {exc!r}") from exc
        return True

    async def aclose(self) -> None:
        """Close and cancel the underlying gRPC stream."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._call.cancel()
        if not self._pump_task.done():
            self._pump_task.cancel()
        # gather (not a suppressed await) so a cancel of aclose() itself still propagates.
        await asyncio.gather(self._pump_task, return_exceptions=True)
        # A pump cancelled before its first step never reached its finally: end any reader here.
        self._end_output()


@dataclass
class _PortForwardAttemptState:
    chunks: list[bytes] = field(default_factory=list)
    buffered_bytes: int = 0
    local_eof: bool = False
    replay_overflow: bool = False
    remote_transferred: bool = False
    remote_ended: bool = False


def _reset_connection(writer: asyncio.StreamWriter) -> None:
    """Close with a TCP RST, so the peer can't take it for the end of the data."""
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    transport = getattr(writer, "transport", None)
    abort_fn = getattr(transport, "abort", None)
    if callable(abort_fn):
        with contextlib.suppress(Exception):
            abort_fn()
    elif not writer.is_closing():
        writer.close()


class AsyncPortForward:
    """Async context manager forwarding a local TCP port to a sandbox port via gRPC."""

    def __init__(
        self,
        manager: AsyncSandboxSessionManager,
        sandbox: str,
        remote_port: int,
        *,
        replica: int = 0,
        local_host: str = "127.0.0.1",
        local_port: int = 0,
    ) -> None:
        if not (1 <= remote_port <= 65535):
            raise ValueError(f"remote_port must be between 1 and 65535, got {remote_port}")
        if not (0 <= local_port <= 65535):
            raise ValueError(f"local_port must be between 0 and 65535, got {local_port}")
        self._manager = manager
        self._sandbox = sandbox
        self._replica = replica
        self._remote_port = remote_port
        self._local_host = local_host
        self._requested_local_port = local_port
        self._bound_local_port = local_port
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def remote_port(self) -> int:
        return self._remote_port

    @property
    def local_host(self) -> str:
        return self._local_host

    @property
    def local_port(self) -> int:
        return self._bound_local_port

    @property
    def address(self) -> tuple[str, int]:
        return (self._local_host, self._bound_local_port)

    async def start(self) -> AsyncPortForward:
        """Bind the local TCP listener and begin accepting forwarded connections."""
        if self._server is not None:
            return self
        self._closed = False
        server = await asyncio.start_server(
            self._accept_client,
            host=self._local_host,
            port=self._requested_local_port,
        )
        self._server = server
        if server.sockets:
            sockname = server.sockets[0].getsockname()
            self._local_host = str(sockname[0])
            self._bound_local_port = int(sockname[1])
        return self

    def _accept_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._closed:
            _reset_connection(writer)
            return
        task = asyncio.create_task(self._bridge_connection(reader, writer))
        self._tasks.add(task)

        def on_done(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            # A bridge cancelled before its first step never ran its own clean-up.
            if not writer.is_closing():
                _reset_connection(writer)

        task.add_done_callback(on_done)

    async def _bridge_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        grpc, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        call: Any = None
        abort_transport = False
        state = _PortForwardAttemptState()
        try:
            stale_token: str | None = None
            for attempt in range(2):
                channel, creds = await self._manager.get_session(
                    self._sandbox,
                    self._replica,
                    force_refresh=(attempt > 0),
                    stale_token=stale_token,
                )
                stub = session_pb2_grpc.SessionServiceStub(channel)
                call = stub.PortForward(metadata=(("authorization", f"Bearer {creds.token}"),))
                first_status = _watch_first_status(call)
                state.remote_transferred = False
                try:
                    await call.write(session_pb2.PortClientFrame(open=self._remote_port))
                    if attempt > 0 and state.chunks:
                        for chunk in state.chunks:
                            await call.write(session_pb2.PortClientFrame(data=chunk))
                        state.chunks.clear()
                    if attempt > 0 and state.local_eof:
                        await call.write(session_pb2.PortClientFrame(eof=True))
                        await call.done_writing()

                    await self._pump_bidirectional(
                        reader,
                        writer,
                        call,
                        first_status=first_status,
                        attempt=attempt,
                        state=state,
                    )
                    return
                except grpc_aio.AioRpcError as exc:
                    exc = _unmask_rpc_error(exc, first_status)
                    if exc.code() == grpc.StatusCode.OK:
                        return
                    if _is_auth_error(exc):
                        self._manager.invalidate(self._sandbox, self._replica, token=creds.token)
                    if (
                        attempt == 0
                        and not state.remote_transferred
                        and not state.replay_overflow
                        and _is_auth_error(exc)
                    ):
                        stale_token = creds.token
                        with contextlib.suppress(Exception):
                            call.cancel()
                        call = None
                        continue
                    abort_transport = True
                    return
        except asyncio.CancelledError:
            # Closing the forward mid-response must not look like the response's end.
            abort_transport = not state.remote_ended
            if call is not None:
                with contextlib.suppress(Exception):
                    call.cancel()
            raise
        except Exception:
            abort_transport = True
            if call is not None:
                with contextlib.suppress(Exception):
                    call.cancel()
        finally:
            if call is not None:
                with contextlib.suppress(Exception):
                    call.cancel()
            if abort_transport:
                _reset_connection(writer)
            else:
                if not writer.is_closing():
                    writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _pump_bidirectional(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        call: Any,
        *,
        first_status: _FirstRpcStatus,
        attempt: int,
        state: _PortForwardAttemptState,
    ) -> None:
        grpc, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        grpc_error: Any = None

        async def tcp_to_grpc() -> None:
            if attempt > 0 and state.local_eof:
                return
            try:
                while True:
                    chunk = await reader.read(_PORT_CHUNK)
                    if not chunk:
                        if attempt == 0 and not state.remote_transferred:
                            state.local_eof = True
                        await call.write(session_pb2.PortClientFrame(eof=True))
                        await call.done_writing()
                        return
                    if attempt == 0 and not state.remote_transferred and not state.replay_overflow:
                        if state.buffered_bytes + len(chunk) <= _PORT_AUTH_REPLAY_MAX:
                            state.chunks.append(chunk)
                            state.buffered_bytes += len(chunk)
                        else:
                            state.replay_overflow = True
                            state.chunks.clear()
                    await call.write(session_pb2.PortClientFrame(data=chunk))
            except asyncio.CancelledError:
                raise
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError, OSError):
                return

        async def grpc_to_tcp() -> None:
            nonlocal grpc_error
            try:
                while True:
                    frame = await call.read()
                    if frame == grpc_aio.EOF:
                        break
                    which = frame.WhichOneof("frame")
                    if which == "data" and frame.data:
                        state.remote_transferred = True
                        if state.chunks:
                            state.chunks.clear()
                        writer.write(bytes(frame.data))
                        await writer.drain()
                    elif which == "eof":
                        state.remote_transferred = True
                        break
                state.remote_ended = True
            except grpc_aio.AioRpcError as exc:
                unmasked = _unmask_rpc_error(exc, first_status)
                if unmasked.code() != grpc.StatusCode.OK:
                    grpc_error = unmasked
                else:
                    state.remote_ended = True
            except OSError:
                return
            finally:
                # Only send clean TCP FIN on clean remote EOF; broker errors and cancels abort with RST
                # so the local client sees ConnectionResetError rather than mistaking truncated data for EOF.
                if state.remote_ended and writer.can_write_eof() and not writer.is_closing():
                    with contextlib.suppress(OSError, RuntimeError):
                        writer.write_eof()

        up_task = asyncio.create_task(tcp_to_grpc())
        down_task = asyncio.create_task(grpc_to_tcp())
        try:
            # Wait for the remote->local side to finish; if local->remote finishes first
            # (half-close), keep draining server output until the server closes or errors.
            await down_task
        finally:
            if not up_task.done():
                up_task.cancel()
            if not down_task.done():
                down_task.cancel()
            await asyncio.gather(up_task, down_task, return_exceptions=True)

        if grpc_error is not None:
            raise grpc_error

    async def aclose(self) -> None:
        """Stop accepting new connections and cancel all active forwarded streams.

        A connection whose remote side has not ended is reset, so a response cut
        off here is not mistaken for a complete one.
        """
        self._closed = True
        server = self._server
        self._server = None
        if server is not None:
            server.close()

        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

        if server is not None:
            await server.wait_closed()

    async def __aenter__(self) -> AsyncPortForward:
        return await self.start()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()


# ------------------------------------------------------------------ tar cp helpers


def _no_tar(code: int, output: bool) -> bool:
    """Match ``noTar`` in ``cp.go``: exit 127 or silent exit 2."""
    return code == 127 or (code == 2 and not output)


def _validate_remote(remote: str) -> str:
    if not remote or not remote.startswith("/"):
        raise ValueError("remote path must be absolute")
    if ".." in remote.split("/"):
        raise ValueError("remote path must not contain '..'")
    clean = posixpath.normpath(remote)
    if clean.startswith("//"):
        clean = "/" + clean.lstrip("/")
    return clean


def _process_umask() -> int:
    try:
        with open("/proc/self/status", encoding="ascii", errors="ignore") as f:
            for line in f:
                if line.startswith("Umask:"):
                    return int(line.split(":", 1)[1].strip(), 8)
    except OSError:
        pass
    mask = os.umask(0)
    os.umask(mask)
    return mask


def _err_reason(err: SandboxStreamError) -> str:
    return err.message or err.code


def _incomplete_error(err: SandboxStreamError, message: str) -> SandboxStreamError:
    if isinstance(err, SandboxDisconnectedError):
        return SandboxDisconnectedError(message, details=err.details)
    if isinstance(err, SandboxUnreachableError):
        return SandboxUnreachableError(message, details=err.details)
    return SandboxStreamError(err.code, message, err.details)


class _CopyStderr:
    """Line-oriented stderr parser matching ``copyStderr`` in ``cp.go``."""

    def __init__(self) -> None:
        self._partial = bytearray()
        self._kept = bytearray()
        self.any = False
        self.gnu = False
        self.dropped = False
        self.totals: int | None = None

    def write(self, data: bytes) -> None:
        if data:
            self.any = True
        self._partial.extend(data)
        while True:
            idx = self._partial.find(b"\n")
            if idx < 0:
                break
            line = bytes(self._partial[: idx + 1])
            del self._partial[: idx + 1]
            self._handle_line(line)
        if len(self._partial) > _STDERR_MAX:
            self.flush()

    def flush(self) -> None:
        if self._partial:
            line = bytes(self._partial)
            self._partial.clear()
            self._handle_line(line)

    def _handle_line(self, line: bytes) -> None:
        if _TOTALS_ANNOUNCED.encode("ascii") in line:
            self.gnu = True
            return
        match = _TOTALS_RE.search(line)
        if match is not None:
            self.totals = int(match.group(1))
            return
        if _LOSS_MARKER.encode("ascii") in line:
            self.dropped = True
        room = _STDERR_MAX - len(self._kept)
        if room > 0:
            self._kept.extend(line[:room])

    def text(self) -> str:
        self.flush()
        return self._kept.decode("utf-8", "replace").strip()


class _AsyncQueueWriter(io.RawIOBase):
    """Thread-safe writable stream pushing ``_STDIN_CHUNK`` chunks to an ``asyncio.Queue``."""

    def __init__(
        self,
        send_q: asyncio.Queue[bytes | BaseException | None],
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
    ) -> None:
        self._q = send_q
        self._loop = loop
        self._stop = stop
        self._buf = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        view = memoryview(b).cast("B")
        total = len(view)
        self._buf.extend(view)
        while len(self._buf) >= _STDIN_CHUNK:
            chunk = bytes(self._buf[:_STDIN_CHUNK])
            del self._buf[:_STDIN_CHUNK]
            self._put(chunk)
        return total

    def flush(self) -> None:
        if self._stop.is_set():
            self._buf.clear()
            return
        if self._buf:
            chunk = bytes(self._buf)
            self._buf.clear()
            self._put(chunk)

    def _put(self, item: bytes | None) -> None:
        if self._stop.is_set():
            raise BrokenPipeError("exec stream closed")
        fut = asyncio.run_coroutine_threadsafe(self._q.put(item), self._loop)
        while not self._stop.is_set():
            try:
                fut.result(timeout=0.05)
                return
            except (TimeoutError, concurrent.futures.TimeoutError):
                continue
            except Exception as exc:
                raise BrokenPipeError("exec stream closed") from exc
        fut.cancel()
        raise BrokenPipeError("exec stream closed")


class _StreamEnded(Exception):
    """Internal sentinel pushed to ``_QueueReader`` when the exec stream failed."""


class _QueueReader(io.RawIOBase):
    """Readable stream fed by ``on_stdout`` chunks over a bounded thread queue."""

    def __init__(self, recv_q: queue.Queue[bytes | _StreamEnded | None]) -> None:
        self._q = recv_q
        self._buf = bytearray()
        self._eof = False

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            chunks = [bytes(self._buf)]
            self._buf.clear()
            while not self._eof:
                item = self._q.get()
                if item is None:
                    self._eof = True
                    break
                if isinstance(item, _StreamEnded):
                    self._eof = True
                    raise _StreamEnded()  # a new one: a raised local is a reference cycle
                chunks.append(item)
            return b"".join(chunks)
        while not self._buf and not self._eof:
            item = self._q.get()
            if item is None:
                self._eof = True
                break
            if isinstance(item, _StreamEnded):
                self._eof = True
                raise _StreamEnded()
            if item:
                self._buf.extend(item)
        if not self._buf:
            return b""
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def readinto(self, b: Any) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def drain(self) -> None:
        self._buf.clear()
        while not self._eof:
            item = self._q.get()
            if item is None or isinstance(item, _StreamEnded):
                self._eof = True


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if not (info.isfile() or info.isdir() or info.issym() or info.islnk()):
        return None
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = int(info.mtime)
    return info


class _GzipStreamWriter(io.RawIOBase):
    """Streaming gzip compressor (``level=1``, ``wbits=31``) over a writable stream."""

    def __init__(self, inner: Any, *, level: int = 1) -> None:
        self._inner = inner
        self._comp = zlib.compressobj(level=level, method=zlib.DEFLATED, wbits=31)
        self._finished = False

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        view = memoryview(b).cast("B")
        if not view:
            return 0
        compressed = self._comp.compress(view)
        if compressed:
            self._inner.write(compressed)
        return len(view)

    def finish(self) -> None:
        if not self._finished:
            self._finished = True
            tail = self._comp.flush(zlib.Z_FINISH)
            if tail:
                self._inner.write(tail)


class _AutoGunzipDecoder:
    """Streaming auto-detector that transparently gunzips ``\\x1f\\x8b`` streams and tracks raw tar bytes."""

    def __init__(self, *, max_chunk_size: int = _GUNZIP_CHUNK_SIZE) -> None:
        if max_chunk_size <= 0:
            raise ValueError(f"max_chunk_size must be > 0, got {max_chunk_size!r}")
        self._max_chunk_size = max_chunk_size
        self._header = bytearray()
        self._mode: str = "pending"
        self._decomp: Any = None
        self._nul_trailer = False
        self.wire_bytes: int = 0
        self.tar_bytes: int = 0

    def _iter_bounded_raw(self, data: bytes) -> Iterator[bytes]:
        step = self._max_chunk_size
        for offset in range(0, len(data), step):
            part = data[offset : offset + step]
            if part:
                self.tar_bytes += len(part)
                yield part

    def _iter_decompress_gzip(self, data: bytes) -> Iterator[bytes]:
        assert self._decomp is not None
        buf = data
        while buf:
            if self._nul_trailer:
                # bsdtar/libarchive pads its compressed output to the 10240-byte block
                # size with NULs after the gzip member (GNU gzip ignores them too).
                if buf.strip(b"\x00"):
                    raise zlib.error("trailing garbage after gzip stream")
                break
            if self._decomp.eof:
                if buf[:1] == b"\x00":
                    self._nul_trailer = True
                    continue
                self._decomp = zlib.decompressobj(wbits=31)
            prev_len = len(buf)
            part = self._decomp.decompress(buf, self._max_chunk_size)
            if part:
                self.tar_bytes += len(part)
                yield part
            if self._decomp.eof:
                buf = self._decomp.unused_data
                if buf[:1] == b"\x00":
                    self._nul_trailer = True
                elif buf:
                    # Support concatenated multi-member gzip streams.
                    self._decomp = zlib.decompressobj(wbits=31)
            else:
                buf = self._decomp.unconsumed_tail
                if not buf or (not part and len(buf) == prev_len):
                    break

    def iter_feed(self, chunk: bytes) -> Iterator[bytes]:
        """Incrementally decode ``chunk``, yielding bounded ``<= max_chunk_size`` tar byte chunks."""
        if not chunk:
            return
        self.wire_bytes += len(chunk)
        if self._mode == "pending":
            self._header.extend(chunk)
            if len(self._header) < 2:
                return
            data = bytes(self._header)
            self._header.clear()
            if data[:2] == b"\x1f\x8b":
                self._mode = "gzip"
                self._decomp = zlib.decompressobj(wbits=31)
                yield from self._iter_decompress_gzip(data)
                return
            self._mode = "raw"
            yield from self._iter_bounded_raw(data)
            return
        if self._mode == "raw":
            yield from self._iter_bounded_raw(chunk)
            return
        yield from self._iter_decompress_gzip(chunk)

    def iter_finish(self) -> Iterator[bytes]:
        """Flush any buffered decoder state, yielding bounded ``<= max_chunk_size`` chunks."""
        if self._mode == "pending":
            data = bytes(self._header)
            self._header.clear()
            self._mode = "raw"
            if data:
                yield from self._iter_bounded_raw(data)
            return
        if self._mode == "gzip" and self._decomp is not None:
            while self._decomp.unconsumed_tail:
                tail_in = self._decomp.unconsumed_tail
                yield from self._iter_decompress_gzip(tail_in)
                if self._decomp.eof or self._decomp.unconsumed_tail == tail_in:
                    break
            tail = bytes(self._decomp.flush())
            if tail:
                yield from self._iter_bounded_raw(tail)
            if not self._decomp.eof:
                raise zlib.error("truncated gzip stream")

    def feed(self, chunk: bytes) -> bytes:
        return b"".join(self.iter_feed(chunk))

    def finish(self) -> bytes:
        return b"".join(self.iter_finish())


def _write_tar(fileobj: Any, src: str, arcname: str, *, compress: bool = False) -> None:
    sink: Any = _GzipStreamWriter(fileobj, level=1) if compress else fileobj
    with tarfile.open(fileobj=sink, mode="w|", dereference=False) as archive:
        if arcname == ".":
            for entry in sorted(os.listdir(src)):
                archive.add(
                    os.path.join(src, entry),
                    arcname=entry,
                    recursive=True,
                    filter=_tar_filter,
                )
        else:
            archive.add(src, arcname=arcname, recursive=True, filter=_tar_filter)
    if isinstance(sink, _GzipStreamWriter):
        sink.finish()
    fileobj.flush()


class _CopyAborted(Exception):
    """Internal sentinel raised from exec callbacks to cancel the stream."""


def _local_target(local_str: str, base: str) -> tuple[str, str]:
    """Match ``localTarget`` in ``cp.go``."""
    try:
        st = os.stat(local_str)
    except FileNotFoundError:
        if local_str.endswith(("/", os.sep)) or os.path.basename(local_str) in (".", ".."):
            raise FileNotFoundError(f"{local_str} is not a directory") from None
        parent = os.path.dirname(local_str) or "."
        pst = os.stat(parent)
        if not stat.S_ISDIR(pst.st_mode):
            raise NotADirectoryError(f"{local_str}: its parent {parent} is not a directory") from None
        return parent, os.path.basename(local_str)

    if stat.S_ISDIR(st.st_mode):
        return local_str, ("." if base == "." else base)
    if local_str.endswith(("/", os.sep)):
        raise NotADirectoryError(f"{local_str} is not a directory")
    abs_local = os.path.abspath(local_str)
    return os.path.dirname(abs_local), os.path.basename(abs_local)


def _has_unsafe_path_component(part: str) -> bool:
    """Return True if ``part`` could traverse directories or escape root on this platform."""
    if part == ".." or "\x00" in part:
        return True
    if os.sep == "/":
        # POSIX: '\\' and ':' are ordinary filename bytes.
        return False
    if os.sep in part or (os.altsep is not None and os.altsep in part):
        return True
    # Windows: drive prefixes ("C:", "C:foo") and NTFS streams ("a:b").
    return ":" in part or bool(os.path.splitdrive(part)[0])


def _local_name(entry: str, base: str, name: str) -> str:
    """Validate and map a tar archive member path to its destination path."""
    if entry.startswith("/") or "\x00" in entry or (os.sep != "/" and "\\" in entry):
        raise SandboxStreamError("invalid_argument", f"unsafe archive member {entry!r}")
    if any(_has_unsafe_path_component(p) for p in entry.split("/")):
        raise SandboxStreamError("invalid_argument", f"unsafe archive member {entry!r}")
    clean = posixpath.normpath(entry)
    if any(_has_unsafe_path_component(p) for p in clean.split("/")):
        raise SandboxStreamError("invalid_argument", f"unsafe archive member {entry!r}")
    if base == ".":
        if clean == ".":
            return name
        return posixpath.join(name, clean)
    if clean == base:
        return name
    prefix = base + "/"
    if clean.startswith(prefix):
        return name + clean[len(base) :]
    raise SandboxStreamError("invalid_argument", f"archive member {entry!r} is outside {base!r}")


def _replace_non_dir(path: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        raise SandboxStreamError("invalid_argument", f"{path} is a directory")
    os.unlink(path)


def _mkdir_over(path: str) -> None:
    try:
        os.mkdir(path, 0o700)
        return
    except FileExistsError:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise SandboxStreamError("invalid_argument", f"{path} exists and is not a directory") from None


def _safe_join(root: str, rel_posix: str, *, create_parents: bool = True) -> str:
    """Resolve ``rel_posix`` under ``root``, rejecting traversal, drive prefixes, and symlink components."""
    if rel_posix == ".":
        return root
    if "\x00" in rel_posix or (os.sep != "/" and "\\" in rel_posix):
        raise SandboxStreamError("invalid_argument", f"unsafe archive path {rel_posix!r}")
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    if any(_has_unsafe_path_component(p) for p in parts):
        raise SandboxStreamError("invalid_argument", f"unsafe archive path {rel_posix!r}")
    cur = root
    missing_parent = False
    for i, part in enumerate(parts):
        cur = os.path.join(cur, part)
        if i < len(parts) - 1 and not missing_parent:
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                if create_parents:
                    os.mkdir(cur, 0o700)
                else:
                    missing_parent = True
            else:
                if not stat.S_ISDIR(st.st_mode):
                    raise SandboxStreamError("invalid_argument", f"cannot traverse non-directory {cur!r}")
    return cur


_MAX_SYMLINK_DEPTH = 40
_MAX_SYMLINK_TARGET_BYTES = 4096
_MAX_SKIPPED_SYMLINK_WARNINGS = 5


def _truncate_for_log(text: str, limit: int = 120) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"... ({len(text)} chars)"


def _stash_existing_non_dir(path: str) -> str | None:
    """Move a pre-existing non-directory entry aside to a sibling temp path so rollback can restore it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(st.st_mode):
        raise SandboxStreamError("invalid_argument", f"{path} is a directory")
    parent = os.path.dirname(path) or "."
    fd, backup_path = tempfile.mkstemp(prefix=".hedra-link-bak.", dir=parent)
    os.close(fd)
    try:
        os.replace(path, backup_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(backup_path)
        raise
    return backup_path


def _rollback_symlink(
    link_target: str,
    created_stat: os.stat_result,
    linkname: str,
    backup_path: str | None,
) -> tuple[bool, bool]:
    """Remove a newly-created symlink (if still the same symlink inode and target) and restore any stashed entry.

    Returns ``(backup_handled, link_removed)`` where ``backup_handled`` is True if any stashed backup
    was restored or is no longer needed (False if restoring failed or was skipped and the backup file
    was preserved on disk), and ``link_removed`` is True unless our symlink could not be removed.
    """
    try:
        cur_stat = os.lstat(link_target)
    except FileNotFoundError:
        if backup_path is not None:
            _logger.warning(
                "failed to stat %r during rollback (missing); preserving backup file %r",
                link_target,
                backup_path,
            )
            return False, True
        return True, True
    except OSError as exc:
        if backup_path is not None:
            _logger.warning(
                "failed to stat %r during rollback (%s); preserving backup file %r",
                link_target,
                exc,
                backup_path,
            )
            return False, False
        _logger.warning("failed to stat %r during rollback (%s)", link_target, exc)
        return True, False
    ours = False
    if (
        stat.S_ISLNK(cur_stat.st_mode)
        and cur_stat.st_dev == created_stat.st_dev
        and cur_stat.st_ino == created_stat.st_ino
    ):
        try:
            ours = os.readlink(link_target) == linkname
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                # Path was concurrently replaced with a non-symlink (for example, a regular file).
                pass
            else:
                if backup_path is not None:
                    _logger.warning(
                        "failed to read symlink %r during rollback (%s); preserving backup file %r",
                        link_target,
                        exc,
                        backup_path,
                    )
                else:
                    _logger.warning("failed to read symlink %r during rollback (%s)", link_target, exc)
                return backup_path is None, False
    if ours:
        if backup_path is not None:
            try:
                os.replace(backup_path, link_target)
            except OSError as exc:
                link_removed = True
                try:
                    os.unlink(link_target)
                except FileNotFoundError:
                    pass
                except OSError as unlink_exc:
                    link_removed = False
                    _logger.warning(
                        "failed to unlink unsafe symlink %r during rollback (%s)",
                        link_target,
                        unlink_exc,
                    )
                _logger.warning(
                    "failed to restore %r from backup %r during rollback (%s); preserving backup file",
                    link_target,
                    backup_path,
                    exc,
                )
                return False, link_removed
            return True, True
        try:
            os.unlink(link_target)
        except FileNotFoundError:
            return True, True
        except OSError as unlink_exc:
            _logger.warning(
                "failed to unlink unsafe symlink %r during rollback (%s)",
                link_target,
                unlink_exc,
            )
            return True, False
        return True, True
    if backup_path is not None:
        _logger.warning(
            "skipping rollback of %r because it was modified concurrently; preserving backup file %r",
            link_target,
            backup_path,
        )
        return False, True
    return True, True


def _is_within_root(root_real: str, candidate_real: str) -> bool:
    """Return True if canonical ``candidate_real`` is ``root_real`` or a descendant of it."""
    try:
        return os.path.commonpath([root_real, candidate_real]) == root_real
    except ValueError:
        return False


def _split_symlink_parts(target_text: str) -> tuple[str | None, list[str]]:
    """Split a symlink target into ``(abs_root_or_none, components)``."""
    is_abs = target_text.startswith("/") or os.path.isabs(target_text)
    if os.sep == "/":
        if is_abs:
            return "/", [p for p in target_text.split("/") if p and p != "."]
        return None, [p for p in target_text.split("/") if p and p != "."]
    drive, tail = os.path.splitdrive(target_text)
    norm_tail = tail.replace("\\", "/")
    parts = [p for p in norm_tail.split("/") if p and p != "."]
    if is_abs or drive:
        return (drive + os.sep) if drive else os.sep, parts
    return None, parts


def _resolve_pending_symlink_target(
    link_real: str,
    linkname: str,
    dest_top_real: str,
    pending_real: Mapping[str, str],
    member_name: str,
) -> str:
    """Iteratively resolve ``linkname`` through ``pending_real`` and existing filesystem symlinks.

    Validates against ``pending_real`` and what is on disk during the copy (not against
    future symlink creations by later copies). Raises ``SandboxStreamError("invalid_argument", ...)``
    if resolution escapes ``dest_top_real`` at any step, contains ``..`` after a path name,
    exceeds ``_MAX_SYMLINK_TARGET_BYTES``, or exceeds ``_MAX_SYMLINK_DEPTH`` (including cycles).
    """
    if len(linkname.encode("utf-8", "surrogateescape")) > _MAX_SYMLINK_TARGET_BYTES:
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: symlink target exceeds {_MAX_SYMLINK_TARGET_BYTES} bytes",
        )
    cur = os.path.dirname(link_real)
    abs_root, initial_parts = _split_symlink_parts(linkname)
    if abs_root is not None:
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: absolute symlink target {linkname!r} is not allowed",
        )

    def _check_dotdot(
        parts: list[str],
        *,
        via_path: str | None = None,
        via_target: str | None = None,
        via_on_disk: bool = False,
    ) -> None:
        # ".." after a name can point elsewhere once that entry changes, so only allow it at the start.
        first_name = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
        if ".." in parts[first_name:]:
            if via_path is not None and via_target is not None:
                source_kind = "existing symlink" if via_on_disk else "followed symlink"
                raise SandboxStreamError(
                    "invalid_argument",
                    f"refused {member_name!r}: {source_kind} {via_path!r} -> {via_target!r} has '..' after a name",
                )
            raise SandboxStreamError(
                "invalid_argument",
                f"refused {member_name!r}: symlink target {linkname!r} has '..' after a name",
            )

    _check_dotdot(initial_parts)
    stack = list(reversed(initial_parts))
    hops = 0
    while stack:
        part = stack.pop()
        if not part or part == ".":
            continue
        if part == "..":
            parent = os.path.dirname(cur)
            if not _is_within_root(dest_top_real, parent):
                raise SandboxStreamError(
                    "invalid_argument",
                    f"refused {member_name!r}: symlink target {linkname!r} escapes destination",
                )
            cur = parent
            continue

        next_path = os.path.join(cur, part)
        target_text: str | None = pending_real.get(next_path)
        from_disk = False
        if target_text is None:
            try:
                st = os.lstat(next_path)
            except (FileNotFoundError, NotADirectoryError):
                cur = next_path
                continue
            except OSError as exc:
                raise SandboxStreamError(
                    "invalid_argument",
                    f"refused {member_name!r}: unable to check {next_path!r}: {exc}",
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                try:
                    target_text = os.readlink(next_path)
                except OSError as exc:
                    raise SandboxStreamError(
                        "invalid_argument",
                        f"refused {member_name!r}: unable to read symlink {next_path!r}: {exc}",
                    ) from exc
                from_disk = True

        if target_text is None:
            cur = next_path
            continue

        hops += 1
        if hops > _MAX_SYMLINK_DEPTH:
            raise SandboxStreamError(
                "invalid_argument",
                f"refused {member_name!r}: symlink target {linkname!r} exceeds maximum symlink depth",
            )
        if not target_text or "\x00" in target_text:
            raise SandboxStreamError(
                "invalid_argument",
                f"refused {member_name!r}: unsafe symlink target {linkname!r}",
            )
        if len(target_text.encode("utf-8", "surrogateescape")) > _MAX_SYMLINK_TARGET_BYTES:
            raise SandboxStreamError(
                "invalid_argument",
                f"refused {member_name!r}: symlink target exceeds {_MAX_SYMLINK_TARGET_BYTES} bytes",
            )
        next_abs_root, next_parts = _split_symlink_parts(target_text)
        _check_dotdot(next_parts, via_path=next_path, via_target=target_text, via_on_disk=from_disk)
        if next_abs_root is not None:
            cur = next_abs_root
        stack.extend(reversed(next_parts))

    if not _is_within_root(dest_top_real, cur):
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: symlink target {linkname!r} escapes destination",
        )
    return cur


def _validate_symlink_target(local: str, name: str, linkname: str, member_name: str) -> None:
    """Reject NUL bytes, overlong targets, absolute targets, and relative symlink targets that escape dest."""
    if not linkname or "\x00" in linkname:
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: unsafe symlink target {linkname!r}",
        )
    if len(linkname.encode("utf-8", "surrogateescape")) > _MAX_SYMLINK_TARGET_BYTES:
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: symlink target exceeds {_MAX_SYMLINK_TARGET_BYTES} bytes",
        )
    if linkname.startswith("/") or os.path.isabs(linkname):
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: absolute symlink target {linkname!r} is not allowed",
        )
    if os.sep != "/":
        if "\\" in linkname or bool(os.path.splitdrive(linkname)[0]) or any(":" in p for p in linkname.split("/")):
            raise SandboxStreamError(
                "invalid_argument",
                f"refused {member_name!r}: unsafe symlink target {linkname!r}",
            )
    rel_link = local if name == "." else posixpath.relpath(local, name)
    parent_rel = posixpath.dirname(rel_link)
    resolved = posixpath.normpath(posixpath.join(parent_rel, linkname))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        raise SandboxStreamError(
            "invalid_argument",
            f"refused {member_name!r}: symlink target {linkname!r} escapes destination",
        )


class _CheckedReader:
    """Calls ``check`` before every read of ``source``."""

    def __init__(self, source: IO[bytes], check: Callable[[], None]) -> None:
        self._source = source
        self._check = check

    def read(self, size: int = -1) -> bytes:
        self._check()
        return self._source.read(size)


class _CappedWriter:
    """Writable wrapper enforcing a cumulative extracted-bytes limit across all members."""

    def __init__(self, inner: IO[bytes], remaining_budget: list[int], member_name: str) -> None:
        self._inner = inner
        self._remaining_budget = remaining_budget
        self._member_name = member_name

    def write(self, data: bytes | bytearray | memoryview) -> int:
        n = len(data)
        if n > self._remaining_budget[0]:
            raise SandboxStreamError(
                "resource_exhausted",
                f"archive extraction exceeded maximum byte limit while extracting {self._member_name!r}",
            )
        written = self._inner.write(data)
        self._remaining_budget[0] -= n
        return written


def _validate_extract_limits(
    max_bytes: int | None,
    max_members: int | None,
) -> tuple[int | None, int | None]:
    effective_max_bytes = _MAX_EXTRACT_BYTES if max_bytes is None else max_bytes
    effective_max_members = _MAX_EXTRACT_MEMBERS if max_members is None else max_members
    if effective_max_bytes is not None:
        if isinstance(effective_max_bytes, bool) or not isinstance(effective_max_bytes, int):
            raise ValueError(f"max_bytes must be a non-negative int or None, got {effective_max_bytes!r}")
        if effective_max_bytes < 0:
            raise ValueError(f"max_bytes must be >= 0, got {effective_max_bytes!r}")
    if effective_max_members is not None:
        if isinstance(effective_max_members, bool) or not isinstance(effective_max_members, int):
            raise ValueError(f"max_members must be a non-negative int or None, got {effective_max_members!r}")
        if effective_max_members < 0:
            raise ValueError(f"max_members must be >= 0, got {effective_max_members!r}")
    return effective_max_bytes, effective_max_members


def _extract_tar(
    reader: _QueueReader,
    dest_dir: str,
    base: str,
    name: str,
    *,
    umask: int,
    on_member: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    max_bytes: int | None = None,
    max_members: int | None = None,
) -> None:
    effective_max_bytes, effective_max_members = _validate_extract_limits(max_bytes, max_members)

    dest_root = os.path.abspath(dest_dir)
    pending_dirs: list[tuple[str, int, float]] = []
    # Symlinks are created after every other member so none can redirect a later write
    # (target path -> link text; a later member at the same path replaces it).
    pending_links: dict[str, str] = {}
    pending_link_locals: dict[str, str] = {}
    pending_link_names: dict[str, str] = {}
    extracted_files: set[str] = set()
    extracted_dirs: set[str] = set()
    remaining_bytes = [effective_max_bytes] if effective_max_bytes is not None else None
    member_count = 0
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

    def _check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise _StreamEnded()

    try:
        with tarfile.open(fileobj=cast(IO[bytes], reader), mode="r|") as archive:
            for member in archive:
                _check_cancelled()
                member_count += 1
                if effective_max_members is not None and member_count > effective_max_members:
                    raise SandboxStreamError(
                        "resource_exhausted",
                        f"archive extraction exceeded maximum member count ({effective_max_members})",
                    )
                local = _local_name(member.name, base, name)
                if local == name and not (member.isfile() or member.isdir()):
                    raise SandboxStreamError(
                        "invalid_argument",
                        f"refused {member.name!r}: the copy's top is not a file or a directory",
                    )
                if on_member is not None:
                    on_member(local)
                target = _safe_join(dest_root, local)
                pending_links.pop(target, None)
                pending_link_locals.pop(target, None)
                pending_link_names.pop(target, None)
                extracted_files.discard(target)
                mode = (member.mode & 0o777) & ~umask
                mtime = float(member.mtime)

                if member.isdir():
                    _mkdir_over(target)
                    extracted_dirs.add(target)
                    if local != ".":
                        pending_dirs.append((target, mode, mtime))
                elif member.isfile():
                    _replace_non_dir(target)
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise SandboxStreamError("internal", f"missing data for {member.name!r}")
                    fd = os.open(target, open_flags, member.mode & 0o777)
                    fd_stat = os.fstat(fd)
                    try:
                        with os.fdopen(fd, "wb") as sink:
                            # A hole needs nothing from the stream, so ending the stream can't stop it.
                            source = _CheckedReader(extracted, _check_cancelled) if member.issparse() else extracted
                            dest_sink: Any = (
                                _CappedWriter(sink, remaining_bytes, member.name)
                                if remaining_bytes is not None
                                else sink
                            )
                            shutil.copyfileobj(source, dest_sink, _STDIN_CHUNK)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            cur_stat = os.lstat(target)
                            if cur_stat.st_dev == fd_stat.st_dev and cur_stat.st_ino == fd_stat.st_ino:
                                os.unlink(target)
                        raise
                    _check_cancelled()
                    os.utime(target, (mtime, mtime))
                    extracted_files.add(target)
                elif member.issym():
                    pending_links[target] = member.linkname
                    pending_link_locals[target] = local
                    pending_link_names[target] = member.name
                elif member.islnk():
                    link_local = _local_name(member.linkname, base, name)
                    if name != "." and link_local == name:
                        raise SandboxStreamError(
                            "invalid_argument",
                            f"refused {member.name!r}: a hard link to the copy's top",
                        )
                    link_src = _safe_join(dest_root, link_local, create_parents=False)
                    if link_src in pending_links:
                        # A hard link to a symlink member is another symlink with the same text;
                        # the symlink itself is not on disk yet.
                        pending_links[target] = pending_links[link_src]
                        pending_link_locals[target] = local
                        pending_link_names[target] = member.name
                        continue
                    if link_src not in extracted_files:
                        is_dir = link_src in extracted_dirs
                        if not is_dir:
                            with contextlib.suppress(OSError):
                                is_dir = stat.S_ISDIR(os.lstat(link_src).st_mode)
                        if is_dir:
                            raise SandboxStreamError(
                                "invalid_argument",
                                f"refused {member.name!r}: hard link target {member.linkname!r} is a directory",
                            )
                        raise SandboxStreamError(
                            "invalid_argument",
                            f"refused {member.name!r}: hard link target {member.linkname!r} does not exist in archive",
                        )
                    _replace_non_dir(target)
                    try:
                        if os.link in os.supports_follow_symlinks:
                            os.link(link_src, target, follow_symlinks=False)
                        else:
                            src_st = os.lstat(link_src)
                            if not stat.S_ISREG(src_st.st_mode):
                                kind = "a directory" if stat.S_ISDIR(src_st.st_mode) else "not linkable"
                                raise SandboxStreamError(
                                    "invalid_argument",
                                    f"refused {member.name!r}: hard link target {member.linkname!r} is {kind}",
                                )
                            os.link(link_src, target)
                    except FileNotFoundError as exc:
                        raise SandboxStreamError(
                            "invalid_argument",
                            f"refused {member.name!r}: hard link target {member.linkname!r} does not exist",
                        ) from exc
                    except OSError as exc:
                        # Only a target that can't be hard-linked is the archive's fault; anything
                        # else (ENOSPC, EIO, ...) propagates as it does for regular members.
                        is_dir = False
                        with contextlib.suppress(OSError):
                            is_dir = stat.S_ISDIR(os.lstat(link_src).st_mode)
                        if is_dir:
                            kind = "a directory"
                        elif exc.errno in (errno.EPERM, errno.EMLINK, errno.EXDEV):
                            kind = "not linkable"
                        else:
                            raise
                        raise SandboxStreamError(
                            "invalid_argument",
                            f"refused {member.name!r}: hard link target {member.linkname!r} is {kind}"
                            f" ({exc.strerror or exc})",
                        ) from exc
                    extracted_files.add(target)
    except tarfile.TarError as exc:
        raise SandboxStreamError("internal", f"corrupt tar stream: {exc}") from exc

    _check_cancelled()
    if pending_links:
        dest_root_real = os.path.realpath(dest_root)
        dest_top = dest_root if name == "." else _safe_join(dest_root, name, create_parents=False)
        dest_top_real = os.path.realpath(dest_top)
        pending_real = {
            os.path.join(dest_root_real, os.path.relpath(lp, dest_root)): ln for lp, ln in pending_links.items()
        }
        safe_links: list[tuple[str, str, str]] = []
        skipped_symlinks = 0
        for link_target, linkname in pending_links.items():
            _check_cancelled()
            member_name = pending_link_names.get(link_target, link_target)
            link_local = pending_link_locals[link_target]
            link_real = os.path.join(dest_root_real, os.path.relpath(link_target, dest_root))
            try:
                _validate_symlink_target(link_local, name, linkname, member_name)
                _resolve_pending_symlink_target(
                    link_real,
                    linkname,
                    dest_top_real,
                    pending_real,
                    member_name,
                )
            except SandboxStreamError as exc:
                skipped_symlinks += 1
                if skipped_symlinks <= _MAX_SKIPPED_SYMLINK_WARNINGS:
                    _logger.warning(
                        "skipping unsafe symlink %r -> %r: %s",
                        member_name,
                        _truncate_for_log(linkname),
                        exc.message,
                    )
                continue
            safe_links.append((link_target, linkname, member_name))

        created_links: list[tuple[str, os.stat_result, str | None, str, str]] = []
        rolled_back_ids: set[int] = set()
        stashed_backups: set[str] = set()
        preserved_backups: dict[str, None] = {}

        def _rollback_remaining() -> None:
            for entry in reversed(created_links):
                if id(entry) in rolled_back_ids:
                    continue
                link_target, created_stat, backup_path, _member_name, linkname = entry
                backup_handled, _ = _rollback_symlink(link_target, created_stat, linkname, backup_path)
                if not backup_handled and backup_path is not None:
                    preserved_backups[backup_path] = None
                if backup_path is not None:
                    stashed_backups.discard(backup_path)
                rolled_back_ids.add(id(entry))

        try:
            for link_target, linkname, member_name in safe_links:
                _check_cancelled()
                backup_path = _stash_existing_non_dir(link_target)
                if backup_path is not None:
                    stashed_backups.add(backup_path)
                try:
                    os.symlink(linkname, link_target)
                    created_stat = os.lstat(link_target)
                except BaseException:
                    if backup_path is not None:
                        try:
                            os.replace(backup_path, link_target)
                            stashed_backups.discard(backup_path)
                        except OSError as restore_exc:
                            preserved_backups[backup_path] = None
                            _logger.warning(
                                "failed to restore %r from backup %r after symlink failure (%s); preserving backup file",
                                link_target,
                                backup_path,
                                restore_exc,
                            )
                    raise
                created_links.append((link_target, created_stat, backup_path, member_name, linkname))

            # Archive symlinks are validated against what is on disk during the copy (not against
            # future symlink creations by later copies); iterate until every remaining link is safe.
            unremoved_unsafe_links: list[str] = []
            remaining = list(created_links)
            while remaining:
                link_ids: list[tuple[int, int] | None] = []
                unsafe_reasons_by_id: dict[tuple[int, int], str] = {}
                unsafe_reasons_by_idx: dict[int, str] = {}
                for idx, entry in enumerate(remaining):
                    _check_cancelled()
                    link_target = entry[0]
                    try:
                        entry_stat = os.lstat(link_target)
                        link_id: tuple[int, int] | None = (entry_stat.st_dev, entry_stat.st_ino)
                    except OSError:
                        link_id = None
                    link_ids.append(link_id)
                    reason: str | None = None
                    if not _is_within_root(dest_top_real, os.path.realpath(link_target)):
                        reason = "symlink target escapes destination"
                    else:
                        # realpath() treats an unreadable path as a plain one, this check refuses it.
                        try:
                            _resolve_pending_symlink_target(
                                os.path.join(dest_root_real, os.path.relpath(link_target, dest_root)),
                                entry[4],
                                dest_top_real,
                                {},
                                entry[3],
                            )
                        except SandboxStreamError as exc:
                            reason = exc.message
                    if reason is not None:
                        unsafe_reasons_by_idx[idx] = reason
                        if link_id is not None:
                            unsafe_reasons_by_id.setdefault(link_id, reason)
                if not unsafe_reasons_by_idx:
                    break
                unsafe_created: list[tuple[tuple[str, os.stat_result, str | None, str, str], str]] = []
                next_remaining: list[tuple[str, os.stat_result, str | None, str, str]] = []
                for idx, (entry, link_id) in enumerate(zip(remaining, link_ids)):
                    entry_reason = unsafe_reasons_by_idx.get(idx)
                    if entry_reason is None and link_id is not None:
                        entry_reason = unsafe_reasons_by_id.get(link_id)
                    if entry_reason is not None:
                        unsafe_created.append((entry, entry_reason))
                    else:
                        next_remaining.append(entry)
                for entry, reason in reversed(unsafe_created):
                    link_target, created_stat, backup_path, member_name, linkname = entry
                    skipped_symlinks += 1
                    if skipped_symlinks <= _MAX_SKIPPED_SYMLINK_WARNINGS:
                        _logger.warning(
                            "dropping unsafe symlink %r -> %r: %s",
                            member_name,
                            _truncate_for_log(linkname),
                            reason,
                        )
                    backup_handled, link_removed = _rollback_symlink(link_target, created_stat, linkname, backup_path)
                    if not backup_handled and backup_path is not None:
                        preserved_backups[backup_path] = None
                    if backup_path is not None:
                        stashed_backups.discard(backup_path)
                    rolled_back_ids.add(id(entry))
                    if not link_removed:
                        unremoved_unsafe_links.append(link_target)
                remaining = next_remaining
            if unremoved_unsafe_links:
                _rollback_remaining()
                listed = ", ".join(repr(path) for path in unremoved_unsafe_links[:5])
                suffix = f" (and {len(unremoved_unsafe_links) - 5} more)" if len(unremoved_unsafe_links) > 5 else ""
                backup_note = ""
                if preserved_backups:
                    preserved_list = list(preserved_backups)
                    listed_backups = ", ".join(repr(path) for path in preserved_list[:5])
                    backup_suffix = f" (and {len(preserved_list) - 5} more)" if len(preserved_list) > 5 else ""
                    backup_note = f"; preserved original file backup(s) at: {listed_backups}{backup_suffix}"
                raise SandboxStreamError(
                    "internal",
                    f"failed to remove unsafe symlink(s) during rollback: {listed}{suffix}; "
                    f"delete the listed symlink(s) before copying again{backup_note}",
                )
        except BaseException:
            _rollback_remaining()
            raise
        finally:
            for backup_path in list(stashed_backups):
                if backup_path in preserved_backups:
                    continue
                with contextlib.suppress(OSError):
                    os.unlink(backup_path)
            stashed_backups.clear()
            if skipped_symlinks > _MAX_SKIPPED_SYMLINK_WARNINGS:
                _logger.warning(
                    "skipped %d unsafe symlinks in total (%d additional warnings suppressed)",
                    skipped_symlinks,
                    skipped_symlinks - _MAX_SKIPPED_SYMLINK_WARNINGS,
                )

    for dir_path, dir_mode, dir_mtime in reversed(pending_dirs):
        _check_cancelled()
        os.chmod(dir_path, dir_mode)
        os.utime(dir_path, (dir_mtime, dir_mtime))


async def _put_queue_item(
    q: queue.Queue[bytes | _StreamEnded | None],
    item: bytes | _StreamEnded | None,
    *,
    stop_event: threading.Event | None = None,
    initial_poll: float = 0.0005,
    max_poll: float = 0.01,
) -> bool:
    """Enqueue ``item`` into ``q`` without using the loop's default executor.

    Returns ``False`` if ``stop_event`` becomes set while waiting for queue space.
    """
    delay = initial_poll
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        try:
            q.put_nowait(item)
            return True
        except queue.Full:
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_poll)


async def _wait_for_extractor(
    extractor: threading.Thread,
    on_cancel: Callable[[], None],
    *,
    initial_poll: float = 0.0005,
    max_poll: float = 0.01,
) -> asyncio.CancelledError | None:
    """Wait until ``extractor`` exits without scheduling on the default executor.

    Returns the first ``CancelledError`` received while waiting (or ``None``) so
    callers can re-raise the original cancellation instance for cancel scopes
    such as ``anyio.move_on_after``. Polling ``extractor.is_alive()`` with
    exponential backoff avoids fixed poll latency on fast transfers, prevents
    task-wide cancel spin loops, and still finishes when the loop's default
    executor is saturated or shut down.
    """
    cancel_exc: asyncio.CancelledError | None = None
    delay = initial_poll
    try:
        while extractor.is_alive():
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError as exc:
                if cancel_exc is None:
                    cancel_exc = exc
                on_cancel()
            delay = min(delay * 2, max_poll)
        extractor.join(timeout=0)
        return cancel_exc
    finally:
        cancel_exc = None


class AsyncSandboxStream:
    """Async streaming handle bound to one sandbox replica."""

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
        self._fs: AsyncSandboxFilesystem | None = None

    @property
    def fs(self) -> AsyncSandboxFilesystem:
        """Native gRPC ``Fs*`` filesystem client for this sandbox replica."""
        if self._fs is None:
            self._fs = AsyncSandboxFilesystem(self._manager, self._sandbox, replica=self._replica)
        return self._fs

    @property
    def sandbox(self) -> str:
        return self._sandbox

    @property
    def replica(self) -> int:
        return self._replica

    async def exec(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | bytes | AsyncIterable[bytes] | None = None,
        on_stdout: OutputCallback | None = None,
        on_stderr: OutputCallback | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> ExecResult:
        """Run ``argv`` inside the sandbox over ``SessionService.Exec``.

        When ``on_stdout`` or ``on_stderr`` is provided, chunks are delivered
        live to the callback instead of being buffered in
        ``ExecResult.stdout`` / ``ExecResult.stderr``. ``stdin`` accepts a
        UTF-8 ``str``, ``bytes``, or an ``AsyncIterable[bytes]``.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        effective_workdir = _resolve_workdir(workdir, cwd)
        effective_timeout, effective_timeout_float = _resolve_timeout(timeout_seconds, timeout)
        merged_env, merged_secret_names = _merge_exec_env_and_secrets(env, secret_names, secrets)

        stdin_bytes: bytes | None = None
        stdin_stream: AsyncIterable[bytes] | None = None
        if stdin is not None:
            if isinstance(stdin, str):
                stdin_bytes = stdin.encode("utf-8")
            elif isinstance(stdin, (bytes, bytearray, memoryview)):
                stdin_bytes = bytes(stdin)
            elif hasattr(stdin, "__aiter__"):
                stdin_stream = stdin
            else:
                raise TypeError(f"stdin must be str, bytes, or an AsyncIterable of bytes, not {type(stdin).__name__}")

        grpc, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        is_unsupported_fn = getattr(self._manager, "is_exec_timeout_unsupported", None)
        timeout_unsupported = (
            bool(is_unsupported_fn(self._sandbox, self._replica)) if callable(is_unsupported_fn) else False
        )
        start_kwargs: dict[str, Any] = {
            "argv": list(argv),
            "tty": False,
            "env": merged_env,
        }
        if effective_workdir:
            start_kwargs["workdir"] = effective_workdir
        if effective_timeout is not None and effective_timeout > 0 and not timeout_unsupported:
            start_kwargs["timeout_seconds"] = effective_timeout
        if merged_secret_names:
            start_kwargs["secret_names"] = merged_secret_names
        start_frame = session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**start_kwargs))
        if effective_timeout_float is not None and effective_timeout_float > 0:
            client_timeout: float | None = (
                _client_exec_deadline(effective_timeout_float)
                if "timeout_seconds" in start_kwargs
                else effective_timeout_float
            )
        else:
            client_timeout = None

        stale_token: str | None = None
        auth_retried = False
        dropped_server_timeout = timeout_unsupported
        # Set when this attempt retries without `timeout_seconds` after a refusal that may have been
        # about `workdir` / `secret_names`: the retry's first frame confirms it was the timeout.
        confirm_timeout_unsupported = False
        while True:
            channel, creds = await self._manager.get_session(
                self._sandbox,
                self._replica,
                force_refresh=auth_retried,
                stale_token=stale_token,
            )
            stub = session_pb2_grpc.SessionServiceStub(channel)
            call_kwargs: dict[str, Any] = {"metadata": (("authorization", f"Bearer {creds.token}"),)}
            if client_timeout is not None:
                call_kwargs["timeout"] = client_timeout
            call = stub.Exec(**call_kwargs)
            first_status = _watch_first_status(call)
            client_deadline = (time.monotonic() + client_timeout) if client_timeout is not None else None

            out = bytearray()
            err = bytearray()
            exit_code = -1
            timed_out = False
            received_any_frame = False
            received_exit_code = False
            stdin_error: BaseException | None = None

            async def _send_input(
                _call: Any = call,
                _start: Any = start_frame,
            ) -> None:
                nonlocal stdin_error
                try:
                    await _call.write(_start)
                    if stdin_bytes is not None:
                        for offset in range(0, len(stdin_bytes), _STDIN_CHUNK):
                            if _call.done():
                                return
                            await _call.write(
                                session_pb2.ExecClientFrame(stdin=stdin_bytes[offset : offset + _STDIN_CHUNK])
                            )
                    elif stdin_stream is not None:
                        async for raw_chunk in stdin_stream:
                            if isinstance(raw_chunk, str) or not isinstance(raw_chunk, (bytes, bytearray, memoryview)):
                                raise TypeError(f"stdin iterable must yield bytes, not {type(raw_chunk).__name__}")
                            data = bytes(raw_chunk)
                            if not data:
                                continue
                            for offset in range(0, len(data), _STDIN_CHUNK):
                                if _call.done():
                                    return
                                await _call.write(
                                    session_pb2.ExecClientFrame(stdin=data[offset : offset + _STDIN_CHUNK])
                                )
                    if _call.done():
                        return
                    await _call.write(session_pb2.ExecClientFrame(stdin_eof=True))
                    if _call.done():
                        return
                    await _call.done_writing()
                except asyncio.CancelledError:
                    raise
                except (grpc_aio.AioRpcError, asyncio.InvalidStateError):
                    return
                except BaseException as exc:
                    stdin_error = exc
                    _call.cancel()
                    return

            writer_task = asyncio.create_task(_send_input())
            should_retry = False
            try:
                while True:
                    if client_deadline is not None:
                        remaining = client_deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            exit_code = 124
                            call.cancel()
                            break
                        try:
                            frame = await asyncio.wait_for(call.read(), timeout=remaining)
                        except asyncio.TimeoutError:
                            timed_out = True
                            exit_code = 124
                            call.cancel()
                            break
                    else:
                        frame = await call.read()
                    if frame == grpc_aio.EOF:
                        break
                    received_any_frame = True
                    if confirm_timeout_unsupported:
                        confirm_timeout_unsupported = False
                        _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                    which = frame.WhichOneof("frame")
                    if which == "data":
                        chunk = bytes(frame.data.chunk)
                        if frame.data.stream == session_pb2.STREAM_STDERR:
                            if on_stderr is not None:
                                maybe = on_stderr(chunk)
                                if inspect.isawaitable(maybe):
                                    await maybe
                            else:
                                err.extend(chunk)
                        else:
                            if on_stdout is not None:
                                maybe = on_stdout(chunk)
                                if inspect.isawaitable(maybe):
                                    await maybe
                            else:
                                out.extend(chunk)
                    elif which == "exit_code":
                        exit_code = int(frame.exit_code)
                        timed_out = bool(frame.exit_timed_out)
                        received_exit_code = True
                        # Exit frame arrived; drop client deadline so a late EOF never overwrites exit code.
                        client_deadline = None
            except asyncio.CancelledError:
                if stdin_error is not None:
                    raise stdin_error from None
                call.cancel()
                raise
            except grpc_aio.AioRpcError as exc:
                if stdin_error is not None:
                    raise stdin_error
                exc = _unmask_rpc_error(exc, first_status)
                if received_exit_code or exc.code() == grpc.StatusCode.OK:
                    pass
                elif client_deadline is not None and exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                    timed_out = True
                    exit_code = 124
                else:
                    if _is_auth_error(exc):
                        self._manager.invalidate(self._sandbox, self._replica, token=creds.token)
                        if not auth_retried and not received_any_frame and stdin_stream is None:
                            stale_token = creds.token
                            auth_retried = True
                            should_retry = True
                        else:
                            raise _from_rpc(exc) from None
                    else:
                        mapped = _from_rpc(exc)
                        # On older supervisors that reject ExecStart.timeout_seconds with
                        # `unsupported`, cache the capability refusal and fall back cleanly
                        # to the exact client-side deadline.
                        if (
                            mapped.code == "unsupported"
                            and not dropped_server_timeout
                            and not received_any_frame
                            and "timeout_seconds" in start_kwargs
                        ):
                            certain = _timeout_refusal_is_certain(start_kwargs)
                            if certain:
                                _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                            if stdin_stream is None:
                                confirm_timeout_unsupported = not certain
                                dropped_server_timeout = True
                                start_kwargs.pop("timeout_seconds", None)
                                start_frame = session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**start_kwargs))
                                client_timeout = (
                                    effective_timeout_float
                                    if effective_timeout_float is not None and effective_timeout_float > 0
                                    else None
                                )
                                should_retry = True
                            else:
                                raise mapped from None
                        else:
                            raise mapped from None
            except BaseException:
                call.cancel()
                raise
            finally:
                if not writer_task.done():
                    writer_task.cancel()
                await asyncio.gather(writer_task, return_exceptions=True)

            if should_retry:
                continue
            if stdin_error is not None:
                raise stdin_error
            return ExecResult(
                exit_code=exit_code,
                stdout=bytes(out),
                stderr=bytes(err),
                timed_out=timed_out,
            )

    @asynccontextmanager
    async def exec_tty(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        rows: int = 24,
        cols: int = 80,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> AsyncIterator[AsyncTTYSession]:
        """Open an interactive PTY session as an async context manager.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        if rows <= 0 or cols <= 0:
            raise ValueError("rows and cols must be positive integers")
        effective_workdir = _resolve_workdir(workdir, cwd)
        effective_timeout, effective_timeout_float = _resolve_timeout(timeout_seconds, timeout)
        merged_env, merged_secret_names = _merge_exec_env_and_secrets(env, secret_names, secrets)

        _, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        is_unsupported_fn = getattr(self._manager, "is_exec_timeout_unsupported", None)
        timeout_unsupported = (
            bool(is_unsupported_fn(self._sandbox, self._replica)) if callable(is_unsupported_fn) else False
        )
        start_kwargs: dict[str, Any] = {
            "argv": list(argv),
            "tty": True,
            "env": merged_env,
            "rows": rows,
            "cols": cols,
        }
        if effective_workdir:
            start_kwargs["workdir"] = effective_workdir
        if effective_timeout is not None and effective_timeout > 0 and not timeout_unsupported:
            start_kwargs["timeout_seconds"] = effective_timeout
        if merged_secret_names:
            start_kwargs["secret_names"] = merged_secret_names
        start_frame = session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**start_kwargs))
        if effective_timeout_float is not None and effective_timeout_float > 0:
            client_timeout: float | None = (
                _client_exec_deadline(effective_timeout_float)
                if "timeout_seconds" in start_kwargs
                else effective_timeout_float
            )
        else:
            client_timeout = None

        stale_token: str | None = None
        auth_retried = False
        dropped_server_timeout = timeout_unsupported
        confirm_timeout_unsupported = False
        session: AsyncTTYSession | None = None
        while True:
            channel, creds = await self._manager.get_session(
                self._sandbox,
                self._replica,
                force_refresh=auth_retried,
                stale_token=stale_token,
            )
            stub = session_pb2_grpc.SessionServiceStub(channel)
            call_kwargs: dict[str, Any] = {"metadata": (("authorization", f"Bearer {creds.token}"),)}
            if client_timeout is not None:
                call_kwargs["timeout"] = client_timeout
            call = stub.Exec(**call_kwargs)
            first_status = _watch_first_status(call)
            try:
                await call.write(start_frame)
                session = AsyncTTYSession(
                    call,
                    first_status=first_status,
                    manager=self._manager,
                    sandbox=self._sandbox,
                    replica=self._replica,
                    token=creds.token,
                    client_timeout=client_timeout,
                    start_kwargs=start_kwargs,
                    fallback_client_timeout=(
                        effective_timeout_float
                        if effective_timeout_float is not None and effective_timeout_float > 0
                        else None
                    ),
                    confirm_timeout_unsupported=confirm_timeout_unsupported,
                    auth_retried=auth_retried,
                )
                break
            except grpc_aio.AioRpcError as exc:
                exc = _unmask_rpc_error(exc, first_status)
                with contextlib.suppress(Exception):
                    call.cancel()
                if _is_auth_error(exc):
                    self._manager.invalidate(self._sandbox, self._replica, token=creds.token)
                    if not auth_retried:
                        stale_token = creds.token
                        auth_retried = True
                        continue
                    raise _from_rpc(exc) from None
                mapped = _from_rpc(exc)
                if mapped.code == "unsupported" and not dropped_server_timeout and "timeout_seconds" in start_kwargs:
                    if _timeout_refusal_is_certain(start_kwargs):
                        _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                    else:
                        confirm_timeout_unsupported = True
                    dropped_server_timeout = True
                    start_kwargs.pop("timeout_seconds", None)
                    start_frame = session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**start_kwargs))
                    client_timeout = (
                        effective_timeout_float
                        if effective_timeout_float is not None and effective_timeout_float > 0
                        else None
                    )
                    continue
                raise mapped from None
            except BaseException:
                with contextlib.suppress(Exception):
                    call.cancel()
                raise

        if session is None:
            raise SandboxStreamError("unauthenticated", "authentication failed after session refresh")

        try:
            yield session
        finally:
            await session.aclose()

    async def cp_to(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        compress: bool = True,
        _resolved_mode: str | None = None,
    ) -> None:
        """Stream a local file or directory into ``remote_path`` inside the sandbox."""
        if _resolved_mode is not None and _resolved_mode not in ("dir", "new"):
            raise ValueError(f"invalid _resolved_mode: {_resolved_mode!r}")
        local_str = os.fspath(local_path)
        abs_local = os.path.abspath(local_str)
        if os.path.dirname(abs_local) == abs_local:
            raise ValueError("copy what is under the root, not the root itself")

        # Follow a top-level symlinked source; internal symlinks remain symlinks.
        src = os.path.realpath(abs_local)
        st = os.stat(src)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise ValueError(f"{local_str} is not a file or a directory")

        clean_remote = _validate_remote(remote_path)
        parent_remote = posixpath.dirname(clean_remote) or "/"

        stripped_local = local_str.rstrip("/" + os.sep) or local_str
        merge_contents = stripped_local == "." or stripped_local.endswith(("/.", f"{os.sep}."))
        top_name = "." if merge_contents else os.path.basename(abs_local)

        loop = asyncio.get_running_loop()
        send_q: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue(maxsize=_QUEUE_DEPTH)
        stop = threading.Event()
        stderr = _CopyStderr()
        writer_err: list[BaseException] = []
        writer_thread: threading.Thread | None = None
        writer_started = False
        bytes_sent = 0
        probe_buf = bytearray()
        probed = False
        probe_err: SandboxStreamError | None = None

        def stop_outgoing() -> None:
            stop.set()
            while True:
                try:
                    send_q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            with contextlib.suppress(asyncio.QueueFull):
                send_q.put_nowait(None)

        async def stdin_chunks() -> AsyncIterator[bytes]:
            nonlocal bytes_sent
            while True:
                item = await send_q.get()
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                bytes_sent += len(item)
                yield item

        def on_stdout(chunk: bytes) -> None:
            nonlocal probed, probe_err, writer_thread, writer_started
            if probed:
                return
            nl = chunk.find(b"\n")
            if nl >= 0:
                probe_buf.extend(chunk[:nl])
                probed = True
            else:
                probe_buf.extend(chunk)
            if len(probe_buf) > _PROBE_MAX:
                probe_err = SandboxStreamError(
                    "invalid_argument",
                    "nothing was copied: the sandbox's sh printed more than the one line it was asked for",
                )
                raise _CopyAborted()
            if not probed:
                return
            raw_mode = probe_buf.decode("utf-8", "replace").strip()
            if ":" in raw_mode:
                mode, enc = raw_mode.split(":", 1)
            else:
                mode, enc = raw_mode, "raw"
            use_gzip = compress and enc == "gz"
            if mode == "new":
                if remote_path.endswith("/"):
                    probe_err = SandboxStreamError(
                        "invalid_argument",
                        f"nothing was copied: {remote_path} is not a directory in the sandbox",
                    )
                    raise _CopyAborted()
                arcname = posixpath.basename(clean_remote)
            else:
                arcname = top_name

            def run_writer(target_arcname: str = arcname, gzip_enabled: bool = use_gzip) -> None:
                qw = _AsyncQueueWriter(send_q, loop, stop)
                try:
                    _write_tar(qw, src, target_arcname, compress=gzip_enabled)
                    qw._put(None)
                except BrokenPipeError:
                    pass
                except BaseException as exc:
                    writer_err.append(exc)
                    stop.set()

                    def _deliver_error() -> None:
                        while True:
                            try:
                                send_q.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        with contextlib.suppress(asyncio.QueueFull):
                            send_q.put_nowait(exc)

                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_deliver_error)

            writer_started = True
            writer_thread = threading.Thread(target=run_writer, daemon=True)
            writer_thread.start()

        aborted = False
        result: ExecResult | None = None
        exec_err: SandboxStreamError | None = None
        upload_script = _UPLOAD_SCRIPT_GZ if compress else _UPLOAD_SCRIPT
        upload_argv = ["sh", "-c", upload_script, "cp", remote_path, parent_remote]
        if _resolved_mode is not None and not (_resolved_mode == "new" and not stat.S_ISDIR(st.st_mode)):
            upload_argv.append(_resolved_mode)
        try:
            result = await self.exec(
                upload_argv,
                stdin=stdin_chunks(),
                on_stdout=on_stdout,
                on_stderr=stderr.write,
            )
        except _CopyAborted:
            aborted = True
        except SandboxStreamError as exc:
            exec_err = exc
        finally:
            stop_outgoing()
            if writer_thread is not None:
                await asyncio.to_thread(writer_thread.join, 10.0)

        if probe_err is not None:
            raise probe_err
        if writer_err:
            raise writer_err[0]
        if exec_err is not None:
            if writer_started:
                prefix = "the copy is incomplete" if bytes_sent > 0 else "nothing was copied"
                raise _incomplete_error(exec_err, f"{prefix}: {_err_reason(exec_err)}") from exec_err
            raise exec_err
        if not aborted and result is not None and result.exit_code != 0:
            code = result.exit_code
            if code < 0:
                raise SandboxStreamError("internal", "the exec stream ended without an exit code")
            detail = stderr.text()
            suffix = f": {detail}" if detail else ""
            if not probed:
                if _no_tar(code, bool(probe_buf) or stderr.any):
                    raise SandboxStreamError("invalid_argument", _ERR_NO_TAR)
                raise SandboxStreamError(
                    "not_found",
                    f"nothing was copied: neither {remote_path} nor its parent is a directory "
                    f"in the sandbox (exit {code}){suffix}",
                )
            if code == 127:
                raise SandboxStreamError("invalid_argument", _ERR_NO_TAR)
            prefix = "the copy is incomplete" if bytes_sent > 0 else "nothing was copied"
            raise SandboxStreamError(
                "invalid_argument",
                f"{prefix}: tar in the sandbox exited {code}{suffix}",
            )

    async def cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        compress: bool = True,
        max_bytes: int | None = None,
        max_members: int | None = None,
        _resolved_target: tuple[str, str] | None = None,
    ) -> None:
        """Stream a remote file or directory from ``remote_path`` to ``local_path``.

        If cancelled or timed out while extracting locally, waits for any
        in-progress file write to finish before raising so no background
        extractor thread can race with a subsequent retry. ``max_bytes`` and
        ``max_members`` optionally bound total extracted bytes and archive
        members (``None`` for unlimited). Symlinks whose targets are absolute,
        contain ``..`` after a path name, form a loop, exceed 4096 bytes, or
        resolve outside the copied directory are skipped with a warning; copy a
        parent directory holding both the symlink and its target to preserve
        them. Archive symlinks are validated against what is on disk during the
        copy (not against future symlink creations by later copies).
        """
        _validate_extract_limits(max_bytes, max_members)
        clean_remote = _validate_remote(remote_path)
        if clean_remote == "/":
            raise ValueError("cannot cp_from '/' directly")
        stripped_remote = remote_path.rstrip("/") or "/"
        if stripped_remote.endswith("/."):
            parent, base = clean_remote, "."
        else:
            parent = posixpath.dirname(clean_remote) or "/"
            base = posixpath.basename(clean_remote)

        dest_dir, target_name = (
            _resolved_target if _resolved_target is not None else _local_target(os.fspath(local_path), base)
        )
        umask = _process_umask()

        recv_q: queue.Queue[bytes | _StreamEnded | None] = queue.Queue(maxsize=_QUEUE_DEPTH)
        reader = _QueueReader(recv_q)
        extract_err: list[BaseException] = []
        extract_failed = threading.Event()
        cancel_extract = threading.Event()
        last_member = ""

        def record_member(rel_path: str) -> None:
            nonlocal last_member
            last_member = rel_path

        def run_extract() -> None:
            try:
                _extract_tar(
                    reader,
                    dest_dir,
                    base,
                    target_name,
                    umask=umask,
                    on_member=record_member,
                    cancel_event=cancel_extract,
                    max_bytes=max_bytes,
                    max_members=max_members,
                )
            except _StreamEnded:
                pass
            except BaseException as exc:
                extract_err.append(exc)
                extract_failed.set()
            finally:
                reader.drain()

        extractor = threading.Thread(target=run_extract, daemon=True)
        extractor.start()

        stderr = _CopyStderr()
        decoder = _AutoGunzipDecoder()
        decode_err: SandboxStreamError | None = None

        async def _enqueue(data: bytes) -> None:
            if not data:
                return
            if not await _put_queue_item(recv_q, data, stop_event=extract_failed):
                raise _CopyAborted()
            if extract_failed.is_set():
                raise _CopyAborted()

        async def on_stdout(chunk: bytes) -> None:
            nonlocal decode_err
            if extract_failed.is_set():
                raise _CopyAborted()
            try:
                for decoded in decoder.iter_feed(chunk):
                    await _enqueue(decoded)
            except zlib.error as exc:
                decode_err = SandboxStreamError(
                    "internal",
                    f"cp_from {remote_path} incomplete: corrupt gzip stream: {exc}",
                )
                raise _CopyAborted() from exc

        def on_stderr(chunk: bytes) -> None:
            if extract_failed.is_set():
                raise _CopyAborted()
            stderr.write(chunk)

        aborted = False
        completed = False
        transfer_cancelled = False
        result: ExecResult | None = None
        exec_err: SandboxStreamError | None = None
        download_script = _DOWNLOAD_SCRIPT_GZ if compress else _DOWNLOAD_SCRIPT
        try:
            result = await self.exec(
                ["sh", "-c", download_script, "cp", parent, base],
                on_stdout=on_stdout,
                on_stderr=on_stderr,
            )
            if not aborted and (result is None or result.exit_code == 0):
                try:
                    for tail in decoder.iter_finish():
                        if extract_failed.is_set():
                            break
                        if not await _put_queue_item(recv_q, tail, stop_event=extract_failed):
                            break
                except zlib.error as exc:
                    decode_err = SandboxStreamError(
                        "internal",
                        f"cp_from {remote_path} incomplete: {exc}",
                    )
                else:
                    if not extract_failed.is_set():
                        completed = True
        except _CopyAborted:
            aborted = True
        except SandboxStreamError as exc:
            exec_err = exc
        except asyncio.CancelledError:
            transfer_cancelled = True
            raise
        finally:

            def _abort_queue() -> None:
                # Signal cancellation before draining so the extractor stops before
                # os.utime or any buffered next member / pending symlink.
                cancel_extract.set()
                while True:
                    try:
                        recv_q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    recv_q.put_nowait(_StreamEnded())
                except queue.Full:
                    with contextlib.suppress(queue.Empty):
                        recv_q.get_nowait()
                    with contextlib.suppress(queue.Full):
                        recv_q.put_nowait(_StreamEnded())

            cancel_exc: asyncio.CancelledError | None = None
            put_exc: BaseException | None = None
            wait_cancel: asyncio.CancelledError | None = None
            try:
                if completed and not transfer_cancelled:
                    try:
                        await _put_queue_item(recv_q, None)
                    except asyncio.CancelledError as exc:
                        cancel_exc = exc
                        _abort_queue()
                    except BaseException as exc:
                        put_exc = exc
                        _abort_queue()
                else:
                    _abort_queue()

                wait_cancel = await _wait_for_extractor(extractor, _abort_queue)
                if wait_cancel is not None and cancel_exc is None:
                    cancel_exc = wait_cancel
                if transfer_cancelled or cancel_exc is not None or put_exc is not None:
                    extract_err.clear()  # not raised below, and its traceback holds this list
                if put_exc is not None:
                    raise put_exc
                if cancel_exc is not None and not transfer_cancelled:
                    raise cancel_exc
            finally:
                cancel_exc = None
                wait_cancel = None
                put_exc = None

        stderr.flush()

        def incomplete_msg(reason: str) -> str:
            if last_member:
                return f"the copy is incomplete: {reason}; it stopped at {last_member}, which may be partial"
            return f"nothing was copied: {reason}"

        try:
            if aborted and extract_err:
                raise extract_err[0]
            if aborted and decode_err is not None:
                raise decode_err
            if exec_err is not None:
                if extract_err:
                    raise extract_err[0]
                if decoder.wire_bytes == 0 and not stderr.any and not last_member:
                    raise exec_err
                raise _incomplete_error(exec_err, incomplete_msg(_err_reason(exec_err))) from exec_err
            if not aborted and result is not None and result.exit_code != 0:
                code = result.exit_code
                if code < 0:
                    raise SandboxStreamError("internal", "the exec stream ended without an exit code")
                detail = stderr.text()
                suffix = f": {detail}" if detail else ""
                if _no_tar(code, decoder.wire_bytes > 0 or stderr.any):
                    raise SandboxStreamError("invalid_argument", _ERR_NO_TAR)
                if not last_member and "no such file" in detail.lower():
                    raise SandboxStreamError(
                        "not_found",
                        incomplete_msg(f"tar in the sandbox exited {code}{suffix}"),
                    )
                raise SandboxStreamError(
                    "invalid_argument",
                    incomplete_msg(f"tar in the sandbox exited {code}{suffix}"),
                )
            if not aborted and stderr.dropped:
                raise SandboxStreamError(
                    "internal",
                    f"cp_from {remote_path} incomplete: the platform dropped part of the stream",
                )
            if decode_err is not None:
                raise decode_err
            if extract_err:
                raise extract_err[0]
            if stderr.gnu:
                if stderr.totals is None:
                    raise SandboxStreamError(
                        "internal",
                        f"cp_from {remote_path} incomplete: tar in the sandbox did not report bytes written",
                    )
                if stderr.totals != decoder.tar_bytes:
                    raise SandboxStreamError(
                        "internal",
                        f"cp_from {remote_path} incomplete: tar in the sandbox wrote {stderr.totals} bytes "
                        f"and {decoder.tar_bytes} arrived",
                    )
        finally:
            # A stored error's traceback holds this frame. Drop it, so a failed copy's
            # buffers are freed without waiting for the garbage collector.
            extract_err.clear()
            exec_err = None
            decode_err = None

    def spawn(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> _AsyncProcessSpawnContext:
        """Spawn a detached live process over ``SessionService.Exec``.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        effective_workdir = _resolve_workdir(workdir, cwd)
        return _AsyncProcessSpawnContext(
            AsyncProcess.start(
                self._manager,
                self._sandbox,
                argv,
                replica=self._replica,
                env=env,
                workdir=effective_workdir,
                timeout_seconds=timeout_seconds,
                timeout=timeout,
                secret_names=secret_names,
                secrets=secrets,
            )
        )

    async def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
    ) -> AsyncIterator[LogChunk]:
        """Stream sandbox container logs over ``SessionService.Logs``."""
        _, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        req_kwargs: dict[str, Any] = {"follow": bool(follow)}
        if since is not None:
            req_kwargs["since"] = (
                since.replace(tzinfo=timezone.utc) if since.tzinfo is None else since.astimezone(timezone.utc)
            )
        req = session_pb2.LogsRequest(**req_kwargs)

        stale_token: str | None = None
        for attempt in range(2):
            channel, creds = await self._manager.get_session(
                self._sandbox,
                self._replica,
                force_refresh=(attempt > 0),
                stale_token=stale_token,
                scopes=_LOGS_SESSION_SCOPES,
            )
            stub = session_pb2_grpc.SessionServiceStub(channel)
            call = stub.Logs(req, metadata=(("authorization", f"Bearer {creds.token}"),))
            yielded_any = False
            try:
                while True:
                    chunk_pb = await call.read()
                    if chunk_pb == grpc_aio.EOF:
                        return
                    yielded_any = True
                    yield _log_chunk_from_pb(chunk_pb)
            except asyncio.CancelledError:
                call.cancel()
                raise
            except GeneratorExit:
                call.cancel()
                return
            except grpc_aio.AioRpcError as exc:
                if _is_auth_error(exc):
                    self._manager.invalidate(
                        self._sandbox,
                        self._replica,
                        token=creds.token,
                        scopes=_LOGS_SESSION_SCOPES,
                    )
                    if attempt == 0 and not yielded_any:
                        stale_token = creds.token
                        continue
                raise _from_rpc(exc) from None
            finally:
                with contextlib.suppress(Exception):
                    call.cancel()

    def port_forward(
        self,
        remote_port: int,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 0,
    ) -> AsyncPortForward:
        """Return an ``AsyncPortForward`` context manager forwarding ``remote_port``."""
        return AsyncPortForward(
            self._manager,
            self._sandbox,
            remote_port,
            replica=self._replica,
            local_host=local_host,
            local_port=local_port,
        )


__all__ = [
    "AsyncPortForward",
    "AsyncSandboxStream",
    "AsyncTTYSession",
    "CommandResult",
    "ExecResult",
    "LogChunk",
    "OutputCallback",
]
