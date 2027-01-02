"""Regression tests for confirmed audit findings on hedra-python#156."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import errno
import gc
import gzip
import io
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import warnings
import weakref
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import anyio
import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

from hedra import AsyncHedra, Hedra
from hedra.sandbox_stream import (
    AsyncSandbox,
    AsyncSandboxStream,
    Image,
    SandboxBuildError,
    SandboxStreamError,
    SandboxUnreachableError,
    Secret,
    SessionCredentials,
    Volume,
)
from hedra.sandbox_stream import session as session_mod
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc
from hedra.sandbox_stream.filesystem import AsyncSandboxFilesystem
from hedra.sandbox_stream.session import AsyncSandboxSessionManager
from hedra.sandbox_stream.sync import (
    SyncPortForward,
    SyncProcess,
    SyncSandbox,
    SyncSandboxFile,
    SyncSandboxFilesystem,
    _run_on_exit,
    _SyncLoopRunner,
)

_HANG_LIMIT_S = 120.0


@pytest.fixture(autouse=True)
def _fail_instead_of_hanging() -> Iterator[None]:
    """Fail a test that runs past ``_HANG_LIMIT_S``, even when it spins without yielding to its event loop."""
    if not hasattr(signal, "setitimer"):
        yield
        return

    def on_alarm(signum: int, frame: Any) -> None:
        pytest.fail(f"test still running after {_HANG_LIMIT_S:g} s")

    previous = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, _HANG_LIMIT_S, 5.0)  # again every 5 s, in case one is swallowed
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# ------------------------------------------------------------------ 1. Strict FsWrite finish=True protocol


class _StrictFsWriteBroker(session_pb2_grpc.SessionServiceServicer):
    """Mirrors hedra-compute#1486 go/sandbox/internal/broker/fs.go FsWrite finish rules."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.received_writes: list[tuple[str, bytes, bool, bool]] = []

    async def FsWrite(self, request_iterator: Any, context: Any) -> Any:
        first = await request_iterator.__anext__()
        if first.WhichOneof("frame") != "header":
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "first frame must be header")
        hdr = first.header
        buf = bytearray()
        finished = False
        async for chunk in request_iterator:
            if finished:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "unexpected frame after filesystem finish")
            which = chunk.WhichOneof("frame")
            if which == "finish":
                if not chunk.finish:
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid filesystem finish")
                finished = True
            elif which == "data":
                buf.extend(chunk.data)
            else:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"unexpected frame {which!r}")
        if not finished:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "filesystem upload ended before finish")

        target = self.root / hdr.path.lstrip("/")
        if hdr.create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        mode = "ab" if hdr.append else "wb"
        with open(target, mode) as fh:
            fh.write(buf)
        self.received_writes.append((hdr.path, bytes(buf), bool(hdr.append), bool(hdr.atomic)))
        return session_pb2.FsWriteResponse(
            bytes_written=len(buf),
            info=session_pb2.FsFileInfo(
                path=hdr.path,
                name=target.name,
                type=session_pb2.FS_FILE_TYPE_FILE,
                size=target.stat().st_size,
                mode=0o644,
            ),
        )


async def test_fswrite_sends_finish_true_frame_against_strict_broker(tmp_path: Path) -> None:
    servicer = _StrictFsWriteBroker(tmp_path)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-strict",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    fs = AsyncSandboxFilesystem(manager, "sb_strict")
    try:
        # Prove the strict broker actually rejects missing finish=True
        channel, creds = await manager.get_session("sb_strict", 0)
        stub = session_pb2_grpc.SessionServiceStub(channel)
        raw_call = stub.FsWrite(metadata=(("authorization", f"Bearer {creds.token}"),))
        await raw_call.write(session_pb2.FsWriteChunk(header=session_pb2.FsWriteHeader(path="/bad.txt")))
        await raw_call.write(session_pb2.FsWriteChunk(data=b"abc"))
        await raw_call.done_writing()
        with pytest.raises(grpc.aio.AioRpcError) as raw_err:
            await raw_call
        assert raw_err.value.code() == grpc.StatusCode.INVALID_ARGUMENT
        assert "before finish" in (raw_err.value.details() or "")

        # Empty upload
        info_empty = await fs.write_bytes("/empty.txt", b"")
        assert info_empty.size == 0

        # Multi-chunk (> 256 KiB) atomic upload
        big_payload = b"Z" * (300 * 1024 + 17)
        info_big = await fs.write_bytes("/dir/big.bin", big_payload, atomic=True)
        assert info_big.size == len(big_payload)
        assert (tmp_path / "dir" / "big.bin").read_bytes() == big_payload

        # Buffered AsyncSandboxFile write + flush
        async with fs.open("/notes.txt", "w") as fh:
            await fh.write("hello strict broker")
        assert (tmp_path / "notes.txt").read_text() == "hello strict broker"
        assert len(servicer.received_writes) == 3
    finally:
        await manager.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 2. Read-only logs() preserves paused compute


class _LogsAndExecBroker(session_pb2_grpc.SessionServiceServicer):
    def __init__(self) -> None:
        self.valid_tokens: set[str] = set()
        self.logs_tokens: list[str] = []
        self.exec_tokens: list[str] = []

    def _token(self, context: Any) -> str:
        for k, v in context.invocation_metadata():
            if k == "authorization" and v.startswith("Bearer "):
                return str(v[len("Bearer ") :])
        return ""

    async def Logs(self, request: Any, context: Any) -> Any:
        tok = self._token(context)
        if tok not in self.valid_tokens:
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
        self.logs_tokens.append(tok)
        yield session_pb2.LogChunk(
            stream=session_pb2.STREAM_STDOUT,
            data=b"hello log\n",
            session_id="s1",
            eof=True,
        )

    async def Exec(self, request_iterator: Any, context: Any) -> Any:
        tok = self._token(context)
        if tok not in self.valid_tokens:
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
        self.exec_tokens.append(tok)
        async for frame in request_iterator:
            if frame.WhichOneof("frame") == "start":
                break
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"exec-ok\n")
        )
        yield session_pb2.ExecServerFrame(exit_code=0)


async def test_logs_requests_read_only_scope_and_preserves_paused_compute() -> None:
    servicer = _LogsAndExecBroker()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    paused = True
    mint_seq = 0
    seen_mints: list[Any] = []
    delay_next_ro = False
    ro_gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal paused, mint_seq, delay_next_ro
        if request.method == "POST" and request.url.path.endswith("/sandboxes/sb_paused/session"):
            body = json.loads(request.content.decode()) if request.content else None
            is_ro = isinstance(body, dict) and body.get("scopes") == ["sandbox:read"]
            if not is_ro:
                paused = False
            if is_ro and delay_next_ro:
                delay_next_ro = False
                await ro_gate.wait()
            mint_seq += 1
            tok = f"tok-{'ro' if is_ro else 'rw'}-{mint_seq}"
            servicer.valid_tokens.add(tok)
            seen_mints.append(body)
            return httpx.Response(
                200,
                json={
                    "token": tok,
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncHedra(
        api_key="sk_test",
        base_url="https://api.hedra.test/v3",
        httpx_client=http_client,
        sandbox_broker_insecure=True,
    )
    sb = AsyncSandbox(client, {"id": "sb_paused", "status": "paused"})
    try:
        # 1. logs() sends {"scopes": ["sandbox:read"]} and leaves sandbox paused
        chunks = [c async for c in sb.logs()]
        assert "".join(chunks) == "hello log\n"
        assert paused is True
        assert seen_mints == [{"scopes": ["sandbox:read"]}]

        # 2. follow=True reuses cached read-only token and keeps sandbox paused
        chunks_follow = [c async for c in sb.logs(follow=True)]
        assert "".join(chunks_follow) == "hello log\n"
        assert paused is True
        assert len(seen_mints) == 1

        # 3. Expired read-only token refreshes with sandbox:read and keeps sandbox paused
        servicer.valid_tokens.clear()
        chunks_refreshed = [c async for c in sb.logs()]
        assert "".join(chunks_refreshed) == "hello log\n"
        assert paused is True
        assert seen_mints[-1] == {"scopes": ["sandbox:read"]}

        # 4. Concurrent logs() and exec() do not share credentials or locks
        await client.aclose_sandbox_streams()
        delay_next_ro = True

        async def run_logs() -> str:
            return "".join([c async for c in sb.logs()])

        logs_task = asyncio.create_task(run_logs())
        await asyncio.sleep(0.02)
        exec_res = await asyncio.wait_for(sb.exec(["echo", "hi"]), timeout=5.0)
        ro_gate.set()
        logs_out = await asyncio.wait_for(logs_task, timeout=5.0)

        assert logs_out == "hello log\n"
        assert exec_res.stdout == "exec-ok\n"
        assert paused is False
        assert seen_mints[-2:] in (
            [None, {"scopes": ["sandbox:read"]}],
            [{"scopes": ["sandbox:read"]}, None],
        )
    finally:
        await client.aclose_sandbox_streams()
        await http_client.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 3. Volume CAS conflict identity pin


async def test_volume_cas_conflict_refuses_mutating_replacement_volume() -> None:
    commit_calls = 0
    current: dict[str, Any] = {"id": "vol_A", "name": "weights", "generation": 2, "file_count": 1, "total_bytes": 5}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal commit_calls
        if request.method == "GET" and request.url.path.endswith("/sandboxes/volumes/weights"):
            return httpx.Response(200, json=current)
        if request.method == "POST" and request.url.path.endswith("/sandboxes/volumes/weights/files/upload-url"):
            return httpx.Response(200, json={"exists": True})
        if request.method == "POST" and request.url.path.endswith("/sandboxes/volumes/weights/commit"):
            commit_calls += 1
            body = json.loads(request.content.decode())
            if body.get("expected_volume_id") != current["id"]:
                return httpx.Response(409, json={"error": {"code": "conflict", "message": "volume recreated"}})
            if body.get("expected_generation") != current["generation"]:
                return httpx.Response(409, json={"error": {"code": "conflict", "message": "generation mismatch"}})
            current["generation"] = int(current["generation"]) + 1
            return httpx.Response(
                200,
                json={
                    "id": f"cmt_{current['generation']}",
                    "volume_id": current["id"],
                    "generation": current["generation"],
                    "total_bytes": 5,
                    "file_count": 1,
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http_client)
    try:
        # 1. Same-ID generation conflict reloads and succeeds
        vol_same = await Volume.aget("weights", client=client)
        current["generation"] = 3
        commit_calls = 0
        c_ok = await vol_same.aput_bytes("a.txt", b"hello", client=client)
        assert c_ok.generation == 4
        assert c_ok.volume_id == "vol_A"
        assert commit_calls == 2

        # 2. Recreated volume (vol_A -> vol_B): aremove_file refuses 2nd commit and preserves vol_A
        vol_stale = await Volume.aget("weights", client=client)
        assert vol_stale.id == "vol_A"
        current.update({"id": "vol_B", "generation": 0})
        commit_calls = 0
        with pytest.raises(SandboxStreamError) as rm_err:
            await vol_stale.aremove_file("model.bin", client=client)
        assert rm_err.value.code == "conflict"
        assert rm_err.value.details["expected_volume_id"] == "vol_A"
        assert rm_err.value.details["current_volume_id"] == "vol_B"
        assert commit_calls == 1
        assert vol_stale.id == "vol_A"

        # 3. Recreated volume (vol_A -> vol_B): aput_bytes also refuses 2nd commit
        commit_calls = 0
        with pytest.raises(SandboxStreamError) as put_err:
            await vol_stale.aput_bytes("weights.bin", b"payload", client=client)
        assert put_err.value.code == "conflict"
        assert commit_calls == 1
        assert vol_stale.id == "vol_A"
    finally:
        await http_client.aclose()


# ------------------------------------------------------------------ 4. AsyncSandboxFile failed flush safety


async def test_sandbox_file_failed_flush_retains_overwrite_and_blocks_ambiguous_append() -> None:
    writes: list[tuple[str, bytes, bool]] = []
    fail_next = True

    class _FakeFs:
        async def write_bytes(
            self,
            path: str,
            data: bytes,
            *,
            create_parents: bool = True,
            mode: int = 0,
            append: bool = False,
            atomic: bool = False,
        ) -> Any:
            nonlocal fail_next
            if fail_next:
                fail_next = False
                raise SandboxUnreachableError("transient drop")
            writes.append((path, bytes(data), append))
            return None

    from hedra.sandbox_stream.filesystem import AsyncSandboxFile

    # 1. Overwrite mode ("w"): failed flush retains bytes; retry writes original payload (never b"")
    f1 = AsyncSandboxFile(_FakeFs(), "/cfg.json", "w")  # type: ignore[arg-type]
    await f1.write('{"ok": true}')
    with pytest.raises(SandboxUnreachableError):
        await f1.flush()
    assert writes == []
    await f1.flush()
    assert writes == [("/cfg.json", b'{"ok": true}', False)]
    await f1.aclose()
    assert len(writes) == 1

    # 2. Overwrite mode ("w"): exiting async with after unhandled failed flush does NOT truncate to b""
    writes.clear()
    fail_next = True
    with pytest.raises(SandboxUnreachableError):
        async with AsyncSandboxFile(_FakeFs(), "/cfg2.json", "w") as f2:  # type: ignore[arg-type]
            await f2.write("important")
            await f2.flush()
    assert writes == []

    # 3. Append mode ("a"): failed flush raises on subsequent flush/aclose and never duplicates bytes
    writes.clear()
    fail_next = True
    f3 = AsyncSandboxFile(_FakeFs(), "/log.txt", "a")  # type: ignore[arg-type]
    await f3.write("line1\n")
    with pytest.raises(SandboxUnreachableError):
        await f3.flush()
    with pytest.raises(SandboxUnreachableError):
        await f3.aclose()
    assert writes == []


# ------------------------------------------------------------------ 5. Session manager aclose vs in-flight mint race


async def test_session_manager_aclose_fences_in_flight_mint() -> None:
    mint_started = asyncio.Event()
    release_mint = asyncio.Event()

    async def slow_mint(_sb: str, _rep: int) -> SessionCredentials:
        mint_started.set()
        await release_mint.wait()
        return SessionCredentials(
            token="tok-late",
            broker_url="127.0.0.1:59999",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(slow_mint, insecure=True)
    before_channels = session_mod._ACTIVE_GRPC_CHANNELS
    task = asyncio.create_task(manager.get_session("sb_race", 0))
    await mint_started.wait()

    await manager.aclose()
    release_mint.set()

    with pytest.raises(SandboxStreamError) as exc_info:
        await task
    assert exc_info.value.code == "cancelled"
    assert len(manager._channels) == 0
    assert len(manager._credentials) == 0
    assert session_mod._ACTIVE_GRPC_CHANNELS == before_channels


# ------------------------------------------------------------------ 6. PortForward client-first auth & mid-transfer reset


class _PortForwardAuthAndErrorBroker(session_pb2_grpc.SessionServiceServicer):
    def __init__(self) -> None:
        self.mode = "auth_then_echo"
        self.calls = 0

    def _token(self, context: Any) -> str:
        for k, v in context.invocation_metadata():
            if k == "authorization" and v.startswith("Bearer "):
                return str(v[len("Bearer ") :])
        return ""

    async def PortForward(self, request_iterator: Any, context: Any) -> Any:
        self.calls += 1
        tok = self._token(context)
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "open"
        if self.mode == "auth_then_echo":
            if tok == "jwt-1":
                # Read one client data frame first (client spoke first), then reject auth
                async for frame in request_iterator:
                    if frame.WhichOneof("frame") == "data":
                        await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale jwt")
            buf = bytearray()
            async for frame in request_iterator:
                which = frame.WhichOneof("frame")
                if which == "data":
                    buf.extend(frame.data)
                    if b"\n" in buf:
                        yield session_pb2.PortServerFrame(data=b"reply:" + bytes(buf))
                        yield session_pb2.PortServerFrame(eof=True)
                        return
                elif which == "eof":
                    yield session_pb2.PortServerFrame(data=b"reply:" + bytes(buf))
                    yield session_pb2.PortServerFrame(eof=True)
                    return
        elif self.mode == "mid_transfer_error":
            yield session_pb2.PortServerFrame(data=b"partial-data")
            await asyncio.sleep(0.05)
            await context.abort(grpc.StatusCode.UNAVAILABLE, "broker restarted mid-stream")
        elif self.mode == "stall_mid_response":
            yield session_pb2.PortServerFrame(data=b"partial-data")
            await asyncio.Event().wait()
        elif self.mode == "complete_response":
            yield session_pb2.PortServerFrame(data=b"complete-data")
            yield session_pb2.PortServerFrame(eof=True)


async def test_port_forward_client_first_auth_retries_and_mid_transfer_error_aborts() -> None:
    servicer = _PortForwardAuthAndErrorBroker()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    mint_count = 0

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_count
        mint_count += 1
        return SessionCredentials(
            token=f"jwt-{mint_count}",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_pf_audit")
    try:
        # 1. Client speaks first on stale jwt-1 -> jwt-1 evicted, retried with jwt-2 + replayed bytes
        async with stream.port_forward(8080) as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            writer.write(b"hello-first\n")
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(1024), timeout=5.0)
            assert reply == b"reply:hello-first\n"
            writer.close()
            await writer.wait_closed()
        assert mint_count == 2
        assert servicer.calls == 2

        # 2. Mid-transfer broker UNAVAILABLE aborts local transport with RST (SO_LINGER 1,0)
        servicer.mode = "mid_transfer_error"
        async with stream.port_forward(8080) as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            try:
                first_chunk = await asyncio.wait_for(reader.read(12), timeout=5.0)
                assert first_chunk == b"partial-data"
                with pytest.raises(ConnectionResetError):
                    await asyncio.wait_for(reader.read(1024), timeout=5.0)
            finally:
                writer.close()
    finally:
        await manager.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 7. _SyncLoopRunner run/close race


def test_sync_loop_runner_run_vs_close_race_never_deadlocks() -> None:
    on_close_called = threading.Event()

    async def on_close() -> None:
        on_close_called.set()

    runner = _SyncLoopRunner(on_close=on_close)
    # Warm loop so runner is active
    assert runner.run(asyncio.sleep(0, result="warm")) == "warm"

    entered_run = threading.Event()
    release_run = threading.Event()
    orig_ensure = runner._ensure_started

    def paused_ensure(*, acquire_in_flight: bool = False) -> asyncio.AbstractEventLoop:
        loop = orig_ensure(acquire_in_flight=acquire_in_flight)
        entered_run.set()
        release_run.wait(timeout=5.0)
        return loop

    runner._ensure_started = paused_ensure  # type: ignore[method-assign]
    result_exc: list[BaseException] = []

    def thread_a() -> None:
        try:
            runner.run(asyncio.sleep(0, result="should-not-run"))
        except BaseException as exc:
            result_exc.append(exc)

    t = threading.Thread(target=thread_a)
    t.start()
    assert entered_run.wait(timeout=5.0)

    # Close runner completely while thread A sits between _ensure_started() and submission
    runner.close()
    release_run.set()
    t.join(timeout=5.0)
    assert not t.is_alive(), "thread A deadlocked on future.result() after close()"
    assert len(result_exc) == 1
    assert isinstance(result_exc[0], RuntimeError)
    assert on_close_called.is_set()


# ------------------------------------------------------------------ 8. SyncTTYSession preserves exit_code/timed_out after close


class _TtyExitBroker(session_pb2_grpc.SessionServiceServicer):
    async def Exec(self, request_iterator: Any, context: Any) -> Any:
        argv: list[str] = []
        async for frame in request_iterator:
            if frame.WhichOneof("frame") == "start":
                argv = list(frame.start.argv)
                break
        if argv == ["exit7"]:
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"bye\n")
            )
            yield session_pb2.ExecServerFrame(exit_code=7)
        else:
            yield session_pb2.ExecServerFrame(exit_code=124, exit_timed_out=True)


def test_sync_tty_preserves_exit_code_and_timed_out_after_close() -> None:
    # Start a small gRPC server on a helper loop thread
    ready = threading.Event()
    stop_ev_holder: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
    addr_holder: list[str] = []

    def serve() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        stop_ev_holder.append((loop, stop_ev))

        async def _main() -> None:
            server = grpc.aio.server()
            session_pb2_grpc.add_SessionServiceServicer_to_server(_TtyExitBroker(), server)
            port = server.add_insecure_port("127.0.0.1:0")
            await server.start()
            addr_holder.append(f"127.0.0.1:{port}")
            ready.set()
            await stop_ev.wait()
            await server.stop(grace=0)

        loop.run_until_complete(_main())
        loop.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    assert ready.wait(timeout=5.0)

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sandboxes/sb_tty_sync"):
            return httpx.Response(200, json={"id": "sb_tty_sync", "status": "active"})
        if request.url.path.endswith("/sandboxes/sb_tty_sync/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-tty",
                    "broker_url": addr_holder[0],
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    async_http = httpx.AsyncClient(transport=httpx.MockTransport(api_handler))
    async_client = AsyncHedra(
        api_key="sk_test",
        base_url="https://api.hedra.test/v3",
        httpx_client=async_http,
        sandbox_broker_insecure=True,
    )
    sync_client = Hedra(
        api_key="sk_test",
        base_url="https://api.hedra.test/v3",
        sandbox_async_client=async_client,
    )
    try:
        sb = sync_client.sandboxes.from_id("sb_tty_sync")
        with sb.exec_tty(["exit7"]) as tty:
            out = b"".join(tty.read())
            assert out == b"bye\n"
        assert tty.exit_code == 7
        assert tty.wait() == 7
        assert tty.timed_out is False
        with pytest.raises(SandboxStreamError) as closed_err:
            tty.write(b"after-close")
        assert closed_err.value.code == "failed_precondition"

        with sb.exec_tty(["timeout124"]) as tty2:
            b"".join(tty2.read())
        assert tty2.exit_code == 124
        assert tty2.wait() == 124
        assert tty2.timed_out is True
    finally:
        sync_client.close_sandbox_streams()
        loop, stop_ev = stop_ev_holder[0]
        loop.call_soon_threadsafe(stop_ev.set)
        t.join(timeout=5.0)


# ------------------------------------------------------------------ 9. Explicit Hedra() GC closes runner thread


def test_explicit_sync_client_closes_runner_when_garbage_collected() -> None:
    client = Hedra(api_key="sk_gc", base_url="https://api.hedra.test/v3")
    runner, _async_client = client._get_sandbox_sync_bridge()
    assert runner.run(asyncio.sleep(0, result=123)) == 123
    bg_thread = runner._thread
    assert bg_thread is not None and bg_thread.is_alive()

    # Dropping client (with no surviving handles) triggers idle close via weakref finalizer
    del client
    gc.collect()
    bg_thread.join(timeout=5.0)
    assert not bg_thread.is_alive(), "explicit Hedra() leaked its background sync thread after GC"


# ------------------------------------------------------------------ 10. cp_from cancellation does not materialize pending symlinks


async def test_cp_from_cancellation_does_not_materialize_pending_symlinks(tmp_path: Path) -> None:
    # Build a tar with member 1 = symlink + file, member 2 = another file
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        sym = tarfile.TarInfo("pkg/link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "real.txt"
        tf.addfile(sym)

        f1 = tarfile.TarInfo("pkg/real.txt")
        data1 = b"first-file"
        f1.size = len(data1)
        tf.addfile(f1, io.BytesIO(data1))
    # Exact member boundary: symlink header (512) + file header (512) + file data block (512) = 1536 bytes
    # (mode="w|" pads to 10 KiB with zero blocks, so slice before the first zero block)
    member1_bytes = tar_buf.getvalue()[:1536]

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-cp",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_cp_cancel")
    sent_first = asyncio.Event()

    async def fake_exec(
        argv: Any,
        *,
        on_stdout: Any = None,
        on_stderr: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert on_stdout is not None
        await on_stdout(member1_bytes)
        sent_first.set()
        await asyncio.sleep(60.0)

    stream.exec = fake_exec  # type: ignore[method-assign]
    dest = tmp_path / "out"
    task = asyncio.create_task(stream.cp_from("/pkg", dest, compress=False))
    await sent_first.wait()
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Symlink from pending_links must NOT have been materialized on cancelled download
    assert not (dest / "link").exists() and not (dest / "link").is_symlink()


# ------------------------------------------------------------------ 11. Secret.from_dotenv quoting & single-pass escapes


def test_secret_from_dotenv_quoted_comments_and_single_pass_escapes(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                'API_KEY="abc123" # production',
                'PW="a #b" # note',
                "SINGLE='s #1' # comment",
                'ESC="foo\\\\nbar\\\\t\\\\\\"baz\\\\\\\\"',
                'REAL_NL="line1\\nline2"',
            ]
        ),
        encoding="utf-8",
    )
    sec = Secret.from_dotenv(env_file)
    assert sec.to_env_entries() == {
        "API_KEY": "abc123",
        "PW": "a #b",
        "SINGLE": "s #1",
        "ESC": 'foo\\nbar\\t\\"baz\\\\',
        "REAL_NL": "line1\nline2",
    }

    bad_env = tmp_path / "bad.env"
    bad_env.write_text('TOP_SECRET="super-secret-value\n', encoding="utf-8")
    with pytest.raises(ValueError) as bad_err:
        Secret.from_dotenv(bad_env)
    assert "super-secret-value" not in str(bad_err.value)


# ------------------------------------------------------------------ 12. Image.abuild transient poll retry & build_id


async def test_image_build_retries_transient_poll_errors_and_preserves_build_id() -> None:
    poll_count = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds"):
            return httpx.Response(201, json={"id": "bld_flaky", "status": "building"})
        if request.method == "GET" and request.url.path.endswith("/sandboxes/builds/bld_flaky"):
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(503, json={"error": {"code": "unavailable", "message": "temporary"}})
            return httpx.Response(
                200,
                json={"id": "bld_flaky", "status": "succeeded", "image": "registry.hedra.local/img:ok"},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http1 = httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler))
    c1 = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http1, max_retries=0)
    try:
        ref = (
            await Image.from_registry("alpine:3.20").run_commands("echo ok").build(c1, poll_interval=0.01, timeout=5.0)
        )
        assert ref == "registry.hedra.local/img:ok"
        assert poll_count == 2
    finally:
        await http1.aclose()

    # Persistent 503 hits deadline, cancels build, and raises SandboxBuildError("timeout", build_id=...)
    cancelled = False

    def down_handler(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds"):
            return httpx.Response(201, json={"id": "bld_down", "status": "building"})
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds/bld_down/cancel"):
            cancelled = True
            return httpx.Response(200, json={"id": "bld_down", "status": "cancelled"})
        if request.method == "GET" and request.url.path.endswith("/sandboxes/builds/bld_down"):
            return httpx.Response(503, json={"error": {"code": "unavailable", "message": "still down"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http2 = httpx.AsyncClient(transport=httpx.MockTransport(down_handler))
    c2 = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http2, max_retries=0)
    try:
        with pytest.raises(SandboxBuildError) as timeout_err:
            await (
                Image.from_registry("alpine:3.20").run_commands("echo down").build(c2, poll_interval=0.02, timeout=0.35)
            )
        assert timeout_err.value.code == "timeout"
        assert timeout_err.value.build_id == "bld_down"
        assert cancelled is True
    finally:
        await http2.aclose()


# ------------------------------------------------------------------ 13. P10-pf & B5: PortForward replay overflow, remote_transferred, and OK unmask


class _PortForwardNoRetryBroker(session_pb2_grpc.SessionServiceServicer):
    def __init__(self) -> None:
        self.mode = "overflow_then_unauth"
        self.calls = 0

    async def PortForward(self, request_iterator: Any, context: Any) -> Any:
        self.calls += 1
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "open"
        if self.mode == "overflow_then_unauth":
            received = 0
            async for frame in request_iterator:
                if frame.WhichOneof("frame") == "data":
                    received += len(frame.data)
                    if received > (1 << 20):
                        await context.abort(grpc.StatusCode.UNAUTHENTICATED, "late auth error after >1MiB")
        elif self.mode == "remote_then_unauth":
            yield session_pb2.PortServerFrame(data=b"server-spoke-first")
            await asyncio.sleep(0.05)
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "auth error after remote data")


async def test_port_forward_does_not_retry_after_replay_overflow_or_remote_data() -> None:
    servicer = _PortForwardNoRetryBroker()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    mint_count = 0

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_count
        mint_count += 1
        return SessionCredentials(
            token=f"jwt-nr-{mint_count}",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_pf_noretry")
    try:
        # (a) >1 MiB local data sent before UNAUTHENTICATED -> single mint, no retry, RST to local client
        servicer.mode = "overflow_then_unauth"
        async with stream.port_forward(8080) as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            try:
                payload = b"X" * ((1 << 20) + 65536)
                writer.write(payload)
                with pytest.raises((ConnectionResetError, BrokenPipeError)):
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
                    await asyncio.wait_for(reader.read(1024), timeout=5.0)
            finally:
                writer.close()
        assert mint_count == 1
        assert servicer.calls == 1

        # (b) Remote data received then UNAUTHENTICATED -> single mint, no retry, RST to local client
        mint_count = 0
        servicer.calls = 0
        servicer.mode = "remote_then_unauth"
        async with stream.port_forward(8080) as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            try:
                first = await asyncio.wait_for(reader.read(18), timeout=5.0)
                assert first == b"server-spoke-first"
                with pytest.raises(ConnectionResetError):
                    await asyncio.wait_for(reader.read(1024), timeout=5.0)
            finally:
                writer.close()
        assert mint_count == 1
        assert servicer.calls == 1
    finally:
        await manager.aclose()
        await server.stop(grace=0)


async def test_port_forward_unmasked_ok_ends_cleanly_without_rst(monkeypatch: pytest.MonkeyPatch) -> None:
    """B5: AioRpcError unmasked to StatusCode.OK must deliver clean EOF, not RST."""
    from hedra.sandbox_stream import stream as stream_mod

    ok_err = grpc.aio.AioRpcError(
        code=grpc.StatusCode.OK,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=grpc.aio.Metadata(),
        details="",
    )

    class _FakeCall:
        def __init__(self) -> None:
            self._sent_data = False

        async def write(self, _frame: Any) -> None:
            return None

        async def done_writing(self) -> None:
            return None

        async def read(self) -> Any:
            if not self._sent_data:
                self._sent_data = True
                return session_pb2.PortServerFrame(data=b"clean-end")
            raise ok_err

        def cancel(self) -> bool:
            return True

        def add_done_callback(self, _cb: Any) -> None:
            return None

    class _FakeStub:
        def __init__(self, _ch: Any) -> None:
            pass

        def PortForward(self, metadata: Any = None) -> Any:
            return _FakeCall()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-ok",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_pf_ok")
    monkeypatch.setattr(session_pb2_grpc, "SessionServiceStub", _FakeStub)
    monkeypatch.setattr(stream_mod, "_unmask_rpc_error", lambda _exc, _fs: ok_err)
    try:
        async with stream.port_forward(8080) as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            try:
                data = await asyncio.wait_for(reader.read(), timeout=5.0)
                assert data == b"clean-end"
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ 14. P10-cpjoin & B14: non-blocking join, inode-safe unlink, full queue drain


async def test_cp_from_cancel_does_not_block_event_loop_and_drains_full_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        info = tarfile.TarInfo("pkg/a.txt")
        payload = b"A" * 4096
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    member_bytes = tar_buf.getvalue()[: 512 + 4096]

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-cpjoin",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_cp_join")

    entered_copy = threading.Event()
    release_copy = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)

    async def fake_exec(
        argv: Any,
        *,
        on_stdout: Any = None,
        on_stderr: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert on_stdout is not None
        await on_stdout(member_bytes)
        # Fill recv_q beyond its 16-item capacity while extractor is blocked in copyfileobj
        for _ in range(20):
            await on_stdout(b"Z" * 16)
        await asyncio.sleep(60.0)

    stream.exec = fake_exec  # type: ignore[method-assign]
    dest = tmp_path / "dest"
    cp_task = asyncio.create_task(stream.cp_from("/pkg", dest, compress=False))

    # Wait for extractor thread to block inside slow_copy
    for _ in range(100):
        if entered_copy.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered_copy.is_set()

    # Cancel cp_from while extractor is still blocked; verify event loop remains responsive
    cp_task.cancel()
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.02)
        ticks += 1
    assert ticks == 5
    assert not cp_task.done(), "cp_from must wait for extractor thread via to_thread instead of abandoning it"

    release_copy.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cp_task, timeout=5.0)


