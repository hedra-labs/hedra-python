"""Tests for Section 1 SDK ergonomics polish pass.

Covers:
1. Workspace ``/sandboxes/*`` methods directly on ``client.sandboxes`` (async & sync)
2. ``sb.restart()`` and ``sb.events()`` + ``SandboxEvent`` export
3. ``Sandbox.resume(snap)`` auto-inheriting non-sensitive ``source_config``
4. ``stdin: str`` shorthand on ``exec()`` over real in-process ``grpc.aio``
5. ``sb.fs.exists(path)`` over real in-process ``grpc.aio``
6. ``sb.logs(..., lines=True)`` over real in-process ``grpc.aio``
7. ``Image.add_local_python_source(...)`` (packages, single-file modules, ignores, errors)
8. ``Secret.from_config(...)`` and CPU MicroVM ``Secret`` refusal hint
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import tarfile
import urllib.parse
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

from hedra import (
    AsyncHedra,
    AsyncSandbox,
    Hedra,
    Image,
    Secret,
    SyncSandbox,
)
from hedra.sandbox_stream import SandboxEvent, SandboxSnapshot, SandboxStreamError, _proto
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc
from hedra.sandbox_stream.image import _pack_build_context

# ------------------------------------------------------------------ shared in-process gRPC broker


class _Section1Servicer(session_pb2_grpc.SessionServiceServicer):
    def __init__(self) -> None:
        self.exec_stdin_frames: list[bytes] = []
        self.exec_got_eof = False
        self.files: dict[str, bytes] = {"/workspace/hello.txt": b"hi"}
        self.stat_errors: dict[str, tuple[grpc.StatusCode, str]] = {}
        self.log_chunks: list[bytes] = []

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        start_frame = await request_iterator.__anext__()
        argv = list(start_frame.start.argv)
        self.exec_stdin_frames = []
        self.exec_got_eof = False
        buf = bytearray()
        async for frame in request_iterator:
            which = frame.WhichOneof("frame")
            if which == "stdin":
                data = bytes(frame.stdin)
                self.exec_stdin_frames.append(data)
                buf.extend(data)
            elif which == "stdin_eof":
                self.exec_got_eof = True
                break

        if argv == ["true"]:
            yield session_pb2.ExecServerFrame(exit_code=0)
            return

        if argv == ["python3", "-"] or (len(argv) == 3 and argv[:2] == ["bash", "-c"] and "python" in argv[2]):
            # Run a real subprocess or echo evaluated result for test determinism.
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate(bytes(buf))
            if stdout:
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=stdout)
                )
            if stderr:
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=stderr)
                )
            yield session_pb2.ExecServerFrame(exit_code=int(proc.returncode or 0))
            return

        yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=bytes(buf)))
        yield session_pb2.ExecServerFrame(exit_code=0)

    async def FsStat(self, request: Any, context: Any) -> Any:
        path = str(request.path)
        if path in self.stat_errors:
            code, msg = self.stat_errors[path]
            await context.abort(code, msg)
        if path not in self.files:
            await context.abort(grpc.StatusCode.NOT_FOUND, f"not found: {path}")
        return session_pb2.FsStatResponse(
            info=session_pb2.FsFileInfo(
                path=path,
                name=path.rsplit("/", 1)[-1],
                type=session_pb2.FS_FILE_TYPE_FILE,
                size=len(self.files[path]),
                mode=0o644,
            )
        )

    async def Logs(self, request: Any, context: Any) -> AsyncIterator[Any]:
        for raw in self.log_chunks:
            yield session_pb2.LogChunk(data=raw, stream=session_pb2.STREAM_STDOUT)
        yield session_pb2.LogChunk(eof=True)


@pytest.fixture
async def section1_broker() -> AsyncIterator[tuple[str, _Section1Servicer]]:
    _ = _proto
    server = grpc.aio.server()
    servicer = _Section1Servicer()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", servicer
    finally:
        await server.stop(grace=0)


# ------------------------------------------------------------------ 1. Workspace /sandboxes/* methods


async def test_sandboxes_namespace_workspace_methods_async_and_sync() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        qs = dict(request.url.params)
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, f"{path}?{request.url.query.decode()}" if request.url.query else path, body))

        if request.method == "GET" and path == "/v3/sandboxes/gpus":
            return httpx.Response(
                200,
                json={"data": [{"model": "h100", "usd_per_hour": 2.99}, {"model": "a100", "usd_per_hour": 1.49}]},
            )
        if request.method == "GET" and path == "/v3/sandboxes/quota":
            return httpx.Response(200, json={"gpu_quota_remaining": 16})
        if request.method == "GET" and path == "/v3/sandboxes/environment-variables":
            var_type = qs.get("type")
            cursor = qs.get("cursor")
            if var_type == "secret":
                return httpx.Response(200, json={"data": [{"name": "API_KEY", "type": "secret"}], "next_cursor": None})
            if var_type == "config":
                return httpx.Response(
                    200, json={"data": [{"name": "LOG_LEVEL", "type": "config"}], "next_cursor": None}
                )
            if cursor is None:
                return httpx.Response(
                    200,
                    json={"data": [{"name": "LOG_LEVEL", "type": "config"}], "next_cursor": "page2"},
                )
            return httpx.Response(
                200,
                json={"data": [{"name": "API_KEY", "type": "secret"}], "next_cursor": None},
            )
        if request.method == "GET" and path == "/v3/sandboxes/environment-variables/LOG_LEVEL":
            return httpx.Response(200, json={"name": "LOG_LEVEL", "type": "config", "value": "debug"})
        if request.method == "POST" and path == "/v3/sandboxes/environment-variables":
            assert isinstance(body, dict)
            return httpx.Response(201, json={"name": body["name"], "type": body["type"]})
        if request.method == "DELETE" and path == "/v3/sandboxes/environment-variables/LOG_LEVEL":
            return httpx.Response(200, json={"name": "LOG_LEVEL", "type": "config"})
        if request.method == "POST" and path == "/v3/sandboxes/signing-key/rotate":
            return httpx.Response(200, json={"rotated_at": "2026-12-09T15:30:00Z"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
        sandbox_async_client=async_client,
    )
    try:
        # Async
        gpus = await async_client.sandboxes.list_gpus()
        assert [g["model"] for g in gpus] == ["h100", "a100"]

        quota = await async_client.sandboxes.get_quota()
        assert quota == {"gpu_quota_remaining": 16}

        all_vars = await async_client.sandboxes.list_env_vars()
        assert [v["name"] for v in all_vars] == ["LOG_LEVEL", "API_KEY"]

        cfg_vars = await async_client.sandboxes.list_env_vars(variable_type="config")
        assert cfg_vars == [{"name": "LOG_LEVEL", "type": "config"}]

        sec_vars = await async_client.sandboxes.list_env_vars(variable_type="secret")
        assert sec_vars == [{"name": "API_KEY", "type": "secret"}]

        with pytest.raises(ValueError, match="variable_type"):
            await async_client.sandboxes.list_env_vars(variable_type="invalid")

        detail = await async_client.sandboxes.get_env_var("LOG_LEVEL")
        assert detail == {"name": "LOG_LEVEL", "type": "config", "value": "debug"}

        created = await async_client.sandboxes.set_env_var("LOG_LEVEL", "info")
        assert created == {"name": "LOG_LEVEL", "type": "config"}
        assert calls[-1] == (
            "POST",
            "/v3/sandboxes/environment-variables",
            {"name": "LOG_LEVEL", "type": "config", "value": "info"},
        )

        created_sec = await async_client.sandboxes.set_env_var("TOKEN", "xyz", variable_type="secret")
        assert created_sec == {"name": "TOKEN", "type": "secret"}

        deleted = await async_client.sandboxes.delete_env_var("LOG_LEVEL")
        assert deleted == {"name": "LOG_LEVEL", "type": "config"}

        rot = await async_client.sandboxes.rotate_signing_key()
        assert rot == {"rotated_at": "2026-12-09T15:30:00Z"}

        # Sync mirror
        assert len(sync_client.sandboxes.list_gpus()) == 2
        assert sync_client.sandboxes.get_quota() == {"gpu_quota_remaining": 16}
        assert len(sync_client.sandboxes.list_env_vars()) == 2
        assert sync_client.sandboxes.list_env_vars(variable_type="config") == [{"name": "LOG_LEVEL", "type": "config"}]
        assert sync_client.sandboxes.get_env_var("LOG_LEVEL")["value"] == "debug"
        assert sync_client.sandboxes.set_env_var("FOO", "bar")["type"] == "config"
        assert sync_client.sandboxes.delete_env_var("LOG_LEVEL")["name"] == "LOG_LEVEL"
        assert "rotated_at" in sync_client.sandboxes.rotate_signing_key()
    finally:
        sync_client.close_sandbox_streams()
        sync_httpx_client.close()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()


# ------------------------------------------------------------------ 2. sb.restart() and sb.events()


async def test_restart_and_events_async_and_sync() -> None:
    assert SandboxEvent is not None
    state: dict[str, Any] = {
        "restart_calls": [],
        "events_calls": [],
        "get_count": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        qs = dict(request.url.params)
        if request.method == "POST" and path == "/v3/sandboxes/sb_1/restart":
            rep = int(qs.get("replica", "0"))
            state["restart_calls"].append(rep)
            return httpx.Response(
                200,
                json={
                    "id": "sb_1",
                    "name": "worker",
                    "status": "active",
                    "instances": [{"replica": rep, "status": "running", "restarting": True}],
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sb_1":
            state["get_count"] += 1
            restarting = state["get_count"] == 1
            return httpx.Response(
                200,
                json={
                    "id": "sb_1",
                    "name": "worker",
                    "status": "active",
                    "instances": [
                        {"replica": 0, "status": "running", "restarting": restarting},
                        {"replica": 1, "status": "running", "restarting": restarting},
                    ],
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sb_1/events":
            rep = int(qs.get("replica", "0"))
            cursor = qs.get("cursor")
            state["events_calls"].append((rep, cursor))
            if cursor is None:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "kind": "container_started",
                                "at": "2026-12-09T15:00:00Z",
                                "message": "Container started",
                            }
                        ],
                        "next_cursor": "ev2",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "kind": "restarted",
                            "at": "2026-12-09T15:05:00Z",
                            "message": "Container restarted",
                            "replica": rep,
                        }
                    ],
                    "next_cursor": None,
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
        sandbox_async_client=async_client,
    )
    try:
        sb = AsyncSandbox(async_client, {"id": "sb_1", "name": "worker", "status": "active"})
        res = await sb.restart(wait=True, poll_interval=0.01, probe_exec=False)
        assert res is sb
        assert state["restart_calls"] == [0]
        assert state["get_count"] == 2
        assert sb.data["instances"][0]["restarting"] is False

        evs = await sb.events()
        assert len(evs) == 2
        assert isinstance(evs[0], SandboxEvent)
        assert evs[0].kind == "container_started"
        assert evs[0].message == "Container started"
        assert evs[0].replica == 0
        assert evs[0].at == datetime(2026, 12, 9, 15, 0, 0, tzinfo=timezone.utc)
        assert evs[1].kind == "restarted"
        assert evs[1].data["kind"] == "restarted"

        # Explicit replica on sync handle
        runner, ac = sync_client._get_sandbox_sync_bridge()
        sync_sb = SyncSandbox(
            sync_client,
            runner,
            AsyncSandbox(ac, {"id": "sb_1", "name": "worker", "status": "active"}),
        )
        sync_sb.restart(replica=1)
        assert state["restart_calls"][-1] == 1
        sync_evs = sync_sb.events(replica=1)
        assert len(sync_evs) == 2
        assert all(e.replica == 1 for e in sync_evs)
    finally:
        sync_client.close_sandbox_streams()
        sync_httpx_client.close()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()


# ------------------------------------------------------------------ 3. resume(snap) inheriting source_config


async def test_pause_and_resume_inherits_source_config_and_allows_overrides() -> None:
    created_payloads: list[dict[str, Any]] = []
    sb_counter = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sb_counter
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None

        if request.method == "POST" and path == "/v3/sandboxes":
            assert isinstance(body, dict)
            sb_counter += 1
            created_payloads.append(body)
            return httpx.Response(
                201,
                json={
                    "id": f"sb_{sb_counter}",
                    "name": body.get("name", f"sbx-{sb_counter}"),
                    "status": "active",
                    "gpu": body.get("gpu"),
                    "labels": body.get("labels", {}),
                    "volumes": body.get("volumes", []),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path.endswith("/snapshots"):
            return httpx.Response(
                201,
                json={
                    "id": "snap_1",
                    "status": "ready",
                    "image": "registry.hedra.dev/snaps/snap_1:latest",
                },
            )
        if request.method == "POST" and path.endswith("/stop"):
            return httpx.Response(
                200,
                json={"id": path.split("/")[-2], "status": "stopped"},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_httpx_client = httpx.Client(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
        sandbox_async_client=async_client,
    )
    try:
        sb = await async_client.sandboxes.create(
            image="python:3.12-slim",
            gpu="H100",
            cpu=4,
            memory_gb=16,
            scratch_gb=50,
            shm_gb=2,
            labels={"env": "dev"},
            volumes={"/data": "vol1"},
            egress={"mode": "none"},
            ports=[{"port": 8000, "auth": "none"}],
            env={"PLAIN": "secret-val"},
            secrets=[Secret.from_name("DB_PASS")],
            probe_exec=False,
        )
        snap = await sb.pause(wait=False)
        assert isinstance(snap, SandboxSnapshot)
        assert snap.source_config is not None
        assert snap.source_config["gpu"] == "h100:1"
        assert snap.source_config["cpu"] == 4
        assert snap.source_config["memory_gb"] == 16
        assert snap.source_config["scratch_gb"] == 50
        assert snap.source_config["shm_gb"] == 2
        assert snap.source_config["labels"] == {"env": "dev"}
        assert snap.source_config["volumes"] == [{"name": "vol1", "path": "/data"}]
        assert snap.source_config["egress"] == {"mode": "none"}
        assert snap.source_config["ports"] == [{"port": 8000, "auth": "none"}]
        # Never leak env or secrets into source_config
        serialized_cfg = json.dumps(snap.source_config)
        assert "secret-val" not in serialized_cfg
        assert "DB_PASS" not in serialized_cfg
        assert "env" not in snap.source_config
        assert "secrets" not in snap.source_config

        # 1. Resume with no overrides -> inherits all shape fields
        await async_client.sandboxes.resume(snap, probe_exec=False)
        resumed_default = created_payloads[-1]
        assert resumed_default["image"] == "registry.hedra.dev/snaps/snap_1:latest"
        assert resumed_default["gpu"] == "h100:1"
        assert resumed_default["resources"] == {
            "cpu": 4,
            "memory_gb": 16,
            "scratch_gb": 50,
            "shm_gb": 2,
        }
        assert resumed_default["labels"] == {"env": "dev"}
        assert resumed_default["volumes"] == [{"name": "vol1", "path": "/data"}]
        assert resumed_default["egress"] == {"mode": "none"}
        assert resumed_default["ports"] == [{"port": 8000, "auth": "none"}]
        assert "env" not in resumed_default

        # 2. Resume overriding GPU to A100
        await AsyncSandbox.resume(async_client, snap, gpu="A100", probe_exec=False)
        assert created_payloads[-1]["gpu"] == "a100:1"
        assert created_payloads[-1]["resources"]["cpu"] == 4

        # 3. Resume explicitly overriding gpu=None -> CPU sandbox (no "gpu" key)
        await async_client.sandboxes.resume(snap, gpu=None, probe_exec=False)
        assert "gpu" not in created_payloads[-1]

        # 4. Sync resume inherits too and overrides cleanly
        sync_client.sandboxes.resume(snap, probe_exec=False)
        assert created_payloads[-1]["gpu"] == "h100:1"
        sync_client.sandboxes.resume(snap, gpu="L40S", cpu=8, probe_exec=False)
        assert created_payloads[-1]["gpu"] == "l40s:1"
        assert created_payloads[-1]["resources"]["cpu"] == 8

        # 5. CPU dind=True paused -> resumed without gpu preserves dind=True;
        #    resumed WITH gpu="H100" does not conflict on dind=True.
        dind_sb = await async_client.sandboxes.create(dind=True, probe_exec=False)
        dind_snap = await dind_sb.pause(wait=False)
        assert dind_snap.source_config is not None
        assert dind_snap.source_config.get("dind") is True

        await async_client.sandboxes.resume(dind_snap, probe_exec=False)
        assert created_payloads[-1].get("dind") is True
        assert "gpu" not in created_payloads[-1]

        await async_client.sandboxes.resume(dind_snap, gpu="H100", probe_exec=False)
        assert created_payloads[-1]["gpu"] == "h100:1"
        assert "dind" not in created_payloads[-1]
    finally:
        sync_client.close_sandbox_streams()
        sync_httpx_client.close()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()


# ------------------------------------------------------------------ 4, 5, 6. Real gRPC: stdin: str, fs.exists, logs(lines=True)


async def test_grpc_stdin_str_fs_exists_and_logs_lines(
    section1_broker: tuple[str, _Section1Servicer],
) -> None:
    broker_url, servicer = section1_broker

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_grpc/session":
            return httpx.Response(
                200,
                json={
                    "token": "tok-sec1",
                    "broker_url": broker_url,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": request.url.path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
        sandbox_broker_insecure=True,
    )
    sync_httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_backend = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
        sandbox_broker_insecure=True,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        sandbox_broker_insecure=True,
        sandbox_async_client=sync_backend,
    )
    try:
        sb = AsyncSandbox(async_client, {"id": "sb_grpc", "name": "grpc-sb", "status": "active"})
        runner, ac = sync_client._get_sandbox_sync_bridge()
        sync_sb = SyncSandbox(
            sync_client,
            runner,
            AsyncSandbox(ac, {"id": "sb_grpc", "name": "grpc-sb", "status": "active"}),
        )

        # --- 4. stdin: str shorthand (async + sync + >32 KiB chunking) ---
        res = await sb.exec(["python3", "-"], stdin="print(1 + 1)")
        assert res.ok
        assert res.stdout.strip() == "2"
        assert servicer.exec_got_eof is True

        big_str = "x" * (40 * 1024) + "🚀"
        big_res = await sb.exec(["cat"], stdin=big_str)
        assert big_res.stdout == big_str
        assert len(servicer.exec_stdin_frames) == 2
        assert len(servicer.exec_stdin_frames[0]) == 32 * 1024
        assert servicer.exec_got_eof is True

        sync_res = await asyncio.to_thread(sync_sb.exec, ["python3", "-"], stdin="print(20 + 22)")
        assert sync_res.stdout.strip() == "42"

        with pytest.raises(TypeError):
            sync_sb.exec(["cat"], stdin=123)  # type: ignore[arg-type]

        # --- 5. sb.fs.exists(path) ---
        servicer.stat_errors["/root/secret"] = (grpc.StatusCode.PERMISSION_DENIED, "denied")
        assert await sb.fs.exists("/workspace/hello.txt") is True
        assert await sb.fs.exists("/workspace/missing.txt") is False
        with pytest.raises(SandboxStreamError) as exc_info:
            await sb.fs.exists("/root/secret")
        assert exc_info.value.code == "permission_denied"

        assert await asyncio.to_thread(sync_sb.fs.exists, "/workspace/hello.txt") is True
        assert await asyncio.to_thread(sync_sb.fs.exists, "/workspace/missing.txt") is False
        with pytest.raises(SandboxStreamError) as sync_exc_info:
            await asyncio.to_thread(sync_sb.fs.exists, "/root/secret")
        assert sync_exc_info.value.code == "permission_denied"

        # --- 6. sb.logs(..., lines=True) with split UTF-8 & split \r\n ---
        with pytest.raises(ValueError, match="cannot combine lines=True with raw=True"):
            sb.logs(raw=True, lines=True)  # type: ignore[call-overload]
        with pytest.raises(ValueError, match="cannot combine lines=True with raw=True"):
            sync_sb.logs(raw=True, lines=True)  # type: ignore[call-overload]

        full_log = "héllo 🚀\r\nworld\ntrailing".encode("utf-8")
        # Split right through the middle of 'é' (2 bytes), '🚀' (4 bytes), and '\r\n'
        servicer.log_chunks = [
            full_log[:2],
            full_log[2:9],
            full_log[9:12],
            full_log[12:13],
            full_log[13:],
        ]
        async_lines = [line async for line in sb.logs(lines=True)]
        assert async_lines == ["héllo 🚀", "world", "trailing"]

        async_lines_keep = [line async for line in sb.logs(lines=True, keepends=True)]
        assert async_lines_keep == ["héllo 🚀\r\n", "world\n", "trailing"]

        sync_lines = await asyncio.to_thread(lambda: list(sync_sb.logs(lines=True)))
        assert sync_lines == ["héllo 🚀", "world", "trailing"]
    finally:
        await asyncio.to_thread(sync_client.close_sandbox_streams)
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()
        await sync_httpx_client.aclose()


# ------------------------------------------------------------------ 7. Image.add_local_python_source


def test_image_add_local_python_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Create a real local package and a single-file module in tmp_path
    pkg_dir = tmp_path / "sample_pkg_sec1"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg_dir / "helper.py").write_text("def hi(): return 'ok'\n", encoding="utf-8")
    (pkg_dir / "skip.tmp").write_text("temp\n", encoding="utf-8")
    pycache = pkg_dir / "__pycache__"
    pycache.mkdir()
    (pycache / "helper.cpython-310.pyc").write_bytes(b"pyc-bytes")
    (pkg_dir / "junk.pyo").write_bytes(b"pyo")
    pytest_cache = pkg_dir / ".pytest_cache"
    pytest_cache.mkdir()
    (pytest_cache / "README.md").write_text("cache\n", encoding="utf-8")

    single_mod = tmp_path / "single_mod_sec1.py"
    single_mod.write_text("ANSWER = 42\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    img = (
        Image.debian_slim("3.12")
        .add_local_python_source("sample_pkg_sec1", ignore=["*.tmp"])
        .add_local_python_source("single_mod_sec1")
    )
    assert img.needs_build is True
    df = img.to_dockerfile()
    assert 'COPY [".hedra_ctx/d0/", "/root/sample_pkg_sec1"]' in df
    assert 'COPY [".hedra_ctx/f1/single_mod_sec1.py", "/root/single_mod_sec1.py"]' in df
    # ENV PYTHONPATH emitted only ONCE for /root
    assert df.count("ENV PYTHONPATH=/root:${PYTHONPATH:-}") == 1

    # Different remote_dir adds its own PYTHONPATH once
    img2 = img.add_local_python_source("single_mod_sec1", remote_dir="/app")
    df2 = img2.to_dockerfile()
    assert df2.count("ENV PYTHONPATH=/root:${PYTHONPATH:-}") == 1
    assert df2.count("ENV PYTHONPATH=/app:${PYTHONPATH:-}") == 1

    # Verify tar archive contents and ignores
    tar_bytes, _ = _pack_build_context(None, img._collect_staged_sources())
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert ".hedra_ctx/d0/__init__.py" in names
    assert ".hedra_ctx/d0/helper.py" in names
    assert ".hedra_ctx/f1/single_mod_sec1.py" in names
    assert not any("__pycache__" in n for n in names)
    assert not any(n.endswith(".pyc") or n.endswith(".pyo") for n in names)
    assert not any(".pytest_cache" in n for n in names)
    assert not any(n.endswith(".tmp") for n in names)

    # Error handling
    with pytest.raises(ValueError, match="at least one module"):
        Image.debian_slim().add_local_python_source()
    with pytest.raises(ModuleNotFoundError):
        Image.debian_slim().add_local_python_source("nonexistent_hedra_module_xyz")
    with pytest.raises(ValueError, match="built-in, frozen, or non-.py"):
        Image.debian_slim().add_local_python_source("sys")
    with pytest.raises(ValueError, match="invalid Python module name"):
        Image.debian_slim().add_local_python_source("bad-mod")


# ------------------------------------------------------------------ 8. Secret.from_config + CPU MicroVM hint


async def test_secret_from_config_and_cpu_microvm_hint() -> None:
    cfg_ref = Secret.from_config("LOG_LEVEL")
    assert cfg_ref.kind == "config"
    assert cfg_ref.is_named is True
    assert cfg_ref.to_env_entries() == {"LOG_LEVEL": {"ref": "LOG_LEVEL"}}
    assert repr(cfg_ref) == "Secret.from_config('LOG_LEVEL')"

    cfg_aliased = Secret.from_config("LOG_LEVEL", env_var="APP_LOG_LEVEL")
    assert cfg_aliased.to_env_entries() == {"APP_LOG_LEVEL": {"ref": "LOG_LEVEL"}}
    assert repr(cfg_aliased) == "Secret.from_config('LOG_LEVEL', env_var='APP_LOG_LEVEL')"

    sec_ref = Secret.from_name("OPENAI_API_KEY")
    assert sec_ref.kind == "secret"
    assert sec_ref != cfg_ref
    assert Secret.from_dict({"A": "1"}).kind == "inline"

    expected_hint = (
        "Hint: CPU MicroVM sandboxes do not support workspace Secret refs at create time; "
        "use Secret.from_config(...) for non-sensitive configs, or pass "
        "secrets=[Secret.from_name(...)] to sb.exec()/sb.spawn() instead."
    )

    mode = {"status": 400}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            body = json.loads(request.content.decode())
            if mode["status"] == 201:
                return httpx.Response(
                    201,
                    json={
                        "id": "sb_ok",
                        "name": "ok",
                        "status": "active",
                        "gpu": body.get("gpu"),
                        "instances": [{"replica": 0, "status": "running", "restarting": False}],
                    },
                )
            return httpx.Response(
                mode["status"],
                json={
                    "error": {
                        "code": "invalid_argument",
                        "message": "CPU sandbox cannot reference Secret OPENAI_API_KEY",
                    }
                },
            )
        return httpx.Response(404)

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    try:
        # 1. CPU + Secret.from_name via secrets= on 400 -> enriched with actionable hint
        with pytest.raises(SandboxStreamError) as exc1:
            await async_client.sandboxes.create(
                secrets=[Secret.from_name("OPENAI_API_KEY")],
                wait=False,
            )
        assert expected_hint in exc1.value.message

        # 2. CPU + Secret.from_name via env= on 422 -> enriched with actionable hint
        mode["status"] = 422
        with pytest.raises(SandboxStreamError) as exc2:
            await async_client.sandboxes.create(
                env={"OPENAI_API_KEY": Secret.from_name("OPENAI_API_KEY")},
                wait=False,
            )
        assert expected_hint in exc2.value.message

        # 3. CPU + Secret.from_config on 400 -> NO secret hint
        mode["status"] = 400
        with pytest.raises(SandboxStreamError) as exc3:
            await async_client.sandboxes.create(
                secrets=[Secret.from_config("LOG_LEVEL")],
                wait=False,
            )
        assert expected_hint not in exc3.value.message

        # 4. GPU + Secret.from_name on 400 -> NO CPU hint
        with pytest.raises(SandboxStreamError) as exc4:
            await async_client.sandboxes.create(
                gpu="H100",
                secrets=[Secret.from_name("OPENAI_API_KEY")],
                wait=False,
            )
        assert expected_hint not in exc4.value.message

        # 5. Forward-compatible: if server accepts Secret.from_name on CPU (201), create succeeds!
        mode["status"] = 201
        sb_ok = await async_client.sandboxes.create(
            secrets=[Secret.from_name("OPENAI_API_KEY")],
            wait=False,
        )
        assert sb_ok.id == "sb_ok"
    finally:
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()


# Also verify URL-encoding on get_env_var / delete_env_var when special chars exist
async def test_env_var_name_url_encoding() -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"name": "A/B", "type": "config"})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    try:
        await client.sandboxes.get_env_var("A/B")
        await client.sandboxes.delete_env_var("A/B")
        expected = f"/v3/sandboxes/environment-variables/{urllib.parse.quote('A/B', safe='')}"
        assert seen_paths == [expected, expected]
    finally:
        await client.aclose_sandbox_streams()
        await httpx_client.aclose()


# ------------------------------------------------------------------ Native pause/resume & tunnel custom_domain


async def test_native_pause_and_same_id_resume_plus_fallback() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    mode = {"native": True, "pause_polls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, path, body))

        if request.method == "POST" and path == "/v3/sandboxes/sandbox_native/pause":
            if not mode["native"]:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "not enabled"}})
            mode["pause_polls"] = 0
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_native",
                    "name": "my-native-sb",
                    "status": "pausing",
                    "gpu": "h100:1",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_native":
            mode["pause_polls"] += 1
            if mode["pause_polls"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "sandbox_native",
                        "name": "my-native-sb",
                        "status": "paused",
                        "gpu": "h100:1",
                        "paused_at": "2026-12-09T16:00:00Z",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_native",
                    "name": "my-native-sb",
                    "status": "active",
                    "gpu": "h100:1",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_native/resume":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_native",
                    "name": "my-native-sb",
                    "status": "active",
                    "gpu": "h100:1",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_native/snapshots":
            return httpx.Response(
                201,
                json={
                    "id": "snap_fb_1",
                    "status": "ready",
                    "image": "registry.hedra.dev/snaps/snap_fb_1:latest",
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_native/stop":
            return httpx.Response(
                200,
                json={"id": "sandbox_native", "name": "my-native-sb", "status": "stopped"},
            )
        if request.method == "POST" and path == "/v3/sandboxes":
            assert isinstance(body, dict)
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_recreated",
                    "name": body.get("name", "recreated"),
                    "status": "active",
                    "gpu": body.get("gpu"),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_backend = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        sandbox_async_client=sync_backend,
    )
    try:
        sb = AsyncSandbox(
            async_client,
            {"id": "sandbox_native", "name": "my-native-sb", "status": "active", "gpu": "h100:1"},
        )
        # 1. Native pause -> POST /sandboxes/{id}/pause with keep_memory=True, waits pausing -> paused
        snap = await sb.pause(keep_memory=True, poll_interval=0.01)
        assert snap.native_pause is True
        assert snap.sandbox_id == "sandbox_native"
        assert snap.id == "sandbox_native"
        assert snap.status == "paused"
        assert sb.status == "paused"
        assert ("POST", "/v3/sandboxes/sandbox_native/pause", {"keep_memory": True}) in calls

        # 2. Native same-ID resume via SandboxSnapshot(native_pause=True)
        resumed1 = await async_client.sandboxes.resume(snap, probe_exec=False)
        assert resumed1.id == "sandbox_native"
        assert resumed1.status == "active"

        # 3. Native same-ID resume via AsyncSandbox handle directly
        resumed2 = await AsyncSandbox.resume(sb, probe_exec=False)
        assert resumed2.id == "sandbox_native"

        # 4. Native same-ID resume via sandbox ID string (non-snap_)
        resumed3 = await async_client.sandboxes.resume("sandbox_native", probe_exec=False)
        assert resumed3.id == "sandbox_native"

        # 5. Sync native pause + same-ID resume
        runner, ac = sync_client._get_sandbox_sync_bridge()
        sync_sb = SyncSandbox(
            sync_client,
            runner,
            AsyncSandbox(
                ac,
                {"id": "sandbox_native", "name": "my-native-sb", "status": "active", "gpu": "h100:1"},
            ),
        )
        sync_snap = sync_sb.pause(keep_memory=False, poll_interval=0.01)
        assert sync_snap.native_pause is True
        assert ("POST", "/v3/sandboxes/sandbox_native/pause", {"keep_memory": False}) in calls
        sync_resumed = sync_client.sandboxes.resume(sync_snap, probe_exec=False)
        assert sync_resumed.id == "sandbox_native"
        sync_resumed2 = SyncSandbox.resume(sync_sb, probe_exec=False)
        assert sync_resumed2.id == "sandbox_native"

        # 6. 404 fallback on pause -> snapshot_filesystem + terminate -> resume recreates from image
        mode["native"] = False
        fb_snap = await sb.pause(wait=False)
        assert fb_snap.native_pause is False
        assert fb_snap.id == "snap_fb_1"
        assert fb_snap.image == "registry.hedra.dev/snaps/snap_fb_1:latest"
        recreated = await async_client.sandboxes.resume(fb_snap, probe_exec=False)
        assert recreated.id == "sandbox_recreated"
        assert recreated.gpu == "h100:1"
    finally:
        sync_client.close_sandbox_streams()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()
        await sync_httpx_client.aclose()


async def test_tunnel_custom_domain_passthrough_async_and_sync() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_tun/tunnels":
            body = json.loads(request.content.decode())
            seen_bodies.append(body)
            resp: dict[str, Any] = {
                "id": "tun_1",
                "port": body["port"],
                "protocol": body["protocol"],
                "auth_mode": body["auth_mode"],
                "url": f"https://{body.get('custom_domain', 'tun-1.hedra.run')}",
            }
            if "custom_domain" in body:
                resp["custom_domain"] = body["custom_domain"]
            return httpx.Response(201, json=resp)
        return httpx.Response(404)

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_backend = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        sandbox_async_client=sync_backend,
    )
    try:
        sb = AsyncSandbox(async_client, {"id": "sb_tun", "name": "tun-sb", "status": "active"})
        # Default payload omits custom_domain
        t1 = await sb.open_tunnel(8080)
        assert "custom_domain" not in seen_bodies[-1]
        assert t1.custom_domain is None

        # Explicit custom_domain passed through and parsed onto SandboxTunnel
        t2 = await sb.open_tunnel(8080, custom_domain="app.example.com")
        assert seen_bodies[-1]["custom_domain"] == "app.example.com"
        assert t2.custom_domain == "app.example.com"
        assert t2.url == "https://app.example.com"

        with pytest.raises(ValueError, match="custom_domain"):
            await sb.open_tunnel(8080, custom_domain="bad domain")

        # Sync mirror
        runner, ac = sync_client._get_sandbox_sync_bridge()
        sync_sb = SyncSandbox(
            sync_client,
            runner,
            AsyncSandbox(ac, {"id": "sb_tun", "name": "tun-sb", "status": "active"}),
        )
        t3 = sync_sb.open_tunnel(9000, custom_domain="api.example.com")
        assert seen_bodies[-1]["custom_domain"] == "api.example.com"
        assert t3.custom_domain == "api.example.com"
    finally:
        sync_client.close_sandbox_streams()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()
        await sync_httpx_client.aclose()
