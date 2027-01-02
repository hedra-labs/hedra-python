"""Stage B tests: native ``Fs*`` RPCs, ``open()``, ``spawn()``, tunnels, labels, snapshots, and dynamic egress."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat as stat_mod
import threading
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

import hedra
import hedra.client
from hedra import (
    AsyncHedra,
    AsyncProcess,
    AsyncSandbox,
    AsyncSandboxFile,
    AsyncSandboxFilesystem,
    FileInfo,
    FileWatchEvent,
    Hedra,
    Image,
    SyncProcess,
    SyncSandbox,
    SyncSandboxFile,
    SyncSandboxFilesystem,
)
from hedra.client import (
    AsyncProcess as ClientAsyncProcess,
)
from hedra.client import (
    AsyncSandboxFile as ClientAsyncSandboxFile,
)
from hedra.client import (
    AsyncSandboxFilesystem as ClientAsyncSandboxFilesystem,
)
from hedra.client import (
    FileInfo as ClientFileInfo,
)
from hedra.client import (
    FileWatchEvent as ClientFileWatchEvent,
)
from hedra.client import (
    SandboxConnectToken as ClientSandboxConnectToken,
)
from hedra.client import (
    SandboxSnapshot as ClientSandboxSnapshot,
)
from hedra.client import (
    SandboxTunnel as ClientSandboxTunnel,
)
from hedra.client import (
    SyncProcess as ClientSyncProcess,
)
from hedra.client import (
    SyncSandboxFile as ClientSyncSandboxFile,
)
from hedra.client import (
    SyncSandboxFilesystem as ClientSyncSandboxFilesystem,
)
from hedra.sandbox_stream import (
    AsyncProcess as StreamAsyncProcess,
)
from hedra.sandbox_stream import (
    AsyncSandboxFile as StreamAsyncSandboxFile,
)
from hedra.sandbox_stream import (
    AsyncSandboxFilesystem as StreamAsyncSandboxFilesystem,
)
from hedra.sandbox_stream import (
    FileInfo as StreamFileInfo,
)
from hedra.sandbox_stream import (
    FileWatchEvent as StreamFileWatchEvent,
)
from hedra.sandbox_stream import (
    SandboxConnectToken,
    SandboxSnapshot,
    SandboxStreamError,
    SandboxTunnel,
)
from hedra.sandbox_stream import (
    SandboxConnectToken as StreamSandboxConnectToken,
)
from hedra.sandbox_stream import (
    SandboxSnapshot as StreamSandboxSnapshot,
)
from hedra.sandbox_stream import (
    SandboxTunnel as StreamSandboxTunnel,
)
from hedra.sandbox_stream import (
    SyncProcess as StreamSyncProcess,
)
from hedra.sandbox_stream import (
    SyncSandboxFile as StreamSyncSandboxFile,
)
from hedra.sandbox_stream import (
    SyncSandboxFilesystem as StreamSyncSandboxFilesystem,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import _ERROR_DOMAIN


def _abort_with_reason(grpc_code: grpc.StatusCode, reason: str, message: str) -> grpc.Status:
    info = status_pb2.ErrorInfo(reason=reason, domain=_ERROR_DOMAIN)
    detail = status_pb2.AnyMessage(
        type_url="type.googleapis.com/google.rpc.ErrorInfo",
        value=info.SerializeToString(),
    )
    st = status_pb2.Status(code=grpc_code.value[0], message=message, details=[detail])

    class _Status(grpc.Status):  # type: ignore[misc]
        code = grpc_code
        details = message
        trailing_metadata = (("grpc-status-details-bin", st.SerializeToString()),)

    return _Status()


def _ts_from_epoch(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


class _StageBServicer(session_pb2_grpc.SessionServiceServicer):
    """Real in-process ``SessionService`` servicer implementing ``Exec`` and all 7 ``Fs*`` RPCs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.watch_events: list[tuple[int, list[str]]] = []
        self.seen_watch_requests: list[Any] = []
        self.exec_cancelled = asyncio.Event()
        self.reject_first_fs_auth = False
        self._fs_calls = 0
        self.seen_exec_calls: list[tuple[list[str], dict[str, str]]] = []

    def _resolve(self, remote_path: str) -> Path:
        rel = remote_path.lstrip("/")
        return self.root / rel

    def _info_for(self, remote_path: str, p: Path) -> Any:
        st = os.lstat(p)
        mode = st.st_mode
        symlink_target = ""
        if stat_mod.S_ISLNK(mode):
            ftype = session_pb2.FS_FILE_TYPE_SYMLINK
            symlink_target = os.readlink(p)
        elif stat_mod.S_ISDIR(mode):
            ftype = session_pb2.FS_FILE_TYPE_DIRECTORY
        elif stat_mod.S_ISREG(mode):
            ftype = session_pb2.FS_FILE_TYPE_FILE
        else:
            ftype = session_pb2.FS_FILE_TYPE_OTHER
        name = remote_path.rstrip("/").rsplit("/", 1)[-1] or "/"
        return session_pb2.FsFileInfo(
            path=remote_path,
            name=name,
            type=ftype,
            size=st.st_size,
            mode=mode & 0o7777,
            modified_time=_ts_from_epoch(st.st_mtime),
            symlink_target=symlink_target,
        )

    async def _maybe_reject_auth(self, context: Any) -> None:
        self._fs_calls += 1
        if self.reject_first_fs_auth and self._fs_calls == 1:
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale jwt")

    async def FsStat(self, request: Any, context: Any) -> Any:
        await self._maybe_reject_auth(context)
        p = self._resolve(request.path)
        if not p.exists() and not p.is_symlink():
            await context.abort_with_status(
                _abort_with_reason(grpc.StatusCode.NOT_FOUND, "not_found", f"no such path: {request.path}")
            )
        return session_pb2.FsStatResponse(info=self._info_for(request.path, p))

    async def FsList(self, request: Any, context: Any) -> AsyncIterator[Any]:
        await self._maybe_reject_auth(context)
        p = self._resolve(request.path)
        if not p.is_dir():
            await context.abort_with_status(
                _abort_with_reason(grpc.StatusCode.NOT_FOUND, "not_found", f"not a directory: {request.path}")
            )
        entries: list[Any] = []
        base_remote = request.path.rstrip("/") or ""
        if request.recursive:
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames.sort()
                filenames.sort()
                rel_dir = Path(dirpath).relative_to(p)
                for name in [*dirnames, *filenames]:
                    full = Path(dirpath) / name
                    rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
                    entries.append(self._info_for(f"{base_remote}/{rel}", full))
        else:
            for name in sorted(os.listdir(p)):
                entries.append(self._info_for(f"{base_remote}/{name}", p / name))

        if request.max_entries > 0:
            entries = entries[: request.max_entries]
        for idx in range(0, len(entries), 2):
            yield session_pb2.FsListChunk(entries=entries[idx : idx + 2])

    async def FsRead(self, request: Any, context: Any) -> AsyncIterator[Any]:
        await self._maybe_reject_auth(context)
        p = self._resolve(request.path)
        if not p.is_file():
            await context.abort_with_status(
                _abort_with_reason(grpc.StatusCode.NOT_FOUND, "not_found", f"no such file: {request.path}")
            )
        raw = p.read_bytes()
        total = len(raw)
        start = int(request.offset)
        end = total if int(request.length) == 0 else min(total, start + int(request.length))
        view = raw[start:end]
        pos = start
        for idx in range(0, len(view), 4096):
            chunk = view[idx : idx + 4096]
            yield session_pb2.FsReadChunk(data=chunk, offset=pos, total_size=total)
            pos += len(chunk)

    async def FsWrite(self, request_iterator: Any, context: Any) -> Any:
        await self._maybe_reject_auth(context)
        first = await request_iterator.__anext__()
        assert first.WhichOneof("frame") == "header"
        hdr = first.header
        p = self._resolve(hdr.path)
        if hdr.create_parents:
            p.parent.mkdir(parents=True, exist_ok=True)
        buf = bytearray()
        async for chunk in request_iterator:
            if chunk.WhichOneof("frame") == "data":
                buf.extend(chunk.data)
        mode = "ab" if hdr.append else "wb"
        with open(p, mode) as fh:
            fh.write(buf)
        if hdr.mode:
            os.chmod(p, int(hdr.mode))
        return session_pb2.FsWriteResponse(
            bytes_written=len(buf),
            info=self._info_for(hdr.path, p),
        )

    async def FsMkdir(self, request: Any, context: Any) -> Any:
        await self._maybe_reject_auth(context)
        p = self._resolve(request.path)
        p.mkdir(parents=bool(request.create_parents), exist_ok=bool(request.create_parents))
        if request.mode:
            os.chmod(p, int(request.mode))
        return session_pb2.FsMkdirResponse(info=self._info_for(request.path, p))

    async def FsRemove(self, request: Any, context: Any) -> Any:
        await self._maybe_reject_auth(context)
        p = self._resolve(request.path)
        if not p.exists() and not p.is_symlink():
            await context.abort_with_status(
                _abort_with_reason(grpc.StatusCode.NOT_FOUND, "not_found", f"missing: {request.path}")
            )
        if p.is_dir() and not p.is_symlink():
            if request.recursive:
                shutil.rmtree(p)
            else:
                p.rmdir()
        else:
            p.unlink()
        return session_pb2.FsRemoveResponse()

    async def FsWatch(self, request: Any, context: Any) -> AsyncIterator[Any]:
        await self._maybe_reject_auth(context)
        self.seen_watch_requests.append(request)
        allowed = set(int(x) for x in request.filter)
        now = datetime.now(timezone.utc).timestamp()
        for ev_type, paths in self.watch_events:
            if allowed and ev_type not in allowed:
                continue
            yield session_pb2.FsWatchEvent(
                type=ev_type,
                paths=paths,
                at=_ts_from_epoch(now),
            )
            await asyncio.sleep(0.005)

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
        req_env = dict(first.start.env)
        self.seen_exec_calls.append((argv, req_env))
        if argv == ["sleep", "60"]:
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"running\n")
            )
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.exec_cancelled.set()
                raise
            return

        sub_env = dict(os.environ)
        sub_env.update(req_env)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sub_env,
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
                chunk = await stream.read(4096)
                if not chunk:
                    return
                await out_q.put(session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=kind, chunk=chunk)))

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
        except asyncio.CancelledError:
            self.exec_cancelled.set()
            raise
        finally:
            for t in (stdin_task, out_task, err_task, wait_task):
                if not t.done():
                    t.cancel()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            await asyncio.gather(stdin_task, out_task, err_task, wait_task, return_exceptions=True)


