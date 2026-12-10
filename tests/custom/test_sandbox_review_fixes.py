"""Regression tests for PR #156 review findings (D5, R1-R33, T1-T3, B1)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import gzip
import io
import json
import os
import queue
import subprocess
import sys
import tarfile
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

from hedra import AsyncHedra, AsyncSandbox, Hedra, Secret, SyncSandbox
from hedra.sandbox_stream import (
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    SandboxStreamError,
    SessionCredentials,
)
from hedra.sandbox_stream._http import _generated_sandboxes_client
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc
from hedra.sandbox_stream.stream import (
    _AsyncQueueWriter,
    _AutoGunzipDecoder,
    _extract_tar,
    _local_name,
    _QueueReader,
    _safe_join,
)
from hedra.sandbox_stream.sync import _SyncLoopRunner

# ------------------------------------------------------------------ 1. Lazy grpc / protobuf import (D5 + R4 + R33)


def test_clean_import_hedra_without_grpc_or_protobuf() -> None:
    """``from hedra import Hedra, AsyncHedra`` must succeed even when grpc and google.protobuf are unavailable."""
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    script = f"""
import sys
sys.path.insert(0, {src_dir!r})

class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "grpc" or fullname.startswith("grpc.") or fullname == "google.protobuf" or fullname.startswith("google.protobuf."):
            raise ModuleNotFoundError(f"blocked {{fullname}}")
        return None

sys.meta_path.insert(0, _Blocker())

import hedra
from hedra import Hedra, AsyncHedra, Sandbox, AsyncSandbox, SyncSandbox, Image, Secret, Volume

assert "grpc" not in sys.modules
assert "grpc.aio" not in sys.modules
assert "google.protobuf" not in sys.modules
assert Sandbox is SyncSandbox

c = Hedra(api_key="k")
ac = AsyncHedra(api_key="k")
assert "grpc" not in sys.modules

# Invoking gRPC streaming without the sandbox extra raises a clear ImportError with install hint.
import asyncio
from datetime import datetime, timedelta, timezone
from hedra.sandbox_stream import AsyncSandboxSessionManager, AsyncSandboxStream, SessionCredentials

async def _mint(_sb, _rep):
    return SessionCredentials(
        token="tok",
        broker_url="http://127.0.0.1:59999",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )

async def _run():
    mgr = AsyncSandboxSessionManager(_mint)
    stream = AsyncSandboxStream(mgr, "sb_1")
    try:
        await stream.exec(["echo", "hi"])
    except ImportError as exc:
        assert "hedra-sdk[sandbox]" in str(exc), f"unexpected ImportError: {{exc}}"
        return
    raise AssertionError("expected ImportError when grpc is missing")

asyncio.run(_run())
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ------------------------------------------------------------------ 2. Default stop_after_inactive_seconds (D5 + B1)


async def test_create_default_idle_timeout_and_explicit_opt_out() -> None:
    bodies: list[dict[str, Any]] = []
    headers_seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode()))
        headers_seen.append(dict(request.headers))
        return httpx.Response(201, json={"id": f"sb_{len(bodies)}", "name": "x", "status": "active"})

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    # Default omits arg -> sends stop_after_inactive_seconds=3600 + auto UUID Idempotency-Key
    await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert bodies[0]["stop_after_inactive_seconds"] == 3600
    auto_key = headers_seen[0].get("idempotency-key")
    assert auto_key is not None
    uuid.UUID(auto_key)  # valid UUID

    # Explicit stop_after_inactive_seconds=None opts out
    await AsyncSandbox.create(client, image="python:3.12-slim", stop_after_inactive_seconds=None, wait=False)
    assert "stop_after_inactive_seconds" not in bodies[1]

    # Explicit idle_timeout=None also opts out
    await AsyncSandbox.create(client, image="python:3.12-slim", idle_timeout=None, wait=False)
    assert "stop_after_inactive_seconds" not in bodies[2]

    # Explicit stop_after_inactive_seconds=600 forwards 600
    await AsyncSandbox.create(client, image="python:3.12-slim", stop_after_inactive_seconds=600, wait=False)
    assert bodies[3]["stop_after_inactive_seconds"] == 600

    # Specifying both raises ValueError
    with pytest.raises(ValueError, match="stop_after_inactive_seconds"):
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            idle_timeout=300,
            stop_after_inactive_seconds=600,
            wait=False,
        )


