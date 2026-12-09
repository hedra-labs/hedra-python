"""Synchronous Modal-style ``SyncSandbox``, ``SyncProcess``, ``SyncSandboxFilesystem``, and ``SyncPortForward`` wrappers."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import threading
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


class _SyncLoopRunner:
    """Dedicated daemon event-loop thread bridging synchronous calls to ``AsyncSandbox``."""

    def __init__(self, on_close: Callable[[], Coroutine[Any, Any, None]] | None = None) -> None:
        self._lock = threading.Lock()
        self._pid: int = os.getpid()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closed = False
        self._on_close = on_close

        weak_self = weakref.ref(self)

        def _atexit_close() -> None:
            inst = weak_self()
            if inst is not None and inst._pid == os.getpid():
                with contextlib.suppress(Exception):
                    inst.close()

        atexit.register(_atexit_close)

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        current_pid = os.getpid()
        with self._lock:
            if self._pid != current_pid:
                raise RuntimeError(
                    "sandbox sync runner cannot be used across os.fork(); "
                    "create a new Hedra() client in the child process"
                )
            if self._closed:
                raise RuntimeError("sandbox sync runner has been closed")
            if self._loop is not None:
                return self._loop

            self._pid = current_pid
            loop = asyncio.new_event_loop()
            self._loop = loop
            self._ready.clear()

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

    def run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        """Execute ``coro`` on the background event loop and return its result."""
        try:
            loop = self._ensure_started()
        except BaseException:
            coro.close()
            raise
        if self._thread is not None and threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("cannot call synchronous sandbox method from inside its own event loop")

        finished = threading.Event()

        async def _tracked() -> _T:
            try:
                return await coro
            finally:
                finished.set()

        future = asyncio.run_coroutine_threadsafe(_tracked(), loop)
        try:
            return future.result()
        except KeyboardInterrupt:
            future.cancel()
            # Let the coroutine's own cleanup (e.g. create's shielded terminate)
            # finish while the httpx client is still open; a second Ctrl-C ends the wait.
            finished.wait(timeout=30.0)
            raise

    def close(self) -> None:
        """Run async cleanup, stop the background event loop, and join its thread."""
        if self._pid != os.getpid():
            self._closed = True
            self._loop = None
            self._thread = None
            self._on_close = None
            return
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            thread = self._thread
            on_close = self._on_close
            self._loop = None
            self._thread = None
            self._on_close = None

        if loop is None:
            return

        if on_close is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(on_close(), loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=10.0)

        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with contextlib.suppress(Exception):
            loop.close()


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
        """Create a sandbox (building ``Image`` first if needed) and optionally wait until active."""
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
        """Resume a paused sandbox in place or recreate one from a filesystem snapshot."""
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
        """Run a command inside the sandbox synchronously and return a ``CommandResult``."""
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
        """Open a synchronous interactive PTY session (context manager)."""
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
        """Spawn a detached live process inside the sandbox."""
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
        """Return a ``SyncPortForward`` context manager for ``remote_port``."""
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


_default_sync_client: Hedra | None = None
_default_sync_client_pid: int | None = None
_default_sync_client_lock = threading.Lock()


def _resolve_sync_client(client: Hedra | None) -> Hedra:
    """Reuse one process-wide default ``Hedra()`` (reset across ``os.fork()``)
    so each no-client call does not start its own loop thread and HTTP pool.
    """
    global _default_sync_client, _default_sync_client_pid
    if client is not None:
        return client
    current_pid = os.getpid()
    with _default_sync_client_lock:
        if _default_sync_client is None or _default_sync_client_pid != current_pid:
            from ..client import Hedra

            _default_sync_client = Hedra()
            _default_sync_client_pid = current_pid
        return _default_sync_client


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