@pytest.fixture
async def stage_b_broker(tmp_path: Path) -> AsyncIterator[tuple[str, _StageBServicer, Path]]:
    fs_root = tmp_path / "sandbox_fs"
    fs_root.mkdir()
    servicer = _StageBServicer(fs_root)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", servicer, fs_root
    finally:
        await server.stop(grace=0.5)


def _make_async_client(broker_url: str, *, extra_handler: Any = None) -> AsyncHedra:
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    session_mints = 0

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal session_mints
        if extra_handler is not None:
            resp = extra_handler(request)
            if resp is not None:
                return resp
        if request.method == "POST" and request.url.path.endswith("/session"):
            session_mints += 1
            return httpx.Response(
                200,
                json={
                    "token": f"stage-b-jwt-{session_mints}",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": expires,
                    "replica": 0,
                },
            )
        if request.method == "POST" and request.url.path.endswith("/stop"):
            return httpx.Response(200, json={"id": "sandbox_b", "name": "b", "status": "stopping"})
        raise AssertionError(f"Unexpected HTTP request: {request.method} {request.url}")

    return AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(http_handler)),
    )


# ------------------------------------------------------------------ 0. Exports


def test_stage_b_exports() -> None:
    assert AsyncProcess is ClientAsyncProcess is StreamAsyncProcess
    assert AsyncSandboxFile is ClientAsyncSandboxFile is StreamAsyncSandboxFile
    assert AsyncSandboxFilesystem is ClientAsyncSandboxFilesystem is StreamAsyncSandboxFilesystem
    assert FileInfo is ClientFileInfo is StreamFileInfo
    assert FileWatchEvent is ClientFileWatchEvent is StreamFileWatchEvent
    assert SandboxConnectToken is ClientSandboxConnectToken is StreamSandboxConnectToken
    assert SandboxSnapshot is ClientSandboxSnapshot is StreamSandboxSnapshot
    assert SandboxTunnel is ClientSandboxTunnel is StreamSandboxTunnel
    assert SyncProcess is ClientSyncProcess is StreamSyncProcess
    assert SyncSandboxFile is ClientSyncSandboxFile is StreamSyncSandboxFile
    assert SyncSandboxFilesystem is ClientSyncSandboxFilesystem is StreamSyncSandboxFilesystem
    assert "Sandbox" in hedra.__all__
    assert "Sandbox" in hedra.client.__all__
    assert hedra.Sandbox is SyncSandbox
    for colliding in ("SandboxEvent", "SandboxConnectToken", "SandboxSnapshot", "SandboxTunnel"):
        assert colliding not in hedra._HAND_SANDBOX_EXPORTS