# ------------------------------------------------------------------ 3. Idempotency-Key, 409 ALREADY_IN_PROGRESS, POST cancel leak guard, R15, R3, R25 (T1 + T3)


async def test_create_idempotency_key_and_409_already_in_progress_retry() -> None:
    seen_keys: list[str] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_keys.append(request.headers["Idempotency-Key"])
        if attempts < 3:
            return httpx.Response(
                409,
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "sandbox creation in progress"}},
            )
        return httpx.Response(201, json={"id": "sb_idem", "name": "idem", "status": "active"})

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sb = await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert sb.id == "sb_idem"
    assert attempts == 3
    assert len(set(seen_keys)) == 1
    uuid.UUID(seen_keys[0])


async def test_create_cancel_mid_post_recovers_and_stops_leaked_sandbox() -> None:
    post_started = asyncio.Event()
    stopped_ids: list[str] = []
    seen_keys: list[str] = []
    post_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            post_count += 1
            seen_keys.append(request.headers["Idempotency-Key"])
            if post_count == 1:
                post_started.set()
                # Simulate slow `up` window during which caller cancels
                await asyncio.sleep(10.0)
            if post_count in (2, 3):
                # Real server behavior: answers 409 in-progress while POST #1 is still committing
                return httpx.Response(
                    409,
                    headers={"Retry-After": "0.02"},
                    json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "sandbox creation in progress"}},
                )
            return httpx.Response(
                201,
                json={"id": "sb_leaked_mid_post", "name": "slow", "status": "active"},
            )
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_leaked_mid_post/stop":
            stopped_ids.append("sb_leaked_mid_post")
            return httpx.Response(200, json={"id": "sb_leaked_mid_post", "name": "slow", "status": "ended"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def _do_create() -> AsyncSandbox:
        return await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)

    task = asyncio.create_task(_do_create())
    await asyncio.wait_for(post_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Recovery replayed through 409 in-progress with the SAME Idempotency-Key and stopped the leaked sandbox!
    assert len(seen_keys) == 4
    assert len(set(seen_keys)) == 1
    assert stopped_ids == ["sb_leaked_mid_post"]


async def test_create_cleanup_failure_attaches_sandbox_id_and_error_r15_t3() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_42", "name": "x", "status": "active"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_42/tunnels":
            return httpx.Response(
                400, json={"error": {"code": "invalid_argument", "message": "Tunnels are not enabled."}}
            )
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_42/stop":
            return httpx.Response(503, json={"error": {"code": "unavailable", "message": "stop failed"}})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(client, name="x", wait=False, encrypted_ports=[8080])
    assert exc_info.value.code == "invalid_argument"
    assert exc_info.value.details["sandbox_id"] == "sb_42"
    assert "cleanup_error" in exc_info.value.details
    assert "stop failed" in exc_info.value.details["cleanup_error"]

    # Also verify terminate() directly propagates non-404 errors (T3)
    sb = AsyncSandbox(client, {"id": "sb_42", "name": "x", "status": "active"})
    with pytest.raises(SandboxStreamError) as term_exc:
        await sb.terminate()
    assert term_exc.value.details.get("http_status") == 503


async def test_idempotency_key_forwarded_on_generated_and_sync_and_namespace_paths() -> None:
    captured_override_headers: list[dict[str, str]] = []

    async def fake_create(**kwargs: Any) -> Any:
        opts = kwargs.get("request_options") or {}
        captured_override_headers.append(dict(opts.get("additional_headers") or {}))
        return SimpleNamespace(id="sb_ov", name="ov", status="active")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: pytest.fail("HTTP should not be called"))
        ),
    )
    client.sandboxes = SimpleNamespace(create=fake_create)  # type: ignore[assignment]
    sb = await client.sandboxes.create(wait=False, idempotency_key="explicit-key-1")
    assert sb.id == "sb_ov"
    assert captured_override_headers[-1]["Idempotency-Key"] == "explicit-key-1"

    # Auto-generated when omitted
    await client.sandboxes.create(wait=False)
    uuid.UUID(captured_override_headers[-1]["Idempotency-Key"])

    # Sync + namespace path
    sync_client = Hedra(api_key="test-key", sandbox_async_client=client)
    try:
        sb_sync = sync_client.sandboxes.create(wait=False, idempotency_key="sync-key-1")
        assert sb_sync.id == "sb_ov"
        assert captured_override_headers[-1]["Idempotency-Key"] == "sync-key-1"
    finally:
        # T3: verify close_sandbox_streams actually shuts down the sync runner thread!
        runner = sync_client._sandbox_sync_runner
        assert runner is not None and runner._thread is not None and runner._thread.is_alive()
        thread = runner._thread
        sync_client.close_sandbox_streams()
        assert sync_client._sandbox_sync_runner is None
        assert runner._closed is True
        assert not thread.is_alive()


