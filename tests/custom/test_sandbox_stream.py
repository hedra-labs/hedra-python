"""Unit and in-process ``grpc.aio`` integration tests for ``hedra.sandbox_stream``."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import tarfile
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

from hedra.client import (
    AsyncHedra,
    AsyncPortForward,
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    AsyncTTYSession,
    ExecResult,
    SandboxDisconnectedError,
    SandboxStreamError,
    SandboxUnreachableError,
    SessionCredentials,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import _ERROR_DOMAIN


def _encode_error_status(
    grpc_code: grpc.StatusCode,
    message: str,
    reason: str,
    *,
    domain: str = _ERROR_DOMAIN,
    metadata: dict[str, str] | None = None,
) -> bytes:
    info = status_pb2.ErrorInfo(reason=reason, domain=domain, metadata=metadata or {})
    detail = status_pb2.AnyMessage(
        type_url="type.googleapis.com/google.rpc.ErrorInfo",
        value=info.SerializeToString(),
    )
    status = status_pb2.Status(
        code=grpc_code.value[0],
        message=message,
        details=[detail],
    )
    return bytes(status.SerializeToString())


class _FakeSessionServicer(session_pb2_grpc.SessionServiceServicer):
    """Configurable in-process async ``SessionService`` servicer."""

    def __init__(self) -> None:
        self.exec_handler: Callable[[Any, Any], AsyncIterator[Any]] | None = None
        self.port_forward_handler: Callable[[Any, Any], AsyncIterator[Any]] | None = None
        self.seen_auth: list[str] = []
        self.seen_starts: list[Any] = []
        self.seen_resizes: list[tuple[int, int]] = []
        self.seen_port_opens: list[int] = []
        self.exec_cancelled = asyncio.Event()
        self.active_port_forwards = 0

    def _record_auth(self, context: Any) -> str:
        meta = dict(context.invocation_metadata())
        auth = str(meta.get("authorization", ""))
        self.seen_auth.append(auth)
        return auth

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        self._record_auth(context)
        if self.exec_handler is not None:
            async for frame in self.exec_handler(request_iterator, context):
                yield frame
            return

        # Default handler: execute real subprocess on host (used for cp_to/cp_from tests).
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "start"
        self.seen_starts.append(first.start)
        argv = list(first.start.argv)
        env = {**os.environ, **dict(first.start.env)}

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        out_q: asyncio.Queue[Any] = asyncio.Queue()

        async def pump_stdin() -> None:
            assert proc.stdin is not None
            try:
                async for req in request_iterator:
                    which = req.WhichOneof("frame")
                    if which == "stdin":
                        proc.stdin.write(req.stdin)
                        await proc.stdin.drain()
                    elif which == "stdin_eof":
                        break
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        async def pump_stream(stream: asyncio.StreamReader, kind: int) -> None:
            while True:
                chunk = await stream.read(16384)
                if not chunk:
                    return
                await out_q.put(
                    session_pb2.ExecServerFrame(
                        data=session_pb2.ExecData(stream=kind, chunk=chunk)
                    )
                )

        stdin_task = asyncio.create_task(pump_stdin())
        assert proc.stdout is not None and proc.stderr is not None
        stdout_task = asyncio.create_task(pump_stream(proc.stdout, session_pb2.STREAM_STDOUT))
        stderr_task = asyncio.create_task(pump_stream(proc.stderr, session_pb2.STREAM_STDERR))

        async def waiter() -> None:
            await asyncio.gather(stdout_task, stderr_task)
            rc = await proc.wait()
            await out_q.put(session_pb2.ExecServerFrame(exit_code=rc))
            await out_q.put(None)

        wait_task = asyncio.create_task(waiter())
        try:
            while True:
                item = await out_q.get()
                if item is None:
                    break
                yield item
        finally:
            for t in (stdin_task, stdout_task, stderr_task, wait_task):
                if not t.done():
                    t.cancel()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            await asyncio.gather(stdin_task, stdout_task, stderr_task, wait_task, return_exceptions=True)

    async def PortForward(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        self._record_auth(context)
        if self.port_forward_handler is not None:
            async for frame in self.port_forward_handler(request_iterator, context):
                yield frame
            return

        self.active_port_forwards += 1
        try:
            first = await request_iterator.__anext__()
            assert first.WhichOneof("frame") == "open"
            self.seen_port_opens.append(int(first.open))
            async for req in request_iterator:
                which = req.WhichOneof("frame")
                if which == "data":
                    yield session_pb2.PortServerFrame(data=b"echo:" + bytes(req.data))
                elif which == "eof":
                    yield session_pb2.PortServerFrame(eof=True)
                    return
        finally:
            self.active_port_forwards -= 1


@pytest.fixture
async def grpc_broker() -> AsyncIterator[tuple[str, _FakeSessionServicer]]:
    servicer = _FakeSessionServicer()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", servicer
    finally:
        await server.stop(grace=0.5)


def _make_manager(
    broker_url: str,
    *,
    token_prefix: str = "jwt",
    ttl: timedelta = timedelta(minutes=10),
    clock: Callable[[], datetime] | None = None,
) -> tuple[AsyncSandboxSessionManager, list[tuple[str, int]]]:
    calls: list[tuple[str, int]] = []
    now_fn = clock or (lambda: datetime.now(timezone.utc))

    async def mint(sandbox: str, replica: int) -> SessionCredentials:
        calls.append((sandbox, replica))
        return SessionCredentials(
            token=f"{token_prefix}-{len(calls)}",
            broker_url=broker_url,
            expires_at=now_fn() + ttl,
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True, clock=now_fn)
    return manager, calls


# ------------------------------------------------------------------ exec tests


async def test_exec_live_callbacks_and_stdin(grpc_broker: tuple[str, _FakeSessionServicer]) -> None:
    broker_url, servicer = grpc_broker

    received_stdin = bytearray()
    got_eof = False

    async def handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        nonlocal got_eof
        first = await request_iterator.__anext__()
        servicer.seen_starts.append(first.start)
        async for req in request_iterator:
            which = req.WhichOneof("frame")
            if which == "stdin":
                received_stdin.extend(req.stdin)
            elif which == "stdin_eof":
                got_eof = True
                break
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"hello ")
        )
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=b"warn-1\n")
        )
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"world")
        )
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = handler
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_1")

        # 1. Buffered result with bytes stdin (> 32 KiB to exercise chunking)
        payload = b"x" * 70_000
        res = await stream.exec(
            ["echo", "hi"],
            env={"FOO": "bar"},
            stdin=payload,
            workdir="/workspace",
            timeout_seconds=30,
            secret_names=["MY_SECRET"],
        )
        assert res == ExecResult(exit_code=0, stdout=b"hello world", stderr=b"warn-1\n", timed_out=False)
        assert bytes(received_stdin) == payload
        assert got_eof is True
        start = servicer.seen_starts[0]
        assert list(start.argv) == ["echo", "hi"]
        assert dict(start.env) == {"FOO": "bar"}
        assert start.workdir == "/workspace"
        assert start.timeout_seconds == 30
        assert list(start.secret_names) == ["MY_SECRET"]

        # 2. Live callbacks (sync stdout + async stderr) and AsyncIterable stdin
        received_stdin.clear()
        got_eof = False
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        async def async_stdin() -> AsyncIterator[bytes]:
            yield b"part-1-"
            await asyncio.sleep(0)
            yield b"part-2"

        async def on_err(chunk: bytes) -> None:
            await asyncio.sleep(0)
            stderr_chunks.append(chunk)

        res2 = await stream.exec(
            ["cat"],
            stdin=async_stdin(),
            on_stdout=stdout_chunks.append,
            on_stderr=on_err,
        )
        assert res2 == ExecResult(exit_code=0, stdout=b"", stderr=b"", timed_out=False)
        assert stdout_chunks == [b"hello ", b"world"]
        assert stderr_chunks == [b"warn-1\n"]
        assert bytes(received_stdin) == b"part-1-part-2"
        assert got_eof is True

        # 3. str stdin UTF-8 encoded + invalid stdin type rejected
        received_stdin.clear()
        got_eof = False
        res3 = await stream.exec(["cat"], stdin="hello UTF-8 🚀")
        assert res3.exit_code == 0
        assert bytes(received_stdin) == "hello UTF-8 🚀".encode("utf-8")
        assert got_eof is True

        with pytest.raises(TypeError, match="not int"):
            await stream.exec(["cat"], stdin=123)  # type: ignore[arg-type]
    finally:
        await manager.aclose()


async def test_exec_timed_out_flag_and_wire_safety(grpc_broker: tuple[str, _FakeSessionServicer]) -> None:
    broker_url, servicer = grpc_broker

    # Verify optional level-3 fields are absent on wire when unset.
    base_start = session_pb2.ExecStart(argv=["ls"], tty=False, env={"A": "1"})
    wire = base_start.SerializeToString()
    parsed = session_pb2.ExecStart.FromString(wire)
    assert parsed.workdir == ""
    assert parsed.timeout_seconds == 0
    assert list(parsed.secret_names) == []

    async def handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(exit_code=124, exit_timed_out=True)

    servicer.exec_handler = handler
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_1")
        res = await stream.exec(["sleep", "99"], timeout_seconds=1)
        assert res.exit_code == 124
        assert res.timed_out is True
    finally:
        await manager.aclose()


async def test_exec_error_decoding(grpc_broker: tuple[str, _FakeSessionServicer]) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)
    stream = AsyncSandboxStream(manager, "sandbox_err")

    try:
        # 1. sandbox_disconnected ErrorInfo -> SandboxDisconnectedError
        async def disconnected_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            trailing = (
                (
                    "grpc-status-details-bin",
                    _encode_error_status(
                        grpc.StatusCode.UNAVAILABLE,
                        "supervisor stream dropped",
                        "sandbox_disconnected",
                        metadata={"sandbox_id": "sbx_123"},
                    ),
                ),
            )
            await context.abort_with_status(
                _StatusWithTrailing(
                    grpc.StatusCode.UNAVAILABLE,
                    "supervisor stream dropped",
                    trailing,
                )
            )
            if False:  # pragma: no cover
                yield

        servicer.exec_handler = disconnected_handler
        with pytest.raises(SandboxDisconnectedError) as exc_info:
            await stream.exec(["echo", "1"])
        assert exc_info.value.code == "sandbox_disconnected"
        assert "supervisor stream dropped" in exc_info.value.message
        assert exc_info.value.details == {"sandbox_id": "sbx_123"}

        # 2. sandbox_not_ready ErrorInfo -> SandboxStreamError with metadata
        async def not_ready_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            trailing = (
                (
                    "grpc-status-details-bin",
                    _encode_error_status(
                        grpc.StatusCode.FAILED_PRECONDITION,
                        "sandbox is starting",
                        "sandbox_not_ready",
                        metadata={"state": "starting"},
                    ),
                ),
            )
            await context.abort_with_status(
                _StatusWithTrailing(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    "sandbox is starting",
                    trailing,
                )
            )
            if False:  # pragma: no cover
                yield

        servicer.exec_handler = not_ready_handler
        with pytest.raises(SandboxStreamError) as exc_info2:
            await stream.exec(["echo", "2"])
        assert not isinstance(exc_info2.value, SandboxDisconnectedError)
        assert exc_info2.value.code == "sandbox_not_ready"
        assert exc_info2.value.details == {"state": "starting"}

        # 3. Raw UNAVAILABLE without ErrorInfo -> SandboxUnreachableError
        async def unavailable_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            await context.abort(grpc.StatusCode.UNAVAILABLE, "broker restarting")
            if False:  # pragma: no cover
                yield

        servicer.exec_handler = unavailable_handler
        with pytest.raises(SandboxUnreachableError) as exc_info3:
            await stream.exec(["echo", "3"])
        assert exc_info3.value.code == "unreachable"
        assert "broker restarting" in exc_info3.value.message
    finally:
        await manager.aclose()


class _StatusWithTrailing(grpc.Status):  # type: ignore[misc]
    def __init__(
        self,
        code: grpc.StatusCode,
        details: str,
        trailing_metadata: tuple[tuple[str, bytes | str], ...],
    ) -> None:
        self.code = code
        self.details = details
        self.trailing_metadata = trailing_metadata


async def test_exec_cancelled_error_cancels_grpc_stream(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker
    started = asyncio.Event()

    async def slow_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        started.set()
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"started\n")
        )
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            servicer.exec_cancelled.set()
            raise

    servicer.exec_handler = slow_handler
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_cancel")
        got_first = asyncio.Event()

        def on_out(_chunk: bytes) -> None:
            got_first.set()

        task = asyncio.create_task(stream.exec(["sleep", "60"], on_stdout=on_out))
        await asyncio.wait_for(got_first.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(servicer.exec_cancelled.wait(), timeout=5.0)
    finally:
        await manager.aclose()


async def test_exec_tty_interactive(grpc_broker: tuple[str, _FakeSessionServicer]) -> None:
    broker_url, servicer = grpc_broker

    async def tty_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "start"
        assert first.start.tty is True
        assert (first.start.rows, first.start.cols) == (30, 100)
        servicer.seen_starts.append(first.start)
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"prompt> ")
        )
        async for req in request_iterator:
            which = req.WhichOneof("frame")
            if which == "resize":
                servicer.seen_resizes.append((int(req.resize.rows), int(req.resize.cols)))
            elif which == "stdin":
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(
                        stream=session_pb2.STREAM_STDOUT,
                        chunk=b"got:" + bytes(req.stdin),
                    )
                )
                if b"exit" in req.stdin:
                    yield session_pb2.ExecServerFrame(exit_code=7)
                    return

    servicer.exec_handler = tty_handler
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_tty")
        chunks: list[bytes] = []
        async with stream.exec_tty(["/bin/sh"], rows=30, cols=100) as tty:
            assert isinstance(tty, AsyncTTYSession)
            assert tty.exit_code is None
            reader_iter = tty.read_output()
            first_chunk = await reader_iter.__anext__()
            chunks.append(first_chunk)
            await tty.resize(40, 120)
            await tty.send_stdin(b"exit\n")
            async for rest in reader_iter:
                chunks.append(rest)
            assert tty.exit_code == 7
        assert chunks == [b"prompt> ", b"got:exit\n"]
        assert servicer.seen_resizes == [(40, 120)]
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ session / JWT caching tests


async def test_jwt_caching_and_expiry_remint(grpc_broker: tuple[str, _FakeSessionServicer]) -> None:
    broker_url, servicer = grpc_broker
    current_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)

    async def ok_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = ok_handler
    manager, mint_calls = _make_manager(
        broker_url,
        ttl=timedelta(minutes=5),
        clock=lambda: current_time,
    )
    try:
        stream = AsyncSandboxStream(manager, "sandbox_cache", replica=0)

        # First call mints jwt-1 (expires at 12:05:00; refresh threshold 12:04:00).
        await stream.exec(["true"])
        assert len(mint_calls) == 1
        assert servicer.seen_auth[-1] == "Bearer jwt-1"

        # 3m59s later -> still valid, reuses jwt-1 without re-minting.
        current_time = datetime(2026, 12, 9, 12, 3, 59, tzinfo=timezone.utc)
        await stream.exec(["true"])
        assert len(mint_calls) == 1
        assert servicer.seen_auth[-1] == "Bearer jwt-1"

        # Exactly at expires_at - 60s (12:04:00) -> transparently re-mints jwt-2.
        current_time = datetime(2026, 12, 9, 12, 4, 0, tzinfo=timezone.utc)
        await stream.exec(["true"])
        assert len(mint_calls) == 2
        assert servicer.seen_auth[-1] == "Bearer jwt-2"

        # Different replica gets its own cached JWT.
        stream_r1 = AsyncSandboxStream(manager, "sandbox_cache", replica=1)
        await stream_r1.exec(["true"])
        assert len(mint_calls) == 3
        assert mint_calls[-1] == ("sandbox_cache", 1)
        assert servicer.seen_auth[-1] == "Bearer jwt-3"

        # Credentials repr must redact token.
        _, creds = await manager.get_session("sandbox_cache", 0)
        assert "jwt-2" not in repr(creds)
        assert "<redacted>" in repr(creds)
    finally:
        await manager.aclose()


async def test_jwt_transparent_remint_on_unauthenticated(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker

    async def auth_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        meta = dict(context.invocation_metadata())
        auth = str(meta.get("authorization", ""))
        await request_iterator.__anext__()
        if auth == "Bearer jwt-1":
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "token expired")
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"ok")
        )
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = auth_handler
    manager, mint_calls = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_auth")
        res = await stream.exec(["echo", "ok"])
        assert res.exit_code == 0
        assert res.stdout == b"ok"
        assert len(mint_calls) == 2
        assert servicer.seen_auth == ["Bearer jwt-1", "Bearer jwt-2"]
    finally:
        await manager.aclose()


async def test_shared_channel_reuse_across_sandboxes(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, _ = grpc_broker
    now = datetime.now(timezone.utc)

    async def mint(sandbox: str, replica: int) -> SessionCredentials:
        url = broker_url if sandbox != "sandbox_other_broker" else "127.0.0.1:1"
        return SessionCredentials(token=f"tok-{sandbox}-{replica}", broker_url=url, expires_at=now + timedelta(minutes=10))

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        ch_a, creds_a = await manager.get_session("sandbox_a", 0)
        ch_b, creds_b = await manager.get_session("sandbox_b", 0)
        ch_other, _ = await manager.get_session("sandbox_other_broker", 0)

        assert ch_a is ch_b
        assert ch_a is not ch_other
        assert creds_a.token == "tok-sandbox_a-0"
        assert creds_b.token == "tok-sandbox_b-0"
        assert len(manager._channels) == 2
    finally:
        await manager.aclose()
    assert len(manager._channels) == 0
    assert len(manager._credentials) == 0


# ------------------------------------------------------------------ cp_to / cp_from tests


async def test_cp_to_and_cp_from_files_directories_and_symlinks(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, _ = grpc_broker
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_cp")

        # Prepare local tree and simulated remote root on disk
        local_src = tmp_path / "local_src"
        local_src.mkdir()
        single_file = local_src / "hello.txt"
        single_file.write_bytes(b"hello sandbox!\n")
        single_file.chmod(0o644)

        remote_root = tmp_path / "remote_root"
        remote_root.mkdir()

        # 1. Single file cp_to (new name) & cp_from
        remote_file = remote_root / "copied.txt"
        await stream.cp_to(single_file, str(remote_file))
        assert remote_file.read_bytes() == b"hello sandbox!\n"

        downloaded_file = tmp_path / "downloaded.txt"
        await stream.cp_from(str(remote_file), downloaded_file)
        assert downloaded_file.read_bytes() == b"hello sandbox!\n"

        # 2. Directory with nested files & internal symlink
        tree = local_src / "project"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "data.bin").write_bytes(bytes(range(256)) * 200)
        os.symlink("sub/data.bin", tree / "link_to_data")

        await stream.cp_to(tree, str(remote_root))
        remote_tree = remote_root / "project"
        assert (remote_tree / "sub" / "data.bin").read_bytes() == bytes(range(256)) * 200
        assert (remote_tree / "link_to_data").is_symlink()
        assert os.readlink(remote_tree / "link_to_data") == "sub/data.bin"

        # 3. cp_from directory preserving nested files & internal symlinks
        local_out = tmp_path / "local_out"
        local_out.mkdir()
        await stream.cp_from(str(remote_tree), local_out)
        restored = local_out / "project"
        assert (restored / "sub" / "data.bin").read_bytes() == bytes(range(256)) * 200
        assert (restored / "link_to_data").is_symlink()
        assert os.readlink(restored / "link_to_data") == "sub/data.bin"
    finally:
        await manager.aclose()


async def test_cp_path_traversal_and_remote_validation(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_sec")
        f = tmp_path / "file.txt"
        f.write_text("abc")

        # Relative and '..' remote paths rejected before touching broker
        with pytest.raises(ValueError, match="absolute"):
            await stream.cp_to(f, "relative/path")
        with pytest.raises(ValueError, match=r"\.\."):
            await stream.cp_to(f, "/tmp/../etc/passwd")
        with pytest.raises(ValueError, match="absolute"):
            await stream.cp_from("relative/path", tmp_path)
        with pytest.raises(ValueError, match=r"\.\."):
            await stream.cp_from("/tmp/../etc/passwd", tmp_path)
        with pytest.raises(ValueError, match="'/'"):
            await stream.cp_from("/", tmp_path)

        # Malicious tar archive with path traversal member rejected
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo(name="../escape.txt")
            data = b"pwned"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        bad_tar = buf.getvalue()

        async def bad_tar_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=bad_tar)
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

        servicer.exec_handler = bad_tar_handler
        dest = tmp_path / "dest"
        dest.mkdir()
        with pytest.raises(SandboxStreamError) as exc_info:
            await stream.cp_from("/remote/dir", dest)
        assert exc_info.value.code == "invalid_argument"
        assert "unsafe archive member" in exc_info.value.message
        assert not (tmp_path / "escape.txt").exists()
    finally:
        await manager.aclose()


async def test_cp_from_tar_totals_mismatch_and_stream_loss_marker(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)

    def _make_valid_tar(name: str, payload: bytes) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        return buf.getvalue()

    try:
        stream = AsyncSandboxStream(manager, "sandbox_integrity")
        good_tar = _make_valid_tar("a.txt", b"hello")

        # 1. GNU tar totals mismatch
        async def totals_mismatch_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(
                    stream=session_pb2.STREAM_STDERR,
                    chunk=b"[hedra-cp] totals\n",
                )
            )
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=good_tar)
            )
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(
                    stream=session_pb2.STREAM_STDERR,
                    chunk=f"Total bytes written: {len(good_tar) + 1024} (11KiB, 10MiB/s)\n".encode(),
                )
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

        servicer.exec_handler = totals_mismatch_handler
        with pytest.raises(SandboxStreamError) as exc_info:
            await stream.cp_from("/remote/a.txt", tmp_path / "out1.txt")
        assert exc_info.value.code == "internal"
        assert "wrote" in exc_info.value.message and "arrived" in exc_info.value.message

        # 2. Supervisor stream-loss marker on stderr
        async def stream_loss_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=good_tar)
            )
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(
                    stream=session_pb2.STREAM_STDERR,
                    chunk=b"dropped: the broker stopped reading this sandbox's stream\n",
                )
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

        servicer.exec_handler = stream_loss_handler
        with pytest.raises(SandboxStreamError) as exc_info2:
            await stream.cp_from("/remote/a.txt", tmp_path / "out2.txt")
        assert exc_info2.value.code == "internal"
        assert "dropped part of the stream" in exc_info2.value.message
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ port_forward tests


async def test_port_forward_tcp_echo_and_clean_teardown(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_pf")
        pf = stream.port_forward(8080, local_host="127.0.0.1", local_port=0)
        assert isinstance(pf, AsyncPortForward)

        async with pf:
            host, port = pf.address
            assert host == "127.0.0.1"
            assert port > 0
            assert pf.local_port == port
            assert pf.remote_port == 8080

            # Open two concurrent TCP connections and verify echo + half-close
            async def round_trip(msg: bytes) -> bytes:
                reader, writer = await asyncio.open_connection(host, port)
                try:
                    writer.write(msg)
                    await writer.drain()
                    writer.write_eof()
                    return await asyncio.wait_for(reader.read(), timeout=5.0)
                finally:
                    writer.close()
                    await writer.wait_closed()

            r1, r2 = await asyncio.gather(round_trip(b"ping-1"), round_trip(b"ping-2"))
            assert r1 == b"echo:ping-1"
            assert r2 == b"echo:ping-2"
            assert servicer.seen_port_opens == [8080, 8080]

        # After exiting context manager, local listener must be closed and tasks cleaned up
        assert len(pf._tasks) == 0
        with pytest.raises(OSError):
            await asyncio.open_connection(host, port)
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ AsyncHedra integration tests


async def test_async_hedra_sandbox_stream_fallback_and_generated_hook(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker

    async def ok_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(
                stream=session_pb2.STREAM_STDOUT,
                chunk=(" ".join(first.start.argv)).encode(),
            )
        )
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = ok_handler

    captured_requests: list[httpx.Request] = []
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    def http_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "token": f"http-jwt-{len(captured_requests)}",
                "broker_url": f"http://{broker_url}",
                "expires_at": expires,
                "replica": int(request.url.params.get("replica", "0")),
            },
        )

    client = AsyncHedra(
        api_key="test-hedra-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    try:
        s1 = client.sandbox_stream("sandbox_alpha", replica=2)
        res1 = await s1.exec(["echo", "from-alpha"])
        assert res1.exit_code == 0
        assert res1.stdout == b"echo from-alpha"

        assert len(captured_requests) == 1
        req = captured_requests[0]
        assert req.method == "POST"
        assert str(req.url) == "https://api.hedra.com/v3/sandboxes/sandbox_alpha/session?replica=2"
        assert req.headers["Authorization"] == "Bearer test-hedra-key"

        # Second sandbox reuses the shared channel on AsyncHedra
        s2 = client.sandbox_stream("sandbox_beta")
        res2 = await s2.exec(["echo", "from-beta"])
        assert res2.stdout == b"echo from-beta"
        assert len(captured_requests) == 2
        assert client._sandbox_session_manager is not None
        assert len(client._sandbox_session_manager._channels) == 1
    finally:
        await client.aclose_sandbox_streams()
    assert client._sandbox_session_manager is None

    # Verify generated `self.sandboxes.create_session` is preferred when present
    generated_calls: list[tuple[str, int]] = []

    async def fake_create_session(sandbox: str, *, replica: int = 0) -> Any:
        generated_calls.append((sandbox, replica))
        return SimpleNamespace(
            token="generated-jwt",
            broker_url=f"http://{broker_url}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )

    client2 = AsyncHedra(
        api_key="test-hedra-key",
        httpx_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: pytest.fail("fallback HTTP should not be called"))
        ),
    )
    client2.sandboxes = SimpleNamespace(create_session=fake_create_session)  # type: ignore[attr-defined]
    try:
        res3 = await client2.sandbox_stream("sandbox_gen", replica=1).exec(["hello"])
        assert res3.stdout == b"hello"
        assert generated_calls == [("sandbox_gen", 1)]
        assert servicer.seen_auth[-1] == "Bearer generated-jwt"
    finally:
        await client2.aclose_sandbox_streams()


async def test_exec_stdin_iterator_exception_propagates(
    grpc_broker: tuple[str, _FakeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker

    async def waiting_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        async for _ in request_iterator:
            pass
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = waiting_handler
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_stdin_err")

        async def broken_stdin() -> AsyncIterator[bytes]:
            yield b"first"
            raise RuntimeError("stdin producer boom")

        with pytest.raises(RuntimeError, match="stdin producer boom"):
            await stream.exec(["cat"], stdin=broken_stdin())
    finally:
        await manager.aclose()


async def test_cp_to_missing_remote_parent_does_not_deadlock(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, _ = grpc_broker
    manager, _ = _make_manager(broker_url)
    try:
        stream = AsyncSandboxStream(manager, "sandbox_missing_parent")
        local_file = tmp_path / "f.txt"
        local_file.write_text("hi")
        missing_parent = tmp_path / "does_not_exist" / "target.txt"
        with pytest.raises(SandboxStreamError) as exc_info:
            await asyncio.wait_for(stream.cp_to(local_file, str(missing_parent)), timeout=5.0)
        assert exc_info.value.code == "not_found"
    finally:
        await manager.aclose()


async def test_cp_from_refuses_traversing_existing_symlink_dir(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        ti_dir = tarfile.TarInfo(name="pkg")
        ti_dir.type = tarfile.DIRTYPE
        tf.addfile(ti_dir)
        ti_file = tarfile.TarInfo(name="pkg/sub/pwn.txt")
        data = b"bad"
        ti_file.size = len(data)
        tf.addfile(ti_file, io.BytesIO(data))
    archive_bytes = buf.getvalue()

    async def tar_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=archive_bytes)
        )
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = tar_handler
    try:
        stream = AsyncSandboxStream(manager, "sandbox_symlink_guard")
        outside = tmp_path / "outside"
        outside.mkdir()
        dest = tmp_path / "dest"
        (dest / "pkg").mkdir(parents=True)
        os.symlink(outside, dest / "pkg" / "sub")

        with pytest.raises(SandboxStreamError) as exc_info:
            await stream.cp_from("/remote/pkg", dest)
        assert exc_info.value.code == "invalid_argument"
        assert "cannot traverse non-directory" in exc_info.value.message
        assert not (outside / "pwn.txt").exists()
    finally:
        await manager.aclose()


def test_private_descriptor_pool_does_not_pollute_default_pool() -> None:
    from google.protobuf import descriptor_pool  # type: ignore[import-untyped]

    with pytest.raises(KeyError):
        descriptor_pool.Default().FindFileByName("hedra/sandbox/v1/session.proto")
    with pytest.raises(KeyError):
        descriptor_pool.Default().FindFileByName("hedra_sandbox_stream/google/rpc/status.proto")


async def test_cp_to_and_cp_from_gzip_compression_and_fallback(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)

    captured_stdin: list[bytes] = []
    captured_stdout: list[bytes] = []
    override_path: list[str | None] = [None]

    async def recording_exec(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
        env = dict(os.environ)
        env.update(first.start.env)
        if override_path[0] is not None:
            env["PATH"] = override_path[0]

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        in_buf = bytearray()
        out_buf = bytearray()
        out_q: asyncio.Queue[Any] = asyncio.Queue()

        async def pump_stdin() -> None:
            assert proc.stdin is not None
            try:
                async for req in request_iterator:
                    which = req.WhichOneof("frame")
                    if which == "stdin":
                        chunk = bytes(req.stdin)
                        in_buf.extend(chunk)
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                    elif which == "stdin_eof":
                        break
            except Exception:
                pass
            finally:
                proc.stdin.close()

        async def pump_out(stream: asyncio.StreamReader, kind: int) -> None:
            while True:
                chunk = await stream.read(8192)
                if not chunk:
                    return
                if kind == session_pb2.STREAM_STDOUT:
                    out_buf.extend(chunk)
                await out_q.put(
                    session_pb2.ExecServerFrame(
                        data=session_pb2.ExecData(stream=kind, chunk=chunk)
                    )
                )

        stdin_task = asyncio.create_task(pump_stdin())
        assert proc.stdout is not None and proc.stderr is not None
        out_task = asyncio.create_task(pump_out(proc.stdout, session_pb2.STREAM_STDOUT))
        err_task = asyncio.create_task(pump_out(proc.stderr, session_pb2.STREAM_STDERR))

        async def waiter() -> None:
            await asyncio.gather(out_task, err_task)
            rc = await proc.wait()
            await out_q.put(session_pb2.ExecServerFrame(exit_code=rc))
            await out_q.put(None)

        wait_task = asyncio.create_task(waiter())
        try:
            while True:
                item = await out_q.get()
                if item is None:
                    break
                yield item
        finally:
            stdin_task.cancel()
            wait_task.cancel()
            await asyncio.gather(stdin_task, wait_task, out_task, err_task, return_exceptions=True)
            captured_stdin.append(bytes(in_buf))
            captured_stdout.append(bytes(out_buf))

    servicer.exec_handler = recording_exec

    payload = (b"import hedra\nprint('modal-speed-transfer')\n" * 4000)  # ~168 KiB repetitive text
    src = tmp_path / "src.py"
    src.write_bytes(payload)
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()

    try:
        stream = AsyncSandboxStream(manager, "sandbox_gz")

        # 1. cp_to with compress=True (default): wire stdin starts with gzip magic and compresses >10x
        await stream.cp_to(src, str(remote_dir))
        assert (remote_dir / "src.py").read_bytes() == payload
        assert captured_stdin[-1][:2] == b"\x1f\x8b"
        assert len(captured_stdin[-1]) < len(payload) // 10

        # 2. cp_from with compress=True (default): wire stdout starts with gzip magic and compresses >10x
        dl_gz = tmp_path / "dl_gz.py"
        await stream.cp_from(str(remote_dir / "src.py"), dl_gz)
        assert dl_gz.read_bytes() == payload
        assert captured_stdout[-1][:2] == b"\x1f\x8b"
        assert len(captured_stdout[-1]) < len(payload) // 10

        # 3. compress=False sends raw uncompressed tar in both directions
        await stream.cp_to(src, str(remote_dir / "raw.py"), compress=False)
        assert (remote_dir / "raw.py").read_bytes() == payload
        assert captured_stdin[-1][:2] != b"\x1f\x8b"
        assert len(captured_stdin[-1]) >= len(payload)

        dl_raw = tmp_path / "dl_raw.py"
        await stream.cp_from(str(remote_dir / "raw.py"), dl_raw, compress=False)
        assert dl_raw.read_bytes() == payload
        assert captured_stdout[-1][:2] != b"\x1f\x8b"
        assert len(captured_stdout[-1]) >= len(payload)

        # 4. Graceful fallback when remote image has `sh` + `tar` but NO `gzip` in PATH
        nogz_bin = tmp_path / "nogz_bin"
        nogz_bin.mkdir()
        for tool in ("sh", "tar"):
            resolved = shutil.which(tool)
            assert resolved is not None
            os.symlink(resolved, nogz_bin / tool)
        override_path[0] = str(nogz_bin)

        await stream.cp_to(src, str(remote_dir / "nogz.py"), compress=True)
        assert (remote_dir / "nogz.py").read_bytes() == payload
        assert captured_stdin[-1][:2] != b"\x1f\x8b"

        dl_nogz = tmp_path / "dl_nogz.py"
        await stream.cp_from(str(remote_dir / "nogz.py"), dl_nogz, compress=True)
        assert dl_nogz.read_bytes() == payload
        assert captured_stdout[-1][:2] != b"\x1f\x8b"
    finally:
        await manager.aclose()


async def test_cp_from_truncated_gzip_raises(
    grpc_broker: tuple[str, _FakeSessionServicer],
    tmp_path: Path,
) -> None:
    import zlib

    broker_url, servicer = grpc_broker
    manager, _ = _make_manager(broker_url)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"hello world\n" * 500
        ti = tarfile.TarInfo(name="a.txt")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    comp = zlib.compressobj(level=1, wbits=31)
    gz_full = comp.compress(buf.getvalue()) + comp.flush(zlib.Z_FINISH)
    gz_truncated = gz_full[:-12]  # strip gzip trailer + tail

    async def truncated_gz_handler(request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(
            data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=gz_truncated)
        )
        yield session_pb2.ExecServerFrame(exit_code=0)

    servicer.exec_handler = truncated_gz_handler
    try:
        stream = AsyncSandboxStream(manager, "sandbox_trunc_gz")
        with pytest.raises(SandboxStreamError) as exc_info:
            await stream.cp_from("/remote/a.txt", tmp_path / "out.txt")
        assert exc_info.value.code == "internal"
        assert "truncated" in exc_info.value.message or "corrupt" in exc_info.value.message
    finally:
        await manager.aclose()