# ------------------------------------------------------------------ 1. Native Fs* RPCs & sb.open()


async def test_native_fs_rpcs_and_open(
    stage_b_broker: tuple[str, _StageBServicer, Path],
) -> None:
    broker_url, servicer, fs_root = stage_b_broker
    servicer.reject_first_fs_auth = True
    client = _make_async_client(broker_url)
    sb = AsyncSandbox(client, {"id": "sandbox_b", "name": "b", "status": "active"})

    try:
        # mkdir + transparent auth retry on first call
        dir_info = await sb.fs.mkdir("/workspace/sub", create_parents=True, mode=0o755)
        assert dir_info.is_dir is True
        assert dir_info.path == "/workspace/sub"
        assert dir_info.name == "sub"

        # write_bytes (> 256 KiB multi-chunk!) + read_bytes (full + slice)
        big_payload = b"0123456789abcdef" * 20_000  # 320 KiB
        w_info = await sb.fs.write_bytes("/workspace/sub/big.bin", big_payload, atomic=True)
        assert w_info.is_file is True
        assert w_info.size == len(big_payload)
        assert await sb.fs.read_bytes("/workspace/sub/big.bin") == big_payload
        assert await sb.fs.read_bytes("/workspace/sub/big.bin", offset=10, length=6) == b"abcdef"

        # write_text + append + read_text
        await sb.fs.write_text("/workspace/notes.txt", "line1\n")
        await sb.fs.write_text("/workspace/notes.txt", "line2\n", append=True)
        assert await sb.fs.read_text("/workspace/notes.txt") == "line1\nline2\n"

        # stat on symlink + missing path error
        os.symlink("/workspace/notes.txt", fs_root / "workspace" / "link.txt")
        link_info = await sb.fs.stat("/workspace/link.txt")
        assert link_info.is_symlink is True
        assert link_info.symlink_target == "/workspace/notes.txt"
        assert link_info.modified_time is not None

        with pytest.raises(SandboxStreamError) as exc_info:
            await sb.fs.stat("/workspace/does-not-exist")
        assert exc_info.value.code == "not_found"

        # list_files non-recursive, recursive, max_entries
        top = await sb.fs.list_files("/workspace")
        assert {e.name for e in top} == {"link.txt", "notes.txt", "sub"}
        rec = await sb.fs.list_files("/workspace", recursive=True)
        assert any(e.path == "/workspace/sub/big.bin" for e in rec)
        capped = await sb.fs.list_files("/workspace", max_entries=2)
        assert len(capped) == 2

        # watch with filter
        servicer.watch_events = [
            (session_pb2.FS_WATCH_EVENT_TYPE_CREATE, ["/workspace/a.txt"]),
            (session_pb2.FS_WATCH_EVENT_TYPE_DELETE, ["/workspace/b.txt"]),
            (session_pb2.FS_WATCH_EVENT_TYPE_MODIFY, ["/workspace/a.txt"]),
        ]
        events: list[FileWatchEvent] = []
        async for ev in sb.fs.watch("/workspace", recursive=True, filter=["create", "modify"], timeout_seconds=5):
            events.append(ev)
        assert [(e.event_type, e.paths) for e in events] == [
            ("create", ("/workspace/a.txt",)),
            ("modify", ("/workspace/a.txt",)),
        ]
        assert events[0].at is not None

        # sb.open() text write, append, incremental read, and binary modes
        async with await sb.open("/workspace/opened.txt", "w") as f:
            assert isinstance(f, AsyncSandboxFile)
            n = await f.write("hello ")
            assert n == 6
            await f.flush()
            await f.write("world")

        async with sb.open("/workspace/opened.txt", "a") as f:
            await f.write("!")

        async with await sb.open("/workspace/opened.txt", "r") as f:
            assert await f.read(5) == "hello"
            assert await f.read() == " world!"

        async with sb.open("/workspace/opened.bin", "wb") as fb:
            await fb.write(b"\x01\x02\x03\x04")
        async with sb.open("/workspace/opened.bin", "rb") as fb:
            assert await fb.read(2) == b"\x01\x02"
            assert await fb.read() == b"\x03\x04"

        # remove recursive
        await sb.fs.remove("/workspace/sub", recursive=True)
        with pytest.raises(SandboxStreamError) as rm_err:
            await sb.fs.stat("/workspace/sub")
        assert rm_err.value.code == "not_found"
    finally:
        await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ 2. Detached spawn() -> AsyncProcess