def test_sync_keyboard_interrupt_waits_for_shielded_cleanup_r3() -> None:
    cleanup_completed = threading.Event()
    started = threading.Event()

    async def slow_create_with_shielded_cleanup() -> str:
        started.set()
        try:
            await asyncio.sleep(10.0)
            return "ok"
        except asyncio.CancelledError:

            async def _terminate() -> None:
                await asyncio.sleep(0.05)
                cleanup_completed.set()

            await asyncio.shield(_terminate())
            raise

    runner = _SyncLoopRunner()
    try:
        # Simulate KeyboardInterrupt raised from future.result() inside runner.run()
        orig_rc = asyncio.run_coroutine_threadsafe

        def fake_rc(coro: Any, loop: Any) -> Any:
            fut = orig_rc(coro, loop)

            class _InterruptingFuture:
                def result(self, timeout: float | None = None) -> Any:
                    assert started.wait(timeout=2.0)
                    raise KeyboardInterrupt()

                def cancel(self) -> bool:
                    return fut.cancel()

            return _InterruptingFuture()

        import hedra.sandbox_stream.sync as sync_mod

        orig_fn = sync_mod.asyncio.run_coroutine_threadsafe
        sync_mod.asyncio.run_coroutine_threadsafe = fake_rc  # type: ignore[assignment]
        try:
            with pytest.raises(KeyboardInterrupt):
                runner.run(slow_create_with_shielded_cleanup())
        finally:
            sync_mod.asyncio.run_coroutine_threadsafe = orig_fn  # type: ignore[assignment]

        # Cleanup MUST have completed BEFORE runner.run() returned to caller/close()!
        assert cleanup_completed.is_set()
    finally:
        runner.close()


