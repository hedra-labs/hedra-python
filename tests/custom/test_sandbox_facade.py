"""Tests for Modal-style ``Image`` builder and ``Sandbox`` async handle."""

from __future__ import annotations

import asyncio
import io
import json
import socket
import tarfile
import threading
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

import hedra
import hedra.client
from hedra import (
    AsyncHedra,
    AsyncSandbox,
    CommandResult,
    Hedra,
    Image,
    SandboxBuildError,
    SyncPortForward,
    SyncSandbox,
)
from hedra.client import (
    AsyncSandbox as ClientAsyncSandbox,
)
from hedra.client import (
    CommandResult as ClientCommandResult,
)
from hedra.client import (
    Image as ClientImage,
)
from hedra.client import (
    SandboxBuildError as ClientSandboxBuildError,
)
from hedra.client import (
    SyncPortForward as ClientSyncPortForward,
)
from hedra.client import (
    SyncSandbox as ClientSyncSandbox,
)
from hedra.sandbox_stream import (
    AsyncSandbox as StreamAsyncSandbox,
)
from hedra.sandbox_stream import (
    CommandResult as StreamCommandResult,
)
from hedra.sandbox_stream import (
    ExecResult,
    Sandbox,
    SandboxStreamError,
)
from hedra.sandbox_stream import (
    Image as StreamImage,
)
from hedra.sandbox_stream import (
    SandboxBuildError as StreamSandboxBuildError,
)
from hedra.sandbox_stream import (
    SyncPortForward as StreamSyncPortForward,
)
from hedra.sandbox_stream import (
    SyncSandbox as StreamSyncSandbox,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import _ERROR_DOMAIN
from hedra.sandbox_stream.image import _pack_build_context

# ------------------------------------------------------------------ local HTTP upload receiver


class _LocalPutServer:
    """Minimal asyncio HTTP/1.1 PUT server to verify presigned uploads end-to-end."""

    def __init__(self) -> None:
        self.received_body: bytes = b""
        self.received_headers: dict[str, str] = {}
        self.received_path: str = ""
        self.put_count: int = 0
        self._server: asyncio.AbstractServer | None = None
        self.url: str = ""

    async def __aenter__(self) -> _LocalPutServer:
        server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self._server = server
        port = server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/presigned/context.tar.gz?sig=abc"
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            header_blob = await reader.readuntil(b"\r\n\r\n")
            head_lines = header_blob.decode("latin1").split("\r\n")
            req_line = head_lines[0].split(" ")
            self.received_path = req_line[1]
            headers: dict[str, str] = {}
            for line in head_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            self.received_headers = headers
            content_len = int(headers.get("content-length", "0"))
            self.received_body = await reader.readexactly(content_len) if content_len else b""
            self.put_count += 1
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


# ------------------------------------------------------------------ in-process gRPC servicer


class _FacadeSessionServicer(session_pb2_grpc.SessionServiceServicer):
    def __init__(self) -> None:
        self.seen_argv: list[list[str]] = []
        self.disconnect_first_n_execs: int = 0
        self.exec_attempts: int = 0

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
        self.exec_attempts += 1
        if self.exec_attempts <= self.disconnect_first_n_execs:
            info = status_pb2.ErrorInfo(reason="sandbox_disconnected", domain=_ERROR_DOMAIN)
            detail = status_pb2.AnyMessage(
                type_url="type.googleapis.com/google.rpc.ErrorInfo",
                value=info.SerializeToString(),
            )
            st = status_pb2.Status(
                code=grpc.StatusCode.UNAVAILABLE.value[0],
                message="supervisor not yet attached",
                details=[detail],
            )

            class _AbortStatus(grpc.Status):  # type: ignore[misc]
                code = grpc.StatusCode.UNAVAILABLE
                details = "supervisor not yet attached"
                trailing_metadata = (("grpc-status-details-bin", st.SerializeToString()),)

            await context.abort_with_status(_AbortStatus())
        self.seen_argv.append(argv)

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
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
                proc.stdin.close()

        async def pump_out(stream: asyncio.StreamReader, kind: int) -> None:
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
            for t in (stdin_task, out_task, err_task, wait_task):
                if not t.done():
                    t.cancel()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            await asyncio.gather(stdin_task, out_task, err_task, wait_task, return_exceptions=True)

    async def PortForward(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "open"
        async for req in request_iterator:
            which = req.WhichOneof("frame")
            if which == "data":
                yield session_pb2.PortServerFrame(data=b"pf:" + bytes(req.data))
            elif which == "eof":
                yield session_pb2.PortServerFrame(eof=True)
                return


@pytest.fixture
async def grpc_broker() -> AsyncIterator[tuple[str, _FacadeSessionServicer]]:
    servicer = _FacadeSessionServicer()
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", servicer
    finally:
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ export tests


def test_public_exports_consistent() -> None:
    assert Image is ClientImage is StreamImage
    assert AsyncSandbox is ClientAsyncSandbox is StreamAsyncSandbox is Sandbox
    assert SyncSandbox is ClientSyncSandbox is StreamSyncSandbox
    assert SyncPortForward is ClientSyncPortForward is StreamSyncPortForward
    assert SandboxBuildError is ClientSandboxBuildError is StreamSandboxBuildError
    assert issubclass(SandboxBuildError, SandboxStreamError)
    # Top-level hedra and hedra.client do NOT export `Sandbox` so Fern can generate
    # `hedra.types.Sandbox` without collision.
    assert "Sandbox" not in hedra.__all__
    assert "Sandbox" not in hedra.client.__all__


# ------------------------------------------------------------------ Image tests


async def test_image_from_registry_no_build_call() -> None:
    img = Image.from_registry("nvidia/cuda:12.8.0-base")
    assert img.needs_build is False
    assert img.to_dockerfile() == "FROM nvidia/cuda:12.8.0-base\n"

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: pytest.fail("should not call build API"))
        ),
    )
    assert await img.build(client) == "nvidia/cuda:12.8.0-base"


def test_image_debian_slim_chaining_immutable_and_dockerfile_rendering() -> None:
    base = Image.debian_slim("3.12")
    assert base.needs_build is False
    assert base.base_image == "python:3.12-slim"

    built = (
        base.apt_install("curl", "git", "curl")
        .pip_install("httpx>=0.27", extra_options="--pre")
        .uv_pip_install("torch==2.5.0", "numpy")
        .env({"APP_ENV": "prod"}, WORKERS="4")
        .workdir("/workspace")
        .run_commands("mkdir -p /workspace/out", "echo ready")
        .entrypoint("python3", "-m", "app")
        .cmd("--port", "8000")
    )

    # Original stays immutable
    assert base.needs_build is False
    assert built.needs_build is True

    df = built.to_dockerfile()
    lines = df.strip().splitlines()
    assert lines[0] == "FROM python:3.12-slim"
    assert "apt-get install -y --no-install-recommends curl git" in lines[1]
    assert lines[2] == "RUN python3 -m pip install --no-cache-dir --pre 'httpx>=0.27'"
    assert "uv pip install --system --no-cache torch==2.5.0 numpy" in lines[3]
    assert lines[4] == 'ENV APP_ENV="prod" WORKERS="4"'
    assert lines[5] == "WORKDIR /workspace"
    assert lines[6] == "RUN mkdir -p /workspace/out"
    assert lines[7] == "RUN echo ready"
    assert lines[8] == 'ENTRYPOINT ["python3", "-m", "app"]'
    assert lines[9] == 'CMD ["--port", "8000"]'

    # Validation checks
    with pytest.raises(ValueError):
        base.apt_install("bad;pkg")
    with pytest.raises(ValueError):
        base.env({"SANDBOX_TOKEN": "nope"})
    with pytest.raises(ValueError):
        base.workdir("relative/dir")
    with pytest.raises(ValueError):
        base.run_commands("echo https://user:secret@example.com")
    with pytest.raises(ValueError):
        Image.from_dockerfile_text("FROM alpine\n", platform="windows/amd64")


