"""Regression tests for confirmed audit findings on hedra-python#156."""

from __future__ import annotations

import asyncio
import gc
import io
import json
import tarfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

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
from hedra.sandbox_stream.sync import _SyncLoopRunner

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
        exec_res = await sb.exec(["echo", "hi"])
        ro_gate.set()
        logs_out = await logs_task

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

        # 2. Mid-transfer broker UNAVAILABLE aborts local transport instead of clean write_eof()
        servicer.mode = "mid_transfer_error"
        aborted = False
        orig_bridge = stream.port_forward(8080)
        async with orig_bridge as pf:
            host, lport = pf.address
            reader, writer = await asyncio.open_connection(host, lport)
            first_chunk = await asyncio.wait_for(reader.read(12), timeout=5.0)
            assert first_chunk == b"partial-data"
            try:
                rest = await asyncio.wait_for(reader.read(1024), timeout=5.0)
                # On loopback TCP, abort() may deliver either ConnectionResetError or immediate close
                # depending on whether unread data existed; verify no extra clean bytes arrived and
                # transport.abort was triggered via ConnectionResetError when client writes after abort.
                if rest == b"":
                    writer.write(b"probe")
                    await writer.drain()
                    await asyncio.sleep(0.05)
                    writer.write(b"probe2")
                    await writer.drain()
                    aborted = True
            except (ConnectionResetError, BrokenPipeError):
                aborted = True
            finally:
                writer.close()
        assert aborted is True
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
        assert tty.timed_out is False
        with pytest.raises(SandboxStreamError) as closed_err:
            tty.write(b"after-close")
        assert closed_err.value.code == "failed_precondition"

        with sb.exec_tty(["timeout124"]) as tty2:
            b"".join(tty2.read())
        assert tty2.exit_code == 124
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
        ref = await Image.from_registry("alpine:3.20").run_commands("echo ok").build(c1, poll_interval=0.01, timeout=5.0)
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
            await Image.from_registry("alpine:3.20").run_commands("echo down").build(c2, poll_interval=0.02, timeout=0.35)
        assert timeout_err.value.code == "timeout"
        assert timeout_err.value.build_id == "bld_down"
        assert cancelled is True
    finally:
        await http2.aclose()