def test_extract_tar_inode_check_does_not_unlink_replacement_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P10-cpjoin: failing _extract_tar must not unlink a newer retry's file at the same path."""
    import queue as queue_mod

    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        info = tarfile.TarInfo("pkg/data.bin")
        payload = b"old-data"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    raw_tar = tar_buf.getvalue()

    dest = tmp_path / "out"
    dest.mkdir()
    target = dest / "pkg" / "data.bin"

    def replace_and_fail(_fsrc: Any, _fdst: Any, _length: int = 0) -> None:
        # _extract_tar has already created dest/pkg/data.bin; simulate a retry atomically
        # replacing that exact path with a brand-new inode while the old copy fails.
        assert target.exists()
        tmp_new = target.parent / "data.bin.new"
        tmp_new.write_bytes(b"fresh-retry-content")
        os.replace(tmp_new, target)
        raise OSError("simulated stream failure")

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", replace_and_fail)
    q: queue_mod.Queue[bytes | stream_mod._StreamEnded | None] = queue_mod.Queue()
    q.put(raw_tar)
    q.put(stream_mod._StreamEnded())
    with pytest.raises(OSError, match="simulated stream failure"):
        stream_mod._extract_tar(stream_mod._QueueReader(q), str(dest), "pkg", "pkg", umask=0o022)

    assert target.exists()
    assert target.read_bytes() == b"fresh-retry-content"


# ------------------------------------------------------------------ 15. P10-flush, B6, B7, B8, B14: AsyncSandboxFile & SyncSandboxFile


async def test_sandbox_file_concurrent_flush_serializes_without_duplication() -> None:
    """P10-flush: concurrent flush() + write() + aclose() must never send duplicate bytes."""
    from hedra.sandbox_stream.filesystem import AsyncSandboxFile

    remote: dict[str, bytearray] = {}
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    block_next = False

    class _SlowFs:
        async def write_bytes(
            self,
            path: str,
            data: bytes,
            *,
            create_parents: bool = True,
            mode: int = 0,
            append: bool = False,
            atomic: bool = False,
        ) -> Any:
            nonlocal block_next
            if block_next:
                block_next = False
                first_entered.set()
                await release_first.wait()
            if append and path in remote:
                remote[path].extend(data)
            else:
                remote[path] = bytearray(data)
            return None

    # 1. Mode "ab": write("AB") -> slow flush -> write("C") + concurrent flush() + aclose() => exact b"ABC"
    f_ab = AsyncSandboxFile(_SlowFs(), "/a.bin", "ab")  # type: ignore[arg-type]
    await f_ab.write(b"AB")
    block_next = True
    t1 = asyncio.create_task(f_ab.flush())
    await first_entered.wait()
    await f_ab.write(b"C")
    t2 = asyncio.create_task(f_ab.flush())
    t3 = asyncio.create_task(f_ab.aclose())
    await asyncio.sleep(0.02)
    release_first.set()
    await asyncio.gather(t1, t2, t3)
    assert bytes(remote["/a.bin"]) == b"ABC"

    # 2. Mode "wb": after first flush b"H", concurrent append flushes produce exact b"HABC"
    first_entered.clear()
    release_first.clear()
    f_wb = AsyncSandboxFile(_SlowFs(), "/w.bin", "wb")  # type: ignore[arg-type]
    await f_wb.write(b"H")
    await f_wb.flush()
    await f_wb.write(b"AB")
    block_next = True
    t1 = asyncio.create_task(f_wb.flush())
    await first_entered.wait()
    await f_wb.write(b"C")
    t2 = asyncio.create_task(f_wb.flush())
    await asyncio.sleep(0.02)
    release_first.set()
    await asyncio.gather(t1, t2)
    await f_wb.aclose()
    assert bytes(remote["/w.bin"]) == b"HABC"

    # 3. Mode "wb": concurrent FIRST flushes serialize (truncate then append) => exact b"12"
    first_entered.clear()
    release_first.clear()
    f_wfirst = AsyncSandboxFile(_SlowFs(), "/first.bin", "wb")  # type: ignore[arg-type]
    await f_wfirst.write(b"1")
    block_next = True
    t1 = asyncio.create_task(f_wfirst.flush())
    await first_entered.wait()
    await f_wfirst.write(b"2")
    t2 = asyncio.create_task(f_wfirst.flush())
    await asyncio.sleep(0.02)
    release_first.set()
    await asyncio.gather(t1, t2)
    await f_wfirst.aclose()
    assert bytes(remote["/first.bin"]) == b"12"