def test_sync_loop_runner_rejects_forked_pid_r25(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _SyncLoopRunner()
    try:
        assert runner.run(asyncio.sleep(0, result="parent-ok")) == "parent-ok"
        fake_child_pid = os.getpid() + 99999
        monkeypatch.setattr(os, "getpid", lambda: fake_child_pid)
        with pytest.raises(RuntimeError, match="os.fork"):
            runner.run(asyncio.sleep(0))
        # Calling close() in the forked child must return immediately without touching parent loop
        runner.close()
    finally:
        monkeypatch.undo()
        runner.close()


# ------------------------------------------------------------------ 4. Python 3.10 concurrent.futures.TimeoutError in cp_to (R7)


async def test_queue_writer_retries_concurrent_futures_timeout_error_r7() -> None:
    loop = asyncio.get_running_loop()
    send_q: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue(maxsize=1)
    stop = threading.Event()
    writer = _AsyncQueueWriter(send_q, loop, stop)

    # Fill queue so _put blocks and hits timeout at least once, and explicitly simulate
    # Python 3.10's distinct concurrent.futures.TimeoutError!
    await send_q.put(b"initial")
    calls = 0

    orig_rc = asyncio.run_coroutine_threadsafe

    class _FakeFut:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def result(self, timeout: float | None = None) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise concurrent.futures.TimeoutError()
            return self._inner.result(timeout=timeout)

        def cancel(self) -> bool:
            return self._inner.cancel()

    import hedra.sandbox_stream.stream as stream_mod

    orig_fn = stream_mod.asyncio.run_coroutine_threadsafe

    def wrapped_rc(coro: Any, lp: Any) -> Any:
        return _FakeFut(orig_rc(coro, lp))

    stream_mod.asyncio.run_coroutine_threadsafe = wrapped_rc  # type: ignore[assignment]
    try:

        async def drain() -> bytes | BaseException | None:
            await asyncio.sleep(0.05)
            first = await send_q.get()
            assert first == b"initial"
            return await send_q.get()

        drainer = asyncio.create_task(drain())
        await asyncio.to_thread(writer._put, b"second")
        got = await drainer
        assert got == b"second"
        assert calls >= 2
    finally:
        stream_mod.asyncio.run_coroutine_threadsafe = orig_fn  # type: ignore[assignment]


# ------------------------------------------------------------------ 5. Client-side exec/spawn/exec_tty timeout enforcement (R8 + R8s1 + R8s2)


class _HangingExecServicer(session_pb2_grpc.SessionServiceServicer):
    """Simulates a legacy broker that ignores ExecStart.timeout_seconds and never exits."""

    def __init__(self) -> None:
        self.cancelled_count = 0

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"partial"))
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            self.cancelled_count += 1
            raise
        yield session_pb2.ExecServerFrame(exit_code=0)


async def test_client_side_timeout_enforcement_for_exec_spawn_and_tty_r8() -> None:
    servicer = _HangingExecServicer()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    broker_url = f"127.0.0.1:{port}"

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        from datetime import datetime, timedelta, timezone

        return SessionCredentials(
            token="tok",
            broker_url=broker_url,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_hang")
    try:
        # 1. exec(timeout=0.15) enforces client-side deadline and returns timed_out=True
        res = await asyncio.wait_for(stream.exec(["sleep", "999"], timeout=0.15), timeout=5.0)
        assert res.timed_out is True
        assert res.exit_code == 124
        assert res.stdout == b"partial"

        # 2. spawn(timeout=0.15) enforces client-side deadline and sets proc.timed_out=True
        async with await stream.spawn(["sleep", "999"], timeout=0.15) as proc:
            rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
            assert rc == 124
            assert proc.timed_out is True
            assert await proc.stdout.read() == b"partial"

        # 3. exec_tty(timeout=0.15) enforces client-side deadline and sets tty.timed_out=True
        async with stream.exec_tty(["sleep", "999"], timeout=0.15) as tty:
            chunks = [c async for c in tty.read_output()]
            assert b"".join(chunks) == b"partial"
            assert tty.timed_out is True
            assert tty.exit_code == 124
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ 6. list(labels=) local filtering + members=False (R20 + R23) + Secret env_var refusal (R22)


async def test_list_locally_filters_labels_and_always_sends_members_r20_r23() -> None:
    seen_queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(dict(request.url.params))
        # Simulate an older server that IGNORES ?label= and returns all sandboxes
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "sb_match", "name": "a", "status": "active", "labels": {"run": "42", "env": "ci"}},
                    {"id": "sb_other", "name": "b", "status": "active", "labels": {"run": "99"}},
                    {"id": "sb_unlabeled", "name": "c", "status": "active"},
                ],
                "next_cursor": None,
            },
        )

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    matched = await AsyncSandbox.list(client, labels={"run": "42"})
    assert [s.id for s in matched] == ["sb_match"]
    # Must explicitly send members=false (never omit and rely on server's members=true default)
    assert seen_queries[0].get("members") == "false"