async def test_spawn_async_process_live_io_and_kill(
    stage_b_broker: tuple[str, _StageBServicer, Path],
) -> None:
    broker_url, servicer, _ = stage_b_broker
    client = _make_async_client(broker_url)
    sb = AsyncSandbox(client, {"id": "sandbox_b", "name": "b", "status": "active"})

    try:
        # 1. Interactive stdin + live stdout/stderr + wait()
        script = "import sys; data = sys.stdin.read(); sys.stdout.write('OUT:' + data); sys.stderr.write('ERR:ok'); sys.exit(3)"
        async with await sb.spawn(["python3", "-c", script]) as proc:
            assert isinstance(proc, AsyncProcess)
            await proc.write_stdin(b"ping-")
            await proc.write_stdin(b"pong")
            await proc.close_stdin()
            out_bytes, err_bytes = await asyncio.gather(proc.stdout.read(), proc.stderr.read())
            rc = await proc.wait(timeout=30.0)
            assert rc == 3
            assert proc.poll() == 3
            assert proc.returncode == 3
            assert out_bytes == b"OUT:ping-pong"
            assert err_bytes == b"ERR:ok"

        # 2. Live streaming chunk + kill() cancels server stream cleanly
        async with sb.spawn(["sleep", "60"]) as sleeper:
            first_chunk = await asyncio.wait_for(sleeper.stdout.__anext__(), timeout=30.0)
            assert first_chunk == b"running\n"
            assert sleeper.poll() is None
            await sleeper.kill()
            assert sleeper.returncode == -9
        await asyncio.wait_for(servicer.exec_cancelled.wait(), timeout=30.0)
    finally:
        await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ 3. Tunnels, labels, idle timeout, snapshots, egress


