"""Tests for final ergonomics upgrade: client.sandboxes, create_if_not_exists, pause/resume, Secret, Volume, fs.rename, logs, SyncTTYSession, and ProcessStream text/lines."""

from __future__ import annotations

import asyncio
import json
import os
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
    AsyncSandboxesClient,
    Hedra,
    LogChunk,
    Sandbox,
    Secret,
    SyncSandbox,
    SyncSandboxesClient,
    SyncTTYSession,
    Volume,
    VolumeFileEntry,
)
from hedra.sandbox_stream import SandboxSnapshot, SandboxStreamError
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc


class _ErgonomicsServicer(session_pb2_grpc.SessionServiceServicer):
    """In-process ``SessionService`` servicer for ``FsStat``, ``Logs``, ``Exec`` (with rename/secrets/split UTF-8), and TTY."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.seen_starts: list[Any] = []
        self.seen_resizes: list[tuple[int, int]] = []
        self.seen_logs_reqs: list[Any] = []
        self.reject_first_logs_auth = False
        self._logs_calls = 0

    async def FsStat(self, request: Any, context: Any) -> Any:
        p = self.root / request.path.lstrip("/")
        if not p.exists():
            await context.abort(grpc.StatusCode.NOT_FOUND, f"missing {request.path}")
        st = os.lstat(p)
        name = request.path.rstrip("/").rsplit("/", 1)[-1] or "/"
        return session_pb2.FsStatResponse(
            info=session_pb2.FsFileInfo(
                path=request.path,
                name=name,
                type=session_pb2.FS_FILE_TYPE_FILE,
                size=st.st_size,
                mode=st.st_mode & 0o7777,
                modified_time=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
            )
        )

    async def Logs(self, request: Any, context: Any) -> AsyncIterator[Any]:
        self._logs_calls += 1
        if self.reject_first_logs_auth and self._logs_calls == 1:
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale jwt")
        self.seen_logs_reqs.append(request)
        now = datetime(2026, 12, 9, 15, 0, 0, tzinfo=timezone.utc)
        # Split a 4-byte UTF-8 rocket emoji (b"\xf0\x9f\x9a\x80") across two frames!
        yield session_pb2.LogChunk(
            data=b"boot \xf0\x9f",
            at=now,
            session_id="sess-1",
            stream=session_pb2.STREAM_STDOUT,
        )
        yield session_pb2.LogChunk(
            data=b"\x9a\x80 ready\n",
            at=now,
            session_id="sess-1",
            stream=session_pb2.STREAM_STDERR,
            eof=True,
        )

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        start = first.start
        self.seen_starts.append(start)
        argv = list(start.argv)

        if start.tty:
            buf = bytearray()
            async for req in request_iterator:
                which = req.WhichOneof("frame")
                if which == "resize":
                    self.seen_resizes.append((int(req.resize.rows), int(req.resize.cols)))
                elif which == "stdin":
                    buf.extend(req.stdin)
                    yield session_pb2.ExecServerFrame(
                        data=session_pb2.ExecData(
                            stream=session_pb2.STREAM_STDOUT,
                            chunk=b"tty:" + bytes(req.stdin),
                        )
                    )
                elif which == "stdin_eof":
                    break
            yield session_pb2.ExecServerFrame(exit_code=0)
            return

        if len(argv) == 6 and argv[0] == "sh" and argv[3] == "hedra-rename":
            old_p = self.root / argv[4].lstrip("/")
            new_p = self.root / argv[5].lstrip("/")
            if not old_p.exists():
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(
                        stream=session_pb2.STREAM_STDERR,
                        chunk=f"mv: cannot stat '{argv[4]}': No such file or directory\n".encode(),
                    )
                )
                yield session_pb2.ExecServerFrame(exit_code=1)
                return
            new_p.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old_p, new_p)
            yield session_pb2.ExecServerFrame(exit_code=0)
            return

        if argv == ["split-utf8-lines"]:
            # Split multi-byte UTF-8 across chunks with CRLF, LF, and trailing partial line
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"line1 \xf0\x9f")
            )
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(
                    stream=session_pb2.STREAM_STDOUT,
                    chunk=b"\x9a\x80\r\nline2\npartial-eof",
                )
            )
            yield session_pb2.ExecServerFrame(exit_code=0)
            return

        payload = json.dumps(
            {
                "argv": argv,
                "env": dict(start.env),
                "secret_names": list(start.secret_names),
            },
            sort_keys=True,
        ).encode("utf-8")
        yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=payload))
        yield session_pb2.ExecServerFrame(exit_code=0)


@pytest.fixture
async def ergonomics_broker(tmp_path: Path) -> AsyncIterator[tuple[str, _ErgonomicsServicer, Path]]:
    root = tmp_path / "sandbox_root"
    root.mkdir()
    servicer = _ErgonomicsServicer(root)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", servicer, root
    finally:
        await server.stop(grace=0.5)


def _make_async_client(
    broker_url: str,
    *,
    handler: Any,
) -> AsyncHedra:
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    def wrapped(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "jwt-erg",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": int(request.url.params.get("replica", "0")),
                },
            )
        resp = handler(request)
        if resp is not None:
            return resp
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    return AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(wrapped)),
    )


# ------------------------------------------------------------------ 1. Top-level exports & client.sandboxes


async def test_top_level_exports_and_sandboxes_namespace_no_recursion(
    ergonomics_broker: tuple[str, _ErgonomicsServicer, Path],
) -> None:
    broker_url, _, _ = ergonomics_broker
    assert Sandbox is SyncSandbox is hedra.Sandbox is hedra.client.Sandbox
    for sym in (
        "Sandbox",
        "Secret",
        "Volume",
        "VolumeFileEntry",
        "LogChunk",
        "AsyncSandboxesClient",
        "SyncSandboxesClient",
        "SyncTTYSession",
    ):
        assert sym in hedra.__all__
        assert sym in hedra.client.__all__
    for colliding in ("SandboxEvent", "SandboxConnectToken", "SandboxSnapshot", "SandboxTunnel"):
        assert colliding not in hedra._HAND_SANDBOX_EXPORTS

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response | None:
        seen_urls.append(f"{request.method} {request.url}")
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_ns",
                    "name": "ns-box",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "GET" and path in ("/v3/sandboxes/sandbox_ns", "/v3/sandboxes/ns-box"):
            return httpx.Response(
                200,
                json={"id": "sandbox_ns", "name": "ns-box", "status": "active"},
            )
        if request.method == "GET" and path == "/v3/sandboxes":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "sandbox_ns",
                            "name": "ns-box",
                            "status": "active",
                            "labels": {"env": "dev"},
                        }
                    ],
                    "next_cursor": None,
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/snapshots":
            return httpx.Response(
                200,
                json={"data": [{"id": "snap_ns", "status": "ready", "image": "reg/s@sha256:1"}], "next_cursor": None},
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/snapshots/snap_ns":
            return httpx.Response(204)
        return None

    client = _make_async_client(broker_url, handler=handler)
    try:
        assert isinstance(client.sandboxes, AsyncSandboxesClient)
        # No public `sandboxes_raw` or `.raw` attribute anywhere
        assert not hasattr(client, "sandboxes_raw")
        assert not hasattr(client.sandboxes, "raw")
        with pytest.raises(AttributeError, match="no attribute 'some_future_endpoint'"):
            _ = client.sandboxes.some_future_endpoint

        # Live handle methods work with ZERO recursion
        sb = await client.sandboxes.create(name="ns-box", wait=False)
        assert isinstance(sb, AsyncSandbox) and sb.id == "sandbox_ns"
        assert (await client.sandboxes.get("sandbox_ns")).id == "sandbox_ns"
        assert (await client.sandboxes.from_id("sandbox_ns")).id == "sandbox_ns"
        assert (await client.sandboxes.from_name("ns-box")).name == "ns-box"

        listed = await client.sandboxes.list(labels={"env": "dev"}, name="ns-box", all=True, members=True, replica=1)
        assert len(listed) == 1 and listed[0].replica == 1
        list_req = [u for u in seen_urls if u.startswith("GET ") and "/v3/sandboxes?" in u][-1]
        assert "label=env%3Ddev" in list_req
        assert "name=ns-box" in list_req
        assert "all=true" in list_req
        assert "members=true" in list_req

        assert [s.id for s in await client.sandboxes.list_snapshots()] == ["snap_ns"]
        await client.sandboxes.delete_snapshot("snap_ns")

        # Delegation to private generated client when present (zero recursion, still no `.raw`!)
        generated_calls: list[str] = []

        async def fake_list_gpus() -> list[dict[str, str]]:
            generated_calls.append("list_gpus")
            return [{"model": "h100"}]

        async def fake_future_endpoint() -> str:
            generated_calls.append("future_endpoint")
            return "ok"

        async def fake_create(**kwargs: Any) -> dict[str, Any]:
            generated_calls.append("generated_create")
            return {"id": "sandbox_ns", "name": kwargs.get("name", "gen"), "status": "active"}

        fake_generated = SimpleNamespace(
            list_gpus=fake_list_gpus,
            some_future_endpoint=fake_future_endpoint,
            create=fake_create,
        )
        client.sandboxes = fake_generated  # type: ignore[assignment]
        assert not hasattr(client, "sandboxes_raw")
        assert not hasattr(client.sandboxes, "raw")
        assert await client.sandboxes.list_gpus() == [{"model": "h100"}]
        assert await client.sandboxes.some_future_endpoint() == "ok"
        sb2 = await client.sandboxes.create(name="via-gen", wait=False)
        assert isinstance(sb2, AsyncSandbox) and sb2.name == "via-gen"
        assert generated_calls == ["list_gpus", "future_endpoint", "generated_create"]
    finally:
        await client.aclose_sandbox_streams()

    # Sync client.sandboxes namespace
    sync_backend = _make_async_client(broker_url, handler=handler)
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        assert isinstance(sync_client.sandboxes, SyncSandboxesClient)
        assert not hasattr(sync_client, "sandboxes_raw")
        assert not hasattr(sync_client.sandboxes, "raw")
        with pytest.raises(AttributeError, match="no attribute 'some_future_endpoint'"):
            _ = sync_client.sandboxes.some_future_endpoint
        sb_sync = sync_client.sandboxes.create(name="ns-box", wait=False)
        assert isinstance(sb_sync, SyncSandbox) and sb_sync.id == "sandbox_ns"
        assert sync_client.sandboxes.get("sandbox_ns").id == "sandbox_ns"
        assert len(sync_client.sandboxes.list(name="ns-box")) == 1
        assert [s.id for s in sync_client.sandboxes.list_snapshots()] == ["snap_ns"]
        sync_client.sandboxes.delete_snapshot("snap_ns")

        fake_sync_generated = SimpleNamespace(get_quota=lambda: {"gpu_quota_remaining": 4})
        sync_client.sandboxes = fake_sync_generated  # type: ignore[assignment]
        assert not hasattr(sync_client, "sandboxes_raw")
        assert not hasattr(sync_client.sandboxes, "raw")
        assert sync_client.sandboxes.get_quota() == {"gpu_quota_remaining": 4}
    finally:
        sync_client.close_sandbox_streams()


# ------------------------------------------------------------------ 2. create_if_not_exists, pause, resume


async def test_create_if_not_exists_pause_and_resume(
    ergonomics_broker: tuple[str, _ErgonomicsServicer, Path],
) -> None:
    broker_url, _, _ = ergonomics_broker
    state: dict[str, Any] = {
        "existing_status": None,  # None => 404, "active", "ended"
        "race_409": False,
        "creates": [],
        "stops": [],
    }

    def handler(request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else {}
        if request.method == "GET" and path in ("/v3/sandboxes/my-sb", "/v3/sandboxes/sandbox_cur"):
            st = state["existing_status"]
            if st is None:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "none"}})
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_cur",
                    "name": "my-sb",
                    "status": st,
                    "gpu": "h100:1",
                    "labels": {"env": "prod"},
                    "volumes": [{"name": "data", "path": "/data"}],
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes":
            state["creates"].append(body)
            if state["race_409"]:
                state["existing_status"] = "active"
                return httpx.Response(409, json={"error": {"code": "ALREADY_EXISTS", "message": "concurrent create"}})
            state["existing_status"] = "active"
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_cur",
                    "name": body.get("name") or "resumed-sb",
                    "status": "active",
                    "gpu": body.get("gpu"),
                    "labels": body.get("labels", {}),
                    "volumes": body.get("volumes", []),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_cur/pause":
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "not enabled"}})
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_cur/snapshots":
            return httpx.Response(
                201,
                json={
                    "id": "snap_paused",
                    "status": "ready",
                    "image": "registry.hedra.internal/ws/paused@sha256:beef",
                    "size_bytes": 4096,
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/snapshots/snap_paused":
            return httpx.Response(
                200,
                json={
                    "id": "snap_paused",
                    "status": "ready",
                    "image": "registry.hedra.internal/ws/paused@sha256:beef",
                    "size_bytes": 4096,
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_cur/stop":
            state["stops"].append(path)
            state["existing_status"] = "ended"
            return httpx.Response(
                200,
                json={"id": "sandbox_cur", "name": "my-sb", "status": "ended"},
            )
        return None

    client = _make_async_client(broker_url, handler=handler)
    try:
        # 1. Miss (404) -> creates
        sb = await client.sandboxes.create_if_not_exists("my-sb", image="python:3.12-slim", probe_exec=False)
        assert sb.id == "sandbox_cur"
        assert len(state["creates"]) == 1

        # 2. Hit (active) -> returns existing without creating again
        sb_hit = await AsyncSandbox.create_if_not_exists(client, "my-sb", probe_exec=False)
        assert sb_hit.id == "sandbox_cur"
        assert len(state["creates"]) == 1

        # 3. Terminal existing ("ended") -> creates fresh sandbox
        state["existing_status"] = "ended"
        async with AsyncSandbox.create_if_not_exists(client, "my-sb", probe_exec=False) as sb_recreated:
            assert sb_recreated.id == "sandbox_cur"
            assert len(state["creates"]) == 2
        assert len(state["stops"]) == 1

        # 4. Concurrent 409 race -> adopts existing sandbox via from_name() even after retries
        state["existing_status"] = None
        state["race_409"] = True
        sb_raced = await client.sandboxes.create_if_not_exists("my-sb", probe_exec=False)
        state["race_409"] = False
        assert sb_raced.id == "sandbox_cur"
        assert sb_raced.status == "active"

        # 5. pause() snapshots filesystem + terminates + records source_config
        snap = await sb_raced.pause(exclude_paths=["/tmp"], poll_interval=0.01)
        assert isinstance(snap, SandboxSnapshot)
        assert snap.id == "snap_paused"
        assert snap.image == "registry.hedra.internal/ws/paused@sha256:beef"
        assert snap.source_config is not None
        assert snap.source_config["sandbox_id"] == "sandbox_cur"
        assert sb_raced.status == "ended"

        # 6. resume() from SandboxSnapshot object AND from snapshot ID string
        resumed1 = await client.sandboxes.resume(snap, gpu="H100", probe_exec=False)
        assert resumed1.id == "sandbox_cur"
        assert state["creates"][-1]["image"] == "registry.hedra.internal/ws/paused@sha256:beef"
        assert state["creates"][-1]["gpu"] == "h100:1"

        resumed2 = await AsyncSandbox.resume(client, "snap_paused", cpu=4, probe_exec=False)
        assert resumed2.id == "sandbox_cur"
        assert state["creates"][-1]["image"] == "registry.hedra.internal/ws/paused@sha256:beef"
        assert state["creates"][-1]["resources"] == {"cpu": 4}
    finally:
        await client.aclose_sandbox_streams()

    # Sync create_if_not_exists, pause, resume
    state["existing_status"] = None
    sync_backend = _make_async_client(broker_url, handler=handler)
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        sb_s = sync_client.sandboxes.create_if_not_exists("my-sb", probe_exec=False)
        snap_s = sb_s.pause(poll_interval=0.01)
        assert snap_s.id == "snap_paused"
        sb_s2 = sync_client.sandboxes.resume("snap_paused", probe_exec=False)
        assert sb_s2.id == "sandbox_cur"
    finally:
        sync_client.close_sandbox_streams()


# ------------------------------------------------------------------ 3. Secret & Volume


async def test_secret_constructors_redaction_crud_and_wiring(
    ergonomics_broker: tuple[str, _ErgonomicsServicer, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker_url, servicer, _ = ergonomics_broker

    # Constructors & redaction
    s_named = Secret.from_name("OPENAI_API_KEY")
    s_aliased = Secret.from_name("HF_TOKEN", env_var="HUGGINGFACE_TOKEN")
    s_dict = Secret.from_dict({"TOP_SECRET": "super-secret-value-123"})
    assert "super-secret-value-123" not in repr(s_dict)
    assert "super-secret-value-123" not in str(s_dict)
    assert "TOP_SECRET" in repr(s_dict)
    assert s_named.to_env_entries() == {"OPENAI_API_KEY": {"ref": "OPENAI_API_KEY"}}
    assert s_aliased.to_env_entries() == {"HUGGINGFACE_TOKEN": {"ref": "HF_TOKEN"}}

    monkeypatch.setenv("LOCAL_API_KEY", "from-local-env")
    s_env = Secret.from_local_environ(["LOCAL_API_KEY", "MISSING_VAR"], allow_missing=True)
    assert s_env.keys == ("LOCAL_API_KEY",)
    assert "from-local-env" not in repr(s_env)
    with pytest.raises(KeyError):
        Secret.from_local_environ(["MISSING_VAR"])

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\n\nexport FOO='bar baz'\nQUOTED=\"line1\\nline2\"\nPLAIN=abc # inline comment\n",
        encoding="utf-8",
    )
    s_dotenv = Secret.from_dotenv(dotenv)
    assert s_dotenv.to_env_entries() == {
        "FOO": "bar baz",
        "QUOTED": "line1\nline2",
        "PLAIN": "abc",
    }
    assert "bar baz" not in repr(s_dotenv)

    seen_http: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response | None:
        body = json.loads(request.content.decode()) if request.content else {}
        seen_http.append((request.method, str(request.url), body))
        path = request.url.path
        if request.method == "POST" and path == "/v3/sandboxes/environment-variables":
            return httpx.Response(201, json={"name": body["name"], "type": "secret"})
        if request.method == "GET" and path == "/v3/sandboxes/environment-variables":
            return httpx.Response(
                200,
                json={"data": [{"name": "OPENAI_API_KEY", "type": "secret"}], "next_cursor": None},
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/environment-variables/OPENAI_API_KEY":
            return httpx.Response(204)
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_sec",
                    "name": "sec-sb",
                    "status": "active",
                    "volumes": body.get("volumes", []),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        return None

    client = _make_async_client(broker_url, handler=handler)
    try:
        # Workspace CRUD (async)
        await Secret.aset("OPENAI_API_KEY", "sk-live-secret", client=client)
        assert seen_http[-1][2] == {
            "name": "OPENAI_API_KEY",
            "type": "secret",
            "value": "sk-live-secret",
        }
        listed = await Secret.alist(client=client)
        assert [item["name"] for item in listed] == ["OPENAI_API_KEY"]
        assert "type=secret" in seen_http[-1][1]
        await Secret.adelete("OPENAI_API_KEY", client=client)

        # Create wiring: secrets list + Secret value in env + explicit env override + Volume mount
        sb = await client.sandboxes.create(
            secrets=[s_named, "EXTRA_SECRET", s_dict],
            env={"OVERRIDE_ME": Secret.from_name("OVERRIDE_REF"), "TOP_SECRET": "explicit-wins"},
            volumes={"/data": Volume.from_name("my-data")},
            probe_exec=False,
        )
        create_body = [b for m, u, b in seen_http if m == "POST" and u.endswith("/v3/sandboxes")][-1]
        assert create_body["env"] == {
            "OPENAI_API_KEY": {"ref": "OPENAI_API_KEY"},
            "EXTRA_SECRET": {"ref": "EXTRA_SECRET"},
            "TOP_SECRET": "explicit-wins",
            "OVERRIDE_ME": {"ref": "OVERRIDE_REF"},
        }
        assert create_body["volumes"] == [{"name": "my-data", "path": "/data"}]

        # Exec wiring: named secrets -> secret_names (field 8), inline -> env
        res = await sb.exec(
            ["echo"],
            secrets=[Secret.from_name("RUNTIME_SEC"), "STR_SEC", Secret.from_dict({"INLINE_K": "v1"})],
            env={"PLAIN": "p1"},
        )
        parsed = json.loads(res.stdout)
        assert parsed["secret_names"] == ["RUNTIME_SEC", "STR_SEC"]
        assert parsed["env"] == {"INLINE_K": "v1", "PLAIN": "p1"}
    finally:
        await client.aclose_sandbox_streams()

    # Sync workspace Secret CRUD
    sync_backend = _make_async_client(broker_url, handler=handler)
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        Secret.set("OPENAI_API_KEY", "sk-sync", client=sync_client)
        assert len(Secret.list(client=sync_client)) == 1
        Secret.delete("OPENAI_API_KEY", client=sync_client)
    finally:
        sync_client.close_sandbox_streams()


async def test_volume_validation_crud_and_unimplemented_mapping(
    ergonomics_broker: tuple[str, _ErgonomicsServicer, Path],
) -> None:
    broker_url, _, _ = ergonomics_broker

    # Lazy handle + validation (zero network I/O)
    vol = Volume.from_name("my-data_1.0")
    assert vol.name == "my-data_1.0"
    assert vol.mount("/data/") == {"name": "my-data_1.0", "path": "/data"}
    with pytest.raises(ValueError, match="invalid volume name"):
        Volume.from_name("BAD_UPPER")
    with pytest.raises(ValueError, match="cannot be '/'"):
        vol.mount("/")
    with pytest.raises(ValueError, match="absolute POSIX"):
        vol.mount("relative/path")

    mode = "ok"
    exists = False

    def handler(request: httpx.Request) -> httpx.Response | None:
        nonlocal exists
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else {}
        if mode == "501":
            return httpx.Response(501, json={"error": {"code": "UNIMPLEMENTED", "message": "not enabled"}})
        if request.method == "GET" and path == "/v3/sandboxes/volumes/my-vol":
            if not exists:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "missing"}})
            return httpx.Response(
                200,
                json={"id": "vol_1", "name": "my-vol", "size_bytes": 1024, "created_at": "2026-12-09T00:00:00Z"},
            )
        if request.method == "POST" and path == "/v3/sandboxes/volumes":
            exists = True
            return httpx.Response(
                201,
                json={"id": "vol_1", "name": body["name"], "size_bytes": 0, "created_at": "2026-12-09T00:00:00Z"},
            )
        if request.method == "GET" and path == "/v3/sandboxes/volumes":
            return httpx.Response(
                200,
                json={"data": [{"id": "vol_1", "name": "my-vol", "size_bytes": 1024}], "next_cursor": None},
            )
        if request.method == "POST" and path == "/v3/sandboxes/volumes/my-vol/fork":
            return httpx.Response(201, json={"id": "vol_2", "name": body["name"], "size_bytes": 1024})
        if request.method == "GET" and path == "/v3/sandboxes/volumes/my-vol/files":
            return httpx.Response(
                200,
                json={"data": [{"path": "/a.txt", "name": "a.txt", "size": 12, "is_dir": False}]},
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/volumes/my-vol":
            exists = False
            return httpx.Response(204)
        return None

    client = _make_async_client(broker_url, handler=handler)
    try:
        v = await Volume.aensure("my-vol", client=client)
        assert v.id == "vol_1" and v.name == "my-vol"
        assert [x.name for x in await Volume.alist(client=client)] == ["my-vol"]
        forked = await v.afork("my-vol-copy")
        assert forked.name == "my-vol-copy"
        files = await v.alist_files("/")
        assert files == [VolumeFileEntry(path="/a.txt", name="a.txt", size=12, is_dir=False)]
        await v.adelete()

        # 501 / unimplemented maps cleanly to SandboxStreamError("unimplemented", ...)
        mode = "501"
        with pytest.raises(SandboxStreamError) as exc_info:
            await Volume.acreate("my-vol", client=client)
        assert exc_info.value.code == "unimplemented"
    finally:
        await client.aclose_sandbox_streams()

    # Sync Volume lifecycle
    mode = "ok"
    exists = False
    sync_backend = _make_async_client(broker_url, handler=handler)
    sync_client = Hedra(api_key="test-key", sandbox_async_client=sync_backend)
    try:
        vs = Volume.ensure("my-vol", client=sync_client)
        assert vs.name == "my-vol"
        assert [x.name for x in Volume.list(client=sync_client)] == ["my-vol"]
        assert vs.fork("sync-fork").name == "sync-fork"
        assert len(vs.list_files("/")) == 1
        vs.delete()
    finally:
        sync_client.close_sandbox_streams()


# ------------------------------------------------------------------ 4. fs.rename, logs, SyncTTYSession, ProcessStream.read_text/lines


async def test_fs_rename_logs_and_process_stream_text_lines_async(
    ergonomics_broker: tuple[str, _ErgonomicsServicer, Path],
) -> None:
    broker_url, servicer, root = ergonomics_broker
    (root / "old.txt").write_text("rename-me", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_g",
                    "name": "g",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        return None

    client = _make_async_client(broker_url, handler=handler)
    try:
        sb = await client.sandboxes.create(probe_exec=False)

        # 1. fs.rename
        info = await sb.fs.rename("/old.txt", "/nested/new.txt")
        assert info is not None
        assert info.path == "/nested/new.txt"
        assert (root / "nested" / "new.txt").read_text(encoding="utf-8") == "rename-me"
        assert not (root / "old.txt").exists()

        # 2. stream.logs() with auth retry + LogChunk metadata
        servicer.reject_first_logs_auth = True
        since_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        chunks = [c async for c in sb.stream.logs(follow=True, since=since_dt)]
        assert len(chunks) == 2
        assert isinstance(chunks[0], LogChunk)
        assert chunks[0].stream == "stdout"
        assert chunks[1].stream == "stderr" and chunks[1].eof is True
        assert chunks[0].session_id == "sess-1"
        assert servicer.seen_logs_reqs[-1].follow is True

        # 3. sb.logs() incremental UTF-8 decoding across split emoji bytes (no \ufffd!)
        text_parts = [p async for p in sb.logs()]
        assert "".join(text_parts) == "boot 🚀 ready\n"
        assert "\ufffd" not in "".join(text_parts)

        raw_parts = [p async for p in sb.logs(raw=True)]
        assert b"".join(p for p in raw_parts if isinstance(p, bytes)) == b"boot \xf0\x9f\x9a\x80 ready\n"

        # 4. AsyncProcessStream.read_text() and .lines() with split multi-byte UTF-8 + CRLF + trailing line
        async with await sb.spawn(["split-utf8-lines"]) as proc1:
            assert await proc1.stdout.read_text() == "line1 🚀\r\nline2\npartial-eof"
            assert await proc1.wait() == 0

        async with await sb.spawn(["split-utf8-lines"]) as proc2:
            got_lines = [line async for line in proc2.stdout.lines()]
            assert got_lines == ["line1 🚀", "line2", "partial-eof"]
            assert await proc2.wait() == 0

        async with await sb.spawn(["split-utf8-lines"]) as proc3:
            got_keep = [line async for line in proc3.stdout.lines(keepends=True)]
            assert got_keep == ["line1 🚀\r\n", "line2\n", "partial-eof"]
    finally:
        await client.aclose_sandbox_streams()


def test_sync_fs_rename_logs_exec_tty_and_process_stream_lines(tmp_path: Path) -> None:
    root = tmp_path / "sync_erg_root"
    root.mkdir()
    (root / "src.txt").write_text("sync-rename", encoding="utf-8")

    server_loop = asyncio.new_event_loop()
    servicer = _ErgonomicsServicer(root)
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
            ev = asyncio.Event()
            stop_evt_holder.append(ev)
            ready.set()
            await ev.wait()
            await srv.stop(grace=0.5)

        server_loop.run_until_complete(_serve())
        server_loop.close()

    srv_thread = threading.Thread(target=_run_server, daemon=True)
    srv_thread.start()
    assert ready.wait(timeout=15.0)
    broker_url = broker_url_holder[0]

    def handler(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_sync_erg",
                    "name": "sync-erg",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        return None

    async_backend = _make_async_client(broker_url, handler=handler)
    client = Hedra(api_key="test-key", sandbox_async_client=async_backend)
    try:
        sb = client.sandboxes.create(probe_exec=False)

        # 1. Sync fs.rename
        info = sb.fs.rename("/src.txt", "/dst.txt")
        assert info is not None and info.path == "/dst.txt"
        assert (root / "dst.txt").read_text(encoding="utf-8") == "sync-rename"

        # 2. Sync sb.logs()
        text_logs = "".join(str(p) for p in sb.logs())
        assert text_logs == "boot 🚀 ready\n"
        raw_logs = b"".join(p for p in sb.logs(raw=True) if isinstance(p, bytes))
        assert raw_logs == b"boot \xf0\x9f\x9a\x80 ready\n"

        # 3. Sync ProcessStream.read_text() & .lines()
        with sb.spawn(["split-utf8-lines"]) as proc:
            assert proc.stdout.read_text() == "line1 🚀\r\nline2\npartial-eof"
            assert proc.wait() == 0

        with sb.spawn(["split-utf8-lines"]) as proc2:
            assert list(proc2.stdout.lines()) == ["line1 🚀", "line2", "partial-eof"]

        # 4. SyncSandbox.exec_tty() + SyncTTYSession
        with sb.exec_tty(["sh"], rows=30, cols=100) as tty:
            assert isinstance(tty, SyncTTYSession)
            tty.resize(40, 120)
            tty.write("hello-tty")
            tty.send_eof()
            out = b"".join(tty.read())
            assert out == b"tty:hello-tty"
            assert tty.wait() == 0
            assert tty.exit_code == 0
        assert (40, 120) in servicer.seen_resizes
    finally:
        client.close_sandbox_streams()
        server_loop.call_soon_threadsafe(stop_evt_holder[0].set)
        srv_thread.join(timeout=15.0)