async def test_sandbox_file_b6_fresh_exception_and_b7_pre_data_retry_and_b8_exit_and_b14_guards(
    tmp_path: Path,
) -> None:
    from hedra.sandbox_stream.filesystem import AsyncSandboxFile
    from hedra.sandbox_stream.sync import SyncSandboxFile

    # B6: repeated flush/write/aclose after failed append raises fresh chained exception (no growing traceback)
    class _FailOnceFs:
        async def write_bytes(self, *args: Any, **kwargs: Any) -> Any:
            raise SandboxUnreachableError("mid-stream drop")

    f_err = AsyncSandboxFile(_FailOnceFs(), "/b6.txt", "a")  # type: ignore[arg-type]
    await f_err.write("x")
    with pytest.raises(SandboxUnreachableError) as orig:
        await f_err.flush()

    depths: list[int] = []
    for _ in range(4):
        with pytest.raises(SandboxUnreachableError) as repeated:
            await f_err.flush()
        assert repeated.value is not orig.value
        assert repeated.value.__cause__ is orig.value
        depths.append(len(traceback.extract_tb(repeated.value.__traceback__)))
    assert len(set(depths)) == 1, f"traceback depth grew across repeated calls: {depths}"

    with pytest.raises(SandboxUnreachableError) as write_err:
        await f_err.write("more")
    assert write_err.value.__cause__ is orig.value
    with pytest.raises(SandboxUnreachableError) as close_err:
        await f_err.aclose()
    assert close_err.value.__cause__ is orig.value

    # B7: pre-data failure on append (mint error before any data chunk sent) keeps buffer and does not poison handle
    servicer = _StrictFsWriteBroker(tmp_path)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"
    fail_mint = True

    async def flaky_mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal fail_mint
        if fail_mint:
            fail_mint = False
            raise SandboxUnreachableError("mint unavailable")
        return SessionCredentials(
            token="tok-b7",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(flaky_mint, insecure=True)
    real_fs = AsyncSandboxFilesystem(manager, "sb_b7")
    try:
        f_b7 = await real_fs.open("/b7.log", "a")
        await f_b7.write("safe-line\n")
        with pytest.raises(SandboxUnreachableError):
            await f_b7.flush()
        # Because failure happened before any data chunk was sent, buffer is preserved and retry succeeds once
        await f_b7.flush()
        await f_b7.aclose()
        assert (tmp_path / "b7.log").read_text() == "safe-line\n"
    finally:
        await manager.aclose()
        await server.stop(grace=0)

    # B8: both AsyncSandboxFile.__aexit__ and SyncSandboxFile.__exit__ skip flush on exception (even after write())
    writes: list[bytes] = []

    class _RecFs:
        def __init__(self) -> None:
            self.fail_first = True

        async def write_bytes(self, _path: str, data: bytes, **kwargs: Any) -> Any:
            if self.fail_first:
                self.fail_first = False
                raise SandboxUnreachableError("boom")
            writes.append(bytes(data))
            return None

    async_fs = _RecFs()
    with pytest.raises(RuntimeError, match="user abort"):
        async with AsyncSandboxFile(async_fs, "/b8a.txt", "w") as fa:  # type: ignore[arg-type]
            await fa.write("first")
            with pytest.raises(SandboxUnreachableError):
                await fa.flush()
            await fa.write("second")
            raise RuntimeError("user abort")
    assert writes == []
    assert fa.closed is True

    runner = _SyncLoopRunner()
    try:
        sync_fs = _RecFs()
        with pytest.raises(RuntimeError, match="sync abort"):
            with SyncSandboxFile(runner, AsyncSandboxFile(sync_fs, "/b8s.txt", "w")) as fs_sync:  # type: ignore[arg-type]
                fs_sync.write("first")
                with pytest.raises(SandboxUnreachableError):
                    fs_sync.flush()
                fs_sync.write("second")
                raise RuntimeError("sync abort")
        assert writes == []
        assert fs_sync.closed is True
    finally:
        runner.close()

    # B14: AsyncSandboxFile mode, type, and closed guards
    f_ro = AsyncSandboxFile(_FailOnceFs(), "/ro.txt", "r")  # type: ignore[arg-type]
    with pytest.raises(OSError):
        await f_ro.write("nope")
    await f_ro.aclose()
    with pytest.raises(ValueError):
        await f_ro.read()

    f_txt = AsyncSandboxFile(_FailOnceFs(), "/txt.txt", "w")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await f_txt.write(b"bytes-not-allowed")  # type: ignore[arg-type]
    f_bin = AsyncSandboxFile(_FailOnceFs(), "/bin.bin", "wb")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await f_bin.write("str-not-allowed")  # type: ignore[arg-type]


# ------------------------------------------------------------------ 16. P10-minter, B10, B14: scopes minter contract, str guard, evict-all, pre-mint fence


async def test_session_manager_minter_scopes_contract_and_b10_and_b14() -> None:
    calls: list[tuple[str, Any]] = []

    def _creds(tok: str) -> SessionCredentials:
        return SessionCredentials(
            token=tok,
            broker_url="127.0.0.1:59991",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    # 1. Keyword-only scopes
    async def mint_kw_only(sb: str, rep: int, *, scopes: list[str] | None = None) -> SessionCredentials:
        calls.append(("kw_only", scopes))
        return _creds("tok-kw")

    m1 = AsyncSandboxSessionManager(mint_kw_only, insecure=True)
    try:
        await m1.get_session("sb1", 0, scopes=["sandbox:read"])
        assert calls[-1] == ("kw_only", ["sandbox:read"])
    finally:
        await m1.aclose()

    # 2. **kwargs minter
    async def mint_kwargs(sb: str, rep: int, **kwargs: Any) -> SessionCredentials:
        calls.append(("kwargs", kwargs))
        return _creds("tok-kwargs")

    m2 = AsyncSandboxSessionManager(mint_kwargs, insecure=True)
    try:
        await m2.get_session("sb2", 0, scopes=["sandbox:read"])
        assert calls[-1] == ("kwargs", {"scopes": ["sandbox:read"]})
    finally:
        await m2.aclose()

    # 3. Unrelated 3rd positional param MUST NOT receive scopes!
    async def mint_region(sb: str, rep: int, region: str = "us") -> SessionCredentials:
        calls.append(("region", region))
        return _creds("tok-region")

    m3 = AsyncSandboxSessionManager(mint_region, insecure=True)
    try:
        await m3.get_session("sb3", 0, scopes=["sandbox:read"])
        assert calls[-1] == ("region", "us")
    finally:
        await m3.aclose()

    # B10: passing str/bytes for scopes raises TypeError instead of iterating characters
    m4 = AsyncSandboxSessionManager(mint_kw_only, insecure=True)
    try:
        with pytest.raises(TypeError, match="sequence of scope strings"):
            await m4.get_session("sb4", 0, scopes="sandbox:read")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="sequence of scope strings"):
            await m4.get_session("sb4", 0, scopes=b"sandbox:read")  # type: ignore[arg-type]

        # B14: invalidate(sb, rep) without scopes evicts BOTH unscoped and scoped entries
        await m4.get_session("sb4", 0)
        await m4.get_session("sb4", 0, scopes=["sandbox:read"])
        assert ("sb4", 0) in m4._credentials
        assert ("sb4", 0, ("sandbox:read",)) in m4._credentials
        m4.invalidate("sb4", 0)
        assert ("sb4", 0) not in m4._credentials
        assert ("sb4", 0, ("sandbox:read",)) not in m4._credentials
    finally:
        await m4.aclose()

    # B14: pre-mint generation check prevents a queued waiter from calling _mint_session after aclose()
    mint_calls = 0
    first_in_mint = asyncio.Event()
    release_first = asyncio.Event()

    async def gated_mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_calls
        mint_calls += 1
        first_in_mint.set()
        await release_first.wait()
        return _creds(f"tok-{mint_calls}")

    m5 = AsyncSandboxSessionManager(gated_mint, insecure=True)
    t1 = asyncio.create_task(m5.get_session("sb5", 0))
    await first_in_mint.wait()
    # Second waiter queues on the same per-key lock before aclose()
    t2 = asyncio.create_task(m5.get_session("sb5", 0))
    await asyncio.sleep(0.02)
    await m5.aclose()
    release_first.set()

    for t in (t1, t2):
        with pytest.raises(SandboxStreamError) as ce:
            await t
        assert ce.value.code == "cancelled"
    assert mint_calls == 1, "second waiter must fail pre-mint generation check without invoking minter"

    # B10: injected create_session without scopes emits UserWarning when logs() requests scopes
    class _LegacySandboxes:
        async def create_session(self, sandbox: str, *, replica: int = 0) -> dict[str, Any]:
            return {
                "token": "tok-legacy",
                "broker_url": "127.0.0.1:59991",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            }

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    client = AsyncHedra(
        api_key="sk_test",
        base_url="https://api.hedra.test/v3",
        httpx_client=http_client,
        sandbox_broker_insecure=True,
    )
    try:
        client.sandboxes = _LegacySandboxes()  # type: ignore[assignment]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            creds = await client._mint_sandbox_session("sb_warn", 0, scopes=["sandbox:read"])
        assert creds.token == "tok-legacy"
        assert any("does not accept 'scopes'" in str(w.message) for w in caught)
    finally:
        await client.aclose_sandbox_streams()
        await http_client.aclose()


# ------------------------------------------------------------------ 17. B9 & B14: Image.build 501 no-retry, 429 Retry-After, timeout=None 5-error cancel


async def test_image_build_b9_and_b14_poll_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. 501 UNIMPLEMENTED is NOT retried as transient (1 poll, raises immediately with build_id)
    polls_501 = 0

    def handler_501(request: httpx.Request) -> httpx.Response:
        nonlocal polls_501
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds"):
            return httpx.Response(201, json={"id": "bld_501", "status": "building"})
        if request.method == "GET" and request.url.path.endswith("/sandboxes/builds/bld_501"):
            polls_501 += 1
            return httpx.Response(501, json={"error": {"code": "unimplemented", "message": "not implemented"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http_501 = httpx.AsyncClient(transport=httpx.MockTransport(handler_501))
    c_501 = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http_501, max_retries=0)
    try:
        with pytest.raises(SandboxStreamError) as err_501:
            await (
                Image.from_registry("alpine:3.20").run_commands("echo 1").build(c_501, poll_interval=0.01, timeout=5.0)
            )
        assert polls_501 == 1
        assert err_501.value.code == "unimplemented"
        assert err_501.value.details["build_id"] == "bld_501"
    finally:
        await http_501.aclose()

    # 2. 429 with Retry-After honors Retry-After delay
    sleeps: list[float] = []
    polls_429 = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal polls_429
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds"):
            return httpx.Response(201, json={"id": "bld_429", "status": "building"})
        if request.method == "GET" and request.url.path.endswith("/sandboxes/builds/bld_429"):
            polls_429 += 1
            if polls_429 == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "3"},
                    json={"error": {"code": "rate_limited", "message": "slow down"}},
                )
            return httpx.Response(
                200,
                json={"id": "bld_429", "status": "succeeded", "image": "registry.hedra.local/img:429"},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http_429 = httpx.AsyncClient(transport=httpx.MockTransport(handler_429))
    c_429 = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http_429, max_retries=0)
    try:
        ref = (
            await Image.from_registry("alpine:3.20")
            .run_commands("echo 429")
            .build(c_429, poll_interval=0.01, timeout=60.0)
        )
        assert ref == "registry.hedra.local/img:429"
        assert polls_429 == 2
        assert any(s >= 3.0 for s in sleeps), f"expected Retry-After >= 3.0s sleep, got {sleeps}"
    finally:
        await http_429.aclose()

    # 3. timeout=None gives up after 5 consecutive transient poll errors and cancels the build
    polls_cap = 0
    cancelled_cap = False

    def handler_cap(request: httpx.Request) -> httpx.Response:
        nonlocal polls_cap, cancelled_cap
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds"):
            return httpx.Response(201, json={"id": "bld_cap", "status": "building"})
        if request.method == "POST" and request.url.path.endswith("/sandboxes/builds/bld_cap/cancel"):
            cancelled_cap = True
            return httpx.Response(200, json={"id": "bld_cap", "status": "cancelled"})
        if request.method == "GET" and request.url.path.endswith("/sandboxes/builds/bld_cap"):
            polls_cap += 1
            return httpx.Response(503, json={"error": {"code": "unavailable", "message": "down"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "unexpected"}})

    http_cap = httpx.AsyncClient(transport=httpx.MockTransport(handler_cap))
    c_cap = AsyncHedra(api_key="sk_test", base_url="https://api.hedra.test/v3", httpx_client=http_cap, max_retries=0)
    try:
        with pytest.raises(SandboxStreamError) as err_cap:
            await (
                Image.from_registry("alpine:3.20")
                .run_commands("echo cap")
                .build(c_cap, poll_interval=0.01, timeout=None)
            )
        assert polls_cap == 5
        assert cancelled_cap is True
        assert err_cap.value.details["build_id"] == "bld_cap"
    finally:
        await http_cap.aclose()


# ------------------------------------------------------------------ 18. B13 & B14: external async client GC, startup-vs-close race, closed run guard


def test_sync_client_external_async_gc_closes_thread_without_closing_external_httpx() -> None:
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    ext_async = AsyncHedra(api_key="sk_ext", base_url="https://api.hedra.test/v3", httpx_client=ext_http)
    client = Hedra(api_key="sk_ext", base_url="https://api.hedra.test/v3", sandbox_async_client=ext_async)
    runner, _ = client._get_sandbox_sync_bridge()
    assert runner.run(asyncio.sleep(0, result="ok")) == "ok"
    bg_thread = runner._thread
    assert bg_thread is not None and bg_thread.is_alive()

    del client
    gc.collect()
    bg_thread.join(timeout=5.0)
    assert not bg_thread.is_alive(), "Hedra(sandbox_async_client=...) leaked background thread after GC"
    assert not ext_http.is_closed, "external httpx.AsyncClient must NOT be closed on sync client GC"
    asyncio.run(ext_http.aclose())


def test_sync_loop_runner_startup_vs_close_waits_for_ready_and_closed_run_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hedra.sandbox_stream import sync as sync_mod

    on_close_ran = threading.Event()
    entered_thread_main = threading.Event()
    allow_start = threading.Event()

    async def on_close() -> None:
        on_close_ran.set()

    runner = _SyncLoopRunner(on_close=on_close)
    real_thread_cls = threading.Thread

    def delayed_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        orig_target = kwargs.get("target")
        if callable(orig_target):

            def wrapped_target() -> None:
                entered_thread_main.set()
                allow_start.wait(timeout=5.0)
                orig_target()

            kwargs["target"] = wrapped_target
        return real_thread_cls(*args, **kwargs)

    monkeypatch.setattr(sync_mod.threading, "Thread", delayed_thread)

    # Start _ensure_started in a helper thread so main thread can race close() while _ready is unset
    start_holder: list[asyncio.AbstractEventLoop] = []

    def starter() -> None:
        start_holder.append(runner._ensure_started())

    st = real_thread_cls(target=starter)
    st.start()
    assert entered_thread_main.wait(timeout=5.0)

    close_done = threading.Event()

    def closer() -> None:
        runner.close()
        close_done.set()

    ct = real_thread_cls(target=closer)
    ct.start()
    # Release _thread_main after closer has begun waiting on ready
    allow_start.set()
    st.join(timeout=5.0)
    ct.join(timeout=5.0)
    assert close_done.is_set()
    assert on_close_ran.is_set()

    # B14: closed runner run() raises RuntimeError immediately and closes the coroutine
    async def never_runs() -> int:
        return 1

    with pytest.raises(RuntimeError, match="closed"):
        runner.run(never_runs())


# ------------------------------------------------------------------ 19. B14: CANCELLED->timeout in process.py & stream.py, dotenv trailing chars


async def test_b14_write_error_cancelled_after_timeout_and_dotenv_trailing_chars(tmp_path: Path) -> None:
    from hedra.sandbox_stream.process import AsyncProcess
    from hedra.sandbox_stream.stream import AsyncTTYSession

    cancelled_err = grpc.aio.AioRpcError(
        code=grpc.StatusCode.CANCELLED,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=grpc.aio.Metadata(),
        details="cancelled",
    )

    class _DummyCall:
        async def read(self) -> Any:
            return grpc.aio.EOF

        def cancel(self) -> bool:
            return True

        def add_done_callback(self, _cb: Any) -> None:
            return None

    proc = AsyncProcess(_DummyCall())
    await proc.wait()
    proc._timed_out = True
    with pytest.raises(SandboxStreamError) as proc_err:
        await proc._handle_write_error(cancelled_err)
    assert proc_err.value.code == "timeout"

    tty = AsyncTTYSession(_DummyCall())
    await asyncio.sleep(0.01)
    tty._timed_out = True
    tty._exit_code = 124
    with pytest.raises(SandboxStreamError) as tty_err:
        await tty._handle_write_error(cancelled_err)
    assert tty_err.value.code == "timeout"
    await tty.aclose()

    # B14: from_dotenv rejects trailing non-comment text after closing quote without leaking secret
    bad_trail = tmp_path / "trail.env"
    bad_trail.write_text('API_SECRET="top-secret-val" extra-junk\n', encoding="utf-8")
    with pytest.raises(ValueError) as trail_err:
        Secret.from_dotenv(bad_trail)
    assert "top-secret-val" not in str(trail_err.value)


# ------------------------------------------------------------------ 20. P10-cpjoinr: double-cancel stops extractor before utime and buffered next members


async def test_p10_cpjoinr_double_cancel_stops_extractor_before_next_member_and_utime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    # Build a 2-member tar small enough that both members sit in tarfile / _QueueReader buffers together.
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"v1-a"), ("pkg/b.txt", b"v1-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    full_tar = tar_buf.getvalue()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-cpjoinr",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_cpjoinr")

    entered_first_copy = threading.Event()
    release_first_copy = threading.Event()
    extractor_done = threading.Event()
    utime_calls: list[str] = []
    orig_copy = stream_mod.shutil.copyfileobj
    orig_utime = stream_mod.os.utime
    orig_extract_tar = stream_mod._extract_tar

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_first_copy.set()
        release_first_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    def tracked_utime(path: Any, times: Any = None, **kwargs: Any) -> None:
        utime_calls.append(os.fspath(path))
        orig_utime(path, times, **kwargs)

    def tracked_extract_tar(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
    monkeypatch.setattr(stream_mod.os, "utime", tracked_utime)
    monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract_tar)

    async def fake_exec(
        argv: Any,
        *,
        on_stdout: Any = None,
        on_stderr: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert on_stdout is not None
        await on_stdout(full_tar)
        await asyncio.sleep(60.0)

    stream.exec = fake_exec  # type: ignore[method-assign]
    dest = tmp_path / "dest"
    cp_task = asyncio.create_task(stream.cp_from("/pkg", dest, compress=False))

    for _ in range(100):
        if entered_first_copy.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered_first_copy.is_set()

    # First cancel enters cp_from's finally -> sets cancel_extract -> shields extractor.join
    cp_task.cancel()
    await asyncio.sleep(0.05)
    assert not cp_task.done()

    # Second cancel MUST NOT abandon extractor.join: cp_from keeps waiting until extractor exits
    cp_task.cancel()
    await asyncio.sleep(0.05)
    assert not cp_task.done()
    assert not extractor_done.is_set()

    # Once the in-flight write finishes, extractor exits BEFORE cp_from raises CancelledError
    release_first_copy.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cp_task, timeout=5.0)
    assert extractor_done.is_set()

    # Extractor must have stopped before os.utime on a.txt and before extracting buffered b.txt!
    assert not (dest / "b.txt").exists()
    assert not any(p.endswith("a.txt") for p in utime_calls)


async def test_p10_cpjoinr_success_path_cancel_and_loop_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import queue as queue_mod

    from hedra.sandbox_stream import stream as stream_mod

    # 1. Cancel during `if completed:` success path waits for extractor and never leaves an orphan
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"v1-a"), ("pkg/b.txt", b"v1-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    full_tar = tar_buf.getvalue()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-cpjoinr-ok",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_cpjoinr_ok")

    entered_copy = threading.Event()
    release_copy = threading.Event()
    extractor_done = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj
    orig_extract_tar = stream_mod._extract_tar

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    def tracked_extract_tar(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
    monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract_tar)

    async def fast_succeeding_exec(
        argv: Any,
        *,
        on_stdout: Any = None,
        on_stderr: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert on_stdout is not None
        await on_stdout(full_tar)
        # Exec returns 0 immediately -> cp_from enters `if completed:` while extractor is still in slow_copy!
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = fast_succeeding_exec  # type: ignore[method-assign]
    dest = tmp_path / "dest_ok"
    cp_task = asyncio.create_task(stream.cp_from("/pkg", dest, compress=False))
    for _ in range(100):
        if entered_copy.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered_copy.is_set()
    await asyncio.sleep(0.03)  # let fast_succeeding_exec return and enter `if completed:` join

    cp_task.cancel()
    await asyncio.sleep(0.05)
    assert not cp_task.done(), "cp_from must not return while extractor is still alive on success-path cancel"
    assert not extractor_done.is_set()

    release_copy.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cp_task, timeout=5.0)
    assert extractor_done.is_set()
    assert not (dest / "b.txt").exists()

    # Restore monkeypatches for direct _extract_tar cancel_event checks
    monkeypatch.undo()

    # 2. Top-of-loop cancel_event check: dir member sets cancel_event (no copyfileobj/utime path)
    #    -> subsequent file member MUST NOT be extracted
    tar_dir = io.BytesIO()
    with tarfile.open(fileobj=tar_dir, mode="w|") as tf:
        d = tarfile.TarInfo("pkg/sub")
        d.type = tarfile.DIRTYPE
        tf.addfile(d)
        f = tarfile.TarInfo("pkg/sub/later.txt")
        f.size = 4
        tf.addfile(f, io.BytesIO(b"data"))
    ev_top = threading.Event()
    q_top: queue_mod.Queue[bytes | stream_mod._StreamEnded | None] = queue_mod.Queue()
    q_top.put(tar_dir.getvalue())
    q_top.put(None)
    dest_top = tmp_path / "dest_top"
    dest_top.mkdir()

    def cancel_on_dir(rel: str) -> None:
        if rel.endswith("sub"):
            ev_top.set()

    with pytest.raises(stream_mod._StreamEnded):
        stream_mod._extract_tar(
            stream_mod._QueueReader(q_top),
            str(dest_top),
            "pkg",
            "pkg",
            umask=0o022,
            on_member=cancel_on_dir,
            cancel_event=ev_top,
        )
    assert not (dest_top / "pkg" / "sub" / "later.txt").exists()

    # 3. Symlink-loop cancel_event check: setting cancel_event during 1st symlink stops 2nd symlink
    tar_sym = io.BytesIO()
    with tarfile.open(fileobj=tar_sym, mode="w|") as tf:
        for sname, target_name in (("pkg/l1", "t1"), ("pkg/l2", "t2")):
            s = tarfile.TarInfo(sname)
            s.type = tarfile.SYMTYPE
            s.linkname = target_name
            tf.addfile(s)
    ev_sym = threading.Event()
    q_sym: queue_mod.Queue[bytes | stream_mod._StreamEnded | None] = queue_mod.Queue()
    q_sym.put(tar_sym.getvalue())
    q_sym.put(None)
    dest_sym = tmp_path / "dest_sym"
    dest_sym.mkdir()
    orig_stash = stream_mod._stash_existing_non_dir
    sym_calls = 0

    def cancel_after_first_symlink(p: str) -> str | None:
        nonlocal sym_calls
        sym_calls += 1
        backup = orig_stash(p)
        if sym_calls == 1:
            ev_sym.set()
        return backup

    monkeypatch.setattr(stream_mod, "_stash_existing_non_dir", cancel_after_first_symlink)
    with pytest.raises(stream_mod._StreamEnded):
        stream_mod._extract_tar(
            stream_mod._QueueReader(q_sym),
            str(dest_sym),
            "pkg",
            "pkg",
            umask=0o022,
            cancel_event=ev_sym,
        )
    assert sym_calls == 1
    assert not (dest_sym / "pkg" / "l1").is_symlink()
    assert not (dest_sym / "pkg" / "l2").is_symlink()


# ------------------------------------------------------------------ 21. P11-b8: flush on normal body exception, skip on failed flush or CancelledError


async def test_p11_b8_file_flushes_on_normal_exception_and_skips_on_failed_flush_or_cancel(
    tmp_path: Path,
) -> None:
    from hedra.sandbox_stream.sync import SyncSandboxFile

    servicer = _StrictFsWriteBroker(tmp_path)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-p11b8",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    real_fs = AsyncSandboxFilesystem(manager, "sb_p11b8")
    runner = _SyncLoopRunner()
    try:
        # 1. Async: normal body exception (no prior failed flush) flushes buffered writes like open()
        await real_fs.write_bytes("/x.bin", b"OLD")
        with pytest.raises(RuntimeError, match="body boom"):
            async with real_fs.open("/x.bin", "wb") as f:
                await f.write(b"NEW")
                raise RuntimeError("body boom")
        assert (tmp_path / "x.bin").read_bytes() == b"NEW"

        # 2. Async: mid-loop flush + trailing write + normal exception flushes trailing write ("ONETWO")
        with pytest.raises(RuntimeError, match="late boom"):
            async with real_fs.open("/y.bin", "wb") as f2:
                await f2.write(b"ONE")
                await f2.flush()
                await f2.write(b"TWO")
                raise RuntimeError("late boom")
        assert (tmp_path / "y.bin").read_bytes() == b"ONETWO"

        # 3. Sync: SyncSandboxFile.__exit__ also flushes on normal exception (no prior failed flush)
        await real_fs.write_bytes("/z.bin", b"OLD")

        def run_sync_exc() -> None:
            sync_mgr = AsyncSandboxSessionManager(mint, insecure=True)
            sync_real_fs = AsyncSandboxFilesystem(sync_mgr, "sb_p11b8_sync")
            try:
                inner = runner.run(sync_real_fs.open("/z.bin", "wb").__aenter__())
                with pytest.raises(RuntimeError, match="sync boom"):
                    with SyncSandboxFile(runner, inner) as sf:
                        sf.write(b"SYNC_NEW")
                        raise RuntimeError("sync boom")
            finally:
                runner.run(sync_mgr.aclose())

        await asyncio.to_thread(run_sync_exc)
        assert (tmp_path / "z.bin").read_bytes() == b"SYNC_NEW"

        # 4. Async: CancelledError skips flush
        await real_fs.write_bytes("/cancel.bin", b"KEEP")
        with pytest.raises(asyncio.CancelledError):
            async with real_fs.open("/cancel.bin", "wb") as fc:
                await fc.write(b"UNCOMMITTED")
                raise asyncio.CancelledError()
        assert (tmp_path / "cancel.bin").read_bytes() == b"KEEP"
        assert fc.closed is True

        # 5. SystemExit(0) flushes buffered writes (both async & sync) like built-in open()
        await real_fs.write_bytes("/sysexit.bin", b"OLD")
        with pytest.raises(SystemExit):
            async with real_fs.open("/sysexit.bin", "wb") as fse:
                await fse.write(b"FLUSHED_ON_EXIT")
                raise SystemExit(0)
        assert (tmp_path / "sysexit.bin").read_bytes() == b"FLUSHED_ON_EXIT"

        await real_fs.write_bytes("/sysexit_sync.bin", b"OLD")

        def run_sync_sysexit() -> None:
            sync_mgr = AsyncSandboxSessionManager(mint, insecure=True)
            sync_real_fs = AsyncSandboxFilesystem(sync_mgr, "sb_p11b8_se")
            try:
                inner = runner.run(sync_real_fs.open("/sysexit_sync.bin", "wb").__aenter__())
                with pytest.raises(SystemExit):
                    with SyncSandboxFile(runner, inner) as sf:
                        sf.write(b"SYNC_EXIT_FLUSH")
                        raise SystemExit(0)
            finally:
                runner.run(sync_mgr.aclose())

        await asyncio.to_thread(run_sync_sysexit)
        assert (tmp_path / "sysexit_sync.bin").read_bytes() == b"SYNC_EXIT_FLUSH"

        # 6. GeneratorExit (early gen.close() / agen.aclose()) flushes buffered writes like built-in open()
        await real_fs.write_bytes("/genexit_async.bin", b"OLD")

        async def async_gen() -> Any:
            async with real_fs.open("/genexit_async.bin", "wb") as fg:
                await fg.write(b"ASYNC_GEN_FLUSH")
                yield 1

        ag = async_gen()
        assert await ag.__anext__() == 1
        await ag.aclose()
        assert (tmp_path / "genexit_async.bin").read_bytes() == b"ASYNC_GEN_FLUSH"

        await real_fs.write_bytes("/genexit_sync.bin", b"OLD")

        def run_sync_genexit() -> None:
            sync_mgr = AsyncSandboxSessionManager(mint, insecure=True)
            sync_real_fs = AsyncSandboxFilesystem(sync_mgr, "sb_p11b8_ge")
            try:

                def sync_gen() -> Any:
                    inner = runner.run(sync_real_fs.open("/genexit_sync.bin", "wb").__aenter__())
                    with SyncSandboxFile(runner, inner) as sf:
                        sf.write(b"SYNC_GEN_FLUSH")
                        yield 1

                g = sync_gen()
                assert next(g) == 1
                g.close()
            finally:
                runner.run(sync_mgr.aclose())

        await asyncio.to_thread(run_sync_genexit)
        assert (tmp_path / "genexit_sync.bin").read_bytes() == b"SYNC_GEN_FLUSH"

        # 7. Fail-once-then-succeed flush recovery clears _flush_failed so later writes flush on body exception
        from hedra.sandbox_stream.filesystem import AsyncSandboxFile

        fail_first_write = True
        recovered_buf = bytearray()

        class _FlakyOnceFs:
            async def write_bytes(self, _path: str, data: bytes, *, append: bool = False, **kwargs: Any) -> Any:
                nonlocal fail_first_write
                if fail_first_write:
                    fail_first_write = False
                    raise SandboxUnreachableError("transient first flush failure")
                if append:
                    recovered_buf.extend(data)
                else:
                    recovered_buf[:] = data
                return None

        with pytest.raises(RuntimeError, match="post-recovery error"):
            async with AsyncSandboxFile(_FlakyOnceFs(), "/recover.bin", "wb") as fr:  # type: ignore[arg-type]
                await fr.write(b"ONE")
                with pytest.raises(SandboxUnreachableError):
                    await fr.flush()
                # Recovery flush succeeds and MUST clear _flush_failed
                await fr.flush()
                await fr.write(b"TWO")
                raise RuntimeError("post-recovery error")
        assert bytes(recovered_buf) == b"ONETWO"
    finally:
        await asyncio.to_thread(runner.close)
        await manager.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 22. P11-b13: dropping/closing Hedra(sandbox_async_client=a) preserves active streams on a


class _SlowStreamExecBroker(session_pb2_grpc.SessionServiceServicer):
    async def Exec(self, request_iterator: Any, context: Any) -> Any:
        async for frame in request_iterator:
            if frame.WhichOneof("frame") == "start":
                break
        for i in range(10):
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=f"c{i}\n".encode())
            )
            await asyncio.sleep(0.02)
        yield session_pb2.ExecServerFrame(exit_code=0)


