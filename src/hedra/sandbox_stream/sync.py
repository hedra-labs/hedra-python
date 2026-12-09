"""Synchronous Modal-style ``SyncSandbox`` and ``SyncPortForward`` wrappers for ``Hedra``."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import threading
import weakref
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Mapping, Sequence
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar

from .image import Image
from .sandbox import AsyncSandbox
from .stream import AsyncPortForward, ExecResult

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_T = TypeVar("_T")
_STOP_SENTINEL = object()


class _SyncLoopRunner:
    """Dedicated daemon event-loop thread bridging synchronous calls to ``AsyncSandbox``."""

    def __init__(self, on_close: Callable[[], Coroutine[Any, Any, None]] | None = None) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._closed = False
        self._on_close = on_close

        weak_self = weakref.ref(self)

        def _atexit_close() -> None:
            inst = weak_self()
            if inst is not None:
                with contextlib.suppress(Exception):
                    inst.close()

        atexit.register(_atexit_close)

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._closed:
                raise RuntimeError("sandbox sync runner has been closed")
            if self._loop is not None:
                return self._loop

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
        loop = self._ensure_started()
        if self._thread is not None and threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("cannot call synchronous sandbox method from inside its own event loop")

        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result()
        except KeyboardInterrupt:
            future.cancel()
            raise

    def close(self) -> None:
        """Run async cleanup, stop the background event loop, and join its thread."""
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

    # ------------------------------------------------------------ constructors

    @classmethod
    def create(
        cls,
        client: Hedra,
        *,
        image: str | Image,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str]] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = None,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        ports: Sequence[Mapping[str, Any]] | None = None,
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
        runner, async_client = _get_sync_bridge(client)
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
                timeout=timeout,
                idle_timeout=idle_timeout,
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
                spot=spot,
                ports=ports,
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
        return cls(client, runner, inner)

    @classmethod
    def from_id(
        cls,
        client: Hedra,
        sandbox_id: str,
        *,
        replica: int = 0,
    ) -> SyncSandbox:
        """Fetch an existing sandbox by id or name and return a ``SyncSandbox`` handle."""
        runner, async_client = _get_sync_bridge(client)
        inner = runner.run(AsyncSandbox.from_id(async_client, sandbox_id, replica=replica))
        return cls(client, runner, inner)

    @classmethod
    def list(cls, client: Hedra) -> list[SyncSandbox]:
        """List sandboxes visible to the client's API key."""
        runner, async_client = _get_sync_bridge(client)
        inners = runner.run(AsyncSandbox.list(async_client))
        return [cls(client, runner, inner) for inner in inners]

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

    # ------------------------------------------------------------ lifecycle

    def refresh(self) -> SyncSandbox:
        """Reload the sandbox state from ``GET /sandboxes/{id}``."""
        self._runner.run(self._inner.refresh())
        return self

    def wait_until_active(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> SyncSandbox:
        """Poll ``GET /sandboxes/{id}`` until the target replica instance is ``running``."""
        self._runner.run(
            self._inner.wait_until_active(
                timeout=timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
            )
        )
        return self

    def set_ttl(self, ttl_ends_at: datetime | None) -> SyncSandbox:
        """Update or clear the sandbox's end time via ``PATCH /sandboxes/{id}``."""
        self._runner.run(self._inner.set_ttl(ttl_ends_at))
        return self

    def terminate(self) -> None:
        """Stop the sandbox via ``POST /sandboxes/{id}/stop`` (idempotent on 404)."""
        self._runner.run(self._inner.terminate())

    def stop(self) -> None:
        """Alias for ``terminate()``."""
        self.terminate()

    # ------------------------------------------------------------ streaming

    def exec(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | Iterable[bytes] | None = None,
        on_stdout: Callable[[bytes], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
        workdir: str | None = None,
        timeout_seconds: int | None = None,
        secret_names: Sequence[str] | None = None,
    ) -> ExecResult:
        """Run a command inside the sandbox synchronously."""
        async_stdin: Any = None
        if stdin is not None:
            if isinstance(stdin, str):
                raise TypeError("stdin must be bytes or an Iterable of bytes, not str")
            if isinstance(stdin, (bytes, bytearray, memoryview)):
                async_stdin = bytes(stdin)
            else:
                async_stdin = _bridge_sync_stdin(stdin)

        return self._runner.run(
            self._inner.exec(
                argv,
                env=env,
                stdin=async_stdin,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                workdir=workdir,
                timeout_seconds=timeout_seconds,
                secret_names=secret_names,
            )
        )

    def cp_to(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
    ) -> None:
        """Copy a local file or directory into ``remote_path`` in the sandbox."""
        self._runner.run(self._inner.cp_to(local_path, remote_path))

    def cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
    ) -> None:
        """Copy a remote file or directory from ``remote_path`` to ``local_path``."""
        self._runner.run(self._inner.cp_from(remote_path, local_path))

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


def _get_sync_bridge(client: Hedra) -> tuple[_SyncLoopRunner, AsyncHedra]:
    return client._get_sandbox_sync_bridge()


__all__ = ["SyncPortForward", "SyncSandbox", "_SyncLoopRunner"]