async def test_exec_and_spawn_refuse_renamed_named_secret_r22() -> None:
    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        from datetime import datetime, timedelta, timezone

        return SessionCredentials(
            token="tok",
            broker_url="127.0.0.1:59999",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_sec")
    renamed = Secret.from_name("OPENAI_PROD", env_var="OPENAI_API_KEY")

    with pytest.raises(ValueError, match="only supported at sandbox create"):
        await stream.exec(["env"], secrets=[renamed])
    with pytest.raises(ValueError, match="only supported at sandbox create"):
        await stream.spawn(["env"], secrets=[renamed])


# ------------------------------------------------------------------ 7. Windows path traversal (R9) + bsdtar NUL padding (T2s1) + T2 totals/leaf-symlink


def test_cp_from_rejects_windows_backslash_drive_and_traversal_and_allows_posix_names_r9_nf4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. On POSIX, '..' and NUL and absolute paths are rejected, while legal POSIX names with ':' or '\' pass (N-F4).
    for bad in ("results/../../escape.txt", "/etc/passwd", "results/bad\x00name"):
        with pytest.raises(SandboxStreamError) as exc_info:
            _local_name(bad, "results", "results")
        assert exc_info.value.code == "invalid_argument"

    for good in (
        "results/a:b.txt",
        "results/C:foo",
        "results/dosdevices/c:",
        r"results/dev-disk-by\x2duuid.device",
    ):
        mapped = _local_name(good, "results", "results")
        assert mapped == good

    # End-to-end POSIX extraction of legal ':' and '\' filenames succeeds on POSIX
    if os.sep == "/":
        buf_ok = io.BytesIO()
        with tarfile.open(fileobj=buf_ok, mode="w") as tf:
            for member_name, payload in (
                ("results/a:b.txt", b"colon"),
                ("results/C:foo", b"drive-like"),
                (r"results/dev-disk-by\x2duuid.device", b"systemd"),
            ):
                ti = tarfile.TarInfo(name=member_name)
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
        q_ok: queue.Queue[bytes | Any] = queue.Queue()
        q_ok.put(buf_ok.getvalue())
        q_ok.put(None)
        dest_ok = tmp_path / "posix_ok"
        dest_ok.mkdir()
        _extract_tar(_QueueReader(q_ok), str(dest_ok), "results", "results", umask=0o022)
        assert (dest_ok / "results" / "a:b.txt").read_bytes() == b"colon"
        assert (dest_ok / "results" / "C:foo").read_bytes() == b"drive-like"
        assert (dest_ok / "results" / r"dev-disk-by\x2duuid.device").read_bytes() == b"systemd"

    # 2. Under a Windows/ntpath model, backslashes, drive prefixes, and NTFS streams are rejected (R9).
    import ntpath

    monkeypatch.setattr(os, "sep", "\\")
    monkeypatch.setattr(os, "altsep", "/")
    monkeypatch.setattr(os.path, "splitdrive", ntpath.splitdrive)
    for bad in (
        r"results\..\..\..\evil.bat",
        r"results/..\..\..\evil.bat",
        "results/C:\\x.bat",
        "results/C:evil.bat",
        "results/a:stream",
        "results/sub\\..\\..\\up",
        "results/../../escape.txt",
        "/etc/passwd",
    ):
        with pytest.raises(SandboxStreamError) as exc_info:
            _local_name(bad, "results", "results")
        assert exc_info.value.code == "invalid_argument"

    for bad_rel in (r"sub\..\evil", "C:evil", "sub/C:\\evil", "a:stream", "a/../b"):
        with pytest.raises(SandboxStreamError) as exc_info2:
            _safe_join(str(tmp_path), bad_rel)
        assert exc_info2.value.code == "invalid_argument"

    # End-to-end _extract_tar with malicious backslash archive member under Windows model
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name=r"results/..\..\evil.bat")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    recv_q: queue.Queue[bytes | Any] = queue.Queue()
    recv_q.put(buf.getvalue())
    recv_q.put(None)
    dest = tmp_path / "dl"
    dest.mkdir()
    with pytest.raises(SandboxStreamError) as exc_info3:
        _extract_tar(_QueueReader(recv_q), str(dest), "results", "results", umask=0o022)
    assert exc_info3.value.code == "invalid_argument"
    assert not (tmp_path / "evil.bat").exists()


