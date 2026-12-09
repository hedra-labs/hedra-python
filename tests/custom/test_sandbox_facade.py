"""Tests for Modal-style ``Image`` builder and ``Sandbox`` async handle."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

import hedra
import hedra.client
from hedra import AsyncHedra, AsyncSandbox, Image, SandboxBuildError
from hedra.client import (
    AsyncSandbox as ClientAsyncSandbox,
)
from hedra.client import (
    Image as ClientImage,
)
from hedra.client import (
    SandboxBuildError as ClientSandboxBuildError,
)
from hedra.sandbox_stream import (
    AsyncSandbox as StreamAsyncSandbox,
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
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc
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

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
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

            # 1. exec with str shell form & Sequence[str] argv form
            r_str = await sb.exec("printf 'from-shell'")
            assert r_str == ExecResult(exit_code=0, stdout=b"from-shell", stderr=b"", timed_out=False)
            assert servicer.seen_argv[-1] == ["bash", "-c", "printf 'from-shell'"]

            r_argv = await sb.exec(["printf", "from-argv"])
            assert r_argv.stdout == b"from-argv"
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

    # Failed status raises SandboxStreamError
    def fail_handler(request: httpx.Request) -> httpx.Response:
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
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client2 = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await Sandbox.create(client2, image="bad:image", poll_interval=0.01)
    assert exc_info.value.code == "instance_failed"
    assert "image pull failed" in exc_info.value.message


async def _await_create(client: AsyncHedra) -> AsyncSandbox:
    return await AsyncSandbox.create(client, image="python:3.12-slim", poll_interval=0.02)


async def test_generated_sandboxes_client_hooks_used_when_present() -> None:
    calls: list[str] = []

    async def create_build(**kwargs: Any) -> Any:
        calls.append("create_build")
        return SimpleNamespace(id="build_gen", status="succeeded", image="reg/img@sha256:gen", failure=None)

    async def create(**kwargs: Any) -> Any:
        calls.append("create")
        return SimpleNamespace(id="sandbox_gen", name="gen", status="active", gpu=kwargs.get("gpu"))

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

    async with Sandbox.create(client, image=Image.debian_slim().run_commands("echo ok"), gpu="h100:1") as sb:
        assert sb.id == "sandbox_gen"
    assert calls == ["create_build", "create", "stop:sandbox_gen"]
