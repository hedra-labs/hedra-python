"""Regression tests for the round-4 review findings on the sandbox client.

- N2-stdin / N2-tty: a client write in flight as the broker's trailers arrive makes ``grpc.aio``
  replace the call status with INTERNAL "Internal error from Core". The client keeps the first
  status, so the ``timeout_seconds`` fallback, the auth retry and write errors see the real one.
- N-F6: ``fs.rename`` onto a symlink to a directory replaces the link on GNU and busybox ``mv``.
- T1: mutation survivors left at ``8225549``: ``cleanup_error`` on an API error from ``create()``, the
  R30 guard in ``create_if_not_exists``, and token invalidation on the TTY read path.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest
from _sandbox_shells import busybox_bin_dir

import hedra.sandbox_stream.sandbox as sandbox_mod
from hedra import AsyncHedra, AsyncSandbox
from hedra.sandbox_stream import (
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    SandboxStreamError,
    SessionCredentials,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import (
    _CORE_WRITE_FAILURE_DETAILS,
    _from_rpc,
    _unmask_rpc_error,
    _unmask_status,
    _watch_first_status,
)

# Enough stdin that the client is still writing when the broker's trailers arrive.
_LARGE_STDIN = b"x" * 300_000
_RACE_RUNS = 25


def _unsupported_trailers() -> tuple[tuple[str, bytes], ...]:
    info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
    status = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="no timeout")
    detail = status.details.add()
    detail.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
    detail.value = info.SerializeToString()
    return (("grpc-status-details-bin", status.SerializeToString()),)


class _Broker(session_pb2_grpc.SessionServiceServicer):
    """A broker whose ``Exec`` answers from the start frame alone, without reading stdin."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.starts: list[Any] = []

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        self.starts.append(first.start)
        token = dict(context.invocation_metadata()).get("authorization", "")
        if self.mode == "refuse_timeout" and first.start.timeout_seconds:
            context.set_trailing_metadata(_unsupported_trailers())
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds is not supported")
        if self.mode == "expire_first_token" and token == "Bearer tok-1":
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
        if self.mode == "expire_all":
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
        yield session_pb2.ExecServerFrame(exit_code=0)


@pytest.fixture
async def broker() -> AsyncIterator[tuple[_Broker, Callable[[], AsyncSandboxSessionManager]]]:
    servicer = _Broker()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    managers: list[AsyncSandboxSessionManager] = []

    def new_manager() -> AsyncSandboxSessionManager:
        minted = 0

        async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
            nonlocal minted
            minted += 1
            return SessionCredentials(
                token=f"tok-{minted}",
                broker_url=f"127.0.0.1:{port}",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )

        manager = AsyncSandboxSessionManager(mint, insecure=True)
        managers.append(manager)
        return manager

    try:
        yield servicer, new_manager
    finally:
        for manager in managers:
            await manager.aclose()
        await server.stop(grace=0.2)


async def _wait_rpc_done(call: Any) -> None:
    deadline = time.monotonic() + 30.0
    while not call.done():
        assert time.monotonic() < deadline, "the RPC did not finish"
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------ first-status capture (unit)


class _FakeCall:
    def __init__(self) -> None:
        self.status: tuple[Any, str, Any] = (None, "", None)
        self.callbacks: list[Callable[[Any], None]] = []

    def add_done_callback(self, callback: Callable[[Any], None]) -> None:
        self.callbacks.append(callback)

    def finish(self, code: Any, details: str, trailing: Any = None) -> None:
        first = self.status[0] is None
        self.status = (code, details, trailing)
        if first:
            for callback in self.callbacks:
                callback(self)

    async def code(self) -> Any:
        return self.status[0]

    async def details(self) -> str:
        return self.status[1]

    async def trailing_metadata(self) -> Any:
        return self.status[2]


def _masked_error() -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(
        grpc.StatusCode.INTERNAL,
        grpc.aio.Metadata(),
        grpc.aio.Metadata(),
        details=_CORE_WRITE_FAILURE_DETAILS,
    )


