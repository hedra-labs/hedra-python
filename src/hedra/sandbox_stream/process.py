"""Detached live ``SessionService.Exec`` process handle (``sb.spawn(...)``)."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import math
import time
from collections.abc import AsyncIterator, Coroutine, Generator, Mapping, Sequence
from types import TracebackType
from typing import Any, NoReturn

from ._grpc import require_grpc, require_proto
from .errors import (
    SandboxStreamError,
    _FirstRpcStatus,
    _from_rpc,
    _from_rpc_parts,
    _unmask_rpc_error,
    _unmask_status,
    _watch_first_status,
)
from .secret import Secret, _merge_exec_env_and_secrets
from .session import AsyncSandboxSessionManager, _is_auth_error

_STDIN_CHUNK = 32 << 10
# How long a failed stdin write waits for the read pump to take an exit frame the ended call
# already holds, before mapping the write's own (possibly masked) status.
_EXIT_FRAME_GRACE_SECONDS = 1.0


async def _await_exit_frame(pump_task: asyncio.Task[None], call: Any, exc: BaseException) -> None:
    """Give the read pump a moment to read the exit frame of a call that has ended.

    A stdin write fails as soon as the call ends, often before the pump has read the
    frames the broker sent ahead of the status, the exit frame among them.
    """
    if pump_task.done():
        return
    if not isinstance(exc, require_grpc()[1].AioRpcError):
        # An InvalidStateError on a call that is still running is a local stdin state error.
        done_fn = getattr(call, "done", None)
        if not callable(done_fn):
            return
        try:
            if not done_fn():
                return
        except Exception:
            return
    await asyncio.wait({pump_task}, timeout=_EXIT_FRAME_GRACE_SECONDS)


def _client_exec_deadline(timeout_s: float) -> float:
    """Compute client-side RPC timeout (requested timeout + grace for server exit frame)."""
    grace = max(2.0, timeout_s * 0.1)
    return timeout_s + grace


# ExecStart fields an older supervisor can refuse with `unsupported`, besides `timeout_seconds`.
_OTHER_NEWER_START_FIELDS = ("workdir", "secret_names")


def _timeout_refusal_is_certain(start_kwargs: Mapping[str, Any] | None) -> bool:
    """Whether an ``unsupported`` refusal of this start can only be about ``timeout_seconds``.

    When ``workdir`` or ``secret_names`` is also set, the refusal may be about
    them instead, so ``timeout_seconds`` is cached as unsupported only after a
    retry without it is accepted.
    """
    if start_kwargs is None or "timeout_seconds" not in start_kwargs:
        return False
    return not any(field in start_kwargs for field in _OTHER_NEWER_START_FIELDS)


def _mark_exec_timeout_unsupported(manager: Any, sandbox: str, replica: int) -> None:
    mark_fn = getattr(manager, "mark_exec_timeout_unsupported", None)
    if callable(mark_fn):
        mark_fn(sandbox, replica)


class AsyncProcessStream:
    """Async chunk iterator and reader for a spawned process's ``stdout`` or ``stderr``."""

    def __init__(
        self,
        queue: asyncio.Queue[bytes | None],
        error_getter: Any,
    ) -> None:
        self._queue = queue
        self._error_getter = error_getter
        self._eof = False

    def __aiter__(self) -> AsyncProcessStream:
        return self

    async def __anext__(self) -> bytes:
        if self._eof:
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is None:
            self._eof = True
            err = self._error_getter()
            if err is not None:
                raise err
            raise StopAsyncIteration
        return item

    async def read(self) -> bytes:
        """Read all remaining bytes from this stream until EOF."""
        chunks: list[bytes] = []
        async for chunk in self:
            chunks.append(chunk)
        return b"".join(chunks)

    async def read_text(
        self,
        *,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> str:
        """Read and decode all remaining output as text."""
        raw = await self.read()
        return raw.decode(encoding, errors=errors)

    async def lines(
        self,
        *,
        encoding: str = "utf-8",
        errors: str = "replace",
        keepends: bool = False,
    ) -> AsyncIterator[str]:
        """Yield decoded text lines incrementally (safe across split multi-byte UTF-8 chunks)."""
        decoder = codecs.getincrementaldecoder(encoding)(errors)
        buf = ""
        async for chunk in self:
            buf += decoder.decode(chunk, final=False)
            while True:
                idx = buf.find("\n")
                if idx < 0:
                    break
                raw_line = buf[: idx + 1]
                buf = buf[idx + 1 :]
                if keepends:
                    yield raw_line
                else:
                    yield raw_line[:-2] if raw_line.endswith("\r\n") else raw_line[:-1]
        tail = decoder.decode(b"", final=True)
        if tail:
            buf += tail
        if buf:
            while True:
                idx = buf.find("\n")
                if idx < 0:
                    break
                raw_line = buf[: idx + 1]
                buf = buf[idx + 1 :]
                if keepends:
                    yield raw_line
                else:
                    yield raw_line[:-2] if raw_line.endswith("\r\n") else raw_line[:-1]
            if buf:
                yield buf if keepends else (buf[:-1] if buf.endswith("\r") else buf)


class AsyncProcess:
    """Live detached process handle backed by a ``SessionService.Exec`` gRPC stream.

    Supports ``async with await sb.spawn(...) as proc:`` (and
    ``async with sb.spawn(...) as proc:``), automatically killing the stream if
    the process is still running on context exit.
    """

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
    ) -> None:
        self._call = call
        # Set when a start without `timeout_seconds` is a retry after an `unsupported` refusal that
        # may have been about another field: the first frame confirms the refusal was the timeout.
        self._confirm_timeout_unsupported = confirm_timeout_unsupported
        self._first_status = first_status if first_status is not None else _watch_first_status(call)
        self._manager = manager
        self._sandbox = sandbox
        self._replica = replica
        self._token = token
        self._client_deadline: float | None = (
            (time.monotonic() + client_timeout) if client_timeout is not None else None
        )
        self._start_kwargs: dict[str, Any] | None = dict(start_kwargs) if start_kwargs is not None else None
        self._fallback_client_timeout: float | None = fallback_client_timeout
        self._stdout_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._stderr_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._stdin_closed = False
        self._stdin_written = False
        self._killed = False
        self._returncode: int | None = None
        self._timed_out = False
        self._received_any_frame = False
        self._error: SandboxStreamError | None = None
        self._done = asyncio.Event()
        self._stdout = AsyncProcessStream(self._stdout_q, lambda: self._error)
        self._stderr = AsyncProcessStream(self._stderr_q, lambda: self._error)
        self._pump_task: asyncio.Task[None] = asyncio.create_task(self._pump())

    @classmethod
    async def start(
        cls,
        manager: AsyncSandboxSessionManager,
        sandbox: str,
        argv: Sequence[str],
        *,
        replica: int = 0,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> AsyncProcess:
        """Open a ``SessionService.Exec`` stream and return a running ``AsyncProcess``."""
        if workdir is not None and cwd is not None:
            raise ValueError("specify either 'workdir' or 'cwd', not both")
        if timeout is not None and timeout_seconds is not None:
            raise ValueError("specify either 'timeout' or 'timeout_seconds', not both")
        effective_workdir = cwd if cwd is not None else workdir
        effective_timeout: int | None = None
        effective_timeout_float: float | None = None
        if timeout is not None:
            if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
                raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")
            effective_timeout_float = float(timeout)
            effective_timeout = 0 if timeout == 0 else max(1, int(math.ceil(float(timeout))))
        elif timeout_seconds is not None:
            if isinstance(timeout_seconds, bool) or timeout_seconds < 0:
                raise ValueError(f"timeout_seconds must be >= 0, got {timeout_seconds!r}")
            effective_timeout_float = float(timeout_seconds)
            effective_timeout = timeout_seconds

        merged_env, merged_secret_names = _merge_exec_env_and_secrets(env, secret_names, secrets)
        _, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        is_unsupported_fn = getattr(manager, "is_exec_timeout_unsupported", None)
        timeout_unsupported = bool(is_unsupported_fn(sandbox, replica)) if callable(is_unsupported_fn) else False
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
        confirm_timeout_unsupported = False
        while True:
            channel, creds = await manager.get_session(
                sandbox,
                replica,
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
                return cls(
                    call,
                    first_status=first_status,
                    manager=manager,
                    sandbox=sandbox,
                    replica=replica,
                    token=creds.token,
                    client_timeout=client_timeout,
                    start_kwargs=start_kwargs,
                    fallback_client_timeout=(
                        effective_timeout_float
                        if effective_timeout_float is not None and effective_timeout_float > 0
                        else None
                    ),
                    confirm_timeout_unsupported=confirm_timeout_unsupported,
                )
            except grpc_aio.AioRpcError as exc:
                exc = _unmask_rpc_error(exc, first_status)
                with contextlib.suppress(Exception):
                    call.cancel()
                if _is_auth_error(exc):
                    manager.invalidate(sandbox, replica, token=creds.token)
                    if not auth_retried:
                        stale_token = creds.token
                        auth_retried = True
                        continue
                    raise _from_rpc(exc) from None
                mapped = _from_rpc(exc)
                if mapped.code == "unsupported" and not dropped_server_timeout and "timeout_seconds" in start_kwargs:
                    if _timeout_refusal_is_certain(start_kwargs):
                        _mark_exec_timeout_unsupported(manager, sandbox, replica)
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

    async def _pump(self) -> None:
        grpc, grpc_aio = require_grpc()
        session_pb2, session_pb2_grpc = require_proto()
        received_exit_code = False
        dropped_server_timeout = False
        try:
            while True:
                try:
                    while True:
                        if self._client_deadline is not None:
                            remaining = self._client_deadline - time.monotonic()
                            if remaining <= 0:
                                self._timed_out = True
                                self._returncode = 124
                                with contextlib.suppress(Exception):
                                    self._call.cancel()
                                return
                            try:
                                frame = await asyncio.wait_for(self._call.read(), timeout=remaining)
                            except asyncio.TimeoutError:
                                self._timed_out = True
                                self._returncode = 124
                                with contextlib.suppress(Exception):
                                    self._call.cancel()
                                return
                        else:
                            frame = await self._call.read()
                        if frame == grpc_aio.EOF:
                            return
                        self._received_any_frame = True
                        if self._confirm_timeout_unsupported:
                            self._confirm_timeout_unsupported = False
                            _mark_exec_timeout_unsupported(self._manager, self._sandbox, self._replica)
                        which = frame.WhichOneof("frame")
                        if which == "data":
                            chunk = bytes(frame.data.chunk)
                            if not chunk:
                                continue
                            if frame.data.stream == session_pb2.STREAM_STDERR:
                                await self._stderr_q.put(chunk)
                            else:
                                await self._stdout_q.put(chunk)
                        elif which == "exit_code":
                            self._returncode = int(frame.exit_code)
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
                        self._returncode = 124
                        return
                    mapped = _from_rpc(exc)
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
                        if not self._stdin_written and not self._killed:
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
                            reconnect_error = await self._reconnect_without_timeout(
                                retry_kwargs, fallback_timeout, session_pb2, session_pb2_grpc
                            )
                            if reconnect_error is not None:
                                if not self._killed:
                                    self._error = reconnect_error
                                return
                            if self._killed:
                                return
                            continue
                    if not self._killed:
                        self._error = mapped
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if self._returncode is None and (self._killed or self._error is None):
                self._returncode = -9 if self._killed else -1
            await self._stdout_q.put(None)
            await self._stderr_q.put(None)
            self._done.set()

    async def _reconnect_without_timeout(
        self,
        retry_kwargs: dict[str, Any],
        fallback_timeout: float | None,
        session_pb2: Any,
        session_pb2_grpc: Any,
    ) -> SandboxStreamError | None:
        """Open a new Exec stream for the `unsupported` fallback; return its failure instead of raising."""
        _, grpc_aio = require_grpc()
        assert self._manager is not None
        new_call: Any = None
        new_first_status: _FirstRpcStatus | None = None
        try:
            channel, creds = await self._manager.get_session(self._sandbox, self._replica)
            if self._killed:
                return None
            stub = session_pb2_grpc.SessionServiceStub(channel)
            call_kwargs: dict[str, Any] = {"metadata": (("authorization", f"Bearer {creds.token}"),)}
            if fallback_timeout is not None and fallback_timeout > 0:
                call_kwargs["timeout"] = fallback_timeout
            new_call = stub.Exec(**call_kwargs)
            new_first_status = _watch_first_status(new_call)
            async with self._write_lock:
                with contextlib.suppress(Exception):
                    self._call.cancel()
                self._call = new_call
                self._first_status = new_first_status
                self._token = creds.token
                if self._killed:
                    with contextlib.suppress(Exception):
                        new_call.cancel()
                    return None
                await new_call.write(session_pb2.ExecClientFrame(start=session_pb2.ExecStart(**retry_kwargs)))
                if self._stdin_closed:
                    with contextlib.suppress(grpc_aio.AioRpcError, asyncio.InvalidStateError):
                        await new_call.write(session_pb2.ExecClientFrame(stdin_eof=True))
                        await new_call.done_writing()
        except SandboxStreamError as exc:
            return exc
        except grpc_aio.AioRpcError as exc:
            return _from_rpc(_unmask_rpc_error(exc, new_first_status))
        except Exception as exc:  # e.g. a custom session minter raising its own error type
            return SandboxStreamError("internal", f"reconnecting without timeout_seconds failed: {exc!r}")
        return None

    @property
    def stdout(self) -> AsyncProcessStream:
        return self._stdout

    @property
    def stderr(self) -> AsyncProcessStream:
        return self._stderr

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def timed_out(self) -> bool:
        return self._timed_out

    def poll(self) -> int | None:
        """Return the process exit code if finished, else ``None``."""
        return self._returncode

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
        if self._returncode is None:
            await _await_exit_frame(self._pump_task, self._call, exc)
        if self._returncode is not None and not self._timed_out:
            # The pump already has the exit frame: whatever status the failed write left on the call
            # (grpc.aio's "Internal error from Core" included), the process has simply exited.
            raise SandboxStreamError("failed_precondition", "the process has already exited") from None
        if isinstance(exc, grpc_aio.AioRpcError):
            rpc_exc = _unmask_rpc_error(exc, self._first_status)
            if rpc_exc.code() == grpc.StatusCode.OK:
                raise SandboxStreamError("failed_precondition", "the process has already exited") from None
            if not self._received_any_frame and _is_auth_error(rpc_exc) and self._manager is not None:
                self._manager.invalidate(self._sandbox, self._replica, token=self._token)
            if self._timed_out and rpc_exc.code() == grpc.StatusCode.CANCELLED:
                raise SandboxStreamError("timeout", "the command timed out") from None
            if self._client_deadline is not None and rpc_exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                self._timed_out = True
                self._returncode = 124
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
                    self._returncode = 124
                if self._timed_out and code in (grpc.StatusCode.CANCELLED, grpc.StatusCode.DEADLINE_EXCEEDED):
                    raise SandboxStreamError("timeout", "the sandbox did not answer within the deadline") from None
                raise self._note_start_refusal(_from_rpc_parts(code, details, trailing)) from None
            if self._timed_out or (self._client_deadline is not None and time.monotonic() >= self._client_deadline):
                self._timed_out = True
                if self._returncode is None:
                    self._returncode = 124
                raise SandboxStreamError("timeout", "the sandbox did not answer within the deadline") from None
            raise SandboxStreamError("failed_precondition", "the process has already exited") from None
        raise exc

    async def write_stdin(self, data: bytes) -> None:
        """Write raw bytes to the process's stdin."""
        if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"stdin data must be bytes, not {type(data).__name__}")
        raw = bytes(data)
        if not raw:
            return
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        async with self._write_lock:
            if self._stdin_closed:
                raise BrokenPipeError("process stdin is already closed")
            if self._returncode is not None and not self._timed_out:
                # The exit frame is in, but the call may still accept a write until its status lands.
                raise SandboxStreamError("failed_precondition", "the process has already exited")
            self._stdin_written = True
            try:
                for offset in range(0, len(raw), _STDIN_CHUNK):
                    await self._call.write(session_pb2.ExecClientFrame(stdin=raw[offset : offset + _STDIN_CHUNK]))
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError) as exc:
                await self._handle_write_error(exc)

    async def close_stdin(self) -> None:
        """Close the process's stdin (sending ``stdin_eof``)."""
        _, grpc_aio = require_grpc()
        session_pb2, _ = require_proto()
        async with self._write_lock:
            if self._stdin_closed:
                return
            self._stdin_closed = True
            try:
                await self._call.write(session_pb2.ExecClientFrame(stdin_eof=True))
                await self._call.done_writing()
            except (grpc_aio.AioRpcError, asyncio.InvalidStateError):
                return

    async def wait(self, timeout: float | None = None) -> int:
        """Wait for the process to exit and return its exit code."""
        if timeout is not None:
            try:
                await asyncio.wait_for(self._done.wait(), timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(f"process did not exit within {timeout}s") from exc
        else:
            await self._done.wait()
        if self._error is not None and not self._killed:
            raise self._error
        return int(self._returncode if self._returncode is not None else -1)

    async def kill(self) -> None:
        """Cancel the underlying gRPC exec stream and clean up background pump tasks."""
        self._killed = True
        self._stdin_closed = True
        with contextlib.suppress(Exception):
            self._call.cancel()
        if not self._pump_task.done():
            self._pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._pump_task
        if self._returncode is None:
            self._returncode = -9
        if not self._done.is_set():
            await self._stdout_q.put(None)
            await self._stderr_q.put(None)
            self._done.set()

    async def __aenter__(self) -> AsyncProcess:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._returncode is None:
            await self.kill()


class _AsyncProcessSpawnContext:
    """Awaitable and async context manager returned by ``stream.spawn(...)`` / ``sb.spawn(...)``."""

    def __init__(self, coro: Coroutine[Any, Any, AsyncProcess]) -> None:
        self._coro = coro
        self._proc: AsyncProcess | None = None

    def __await__(self) -> Generator[Any, None, AsyncProcess]:
        return self._coro.__await__()

    async def __aenter__(self) -> AsyncProcess:
        self._proc = await self._coro
        return await self._proc.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._proc is not None:
            await self._proc.__aexit__(exc_type, exc_val, exc_tb)


__all__ = [
    "AsyncProcess",
    "AsyncProcessStream",
    "_AsyncProcessSpawnContext",
]