async def test_p11_b13_external_sandbox_async_client_streams_survive_sync_wrapper_gc_and_close() -> None:
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sandboxes/sb_ext_live/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-ext-live",
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/sandboxes/sb_ext_live"):
            return httpx.Response(200, json={"id": "sb_ext_live", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ext_async = AsyncHedra(
        api_key="sk_ext_live",
        base_url="https://api.hedra.test/v3",
        httpx_client=ext_http,
        sandbox_broker_insecure=True,
    )
    sb_async = AsyncSandbox(ext_async, {"id": "sb_ext_live", "status": "active"})
    try:
        chunks: list[bytes] = []
        got_two = asyncio.Event()

        def on_stdout(chunk: bytes) -> None:
            chunks.append(chunk)
            if len(chunks) >= 2:
                got_two.set()

        exec_task = asyncio.create_task(sb_async.exec(["stream10"], on_stdout=on_stdout))
        await asyncio.wait_for(got_two.wait(), timeout=5.0)

        # Create sync wrapper over ext_async, run a real sync gRPC exec on its runner loop, then GC it!
        before_channels = session_mod._ACTIVE_GRPC_CHANNELS

        def warm_and_gc_wrapper() -> threading.Thread:
            h = Hedra(
                api_key="sk_ext_live",
                base_url="https://api.hedra.test/v3",
                sandbox_async_client=ext_async,
            )
            sb_sync = h.sandboxes.from_id("sb_ext_live")
            sync_res = sb_sync.exec(["sync-call"])
            assert sync_res.exit_code == 0
            runner, _ = h._get_sandbox_sync_bridge()
            bg = runner._thread
            assert bg is not None and bg.is_alive()
            del sb_sync, h
            gc.collect()
            bg.join(timeout=5.0)
            return bg

        bg_thread = await asyncio.to_thread(warm_and_gc_wrapper)
        assert not bg_thread.is_alive(), "sync wrapper background thread leaked after GC"
        # Runner's channel was closed on wrapper GC; only owner's active channel remains!
        assert session_mod._ACTIVE_GRPC_CHANNELS == before_channels

        # Also test explicit close_sandbox_streams() on a second wrapper that ALSO opens a gRPC channel!
        def warm_and_close_wrapper() -> None:
            h2 = Hedra(
                api_key="sk_ext_live",
                base_url="https://api.hedra.test/v3",
                sandbox_async_client=ext_async,
            )
            sb_sync2 = h2.sandboxes.from_id("sb_ext_live")
            assert sb_sync2.exec(["sync-call-2"]).exit_code == 0
            h2.close_sandbox_streams()

        await asyncio.to_thread(warm_and_close_wrapper)
        assert session_mod._ACTIVE_GRPC_CHANNELS == before_channels

        # Caller's active async exec on ext_async MUST finish all 10 chunks undisturbed,
        # AND a fresh stream on ext_async after wrapper close/GC must also succeed (no 'Event loop is closed')!
        res = await asyncio.wait_for(exec_task, timeout=5.0)
        assert res.exit_code == 0
        assert len(chunks) == 10
        res_after = await asyncio.wait_for(sb_async.exec(["after-wrapper-close"]), timeout=5.0)
        assert res_after.exit_code == 0
        assert ext_async._sandbox_session_manager is not None
        assert not ext_http.is_closed
    finally:
        await ext_async.aclose_sandbox_streams()
        await ext_http.aclose()
        await server.stop(grace=0)

    # Also verify a wrapper-only lifecycle (no owner stream) leaves _ACTIVE_GRPC_CHANNELS at exact baseline
    baseline_ch = session_mod._ACTIVE_GRPC_CHANNELS
    server2 = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server2)
    port2 = server2.add_insecure_port("127.0.0.1:0")
    await server2.start()
    addr2 = f"127.0.0.1:{port2}"

    def handler2(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sandboxes/sb_seq/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-seq",
                    "broker_url": addr2,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/sandboxes/sb_seq"):
            return httpx.Response(200, json={"id": "sb_seq", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    ext_http2 = httpx.AsyncClient(transport=httpx.MockTransport(handler2))
    ext_async2 = AsyncHedra(
        api_key="sk_seq",
        base_url="https://api.hedra.test/v3",
        httpx_client=ext_http2,
        sandbox_broker_insecure=True,
    )
    try:

        def run_two_sequential_wrappers() -> None:
            for _ in range(2):
                h = Hedra(
                    api_key="sk_seq",
                    base_url="https://api.hedra.test/v3",
                    sandbox_async_client=ext_async2,
                )
                assert h.sandboxes.from_id("sb_seq").exec(["ok"]).exit_code == 0
                h.close_sandbox_streams()

        await asyncio.to_thread(run_two_sequential_wrappers)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        assert len(ext_async2._sandbox_session_manager._channels) == 0  # type: ignore[union-attr]
        # Owner can STILL run a fresh stream on ext_async2 after both sync wrappers closed!
        sb2 = AsyncSandbox(ext_async2, {"id": "sb_seq", "status": "active"})
        assert (await asyncio.wait_for(sb2.exec(["owner-after"]), timeout=5.0)).exit_code == 0
    finally:
        await ext_async2.aclose_sandbox_streams()
        await ext_http2.aclose()
        await server2.stop(grace=0)
    assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch


# ------------------------------------------------------------------ 23. P13-spin & R13 test gaps


def test_p13_spin_all_tasks_cancel_and_sync_runner_close_do_not_spin(tmp_path: Path) -> None:
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    dest_root = str(tmp_path)
    script = f"""
import asyncio
import io
import sys
import tarfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, {src_dir!r})

from hedra.sandbox_stream import AsyncSandboxStream, SandboxStreamError, SessionCredentials
from hedra.sandbox_stream import stream as stream_mod
from hedra.sandbox_stream.session import AsyncSandboxSessionManager
from hedra.sandbox_stream.sync import _SyncLoopRunner


async def main() -> None:
    tmp_path = Path({dest_root!r})
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        info = tarfile.TarInfo("pkg/a.txt")
        data = b"spin-test"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    full_tar = tar_buf.getvalue()

    async def mint(_sb, _rep):
        return SessionCredentials(
            token="tok-spin",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_spin")

    entered_copy = threading.Event()
    release_copy = threading.Event()
    extractor_done = threading.Event()
    exec_returned = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj
    orig_extract_tar = stream_mod._extract_tar

    def slow_copy(fsrc, fdst, length=0):
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    def tracked_extract_tar(*args, **kwargs):
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    stream_mod.shutil.copyfileobj = slow_copy
    stream_mod._extract_tar = tracked_extract_tar

    async def fake_exec(argv, *, on_stdout=None, on_stderr=None, **kwargs):
        assert on_stdout is not None
        await on_stdout(full_tar)
        exec_returned.set()
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = fake_exec
    dest = tmp_path / "dest_all_tasks"
    cp_task = asyncio.create_task(stream.cp_from("/pkg", dest, compress=False))

    for _ in range(100):
        if entered_copy.is_set() and exec_returned.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered_copy.is_set() and exec_returned.is_set()
    await asyncio.sleep(0.05)

    # 1. Cancel every task in asyncio.all_tasks() (simulating asyncio.run shutdown / _drain_loop)
    cpu_before = time.process_time()
    me = asyncio.current_task()
    for t in list(asyncio.all_tasks()):
        if t is not me:
            t.cancel()
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.02)
        ticks += 1
    assert ticks == 5
    assert not cp_task.done()
    assert time.process_time() - cpu_before < 0.5, "event loop spun at 100% CPU after all_tasks() cancel"

    release_copy.set()
    try:
        await asyncio.wait_for(cp_task, timeout=5.0)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("expected CancelledError")
    assert extractor_done.is_set()

    # 2. Sync runner.close() (_drain_loop cancels every task) finishes promptly once extractor exits
    entered_copy.clear()
    release_copy.clear()
    extractor_done.clear()
    exec_returned.clear()
    runner = _SyncLoopRunner()
    dest_sync = tmp_path / "dest_sync_close"

    def run_sync_cp():
        try:
            runner.run(stream.cp_from("/pkg", dest_sync, compress=False))
        except SandboxStreamError:
            pass
        else:
            raise AssertionError("expected SandboxStreamError on runner.close()")

    cp_thread = threading.Thread(target=run_sync_cp)
    cp_thread.start()
    assert await asyncio.to_thread(entered_copy.wait, 5.0)
    assert await asyncio.to_thread(exec_returned.wait, 5.0)
    await asyncio.sleep(0.05)

    def release_soon():
        time.sleep(0.15)
        release_copy.set()

    rel_thread = threading.Thread(target=release_soon)
    rel_thread.start()
    t0 = time.monotonic()
    await asyncio.to_thread(runner.close)
    elapsed = time.monotonic() - t0
    cp_thread.join(timeout=5.0)
    rel_thread.join(timeout=5.0)
    assert elapsed < 3.0, f"runner.close() stalled for {{elapsed:.2f}}s (expected < 3s)"
    assert not cp_thread.is_alive()
    assert extractor_done.is_set()


asyncio.run(main())
"""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"cp_from cancellation spin probe timed out after 20s: stdout={exc.stdout!r} stderr={exc.stderr!r}")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


async def test_r13_keyboard_interrupt_skip_and_b17_b19_session_loop_hygiene(
    tmp_path: Path,
) -> None:
    from hedra.sandbox_stream.filesystem import AsyncSandboxFile

    # 1. KeyboardInterrupt skips exit flush (does not partially overwrite remote file)
    writes: list[bytes] = []

    class _RecFs:
        async def write_bytes(self, _path: str, data: bytes, **kwargs: Any) -> Any:
            writes.append(bytes(data))
            return None

    with pytest.raises(KeyboardInterrupt):
        async with AsyncSandboxFile(_RecFs(), "/ki.bin", "wb") as fki:  # type: ignore[arg-type]
            await fki.write(b"PARTIAL")
            raise KeyboardInterrupt()
    assert writes == []
    assert fki.closed is True

    # 2. B17 & B19: owner's aclose_sandbox_streams() leaves live wrapper channel alone AND
    #    keeps _ACTIVE_GRPC_CHANNELS accurate; wrapper close later decrements retired manager to 0!
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sandboxes/sb_b17/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-b17",
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/sandboxes/sb_b17"):
            return httpx.Response(200, json={"id": "sb_b17", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    baseline_ch = session_mod._ACTIVE_GRPC_CHANNELS
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ext_async = AsyncHedra(
        api_key="sk_b17",
        base_url="https://api.hedra.test/v3",
        httpx_client=ext_http,
        sandbox_broker_insecure=True,
    )
    h = Hedra(api_key="sk_b17", base_url="https://api.hedra.test/v3", sandbox_async_client=ext_async)
    try:
        # Open one channel on owner's loop AND one channel on wrapper's runner loop
        sb_owner = AsyncSandbox(ext_async, {"id": "sb_b17", "status": "active"})
        assert (await sb_owner.exec(["owner"])).exit_code == 0
        await asyncio.to_thread(lambda: h.sandboxes.from_id("sb_b17").exec(["wrapper"]))
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 2

        # Owner calls aclose_sandbox_streams() while wrapper is still alive:
        # ONLY owner's channel is closed; wrapper's channel stays counted (+1)!
        await ext_async.aclose_sandbox_streams()
        assert ext_async._sandbox_session_manager is None
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

        # Wrapper closes -> closes its channel on the retired manager -> back to exact baseline!
        await asyncio.to_thread(h.close_sandbox_streams)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        assert ext_async._retired_active_session_managers == set()
        del sb_owner
        gc.collect()
        assert len(ext_async._retired_sandbox_session_managers) == 0
    finally:
        await asyncio.to_thread(h.close_sandbox_streams)
        await ext_async.aclose_sandbox_streams()
        await ext_http.aclose()

    # 3. B19 + closed-loop un-count: both _drop_closed_loop_channels() and aclose() decrement closed loops
    async def mint_loop(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-loop",
            broker_url=addr,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint_loop, insecure=True)

    def run_many_short_loops() -> None:
        for _ in range(10):

            async def one_call() -> None:
                ch, _ = await mgr.get_session("sb_loop", 0)
                assert ch is not None

            asyncio.run(one_call())

    mgr_direct_aclose = AsyncSandboxSessionManager(mint_loop, insecure=True)

    def run_one_short_loop() -> None:
        async def one_call() -> None:
            ch, _ = await mgr_direct_aclose.get_session("sb_loop_aclose", 0)
            assert ch is not None

        asyncio.run(one_call())

    try:
        await asyncio.to_thread(run_many_short_loops)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1
        mgr._drop_closed_loop_channels()
        assert len(mgr._channels) == 0
        assert len(mgr._key_locks) == 0
        assert len(mgr._lock_loops) == 0
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch

        # Calling aclose() directly (without _drop_closed_loop_channels first) must also un-count closed loops.
        await asyncio.to_thread(run_one_short_loop)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1
        await mgr_direct_aclose.aclose()
        assert len(mgr_direct_aclose._channels) == 0
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
    finally:
        await mgr.aclose()
        await mgr_direct_aclose.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 24. Blob cp_from guards & B21 executor shutdown


async def test_blob_cp_from_guards_and_b21_executor_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"v1-a"), ("pkg/b.txt", b"v1-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()
    gz_tar = gzip.compress(raw_tar)

    class _YieldOnceStream(httpx.AsyncByteStream):
        def __init__(
            self,
            payload: bytes,
            finished: threading.Event,
            hold_after_yield: asyncio.Event | None = None,
        ) -> None:
            self._payload = payload
            self._finished = finished
            self._hold_after_yield = hold_after_yield

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self._payload
            if self._hold_after_yield is not None:
                await self._hold_after_yield.wait()
            self._finished.set()

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/sandboxes/sb_blob/transfers"):
            return httpx.Response(
                201,
                json={"upload_url": "https://blob.test/up", "download_url": "https://blob.test/down"},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    real_async_client = httpx.AsyncClient
    dl_finished = threading.Event()
    blob_hold_event: list[asyncio.Event | None] = [None]
    blob_payload: list[bytes] = [gz_tar]

    def blob_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.test":
            return httpx.Response(200, stream=_YieldOnceStream(blob_payload[0], dl_finished, blob_hold_event[0]))
        return api_handler(request)

    def make_sandbox() -> tuple[httpx.AsyncClient, AsyncSandbox]:
        api_http = real_async_client(transport=httpx.MockTransport(api_handler))
        client = AsyncHedra(api_key="sk_blob", base_url="https://api.hedra.test/v3", httpx_client=api_http)
        sb = AsyncSandbox(client, {"id": "sb_blob", "status": "active"})

        async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
            return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

        sb._stream = client.sandbox_stream("sb_blob")
        sb._stream.exec = ok_exec  # type: ignore[method-assign]
        return api_http, sb

    def patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(blob_handler))
        return real_async_client(*args, **kwargs)

    orig_copy = stream_mod.shutil.copyfileobj
    orig_extract_tar = sandbox_mod._extract_tar
    orig_put_queue_item = sandbox_mod._put_queue_item

    api_http, sb = make_sandbox()
    monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_async_client)
    try:
        # 1. `completed` guard: slow first file waits until download finishes so `finally` runs before b.txt.
        #    Dropping `completed = True` aborts b.txt and still returns True.
        first_file_done = False

        def wait_for_dl_then_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
            nonlocal first_file_done
            if not first_file_done:
                first_file_done = True
                dl_finished.wait(timeout=5.0)
                time.sleep(0.03)
            orig_copy(fsrc, fdst, length)

        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", wait_for_dl_then_copy)
        dest_ok = tmp_path / "blob_ok"
        ok = await sb._try_blob_cp_from("/pkg", dest_ok)
        assert ok is True
        assert (dest_ok / "a.txt").read_bytes() == b"v1-a"
        assert (dest_ok / "b.txt").read_bytes() == b"v1-b"

        # 2. Shield/wait loop, all_tasks() no-spin, cancel re-raise, and cancel_extract.set() on blob path
        dl_finished.clear()
        entered_copy = threading.Event()
        release_copy = threading.Event()
        extractor_done = threading.Event()

        def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            orig_copy(fsrc, fdst, length)

        def tracked_extract(*args: Any, **kwargs: Any) -> None:
            try:
                orig_extract_tar(*args, **kwargs)
            finally:
                extractor_done.set()

        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
        monkeypatch.setattr(sandbox_mod, "_extract_tar", tracked_extract)

        dest_cancel = tmp_path / "blob_cancel"
        blob_task = asyncio.create_task(sb._try_blob_cp_from("/pkg", dest_cancel))
        for _ in range(100):
            if entered_copy.is_set() and dl_finished.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_copy.is_set() and dl_finished.is_set()
        await asyncio.sleep(0.05)

        blob_task.cancel()
        await asyncio.sleep(0.03)
        assert not blob_task.done()
        assert not extractor_done.is_set()

        cpu_before = time.process_time()
        me = asyncio.current_task()
        for t in list(asyncio.all_tasks()):
            if t is not me:
                t.cancel()
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0.02)
            ticks += 1
        assert ticks == 5
        assert not blob_task.done()
        assert not extractor_done.is_set()
        assert time.process_time() - cpu_before < 0.5

        release_copy.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(blob_task, timeout=5.0)
        assert extractor_done.is_set()
        assert not (dest_cancel / "b.txt").exists()

        # 3. `raise put_exc` guard on blob path
        dl_finished.clear()
        extractor_done.clear()
        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", orig_copy)

        async def fail_put_none(q: Any, item: Any, **kwargs: Any) -> bool:
            if item is None:
                raise RuntimeError("blob-put-none-boom")
            return await orig_put_queue_item(q, item, **kwargs)

        monkeypatch.setattr(sandbox_mod, "_put_queue_item", fail_put_none)
        dest_put_exc = tmp_path / "blob_put_exc"
        with pytest.raises(RuntimeError, match="blob-put-none-boom"):
            await sb._try_blob_cp_from("/pkg", dest_put_exc)
        assert extractor_done.is_set()

        # 4. B21: default executor shut down while extractor is alive must still wait and preserve real error
        monkeypatch.setattr(sandbox_mod, "_put_queue_item", orig_put_queue_item)
        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
        monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract)

        def run_b21_stream_and_blob_isolated() -> None:
            # 4a. stream.cp_from with default executor shut down before exec error hits finally
            async def probe_stream() -> None:
                loop = asyncio.get_running_loop()
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                loop.set_default_executor(pool)
                entered_copy.clear()
                release_copy.clear()
                extractor_done.clear()
                fail_now = asyncio.Event()

                async def mint_b21(_sb: str, _rep: int) -> SessionCredentials:
                    return SessionCredentials(
                        token="tok-b21",
                        broker_url="127.0.0.1:1",
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                    )

                mgr = AsyncSandboxSessionManager(mint_b21, insecure=True)
                s = AsyncSandboxStream(mgr, "sb_b21")

                async def failing_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
                    assert on_stdout is not None
                    await on_stdout(raw_tar)
                    await fail_now.wait()
                    raise SandboxStreamError("unavailable", "real-stream-err")

                s.exec = failing_exec  # type: ignore[method-assign]
                task = asyncio.create_task(s.cp_from("/pkg", tmp_path / "b21_stream", compress=False))
                for _ in range(100):
                    if entered_copy.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert entered_copy.is_set()
                pool.shutdown(wait=False, cancel_futures=True)
                fail_now.set()
                await asyncio.sleep(0.05)
                assert not task.done(), "cp_from must wait for extractor even after default executor shutdown"
                assert not extractor_done.is_set()
                release_copy.set()
                with pytest.raises(SandboxStreamError, match="real-stream-err"):
                    await asyncio.wait_for(task, timeout=5.0)
                assert extractor_done.is_set()

            # 4b. sandbox._try_blob_cp_from with default executor shut down before cancel enters finally
            async def probe_blob() -> None:
                loop = asyncio.get_running_loop()
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                loop.set_default_executor(pool)
                dl_finished.clear()
                entered_copy.clear()
                release_copy.clear()
                extractor_done.clear()
                blob_payload[0] = raw_tar + (bytes(65536))
                blob_hold_event[0] = asyncio.Event()
                b21_http, b21_sb = make_sandbox()
                try:
                    task = asyncio.create_task(b21_sb._try_blob_cp_from("/pkg", tmp_path / "b21_blob"))
                    for _ in range(100):
                        if entered_copy.is_set():
                            break
                        await asyncio.sleep(0.01)
                    assert entered_copy.is_set()
                    pool.shutdown(wait=False, cancel_futures=True)
                    task.cancel()
                    await asyncio.sleep(0.05)
                    assert not task.done(), "blob cp_from must wait for extractor even after default executor shutdown"
                    assert not extractor_done.is_set()
                    release_copy.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=5.0)
                    assert extractor_done.is_set()
                finally:
                    blob_hold_event[0] = None
                    blob_payload[0] = gz_tar
                    await b21_http.aclose()

            asyncio.run(probe_stream())
            asyncio.run(probe_blob())

        await asyncio.to_thread(run_b21_stream_and_blob_isolated)
    finally:
        await api_http.aclose()


# ------------------------------------------------------------------ 25. R13 gaps: put(None) cancel abort, put_exc, per-loop locks


async def test_r13_gaps_cp_from_put_none_abort_and_put_exc_and_per_loop_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"v1-a"), ("pkg/b.txt", b"v1-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    full_tar = tar_buf.getvalue()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-r13gaps",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_r13gaps")

    entered_copy = threading.Event()
    release_copy = threading.Event()
    extractor_done = threading.Event()
    put_none_entered = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj
    orig_extract_tar = stream_mod._extract_tar
    orig_put_queue_item = stream_mod._put_queue_item

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    def tracked_extract(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    # 1. `_abort_queue()` after a cancelled `put(None)` on a full queue must abort buffered b.txt
    async def tracked_put_queue_item(q: Any, item: Any, **kwargs: Any) -> bool:
        if item is None:
            put_none_entered.set()
        return await orig_put_queue_item(q, item, **kwargs)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
    monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract)
    monkeypatch.setattr(stream_mod, "_put_queue_item", tracked_put_queue_item)

    async def full_queue_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
        assert on_stdout is not None
        await on_stdout(full_tar)
        for _ in range(100):
            if entered_copy.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_copy.is_set()
        # Fill recv_q to maxsize=_QUEUE_DEPTH so `_put_queue_item(recv_q, None)` waits.
        for _ in range(stream_mod._QUEUE_DEPTH):
            await on_stdout(b"Z" * 16)
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = full_queue_exec  # type: ignore[method-assign]
    dest_full = tmp_path / "dest_full_put_none"
    cp_task = asyncio.create_task(stream.cp_from("/pkg", dest_full, compress=False))
    for _ in range(100):
        if put_none_entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert put_none_entered.is_set()
    await asyncio.sleep(0.03)

    # Cancel ONCE while blocked putting None; without `_abort_queue()` here, b.txt would still extract!
    cp_task.cancel()
    await asyncio.sleep(0.03)
    assert not cp_task.done()
    release_copy.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cp_task, timeout=5.0)
    assert extractor_done.is_set()
    assert not (dest_full / "b.txt").exists()

    # 2. `raise put_exc` in stream.cp_from
    extractor_done.clear()
    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", orig_copy)

    async def fail_put_none(q: Any, item: Any, **kwargs: Any) -> bool:
        if item is None:
            raise RuntimeError("stream-put-none-boom")
        return await orig_put_queue_item(q, item, **kwargs)

    async def ok_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
        assert on_stdout is not None
        await on_stdout(full_tar)
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(stream_mod, "_put_queue_item", fail_put_none)
    stream.exec = ok_exec  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="stream-put-none-boom"):
        await stream.cp_from("/pkg", tmp_path / "dest_put_exc", compress=False)
    assert extractor_done.is_set()

    # 3. Per-loop lock keys in AsyncSandboxSessionManager._lock_for
    loop_a = asyncio.get_running_loop()
    mgr_locks = AsyncSandboxSessionManager(mint, insecure=True)
    lock_a = mgr_locks._lock_for(("sb_lock", 0))
    loop_b_info: dict[str, Any] = {}

    def run_on_loop_b() -> None:
        async def work() -> None:
            loop_b = asyncio.get_running_loop()
            lock_b = mgr_locks._lock_for(("sb_lock", 0))
            loop_b_info["loop_id"] = id(loop_b)
            loop_b_info["lock"] = lock_b
            # Must not block on loop_a's held lock or raise "bound to a different event loop"
            ch, creds = await asyncio.wait_for(mgr_locks.get_session("sb_lock", 0), timeout=2.0)
            assert ch is not None and creds.token == "tok-r13gaps"
            await mgr_locks.aclose_for_loop(loop_b)

        asyncio.run(work())

    try:
        async with lock_a:
            await asyncio.to_thread(run_on_loop_b)
        assert loop_b_info["lock"] is not lock_a
        assert (("sb_lock", 0), id(loop_a)) in mgr_locks._key_locks
        assert (("sb_lock", 0), loop_b_info["loop_id"]) not in mgr_locks._key_locks
    finally:
        await mgr_locks.aclose()