def test_pack_build_context_deterministic_and_dockerignore(tmp_path: Path) -> None:
    ctx = tmp_path / "ctx"
    (ctx / "src").mkdir(parents=True)
    (ctx / "node_modules" / "pkg").mkdir(parents=True)
    (ctx / "src" / "main.py").write_text("print('ok')\n")
    (ctx / "src" / "debug.log").write_text("ignore me\n")
    (ctx / "src" / "keep.log").write_text("keep me\n")
    (ctx / "node_modules" / "pkg" / "index.js").write_text("ignored\n")
    (ctx / ".dockerignore").write_text("# comment\nnode_modules/\n*.log\n!src/keep.log\n")

    tar1, sha1 = _pack_build_context(str(ctx))
    tar2, sha2 = _pack_build_context(str(ctx))
    assert tar1 == tar2
    assert sha1 == sha2

    with tarfile.open(fileobj=io.BytesIO(tar1), mode="r:gz") as tf:
        names = [m.name for m in tf.getmembers()]
        for m in tf.getmembers():
            assert m.uid == 0 and m.gid == 0 and m.mtime == 0

    assert "src/main.py" in names
    assert "src/keep.log" in names
    assert "src/debug.log" not in names
    assert all(not n.startswith("node_modules") for n in names)


async def test_image_from_dockerfile_build_upload_and_poll(tmp_path: Path) -> None:
    ctx = tmp_path / "build_ctx"
    ctx.mkdir()
    (ctx / "app.py").write_text("print('hello')\n")
    (ctx / ".git").mkdir()
    (ctx / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    df_path = ctx / "Dockerfile"
    df_path.write_text("FROM python:3.12-slim\nCOPY app.py /app.py\n")

    img = Image.from_dockerfile(
        df_path,
        context_dir=ctx,
        build_args={"VERSION": "1.2.3"},
        target="runtime",
        platform="linux/amd64",
    )

    async with _LocalPutServer() as put_server:
        requests_log: list[tuple[str, str, Any]] = []
        poll_count = 0

        def http_handler(request: httpx.Request) -> httpx.Response:
            nonlocal poll_count
            body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
            requests_log.append((request.method, str(request.url), body))
            path = request.url.path

            if request.method == "POST" and path == "/v3/sandboxes/builds/contexts":
                return httpx.Response(
                    200,
                    json={
                        "context_uri": "s3://builds/ctx/abc",
                        "sha256": body["sha256"],
                        "size_bytes": body["size_bytes"],
                        "upload_url": put_server.url,
                        "upload_headers": {"Content-Type": "application/gzip", "X-Upload-Check": "ok"},
                        "reused": False,
                    },
                )
            if request.method == "POST" and path == "/v3/sandboxes/builds":
                return httpx.Response(
                    202,
                    json={
                        "id": "build_1234",
                        "status": "queued",
                        "image": None,
                        "reused": False,
                    },
                )
            if request.method == "GET" and path == "/v3/sandboxes/builds/build_1234":
                poll_count += 1
                if poll_count == 1:
                    return httpx.Response(200, json={"id": "build_1234", "status": "building"})
                return httpx.Response(
                    200,
                    json={
                        "id": "build_1234",
                        "status": "succeeded",
                        "image": "registry.hedra.internal/ws/app@sha256:deadbeef",
                    },
                )
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")

        client = AsyncHedra(
            api_key="super-secret-api-key",
            httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
        )
        image_ref = await img.build(client, force=True, poll_interval=0.01)

    assert image_ref == "registry.hedra.internal/ws/app@sha256:deadbeef"
    assert put_server.put_count == 1
    assert put_server.received_headers.get("x-upload-check") == "ok"
    assert put_server.received_headers.get("content-type") == "application/gzip"
    # Presigned PUT must NEVER carry Hedra API credentials
    assert "authorization" not in put_server.received_headers
    assert "x-api-key" not in put_server.received_headers

    # Verify build payload
    build_req = [b for m, u, b in requests_log if m == "POST" and u.endswith("/v3/sandboxes/builds")][0]
    assert build_req == {
        "dockerfile": "FROM python:3.12-slim\nCOPY app.py /app.py\n",
        "context_uri": "s3://builds/ctx/abc",
        "build_args": {"VERSION": "1.2.3"},
        "target": "runtime",
        "platform": "linux/amd64",
        "force": True,
    }


async def test_image_build_reused_context_skips_upload_and_failure_raises_build_error(
    tmp_path: Path,
) -> None:
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "f.txt").write_text("data")
    img = Image.from_dockerfile_text("FROM alpine:3.20\nCOPY f.txt /f.txt\n", context_dir=ctx)

    def http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes/builds/contexts":
            return httpx.Response(
                200,
                json={
                    "context_uri": "s3://builds/ctx/reused",
                    "upload_url": "http://127.0.0.1:1/must-not-be-called",
                    "upload_headers": {},
                    "reused": True,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/builds":
            return httpx.Response(
                202,
                json={"id": "build_fail", "status": "queued"},
            )
        if request.method == "GET" and path == "/v3/sandboxes/builds/build_fail":
            return httpx.Response(
                200,
                json={
                    "id": "build_fail",
                    "status": "failed",
                    "failure": {
                        "code": "dockerfile_error",
                        "message": "RUN step exited 1",
                        "log_tail": "Step 2/2 : RUN false\nexit code: 1",
                    },
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    with pytest.raises(SandboxBuildError) as exc_info:
        await img.build(client, poll_interval=0.01)

    err = exc_info.value
    assert err.code == "dockerfile_error"
    assert err.message == "RUN step exited 1"
    assert err.build_id == "build_fail"
    assert err.log_tail == "Step 2/2 : RUN false\nexit code: 1"


async def test_image_build_cancellation_calls_cancel_endpoint() -> None:
    img = Image.debian_slim("3.12").run_commands("sleep 60")
    cancelled_called = asyncio.Event()
    polled = asyncio.Event()

    def http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes/builds":
            return httpx.Response(202, json={"id": "build_cancel", "status": "building"})
        if request.method == "GET" and path == "/v3/sandboxes/builds/build_cancel":
            polled.set()
            return httpx.Response(200, json={"id": "build_cancel", "status": "building"})
        if request.method == "POST" and path == "/v3/sandboxes/builds/build_cancel/cancel":
            cancelled_called.set()
            return httpx.Response(200, json={"id": "build_cancel", "status": "cancelled"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    task = asyncio.create_task(img.build(client, poll_interval=0.02))
    await asyncio.wait_for(polled.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled_called.wait(), timeout=2.0)


# ------------------------------------------------------------------ Sandbox tests


async def test_sandbox_create_payload_options_and_validation() -> None:
    captured: list[tuple[httpx.Request, dict[str, Any]]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        captured.append((request, body))
        return httpx.Response(
            201,
            json={
                "id": f"sandbox_{len(captured)}",
                "name": body.get("name") or f"sbx-auto-{len(captured)}",
                "status": "active",
                "gpu": body.get("gpu"),
                "url": None,
                "internet_url": None,
            },
        )

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    # 1. Single GPU + flat resources + block_network + spot + idle default True + omitted name
    sb1 = await AsyncSandbox.create(
        client,
        image="python:3.12-slim",
        gpu="h100:1",
        cpu=8,
        memory_gb=64,
        scratch_gb=200,
        shm_gb=16,
        timeout=3600,
        idle_timeout=300,
        block_network=True,
        spot=True,
        env={"A": "1", "SECRET": {"ref": "MY_SECRET"}},
        idempotency_key="idem-key-1",
        wait=False,
    )
    assert sb1.id == "sandbox_1"
    assert sb1.name == "sbx-auto-1"
    assert sb1.gpu == "h100:1"
    req1, body1 = captured[0]
    assert req1.headers["Idempotency-Key"] == "idem-key-1"
    assert "name" not in body1
    assert body1 == {
        "image": "python:3.12-slim",
        "gpu": "h100:1",
        "resources": {"cpu": 8, "memory_gb": 64, "scratch_gb": 200, "shm_gb": 16},
        "idle": True,
        "env": {"A": "1", "SECRET": {"ref": "MY_SECRET"}},
        "ttl_seconds": 3600,
        "stop_after_inactive_seconds": 300,
        "egress": {"mode": "none"},
        "spot": {},
    }

    # 2. GPU fallback list + command (idle defaults False) + host/cidr allowlist + explicit name + ports
    sb2 = await client.create_sandbox(
        image="python:3.12-slim",
        name="worker-1",
        gpu=["h100:1", "a100:1", "l40s:1"],
        command=["python3", "serve.py"],
        host_allowlist=["api.github.com"],
        cidr_allowlist=["203.0.113.0/24"],
        ports=[{"port": 8000, "auth": "token"}],
        replicas=2,
        wait=False,
    )
    assert sb2.name == "worker-1"
    _, body2 = captured[1]
    assert body2 == {
        "image": "python:3.12-slim",
        "name": "worker-1",
        "gpu": "h100:1",
        "gpu_fallbacks": ["a100:1", "l40s:1"],
        "command": ["python3", "serve.py"],
        "idle": False,
        "egress": {
            "cidrs": ["203.0.113.0/24"],
            "hosts": ["api.github.com"],
        },
        "ports": [{"port": 8000, "auth": "token"}],
        "replicas": 2,
    }

    # 3. Invalid combinations raise ValueError
    with pytest.raises(ValueError, match="combine egress"):
        await Sandbox.create(
            client,
            image="python:3.12-slim",
            egress={"mode": "all"},
            block_network=True,
        )
    with pytest.raises(ValueError, match="block_network"):
        await Sandbox.create(
            client,
            image="python:3.12-slim",
            block_network=True,
            host_allowlist=["example.com"],
        )
    with pytest.raises(ValueError, match="command and idle=True"):
        await Sandbox.create(
            client,
            image="python:3.12-slim",
            command=["sleep", "10"],
            idle=True,
        )


async def test_sandbox_end_to_end_context_manager_exec_cp_port_forward_and_terminate(
    grpc_broker: tuple[str, _FacadeSessionServicer],
    tmp_path: Path,
) -> None:
    broker_url, servicer = grpc_broker
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    get_count = 0
    stopped_ids: list[str] = []
    patch_bodies: list[dict[str, Any]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}

        if request.method == "POST" and path == "/v3/sandboxes/builds":
            return httpx.Response(
                200,
                json={
                    "id": "build_e2e",
                    "status": "succeeded",
                    "image": "registry.hedra.internal/ws/e2e@sha256:1111",
                    "reused": True,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes":
            assert body["image"] == "registry.hedra.internal/ws/e2e@sha256:1111"
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_e2e",
                    "name": "e2e-box",
                    "status": "creating",
                    "gpu": "h100:1",
                    "url": "https://e2e-box.hedra.internal",
                    "internet_url": None,
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_e2e":
            get_count += 1
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_e2e",
                    "name": "e2e-box",
                    "status": "active" if get_count >= 2 else "creating",
                    "gpu": "h100:1",
                    "url": "https://e2e-box.hedra.internal",
                    "internet_url": "https://e2e-box.hedra.run",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "sandbox_e2e", "name": "e2e-box", "status": "active", "gpu": "h100:1"}
                    ],
                    "next_cursor": None,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_e2e/session":
            return httpx.Response(
                200,
                json={
                    "token": "e2e-session-jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": 0,
                },
            )
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_e2e":
            patch_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_e2e",
                    "name": "e2e-box",
                    "status": "active",
                    "gpu": "h100:1",
                    "ttl_ends_at": body["ttl_ends_at"],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_e2e/stop":
            stopped_ids.append("sandbox_e2e")
            if len(stopped_ids) > 1:
                return httpx.Response(
                    404,
                    json={"error": {"code": "NOT_FOUND", "message": "already gone"}},
                )
            return httpx.Response(
                200,
                json={"id": "sandbox_e2e", "name": "e2e-box", "status": "stopping", "gpu": "h100:1"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    img = Image.debian_slim("3.12").run_commands("echo built")

    try:
        async with AsyncSandbox.create(client, image=img, gpu="h100:1", poll_interval=0.01) as sb:
            assert sb.id == "sandbox_e2e"
            assert sb.status == "active"
            assert sb.url == "https://e2e-box.hedra.internal"
            assert sb.internet_url == "https://e2e-box.hedra.run"
            assert get_count == 2

            # 1. exec with str shell form & Sequence[str] argv form returns text-first CommandResult
            r_str = await sb.exec("printf 'from-shell'")
            assert r_str == CommandResult(
                exit_code=0,
                stdout="from-shell",
                stderr="",
                stdout_bytes=b"from-shell",
                stderr_bytes=b"",
                timed_out=False,
            )
            assert r_str.ok is True
            assert r_str.raise_for_status() is r_str
            assert servicer.seen_argv[-1] == ["bash", "-c", "printf 'from-shell'"]

            r_argv = await sb.exec(["printf", "from-argv"])
            assert r_argv.stdout == "from-argv"
            assert r_argv.stdout_bytes == b"from-argv"
            assert servicer.seen_argv[-1] == ["printf", "from-argv"]

            # 2. cp_to & cp_from round-trip
            local_in = tmp_path / "in.txt"
            local_in.write_bytes(b"facade-payload")
            remote_dir = tmp_path / "remote"
            remote_dir.mkdir()
            await sb.cp_to(local_in, str(remote_dir / "uploaded.txt"))
            assert (remote_dir / "uploaded.txt").read_bytes() == b"facade-payload"

            local_out = tmp_path / "out.txt"
            await sb.cp_from(str(remote_dir / "uploaded.txt"), local_out)
            assert local_out.read_bytes() == b"facade-payload"

            # 3. port_forward round-trip
            async with sb.port_forward(8080) as pf:
                host, port = pf.address
                reader, writer = await asyncio.open_connection(host, port)
                try:
                    writer.write(b"hello")
                    await writer.drain()
                    writer.write_eof()
                    reply = await asyncio.wait_for(reader.read(), timeout=5.0)
                    assert reply == b"pf:hello"
                finally:
                    writer.close()
                    await writer.wait_closed()

            # 4. set_ttl (datetime and None)
            target_dt = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
            await sb.set_ttl(target_dt)
            await sb.set_ttl(None)
            assert patch_bodies == [
                {"ttl_ends_at": "2026-12-10T00:00:00+00:00"},
                {"ttl_ends_at": None},
            ]

            # 5. from_id and list
            fetched = await AsyncSandbox.from_id(client, "sandbox_e2e")
            assert fetched.id == "sandbox_e2e"
            listed = await AsyncSandbox.list(client)
            assert [s.id for s in listed] == ["sandbox_e2e"]

        # Context manager exit called terminate()
        assert stopped_ids == ["sandbox_e2e"]
        # Second stop() is idempotent on 404
        await sb.stop()
        assert len(stopped_ids) == 2
    finally:
        await client.aclose_sandbox_streams()


async def test_sandbox_create_wait_cancellation_stops_sandbox_and_failure_raises() -> None:
    stopped = asyncio.Event()
    polled = asyncio.Event()

    def http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sandbox_wait", "name": "w", "status": "creating"})
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_wait":
            polled.set()
            return httpx.Response(200, json={"id": "sandbox_wait", "name": "w", "status": "creating"})
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_wait/stop":
            stopped.set()
            return httpx.Response(200, json={"id": "sandbox_wait", "name": "w", "status": "stopping"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    task = asyncio.create_task(_await_create(client))
    await asyncio.wait_for(polled.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(stopped.wait(), timeout=2.0)

    # Failed status raises SandboxStreamError and calls stop best-effort
    bad_stopped = False

    def fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bad_stopped
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sandbox_bad", "name": "b", "status": "creating"})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sandbox_bad":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_bad",
                    "name": "b",
                    "status": "failed",
                    "end_reason": "instance_failed",
                    "end_message": "image pull failed",
                },
            )
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sandbox_bad/stop":
            bad_stopped = True
            return httpx.Response(200, json={"id": "sandbox_bad", "name": "b", "status": "failed"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client2 = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await Sandbox.create(client2, image="bad:image", poll_interval=0.01)
    assert exc_info.value.code == "instance_failed"
    assert "image pull failed" in exc_info.value.message
    assert bad_stopped is True


async def _await_create(client: AsyncHedra) -> AsyncSandbox:
    return await AsyncSandbox.create(client, image="python:3.12-slim", poll_interval=0.02)


async def test_generated_sandboxes_client_hooks_used_when_present() -> None:
    calls: list[str] = []

    async def create_build(**kwargs: Any) -> Any:
        calls.append("create_build")
        return SimpleNamespace(id="build_gen", status="succeeded", image="reg/img@sha256:gen", failure=None)

    async def create(**kwargs: Any) -> Any:
        calls.append("create")
        return SimpleNamespace(
            id="sandbox_gen",
            name="gen",
            status="active",
            gpu=kwargs.get("gpu"),
            instances=[{"replica": 0, "status": "running", "restarting": False}],
        )

    async def stop(sandbox_id: str) -> Any:
        calls.append(f"stop:{sandbox_id}")
        return SimpleNamespace(id=sandbox_id, name="gen", status="stopping")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: pytest.fail("fallback HTTP should not be called"))
        ),
    )
    client.sandboxes = SimpleNamespace(create_build=create_build, create=create, stop=stop)  # type: ignore[attr-defined]

    async with Sandbox.create(
        client,
        image=Image.debian_slim().run_commands("echo ok"),
        gpu="h100:1",
        probe_exec=False,
    ) as sb:
        assert sb.id == "sandbox_gen"
    assert calls == ["create_build", "create", "stop:sandbox_gen"]


# ------------------------------------------------------------------ Image.add_local_file / add_local_dir tests


async def test_image_add_local_file_and_dir_dockerfile_context_and_build(tmp_path: Path) -> None:
    # Prepare context_dir + separate local file (with spaces) + local dir (with .git & ignored files)
    ctx_dir = tmp_path / "ctx"
    ctx_dir.mkdir()
    (ctx_dir / "base.txt").write_text("from-context\n")
    df_path = ctx_dir / "Dockerfile"
    df_path.write_text("FROM python:3.12-slim\nCOPY base.txt /base.txt\n")

    spaced_file = tmp_path / "my config.json"
    spaced_file.write_text('{"ok": true}\n')

    src_dir = tmp_path / "src"
    (src_dir / "pkg").mkdir(parents=True)
    (src_dir / ".git").mkdir()
    (src_dir / ".git" / "config").write_text("secret-git\n")
    (src_dir / "pkg" / "run.py").write_text("print('hi')\n")
    (src_dir / "pkg" / "skip.pyc").write_bytes(b"\x00\x01")
    (src_dir / "pkg" / "keep.pyc").write_bytes(b"\x02\x03")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    # Bare registry image gains needs_build=True once add_local_file is chained
    reg = Image.from_registry("alpine:3.20")
    assert reg.needs_build is False
    reg_with_file = reg.add_local_file(spaced_file, "/etc/my config.json")
    assert reg.needs_build is False
    assert reg_with_file.needs_build is True

    # Combine from_dockerfile(context_dir=...) + add_local_file + add_local_dir + empty dir
    img = (
        Image.from_dockerfile(df_path, context_dir=ctx_dir)
        .add_local_file(spaced_file, "/app/my config.json")
        .add_local_dir(src_dir, "/app/src", ignore=["*.pyc", "!pkg/keep.pyc"])
        .add_local_dir(empty_dir, "/app/empty")
    )
    rendered = img.to_dockerfile()
    assert 'COPY [".hedra_ctx/f0/my config.json", "/app/my config.json"]' in rendered
    assert 'COPY [".hedra_ctx/d1/", "/app/src"]' in rendered
    assert 'COPY [".hedra_ctx/d2/", "/app/empty"]' in rendered

    # Deterministic packing across repeated calls
    staged = img._collect_staged_sources()
    tar1, sha1 = _pack_build_context(img.context_dir, staged)
    tar2, sha2 = _pack_build_context(img.context_dir, staged)
    assert tar1 == tar2
    assert sha1 == sha2

    with tarfile.open(fileobj=io.BytesIO(tar1), mode="r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
        for m in members.values():
            assert m.uid == 0 and m.gid == 0 and m.mtime == 0

    assert "base.txt" in members
    assert ".hedra_ctx/f0/my config.json" in members
    assert ".hedra_ctx/d1" in members and members[".hedra_ctx/d1"].isdir()
    assert ".hedra_ctx/d1/pkg/run.py" in members
    assert ".hedra_ctx/d1/pkg/keep.pyc" in members
    assert ".hedra_ctx/d1/pkg/skip.pyc" not in members
    assert all(".git" not in name for name in members)
    assert ".hedra_ctx/d2" in members and members[".hedra_ctx/d2"].isdir()

    # End-to-end build uploads the combined tarball via presigned PUT and passes context_uri
    async with _LocalPutServer() as put_server:
        build_payloads: list[dict[str, Any]] = []

        def http_handler(request: httpx.Request) -> httpx.Response:
            body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
            if request.method == "POST" and request.url.path == "/v3/sandboxes/builds/contexts":
                assert body["sha256"] == sha1
                assert body["size_bytes"] == len(tar1)
                return httpx.Response(
                    200,
                    json={
                        "context_uri": "s3://builds/ctx/combined",
                        "upload_url": put_server.url,
                        "upload_headers": {"Content-Type": "application/gzip"},
                        "reused": False,
                    },
                )
            if request.method == "POST" and request.url.path == "/v3/sandboxes/builds":
                build_payloads.append(body)
                return httpx.Response(
                    200,
                    json={
                        "id": "build_staged",
                        "status": "succeeded",
                        "image": "reg/ws/staged@sha256:abcd",
                    },
                )
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")

        client = AsyncHedra(
            api_key="test-key",
            httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
        )
        built_ref = await img.build(client)

    assert built_ref == "reg/ws/staged@sha256:abcd"
    assert put_server.put_count == 1
    assert put_server.received_body == tar1
    assert build_payloads[0]["context_uri"] == "s3://builds/ctx/combined"
    assert build_payloads[0]["dockerfile"] == rendered


async def test_image_add_local_errors_and_staging_collision(tmp_path: Path) -> None:
    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: pytest.fail("should fail before HTTP"))
        ),
    )

    # Missing file
    missing_file = Image.debian_slim().add_local_file(tmp_path / "nope.txt", "/nope.txt")
    with pytest.raises(FileNotFoundError, match="add_local_file"):
        await missing_file.build(client)

    # Directory passed to add_local_file
    a_dir = tmp_path / "adir"
    a_dir.mkdir()
    wrong_kind = Image.debian_slim().add_local_file(a_dir, "/adir")
    with pytest.raises(ValueError, match="not a regular file"):
        await wrong_kind.build(client)

    # Missing dir
    missing_dir = Image.debian_slim().add_local_dir(tmp_path / "nodir", "/nodir")
    with pytest.raises(FileNotFoundError, match="add_local_dir"):
        await missing_dir.build(client)

    # .hedra_ctx collision in context_dir
    ctx_dir = tmp_path / "colliding_ctx"
    (ctx_dir / ".hedra_ctx").mkdir(parents=True)
    (ctx_dir / ".hedra_ctx" / "existing.txt").write_text("clash")
    extra = tmp_path / "extra.txt"
    extra.write_text("ok")
    colliding = Image.from_dockerfile_text("FROM alpine\n", context_dir=ctx_dir).add_local_file(
        extra, "/extra.txt"
    )
    with pytest.raises(ValueError, match=r"\.hedra_ctx"):
        await colliding.build(client)


# ------------------------------------------------------------------ SyncSandbox & Hedra.create_sandbox tests


def test_sync_sandbox_and_hedra_create_sandbox_end_to_end(tmp_path: Path) -> None:
    # Start a real grpc.aio SessionService server on a dedicated background thread
    server_loop = asyncio.new_event_loop()
    servicer = _FacadeSessionServicer()
    ready = threading.Event()
    stop_evt_holder: list[asyncio.Event] = []
    broker_url_holder: list[str] = []

    def _run_server() -> None:
        asyncio.set_event_loop(server_loop)

        async def _serve() -> None:
            srv = grpc.aio.server()
            session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, srv)
            port = srv.add_insecure_port("127.0.0.1:0")
            await srv.start()
            broker_url_holder.append(f"127.0.0.1:{port}")
            stop_evt = asyncio.Event()
            stop_evt_holder.append(stop_evt)
            ready.set()
            await stop_evt.wait()
            await srv.stop(grace=0.5)

        server_loop.run_until_complete(_serve())
        server_loop.close()

    srv_thread = threading.Thread(target=_run_server, daemon=True)
    srv_thread.start()
    assert ready.wait(timeout=5.0)
    broker_url = broker_url_holder[0]

    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    create_payloads: list[dict[str, Any]] = []
    stopped: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
        if request.method == "POST" and path == "/v3/sandboxes/builds/contexts":
            return httpx.Response(
                200,
                json={
                    "context_uri": "s3://builds/ctx/sync",
                    "upload_url": None,
                    "upload_headers": {},
                    "reused": True,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/builds":
            return httpx.Response(
                200,
                json={"id": "build_sync", "status": "succeeded", "image": "reg/ws/sync@sha256:9999"},
            )
        if request.method == "POST" and path == "/v3/sandboxes":
            create_payloads.append(body)
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_sync",
                    "name": "sync-box",
                    "status": "active",
                    "gpu": body.get("gpu"),
                    "url": "https://sync-box.hedra.internal",
                    "internet_url": None,
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_sync":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_sync",
                    "name": "sync-box",
                    "status": "active",
                    "gpu": "h100:1",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes":
            return httpx.Response(
                200,
                json={"data": [{"id": "sandbox_sync", "name": "sync-box", "status": "active"}], "next_cursor": None},
            )
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_sync":
            return httpx.Response(
                200,
                json={"id": "sandbox_sync", "name": "sync-box", "status": "active", "ttl_ends_at": body["ttl_ends_at"]},
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_sync/session":
            return httpx.Response(
                200,
                json={
                    "token": "sync-jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": 0,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_sync/stop":
            stopped.append("sandbox_sync")
            return httpx.Response(
                200,
                json={"id": "sandbox_sync", "name": "sync-box", "status": "stopping"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async_backend = AsyncHedra(
        api_key="sync-test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    client = Hedra(api_key="sync-test-key", sandbox_async_client=async_backend)

    src_dir = tmp_path / "app_src"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("print('sync')\n")

    image = Image.debian_slim().pip_install("numpy").add_local_dir(src_dir, "/app")

    try:
        with client.create_sandbox(
            image=image,
            gpu=["h100:1", "a100:1"],
            cpu=4,
            memory_gb=8,
        ) as sb:
            assert isinstance(sb, SyncSandbox)
            assert sb.id == "sandbox_sync"
            assert sb.name == "sync-box"
            assert sb.status == "active"
            assert sb.gpu == "h100:1"
            assert create_payloads[0]["gpu"] == "h100:1"
            assert create_payloads[0]["gpu_fallbacks"] == ["a100:1"]
            assert create_payloads[0]["resources"] == {"cpu": 4, "memory_gb": 8}

            # exec: shell str, bytes stdin, sync iterable stdin, live callback
            out_chunks: list[bytes] = []
            r1 = sb.exec("printf 'sync-hello'", on_stdout=out_chunks.append)
            assert isinstance(r1, CommandResult)
            assert r1.exit_code == 0
            assert r1.ok is True
            assert b"".join(out_chunks) == b"sync-hello"

            r2 = sb.exec(["cat"], stdin=b"bytes-in")
            assert r2.stdout == "bytes-in"
            assert r2.stdout_bytes == b"bytes-in"

            r3 = sb.exec(["cat"], stdin=[b"iter-", b"in"])
            assert r3.stdout == "iter-in"
            assert r3.stdout_bytes == b"iter-in"

            # cp_to / cp_from
            in_file = tmp_path / "in.bin"
            in_file.write_bytes(b"sync-copy-data")
            remote_dir = tmp_path / "sync_remote"
            remote_dir.mkdir()
            sb.cp_to(in_file, str(remote_dir / "in.bin"))
            assert (remote_dir / "in.bin").read_bytes() == b"sync-copy-data"

            out_file = tmp_path / "out.bin"
            sb.cp_from(str(remote_dir / "in.bin"), out_file)
            assert out_file.read_bytes() == b"sync-copy-data"

            # port_forward with standard sync socket
            with sb.port_forward(8080) as pf:
                assert isinstance(pf, SyncPortForward)
                host, port = pf.address
                assert pf.remote_port == 8080
                with socket.create_connection((host, port), timeout=5.0) as sock:
                    sock.sendall(b"sync-ping")
                    sock.shutdown(socket.SHUT_WR)
                    chunks: list[bytes] = []
                    while True:
                        data = sock.recv(4096)
                        if not data:
                            break
                        chunks.append(data)
                    assert b"".join(chunks) == b"pf:sync-ping"

            # Listener closed after `with` exits
            with pytest.raises(OSError):
                socket.create_connection((host, port), timeout=1.0)

            # from_id, list, refresh, set_ttl
            sb.refresh()
            sb.set_ttl(None)
            assert SyncSandbox.from_id(client, "sandbox_sync").id == "sandbox_sync"
            assert [s.id for s in SyncSandbox.list(client)] == ["sandbox_sync"]

        assert stopped == ["sandbox_sync"]
    finally:
        client.close_sandbox_streams()
        # Closing twice is idempotent
        client.close_sandbox_streams()
        server_loop.call_soon_threadsafe(stop_evt_holder[0].set)
        srv_thread.join(timeout=5.0)


# ------------------------------------------------------------------ Audit fix tests


async def test_wait_until_active_waits_for_replica_running_and_probes_exec(
    grpc_broker: tuple[str, _FacadeSessionServicer],
) -> None:
    broker_url, servicer = grpc_broker
    servicer.disconnect_first_n_execs = 1
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    get_calls = 0

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            # Real diffusion behavior: POST returns status="active" with instances=None!
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_race",
                    "name": "race-box",
                    "status": "active",
                    "gpu": "h100:1",
                    "instances": None,
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_race":
            get_calls += 1
            if get_calls == 1:
                inst = {"replica": 0, "status": "starting", "restarting": False}
            else:
                inst = {"replica": 0, "status": "running", "restarting": False}
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_race",
                    "name": "race-box",
                    "status": "active",
                    "gpu": "h100:1",
                    "instances": [inst],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_race/session":
            return httpx.Response(
                200,
                json={
                    "token": "race-jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": 0,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_race/stop":
            return httpx.Response(
                200,
                json={"id": "sandbox_race", "name": "race-box", "status": "stopping"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    try:
        async with AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            gpu="H100",
            poll_interval=0.01,
        ) as sb:
            assert sb.id == "sandbox_race"
            assert get_calls == 2
            # 1st probe failed with SandboxDisconnectedError, 2nd probe succeeded with ["true"]
            assert servicer.exec_attempts == 2
            assert servicer.seen_argv == [["true"]]
    finally:
        await client.aclose_sandbox_streams()


async def test_wait_until_active_instance_failed_fast_and_terminates() -> None:
    stopped = False

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stopped
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={"id": "sandbox_nocap", "name": "nc", "status": "active", "instances": None},
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_nocap":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_nocap",
                    "name": "nc",
                    "status": "active",
                    "instances": [
                        {
                            "replica": 0,
                            "status": "failed",
                            "restarting": False,
                            "failure_reason": "no_capacity",
                            "failure_message": "no H100 nodes available",
                        }
                    ],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_nocap/stop":
            stopped = True
            return httpx.Response(
                200,
                json={"id": "sandbox_nocap", "name": "nc", "status": "stopping"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(client, image="python:3.12-slim", poll_interval=0.01)
    assert exc_info.value.code == "no_capacity"
    assert "no H100 nodes available" in exc_info.value.message
    assert stopped is True


async def test_wait_until_active_timeout_terminates_sandbox() -> None:
    stopped = False

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stopped
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={"id": "sandbox_to", "name": "to", "status": "active", "instances": None},
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_to":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_to",
                    "name": "to",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "starting", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_to/stop":
            stopped = True
            return httpx.Response(
                200,
                json={"id": "sandbox_to", "name": "to", "status": "stopping"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            ready_timeout=0.04,
            poll_interval=0.01,
        )
    assert exc_info.value.code == "timeout"
    assert stopped is True


async def test_gpu_shape_normalization() -> None:
    payloads: list[dict[str, Any]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
        payloads.append(body)
        return httpx.Response(
            201,
            json={"id": f"sbx_{len(payloads)}", "name": "n", "status": "active", "gpu": body.get("gpu")},
        )

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    await AsyncSandbox.create(client, image="python:3.12-slim", gpu="H100", wait=False)
    await AsyncSandbox.create(client, image="python:3.12-slim", gpu="  H100:2 ", wait=False)
    await AsyncSandbox.create(
        client, image="python:3.12-slim", gpu=["H100", "A100:2", " L40S "], wait=False
    )

    assert payloads[0]["gpu"] == "h100:1"
    assert "gpu_fallbacks" not in payloads[0]
    assert payloads[1]["gpu"] == "h100:2"
    assert payloads[2]["gpu"] == "h100:1"
    assert payloads[2]["gpu_fallbacks"] == ["a100:2", "l40s:1"]


async def test_sandbox_list_follows_next_cursor_pagination() -> None:
    seen_cursors: list[str | None] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v3/sandboxes"
        cur = request.url.params.get("cursor")
        seen_cursors.append(cur)
        if cur is None:
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "sandbox_1", "name": "s1", "status": "active"}],
                    "next_cursor": "cur-2",
                },
            )
        if cur == "cur-2":
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "sandbox_2", "name": "s2", "status": "active"}],
                    "next_cursor": "cur-3",
                },
            )
        if cur == "cur-3":
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "sandbox_3", "name": "s3", "status": "ended"}],
                    "next_cursor": None,
                },
            )
        raise AssertionError(f"Unexpected cursor: {cur}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    items = await AsyncSandbox.list(client)
    assert [s.id for s in items] == ["sandbox_1", "sandbox_2", "sandbox_3"]
    assert seen_cursors == [None, "cur-2", "cur-3"]

    # Defensive cycle guard: repeated cursor terminates instead of infinite looping
    cycle_calls = 0

    def cycle_handler(request: httpx.Request) -> httpx.Response:
        nonlocal cycle_calls
        cycle_calls += 1
        return httpx.Response(
            200,
            json={
                "data": [{"id": f"sbx_c{cycle_calls}", "name": "c", "status": "active"}],
                "next_cursor": "loop-forever",
            },
        )

    client2 = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(cycle_handler)),
    )
    cycled = await AsyncSandbox.list(client2)
    assert len(cycled) == 2
    assert cycle_calls == 2


async def test_sandbox_create_dind_flag_and_gpu_validation() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        captured_bodies.append(body)
        return httpx.Response(
            201,
            json={
                "id": f"sandbox_dind_{len(captured_bodies)}",
                "name": f"sbx-{len(captured_bodies)}",
                "status": "active",
            },
        )

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    # Async: dind=True on CPU sends "dind": True; dind=False omits "dind"
    await AsyncSandbox.create(client, image="docker:27-dind", cpu=4, memory_gb=8, dind=True, wait=False)
    await client.create_sandbox(image="python:3.12-slim", cpu=2, wait=False)
    assert captured_bodies[0]["dind"] is True
    assert "gpu" not in captured_bodies[0]
    assert "dind" not in captured_bodies[1]

    # Async: dind=True with gpu raises ValueError before hitting the API
    with pytest.raises(
        ValueError, match="dind=True is only supported on CPU MicroVM sandboxes"
    ):
        await AsyncSandbox.create(client, image="docker:27-dind", gpu="H100", dind=True, wait=False)
    with pytest.raises(
        ValueError, match="dind=True is only supported on CPU MicroVM sandboxes"
    ):
        await client.create_sandbox(
            image="docker:27-dind", gpu=["H100", "A100"], dind=True, wait=False
        )
    assert len(captured_bodies) == 2

    # Sync: Hedra.create_sandbox and SyncSandbox.create
    sync_bodies: list[dict[str, Any]] = []

    def sync_http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        sync_bodies.append(body)
        return httpx.Response(
            201,
            json={"id": f"sync_dind_{len(sync_bodies)}", "name": "sbx", "status": "active"},
        )

    async_backend = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(sync_http_handler)),
    )
    sync_client = Hedra(api_key="test-key", sandbox_async_client=async_backend)
    try:
        sync_client.create_sandbox(image="docker:27-dind", cpu=4, dind=True, wait=False)
        SyncSandbox.create(sync_client, image="python:3.12-slim", dind=False, wait=False)
        assert sync_bodies[0]["dind"] is True
        assert "dind" not in sync_bodies[1]

        with pytest.raises(
            ValueError, match="dind=True is only supported on CPU MicroVM sandboxes"
        ):
            sync_client.create_sandbox(
                image="docker:27-dind", gpu="H100", dind=True, wait=False
            )
        with pytest.raises(
            ValueError, match="dind=True is only supported on CPU MicroVM sandboxes"
        ):
            SyncSandbox.create(
                sync_client, image="docker:27-dind", gpu="H100", dind=True, wait=False
            )
        assert len(sync_bodies) == 2
    finally:
        sync_client.close_sandbox_streams()


async def test_sandbox_create_modal_tunnel_port_kwargs_and_validation() -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []
    fail_tunnel_port: int | None = None

    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        seen.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_ports",
                    "name": "sbx-ports",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sandbox_ports/tunnels":
            if fail_tunnel_port is not None and body.get("port") == fail_tunnel_port:
                return httpx.Response(
                    400,
                    json={"error": {"code": "INVALID_ARGUMENT", "message": "port refused"}},
                )
            return httpx.Response(
                201,
                json={
                    "port": body["port"],
                    "protocol": body["protocol"],
                    "auth_mode": body.get("auth_mode", "none"),
                    "url": f"https://tun-{body['port']}.hedra.run",
                    "inbound_cidr_allowlist": body.get("inbound_cidr_allowlist", []),
                },
            )
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sandbox_ports/stop":
            return httpx.Response(
                200, json={"id": "sandbox_ports", "name": "sbx-ports", "status": "ended"}
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    # Validation errors fail fast before any HTTP request
    with pytest.raises(ValueError, match="inbound_cidr_allowlist requires"):
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            inbound_cidr_allowlist=["203.0.113.0/24"],
            probe_exec=False,
        )
    with pytest.raises(ValueError, match="duplicate tunnel port 8080"):
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            encrypted_ports=[8080],
            h2_ports=[8080],
            probe_exec=False,
        )
    with pytest.raises(ValueError, match="between 1 and 65535"):
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            unencrypted_ports=[0],
            probe_exec=False,
        )
    assert seen == []

    # Happy path: POST /sandboxes stays strict (no extra tunnel keys), then opens each tunnel
    await client.create_sandbox(
        image="python:3.12-slim",
        encrypted_ports=[8080],
        h2_ports=[9090],
        unencrypted_ports=[6379],
        inbound_cidr_allowlist=["203.0.113.0/24"],
        probe_exec=False,
    )
    create_reqs = [b for m, p, b in seen if m == "POST" and p == "/v3/sandboxes"]
    assert len(create_reqs) == 1
    for forbidden in ("encrypted_ports", "h2_ports", "unencrypted_ports", "inbound_cidr_allowlist"):
        assert forbidden not in create_reqs[0]

    tunnel_reqs = [b for m, p, b in seen if m == "POST" and p == "/v3/sandboxes/sandbox_ports/tunnels"]
    assert tunnel_reqs == [
        {
            "port": 8080,
            "protocol": "encrypted",
            "auth_mode": "none",
            "inbound_cidr_allowlist": ["203.0.113.0/24"],
        },
        {
            "port": 9090,
            "protocol": "h2",
            "auth_mode": "none",
            "inbound_cidr_allowlist": ["203.0.113.0/24"],
        },
        {
            "port": 6379,
            "protocol": "unencrypted",
            "auth_mode": "none",
            "inbound_cidr_allowlist": ["203.0.113.0/24"],
        },
    ]

    # Failure while opening a create-time tunnel terminates the sandbox (no billed leak)
    seen.clear()
    fail_tunnel_port = 9090
    with pytest.raises(SandboxStreamError, match="port refused"):
        await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            encrypted_ports=[8080],
            h2_ports=[9090],
            probe_exec=False,
        )
    assert any(m == "POST" and p == "/v3/sandboxes/sandbox_ports/stop" for m, p, _ in seen)

    # Sync wrapper forwarding
    seen.clear()
    fail_tunnel_port = None
    sync_backend = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        sync_client.create_sandbox(
            image="python:3.12-slim",
            encrypted_ports=[8000],
            inbound_cidr_allowlist=["198.51.100.0/24"],
            probe_exec=False,
        )
        sync_tuns = [
            b for m, p, b in seen if m == "POST" and p == "/v3/sandboxes/sandbox_ports/tunnels"
        ]
        assert sync_tuns == [
            {
                "port": 8000,
                "protocol": "encrypted",
                "auth_mode": "none",
                "inbound_cidr_allowlist": ["198.51.100.0/24"],
            }
        ]
    finally:
        sync_client.close_sandbox_streams()


async def test_sandbox_volumes_mapping_list_property_and_validation() -> None:
    captured: list[dict[str, Any]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        captured.append(body)
        return httpx.Response(
            201,
            json={
                "id": f"sandbox_vol_{len(captured)}",
                "name": f"sbx-vol-{len(captured)}",
                "status": "active",
                "volumes": body.get("volumes", []),
            },
        )

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    # 1. Modal-style mapping `{mount_path: volume_name}`
    sb_map = await AsyncSandbox.create(
        client,
        image="python:3.12-slim",
        volumes={"/vol": "state", "/cache/": "pip-cache"},
        wait=False,
    )
    assert captured[0]["volumes"] == [
        {"name": "state", "path": "/vol"},
        {"name": "pip-cache", "path": "/cache"},
    ]
    assert sb_map.volumes == [
        {"name": "state", "path": "/vol"},
        {"name": "pip-cache", "path": "/cache"},
    ]

    # 2. Explicit list of dicts `[{"name": ..., "path": ...}]`
    sb_list = await client.create_sandbox(
        image="python:3.12-slim",
        volumes=[{"name": "weights", "path": "/models"}],
        wait=False,
    )
    assert captured[1]["volumes"] == [{"name": "weights", "path": "/models"}]
    assert sb_list.volumes == [{"name": "weights", "path": "/models"}]

    # 3. Empty/None omits `volumes`
    sb_none = await client.create_sandbox(image="python:3.12-slim", volumes={}, wait=False)
    assert "volumes" not in captured[2]
    assert sb_none.volumes == []

    # 4. Validation errors fail before any HTTP call
    bad_cases: list[Any] = [
        {"vol": "state"},  # relative path
        {"/vol/../etc": "state"},  # traversal
        {"/vol": "   "},  # empty name
        {"/a": "dup", "/b": "dup"},  # duplicate name
        {"/vol": "a", "/vol/": "b"},  # duplicate normalized path
        [{"name": "a"}],  # missing path
        [{"name": "a", "path": "/a", "extra": "1"}],  # unexpected key
        "not-a-volume-spec",  # bare string
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            await AsyncSandbox.create(client, image="python:3.12-slim", volumes=bad, wait=False)
    assert len(captured) == 3

    # 5. Sync client forwarding + `.volumes` property
    sync_backend = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        sb_sync = sync_client.create_sandbox(
            image="python:3.12-slim",
            volumes={"/data": "dataset"},
            wait=False,
        )
        assert captured[-1]["volumes"] == [{"name": "dataset", "path": "/data"}]
        assert sb_sync.volumes == [{"name": "dataset", "path": "/data"}]
    finally:
        sync_client.close_sandbox_streams()


async def test_sandbox_set_labels_from_name_poll_and_terminate_wait() -> None:
    patch_bodies: list[dict[str, Any]] = []
    status_seq = iter(["creating", "active", "stopping", "ended"])
    current_status = "active"
    current_labels: dict[str, str] = {"init": "1"}
    stop_polls = 0
    return_404_on_get = False
    stay_stopping = False

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal current_status, current_labels, stop_polls
        body = json.loads(request.content.decode()) if request.content else {}
        path = request.url.path
        if request.method == "GET" and path in ("/v3/sandboxes/my-named-box", "/v3/sandboxes/sandbox_modal"):
            if return_404_on_get:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "gone"}})
            if path == "/v3/sandboxes/sandbox_modal" and stop_polls > 0 and not stay_stopping:
                stop_polls += 1
                if stop_polls >= 3:
                    current_status = "ended"
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_modal",
                    "name": "my-named-box",
                    "status": current_status,
                    "labels": current_labels,
                },
            )
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_modal":
            patch_bodies.append(body)
            if "labels" in body:
                current_labels = dict(body["labels"])
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_modal",
                    "name": "my-named-box",
                    "status": current_status,
                    "labels": current_labels,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_modal/stop":
            current_status = "stopping"
            stop_polls = 1
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_modal",
                    "name": "my-named-box",
                    "status": "stopping",
                    "labels": current_labels,
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )

    # 1. from_name
    sb = await AsyncSandbox.from_name(client, "my-named-box")
    assert sb.id == "sandbox_modal"
    assert sb.name == "my-named-box"
    assert sb.labels == {"init": "1"}

    # 2. set_labels (replace and clear with {})
    await sb.set_labels({"env": "prod", "tier": "gpu"})
    assert sb.labels == {"env": "prod", "tier": "gpu"}
    await sb.set_labels({})
    assert sb.labels == {}
    assert patch_bodies == [
        {"labels": {"env": "prod", "tier": "gpu"}},
        {"labels": {}},
    ]

    # 3. poll() returns None until terminal status
    for expected in (None, None, None, "ended"):
        current_status = next(status_seq)
        assert await sb.poll() == expected

    # 4. terminate(wait=True) polls until terminal status
    current_status = "active"
    await sb.terminate(wait=True, timeout=5.0, poll_interval=0.01)
    assert sb.status == "ended"
    assert stop_polls >= 3

    # 5. terminate(wait=True) treats 404 during wait as terminated
    current_status = "active"
    stop_polls = 0
    return_404_on_get = True
    await sb.stop(wait=True, timeout=5.0, poll_interval=0.01)

    # 6. terminate(wait=True) timeout raises SandboxStreamError(code="timeout")
    return_404_on_get = False
    stay_stopping = True
    current_status = "active"
    with pytest.raises(SandboxStreamError) as exc_info:
        await sb.terminate(wait=True, timeout=0.04, poll_interval=0.01)
    assert exc_info.value.code == "timeout"

    # 7. Sync equivalents
    stay_stopping = False
    current_status = "active"
    stop_polls = 0
    sync_backend = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        sb_sync = SyncSandbox.from_name(sync_client, "my-named-box")
        assert sb_sync.id == "sandbox_modal"
        sb_sync.set_labels({"sync": "true"})
        assert sb_sync.labels == {"sync": "true"}
        assert sb_sync.poll() is None
        current_status = "failed"
        assert sb_sync.poll() == "failed"
        current_status = "active"
        sb_sync.terminate(wait=True, timeout=5.0, poll_interval=0.01)
        assert sb_sync.status == "ended"
    finally:
        sync_client.close_sandbox_streams()