def test_first_status_survives_the_failed_write_internal_that_replaces_it() -> None:
    call = _FakeCall()
    first = _watch_first_status(call)
    assert first.code is None
    # Nothing recorded yet: the masked error passes through unchanged.
    masked = _masked_error()
    assert _unmask_rpc_error(masked, first) is masked

    trailers = grpc.aio.Metadata(*_unsupported_trailers())
    call.finish(grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds is not supported", trailers)
    # grpc.aio then overwrites the status; the record keeps the first one.
    call.finish(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS)
    assert (first.code, first.details) == (grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds is not supported")

    real = _unmask_rpc_error(masked, first)
    assert real.code() == grpc.StatusCode.UNIMPLEMENTED
    assert _from_rpc(real).code == "unsupported"
    assert _unmask_status(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS, None, first) == (
        grpc.StatusCode.UNIMPLEMENTED,
        "timeout_seconds is not supported",
        trailers,
    )


def test_unmask_leaves_other_errors_alone_and_tolerates_calls_without_callbacks() -> None:
    call = _FakeCall()
    first = _watch_first_status(call)
    call.finish(grpc.StatusCode.UNAUTHENTICATED, "expired")

    # A real INTERNAL from the broker (different details) is not rewritten.
    broker_internal = grpc.aio.AioRpcError(
        grpc.StatusCode.INTERNAL, grpc.aio.Metadata(), grpc.aio.Metadata(), details="supervisor crashed"
    )
    assert _unmask_rpc_error(broker_internal, first) is broker_internal
    unavailable = grpc.aio.AioRpcError(
        grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata(), details=_CORE_WRITE_FAILURE_DETAILS
    )
    assert _unmask_rpc_error(unavailable, first) is unavailable
    assert _unmask_rpc_error(_masked_error(), first).code() == grpc.StatusCode.UNAUTHENTICATED

    # The stream ended cleanly while a write was in flight: callers see OK.
    clean = _FakeCall()
    clean_first = _watch_first_status(clean)
    clean.finish(grpc.StatusCode.OK, "")
    assert _unmask_rpc_error(_masked_error(), clean_first).code() == grpc.StatusCode.OK

    # Test doubles without add_done_callback record nothing and change nothing.
    bare_first = _watch_first_status(object())
    masked = _masked_error()
    assert bare_first.code is None
    assert _unmask_rpc_error(masked, bare_first) is masked
    assert _unmask_rpc_error(masked, None) is masked


# ------------------------------------------------------------------ N2-stdin (real grpc.aio)


async def test_n2_stdin_first_exec_with_large_stdin_falls_back_when_timeout_seconds_is_refused(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    """The first ``exec(stdin=<bytes>, timeout=)`` against a broker that refuses ``timeout_seconds``
    succeeds every time, whether or not the refusal lands mid-write."""
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    for run in range(_RACE_RUNS):
        servicer.starts.clear()
        # A fresh manager each run: no cached "unsupported" verdict, so this is always a first call.
        stream = AsyncSandboxStream(new_manager(), f"sb_n2_stdin_{run}")
        result = await stream.exec(["cat"], stdin=_LARGE_STDIN, timeout=10)
        assert result.exit_code == 0
        assert [bool(start.timeout_seconds) for start in servicer.starts] == [True, False], f"run {run}"


async def test_n2_stdin_auth_retry_with_large_stdin_sees_unauthenticated_not_internal(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "expire_first_token"
    for run in range(_RACE_RUNS):
        servicer.starts.clear()
        stream = AsyncSandboxStream(new_manager(), f"sb_n2_auth_{run}")
        result = await stream.exec(["cat"], stdin=_LARGE_STDIN)
        assert result.exit_code == 0
        assert len(servicer.starts) == 2, f"run {run}: expected one retry with a fresh token"


async def test_n2_tty_and_process_writes_racing_a_refusal_report_the_broker_status(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    """Writes that race the broker's UNAUTHENTICATED trailers raise ``unauthenticated`` and drop the token.

    When grpc.aio holds the trailers back until after the failed write, the broker status is gone
    for good and the documented answer is ``exit_status_lost``; that is rare (never seen unloaded),
    so it may appear in a few runs but never in most of them.
    """
    servicer, new_manager = broker
    servicer.mode = "expire_all"
    chunk = b"y" * 32768
    codes: list[str] = []
    for run in range(_RACE_RUNS):
        manager = new_manager()
        stream = AsyncSandboxStream(manager, f"sb_n2_tty_{run}")
        with pytest.raises(SandboxStreamError) as tty_err:
            async with stream.exec_tty(["sh"]) as tty:
                for _ in range(200):
                    await tty.send_stdin(chunk)
        codes.append(tty_err.value.code)
        if tty_err.value.code == "unauthenticated":
            assert (f"sb_n2_tty_{run}", 0) not in manager._credentials

        manager = new_manager()
        stream = AsyncSandboxStream(manager, f"sb_n2_tty_{run}")
        with pytest.raises(SandboxStreamError) as proc_err:
            async with await stream.spawn(["sh"]) as proc:
                for _ in range(200):
                    await proc.write_stdin(chunk)
        codes.append(proc_err.value.code)
        if proc_err.value.code == "unauthenticated":
            assert (f"sb_n2_tty_{run}", 0) not in manager._credentials
    assert set(codes) <= {"unauthenticated", "exit_status_lost"}, codes
    assert codes.count("unauthenticated") >= len(codes) - 3, codes


async def test_n2_tty_write_after_the_call_finished_reports_the_broker_status(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "expire_all"
    stream = AsyncSandboxStream(new_manager(), "sb_n2_done")
    async with stream.exec_tty(["sh"]) as tty:
        await asyncio.wait_for(asyncio.shield(tty._pump_task), timeout=5.0)
        await _wait_rpc_done(tty._call)
        with pytest.raises(SandboxStreamError) as err:
            await tty.resize(40, 120)
        assert err.value.code == "unauthenticated"
    async with await stream.spawn(["sh"]) as proc:
        await _wait_rpc_done(proc._call)
        with pytest.raises(SandboxStreamError) as err:
            await proc.write_stdin(b"hi")
        assert err.value.code == "unauthenticated"


# ------------------------------------------------------------------ N-F6 (real sh and mv)


class _RealShBroker(session_pb2_grpc.SessionServiceServicer):
    """Runs the ``Exec`` argv on this machine, with ``sh`` replaced by ``shell``."""

    def __init__(self, shell: list[str], path_prefix: str | None = None) -> None:
        self._shell = shell
        self._env = dict(os.environ)
        if path_prefix is not None:
            self._env["PATH"] = f"{path_prefix}{os.pathsep}{self._env.get('PATH', '')}"

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
        assert argv[0] == "sh"
        proc = await asyncio.create_subprocess_exec(
            *self._shell, *argv[1:], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=self._env
        )
        out, err = await proc.communicate()
        if out:
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=out))
        if err:
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=err))
        yield session_pb2.ExecServerFrame(exit_code=proc.returncode or 0)

    async def FsStat(self, request: Any, context: Any) -> Any:
        path = Path(request.path)
        stat = path.lstat()
        return session_pb2.FsStatResponse(
            info=session_pb2.FsFileInfo(
                path=request.path,
                name=path.name,
                type=session_pb2.FS_FILE_TYPE_DIRECTORY if path.is_dir() else session_pb2.FS_FILE_TYPE_FILE,
                size=stat.st_size,
                mode=stat.st_mode & 0o7777,
            )
        )


@pytest.mark.parametrize(
    "shell",
    [
        pytest.param(["sh"], id="system-sh"),
        pytest.param(
            ["busybox", "sh"],
            id="busybox",
            marks=pytest.mark.skipif(shutil.which("busybox") is None, reason="busybox is not installed"),
        ),
    ],
)
async def test_nf6_rename_onto_symlink_to_directory_replaces_the_link(shell: list[str], tmp_path: Path) -> None:
    # The busybox case runs busybox's own mv, not the GNU one a busybox without "prefer applets" finds.
    path_prefix = busybox_bin_dir(tmp_path) if shell[0] == "busybox" else None
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RealShBroker(shell, path_prefix), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    fs = AsyncSandboxStream(manager, "sb_nf6_r4").fs
    try:
        # A file onto a symlink to a directory: the link is replaced and its target is untouched.
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "lnk"
        link.symlink_to(real)
        src = tmp_path / "f.txt"
        src.write_bytes(b"hello")
        info = await fs.rename(str(src), str(link))
        assert info is not None and info.path == str(link) and info.file_type == "file"
        assert not link.is_symlink() and link.read_bytes() == b"hello"
        assert not src.exists() and list(real.iterdir()) == []

        # A directory onto a symlink to a directory: same, never nested inside the target.
        link2 = tmp_path / "lnk2"
        link2.symlink_to(real)
        src_dir = tmp_path / "s1"
        src_dir.mkdir()
        (src_dir / "inner").write_bytes(b"x")
        await fs.rename(str(src_dir), str(link2))
        assert not link2.is_symlink() and (link2 / "inner").read_bytes() == b"x"
        assert not src_dir.exists() and list(real.iterdir()) == []

        # A real directory is still refused, and a file onto a symlink to a file replaces the link.
        target_dir = tmp_path / "results"
        target_dir.mkdir()
        (tmp_path / "out.bin").write_bytes(b"o")
        with pytest.raises(SandboxStreamError) as is_dir:
            await fs.rename(str(tmp_path / "out.bin"), str(target_dir))
        assert is_dir.value.code == "invalid_argument"
        assert (tmp_path / "out.bin").exists() and list(target_dir.iterdir()) == []

        kept = tmp_path / "kept.txt"
        kept.write_bytes(b"kept")
        file_link = tmp_path / "flnk"
        file_link.symlink_to(kept)
        await fs.rename(str(tmp_path / "out.bin"), str(file_link))
        assert not file_link.is_symlink() and file_link.read_bytes() == b"o"
        assert kept.read_bytes() == b"kept"
    finally:
        await manager.aclose()
        await server.stop(grace=0.2)


# ------------------------------------------------------------------ T1 survivors


async def test_t1_failed_recovery_stop_is_reported_on_the_create_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare 502 starts recovery; when its /stop fails, the raised API error names the sandbox and the failure."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/v3/sandboxes":
            posts += 1
            if posts == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(201, json={"id": "sb_cleanup", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_cleanup/stop":
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "stop failed"}})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(SandboxStreamError) as err:
        await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    await client.aclose_sandbox_streams()
    assert err.value.details.get("http_status") == 502
    assert err.value.details.get("sandbox_id") == "sb_cleanup"
    assert "stop failed" in str(err.value.details.get("cleanup_error"))


async def test_r30_create_if_not_exists_refuses_a_feature_unavailable_lookup_without_creating() -> None:
    """A 404 that means "names are not served here" must not read as "no such sandbox, create one"."""
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "GET":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not enabled"}})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            posts += 1
            return httpx.Response(201, json={"id": "sb_new", "name": "named-sb", "status": "active"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(SandboxStreamError) as err:
        await AsyncSandbox.create_if_not_exists(client, "named-sb", wait=False)
    assert err.value.code == "unimplemented"
    assert posts == 0


async def test_r12_tty_read_of_an_unauthenticated_stream_drops_the_token(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "expire_all"
    manager = new_manager()
    stream = AsyncSandboxStream(manager, "sb_r12_read")
    with pytest.raises(SandboxStreamError) as err:
        async with stream.exec_tty(["sh"]) as tty:
            async for _ in tty.read_output():
                pass
    assert err.value.code == "unauthenticated"
    assert ("sb_r12_read", 0) not in manager._credentials
