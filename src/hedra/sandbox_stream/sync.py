"""Synchronous Modal-style ``SyncSandbox``, ``SyncProcess``, ``SyncSandboxFilesystem``, and ``SyncPortForward`` wrappers."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import inspect
import os
import threading
import warnings
import weakref
from collections.abc import (
    AsyncIterator,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from datetime import datetime, timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from . import sandbox as _sandbox_mod
from .errors import SandboxStreamError
from .filesystem import AsyncSandboxFile, AsyncSandboxFilesystem, FileInfo, FileWatchEvent
from .image import Image
from .process import AsyncProcess, AsyncProcessStream
from .sandbox import (
    _DEFAULT_SANDBOX_IMAGE,
    _UNSET,
    AsyncSandbox,
    SandboxConnectToken,
    SandboxEvent,
    SandboxSnapshot,
    SandboxTunnel,
)
from .secret import Secret
from .stream import AsyncPortForward, AsyncTTYSession, CommandResult
from .volume import Volume

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_List = list

_T = TypeVar("_T")
_STOP_SENTINEL = object()
_SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS: float | None = None
_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS: float | None = None
_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE: int = 8


def _effective_interrupt_cleanup_wait_seconds() -> float:
    if _SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS is not None:
        return _SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS
    return float(_sandbox_mod._POST_RECOVERY_BUDGET_SECONDS) + 15.0


def _effective_close_drain_timeout_seconds() -> float:
    if _SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS is not None:
        return _SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS
    return max(30.0, float(_sandbox_mod._POST_RECOVERY_BUDGET_SECONDS) + 15.0)


def _user_stacklevel() -> int:
    """Find the stacklevel of the first caller frame outside the ``hedra`` package."""
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    frame = inspect.currentframe()
    level = 1
    try:
        while frame is not None:
            filename = os.path.abspath(frame.f_code.co_filename)
            if not filename.startswith(pkg_root + os.sep):
                return max(1, level - 1)
            frame = frame.f_back
            level += 1
        return 2
    finally:
        del frame


def _attach_create_meta(
    target_exc: BaseException,
    create_meta: Mapping[str, Any],
    inner_exc_holder: Sequence[BaseException],
) -> dict[str, Any]:
    """Copy create metadata and notes from the cancelled coroutine onto ``target_exc``."""
    merged: dict[str, Any] = dict(create_meta)
    if inner_exc_holder:
        inner = inner_exc_holder[0]
        for attr in ("idempotency_key", "sandbox_id", "cleanup_error"):
            val = getattr(inner, attr, None)
            if val is None and isinstance(inner, SandboxStreamError):
                val = inner.details.get(attr)
            if val is not None:
                merged[attr] = val
        inner_notes = getattr(inner, "__notes__", None)
        if inner_notes and hasattr(target_exc, "add_note"):
            for note in inner_notes:
                target_exc.add_note(note)
    for attr in ("idempotency_key", "sandbox_id", "cleanup_error"):
        if attr in merged and merged[attr] is not None:
            with contextlib.suppress(Exception):
                setattr(target_exc, attr, merged[attr])
    if not getattr(target_exc, "__notes__", None) and hasattr(target_exc, "add_note"):
        parts = [
            f"{attr}={merged[attr]}"
            for attr in ("idempotency_key", "sandbox_id", "cleanup_error")
            if merged.get(attr) is not None
        ]
        if parts:
            target_exc.add_note(" ".join(parts))
    return merged


class _SyncLoopRunner:
    """Dedicated daemon event-loop thread bridging synchronous calls to ``AsyncSandbox``."""

    def __init__(
        self,
        on_close: Callable[[], Coroutine[Any, Any, None]] | None = None,
        post_close: Callable[[], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._pid: int = os.getpid()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closed = False
        self._on_close = on_close
        self._post_close = post_close
        self._in_flight: int = 0
        self._close_when_idle: bool = False
        self._pending_futures: set[Any] = set()

        weak_self = weakref.ref(self)

        def _atexit_close() -> None:
            inst = weak_self()
            if inst is not None and inst._pid == os.getpid():
                with contextlib.suppress(Exception):
                    inst.close()

        atexit.register(_atexit_close)

    def _ensure_started(self, *, acquire_in_flight: bool = False) -> asyncio.AbstractEventLoop:
        current_pid = os.getpid()
        with self._lock:
            if self._pid != current_pid:
                raise RuntimeError(
                    "sandbox sync runner cannot be used across os.fork(); "
                    "gRPC is not fork-safe — use multiprocessing 'spawn' or 'forkserver' start method "
                    "(or create a new Hedra() client in the child process if gRPC was not used before fork)"
                )
            if self._closed:
                raise RuntimeError("sandbox sync runner has been closed")
            if self._loop is not None:
                if acquire_in_flight:
                    self._in_flight += 1
                return self._loop

            self._pid = current_pid
            loop = asyncio.new_event_loop()
            self._loop = loop
            self._ready.clear()
            if acquire_in_flight:
                self._in_flight += 1

            def _thread_main() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(self._ready.set)
                loop.run_forever()

            thread = threading.Thread(
                target=_thread_main,
                name="hedra-sandbox-sync",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        self._ready.wait()
        return loop

    def close_when_idle(self) -> None:
        """Close this runner immediately if idle, or once all in-flight ``run()`` calls finish."""
        should_close_now = False
        with self._lock:
            self._close_when_idle = True
            if self._in_flight == 0 and not self._closed:
                should_close_now = True
        if should_close_now:
            self.close()

    def run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        """Execute ``coro`` on the background event loop and return its result."""
        try:
            loop = self._ensure_started(acquire_in_flight=True)
        except BaseException:
            coro.close()
            raise

        future: Any = None
        try:
            if self._thread is not None and threading.current_thread() is self._thread:
                coro.close()
                raise RuntimeError("cannot call synchronous sandbox method from inside its own event loop")

            finished = threading.Event()
            create_meta: dict[str, Any] = {}
            inner_exc_holder: list[BaseException] = []

            async def _tracked() -> _T:
                task = asyncio.current_task()
                if task is not None:
                    setattr(task, "_hedra_create_meta", create_meta)
                try:
                    return await coro
                except BaseException as inner_exc:
                    inner_exc_holder.append(inner_exc)
                    raise
                finally:
                    finished.set()

            future = asyncio.run_coroutine_threadsafe(_tracked(), loop)
            with self._lock:
                self._pending_futures.add(future)
            try:
                return future.result()
            except KeyboardInterrupt as kb_exc:
                future.cancel()
                # Let the coroutine's own cleanup (e.g. create's shielded recovery/terminate)
                # finish while the httpx client is still open; a second Ctrl-C ends the wait
                # while still copying create metadata onto the interrupting exception.
                wait_budget = _effective_interrupt_cleanup_wait_seconds()
                try:
                    completed = finished.wait(timeout=wait_budget)
                except KeyboardInterrupt as kb2:
                    _attach_create_meta(kb2, create_meta, inner_exc_holder)
                    raise
                merged = _attach_create_meta(kb_exc, create_meta, inner_exc_holder)
                if not completed:
                    warn_parts: list[str] = []
                    if merged.get("idempotency_key"):
                        warn_parts.append(f"idempotency_key={merged['idempotency_key']}")
                    if merged.get("sandbox_id"):
                        warn_parts.append(f"sandbox_id={merged['sandbox_id']}")
                    suffix = f" ({', '.join(warn_parts)})" if warn_parts else ""
                    warnings.warn(
                        f"sandbox cleanup did not finish within {wait_budget:.1f}s after KeyboardInterrupt{suffix}",
                        RuntimeWarning,
                        stacklevel=_user_stacklevel(),
                    )
                raise
        finally:
            should_close_now = False
            with self._lock:
                if future is not None:
                    self._pending_futures.discard(future)
                self._in_flight = max(0, self._in_flight - 1)
                if self._in_flight == 0 and self._close_when_idle and not self._closed:
                    should_close_now = True
            if should_close_now:
                self.close()

    def close(self) -> None:
        """Await tracked recoveries, cancel remaining tasks, run async cleanup, and stop the loop."""
        if self._pid != os.getpid():
            post_close = self._post_close
            self._closed = True
            self._loop = None
            self._thread = None
            self._on_close = None
            self._post_close = None
            if post_close is not None:
                with contextlib.suppress(Exception):
                    post_close()
            return
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            thread = self._thread
            on_close = self._on_close
            post_close = self._post_close
            self._loop = None
            self._thread = None
            self._on_close = None
            self._post_close = None

        if loop is None:
            if post_close is not None:
                with contextlib.suppress(Exception):
                    post_close()
            return

        if loop.is_running():
            drain_timeout = _effective_close_drain_timeout_seconds()

            async def _drain_and_close() -> None:
                me = asyncio.current_task()
                # Phase 1: await tracked create recoveries WITHOUT cancelling them so
                # in-flight recovery /stop calls finish cleanly and callers receive the
                # true sandbox_id without spurious cancellation errors.
                recovery_tasks = [
                    t
                    for t in asyncio.all_tasks()
                    if t is not me and not t.done() and getattr(t, "_hedra_create_recovery", False)
                ]
                if recovery_tasks:
                    await asyncio.shield(asyncio.wait(recovery_tasks))
                # Phase 2: cancel all remaining non-recovery tasks and await them.
                other_pending = [
                    t
                    for t in asyncio.all_tasks()
                    if t is not me and not t.done() and not getattr(t, "_hedra_create_recovery", False)
                ]
                for task in other_pending:
                    task.cancel()
                if other_pending:
                    await asyncio.gather(*other_pending, return_exceptions=True)
                # Phase 3: run async cleanup (which also awaits any recoveries spawned during Phase 2).
                if on_close is not None:
                    await on_close()

            fut = asyncio.run_coroutine_threadsafe(_drain_and_close(), loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=drain_timeout)

        # Unblock any caller still waiting on future.result() (e.g. if drain timed out)
        # before stopping the event loop so blocked threads never hang forever.
        with self._lock:
            lingering = list(self._pending_futures)
        for pf in lingering:
            done_fn = getattr(pf, "done", None)
            set_exc_fn = getattr(pf, "set_exception", None)
            if callable(set_exc_fn) and (not callable(done_fn) or not done_fn()):
                with contextlib.suppress(Exception):
                    set_exc_fn(RuntimeError("sandbox sync runner closed while operation was still running"))

        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with contextlib.suppress(Exception):
            loop.close()
        if post_close is not None:
            with contextlib.suppress(Exception):
                post_close()


def _iter_next_or_sentinel(it: Any) -> Any:
    try:
        return next(it)
    except StopIteration:
        return _STOP_SENTINEL


async def _bridge_sync_stdin(chunks: Iterable[bytes]) -> AsyncIterator[bytes]:
    it = iter(chunks)
    while True:
        item = await asyncio.to_thread(_iter_next_or_sentinel, it)
        if item is _STOP_SENTINEL:
            return
        yield item


class SyncPortForward:
    """Synchronous context manager forwarding a local TCP port to a sandbox port."""

    def __init__(self, runner: _SyncLoopRunner, inner: AsyncPortForward) -> None:
        self._runner = runner
        self._inner = inner

    @property
    def remote_port(self) -> int:
        return self._inner.remote_port

    @property
    def local_host(self) -> str:
        return self._inner.local_host

    @property
    def local_port(self) -> int:
        return self._inner.local_port

    @property
    def address(self) -> tuple[str, int]:
        return self._inner.address

    def start(self) -> SyncPortForward:
        """Bind the local TCP listener and begin accepting forwarded connections."""
        self._runner.run(self._inner.start())
        return self

    def close(self) -> None:
        """Stop accepting new connections and close active forwarded streams."""
        self._runner.run(self._inner.aclose())

    def __enter__(self) -> SyncPortForward:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


class SyncSandboxFile:
    """Synchronous file-like wrapper around ``AsyncSandboxFile``."""

    def __init__(self, runner: _SyncLoopRunner, inner: AsyncSandboxFile) -> None:
        self._runner = runner
        self._inner = inner

    @property
    def path(self) -> str:
        return self._inner.path

    @property
    def mode(self) -> str:
        return self._inner.mode

    @property
    def closed(self) -> bool:
        return self._inner.closed

    def read(self, size: int = -1) -> str | bytes:
        return self._runner.run(self._inner.read(size))

    def write(self, data: str | bytes | bytearray | memoryview) -> int:
        return self._runner.run(self._inner.write(data))

    def flush(self) -> None:
        self._runner.run(self._inner.flush())

    def close(self) -> None:
        self._runner.run(self._inner.aclose())

    def __enter__(self) -> SyncSandboxFile:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


class SyncSandboxFilesystem:
    """Synchronous wrapper around ``AsyncSandboxFilesystem``."""

    def __init__(self, runner: _SyncLoopRunner, inner: AsyncSandboxFilesystem) -> None:
        self._runner = runner
        self._inner = inner

    def stat(self, path: str) -> FileInfo:
        return self._runner.run(self._inner.stat(path))

    def exists(self, path: str) -> bool:
        return self._runner.run(self._inner.exists(path))

    def list_files(
        self,
        path: str,
        *,
        recursive: bool = False,
        max_entries: int = 0,
    ) -> list[FileInfo]:
        return self._runner.run(self._inner.list_files(path, recursive=recursive, max_entries=max_entries))

    def read_bytes(self, path: str, *, offset: int = 0, length: int = 0) -> bytes:
        return self._runner.run(self._inner.read_bytes(path, offset=offset, length=length))

    def read_text(self, path: str, *, encoding: str = "utf-8") -> str:
        return self._runner.run(self._inner.read_text(path, encoding=encoding))

    def write_bytes(
        self,
        path: str,
        data: bytes | bytearray | memoryview,
        *,
        create_parents: bool = True,
        mode: int = 0,
        append: bool = False,
        atomic: bool = False,
    ) -> FileInfo:
        return self._runner.run(
            self._inner.write_bytes(
                path,
                data,
                create_parents=create_parents,
                mode=mode,
                append=append,
                atomic=atomic,
            )
        )

    def write_text(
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
        return self._runner.run(
            self._inner.write_text(
                path,
                text,
                encoding=encoding,
                create_parents=create_parents,
                mode=mode,
                append=append,
                atomic=atomic,
            )
        )

    def mkdir(self, path: str, *, create_parents: bool = True, mode: int = 0) -> FileInfo:
        return self._runner.run(self._inner.mkdir(path, create_parents=create_parents, mode=mode))

    def remove(self, path: str, *, recursive: bool = False) -> None:
        self._runner.run(self._inner.remove(path, recursive=recursive))

    def rename(self, old_path: str, new_path: str) -> FileInfo | None:
        """Rename/move ``old_path`` to ``new_path`` via ``Exec`` (``sh`` + ``mv``) + ``FsStat``.

        Requires the ``sandboxes:exec`` scope and ``sh`` in the sandbox image.
        """
        return self._runner.run(self._inner.rename(old_path, new_path))

    def watch(
        self,
        path: str,
        *,
        recursive: bool = False,
        filter: Sequence[str] | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
    ) -> Iterator[FileWatchEvent]:
        agen: Any = self._inner.watch(
            path,
            recursive=recursive,
            filter=filter,
            timeout_seconds=timeout_seconds,
            timeout=timeout,
        )
        try:
            while True:
                try:
                    yield self._runner.run(agen.__anext__())
                except StopAsyncIteration:
                    return
        finally:
            with contextlib.suppress(Exception):
                self._runner.run(agen.aclose())

    def open(
        self,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> SyncSandboxFile:
        inner_file = self._runner.run(
            self._inner.open(path, mode=mode, encoding=encoding, create_parents=create_parents)._coro
        )
        return SyncSandboxFile(self._runner, inner_file)


class SyncProcessStream:
    """Synchronous chunk iterator and reader for ``SyncProcess.stdout`` / ``stderr``."""

    def __init__(self, runner: _SyncLoopRunner, inner: AsyncProcessStream) -> None:
        self._runner = runner
        self._inner = inner

    def __iter__(self) -> SyncProcessStream:
        return self

    def __next__(self) -> bytes:
        try:
            return self._runner.run(self._inner.__anext__())
        except StopAsyncIteration:
            raise StopIteration from None

    def read(self) -> bytes:
        return self._runner.run(self._inner.read())

    def read_text(
        self,
        *,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> str:
        """Read and decode all remaining output as text."""
        return self._runner.run(self._inner.read_text(encoding=encoding, errors=errors))

    def lines(
        self,
        *,
        encoding: str = "utf-8",
        errors: str = "replace",
        keepends: bool = False,
    ) -> Iterator[str]:
        """Yield decoded text lines incrementally (safe across split multi-byte UTF-8 chunks)."""
        agen: Any = self._inner.lines(encoding=encoding, errors=errors, keepends=keepends)
        try:
            while True:
                try:
                    yield self._runner.run(agen.__anext__())
                except StopAsyncIteration:
                    return
        finally:
            with contextlib.suppress(Exception):
                self._runner.run(agen.aclose())


class SyncTTYSession:
    """Synchronous interactive PTY session wrapping ``AsyncTTYSession``."""

    def __init__(self, runner: _SyncLoopRunner, ctx: Any) -> None:
        self._runner = runner
        self._ctx = ctx
        self._inner: AsyncTTYSession | None = None
        self._output_agen: Any = None
        self._closed = False

    def _enter(self) -> SyncTTYSession:
        self._inner = self._runner.run(self._ctx.__aenter__())
        return self

    def _ensure_open(self) -> AsyncTTYSession:
        if self._inner is None:
            self._enter()
        assert self._inner is not None
        return self._inner

    @property
    def exit_code(self) -> int | None:
        return self._inner.exit_code if self._inner is not None else None

    @property
    def timed_out(self) -> bool:
        return self._inner.timed_out if self._inner is not None else False

    def write(self, data: bytes | str) -> None:
        """Send input bytes (or UTF-8 encoded str) to the PTY."""
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._runner.run(self._ensure_open().send_stdin(raw))

    def send_stdin(self, data: bytes) -> None:
        """Alias for ``write(bytes)`` matching ``AsyncTTYSession.send_stdin``."""
        self._runner.run(self._ensure_open().send_stdin(data))

    def send_eof(self) -> None:
        """Signal end-of-input on the PTY stream."""
        self._runner.run(self._ensure_open().send_eof())

    def resize(self, rows: int, cols: int) -> None:
        """Resize the remote PTY window."""
        self._runner.run(self._ensure_open().resize(rows, cols))

    def read(self) -> Iterator[bytes]:
        """Yield live output chunks from the PTY until the process exits."""
        inner = self._ensure_open()
        if self._output_agen is None:
            self._output_agen = inner.read_output()
        agen = self._output_agen
        while True:
            try:
                yield self._runner.run(agen.__anext__())
            except StopAsyncIteration:
                return

    def read_output(self) -> Iterator[bytes]:
        """Alias for ``read()`` matching ``AsyncTTYSession.read_output``."""
        return self.read()

    def wait(self) -> int:
        """Drain remaining PTY output until the command exits and return ``exit_code``."""
        for _ in self.read():
            pass
        code = self.exit_code
        return -1 if code is None else code

    def close(self) -> None:
        """Close and cancel the underlying PTY stream."""
        if self._closed:
            return
        self._closed = True
        if self._output_agen is not None:
            with contextlib.suppress(Exception):
                self._runner.run(self._output_agen.aclose())
            self._output_agen = None
        if self._inner is not None:
            with contextlib.suppress(Exception):
                self._runner.run(self._ctx.__aexit__(None, None, None))
            self._inner = None

    def __enter__(self) -> SyncTTYSession:
        return self._enter()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


class SyncProcess:
    """Synchronous wrapper around ``AsyncProcess``."""

    def __init__(self, runner: _SyncLoopRunner, inner: AsyncProcess) -> None:
        self._runner = runner
        self._inner = inner
        self._stdout = SyncProcessStream(runner, inner.stdout)
        self._stderr = SyncProcessStream(runner, inner.stderr)

    @property
    def stdout(self) -> SyncProcessStream:
        return self._stdout

    @property
    def stderr(self) -> SyncProcessStream:
        return self._stderr

    @property
    def returncode(self) -> int | None:
        return self._inner.returncode

    @property
    def timed_out(self) -> bool:
        return self._inner.timed_out

    def poll(self) -> int | None:
        return self._inner.poll()

    def write_stdin(self, data: bytes) -> None:
        self._runner.run(self._inner.write_stdin(data))

    def close_stdin(self) -> None:
        self._runner.run(self._inner.close_stdin())

    def wait(self, timeout: float | None = None) -> int:
        return self._runner.run(self._inner.wait(timeout=timeout))

    def kill(self) -> None:
        self._runner.run(self._inner.kill())

    def __enter__(self) -> SyncProcess:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self.returncode is None:
            self.kill()


class SyncSandbox:
    """Synchronous Modal-style handle for a Hedra sandbox lifecycle and streams.

    Works with the synchronous ``Hedra`` client:

        with client.create_sandbox(image=Image.debian_slim(), gpu="h100:1") as sb:
            res = sb.exec("python -c 'print(1 + 1)'")
    """

    def __init__(
        self,
        client: Hedra,
        runner: _SyncLoopRunner,
        inner: AsyncSandbox,
    ) -> None:
        self._client = client
        self._runner = runner
        self._inner = inner
        self._fs: SyncSandboxFilesystem | None = None

    # ------------------------------------------------------------ constructors

    @classmethod
    def create(
        cls,
        client: Hedra | None = None,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> SyncSandbox:
        """Create a sandbox (building ``Image`` first if needed) and optionally wait until active.

        If interrupted (e.g. ``KeyboardInterrupt``) while ``POST /sandboxes`` is in
        flight, waits up to ~95 s for idempotent recovery to discover and stop any
        created sandbox (a second ``KeyboardInterrupt`` exits the wait immediately
        with ``idempotency_key`` attached).
        """
        resolved_client = _resolve_sync_client(client)
        runner, async_client = _get_sync_bridge(resolved_client)
        inner = runner.run(
            AsyncSandbox._create(
                async_client,
                image=image,
                name=name,
                gpu=gpu,
                cpu=cpu,
                memory_gb=memory_gb,
                scratch_gb=scratch_gb,
                shm_gb=shm_gb,
                command=command,
                idle=idle,
                env=env,
                secrets=secrets,
                labels=labels,
                timeout=timeout,
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
                spot=spot,
                dind=dind,
                volumes=volumes,
                ports=ports,
                encrypted_ports=encrypted_ports,
                h2_ports=h2_ports,
                unencrypted_ports=unencrypted_ports,
                inbound_cidr_allowlist=inbound_cidr_allowlist,
                replicas=replicas,
                replica=replica,
                wait=wait,
                ready_timeout=ready_timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
                force_build=force_build,
                idempotency_key=idempotency_key,
            )
        )
        return cls(resolved_client, runner, inner)

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        client: Hedra,
        name: str,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        client: str,
        /,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        *,
        name: str,
        client: Hedra | None = None,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @classmethod
    def create_if_not_exists(
        cls,
        client: Hedra | str | None = None,
        name: str | None = None,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> SyncSandbox:
        """Idempotently fetch an existing non-terminal sandbox by ``name`` or create it."""
        resolved_client, resolved_name = _resolve_sync_client_and_id(
            client, name, method="create_if_not_exists", param_name="name"
        )
        runner, async_client = _get_sync_bridge(resolved_client)
        inner = runner.run(
            AsyncSandbox._create_if_not_exists(
                async_client,
                resolved_name,
                image=image,
                gpu=gpu,
                cpu=cpu,
                memory_gb=memory_gb,
                scratch_gb=scratch_gb,
                shm_gb=shm_gb,
                command=command,
                idle=idle,
                env=env,
                secrets=secrets,
                labels=labels,
                timeout=timeout,
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
                spot=spot,
                dind=dind,
                volumes=volumes,
                ports=ports,
                encrypted_ports=encrypted_ports,
                h2_ports=h2_ports,
                unencrypted_ports=unencrypted_ports,
                inbound_cidr_allowlist=inbound_cidr_allowlist,
                replicas=replicas,
                replica=replica,
                wait=wait,
                ready_timeout=ready_timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
                force_build=force_build,
                idempotency_key=idempotency_key,
            )
        )
        return cls(resolved_client, runner, inner)

    @overload
    @classmethod
    def resume(
        cls,
        client: Hedra,
        snapshot: SyncSandbox | SandboxSnapshot | str,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def resume(
        cls,
        client: SyncSandbox | SandboxSnapshot | str,
        /,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def resume(
        cls,
        *,
        snapshot: SyncSandbox | SandboxSnapshot | str,
        client: Hedra | None = None,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> SyncSandbox: ...

    @classmethod
    def resume(
        cls,
        client: Hedra | SyncSandbox | SandboxSnapshot | str | None = None,
        snapshot: SyncSandbox | SandboxSnapshot | str | None = None,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> SyncSandbox:
        """Resume a paused sandbox in place or recreate one from a filesystem snapshot.

        An in-place resume keeps the sandbox's own configuration; see
        ``AsyncSandbox.resume``.
        """
        if isinstance(client, (SyncSandbox, SandboxSnapshot, str)):
            if snapshot is not None:
                raise TypeError("resume() received duplicate 'snapshot' arguments")
            resolved_client = client._client if isinstance(client, SyncSandbox) else _resolve_sync_client(None)
            resolved_snap: AsyncSandbox | SandboxSnapshot | str = (
                client._inner if isinstance(client, SyncSandbox) else client
            )
        else:
            if snapshot is None:
                raise TypeError("resume() missing required argument: 'snapshot'")
            resolved_client = (
                snapshot._client
                if client is None and isinstance(snapshot, SyncSandbox)
                else _resolve_sync_client(client)
            )
            resolved_snap = snapshot._inner if isinstance(snapshot, SyncSandbox) else snapshot
        runner, async_client = _get_sync_bridge(resolved_client)
        inner = runner.run(
            AsyncSandbox._resume(
                async_client,
                resolved_snap,
                name=name,
                gpu=gpu,
                cpu=cpu,
                memory_gb=memory_gb,
                scratch_gb=scratch_gb,
                shm_gb=shm_gb,
                command=command,
                idle=idle,
                env=env,
                secrets=secrets,
                labels=labels,
                timeout=timeout,
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
                spot=spot,
                dind=dind,
                volumes=volumes,
                ports=ports,
                encrypted_ports=encrypted_ports,
                h2_ports=h2_ports,
                unencrypted_ports=unencrypted_ports,
                inbound_cidr_allowlist=inbound_cidr_allowlist,
                replicas=replicas,
                replica=replica,
                wait=wait,
                ready_timeout=ready_timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
                idempotency_key=idempotency_key,
            )
        )
        return cls(resolved_client, runner, inner)

    @overload
    @classmethod
    def from_id(
        cls,
        client: Hedra,
        sandbox_id: str,
        *,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def from_id(
        cls,
        client: str,
        /,
        *,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def from_id(
        cls,
        *,
        sandbox_id: str,
        client: Hedra | None = None,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @classmethod
    def from_id(
        cls,
        client: Hedra | str | None = None,
        sandbox_id: str | None = None,
        *,
        replica: int = 0,
    ) -> SyncSandbox:
        """Fetch an existing sandbox by id or name and return a ``SyncSandbox`` handle."""
        resolved_client, resolved_id = _resolve_sync_client_and_id(
            client, sandbox_id, method="from_id", param_name="sandbox_id"
        )
        runner, async_client = _get_sync_bridge(resolved_client)
        inner = runner.run(AsyncSandbox.from_id(async_client, resolved_id, replica=replica))
        return cls(resolved_client, runner, inner)

    @overload
    @classmethod
    def from_name(
        cls,
        client: Hedra,
        name: str,
        *,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def from_name(
        cls,
        client: str,
        /,
        *,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @overload
    @classmethod
    def from_name(
        cls,
        *,
        name: str,
        client: Hedra | None = None,
        replica: int = 0,
    ) -> SyncSandbox: ...

    @classmethod
    def from_name(
        cls,
        client: Hedra | str | None = None,
        name: str | None = None,
        *,
        replica: int = 0,
    ) -> SyncSandbox:
        """Fetch an existing sandbox by name (Modal-style alias for ``from_id``)."""
        resolved_client, resolved_name = _resolve_sync_client_and_id(
            client, name, method="from_name", param_name="name"
        )
        return cls.from_id(resolved_client, resolved_name, replica=replica)

    @classmethod
    def list(
        cls,
        client: Hedra | None = None,
        *,
        labels: Mapping[str, str] | None = None,
        name: str | None = None,
        all: bool = False,
        members: bool = False,
        replica: int = 0,
    ) -> list[SyncSandbox]:
        """List sandboxes visible to the client's API key (optionally filtered by ``labels``/``name``)."""
        resolved_client = _resolve_sync_client(client)
        runner, async_client = _get_sync_bridge(resolved_client)
        inners = runner.run(
            AsyncSandbox.list(
                async_client,
                labels=labels,
                name=name,
                all=all,
                members=members,
                replica=replica,
            )
        )
        return [cls(resolved_client, runner, inner) for inner in inners]

    @classmethod
    def list_snapshots(cls, client: Hedra | None = None) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        resolved_client = _resolve_sync_client(client)
        runner, async_client = _get_sync_bridge(resolved_client)
        return runner.run(AsyncSandbox.list_snapshots(async_client))

    @overload
    @classmethod
    def delete_snapshot(cls, client: Hedra, snapshot_id: str) -> None: ...

    @overload
    @classmethod
    def delete_snapshot(cls, client: str, /) -> None: ...

    @overload
    @classmethod
    def delete_snapshot(cls, *, snapshot_id: str, client: Hedra | None = None) -> None: ...

    @classmethod
    def delete_snapshot(
        cls,
        client: Hedra | str | None = None,
        snapshot_id: str | None = None,
    ) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        resolved_client, resolved_id = _resolve_sync_client_and_id(
            client, snapshot_id, method="delete_snapshot", param_name="snapshot_id"
        )
        runner, async_client = _get_sync_bridge(resolved_client)
        runner.run(AsyncSandbox.delete_snapshot(async_client, resolved_id))

    # ------------------------------------------------------------ properties

    @property
    def client(self) -> Hedra:
        return self._client

    @property
    def data(self) -> dict[str, Any]:
        return self._inner.data

    @property
    def id(self) -> str:
        return self._inner.id

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def status(self) -> str:
        return self._inner.status

    @property
    def url(self) -> str | None:
        return self._inner.url

    @property
    def internet_url(self) -> str | None:
        return self._inner.internet_url

    @property
    def gpu(self) -> str | None:
        return self._inner.gpu

    @property
    def replica(self) -> int:
        return self._inner.replica

    @property
    def labels(self) -> dict[str, str]:
        return self._inner.labels

    @property
    def volumes(self) -> _List[dict[str, str]]:
        """Attached volumes as ``[{"name": ..., "path": ...}, ...]``."""
        return self._inner.volumes

    @property
    def fs(self) -> SyncSandboxFilesystem:
        """Native gRPC ``Fs*`` filesystem client for this sandbox."""
        if self._fs is None:
            self._fs = SyncSandboxFilesystem(self._runner, self._inner.fs)
        return self._fs

    def with_replica(self, replica: int) -> SyncSandbox:
        """Return a new ``SyncSandbox`` handle bound to ``replica`` on the same sandbox."""
        return SyncSandbox(self._client, self._runner, self._inner.with_replica(replica))

    # ------------------------------------------------------------ lifecycle

    def refresh(self, *, wait_seconds: float | None = None) -> SyncSandbox:
        """Reload the sandbox state from ``GET /sandboxes/{id}``."""
        self._runner.run(self._inner.refresh(wait_seconds=wait_seconds))
        return self

    def poll(self) -> str | None:
        """Refresh sandbox state and return ``None`` while active/starting, or its
        terminal status once finished.
        """
        return self._runner.run(self._inner.poll())

    def wait_until_active(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> SyncSandbox:
        """Long-poll ``GET /sandboxes/{id}`` until the target replica instance is ``running``."""
        self._runner.run(
            self._inner.wait_until_active(
                timeout=timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
            )
        )
        return self

    def update(
        self,
        *,
        ttl_ends_at: datetime | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        labels: Mapping[str, str] = _UNSET,
    ) -> SyncSandbox:
        """Update mutable sandbox settings via ``PATCH /sandboxes/{id}``."""
        self._runner.run(
            self._inner.update(
                ttl_ends_at=ttl_ends_at,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
                labels=labels,
            )
        )
        return self

    def set_timeout(
        self,
        timeout: int | float | timedelta | datetime | None,
    ) -> SyncSandbox:
        """Update or clear the sandbox's lifetime via ``PATCH /sandboxes/{id}``."""
        self._runner.run(self._inner.set_timeout(timeout))
        return self

    def set_ttl(
        self,
        ttl_ends_at: int | float | timedelta | datetime | None,
    ) -> SyncSandbox:
        """Update or clear the sandbox's end time (delegates to ``set_timeout``)."""
        return self.set_timeout(ttl_ends_at)

    def set_idle_timeout(self, seconds: int | timedelta | None) -> SyncSandbox:
        """Update or clear ``stop_after_inactive_seconds`` via ``PATCH /sandboxes/{id}``."""
        self._runner.run(self._inner.set_idle_timeout(seconds))
        return self

    def set_labels(self, labels: Mapping[str, str]) -> SyncSandbox:
        """Replace sandbox labels via ``PATCH /sandboxes/{id}`` (pass ``{}`` to clear)."""
        self._runner.run(self._inner.set_labels(labels))
        return self

    def set_egress(
        self,
        *,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
    ) -> SyncSandbox:
        """Update egress rules at runtime via ``PATCH /sandboxes/{id}/egress``."""
        self._runner.run(
            self._inner.set_egress(
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
            )
        )
        return self

    def restart(
        self,
        *,
        replica: int | None = None,
        wait: bool = False,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> SyncSandbox:
        """Restart one replica's container in place via ``POST /sandboxes/{id}/restart``."""
        self._runner.run(
            self._inner.restart(
                replica=replica,
                wait=wait,
                ready_timeout=ready_timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
            )
        )
        return self

    def events(self, *, replica: int | None = None) -> _List[SandboxEvent]:
        """List lifecycle events for a sandbox replica via ``GET /sandboxes/{id}/events``."""
        return self._runner.run(self._inner.events(replica=replica))

    def pause(
        self,
        *,
        keep_memory: bool = True,
        exclude_paths: Sequence[str] | None = None,
        wait: bool = True,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
    ) -> SandboxSnapshot:
        """Pause the sandbox via native ``POST /sandboxes/{id}/pause`` when supported,
        falling back to ``snapshot_filesystem()`` + ``terminate()`` when unavailable.

        Only the handle ``create()`` returned records an explicit idle setting in
        the snapshot; see ``AsyncSandbox.pause``.
        """
        return self._runner.run(
            self._inner.pause(
                keep_memory=keep_memory,
                exclude_paths=exclude_paths,
                wait=wait,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        )

    def terminate(
        self,
        *,
        wait: bool = False,
        timeout: float = 60.0,
        poll_interval: float = 0.5,
    ) -> None:
        """Stop the sandbox via ``POST /sandboxes/{id}/stop`` (idempotent on 404)."""
        self._runner.run(self._inner.terminate(wait=wait, timeout=timeout, poll_interval=poll_interval))

    def stop(
        self,
        *,
        wait: bool = False,
        timeout: float = 60.0,
        poll_interval: float = 0.5,
    ) -> None:
        """Alias for ``terminate()``."""
        self.terminate(wait=wait, timeout=timeout, poll_interval=poll_interval)

    # ------------------------------------------------------------ tunnels & snapshots

    def tunnels(self, timeout: float | None = None) -> dict[int, SandboxTunnel]:
        """List active dynamic tunnels exposed on this sandbox, keyed by port."""
        return self._runner.run(self._inner.tunnels(timeout=timeout))

    def open_tunnel(
        self,
        port: int,
        *,
        protocol: str = "encrypted",
        auth_mode: str = "none",
        inbound_cidr_allowlist: Sequence[str] | None = None,
        custom_domain: str | None = None,
    ) -> SandboxTunnel:
        """Open a dynamic inbound tunnel via ``POST /sandboxes/{id}/tunnels``."""
        return self._runner.run(
            self._inner.open_tunnel(
                port,
                protocol=protocol,
                auth_mode=auth_mode,
                inbound_cidr_allowlist=inbound_cidr_allowlist,
                custom_domain=custom_domain,
            )
        )

    def close_tunnel(self, port: int) -> None:
        """Close an exposed tunnel via ``DELETE /sandboxes/{id}/tunnels/{port}``."""
        self._runner.run(self._inner.close_tunnel(port))

    def create_connect_token(
        self,
        port: int | None = None,
        *,
        user_metadata: str | Mapping[str, Any] | None = None,
        ttl_seconds: int | None = None,
    ) -> SandboxConnectToken:
        """Mint a connect token for an authenticated sandbox tunnel."""
        return self._runner.run(
            self._inner.create_connect_token(
                port,
                user_metadata=user_metadata,
                ttl_seconds=ttl_seconds,
            )
        )

    def snapshot_filesystem(
        self,
        *,
        exclude_paths: Sequence[str] | None = None,
        wait: bool = True,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
    ) -> SandboxSnapshot:
        """Capture a filesystem snapshot via ``POST /sandboxes/{id}/snapshots``."""
        return self._runner.run(
            self._inner.snapshot_filesystem(
                exclude_paths=exclude_paths,
                wait=wait,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        )

    # ------------------------------------------------------------ streaming

    def exec(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | bytes | Iterable[bytes] | None = None,
        on_stdout: Callable[[bytes], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> CommandResult:
        """Run a command inside the sandbox synchronously and return a ``CommandResult``.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker that includes hedra-compute#1485. A broker without it ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        async_stdin: Any = None
        if stdin is not None:
            if isinstance(stdin, str):
                async_stdin = stdin.encode("utf-8")
            elif isinstance(stdin, (bytes, bytearray, memoryview)):
                async_stdin = bytes(stdin)
            elif hasattr(stdin, "__iter__"):
                async_stdin = _bridge_sync_stdin(stdin)
            else:
                raise TypeError(f"stdin must be str, bytes, or an Iterable of bytes, not {type(stdin).__name__}")

        return self._runner.run(
            self._inner.exec(
                argv,
                env=env,
                stdin=async_stdin,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                workdir=workdir,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                timeout=timeout,
                secret_names=secret_names,
                secrets=secrets,
            )
        )

    def exec_tty(
        self,
        argv: str | Sequence[str],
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
    ) -> SyncTTYSession:
        """Open a synchronous interactive PTY session (context manager).

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker that includes hedra-compute#1485. A broker without it ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        ctx = self._inner.exec_tty(
            argv,
            env=env,
            rows=rows,
            cols=cols,
            workdir=workdir,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            timeout=timeout,
            secret_names=secret_names,
            secrets=secrets,
        )
        return SyncTTYSession(self._runner, ctx)

    def spawn(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> SyncProcess:
        """Spawn a detached live process inside the sandbox.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker that includes hedra-compute#1485. A broker without it ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        inner_proc = self._runner.run(
            self._inner.spawn(
                argv,
                env=env,
                workdir=workdir,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                timeout=timeout,
                secret_names=secret_names,
                secrets=secrets,
            )._coro
        )
        return SyncProcess(self._runner, inner_proc)

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: Literal[False] = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> Iterator[str]: ...

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: Literal[True],
        lines: Literal[False] = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> Iterator[bytes]: ...

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: bool = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> Iterator[str | bytes]: ...

    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: bool = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> Iterator[str | bytes]:
        """Stream sandbox container logs synchronously as decoded ``str`` (or ``bytes`` if ``raw=True``).

        When ``lines=True``, yields one line at a time (safe across split multi-byte UTF-8 chunks).
        Raises ``ValueError`` if both ``lines=True`` and ``raw=True`` are set.
        """
        if lines and raw:
            raise ValueError("cannot combine lines=True with raw=True")

        def _iter() -> Iterator[str | bytes]:
            agen: Any = self._inner.logs(
                follow=follow,
                since=since,
                raw=raw,
                lines=lines,
                keepends=keepends,
                encoding=encoding,
                errors=errors,
            )
            try:
                while True:
                    try:
                        yield self._runner.run(agen.__anext__())
                    except StopAsyncIteration:
                        return
            finally:
                with contextlib.suppress(Exception):
                    self._runner.run(agen.aclose())

        return _iter()

    def open(
        self,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> SyncSandboxFile:
        """Open a file inside the sandbox via native ``FsRead`` / ``FsWrite`` RPCs."""
        return self.fs.open(
            path,
            mode=mode,
            encoding=encoding,
            create_parents=create_parents,
        )

    def cp_to(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Copy a local file or directory into ``remote_path`` in the sandbox."""
        self._runner.run(
            self._inner.cp_to(
                local_path,
                remote_path,
                compress=compress,
                use_blob_transfer=use_blob_transfer,
                blob_threshold_bytes=blob_threshold_bytes,
            )
        )

    def cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Copy a remote file or directory from ``remote_path`` to ``local_path``."""
        self._runner.run(
            self._inner.cp_from(
                remote_path,
                local_path,
                compress=compress,
                use_blob_transfer=use_blob_transfer,
                blob_threshold_bytes=blob_threshold_bytes,
            )
        )

    def upload(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Alias for ``cp_to(...)``."""
        self.cp_to(
            local_path,
            remote_path,
            compress=compress,
            use_blob_transfer=use_blob_transfer,
            blob_threshold_bytes=blob_threshold_bytes,
        )

    def download(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Alias for ``cp_from(...)``."""
        self.cp_from(
            remote_path,
            local_path,
            compress=compress,
            use_blob_transfer=use_blob_transfer,
            blob_threshold_bytes=blob_threshold_bytes,
        )

    def port_forward(
        self,
        remote_port: int,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 0,
    ) -> SyncPortForward:
        """Return a ``SyncPortForward`` context manager for ``remote_port``.

        Note: traffic over ``port_forward`` does not count as sandbox activity
        for ``stop_after_inactive_seconds``; pass ``idle_timeout=None`` on
        create (or ``set_idle_timeout(None)``) for long-lived port-forwarded
        services.
        """
        inner_pf = self._inner.port_forward(
            remote_port,
            local_host=local_host,
            local_port=local_port,
        )
        return SyncPortForward(self._runner, inner_pf)

    # ------------------------------------------------------------ context manager

    def __enter__(self) -> SyncSandbox:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.terminate()

    def __repr__(self) -> str:
        return f"<SyncSandbox id={self.id!r} name={self.name!r} status={self.status!r}>"


_default_sync_clients: dict[tuple[int, str | None], Hedra] = {}
_default_sync_client_lock = threading.Lock()


def _close_evicted_default_sync_client(old_client: Hedra, *, same_pid: bool) -> None:
    """Close an evicted default sync client once its runner has no calls in flight."""
    setattr(old_client, "_is_shared_default_sync_client", False)

    def _close_sync_httpx() -> None:
        with contextlib.suppress(Exception):
            old_client._client_wrapper.httpx_client.httpx_client.close()

    with old_client._sandbox_sync_lock:
        runner = old_client._sandbox_sync_runner
        old_client._sandbox_sync_runner = None
        old_client._sandbox_async_client = None
        old_client._sandbox_owns_async_client = False

    if runner is not None:
        runner._post_close = _close_sync_httpx
        if same_pid:
            runner.close_when_idle()
        else:
            runner.close()
    else:
        _close_sync_httpx()


def _resolve_sync_client(client: Hedra | None) -> Hedra:
    """Reuse a bounded LRU of default ``Hedra()`` clients keyed by ``(pid, HEDRA_API_KEY)``.

    Evicts stale parent-PID entries after ``os.fork()`` and least-recently-used
    entries beyond ``_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE``, closing each evicted
    client once its runner has no operations in flight.
    """
    if client is not None:
        return client
    current_pid = os.getpid()
    api_key = os.environ.get("HEDRA_API_KEY")
    key = (current_pid, api_key)
    evicted: list[tuple[Hedra, bool]] = []
    with _default_sync_client_lock:
        existing = _default_sync_clients.pop(key, None)
        if existing is not None:
            _default_sync_clients[key] = existing
            return existing
        # Drop stale parent-PID entries after os.fork().
        for old_key in [k for k in _default_sync_clients if k[0] != current_pid]:
            old_client = _default_sync_clients.pop(old_key, None)
            if old_client is not None:
                evicted.append((old_client, False))
        from ..client import Hedra

        created = Hedra(api_key=api_key)
        setattr(created, "_is_shared_default_sync_client", True)
        _default_sync_clients[key] = created
        maxsize = max(1, _DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE)
        while len(_default_sync_clients) > maxsize:
            oldest_key = next(iter(_default_sync_clients))
            if oldest_key == key:
                break
            old_client = _default_sync_clients.pop(oldest_key)
            evicted.append((old_client, oldest_key[0] == current_pid))
    for old_client, same_pid in evicted:
        _close_evicted_default_sync_client(old_client, same_pid=same_pid)
    return created


def _resolve_sync_client_and_id(
    client_or_id: Hedra | str | None,
    resource_id: str | None,
    *,
    method: str,
    param_name: str,
) -> tuple[Hedra, str]:
    if isinstance(client_or_id, str):
        if resource_id is not None:
            raise TypeError(f"{method}() received duplicate {param_name!r} arguments")
        return _resolve_sync_client(None), client_or_id
    if resource_id is None:
        raise TypeError(f"{method}() missing required argument: {param_name!r}")
    return _resolve_sync_client(client_or_id), resource_id


def _get_sync_bridge(client: Hedra) -> tuple[_SyncLoopRunner, AsyncHedra]:
    return client._get_sandbox_sync_bridge()


# Primary top-level handle alias following repo convention (Hedra/Sandbox = sync,
# AsyncHedra/AsyncSandbox = async).
Sandbox = SyncSandbox

__all__ = [
    "Sandbox",
    "SyncPortForward",
    "SyncProcess",
    "SyncProcessStream",
    "SyncSandbox",
    "SyncSandboxFile",
    "SyncSandboxFilesystem",
    "SyncTTYSession",
    "_SyncLoopRunner",
]