async def test_wait_until_active_long_poll_wait_seconds_and_zero_jitter() -> None:
    seen_wait_seconds: list[float] = []
    calls = 0

    async def slow_long_poll_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={"id": "sandbox_lp", "name": "lp", "status": "active", "instances": None},
            )
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sandbox_lp":
            calls += 1
            ws = request.url.params.get("wait_seconds")
            assert ws is not None
            seen_wait_seconds.append(float(ws))
            if calls == 1:
                # Simulate long-poll returning after 0.05s with still-starting state
                await asyncio.sleep(0.05)
                return httpx.Response(
                    200,
                    json={
                        "id": "sandbox_lp",
                        "name": "lp",
                        "status": "active",
                        "instances": [{"replica": 0, "status": "starting", "restarting": False}],
                    },
                )
            # Second long-poll returns ready after 0.05s
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_lp",
                    "name": "lp",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(slow_long_poll_handler)),
    )

    import time as _time

    t0 = _time.monotonic()
    sb = await AsyncSandbox.create(
        client,
        image="python:3.12-slim",
        ready_timeout=120.0,
        poll_interval=0.04,
        probe_exec=False,
    )
    elapsed = _time.monotonic() - t0
    assert sb.status == "active"
    assert calls == 2
    # Wait seconds must be capped to 15.0s even though ready_timeout=120.0
    assert all(0 < ws <= 15.0 for ws in seen_wait_seconds)
    assert seen_wait_seconds[0] == 15.0
    # Zero jitter: server held 0.05s >= poll_interval=0.04s, so client added NO extra sleep
    assert elapsed < 0.5

    # Anti-busy-spin floor: older server ignoring wait_seconds returns instantly
    fast_calls = 0

    def fast_legacy_handler(request: httpx.Request) -> httpx.Response:
        nonlocal fast_calls
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={"id": "sandbox_fast", "name": "fast", "status": "creating"},
            )
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sandbox_fast":
            fast_calls += 1
            ws = request.url.params.get("wait_seconds")
            assert ws is not None and float(ws) <= 3.0
            if fast_calls < 3:
                return httpx.Response(
                    200,
                    json={"id": "sandbox_fast", "name": "fast", "status": "creating"},
                )
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_fast",
                    "name": "fast",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client2 = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(fast_legacy_handler)),
    )
    t1 = _time.monotonic()
    await AsyncSandbox.create(
        client2,
        image="python:3.12-slim",
        ready_timeout=3.0,
        poll_interval=0.03,
        probe_exec=False,
    )
    # 2 intermediate sleeps of ~0.03s -> at least ~0.05s elapsed (no busy-spin)
    assert _time.monotonic() - t1 >= 0.045
    assert fast_calls == 3