# ------------------------------------------------------------------ 26. B17r: always retire manager (WeakSet) + owner-loop close


async def test_b17r_always_retire_manager_weakset_and_owner_loop_close() -> None:
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sandboxes/sb_b17r/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-b17r",
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/sandboxes/sb_b17r"):
            return httpx.Response(200, json={"id": "sb_b17r", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    baseline_ch = session_mod._ACTIVE_GRPC_CHANNELS
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ext_async = AsyncHedra(
        api_key="sk_b17r",
        base_url="https://api.hedra.test/v3",
        httpx_client=ext_http,
        sandbox_broker_insecure=True,
    )
    h = Hedra(api_key="sk_b17r", base_url="https://api.hedra.test/v3", sandbox_async_client=ext_async)
    try:
        # Part 1: wrapper handle bound to manager BEFORE owner aclose (0 channels yet) opens one later
        sb_holder: list[Any] = []

        def bind_wrapper_without_channel() -> None:
            sb_w = h.sandboxes.from_id("sb_b17r")
            _ = sb_w.fs  # binds manager without opening a gRPC channel yet
            sb_holder.append(sb_w)

        await asyncio.to_thread(bind_wrapper_without_channel)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch

        await ext_async.aclose_sandbox_streams()
        assert ext_async._sandbox_session_manager is None
        assert len(ext_async._retired_sandbox_session_managers) == 1

        def use_then_drop_wrapper_handle() -> None:
            sb_w = sb_holder.pop()
            assert sb_w.exec(["late-wrapper"]).exit_code == 0
            del sb_w
            gc.collect()

        await asyncio.to_thread(use_then_drop_wrapper_handle)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

        # Wrapper close finds the retired manager even after handle GC and closes its channel!
        await asyncio.to_thread(h.close_sandbox_streams)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        assert ext_async._retired_active_session_managers == set()
        gc.collect()
        assert len(ext_async._retired_sandbox_session_managers) == 0

        # Part 2: owner handle bound to retired manager opens a channel on owner's loop later;
        # a subsequent owner aclose_sandbox_streams() closes it via aclose_for_loop on retired managers.
        sb_owner = AsyncSandbox(ext_async, {"id": "sb_b17r", "status": "active"})
        assert sb_owner.fs is not None  # binds new manager without leaving a local reference
        await ext_async.aclose_sandbox_streams()
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch

        assert (await sb_owner.exec(["late-owner"])).exit_code == 0
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

        await ext_async.aclose_sandbox_streams()
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        assert ext_async._retired_active_session_managers == set()
        del sb_owner
        gc.collect()
        assert len(ext_async._retired_sandbox_session_managers) == 0
    finally:
        await asyncio.to_thread(h.close_sandbox_streams)
        await ext_async.aclose_sandbox_streams()
        await ext_http.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 27. B20r: concurrent package vs client hook imports


def test_b20r_concurrent_package_and_client_hook_imports_do_not_deadlock() -> None:
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    # 1. Direct two-thread hook-vs-hook race (t4 then t3) catches hooks directly importing
    #    submodules concurrently without going through the top-level package.
    hook_race_script = f"""
import sys
import threading

sys.path.insert(0, {src_dir!r})

from hedra import AsyncHedra, Hedra

assert "hedra.sandbox_stream" not in sys.modules
a = AsyncHedra(api_key="k")
h = Hedra(api_key="k")
barrier = threading.Barrier(2)
errors = []

def run(fn):
    try:
        barrier.wait(timeout=5.0)
        fn()
    except BaseException as exc:
        errors.append(exc)

def t3():
    assert a.sandbox_stream("sb_1") is not None

def t4():
    assert h.sandboxes is not None

threads = [
    threading.Thread(target=run, args=(t4,)),
    threading.Thread(target=run, args=(t3,)),
]
for t in threads:
    t.start()
for t in threads:
    t.join(timeout=10.0)
    assert not t.is_alive(), "concurrent hook import deadlocked"
assert not errors, f"errors={{errors!r}}"
"""
    for _ in range(3):
        proc = subprocess.run(
            [sys.executable, "-c", hook_race_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"hook-vs-hook\nstdout={proc.stdout}\nstderr={proc.stderr}"

    # 2. Deterministic package-vs-hook AB-BA probe: pause in the package loader's create_module,
    #    while the package thread holds _ModuleLock('hedra.sandbox_stream') and the package is not
    #    in sys.modules yet, then invoke each client hook from a second thread. Any hook that
    #    imports a submodule directly acquires _ModuleLock(submodule) first and deadlocks
    #    against __init__.py even if wrapped in an extra lock.
    pkg_vs_hook_cases = (
        (
            "from hedra.sandbox_stream import AsyncSandbox; assert AsyncSandbox is not None",
            "assert h.sandboxes is not None",
        ),
        (
            "from hedra import AsyncSandbox; assert AsyncSandbox is not None",
            'assert a.sandbox_stream("sb_1") is not None',
        ),
        (
            "import hedra.sandbox_stream",
            "assert a.sandboxes is not None",
        ),
        (
            "from hedra import Sandbox; assert Sandbox is not None",
            "h._get_sandbox_sync_bridge(); h.close_sandbox_streams()",
        ),
    )
    for pkg_stmt, hook_stmt in pkg_vs_hook_cases:
        pkg_race_script = f"""
import sys
import threading
import time
from importlib.machinery import PathFinder

sys.path.insert(0, {src_dir!r})

from hedra import AsyncHedra, Hedra

assert "hedra.sandbox_stream" not in sys.modules
a = AsyncHedra(api_key="k")
h = Hedra(api_key="k")
pkg_locked = threading.Event()
errors = []

class _PauseOnSandboxStream:
    def find_spec(self, fullname, path, target=None):
        if fullname != "hedra.sandbox_stream":
            return None
        spec = PathFinder.find_spec(fullname, path)
        create_module = spec.loader.create_module

        def paused_create_module(spec):
            pkg_locked.set()
            time.sleep(0.2)
            return create_module(spec)

        spec.loader.create_module = paused_create_module
        return spec

sys.meta_path.insert(0, _PauseOnSandboxStream())

def run_pkg():
    try:
        {pkg_stmt}
    except BaseException as exc:
        errors.append(exc)

def run_hook():
    try:
        assert pkg_locked.wait(timeout=5.0)
        {hook_stmt}
    except BaseException as exc:
        errors.append(exc)

t_pkg = threading.Thread(target=run_pkg)
t_hook = threading.Thread(target=run_hook)
t_hook.start()
t_pkg.start()
t_pkg.join(timeout=10.0)
t_hook.join(timeout=10.0)
assert not t_pkg.is_alive() and not t_hook.is_alive(), "concurrent package vs hook import deadlocked"
assert not errors, f"errors={{errors!r}}"
"""
        proc = subprocess.run(
            [sys.executable, "-c", pkg_race_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"pkg-vs-hook ({hook_stmt})\nstdout={proc.stdout}\nstderr={proc.stderr}"


# ------------------------------------------------------------------ 28. Extractor wait exponential backoff


async def test_cp_from_extractor_wait_uses_exponential_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    # 1. Verify _wait_for_extractor starts at 0.5 ms and doubles up to 10 ms
    recorded_delays: list[float] = []
    release_thread = threading.Event()
    orig_sleep = stream_mod.asyncio.sleep

    async def recording_sleep(delay: float, *args: Any, **kwargs: Any) -> Any:
        recorded_delays.append(delay)
        if len(recorded_delays) >= 7:
            release_thread.set()
        await orig_sleep(0)

    worker = threading.Thread(target=lambda: release_thread.wait(timeout=5.0), daemon=True)
    worker.start()
    monkeypatch.setattr(stream_mod.asyncio, "sleep", recording_sleep)
    try:
        cancel_exc = await stream_mod._wait_for_extractor(worker, lambda: None)
    finally:
        release_thread.set()
        worker.join(timeout=5.0)
    assert cancel_exc is None
    assert recorded_delays[:7] == [0.0005, 0.001, 0.002, 0.004, 0.008, 0.01, 0.01]

    # 2. Fast cp_from does not sleep for a fixed 10 ms poll interval
    fast_delays: list[float] = []

    async def fast_recording_sleep(delay: float, *args: Any, **kwargs: Any) -> Any:
        fast_delays.append(delay)
        await orig_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(stream_mod.asyncio, "sleep", fast_recording_sleep)
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        info = tarfile.TarInfo("pkg/a.txt")
        data = b"fast"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-backoff",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_backoff")

    async def fast_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
        assert on_stdout is not None
        await on_stdout(raw_tar)
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = fast_exec  # type: ignore[method-assign]
    dest = tmp_path / "fast_dest"
    await stream.cp_from("/pkg", dest, compress=False)
    assert (dest / "a.txt").read_bytes() == b"fast"
    if fast_delays:
        assert fast_delays[0] == 0.0005


# ------------------------------------------------------------------ 29. Session manager close order on cancel & retired generation bump


async def test_aclose_sandbox_streams_closes_current_before_retired_on_cancel_and_bumps_retired_generation() -> None:
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    mint_started = asyncio.Event()
    mint_release = asyncio.Event()
    retired_close_gate = asyncio.Event()
    gate_next_mint = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-close-order",
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    baseline_ch = session_mod._ACTIVE_GRPC_CHANNELS
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncHedra(
        api_key="sk_order",
        base_url="https://api.hedra.test/v3",
        httpx_client=http_client,
        sandbox_broker_insecure=True,
    )
    try:
        # Part 1: cancelling aclose_sandbox_streams during a retired manager's channel close
        # must NOT leave the current manager's channel open.
        sb_old = AsyncSandbox(client, {"id": "sb_old", "status": "active"})
        assert sb_old.fs is not None  # binds retired manager M1
        mgr_retired = client._sandbox_session_manager
        assert mgr_retired is not None
        await client.aclose_sandbox_streams()
        assert client._sandbox_session_manager is None

        # Re-open a channel on retired M1 via sb_old, AND open a channel on new current M2.
        assert (await sb_old.exec(["old"])).exit_code == 0
        sb_cur = AsyncSandbox(client, {"id": "sb_cur", "status": "active"})
        assert (await sb_cur.exec(["cur"])).exit_code == 0
        mgr_current = client._sandbox_session_manager
        assert mgr_current is not None and mgr_current is not mgr_retired
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 2

        retired_close_started = asyncio.Event()
        current_close_finished = asyncio.Event()

        retired_ch = next(iter(mgr_retired._channels.values()))
        orig_retired_close = retired_ch.close

        async def slow_retired_close(grace: Any = None) -> None:
            retired_close_started.set()
            try:
                await retired_close_gate.wait()
            finally:
                await orig_retired_close(grace=grace)

        current_ch = next(iter(mgr_current._channels.values()))
        orig_current_close = current_ch.close

        async def tracked_current_close(grace: Any = None) -> None:
            await orig_current_close(grace=grace)
            current_close_finished.set()

        retired_ch.close = slow_retired_close  # type: ignore[method-assign]
        current_ch.close = tracked_current_close  # type: ignore[method-assign]

        close_task = asyncio.create_task(client.aclose_sandbox_streams())
        await asyncio.wait_for(retired_close_started.wait(), timeout=5.0)
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task

        assert current_close_finished.is_set(), "current manager channel must close before retired manager blocks"
        assert len(mgr_current._channels) == 0
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        retired_close_gate.set()

        # Part 2: retired manager bumps _close_generation during aclose_sandbox_streams(),
        # preventing an in-flight mint on an old handle from opening a channel after aclose returns.
        sb_mint = AsyncSandbox(client, {"id": "sb_mint", "status": "active"})
        assert sb_mint.fs is not None  # binds manager M3
        mgr_mint = client._sandbox_session_manager
        assert mgr_mint is not None
        await client.aclose_sandbox_streams()
        assert client._sandbox_session_manager is None

        orig_mint = mgr_mint._mint_session

        async def gated_mint(sandbox: str, replica: int, scopes: Any = None) -> SessionCredentials:
            if gate_next_mint:
                mint_started.set()
                await mint_release.wait()
            return await orig_mint(sandbox, replica, scopes)

        mgr_mint._mint_session = gated_mint
        gate_next_mint = True

        mint_task = asyncio.create_task(mgr_mint.get_session("sb_mint", 0))
        await asyncio.wait_for(mint_started.wait(), timeout=5.0)

        # Second aclose closes retired mgr_mint and must bump its _close_generation.
        await client.aclose_sandbox_streams()
        mint_release.set()

        with pytest.raises(SandboxStreamError) as exc_info:
            await asyncio.wait_for(mint_task, timeout=5.0)
        assert exc_info.value.code == "cancelled"
        assert len(mgr_mint._channels) == 0
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
    finally:
        mint_release.set()
        retired_close_gate.set()
        await client.aclose_sandbox_streams()
        await http_client.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 30. cp_from executor shutdown success & anyio cancel scope


async def test_cp_from_shutdown_executor_success_and_anyio_cancel_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"ok-a"), ("pkg/b.txt", b"ok-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()
    gz_tar = gzip.compress(raw_tar)

    class _StreamBytes(httpx.AsyncByteStream):
        def __init__(self, payload: bytes, before_end: Any = None) -> None:
            self._payload = payload
            self._before_end = before_end

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self._payload
            if self._before_end is not None:
                await self._before_end()

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            return httpx.Response(
                201,
                json={"upload_url": "https://blob-ok.test/up", "download_url": "https://blob-ok.test/down"},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    real_async_client = httpx.AsyncClient

    # 1. Success path with default executor shut down must succeed on both stream and blob cp_from
    def run_shutdown_executor_success() -> None:
        async def probe_stream_success() -> None:
            loop = asyncio.get_running_loop()
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(pool)

            async def mint(_sb: str, _rep: int) -> SessionCredentials:
                return SessionCredentials(
                    token="tok-sd",
                    broker_url="127.0.0.1:1",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )

            mgr = AsyncSandboxSessionManager(mint, insecure=True)
            s = AsyncSandboxStream(mgr, "sb_sd")

            async def ok_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
                assert on_stdout is not None
                await on_stdout(raw_tar)
                pool.shutdown(wait=False, cancel_futures=True)
                return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

            s.exec = ok_exec  # type: ignore[method-assign]
            dest = tmp_path / "sd_stream_ok"
            await s.cp_from("/pkg", dest, compress=False)
            assert (dest / "a.txt").read_bytes() == b"ok-a"
            assert (dest / "b.txt").read_bytes() == b"ok-b"

        async def probe_blob_success() -> None:
            loop = asyncio.get_running_loop()
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(pool)

            async def shutdown_before_end() -> None:
                pool.shutdown(wait=False, cancel_futures=True)

            def blob_handler(request: httpx.Request) -> httpx.Response:
                if request.url.host == "blob-ok.test":
                    return httpx.Response(200, stream=_StreamBytes(gz_tar, before_end=shutdown_before_end))
                return api_handler(request)

            def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
                kwargs.setdefault("transport", httpx.MockTransport(blob_handler))
                return real_async_client(*args, **kwargs)

            orig_client_cls = sandbox_mod.httpx.AsyncClient
            setattr(sandbox_mod.httpx, "AsyncClient", patched_client)
            api_http = real_async_client(transport=httpx.MockTransport(api_handler))
            try:
                client = AsyncHedra(api_key="sk_sd", base_url="https://api.hedra.test/v3", httpx_client=api_http)
                sb = AsyncSandbox(client, {"id": "sb_sd_blob", "status": "active"})

                async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
                    return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

                sb._stream = client.sandbox_stream("sb_sd_blob")
                sb._stream.exec = ok_exec  # type: ignore[method-assign]
                dest = tmp_path / "sd_blob_ok"
                assert await sb._try_blob_cp_from("/pkg", dest) is True
                assert (dest / "a.txt").read_bytes() == b"ok-a"
                assert (dest / "b.txt").read_bytes() == b"ok-b"
            finally:
                setattr(sandbox_mod.httpx, "AsyncClient", orig_client_cls)
                await api_http.aclose()

        asyncio.run(probe_stream_success())
        asyncio.run(probe_blob_success())

    await asyncio.to_thread(run_shutdown_executor_success)

    # 2. anyio.move_on_after cancelling during extractor wait must recognize CancelledError and not let it escape
    orig_copy = stream_mod.shutil.copyfileobj
    orig_stream_extract = stream_mod._extract_tar
    orig_blob_extract = sandbox_mod._extract_tar

    for mode in ("stream", "blob"):
        entered_copy = threading.Event()
        release_copy = threading.Event()
        extractor_done = threading.Event()

        def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            orig_copy(fsrc, fdst, length)

        def tracked_extract(*args: Any, **kwargs: Any) -> None:
            try:
                orig_stream_extract(*args, **kwargs)
            finally:
                extractor_done.set()

        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
        monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract)
        monkeypatch.setattr(sandbox_mod, "_extract_tar", tracked_extract)

        def release_after_cancel() -> None:
            entered_copy.wait(timeout=5.0)
            time.sleep(0.12)
            release_copy.set()

        releaser = threading.Thread(target=release_after_cancel, daemon=True)
        releaser.start()

        dest_anyio = tmp_path / f"anyio_{mode}"
        if mode == "stream":

            async def mint_anyio(_sb: str, _rep: int) -> SessionCredentials:
                return SessionCredentials(
                    token="tok-anyio",
                    broker_url="127.0.0.1:1",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )

            mgr = AsyncSandboxSessionManager(mint_anyio, insecure=True)
            s = AsyncSandboxStream(mgr, "sb_anyio")

            async def fast_exec(argv: Any, *, on_stdout: Any = None, **kwargs: Any) -> Any:
                assert on_stdout is not None
                await on_stdout(raw_tar)
                return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

            s.exec = fast_exec  # type: ignore[method-assign]
            with anyio.move_on_after(0.05) as scope:
                await s.cp_from("/pkg", dest_anyio, compress=False)
        else:

            def blob_handler_anyio(request: httpx.Request) -> httpx.Response:
                if request.url.host == "blob-ok.test":
                    return httpx.Response(200, stream=_StreamBytes(raw_tar))
                return api_handler(request)

            def patched_client_anyio(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
                kwargs.setdefault("transport", httpx.MockTransport(blob_handler_anyio))
                return real_async_client(*args, **kwargs)

            monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_client_anyio)
            api_http = real_async_client(transport=httpx.MockTransport(api_handler))
            try:
                client = AsyncHedra(api_key="sk_anyio", base_url="https://api.hedra.test/v3", httpx_client=api_http)
                sb = AsyncSandbox(client, {"id": "sb_anyio_blob", "status": "active"})

                async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
                    return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

                sb._stream = client.sandbox_stream("sb_anyio_blob")
                sb._stream.exec = ok_exec  # type: ignore[method-assign]
                with anyio.move_on_after(0.05) as scope:
                    await sb._try_blob_cp_from("/pkg", dest_anyio)
            finally:
                await api_http.aclose()

        releaser.join(timeout=5.0)
        assert scope.cancelled_caught is True, f"anyio.move_on_after did not catch cancel on {mode} path"
        assert extractor_done.is_set()
        assert not (dest_anyio / "b.txt").exists()

    monkeypatch.setattr(stream_mod, "_extract_tar", orig_stream_extract)
    monkeypatch.setattr(sandbox_mod, "_extract_tar", orig_blob_extract)


# ------------------------------------------------------------------ 31. Blob put(None) cancel abort, retired-active GC, retired close_other_loops


async def test_blob_cp_from_put_none_cancel_aborts_queue_and_retired_manager_gc_and_close_other_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    # 1. Blob path: cancelling once while putting None on a full queue must abort buffered b.txt
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        for name, data in (("pkg/a.txt", b"v1-a"), ("pkg/b.txt", b"v1-b")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    full_tar = tar_buf.getvalue()

    entered_copy = threading.Event()
    release_copy = threading.Event()
    extractor_done = threading.Event()
    put_none_entered = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj
    orig_extract_tar = sandbox_mod._extract_tar
    orig_put_queue_item = sandbox_mod._put_queue_item

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    def tracked_extract(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    async def tracked_put_queue_item(q: Any, item: Any, **kwargs: Any) -> bool:
        if item is None:
            put_none_entered.set()
        return await orig_put_queue_item(q, item, **kwargs)

    class _FullQueueBlobStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            # Pad first chunk to 65536 bytes so resp.aiter_bytes(65536) flushes it immediately
            # (tar ignores trailing NUL padding after end-of-archive blocks).
            yield full_tar.ljust(65536, b"\x00")
            for _ in range(100):
                if entered_copy.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered_copy.is_set()
            # Fill recv_q to maxsize=_QUEUE_DEPTH with 65536-byte chunks so putting None waits.
            for _ in range(stream_mod._QUEUE_DEPTH):
                yield b"Z" * 65536

    def blob_api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            return httpx.Response(
                201,
                json={"upload_url": "https://blob-q.test/up", "download_url": "https://blob-q.test/down"},
            )
        if request.url.host == "blob-q.test":
            return httpx.Response(200, stream=_FullQueueBlobStream())
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    real_async_client = httpx.AsyncClient

    def patched_blob_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(blob_api_handler))
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
    monkeypatch.setattr(sandbox_mod, "_extract_tar", tracked_extract)
    monkeypatch.setattr(sandbox_mod, "_put_queue_item", tracked_put_queue_item)
    monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_blob_client)

    api_http = real_async_client(transport=httpx.MockTransport(blob_api_handler))
    try:
        client = AsyncHedra(api_key="sk_bq", base_url="https://api.hedra.test/v3", httpx_client=api_http)
        sb = AsyncSandbox(client, {"id": "sb_bq", "status": "active"})

        async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
            return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

        sb._stream = client.sandbox_stream("sb_bq")
        sb._stream.exec = ok_exec  # type: ignore[method-assign]
        dest_blob = tmp_path / "dest_blob_put_none"
        blob_task = asyncio.create_task(sb._try_blob_cp_from("/pkg", dest_blob))
        for _ in range(100):
            if put_none_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert put_none_entered.is_set()
        await asyncio.sleep(0.03)

        blob_task.cancel()
        await asyncio.sleep(0.03)
        assert not blob_task.done()
        release_copy.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(blob_task, timeout=5.0)
        assert extractor_done.is_set()
        assert not (dest_blob / "b.txt").exists()
    finally:
        await api_http.aclose()

    monkeypatch.undo()

    # 2. Retired manager with open other-loop channel MUST stay strongly referenced in
    #    _retired_active_session_managers across GC (with no live sandbox handles) so wrapper close cleans it up.
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SlowStreamExecBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    def sess_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok-ret-gc",
                    "broker_url": addr,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/sandboxes/sb_ret_gc"):
            return httpx.Response(200, json={"id": "sb_ret_gc", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    baseline_ch = session_mod._ACTIVE_GRPC_CHANNELS
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(sess_handler))
    ext_async = AsyncHedra(
        api_key="sk_ret_gc",
        base_url="https://api.hedra.test/v3",
        httpx_client=ext_http,
        sandbox_broker_insecure=True,
    )
    h = Hedra(api_key="sk_ret_gc", base_url="https://api.hedra.test/v3", sandbox_async_client=ext_async)
    try:
        # Open channel on runner loop ONLY; keep no sandbox handle references anywhere.
        await asyncio.to_thread(lambda: h.sandboxes.from_id("sb_ret_gc").exec(["wrapper-only"]))
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

        # Owner retires manager while wrapper's channel is still open on the runner loop.
        await ext_async.aclose_sandbox_streams()
        assert ext_async._sandbox_session_manager is None
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

        # Force GC before wrapper closes: without _retired_active_session_managers.add(manager)
        # in the finally block, the WeakSet entry would disappear and leak the channel.
        gc.collect()
        assert len(ext_async._retired_active_session_managers) == 1
        assert len(ext_async._retired_sandbox_session_managers) == 1

        await asyncio.to_thread(h.close_sandbox_streams)
        assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
        assert ext_async._retired_active_session_managers == set()
        gc.collect()
        assert len(ext_async._retired_sandbox_session_managers) == 0

        # 3. _aclose_sandbox_streams_internal(close_other_loops=True) must also close channels
        #    on OTHER live loops held by already-retired managers.
        runner = _SyncLoopRunner()
        try:
            mgr_other = ext_async._get_sandbox_session_manager()
            await asyncio.to_thread(lambda: runner.run(mgr_other.get_session("sb_ret_gc", 0)))
            assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1

            # Retire mgr_other without closing other loops: its channel on runner's live loop stays open.
            await ext_async.aclose_sandbox_streams()
            assert ext_async._sandbox_session_manager is None
            assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch + 1
            assert len(mgr_other._channels) == 1

            # Now close with close_other_loops=True while runner's loop is STILL alive.
            await ext_async._aclose_sandbox_streams_internal(close_other_loops=True)
            assert len(mgr_other._channels) == 0
            assert session_mod._ACTIVE_GRPC_CHANNELS == baseline_ch
            assert ext_async._retired_active_session_managers == set()
        finally:
            await asyncio.to_thread(runner.close)
    finally:
        await asyncio.to_thread(h.close_sandbox_streams)
        await ext_async.aclose_sandbox_streams()
        await ext_http.aclose()
        await server.stop(grace=0)


# ------------------------------------------------------------------ 32. cp_from end-marker hang, transfer cancel preservation, and cancel frame refs


async def test_stream_cp_from_extract_failure_during_full_queue_end_marker_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        data = b"stream-payload"
        info = tarfile.TarInfo("pkg/a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()

    entered_copy = threading.Event()
    trigger_fail = threading.Event()
    extractor_done = threading.Event()
    put_none_entered = asyncio.Event()
    orig_extract_tar = stream_mod._extract_tar
    orig_put_queue_item = stream_mod._put_queue_item

    def failing_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        trigger_fail.wait(timeout=5.0)
        raise OSError(errno.ENOSPC, "No space left on device")

    def tracked_extract(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    async def tracked_put_queue_item(q: Any, item: Any, **kwargs: Any) -> bool:
        if item is None:
            assert q.full(), "queue must be full when end-marker put starts"
            put_none_entered.set()
        return await orig_put_queue_item(q, item, **kwargs)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", failing_copy)
    monkeypatch.setattr(stream_mod, "_extract_tar", tracked_extract)
    monkeypatch.setattr(stream_mod, "_put_queue_item", tracked_put_queue_item)

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-stream-end-marker",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_stream_end_marker")

    async def full_queue_exec(
        argv: Any,
        *,
        on_stdout: Any = None,
        on_stderr: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert on_stdout is not None
        await on_stdout(raw_tar)
        for _ in range(100):
            if entered_copy.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_copy.is_set()
        for _ in range(stream_mod._QUEUE_DEPTH):
            await on_stdout(b"\x00" * 512)
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = full_queue_exec  # type: ignore[method-assign]

    async def fail_while_put_waits() -> None:
        await asyncio.wait_for(put_none_entered.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        trigger_fail.set()

    watcher = asyncio.create_task(fail_while_put_waits())
    cp_task = asyncio.create_task(stream.cp_from("/pkg", tmp_path / "dest_stream", compress=False))
    try:

        async def expect_extract_err() -> OSError:
            with pytest.raises(OSError, match="No space left on device") as exc_info:
                await cp_task
            return exc_info.value

        err = await asyncio.wait_for(expect_extract_err(), timeout=2.0)
        assert err.errno == errno.ENOSPC
        await asyncio.wait_for(watcher, timeout=2.0)
        assert put_none_entered.is_set()
        assert extractor_done.is_set()
    finally:
        trigger_fail.set()
        if not watcher.done():
            watcher.cancel()
        if not cp_task.done():
            cp_task.cancel()
        for pending_task in (watcher, cp_task):
            try:
                await asyncio.wait_for(pending_task, timeout=2.0)
            except BaseException:
                pass


async def test_blob_cp_from_extract_failure_during_full_queue_end_marker_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        data = b"blob-payload"
        info = tarfile.TarInfo("pkg/a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()

    entered_copy = threading.Event()
    trigger_fail = threading.Event()
    extractor_done = threading.Event()
    put_none_entered = asyncio.Event()
    orig_extract_tar = sandbox_mod._extract_tar
    orig_put_queue_item = sandbox_mod._put_queue_item

    def failing_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        trigger_fail.wait(timeout=5.0)
        raise OSError(errno.ENOSPC, "No space left on device")

    def tracked_extract(*args: Any, **kwargs: Any) -> None:
        try:
            orig_extract_tar(*args, **kwargs)
        finally:
            extractor_done.set()

    async def tracked_put_queue_item(q: Any, item: Any, **kwargs: Any) -> bool:
        if item is None:
            assert q.full(), "queue must be full when end-marker put starts"
            put_none_entered.set()
        return await orig_put_queue_item(q, item, **kwargs)

    class _FullQueueBlobStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield raw_tar.ljust(65536, b"\x00")
            for _ in range(100):
                if entered_copy.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered_copy.is_set()
            for _ in range(stream_mod._QUEUE_DEPTH):
                yield b"\x00" * 65536

    def blob_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            return httpx.Response(
                201,
                json={"upload_url": "https://blob-hang.test/up", "download_url": "https://blob-hang.test/down"},
            )
        if request.url.host == "blob-hang.test":
            return httpx.Response(200, stream=_FullQueueBlobStream())
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    real_async_client = httpx.AsyncClient

    def patched_blob_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(blob_handler))
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", failing_copy)
    monkeypatch.setattr(sandbox_mod, "_extract_tar", tracked_extract)
    monkeypatch.setattr(sandbox_mod, "_put_queue_item", tracked_put_queue_item)
    monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_blob_client)

    api_http = real_async_client(transport=httpx.MockTransport(blob_handler))
    try:
        client = AsyncHedra(api_key="sk_blob_em", base_url="https://api.hedra.test/v3", httpx_client=api_http)
        sb = AsyncSandbox(client, {"id": "sb_blob_em", "status": "active"})

        async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
            return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

        sb._stream = client.sandbox_stream("sb_blob_em")
        sb._stream.exec = ok_exec  # type: ignore[method-assign]

        async def fail_while_put_waits() -> None:
            await asyncio.wait_for(put_none_entered.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            trigger_fail.set()

        watcher = asyncio.create_task(fail_while_put_waits())
        cp_task = asyncio.create_task(sb.cp_from("/pkg", tmp_path / "dest_blob", use_blob_transfer=True))
        try:

            async def expect_extract_err() -> OSError:
                with pytest.raises(OSError, match="No space left on device") as exc_info:
                    await cp_task
                return exc_info.value

            err = await asyncio.wait_for(expect_extract_err(), timeout=2.0)
            assert err.errno == errno.ENOSPC
            await asyncio.wait_for(watcher, timeout=2.0)
            assert put_none_entered.is_set()
            assert extractor_done.is_set()
        finally:
            trigger_fail.set()
            if not watcher.done():
                watcher.cancel()
            if not cp_task.done():
                cp_task.cancel()
            for pending_task in (watcher, cp_task):
                try:
                    await asyncio.wait_for(pending_task, timeout=2.0)
                except BaseException:
                    pass
    finally:
        await api_http.aclose()


async def test_cp_from_preserves_transfer_cancel_and_clears_cancel_frame_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|") as tf:
        data = b"cancel-payload"
        info = tarfile.TarInfo("pkg/a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    raw_tar = tar_buf.getvalue()

    orig_copy = stream_mod.shutil.copyfileobj
    orig_stream_wait = stream_mod._wait_for_extractor
    orig_blob_wait = sandbox_mod._wait_for_extractor
    real_async_client = httpx.AsyncClient

    # Part 1: When a CancelledError is already propagating from the transfer and a second
    # CancelledError arrives during the extractor wait, cp_from preserves the original cancel.
    for mode in ("stream", "blob"):
        entered_copy = threading.Event()
        release_copy = threading.Event()
        wait_started = asyncio.Event()
        first_cancel = asyncio.CancelledError("outer-transfer-cancel")
        caught_in_coro: list[asyncio.CancelledError] = []

        def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            orig_copy(fsrc, fdst, length)

        async def tracked_wait(extractor: Any, on_cancel: Any, **kwargs: Any) -> asyncio.CancelledError | None:
            wait_started.set()
            return await orig_stream_wait(extractor, on_cancel, **kwargs)

        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
        monkeypatch.setattr(stream_mod, "_wait_for_extractor", tracked_wait)
        monkeypatch.setattr(sandbox_mod, "_wait_for_extractor", tracked_wait)

        if mode == "stream":

            async def mint_cancel(_sb: str, _rep: int) -> SessionCredentials:
                return SessionCredentials(
                    token="tok-cancel-keep",
                    broker_url="127.0.0.1:1",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )

            mgr = AsyncSandboxSessionManager(mint_cancel, insecure=True)
            s = AsyncSandboxStream(mgr, "sb_cancel_keep")

            async def cancelling_exec(
                argv: Any,
                *,
                on_stdout: Any = None,
                on_stderr: Any = None,
                **kwargs: Any,
            ) -> Any:
                assert on_stdout is not None
                await on_stdout(raw_tar)
                for _ in range(100):
                    if entered_copy.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert entered_copy.is_set()
                raise first_cancel

            s.exec = cancelling_exec  # type: ignore[method-assign]

            async def run_copy() -> None:
                try:
                    await s.cp_from("/pkg", tmp_path / "cancel_keep_stream", compress=False)
                except asyncio.CancelledError as exc:
                    caught_in_coro.append(exc)
                    raise

            cp_task = asyncio.create_task(run_copy())
            try:
                await asyncio.wait_for(wait_started.wait(), timeout=2.0)
                await asyncio.sleep(0.01)
                cp_task.cancel("inner-deadline-cancel")
                await asyncio.sleep(0.02)
                release_copy.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(cp_task, timeout=2.0)
            finally:
                release_copy.set()
                if not cp_task.done():
                    cp_task.cancel()
                    try:
                        await asyncio.wait_for(cp_task, timeout=2.0)
                    except BaseException:
                        pass
        else:

            class _CancellingBlobStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    yield raw_tar.ljust(65536, b"\x00")
                    for _ in range(100):
                        if entered_copy.is_set():
                            break
                        await asyncio.sleep(0.01)
                    assert entered_copy.is_set()
                    raise first_cancel

            def cancel_blob_handler(request: httpx.Request) -> httpx.Response:
                if request.method == "POST" and request.url.path.endswith("/transfers"):
                    return httpx.Response(
                        201,
                        json={
                            "upload_url": "https://blob-cancel.test/up",
                            "download_url": "https://blob-cancel.test/down",
                        },
                    )
                if request.url.host == "blob-cancel.test":
                    return httpx.Response(200, stream=_CancellingBlobStream())
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

            def patched_cancel_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
                kwargs.setdefault("transport", httpx.MockTransport(cancel_blob_handler))
                return real_async_client(*args, **kwargs)

            monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_cancel_client)
            api_http = real_async_client(transport=httpx.MockTransport(cancel_blob_handler))
            try:
                client = AsyncHedra(api_key="sk_ck", base_url="https://api.hedra.test/v3", httpx_client=api_http)
                sb = AsyncSandbox(client, {"id": "sb_ck_blob", "status": "active"})

                async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
                    return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

                sb._stream = client.sandbox_stream("sb_ck_blob")
                sb._stream.exec = ok_exec  # type: ignore[method-assign]

                async def run_blob_copy() -> None:
                    try:
                        await sb._try_blob_cp_from("/pkg", tmp_path / "cancel_keep_blob")
                    except asyncio.CancelledError as exc:
                        caught_in_coro.append(exc)
                        raise

                cp_task = asyncio.create_task(run_blob_copy())
                try:
                    await asyncio.wait_for(wait_started.wait(), timeout=2.0)
                    await asyncio.sleep(0.01)
                    cp_task.cancel("inner-deadline-cancel")
                    await asyncio.sleep(0.02)
                    release_copy.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(cp_task, timeout=2.0)
                finally:
                    release_copy.set()
                    if not cp_task.done():
                        cp_task.cancel()
                        try:
                            await asyncio.wait_for(cp_task, timeout=2.0)
                        except BaseException:
                            pass
            finally:
                await api_http.aclose()

        assert len(caught_in_coro) == 1
        assert caught_in_coro[0] is first_cancel, (
            f"{mode} path replaced propagating transfer CancelledError with extractor-wait cancel"
        )

    # Part 2: When cp_from raises a stored cancel_exc from finally, frame locals are cleared
    # so the traceback does not create a reference cycle retaining copy buffers.
    monkeypatch.setattr(stream_mod, "_wait_for_extractor", orig_stream_wait)
    monkeypatch.setattr(sandbox_mod, "_wait_for_extractor", orig_blob_wait)

    for mode, frame_name in (("stream", "cp_from"), ("blob", "_try_blob_cp_from")):
        entered_copy = threading.Event()
        release_copy = threading.Event()
        wait_started = asyncio.Event()
        caught_ref: list[asyncio.CancelledError] = []

        def slow_copy_ref(fsrc: Any, fdst: Any, length: int = 0) -> None:
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            orig_copy(fsrc, fdst, length)

        async def tracked_wait_ref(extractor: Any, on_cancel: Any, **kwargs: Any) -> asyncio.CancelledError | None:
            wait_started.set()
            return await orig_stream_wait(extractor, on_cancel, **kwargs)

        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy_ref)
        monkeypatch.setattr(stream_mod, "_wait_for_extractor", tracked_wait_ref)
        monkeypatch.setattr(sandbox_mod, "_wait_for_extractor", tracked_wait_ref)

        if mode == "stream":

            async def mint_ref(_sb: str, _rep: int) -> SessionCredentials:
                return SessionCredentials(
                    token="tok-ref",
                    broker_url="127.0.0.1:1",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )

            mgr = AsyncSandboxSessionManager(mint_ref, insecure=True)
            s = AsyncSandboxStream(mgr, "sb_ref")

            async def ok_stream_exec(
                argv: Any,
                *,
                on_stdout: Any = None,
                on_stderr: Any = None,
                **kwargs: Any,
            ) -> Any:
                assert on_stdout is not None
                await on_stdout(raw_tar)
                return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

            s.exec = ok_stream_exec  # type: ignore[method-assign]

            async def run_stream_ref() -> None:
                try:
                    await s.cp_from("/pkg", tmp_path / "ref_stream", compress=False)
                except asyncio.CancelledError as exc:
                    caught_ref.append(exc)
                    raise

            ref_task = asyncio.create_task(run_stream_ref())
            try:
                await asyncio.wait_for(wait_started.wait(), timeout=2.0)
                await asyncio.sleep(0.01)
                ref_task.cancel("finally-cancel")
                await asyncio.sleep(0.02)
                ref_task.cancel("second-cancel")
                await asyncio.sleep(0.02)
                release_copy.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(ref_task, timeout=2.0)
            finally:
                release_copy.set()
                if not ref_task.done():
                    ref_task.cancel()
                    try:
                        await asyncio.wait_for(ref_task, timeout=2.0)
                    except BaseException:
                        pass
        else:

            class _OkBlobStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    yield raw_tar.ljust(65536, b"\x00")

            def ref_blob_handler(request: httpx.Request) -> httpx.Response:
                if request.method == "POST" and request.url.path.endswith("/transfers"):
                    return httpx.Response(
                        201,
                        json={
                            "upload_url": "https://blob-ref.test/up",
                            "download_url": "https://blob-ref.test/down",
                        },
                    )
                if request.url.host == "blob-ref.test":
                    return httpx.Response(200, stream=_OkBlobStream())
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

            def patched_ref_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
                kwargs.setdefault("transport", httpx.MockTransport(ref_blob_handler))
                return real_async_client(*args, **kwargs)

            monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_ref_client)
            api_http = real_async_client(transport=httpx.MockTransport(ref_blob_handler))
            try:
                client = AsyncHedra(api_key="sk_ref", base_url="https://api.hedra.test/v3", httpx_client=api_http)
                sb = AsyncSandbox(client, {"id": "sb_ref_blob", "status": "active"})

                async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
                    return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

                sb._stream = client.sandbox_stream("sb_ref_blob")
                sb._stream.exec = ok_exec  # type: ignore[method-assign]

                async def run_blob_ref() -> None:
                    try:
                        await sb._try_blob_cp_from("/pkg", tmp_path / "ref_blob")
                    except asyncio.CancelledError as exc:
                        caught_ref.append(exc)
                        raise

                ref_task = asyncio.create_task(run_blob_ref())
                try:
                    await asyncio.wait_for(wait_started.wait(), timeout=2.0)
                    await asyncio.sleep(0.01)
                    ref_task.cancel("finally-cancel")
                    await asyncio.sleep(0.02)
                    ref_task.cancel("second-cancel")
                    await asyncio.sleep(0.02)
                    release_copy.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(ref_task, timeout=2.0)
                finally:
                    release_copy.set()
                    if not ref_task.done():
                        ref_task.cancel()
                        try:
                            await asyncio.wait_for(ref_task, timeout=2.0)
                        except BaseException:
                            pass
            finally:
                await api_http.aclose()

        assert len(caught_ref) == 1
        assert caught_ref[0].args == ("finally-cancel",), "the first cancel must be the one raised"
        tb = caught_ref[0].__traceback__
        found_frame = False
        while tb is not None:
            if tb.tb_frame.f_code.co_name == frame_name:
                found_frame = True
                assert tb.tb_frame.f_locals.get("cancel_exc") is None
                assert tb.tb_frame.f_locals.get("wait_cancel") is None
                assert tb.tb_frame.f_locals.get("put_exc") is None
            tb = tb.tb_next
        assert found_frame, f"expected {frame_name} frame in CancelledError traceback"


# ------------------------------------------------------------------ 33. Queue backoff, reference cycles, sparse members, late blob cancel


def _pkg_tar(*names: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|") as tf:
        for name in names:
            info = tarfile.TarInfo(f"pkg/{name}")
            info.size = 4
            tf.addfile(info, io.BytesIO(b"data"))
    return buf.getvalue()


def _stream_with_exec(exec_fn: Any) -> AsyncSandboxStream:
    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        raise AssertionError("the stubbed exec needs no session")

    stream = AsyncSandboxStream(AsyncSandboxSessionManager(mint, insecure=True), "sb_r16")
    stream.exec = exec_fn  # type: ignore[method-assign]
    return stream


def _blob_sandbox(monkeypatch: pytest.MonkeyPatch, payload: bytes, *, on_close: Any = None) -> AsyncSandbox:
    """A sandbox whose blob transfer downloads ``payload``; ``on_close`` runs as the download client closes."""
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob-r16.test":
            return httpx.Response(200, content=payload)
        return httpx.Response(
            201, json={"upload_url": "https://blob-r16.test/up", "download_url": "https://blob-r16.test/down"}
        )

    class _Transport(httpx.MockTransport):
        async def aclose(self) -> None:
            if on_close is not None:
                await on_close()

    async def ok_exec(*args: Any, **kwargs: Any) -> stream_mod.ExecResult:
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    real_async_client = httpx.AsyncClient
    api_http = real_async_client(transport=httpx.MockTransport(handler))
    client = AsyncHedra(api_key="sk_r16", base_url="https://api.hedra.test/v3", httpx_client=api_http)
    monkeypatch.setattr(
        sandbox_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**{**kwargs, "transport": _Transport(handler)}),
    )
    sb = AsyncSandbox(client, {"id": "sb_r16", "status": "active"})
    sb._stream = client.sandbox_stream("sb_r16")
    sb._stream.exec = ok_exec  # type: ignore[method-assign]
    return sb


async def test_put_queue_item_backs_off_while_the_queue_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    q: Any = queue.Queue(maxsize=1)
    q.put_nowait(b"first")
    delays: list[float] = []

    async def recording_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 7:
            q.get_nowait()

    monkeypatch.setattr(stream_mod.asyncio, "sleep", recording_sleep)
    assert await stream_mod._put_queue_item(q, b"second")
    assert delays == [0.0005, 0.001, 0.002, 0.004, 0.008, 0.01, 0.01]
    assert q.get_nowait() == b"second"


async def test_wait_for_extractor_keeps_no_reference_to_the_cancel_it_returns() -> None:
    from hedra.sandbox_stream import stream as stream_mod

    release = threading.Event()
    worker = threading.Thread(target=release.wait, args=(5.0,), daemon=True)
    worker.start()

    async def wait() -> weakref.ref[BaseException]:
        cancel_exc = await stream_mod._wait_for_extractor(worker, release.set)
        assert cancel_exc is not None
        return weakref.ref(cancel_exc)

    task = asyncio.create_task(wait())
    await asyncio.sleep(0.01)
    gc.collect()
    gc.disable()
    try:
        task.cancel()
        ref = await asyncio.wait_for(task, timeout=5.0)
        assert ref() is None, "the cancel is in a reference cycle"
    finally:
        gc.enable()
        release.set()


class _LocalWriteError(OSError):
    """An ``OSError`` that can be weakly referenced."""


@pytest.mark.parametrize(
    "failure", ["extract", "exec", "exec_after_data", "gzip", "cancel", "blob_extract", "blob_cancel"]
)
async def test_failed_cp_from_leaves_no_reference_cycle(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import sandbox as sandbox_mod
    from hedra.sandbox_stream import stream as stream_mod

    refs: list[weakref.ref[Any]] = []
    write_failed = threading.Event()

    def failing_copy(*args: Any) -> None:
        error = _LocalWriteError(errno.ENOSPC, "No space left on device")
        refs.append(weakref.ref(error))
        write_failed.set()
        try:
            raise error
        finally:
            del error

    async def cancel_after_failed_write() -> None:
        while not write_failed.is_set():
            await asyncio.sleep(0.001)
        raise asyncio.CancelledError

    class _TrackedReader(stream_mod._QueueReader):
        def __init__(self, recv_q: Any) -> None:
            super().__init__(recv_q)
            refs.append(weakref.ref(self))

    monkeypatch.setattr(stream_mod, "_QueueReader", _TrackedReader)
    monkeypatch.setattr(sandbox_mod, "_QueueReader", _TrackedReader)
    if failure.endswith(("extract", "cancel")):
        monkeypatch.setattr(stream_mod.shutil, "copyfileobj", failing_copy)

    async def exec_fn(argv: Any, *, on_stdout: Any, **kwargs: Any) -> Any:
        if failure == "gzip":
            await on_stdout(b"\x1f\x8b" + b"\xff" * 64)
        elif failure != "exec":
            await on_stdout(_pkg_tar("a.txt"))
        if failure.startswith("exec"):
            raise SandboxStreamError("unavailable", "broker went away")
        if failure == "cancel":
            await cancel_after_failed_write()
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    async def copy() -> None:
        if failure.startswith("blob"):
            on_close = cancel_after_failed_write if failure == "blob_cancel" else None
            await _blob_sandbox(monkeypatch, _pkg_tar("a.txt"), on_close=on_close)._try_blob_cp_from(
                "/pkg", tmp_path / "out"
            )
        else:
            await _stream_with_exec(exec_fn).cp_from("/pkg", tmp_path / "out")

    expected: type[BaseException] = SandboxStreamError
    if failure.endswith("extract"):
        expected = _LocalWriteError
    elif failure.endswith("cancel"):
        expected = asyncio.CancelledError
    failed = False
    gc.collect()
    gc.disable()
    try:
        try:
            await copy()
        except expected as exc:
            failed = True
            cause: BaseException | None = exc
            while cause is not None:
                with contextlib.suppress(TypeError):  # builtin errors can't be weakly referenced
                    refs.append(weakref.ref(cause))
                cause = cause.__cause__
        assert failed, "the copy must fail"
        assert [ref() for ref in refs] == [None] * len(refs), "the error or the reader is in a reference cycle"
    finally:
        gc.enable()


def test_cancel_stops_a_sparse_member_between_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("pkg/hole.bin")
        info.pax_headers = {"GNU.sparse.map": "0,0", "GNU.sparse.size": str(1 << 20)}
        tf.addfile(info)

    def extract(dest: Path, cancel: threading.Event) -> None:
        dest.mkdir()
        recv_q: Any = queue.Queue()
        recv_q.put(buf.getvalue())
        recv_q.put(None)
        stream_mod._extract_tar(
            stream_mod._QueueReader(recv_q), str(dest), "pkg", ".", umask=0o022, cancel_event=cancel
        )

    extract(tmp_path / "whole", threading.Event())
    assert (tmp_path / "whole" / "hole.bin").read_bytes() == bytes(1 << 20)

    cancel = threading.Event()
    orig_copy = stream_mod.shutil.copyfileobj

    def cancel_then_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        cancel.set()
        orig_copy(fsrc, fdst, length)

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", cancel_then_copy)
    with pytest.raises(stream_mod._StreamEnded):
        extract(tmp_path / "cancelled", cancel)
    assert not (tmp_path / "cancelled" / "hole.bin").exists()


async def test_blob_cp_from_cancelled_after_the_last_byte_writes_no_more_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hedra.sandbox_stream import stream as stream_mod

    entered_copy = threading.Event()
    release_copy = threading.Event()
    closing = asyncio.Event()
    orig_copy = stream_mod.shutil.copyfileobj

    def slow_copy(fsrc: Any, fdst: Any, length: int = 0) -> None:
        entered_copy.set()
        release_copy.wait(timeout=5.0)
        orig_copy(fsrc, fdst, length)

    async def hang_while_closing() -> None:
        while not entered_copy.is_set():
            await asyncio.sleep(0.001)
        closing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(stream_mod.shutil, "copyfileobj", slow_copy)
    sb = _blob_sandbox(monkeypatch, _pkg_tar("a.txt", "b.txt"), on_close=hang_while_closing)
    task = asyncio.create_task(sb._try_blob_cp_from("/pkg", tmp_path / "out"))
    try:
        # Everything has arrived, and the cancel lands while the download client closes.
        await asyncio.wait_for(closing.wait(), timeout=5.0)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release_copy.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        assert not (tmp_path / "out" / "b.txt").exists()
    finally:
        release_copy.set()
        task.cancel()


# ------------------------------------------------------------------ 34. Port-forward close, exits on a closed client, warning lines


async def test_closing_port_forward_mid_response_resets_the_client() -> None:
    servicer = _PortForwardAuthAndErrorBroker()
    servicer.mode = "stall_mid_response"
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="jwt", broker_url=f"127.0.0.1:{port}", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    writer: asyncio.StreamWriter | None = None
    try:
        async with AsyncSandboxStream(manager, "sb_pf_close").port_forward(8080) as pf:
            reader, writer = await asyncio.open_connection(*pf.address)
            assert await asyncio.wait_for(reader.readexactly(12), timeout=5.0) == b"partial-data"
        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        if writer is not None:
            writer.close()
        await manager.aclose()
        await server.stop(grace=0)


async def test_closing_port_forward_after_remote_ended_closes_cleanly() -> None:
    servicer = _PortForwardAuthAndErrorBroker()
    servicer.mode = "complete_response"
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="jwt", broker_url=f"127.0.0.1:{port}", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    loop = asyncio.get_running_loop()
    client_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client_sock.setblocking(False)
    try:
        pf = AsyncSandboxStream(manager, "sb_pf_clean").port_forward(8080)
        orig_pump = pf._pump_bidirectional
        remote_ended = asyncio.Event()

        async def hold_after_remote_end(*args: Any, **kwargs: Any) -> None:
            await orig_pump(*args, **kwargs)
            remote_ended.set()
            await asyncio.Event().wait()

        pf._pump_bidirectional = hold_after_remote_end  # type: ignore[method-assign]
        async with pf:
            await asyncio.wait_for(loop.sock_connect(client_sock, pf.address), timeout=5.0)
            await asyncio.wait_for(remote_ended.wait(), timeout=5.0)
            assert len(pf._tasks) == 1
        received = bytearray()
        while True:
            chunk = await asyncio.wait_for(loop.sock_recv(client_sock, 1024), timeout=5.0)
            if not chunk:
                break
            received.extend(chunk)
        assert bytes(received) == b"complete-data"
        assert client_sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    finally:
        client_sock.close()
        await manager.aclose()
        await server.stop(grace=0)


@pytest.mark.parametrize("when", ["already_closed", "before_the_bridge_starts"])
async def test_connection_accepted_as_the_port_forward_closes_is_reset(when: str) -> None:
    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        raise AssertionError("no session is needed")

    pf = AsyncSandboxStream(AsyncSandboxSessionManager(mint, insecure=True), "sb_pf_race").port_forward(8080)
    pf._closed = when == "already_closed"

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        pf._accept_client(reader, writer)
        for task in pf._tasks:
            task.cancel()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(reader.read(), timeout=5.0)
        writer.close()
    finally:
        server.close()


@pytest.mark.parametrize("handle", ["file", "port_forward", "sandbox", "process"])
def test_with_block_error_wins_over_a_closed_client(handle: str) -> None:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404, json={})))
    client = Hedra(
        api_key="sk_exit",
        base_url="https://api.hedra.test/v3",
        sandbox_async_client=AsyncHedra(
            api_key="sk_exit", base_url="https://api.hedra.test/v3", httpx_client=http_client
        ),
    )
    runner, async_client = client._get_sandbox_sync_bridge()
    stream = async_client.sandbox_stream("sb_exit")

    class _FakeRunningProcess:
        stdout: Any = object()
        stderr: Any = object()
        returncode: int | None = None

        async def kill(self) -> None:
            self.returncode = -9

    def open_handle() -> Any:
        if handle == "file":
            return SyncSandboxFilesystem(runner, AsyncSandboxFilesystem(stream._manager, "sb_exit")).open("/x", "wb")
        if handle == "port_forward":
            return SyncPortForward(runner, stream.port_forward(8080))
        if handle == "sandbox":
            return SyncSandbox(client, runner, AsyncSandbox(async_client, {"id": "sb_exit", "status": "active"}))
        return SyncProcess(runner, _FakeRunningProcess())  # type: ignore[arg-type]

    try:
        idle = open_handle()
        with pytest.raises(ValueError, match="from the body") as raised, open_handle() as opened:
            if handle == "file":
                opened.write(b"unsent")
            client.close_sandbox_streams()
            raise ValueError("from the body")
        notes = getattr(raised.value, "__notes__", [])
        if handle == "file":
            assert [("'/x'" in n and "may be lost" in n) for n in notes] == [True]
        elif handle == "sandbox":
            assert [("'sb_exit'" in n and "not terminated" in n and "billed" in n) for n in notes] == [True]
        else:
            assert notes == []
        # With no error of its own to report, the block still says that the client is closed.
        with pytest.raises(RuntimeError, match="closed"):
            idle.__exit__(None, None, None)
        if handle == "process":
            finished = _FakeRunningProcess()
            finished.returncode = 0
            # An already-exited process needs no kill() on exit even when the client is closed.
            SyncProcess(runner, finished).__exit__(None, None, None)  # type: ignore[arg-type]
    finally:
        client.close_sandbox_streams()


@pytest.mark.parametrize("handle", ["sandbox", "process"])
def test_sandbox_and_process_with_block_error_wins_when_client_closes_during_exit(handle: str) -> None:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404, json={})))
    client = Hedra(
        api_key="sk_exit_race",
        base_url="https://api.hedra.test/v3",
        sandbox_async_client=AsyncHedra(
            api_key="sk_exit_race", base_url="https://api.hedra.test/v3", httpx_client=http_client
        ),
    )
    runner, async_client = client._get_sandbox_sync_bridge()
    exiting = threading.Event()

    class _SlowSandbox:
        id = "sb_race_exit"

        async def terminate(self) -> None:
            exiting.set()
            await asyncio.Event().wait()

    class _SlowProcess:
        stdout: Any = object()
        stderr: Any = object()
        returncode: int | None = None

        async def kill(self) -> None:
            exiting.set()
            await asyncio.Event().wait()

    def close_during_exit() -> None:
        exiting.wait(timeout=5.0)
        runner.close()

    closer = threading.Thread(target=close_during_exit)
    closer.start()
    try:
        cm: Any = (
            SyncSandbox(client, runner, _SlowSandbox())  # type: ignore[arg-type]
            if handle == "sandbox"
            else SyncProcess(runner, _SlowProcess())  # type: ignore[arg-type]
        )
        with pytest.raises(ValueError, match="from the body") as raised, cm:
            raise ValueError("from the body")
        notes = getattr(raised.value, "__notes__", [])
        if handle == "sandbox":
            assert [("'sb_race_exit'" in n and "not terminated" in n and "billed" in n) for n in notes] == [True]
        else:
            assert notes == []
    finally:
        exiting.set()
        closer.join(timeout=10.0)
        client.close_sandbox_streams()


def test_run_on_exit_reraises_cleanup_failures_when_runner_is_open_or_error_not_from_close() -> None:
    runner = _SyncLoopRunner()
    try:
        # 1. Runner still open: RuntimeError from cleanup/flush must still propagate over the body error.
        async def fail_runtime() -> None:
            raise RuntimeError("cleanup boom")

        with pytest.raises(RuntimeError, match="cleanup boom"):
            _run_on_exit(runner, fail_runtime(), ValueError("from the body"))

        # 2. Runner still open: SandboxStreamError("cancelled") from an RPC must still propagate.
        async def fail_cancelled() -> None:
            raise SandboxStreamError("cancelled", "rpc cancelled")

        with pytest.raises(SandboxStreamError, match="rpc cancelled") as cancelled_exc:
            _run_on_exit(runner, fail_cancelled(), ValueError("from the body"))
        assert cancelled_exc.value.code == "cancelled"

        # 3. Runner still open: SyncSandboxFile flush failure must still propagate over the body error.
        class _FailingFile:
            path = "/x"
            _write_buf = bytearray(b"unsent")
            _append_error: BaseException | None = None

            def __init__(self, err: BaseException) -> None:
                self._err = err

            async def __aexit__(self, *exc_info: Any) -> None:
                raise self._err

        with pytest.raises(SandboxStreamError, match="broker down") as flush_exc:
            with SyncSandboxFile(runner, _FailingFile(SandboxStreamError("unavailable", "broker down"))):  # type: ignore[arg-type]
                raise ValueError("from the body")
        assert flush_exc.value.code == "unavailable"

        # 4. Even when runner._closed is True, a non-close SandboxStreamError (not by_close) must still re-raise.
        closing_started = threading.Event()
        release_err = asyncio.Event()

        class _FailNotByCloseFile:
            path = "/y"
            _write_buf = bytearray(b"unsent")
            _append_error: BaseException | None = None

            async def __aexit__(self, *exc_info: Any) -> None:
                closing_started.set()
                try:
                    await release_err.wait()
                except asyncio.CancelledError:
                    raise SandboxStreamError("unavailable", "flush failed before close") from None

        def close_runner() -> None:
            closing_started.wait(timeout=5.0)
            runner.close()

        closer = threading.Thread(target=close_runner)
        closer.start()
        try:
            with pytest.raises(SandboxStreamError, match="flush failed before close") as non_close_exc:
                with SyncSandboxFile(runner, _FailNotByCloseFile()):  # type: ignore[arg-type]
                    raise ValueError("from the body")
            assert non_close_exc.value.code == "unavailable"
            assert runner._closed is True
        finally:
            closing_started.set()
            closer.join(timeout=10.0)
    finally:
        runner.close()


@pytest.mark.parametrize("append_cut_off", [False, True])
def test_with_block_error_wins_when_the_client_closes_during_the_exit(append_cut_off: bool) -> None:
    runner = _SyncLoopRunner()
    flushing = threading.Event()

    class _SlowFile:
        path = "/x"
        _write_buf = bytearray(b"unsent")
        _append_error: BaseException | None = None

        async def __aexit__(self, *exc_info: Any) -> None:
            flushing.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                if append_cut_off:
                    self._write_buf = bytearray()
                    self._append_error = exc
                raise

    def close_while_flushing() -> None:
        flushing.wait(timeout=5.0)
        runner.close()

    closer = threading.Thread(target=close_while_flushing)
    closer.start()
    try:
        with pytest.raises(ValueError, match="from the body") as raised:
            with SyncSandboxFile(runner, _SlowFile()):  # type: ignore[arg-type]
                raise ValueError("from the body")
        assert [n for n in getattr(raised.value, "__notes__", []) if "'/x' may be lost" in n]
    finally:
        flushing.set()
        closer.join(timeout=10.0)


def test_sync_calls_work_from_a_deleted_directory(tmp_path: Path) -> None:
    script = """
import asyncio, os, sys
from hedra.sandbox_stream.sync import _SyncLoopRunner
os.mkdir("gone"); os.chdir("gone"); os.rmdir("../gone")
runner = _SyncLoopRunner()
assert runner.run(asyncio.sleep(0, "ok")) == "ok"
runner.close()
"""
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": src_dir},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_unscoped_mint_warning_points_at_the_sync_callers_line() -> None:
    class _LegacySandboxes:
        async def create_session(self, sandbox: str, *, replica: int = 0) -> dict[str, Any]:
            return {
                "token": "tok-legacy",
                "broker_url": "127.0.0.1:59991",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            }

    async_client = AsyncHedra(api_key="sk_warn", base_url="https://api.hedra.test/v3")
    async_client.sandboxes = _LegacySandboxes()  # type: ignore[assignment]
    client = Hedra(api_key="sk_warn", base_url="https://api.hedra.test/v3", sandbox_async_client=async_client)
    runner, _ = client._get_sandbox_sync_bridge()
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            line = sys._getframe().f_lineno + 1
            runner.run(async_client._mint_sandbox_session("sb_warn", 0, scopes=["sandbox:read"]))
        found = [(w.filename, w.lineno) for w in caught if "does not accept 'scopes'" in str(w.message)]
        assert found == [(__file__, line)]
    finally:
        client.close_sandbox_streams()