def test_bsdtar_nul_padded_gzip_and_leaf_symlink_refusal_t2(tmp_path: Path) -> None:
    # 1. T2s1: bsdtar pads gzip output with NULs to 10240-byte block boundary
    payload = b"hello from bsdtar\n"
    gz = gzip.compress(payload)
    padded = gz + (b"\x00" * (10240 - len(gz)))
    dec = _AutoGunzipDecoder()
    out = dec.feed(padded) + dec.finish()
    assert out == payload

    # Trailing non-NUL garbage after NUL padding still fails
    dec2 = _AutoGunzipDecoder()
    with pytest.raises(Exception):
        dec2.feed(gz + b"\x00\x00garbage")

    # 2. T2: leaf hardlink to copy's top is refused
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        top = tarfile.TarInfo(name="pkg")
        top.type = tarfile.DIRTYPE
        tf.addfile(top)
        lnk = tarfile.TarInfo(name="pkg/hard")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg"
        tf.addfile(lnk)
    recv_q: queue.Queue[bytes | Any] = queue.Queue()
    recv_q.put(buf.getvalue())
    recv_q.put(None)
    with pytest.raises(SandboxStreamError, match="hard link to the copy's top"):
        _extract_tar(_QueueReader(recv_q), str(tmp_path), "pkg", "pkg", umask=0o022)


async def test_cp_from_rejects_missing_gnu_totals_t2(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name="a.txt")
        data = b"ok"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    good_tar = buf.getvalue()

    class _MissingTotalsServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=b"[hedra-cp] totals\n")
            )
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=good_tar)
            )
            # GNU marker announced, but no `Total bytes written:` line emitted!
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_MissingTotalsServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        from datetime import datetime, timedelta, timezone

        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tot")
    try:
        with pytest.raises(SandboxStreamError, match="did not report bytes written"):
            await stream.cp_from("/remote/a.txt", tmp_path / "a.txt", compress=False)
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ 8. R5 post-#143 generated client isolation & R6/R6b exports


def test_r5_helpers_ignore_fern_generated_sandboxes_property() -> None:
    class _FakeBaseWithFernSandboxes:
        @property
        def sandboxes(self) -> Any:
            return SimpleNamespace(create=lambda **_kw: pytest.fail("Fern generated client called!"))

    # Without explicit `_sandboxes_generated_override`, `_generated_sandboxes_client` returns None
    fake = _FakeBaseWithFernSandboxes()
    assert _generated_sandboxes_client(fake) is None

    # Only explicit assignment (`client.sandboxes = override`) sets `_sandboxes_generated_override`
    ac = AsyncHedra(api_key="test-key")
    assert _generated_sandboxes_client(ac) is None
    override = SimpleNamespace(create=lambda **_kw: None)
    ac.sandboxes = override  # type: ignore[assignment]
    assert _generated_sandboxes_client(ac) is override


def test_r6_and_r6b_top_level_exports() -> None:
    import hedra.types

    assert hedra.Sandbox is SyncSandbox
    assert hedra.client.Sandbox is SyncSandbox
    assert len(hedra.__all__) == len(set(hedra.__all__)), "hedra.__all__ must not contain duplicates"
    generated_types = set(hedra.types.__all__)
    for colliding in ("SandboxEvent", "SandboxConnectToken", "SandboxSnapshot", "SandboxTunnel"):
        # Hand-owned exports never claim these 4 DTO names (safe both before and after generated types include them).
        assert colliding not in hedra._HAND_SANDBOX_EXPORTS
        assert hasattr(hedra.sandbox_stream, colliding)
        if colliding not in generated_types:
            assert colliding not in hedra.__all__
            assert not hasattr(hedra, colliding)


def test_s1r1_hand_sandbox_exports_do_not_overlap_generated_hedra_types() -> None:
    import hedra.types

    hand_exports = set(hedra._HAND_SANDBOX_EXPORTS)
    generated_types = set(hedra.types.__all__)
    assert hand_exports, "expected non-empty _HAND_SANDBOX_EXPORTS"
    assert generated_types, "expected non-empty hedra.types.__all__"
    overlap = sorted(hand_exports & generated_types)
    assert not overlap, (
        "Hand-owned sandbox export(s) overlap generated hedra.types; "
        "rename the conflicting generated type or remove it from _HAND_SANDBOX_EXPORTS. "
        f"Overlapping names: {overlap}"
    )