async def test_exec_result_command_result_and_cwd_timeout_aliases(
    grpc_broker: tuple[str, _FacadeSessionServicer],
    tmp_path: Path,
) -> None:
    # 1. Exports & result helper semantics
    assert CommandResult is ClientCommandResult is StreamCommandResult
    assert hasattr(hedra, "CommandResult")

    ok_exec = ExecResult(exit_code=0, stdout=b"hi \xff", stderr=b"")
    assert ok_exec.stdout_text == "hi \ufffd"
    assert ok_exec.stderr_text == ""
    assert ok_exec.ok is True
    assert ok_exec.raise_for_status() is ok_exec

    fail_exec = ExecResult(exit_code=7, stdout=b"", stderr=b"boom\n")
    assert fail_exec.ok is False
    with pytest.raises(SandboxStreamError) as fail_info:
        fail_exec.raise_for_status()
    assert fail_info.value.code == "command_failed"
    assert "7" in fail_info.value.message and "boom" in fail_info.value.message

    to_exec = ExecResult(exit_code=-1, stdout=b"", stderr=b"", timed_out=True)
    assert to_exec.ok is False
    with pytest.raises(SandboxStreamError) as to_info:
        to_exec.raise_for_status()
    assert to_info.value.code == "timeout"

    cmd_ok = CommandResult.from_exec_result(ok_exec)
    assert cmd_ok.stdout == "hi \ufffd"
    assert cmd_ok.stdout_bytes == b"hi \xff"
    assert cmd_ok.ok is True
    assert cmd_ok.raise_for_status() is cmd_ok

    cmd_fail = CommandResult.from_exec_result(fail_exec)
    assert cmd_fail.ok is False
    with pytest.raises(SandboxStreamError) as cmd_fail_info:
        cmd_fail.raise_for_status()
    assert cmd_fail_info.value.code == "command_failed"

    cmd_to = CommandResult.from_exec_result(to_exec)
    with pytest.raises(SandboxStreamError) as cmd_to_info:
        cmd_to.raise_for_status()
    assert cmd_to_info.value.code == "timeout"

    # 2. cwd / timeout aliases on exec, spawn, exec_tty, and fs.watch + conflict errors
    broker_url, _servicer = grpc_broker
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    patch_bodies: list[dict[str, Any]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else {}
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_polish",
                    "name": "polish",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_polish/session":
            return httpx.Response(
                200,
                json={
                    "token": "tok",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": int(request.url.params.get("replica", "0")),
                },
            )
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_polish":
            patch_bodies.append(body)
            return httpx.Response(
                200, json={"id": "sandbox_polish", "name": "polish", "status": "active"}
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )
    try:
        # Default image works with zero args on client.create_sandbox()
        sb = await client.create_sandbox(wait=False)
        assert sb.id == "sandbox_polish"

        # cwd + timeout accepted on exec
        res = await sb.exec(["printf", "ok"], cwd="/tmp", timeout=2.5)
        assert isinstance(res, CommandResult)
        assert res.stdout == "ok"

        # Conflicting aliases raise ValueError
        with pytest.raises(ValueError, match="workdir.*cwd"):
            await sb.exec(["true"], workdir="/a", cwd="/b")
        with pytest.raises(ValueError, match="timeout.*timeout_seconds"):
            await sb.exec(["true"], timeout=5, timeout_seconds=5)
        with pytest.raises(ValueError, match="workdir.*cwd"):
            async with sb.exec_tty(["sh"], workdir="/a", cwd="/b"):
                pass
        with pytest.raises(ValueError, match="timeout.*timeout_seconds"):
            await sb.spawn(["true"], timeout=1, timeout_seconds=1)
        with pytest.raises(ValueError, match="timeout.*timeout_seconds"):
            async for _ in sb.fs.watch("/tmp", timeout=5, timeout_seconds=5):
                pass

        # set_timeout / set_ttl / set_idle_timeout with int, float, timedelta, datetime, None
        await sb.set_timeout(300)
        await sb.set_timeout(timedelta(minutes=10))
        await sb.set_ttl(60.5)
        await sb.set_ttl(datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc))
        await sb.set_timeout(None)
        await sb.set_idle_timeout(timedelta(minutes=5))
        await sb.set_idle_timeout(None)

        assert len(patch_bodies) == 7
        assert isinstance(patch_bodies[0]["ttl_ends_at"], str)
        assert isinstance(patch_bodies[1]["ttl_ends_at"], str)
        assert isinstance(patch_bodies[2]["ttl_ends_at"], str)
        assert patch_bodies[3] == {"ttl_ends_at": "2026-12-10T00:00:00+00:00"}
        assert patch_bodies[4] == {"ttl_ends_at": None}
        assert patch_bodies[5] == {"stop_after_inactive_seconds": 300}
        assert patch_bodies[6] == {"stop_after_inactive_seconds": None}

        with pytest.raises(ValueError, match="timeout"):
            await sb.set_timeout(0)
        with pytest.raises(ValueError, match="idle timeout"):
            await sb.set_idle_timeout(timedelta(seconds=0))

        # upload / download aliases
        local_src = tmp_path / "up.txt"
        local_src.write_bytes(b"alias-bytes")
        remote_dir = tmp_path / "remote_alias"
        remote_dir.mkdir()
        await sb.upload(local_src, str(remote_dir / "up.txt"))
        assert (remote_dir / "up.txt").read_bytes() == b"alias-bytes"
        local_dst = tmp_path / "down.txt"
        await sb.download(str(remote_dir / "up.txt"), local_dst)
        assert local_dst.read_bytes() == b"alias-bytes"

        # with_replica returns a handle targeting the new replica without mutating self
        sb_r2 = sb.with_replica(2)
        assert sb.replica == 0
        assert sb_r2.replica == 2
        assert sb_r2.id == sb.id
        with pytest.raises(ValueError, match="replica"):
            sb.with_replica(-1)
    finally:
        await client.aclose_sandbox_streams()