async def test_tunnels_labels_idle_timeout_snapshots_and_egress(
    stage_b_broker: tuple[str, _StageBServicer, Path],
) -> None:
    broker_url, _, _ = stage_b_broker
    seen: list[tuple[str, str, Any]] = []
    tunnel_list_mode = "data"
    snap_polls = 0

    def handler(request: httpx.Request) -> httpx.Response | None:
        nonlocal snap_polls
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
        seen.append((request.method, str(request.url), body))
        path = request.url.path

        # Create sandbox with labels
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_b",
                    "name": "b",
                    "status": "active",
                    "labels": body.get("labels", {}),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        # List sandboxes with repeatable ?label=k=v
        if request.method == "GET" and path == "/v3/sandboxes":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "sandbox_b", "name": "b", "status": "active", "labels": {"env": "prod", "team": "ml"}}
                    ],
                    "next_cursor": None,
                },
            )
        # PATCH /sandboxes/sandbox_b (ttl_ends_at & stop_after_inactive_seconds)
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_b":
            return httpx.Response(
                200,
                json={
                    "id": "sandbox_b",
                    "name": "b",
                    "status": "active",
                    "labels": {"env": "prod", "team": "ml"},
                    **body,
                },
            )
        # PATCH /sandboxes/sandbox_b/egress
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_b/egress":
            return httpx.Response(
                200,
                json={"id": "sandbox_b", "name": "b", "status": "active", "egress": body["egress"]},
            )
        # Tunnels
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_b/tunnels":
            return httpx.Response(
                201,
                json={
                    "id": "tun_1",
                    "port": body["port"],
                    "protocol": body["protocol"],
                    "auth_mode": body["auth_mode"],
                    "url": f"https://tun-{body['port']}.hedra.run",
                    "tls_socket": "tun.hedra.run:443",
                    "inbound_cidr_allowlist": body.get("inbound_cidr_allowlist", []),
                    "created_at": "2026-12-09T04:00:00Z",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_b/tunnels":
            item = {
                "id": "tun_1",
                "port": 8080,
                "protocol": "encrypted",
                "auth_mode": "token",
                "url": "https://tun-8080.hedra.run",
            }
            if tunnel_list_mode == "data":
                return httpx.Response(200, json={"data": [item]})
            return httpx.Response(200, json={"8080": item})
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_b/tunnels/connect-token":
            return httpx.Response(
                200,
                json={
                    "url": "https://tun-8080.hedra.run",
                    "token": "secret-connect-tok",
                    "expires_at": "2026-12-09T05:00:00Z",
                    "port": body.get("port", 8080),
                },
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/sandbox_b/tunnels/8080":
            return httpx.Response(204)
        # Snapshots
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_b/snapshots":
            return httpx.Response(
                202,
                json={"id": "snap_1", "status": "pending", "created_at": "2026-12-09T04:00:00Z"},
            )
        if request.method == "GET" and path == "/v3/sandboxes/snapshots/snap_1":
            snap_polls += 1
            if snap_polls == 1:
                return httpx.Response(200, json={"id": "snap_1", "status": "creating"})
            return httpx.Response(
                200,
                json={
                    "id": "snap_1",
                    "status": "ready",
                    "image": "registry.hedra.internal/ws/snap@sha256:cafe",
                    "size_bytes": 1048576,
                    "created_at": "2026-12-09T04:00:00Z",
                    "completed_at": "2026-12-09T04:00:05Z",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/snapshots":
            cur = request.url.params.get("cursor")
            if cur is None:
                return httpx.Response(
                    200,
                    json={
                        "data": [{"id": "snap_1", "status": "ready", "image": "reg/a@sha256:1"}],
                        "next_cursor": "p2",
                    },
                )
            return httpx.Response(
                200,
                json={"data": [{"id": "snap_2", "status": "ready", "image": "reg/b@sha256:2"}], "next_cursor": None},
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/snapshots/snap_1":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "gone"}})
        return None

    client = _make_async_client(broker_url, extra_handler=handler)
    try:
        sb = await AsyncSandbox.create(
            client,
            image="python:3.12-slim",
            labels={"env": "prod", "team": "ml"},
            probe_exec=False,
        )
        assert sb.labels == {"env": "prod", "team": "ml"}

        # List with label filters
        listed = await AsyncSandbox.list(client, labels={"env": "prod", "team": "ml"})
        assert len(listed) == 1
        list_url = [u for m, u, _ in seen if m == "GET" and "/v3/sandboxes?" in u][0]
        assert "label=env%3Dprod" in list_url
        assert "label=team%3Dml" in list_url

        # set_idle_timeout & update
        await sb.set_idle_timeout(900)
        await sb.set_idle_timeout(None)
        await sb.update(
            ttl_ends_at=datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc),
            stop_after_inactive_seconds=300,
        )
        patches = [b for m, u, b in seen if m == "PATCH" and u.endswith("/v3/sandboxes/sandbox_b")]
        assert patches == [
            {"stop_after_inactive_seconds": 900},
            {"stop_after_inactive_seconds": None},
            {
                "ttl_ends_at": "2026-12-10T00:00:00+00:00",
                "stop_after_inactive_seconds": 300,
            },
        ]

        # Dynamic egress
        await sb.set_egress(block_network=True)
        await sb.set_egress(host_allowlist=["api.github.com"], cidr_allowlist=["203.0.113.0/24"])
        egress_patches = [b for m, u, b in seen if m == "PATCH" and u.endswith("/egress")]
        assert egress_patches == [
            {"egress": {"mode": "none"}},
            {"egress": {"cidrs": ["203.0.113.0/24"], "hosts": ["api.github.com"]}},
        ]
        with pytest.raises(ValueError, match="set_egress requires"):
            await sb.set_egress()

        # Tunnels (default protocol="encrypted", both `{"data": [...]}` and `{port: {...}}` shapes)
        assert not hasattr(sb, "expose_port")
        tun = await sb.open_tunnel(
            8080,
            auth_mode="token",
            inbound_cidr_allowlist=["203.0.113.0/24"],
        )
        assert tun.port == 8080
        assert tun.protocol == "encrypted"
        assert tun.url == "https://tun-8080.hedra.run"
        assert tun.inbound_cidr_allowlist == ("203.0.113.0/24",)
        tunnel_posts = [b for m, u, b in seen if m == "POST" and u.endswith("/tunnels")]
        assert tunnel_posts[-1] == {
            "port": 8080,
            "protocol": "encrypted",
            "auth_mode": "token",
            "inbound_cidr_allowlist": ["203.0.113.0/24"],
        }

        tuns_list = await sb.tunnels()
        assert 8080 in tuns_list and tuns_list[8080].id == "tun_1"
        assert [u for m, u, _ in seen if m == "GET" and "/tunnels" in u][-1].endswith("/tunnels")

        # tunnels(timeout=...) forwards query param and clamps to 50s
        await sb.tunnels(timeout=15)
        assert "timeout=15.0" in [u for m, u, _ in seen if m == "GET" and "/tunnels" in u][-1]
        await sb.tunnels(timeout=120)
        assert "timeout=50.0" in [u for m, u, _ in seen if m == "GET" and "/tunnels" in u][-1]
        await sb.tunnels(timeout=0)
        assert "timeout=0.0" in [u for m, u, _ in seen if m == "GET" and "/tunnels" in u][-1]
        for bad_timeout in (-1.0, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="timeout"):
                await sb.tunnels(timeout=bad_timeout)

        tunnel_list_mode = "map"
        tuns_map = await sb.tunnels()
        assert 8080 in tuns_map and tuns_map[8080].url == "https://tun-8080.hedra.run"

        tok = await sb.create_connect_token(8080, user_metadata={"user": "alice"}, ttl_seconds=300)
        assert tok.token == "secret-connect-tok"
        assert tok.port == 8080
        assert "secret-connect-tok" not in repr(tok)
        tok_posts = [b for m, u, b in seen if m == "POST" and u.endswith("/connect-token")]
        assert tok_posts[-1] == {
            "port": 8080,
            "user_metadata": {"user": "alice"},
            "ttl_seconds": 300,
        }

        await sb.close_tunnel(8080)

        # Non-zero replica forwards `replica` on tunnel calls (including with timeout)
        sb_r2 = AsyncSandbox(client, {"id": "sandbox_b", "name": "sb", "status": "active"}, replica=2)
        await sb_r2.open_tunnel(8080, protocol="h2")
        assert [b for m, u, b in seen if m == "POST" and u.endswith("/tunnels")][-1] == {
            "port": 8080,
            "protocol": "h2",
            "auth_mode": "none",
            "replica": 2,
        }
        await sb_r2.tunnels(timeout=10)
        last_tun_get = [u for m, u, _ in seen if m == "GET" and "/tunnels" in u][-1]
        assert "replica=2" in last_tun_get and "timeout=10.0" in last_tun_get
        await sb_r2.create_connect_token(8080, user_metadata="meta-str")
        assert [b for m, u, b in seen if m == "POST" and u.endswith("/connect-token")][-1] == {
            "port": 8080,
            "user_metadata": "meta-str",
            "replica": 2,
        }
        await sb_r2.close_tunnel(8080)
        assert any(m == "DELETE" and u.endswith("/tunnels/8080?replica=2") for m, u, _ in seen)

        # Snapshots
        snap = await sb.snapshot_filesystem(exclude_paths=["/tmp"], poll_interval=0.01)
        assert snap.id == "snap_1"
        assert snap.status == "ready"
        assert snap.size_bytes == 1048576
        snap_img = snap.to_image()
        assert isinstance(snap_img, Image)
        assert snap_img.needs_build is False
        assert snap_img.base_image == "registry.hedra.internal/ws/snap@sha256:cafe"

        snaps = await AsyncSandbox.list_snapshots(client)
        assert [s.id for s in snaps] == ["snap_1", "snap_2"]
        # delete_snapshot idempotent on 404
        await AsyncSandbox.delete_snapshot(client, "snap_1")
    finally:
        await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ 4. Sync Stage B integration


def test_sync_sandbox_stage_b_end_to_end(tmp_path: Path) -> None:
    fs_root = tmp_path / "sync_fs"
    fs_root.mkdir()
    server_loop = asyncio.new_event_loop()
    servicer = _StageBServicer(fs_root)
    servicer.watch_events = [(session_pb2.FS_WATCH_EVENT_TYPE_CREATE, ["/data/file.txt"])]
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
    assert ready.wait(timeout=5.0)
    broker_url = broker_url_holder[0]

    def handler(request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_sync_b",
                    "name": "sb",
                    "status": "active",
                    "labels": body.get("labels", {}),
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_sync_b":
            return httpx.Response(200, json={"id": "sandbox_sync_b", "name": "sb", "status": "active", **body})
        if request.method == "PATCH" and path == "/v3/sandboxes/sandbox_sync_b/egress":
            return httpx.Response(200, json={"id": "sandbox_sync_b", "name": "sb", "status": "active"})
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_sync_b/tunnels":
            assert body["protocol"] == "encrypted"
            return httpx.Response(
                201,
                json={
                    "id": "t1",
                    "port": body["port"],
                    "protocol": body["protocol"],
                    "auth_mode": "none",
                    "url": "https://t.run",
                },
            )
        if request.method == "GET" and path == "/v3/sandboxes/sandbox_sync_b/tunnels":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "t1", "port": 3000, "protocol": "encrypted", "auth_mode": "none", "url": "https://t.run"}
                    ]
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_sync_b/tunnels/connect-token":
            assert body == {"port": 3000, "user_metadata": {"user": "alice"}, "ttl_seconds": 300}
            return httpx.Response(200, json={"url": "https://t.run", "token": "tok", "port": 3000})
        if request.method == "DELETE" and path == "/v3/sandboxes/sandbox_sync_b/tunnels/3000":
            return httpx.Response(204)
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_sync_b/snapshots":
            return httpx.Response(200, json={"id": "snap_sync", "status": "ready", "image": "reg/sync@sha256:1"})
        if request.method == "GET" and path == "/v3/sandboxes/snapshots":
            return httpx.Response(
                200, json={"data": [{"id": "snap_sync", "status": "ready", "image": "reg/sync@sha256:1"}]}
            )
        if request.method == "DELETE" and path == "/v3/sandboxes/snapshots/snap_sync":
            return httpx.Response(204)
        return None

    async_backend = _make_async_client(broker_url, extra_handler=handler)
    client = Hedra(api_key="test-key", sandbox_async_client=async_backend)

    try:
        with client.create_sandbox(
            image="python:3.12-slim",
            labels={"mode": "sync"},
            probe_exec=False,
        ) as sb:
            assert sb.labels == {"mode": "sync"}
            assert isinstance(sb.fs, SyncSandboxFilesystem)

            # Sync fs + open + watch
            sb.fs.write_text("/data/file.txt", "sync-text")
            assert sb.fs.read_text("/data/file.txt") == "sync-text"
            with sb.open("/data/open.txt", "w") as f:
                assert isinstance(f, SyncSandboxFile)
                f.write("abc")
            with sb.open("/data/open.txt", "r") as f:
                assert f.read() == "abc"
            evs = list(sb.fs.watch("/data"))
            assert len(evs) == 1 and evs[0].event_type == "create"

            # Sync spawn
            with sb.spawn(["cat"]) as proc:
                assert isinstance(proc, SyncProcess)
                proc.write_stdin(b"hello-spawn")
                proc.close_stdin()
                assert proc.stdout.read() == b"hello-spawn"
                assert proc.wait(timeout=5.0) == 0

            # Sync tunnels, idle timeout, egress, snapshots
            assert not hasattr(sb, "expose_port")
            t = sb.open_tunnel(3000)
            assert t.protocol == "encrypted"
            assert t.url == "https://t.run"
            assert 3000 in sb.tunnels()
            assert 3000 in sb.tunnels(timeout=20)
            assert sb.create_connect_token(3000, user_metadata={"user": "alice"}, ttl_seconds=300).token == "tok"
            sb.close_tunnel(3000)
            sb.set_idle_timeout(600)
            sb.set_egress(block_network=True)
            snap = sb.snapshot_filesystem()
            assert snap.to_image().base_image == "reg/sync@sha256:1"
            assert [s.id for s in SyncSandbox.list_snapshots(client)] == ["snap_sync"]
            SyncSandbox.delete_snapshot(client, "snap_sync")
    finally:
        client.close_sandbox_streams()
        server_loop.call_soon_threadsafe(stop_evt_holder[0].set)
        srv_thread.join(timeout=5.0)


# ------------------------------------------------------------------ 5. Hybrid presigned blob transfer


async def test_hybrid_blob_transfer_cp_to_cp_from_and_fallbacks(
    stage_b_broker: tuple[str, _StageBServicer, Path],
    tmp_path: Path,
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    broker_url, servicer, _ = stage_b_broker

    blobs: dict[str, bytes] = {}
    storage_requests: list[tuple[str, str, dict[str, str]]] = []

    class _BlobStoreHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            storage_requests.append(("PUT", self.path, hdrs))
            blobs[self.path] = body
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            storage_requests.append(("GET", self.path, hdrs))
            data = blobs.get(self.path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    store_srv = ThreadingHTTPServer(("127.0.0.1", 0), _BlobStoreHandler)
    store_port = store_srv.server_address[1]
    store_base = f"http://127.0.0.1:{store_port}"
    store_thread = threading.Thread(target=store_srv.serve_forever, daemon=True)
    store_thread.start()

    transfer_mode = "ok"  # "ok" | "404" | "409" | "no_network"
    transfer_calls: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    dl_counter = 0

    def handler(request: httpx.Request) -> httpx.Response | None:
        nonlocal dl_counter
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content.decode()) if request.content else {}
        if request.method == "POST" and path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sandbox_blob",
                    "name": "blob-sb",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.method == "POST" and path == "/v3/sandboxes/sandbox_blob/transfers":
            transfer_calls.append(body)
            if transfer_mode == "404":
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "gated off"}})
            if transfer_mode == "409":
                return httpx.Response(409, json={"error": {"code": "CONFLICT", "message": "disabled"}})
            if transfer_mode == "no_network":
                # Point at an unreachable localhost port so in-sandbox pull/push fails
                bad_url = "http://127.0.0.1:1/unreachable"
                if body["direction"] == "upload":
                    key = f"/blobs/{body['sha256']}"
                    return httpx.Response(
                        200,
                        json={
                            "reused": False,
                            "upload_url": f"{store_base}{key}",
                            "upload_headers": {"X-Custom-Upload": "yes"},
                            "download_url": bad_url,
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "upload_url": bad_url,
                        "download_url": bad_url,
                    },
                )

            if body["direction"] == "upload":
                sha = body["sha256"]
                key = f"/blobs/{sha}"
                reused = sha in seen_shas
                seen_shas.add(sha)
                return httpx.Response(
                    200,
                    json={
                        "reused": reused,
                        "upload_url": None if reused else f"{store_base}{key}",
                        "upload_headers": {"X-Custom-Upload": "signed-tok"},
                        "download_url": f"{store_base}{key}",
                    },
                )
            dl_counter += 1
            key = f"/downloads/{dl_counter}"
            return httpx.Response(
                200,
                json={
                    "upload_url": f"{store_base}{key}",
                    "upload_headers": {"X-Custom-Push": "push-tok"},
                    "download_url": f"{store_base}{key}",
                    "download_headers": {"X-Custom-Download": "dl-tok"},
                },
            )
        return None

    client = _make_async_client(broker_url, extra_handler=handler)
    try:
        sb = await AsyncSandbox.create(client, image="python:3.12-slim", probe_exec=False)
        remote_dir = tmp_path / "remote_blob"
        remote_dir.mkdir()

        # 1. Below blob_threshold_bytes -> skips /transfers completely, uses gRPC streaming
        tiny = tmp_path / "tiny.txt"
        tiny.write_bytes(b"small")
        await sb.cp_to(tiny, str(remote_dir), use_blob_transfer=True, blob_threshold_bytes=1024)
        assert (remote_dir / "tiny.txt").read_bytes() == b"small"
        assert len(transfer_calls) == 0

        # 2. First large upload -> PUTs to presigned storage (NO API key!) + extracts via env URL
        big_payload = b"hedra-blob-transfer-data\n" * 400  # ~10 KiB
        big = tmp_path / "big.bin"
        big.write_bytes(big_payload)
        await sb.cp_to(
            big,
            str(remote_dir / "renamed.bin"),
            use_blob_transfer=True,
            blob_threshold_bytes=1024,
        )
        assert (remote_dir / "renamed.bin").read_bytes() == big_payload
        assert len(transfer_calls) == 1
        assert transfer_calls[0]["direction"] == "upload"
        assert transfer_calls[0]["replica"] == 0
        assert transfer_calls[0]["size_bytes"] > 0

        # Presigned PUT must carry upload_headers and NEVER carry Hedra API auth headers
        puts = [r for r in storage_requests if r[0] == "PUT"]
        assert len(puts) == 1
        assert puts[0][2].get("x-custom-upload") == "signed-tok"
        assert "authorization" not in puts[0][2]
        assert "x-api-key" not in puts[0][2]

        # Download URL must be passed in env, NEVER in argv
        last_argv, last_env = servicer.seen_exec_calls[-1]
        assert "_HEDRA_TRANSFER_URL" in last_env
        assert all(store_base not in arg for arg in last_argv)

        # 3. Second identical upload -> reused=True skips presigned PUT completely!
        puts_before = len([r for r in storage_requests if r[0] == "PUT"])
        await sb.cp_to(big, str(remote_dir), use_blob_transfer=True, blob_threshold_bytes=1024)
        assert (remote_dir / "big.bin").read_bytes() == big_payload
        assert len([r for r in storage_requests if r[0] == "PUT"]) == puts_before

        # 4. cp_from via presigned blob fast path
        dl_blob = tmp_path / "dl_blob.bin"
        await sb.cp_from(
            str(remote_dir / "big.bin"),
            dl_blob,
            use_blob_transfer=True,
        )
        assert dl_blob.read_bytes() == big_payload
        assert transfer_calls[-1] == {"direction": "download", "replica": 0}
        # Presigned GET from client must include download_headers and NEVER API keys
        gets = [r for r in storage_requests if r[0] == "GET" and r[1].startswith("/downloads/")]
        assert len(gets) == 1
        assert gets[0][2].get("x-custom-download") == "dl-tok"
        assert "authorization" not in gets[0][2]
        assert "x-api-key" not in gets[0][2]
        # Presigned upload URL must be in env, NOT in argv
        push_argv, push_env = servicer.seen_exec_calls[-1]
        assert "_HEDRA_TRANSFER_URL" in push_env
        assert all(store_base not in arg for arg in push_argv)

        # 5. Transparent fallback on 404 (feature gated off) for both cp_to and cp_from
        transfer_mode = "404"
        await sb.cp_to(
            big,
            str(remote_dir / "fallback_404.bin"),
            use_blob_transfer=True,
            blob_threshold_bytes=1024,
        )
        assert (remote_dir / "fallback_404.bin").read_bytes() == big_payload

        dl_404 = tmp_path / "dl_404.bin"
        await sb.cp_from(str(remote_dir / "fallback_404.bin"), dl_404, use_blob_transfer=True)
        assert dl_404.read_bytes() == big_payload

        # 6. Transparent fallback on 409 for cp_to
        transfer_mode = "409"
        await sb.cp_to(
            big,
            str(remote_dir / "fallback_409.bin"),
            use_blob_transfer=True,
            blob_threshold_bytes=1024,
        )
        assert (remote_dir / "fallback_409.bin").read_bytes() == big_payload

        # 7. Transparent fallback on NO_NETWORK (egress blocked inside sandbox) for cp_to & cp_from
        transfer_mode = "no_network"
        await sb.cp_to(
            big,
            str(remote_dir / "fallback_nonet.bin"),
            use_blob_transfer=True,
            blob_threshold_bytes=1024,
        )
        assert (remote_dir / "fallback_nonet.bin").read_bytes() == big_payload

        dl_nonet = tmp_path / "dl_nonet.bin"
        await sb.cp_from(str(remote_dir / "fallback_nonet.bin"), dl_nonet, use_blob_transfer=True)
        assert dl_nonet.read_bytes() == big_payload
    finally:
        await client.aclose_sandbox_streams()
        store_srv.shutdown()
        store_srv.server_close()
        store_thread.join(timeout=5.0)