async def test_zero_boilerplate_default_image_and_optional_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        seen.append((request.method, request.url.path, body))
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={"id": "sandbox_zb", "name": "zb", "status": "active"},
            )
        if request.method == "GET" and path in ("/v3/sandboxes/sandbox_zb", "/v3/sandboxes/zb"):
            return httpx.Response(
                200,
                json={"id": "sandbox_zb", "name": "zb", "status": "active"},
            )
        if request.method == "GET" and path == "/v3/sandboxes":
            return httpx.Response(
                200,
                json={"data": [{"id": "sandbox_zb", "name": "zb", "status": "active"}], "next_cursor": None},
            )
        if request.method == "GET" and path == "/v3/sandboxes/snapshots":
            return httpx.Response(
                200,
                json={"data": [{"id": "snap_zb", "status": "ready", "image": "reg/zb@sha256:1"}], "next_cursor": None},
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/snapshots/snap_zb":
            return httpx.Response(204)
        if request.method == "POST" and path == "/v3/sandboxes/builds":
            return httpx.Response(
                200,
                json={"id": "bld_zb", "status": "succeeded", "image": "reg/built@sha256:9"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    real_async_hedra = AsyncHedra
    real_hedra = Hedra

    def make_mock_async_hedra(*args: Any, **kwargs: Any) -> AsyncHedra:
        kwargs.setdefault("api_key", "env-key")
        kwargs["httpx_client"] = httpx.AsyncClient(transport=httpx.MockTransport(http_handler))
        return real_async_hedra(*args, **kwargs)

    def make_mock_hedra(*args: Any, **kwargs: Any) -> Hedra:
        kwargs.setdefault("api_key", "env-key")
        kwargs["sandbox_async_client"] = make_mock_async_hedra()
        return real_hedra(*args, **kwargs)

    monkeypatch.setattr(hedra.client, "AsyncHedra", make_mock_async_hedra)
    monkeypatch.setattr(hedra.client, "Hedra", make_mock_hedra)

    # Async: zero-argument create uses default image "python:3.12-slim" and lazy AsyncHedra()
    sb = await AsyncSandbox.create(wait=False)
    assert sb.id == "sandbox_zb"
    assert seen[0] == ("POST", "/v3/sandboxes", {"image": "python:3.12-slim", "idle": True})

    # Async: optional client on from_id, from_name, list, list_snapshots, delete_snapshot, Image.build
    assert (await AsyncSandbox.from_id("sandbox_zb")).id == "sandbox_zb"
    assert (await AsyncSandbox.from_name("zb")).name == "zb"
    assert [s.id for s in await AsyncSandbox.list()] == ["sandbox_zb"]
    assert [s.id for s in await AsyncSandbox.list_snapshots()] == ["snap_zb"]
    await AsyncSandbox.delete_snapshot("snap_zb")
    built_ref = await Image.debian_slim("3.12").run_commands("echo ok").build()
    assert built_ref == "reg/built@sha256:9"

    # Sync: zero-argument create + optional client on from_id, from_name, list, snapshots
    sb_sync = SyncSandbox.create(wait=False)
    try:
        assert sb_sync.id == "sandbox_zb"
        assert sb_sync.with_replica(1).replica == 1
        assert SyncSandbox.from_id("sandbox_zb").id == "sandbox_zb"
        assert SyncSandbox.from_name("zb").name == "zb"
        assert [s.id for s in SyncSandbox.list()] == ["sandbox_zb"]
        assert [s.id for s in SyncSandbox.list_snapshots()] == ["snap_zb"]
        SyncSandbox.delete_snapshot("snap_zb")
    finally:
        sb_sync.client.close_sandbox_streams()
