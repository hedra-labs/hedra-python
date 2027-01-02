"""Regression tests for the round-5 review findings on the sandbox client.

- N4-503: only the API's enveloped 503 refusal skips create recovery; its "could not tell whether the
  sandbox started" 503, a proxy's 503 and enveloped 500 / 502 still recover.
- N3-C1: a failure after a 409 in-progress window still recovers; only the 409 exhaustion itself skips it.
- N3-EP2: ``create(name=...)`` under an SDK key stops a recovered sandbox; ``create_if_not_exists`` doesn't.
- N3-A2: ``set_idle_timeout`` / ``set_labels`` survive pause and resume.
- N-F2: the sync runner's ``close()`` gives every task its own deadline and reports a cancelled create
  as ``SandboxStreamError("cancelled")`` with its metadata.
- N2-cache: an evicted default client's handles keep working; its runner closes once they're gone.
- N2-stdin / N3-A1 / nits: ``exit_status_lost``, refusal caching, the fallback reconnect's errors,
  write after exit, rename, tar extraction, ``.dockerignore``, the session owner pid and the blob pack.
- T1: the survivors listed at ``6f41574``.

Round 6 (review of ``2b6c947``), at the end of this file:

- N5-lock: the handle finalizer can run on a thread that holds the runner lock.
- N5-C1: ``close()`` still cancels other calls when every recovery outlives its deadline.
- N5-exitwrite / N2-stdin (TTY): a write after the process exited is ``failed_precondition``, and the
  TTY's output and exit code survive it (read-ahead).
- N5-fswrite: ``fs.write_bytes`` answered mid-upload reports the broker's status or a file-specific error.
- T1 gaps and nits: handle retention, a kill during the fallback reconnect, the recovery budget after an
  expired window, the drain-timeout error's metadata, rename messages and signals, ``.dockerignore``
  classes with ``/``, tar ``OSError`` mapping, an eviction before the first sandbox call, a custom
  minter's error during the reconnect, and where the id lands under ``wait_for``.

Round 7 (review of ``e76a6a2``), at the end of this file:

- N6-C1: a TTY closed before its read-ahead ran still ends its readers.
- N6-lock: a finalizer reentering the runner's handle count never loses a release.
- N5-exitwrite: a failed write waits briefly for an exit frame the read pump has not read yet.
- N6-queue: the TTY read-ahead is bounded, and its output and exit code still arrive.
- N6-fswrite: a status that lands after the failed write is reported, and an append that may have
  written data is not retried.
- N6-trap: SIGTERM during either rename step restores both paths or reports the finished move.
- Coverage: ``.dockerignore`` patterns BuildKit refuses, FsWrite's no-status / OK fallbacks, a second
  ``read_output``, ``aclose`` awaiting the read-ahead, the evicted client's HTTP client, and tar
  EMLINK / EXDEV.
"""

from __future__ import annotations

import asyncio
import errno
import gc
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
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
import hedra.sandbox_stream.session as session_mod
import hedra.sandbox_stream.sync as sync_mod
from hedra import AsyncHedra, AsyncSandbox, Hedra, SyncSandbox, Volume
from hedra.sandbox_stream import (
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    SandboxStreamError,
    SessionCredentials,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import _CORE_WRITE_FAILURE_DETAILS, _add_note, _from_rpc, _from_rpc_parts
from hedra.sandbox_stream.filesystem import _RENAME_SCRIPT, _rename_error_code
from hedra.sandbox_stream.image import _buildkit_accepts_pattern, _dockerignore_pattern_matches, _pack_build_context
from hedra.sandbox_stream.stream import _extract_tar


def _client(handler: Callable[..., Any], *, max_retries: int = 0) -> AsyncHedra:
    return AsyncHedra(
        api_key="k", max_retries=max_retries, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def _cancel_mid_post(client: AsyncHedra, post_started: asyncio.Event, **create_kwargs: Any) -> BaseException:
    """Start a create, cancel it while its first POST hangs, and return the CancelledError it raised."""
    caught: list[BaseException] = []

    async def _run() -> AsyncSandbox:
        try:
            return await AsyncSandbox.create(client, image="python:3.12-slim", wait=False, **create_kwargs)
        except BaseException as exc:
            caught.append(exc)
            raise

    task = asyncio.create_task(_run())
    await asyncio.wait_for(post_started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return caught[0]


# ------------------------------------------------------------------ N4-503 / T1: which failed POSTs recover


_UNDECIDED_MESSAGE = (
    "Hedra could not tell whether the sandbox started. GET /v3/sandboxes lists it if it did; "
    "a retry with the same Idempotency-Key returns it."
)
# The answer a server with the distinct code sends.
_START_UNKNOWN_503 = {"error": {"code": "SANDBOX_START_UNKNOWN", "message": _UNDECIDED_MESSAGE, "retryable": True}}
# The same answer from an older server: coded UNAVAILABLE, told apart by its message.
_UNDECIDED_503 = {"error": {"code": "UNAVAILABLE", "message": _UNDECIDED_MESSAGE}}


@pytest.mark.parametrize(
    "status, body, recovers",
    [
        pytest.param(503, _START_UNKNOWN_503, True, id="start-unknown-code-503"),
        pytest.param(
            503,
            {"error": {"code": "SANDBOX_START_UNKNOWN", "message": "Reworded by a newer server."}},
            True,
            id="start-unknown-code-any-message",
        ),
        pytest.param(503, _UNDECIDED_503, True, id="undecided-503-older-server"),
        pytest.param(503, {"error": {"code": 503, "message": "Service Unavailable"}}, True, id="proxy-numeric-503"),
        pytest.param(503, None, True, id="bare-503"),
        pytest.param(500, {"error": {"code": "INTERNAL", "message": "boom"}}, True, id="enveloped-500"),
        pytest.param(502, {"error": {"code": "INTERNAL", "message": "bad gateway"}}, True, id="enveloped-502"),
        pytest.param(
            503,
            {"error": {"code": "UNAVAILABLE", "message": "Hedra could not start the sandbox in time. Retry shortly."}},
            False,
            id="refusal-503",
        ),
    ],
)
async def test_n4_503_only_the_enveloped_refusal_skips_create_recovery(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any] | None, recovers: bool
) -> None:
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    posts = 0
    stopped: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/v3/sandboxes":
            posts += 1
            if posts == 1:
                if body is None:
                    return httpx.Response(status, text="Service Unavailable")
                return httpx.Response(status, json=body)
            return httpx.Response(201, json={"id": "sb_503", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_503/stop":
            stopped.append("sb_503")
            return httpx.Response(200, json={"id": "sb_503", "status": "ended"})
        raise AssertionError(request.url)

    client = _client(handler)
    with pytest.raises(SandboxStreamError) as err:
        await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    await client.aclose_sandbox_streams()
    assert err.value.details.get("http_status") == status
    if recovers:
        assert posts == 2 and stopped == ["sb_503"]
        assert err.value.details.get("sandbox_id") == "sb_503"
    else:
        assert posts == 1 and stopped == []


def test_n4_503_start_unknown_is_matched_by_code_first_and_by_message_for_older_servers() -> None:
    """The distinct code decides on its own; the message match covers only an UNAVAILABLE 503."""
    by_code = SandboxStreamError("sandbox_start_unknown", "any wording", {"http_status": 503})
    by_code_without_status = SandboxStreamError("sandbox_start_unknown", "any wording")
    older_server = SandboxStreamError("unavailable", _UNDECIDED_MESSAGE, {"http_status": 503})
    refusal = SandboxStreamError("unavailable", "Hedra could not start the sandbox in time.", {"http_status": 503})
    for undecided in (by_code, by_code_without_status, older_server):
        assert sandbox_mod._is_uncertain_post_error(undecided) is True
        assert sandbox_mod._is_retryable_create_error(undecided) is True
    assert sandbox_mod._is_uncertain_post_error(refusal) is False
    assert sandbox_mod._is_retryable_create_error(refusal) is True


# ------------------------------------------------------------------ N3-C1


async def test_n3_c1_failure_after_the_in_progress_window_still_recovers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """502 (retried) -> 409 in progress -> a 502 that lands after the 409 window: recovery still runs."""
    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 0.3)
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    budgets: list[Any] = []
    real_recover = sandbox_mod._recover_and_stop_post_leak

    async def spy_recover(*args: Any, **kwargs: Any) -> Any:
        budgets.append(kwargs.get("budget_seconds"))
        return await real_recover(*args, **kwargs)

    monkeypatch.setattr(sandbox_mod, "_recover_and_stop_post_leak", spy_recover)
    posts = 0
    stopped: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/v3/sandboxes":
            posts += 1
            if posts == 1:
                return httpx.Response(502, text="bad gateway")
            if posts == 2:
                return httpx.Response(
                    409,
                    headers={"Retry-After": "0"},
                    json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}},
                )
            if posts == 3:
                await asyncio.sleep(0.6)
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(201, json={"id": "sb_c1", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_c1/stop":
            stopped.append("sb_c1")
            return httpx.Response(200, json={"id": "sb_c1", "status": "ended"})
        raise AssertionError(request.url)

    client = _client(handler, max_retries=1)
    with pytest.raises(SandboxStreamError) as err:
        await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert err.value.details.get("http_status") == 502
    assert posts == 4 and stopped == ["sb_c1"]
    assert err.value.details.get("sandbox_id") == "sb_c1"
    # Past the window the recovery gets the full budget (None), not what was left of the window.
    assert budgets == [None]

    # The 409 window running out is the one case that skips recovery (the replay would only see 409s).
    posts = 0

    def always_in_progress(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        if posts == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            409, headers={"Retry-After": "0"}, json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}}
        )

    client2 = _client(always_in_progress, max_retries=1)
    caplog.set_level(logging.WARNING, logger=sandbox_mod.__name__)
    with pytest.raises(SandboxStreamError) as err2:
        await AsyncSandbox.create(client2, image="python:3.12-slim", name="c1-named", labels={"team": "a"}, wait=False)
    assert err2.value.details.get("http_status") == 409
    posts_at_raise = posts
    await asyncio.sleep(0.2)
    assert posts == posts_at_raise, "no recovery replay after the 409 window ran out"
    assert any(
        "exhausting in-progress window" in r.getMessage() and "name=c1-named" in r.getMessage() for r in caplog.records
    )
    await client.aclose_sandbox_streams()
    await client2.aclose_sandbox_streams()


# ------------------------------------------------------------------ N3-EP2 + recovery warnings


async def test_n3_ep2_named_create_stops_its_recovered_sandbox_unless_the_key_is_the_callers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    caplog.set_level(logging.WARNING, logger=sandbox_mod.__name__)

    for caller_key in (None, "caller-key-ep2"):
        post_started = asyncio.Event()
        stopped: list[str] = []
        posts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal posts
            if request.url.path == "/v3/sandboxes":
                posts += 1
                if posts == 1:
                    post_started.set()
                    await asyncio.sleep(30.0)
                return httpx.Response(201, json={"id": "sb_ep2", "name": "ep2-worker", "status": "active"})
            if request.url.path == "/v3/sandboxes/sb_ep2/stop":
                stopped.append("sb_ep2")
                return httpx.Response(200, json={"id": "sb_ep2", "status": "ended"})
            raise AssertionError(request.url)

        client = _client(handler)
        caught = await _cancel_mid_post(
            client, post_started, name="ep2-worker", labels={"team": "a"}, idempotency_key=caller_key
        )
        await client.aclose_sandbox_streams()
        assert getattr(caught, "sandbox_id", None) == "sb_ep2"
        if caller_key is None:
            assert stopped == ["sb_ep2"], "an SDK-keyed create(name=...) can only replay its own sandbox"
        else:
            assert stopped == []
            assert getattr(caught, "idempotency_key", None) == caller_key
            skipped = [r.getMessage() for r in caplog.records if "automatic stop skipped" in r.getMessage()]
            assert skipped and "name=ep2-worker" in skipped[-1] and "labels=team=a" in skipped[-1]


# ------------------------------------------------------------------ N3-A2


async def test_n3_a2_idle_timeout_and_labels_set_after_create_survive_pause_and_resume() -> None:
    create_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            create_bodies.append(json.loads(request.content.decode()))
            return httpx.Response(201, json={"id": f"sb_a2_{len(create_bodies)}", "status": "active"})
        if request.method == "PATCH":
            # The API answers with the whole sandbox; only the patched fields matter here.
            patch = json.loads(request.content.decode())
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[-1], "status": "active", **patch})
        if request.method == "POST" and request.url.path.endswith("/pause"):
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not enabled"}})
        if request.method == "POST" and request.url.path.endswith("/snapshots"):
            return httpx.Response(201, json={"id": "snap_a2", "status": "ready", "image": "reg/snap@sha256:abc"})
        if request.method == "POST" and request.url.path.endswith("/stop"):
            return httpx.Response(200, json={"id": "x", "status": "ended"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = _client(handler)
    sb = await AsyncSandbox.create(client, labels={"team": "a"}, wait=False)
    await sb.set_idle_timeout(120)
    await sb.set_labels({"team": "b"})
    snap = await sb.pause()
    await AsyncSandbox.resume(client, snap, wait=False)
    assert create_bodies[1]["stop_after_inactive_seconds"] == 120
    assert create_bodies[1]["labels"] == {"team": "b"}

    sb2 = await AsyncSandbox.create(client, wait=False)
    await sb2.set_idle_timeout(None)
    snap2 = await sb2.pause()
    await AsyncSandbox.resume(client, snap2, wait=False)
    assert "stop_after_inactive_seconds" not in create_bodies[3], "a cleared idle timeout stays cleared"
    await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ N-F2: sync runner close()


def test_nf2_close_gives_a_recovery_started_while_draining_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 1.0)
    caplog.set_level(logging.WARNING, logger=sync_mod.__name__)
    runner = sync_mod._SyncLoopRunner()
    late_finished = threading.Event()

    async def late_recovery() -> None:
        await asyncio.sleep(0.6)
        late_finished.set()

    async def first_recovery() -> None:
        # Starts another recovery 0.8 s into the drain; that one needs 0.6 s more, past a
        # single 1 s deadline counted from the start of close() but within its own.
        await asyncio.sleep(0.8)
        sandbox_mod._track_recovery_task(object(), asyncio.ensure_future(late_recovery()), idempotency_key="key-late")

    async def stuck_recovery() -> None:
        await asyncio.sleep(60.0)

    async def schedule() -> None:
        sandbox_mod._track_recovery_task(object(), asyncio.ensure_future(first_recovery()), idempotency_key="key-first")
        sandbox_mod._track_recovery_task(
            object(), asyncio.ensure_future(stuck_recovery()), idempotency_key="key-stuck", sandbox_id="sb_stuck"
        )

    runner.run(schedule())
    t0 = time.monotonic()
    runner.close()
    elapsed = time.monotonic() - t0
    assert late_finished.is_set(), "the recovery started during the drain was cut off by close()'s first deadline"
    assert elapsed < 10.0
    warnings_ = [r.getMessage() for r in caplog.records if r.name == sync_mod.__name__]
    assert any("key-stuck" in w and "sb_stuck" in w and "create recovery" in w for w in warnings_), warnings_
    assert not any("key-late" in w or "key-first" in w for w in warnings_), warnings_


def test_nf2_sync_create_cancelled_by_close_reports_its_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """A named create with the caller's key, cancelled by another thread's close: the caller gets the id."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 10.0)
    post_started = threading.Event()
    posts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/v3/sandboxes":
            posts += 1
            if posts == 1:
                post_started.set()
                await asyncio.sleep(30.0)
            return httpx.Response(201, json={"id": "sb_nf2_named", "name": "nf2", "status": "active"})
        raise AssertionError(request.url)

    ac = _client(handler)
    sc = Hedra(api_key="k", sandbox_async_client=ac)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            SyncSandbox.create(sc, image="python:3.12-slim", name="nf2", idempotency_key="key-nf2", wait=False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert post_started.wait(timeout=5.0)
    sc.close_sandbox_streams()
    thread.join(timeout=15.0)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], SandboxStreamError), errors
    assert errors[0].code == "cancelled"
    assert errors[0].details.get("idempotency_key") == "key-nf2"
    assert errors[0].details.get("sandbox_id") == "sb_nf2_named"


# ------------------------------------------------------------------ N2-cache


def test_n2_cache_evicted_client_handles_keep_working_until_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setattr(sync_mod, "_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE", 1)
    monkeypatch.setenv("HEDRA_API_KEY", "key-a")
    c0 = sync_mod._resolve_sync_client(None)
    r0, ac0 = c0._get_sandbox_sync_bridge()
    handle = SyncSandbox(c0, r0, AsyncSandbox(ac0, {"id": "sb_cache", "status": "active"}))
    del c0

    monkeypatch.setenv("HEDRA_API_KEY", "key-b")
    c1 = sync_mod._resolve_sync_client(None)
    r1, _ = c1._get_sandbox_sync_bridge()
    gc.collect()
    assert not r0._closed, "eviction closed a runner a live SyncSandbox still uses"
    assert handle._runner.run(asyncio.sleep(0, result="still-works")) == "still-works"

    del handle
    gc.collect()
    deadline = time.monotonic() + 10.0
    while not r0._closed and time.monotonic() < deadline:
        time.sleep(0.02)
    assert r0._closed, "the evicted runner must close once its client and handles are gone"
    assert not r1._closed
    sync_mod._close_evicted_default_sync_client(c1, same_pid=True)


# ------------------------------------------------------------------ exit_status_lost and notes


def test_failed_write_internal_maps_to_exit_status_lost_and_notes_work_on_every_python() -> None:
    masked = grpc.aio.AioRpcError(
        grpc.StatusCode.INTERNAL, grpc.aio.Metadata(), grpc.aio.Metadata(), details=_CORE_WRITE_FAILURE_DETAILS
    )
    err = _from_rpc(masked)
    assert err.code == "exit_status_lost"
    assert "idempotent" in err.message
    assert _from_rpc_parts(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS, None).code == "exit_status_lost"
    assert _from_rpc_parts(grpc.StatusCode.INTERNAL, "supervisor crashed", None).code == "internal"

    exc = ValueError("x")
    _add_note(exc, "sandbox_id=sb_1")
    _add_note(exc, "cleanup_error=e")
    assert exc.__notes__ == ["sandbox_id=sb_1", "cleanup_error=e"]  # type: ignore[attr-defined]


def test_create_docstring_states_the_total_bound() -> None:
    assert AsyncSandbox.create.__doc__ is not None and "7.5 minutes" in AsyncSandbox.create.__doc__


# ------------------------------------------------------------------ gRPC brokers


def _unsupported_trailers(message: str) -> tuple[tuple[str, bytes], ...]:
    info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
    status = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message=message)
    detail = status.details.add()
    detail.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
    detail.value = info.SerializeToString()
    return (("grpc-status-details-bin", status.SerializeToString()),)


class _Broker(session_pb2_grpc.SessionServiceServicer):
    """``Exec`` that refuses newer ``ExecStart`` fields the way an older supervisor does."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.refusal_delay = 0.0
        self.starts: list[Any] = []

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        start = first.start
        self.starts.append(start)
        refuse = (self.mode == "refuse_timeout" and start.timeout_seconds) or (
            self.mode == "refuse_secrets" and list(start.secret_names)
        )
        if refuse:
            if self.refusal_delay:
                await asyncio.sleep(self.refusal_delay)
            message = f"{self.mode.removeprefix('refuse_')} is not supported"
            context.set_trailing_metadata(_unsupported_trailers(message))
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, message)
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


async def _run_exec(stream: AsyncSandboxStream, kind: str, **kwargs: Any) -> None:
    if kind == "exec":
        result = await stream.exec(["true"], **kwargs)
        assert result.exit_code == 0
    elif kind == "spawn":
        async with await stream.spawn(["true"], **kwargs) as proc:
            assert await proc.wait() == 0
    else:
        async with stream.exec_tty(["sh"], **kwargs) as tty:
            async for _ in tty.read_output():
                pass


@pytest.mark.parametrize("kind", ["exec", "spawn", "tty"])
async def test_secrets_refusal_does_not_mark_timeout_unsupported(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    servicer, new_manager = broker
    servicer.mode = "refuse_secrets"
    manager = new_manager()
    stream = AsyncSandboxStream(manager, f"sb_secrets_{kind}")
    with pytest.raises(SandboxStreamError) as err:
        await _run_exec(stream, kind, timeout=30, secret_names=["API_KEY"])
    assert err.value.code == "unsupported"
    assert not manager.is_exec_timeout_unsupported(f"sb_secrets_{kind}", 0)

    # The refusal really was about the timeout: the retry without it passes, and only then is it cached.
    servicer.mode = "refuse_timeout"
    servicer.starts.clear()
    await _run_exec(stream, kind, timeout=30, secret_names=["API_KEY"])
    assert [bool(s.timeout_seconds) for s in servicer.starts] == [True, False]
    assert manager.is_exec_timeout_unsupported(f"sb_secrets_{kind}", 0)

    # Without other new fields a refusal is certain and cached at once.
    manager2 = new_manager()
    stream2 = AsyncSandboxStream(manager2, f"sb_timeout_only_{kind}")
    await _run_exec(stream2, kind, timeout=30)
    assert manager2.is_exec_timeout_unsupported(f"sb_timeout_only_{kind}", 0)


@pytest.mark.parametrize("failure", ["session", "write"])
@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_n3_a1_fallback_reconnect_failure_is_reported(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]], kind: str, failure: str
) -> None:
    """The refusal arrives on the read path; the reconnect without ``timeout_seconds`` then fails."""
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    servicer.refusal_delay = 0.2
    manager = new_manager()
    real_get_session = manager.get_session
    sessions = 0
    dead_channel = grpc.aio.insecure_channel("127.0.0.1:1")

    async def get_session(*args: Any, **kwargs: Any) -> Any:  # the reconnect's session or its first write fails
        nonlocal sessions
        sessions += 1
        if sessions == 1:
            return await real_get_session(*args, **kwargs)
        if failure == "session":
            raise SandboxStreamError("unavailable", "could not mint a session")
        creds = SessionCredentials(
            token="tok-dead", broker_url="127.0.0.1:1", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )
        return dead_channel, creds

    manager.get_session = get_session  # type: ignore[method-assign]
    stream = AsyncSandboxStream(manager, f"sb_a1_{kind}_{failure}")
    try:
        if kind == "spawn":
            proc = await stream.spawn(["true"], timeout=30)
            with pytest.raises(SandboxStreamError) as err:
                await asyncio.wait_for(proc.wait(), timeout=20.0)
            await proc.kill()
        else:
            with pytest.raises(SandboxStreamError) as err:
                async with stream.exec_tty(["sh"], timeout=30) as tty:
                    async for _ in tty.read_output():
                        pass
    finally:
        await dead_channel.close()
    assert sessions == 2
    # Mapped to the SDK's error (a dead broker is `unreachable`), never a raw grpc.aio error or a hang.
    assert err.value.code == ("unavailable" if failure == "session" else "unreachable"), err.value


async def test_tty_closed_during_the_fallback_reconnect_starts_nothing(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    servicer.refusal_delay = 0.2
    manager = new_manager()
    real_get_session = manager.get_session
    reconnecting = asyncio.Event()
    release = asyncio.Event()
    sessions = 0

    async def get_session(*args: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        if sessions == 2:
            reconnecting.set()
            # A minter that finishes despite the close's cancel: the session's own checks must stop it.
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
        return await real_get_session(*args, **kwargs)

    manager.get_session = get_session  # type: ignore[method-assign]
    stream = AsyncSandboxStream(manager, "sb_tty_closed")
    async with stream.exec_tty(["sh"], timeout=30) as tty:

        async def read_all() -> None:
            async for _ in tty.read_output():
                pass

        reader = asyncio.create_task(read_all())
        await asyncio.wait_for(reconnecting.wait(), timeout=10.0)
        closing = asyncio.create_task(tty.aclose())
        await asyncio.sleep(0.1)
        release.set()
        await asyncio.wait_for(closing, timeout=10.0)
        await asyncio.wait_for(reader, timeout=10.0)
    await asyncio.sleep(0.2)
    assert len(servicer.starts) == 1, "a closed session must not start the command again"


async def test_write_after_exit_is_failed_precondition(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    _servicer, new_manager = broker
    stream = AsyncSandboxStream(new_manager(), "sb_exited")
    async with stream.exec_tty(["sh"]) as tty:
        async for _ in tty.read_output():
            pass
        await _wait_rpc_done(tty._call)
        with pytest.raises(SandboxStreamError) as tty_err:
            await tty.send_stdin(b"late")
        assert tty_err.value.code == "failed_precondition"
    async with await stream.spawn(["sh"]) as proc:
        assert await proc.wait() == 0
        await _wait_rpc_done(proc._call)
        with pytest.raises(SandboxStreamError) as proc_err:
            await proc.write_stdin(b"late")
        assert proc_err.value.code == "failed_precondition"


# ------------------------------------------------------------------ T1 R12: tokens dropped


async def test_r12_exec_and_process_write_after_an_auth_failure_drop_the_token(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "expire_all"
    manager = new_manager()
    stream = AsyncSandboxStream(manager, "sb_r12")
    with pytest.raises(SandboxStreamError) as exec_err:
        await stream.exec(["true"])
    assert exec_err.value.code == "unauthenticated"
    assert ("sb_r12", 0) not in manager._credentials

    async with await stream.spawn(["sh"]) as proc:
        await _wait_rpc_done(proc._call)
        await asyncio.wait_for(proc._done.wait(), timeout=30.0)
        # The read side dropped the token already; put it back so only the write path can drop it.
        manager._credentials[("sb_r12", 0)] = SessionCredentials(
            token=str(proc._token),
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        with pytest.raises(SandboxStreamError) as proc_err:
            await proc.write_stdin(b"x")
        assert proc_err.value.code == "unauthenticated"
        assert ("sb_r12", 0) not in manager._credentials


# ------------------------------------------------------------------ T1: status unmasking on start and read paths


class _MaskingCall:
    """A call whose write or read fails with grpc.aio's failed-write INTERNAL after ``first_code`` landed."""

    def __init__(self, fail_on: str, first_code: Any) -> None:
        self.fail_on = fail_on
        self.first_code = first_code
        self.status: tuple[Any, str, Any] | None = None
        self.callbacks: list[Callable[[Any], None]] = []

    def add_done_callback(self, callback: Callable[[Any], None]) -> None:
        self.callbacks.append(callback)

    def _fail(self) -> grpc.aio.AioRpcError:
        if self.status is None:
            self.status = (self.first_code, "expired", grpc.aio.Metadata())
            for callback in self.callbacks:
                callback(self)
            self.status = (grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS, grpc.aio.Metadata())
        return grpc.aio.AioRpcError(
            grpc.StatusCode.INTERNAL, grpc.aio.Metadata(), grpc.aio.Metadata(), details=_CORE_WRITE_FAILURE_DETAILS
        )

    async def write(self, _frame: Any) -> None:
        if self.fail_on == "write":
            raise self._fail()

    async def read(self) -> Any:
        await asyncio.sleep(0)
        raise self._fail()

    async def done_writing(self) -> None:
        return None

    async def code(self) -> Any:
        return self.status[0] if self.status else None

    async def details(self) -> str:
        return self.status[1] if self.status else ""

    async def trailing_metadata(self) -> Any:
        return self.status[2] if self.status else None

    def done(self) -> bool:
        return self.status is not None

    def cancel(self) -> bool:
        return True


@pytest.mark.parametrize("fail_on", ["write", "read"])
@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_t1_start_and_read_paths_see_the_status_under_a_failed_write(
    monkeypatch: pytest.MonkeyPatch, kind: str, fail_on: str
) -> None:
    calls: list[_MaskingCall] = []

    class _Stub:
        def __init__(self, _channel: Any) -> None:
            pass

        def Exec(self, **_kwargs: Any) -> _MaskingCall:
            call = _MaskingCall(fail_on, grpc.StatusCode.UNAUTHENTICATED)
            calls.append(call)
            return call

    monkeypatch.setattr(session_pb2_grpc, "SessionServiceStub", _Stub)

    async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok", broker_url="127.0.0.1:59997", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, f"sb_mask_{kind}_{fail_on}")
    try:
        with pytest.raises(SandboxStreamError) as err:
            if kind == "spawn":
                async with await stream.spawn(["sh"]) as proc:
                    await proc.wait()
            else:
                async with stream.exec_tty(["sh"]) as tty:
                    async for _ in tty.read_output():
                        pass
    finally:
        await manager.aclose()
    assert err.value.code == "unauthenticated", err.value
    if fail_on == "write":
        assert len(calls) == 2, "an auth refusal on start retries once with a fresh token"


# ------------------------------------------------------------------ T1: scripted calls for the remaining paths


def _rpc_error(code: Any, details: str = "", trailers: tuple[tuple[str, bytes], ...] = ()) -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(*trailers), details=details)


def _refusal() -> grpc.aio.AioRpcError:
    return _rpc_error(grpc.StatusCode.UNIMPLEMENTED, "timeout is not supported", _unsupported_trailers("unsupported"))


class _ScriptedCall:
    """A call that never reports a status through done callbacks, so only the path under test sees each error.

    The first write (the start frame) raises ``start_error``, later writes raise ``write_error``, and reads
    raise ``read_error`` or block until the call is cancelled.
    """

    def __init__(
        self,
        *,
        start_error: BaseException | None = None,
        write_error: BaseException | None = None,
        read_error: BaseException | None = None,
    ) -> None:
        self.start_error = start_error
        self.write_error = write_error
        self.read_error = read_error
        self.frames: list[Any] = []
        self.cancelled = asyncio.Event()
        self.status_code: Any = None
        self.response: Any = None

    def add_done_callback(self, _callback: Callable[[Any], None]) -> None:
        return None

    async def write(self, frame: Any) -> None:
        self.frames.append(frame)
        error = self.start_error if len(self.frames) == 1 else self.write_error
        if error is not None:
            raise error

    async def read(self) -> Any:
        await asyncio.sleep(0)
        if self.read_error is not None:
            raise self.read_error
        await self.cancelled.wait()
        return grpc.aio.EOF

    async def done_writing(self) -> None:
        return None

    async def code(self) -> Any:
        return self.status_code

    async def details(self) -> str:
        return ""

    async def trailing_metadata(self) -> Any:
        return None

    def __await__(self) -> Any:
        async def _response() -> Any:
            return self.response

        return _response().__await__()

    def done(self) -> bool:
        return self.cancelled.is_set()

    def cancel(self) -> bool:
        self.cancelled.set()
        return True


@pytest.fixture
def scripted(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]]:
    """Stubs that hand out ``calls`` in order, and a manager whose ``invalidate`` calls land in ``dropped``."""
    calls: list[_ScriptedCall] = []
    dropped: list[str] = []
    handed = 0

    def next_call(*_args: Any, **_kwargs: Any) -> _ScriptedCall:
        nonlocal handed
        handed += 1
        return calls[handed - 1]

    class _Stub:
        def __init__(self, _channel: Any) -> None:
            pass

        Exec = PortForward = Logs = FsWrite = staticmethod(next_call)

    monkeypatch.setattr(session_pb2_grpc, "SessionServiceStub", _Stub)

    def new_manager() -> AsyncSandboxSessionManager:
        minted = 0

        async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
            nonlocal minted
            minted += 1
            return SessionCredentials(
                token=f"tok-{minted}",
                broker_url="127.0.0.1:59996",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )

        manager = AsyncSandboxSessionManager(mint, insecure=True)
        real_invalidate = manager.invalidate

        def invalidate(
            sandbox: str,
            replica: int = 0,
            *,
            token: str | None = None,
            scopes: Any = None,
        ) -> None:
            dropped.append(str(token))
            real_invalidate(sandbox, replica, token=token, scopes=scopes)

        manager.invalidate = invalidate  # type: ignore[method-assign]
        return manager

    return calls, dropped, new_manager


async def _start(stream: AsyncSandboxStream, kind: str, **kwargs: Any) -> Any:
    if kind == "spawn":
        return await stream.spawn(["sh"], **kwargs)
    ctx = stream.exec_tty(["sh"], **kwargs)
    session = await ctx.__aenter__()
    setattr(session, "_test_ctx", ctx)  # a collected context manager would close the session under the test
    return session


async def _write(handle: Any, kind: str, data: bytes) -> None:
    if kind == "spawn":
        await handle.write_stdin(data)
    else:
        await handle.send_stdin(data)


async def _close(handle: Any, kind: str) -> None:
    if kind == "spawn":
        await handle.kill()
        await handle.__aexit__(None, None, None)
    else:
        await handle.aclose()


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_write_path_ok_status_and_timeout_refusals(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    try:
        # An OK status on a stdin write means the process is gone.
        calls.append(_ScriptedCall(write_error=_rpc_error(grpc.StatusCode.OK)))
        handle = await _start(AsyncSandboxStream(manager, f"sb_ok_{kind}"), kind)
        with pytest.raises(SandboxStreamError) as ok_err:
            await _write(handle, kind, b"late")
        assert ok_err.value.code == "failed_precondition"
        await _close(handle, kind)

        # A timeout refusal that surfaces on the first stdin write is cached only when it is certain.
        for sandbox, extra, cached in ((f"sb_wt_{kind}", {}, True), (f"sb_ws_{kind}", {"secret_names": ["K"]}, False)):
            calls.append(_ScriptedCall(write_error=_refusal()))
            handle = await _start(AsyncSandboxStream(manager, sandbox), kind, timeout=30, **extra)
            with pytest.raises(SandboxStreamError) as refusal:
                await _write(handle, kind, b"x")
            assert refusal.value.code == "unsupported"
            assert manager.is_exec_timeout_unsupported(sandbox, 0) is cached, sandbox
            await _close(handle, kind)
    finally:
        await manager.aclose()


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_start_refusal_retries_without_timeout_and_caches_only_when_certain(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    try:
        for sandbox, extra, cached in ((f"sb_st_{kind}", {}, True), (f"sb_ss_{kind}", {"secret_names": ["K"]}, False)):
            first, retry = _ScriptedCall(start_error=_refusal()), _ScriptedCall()
            calls.extend([first, retry])
            handle = await _start(AsyncSandboxStream(manager, sandbox), kind, timeout=30, **extra)
            assert first.frames[0].start.timeout_seconds and not retry.frames[0].start.timeout_seconds
            # Certain: cached at once. With other new fields: not until the retry's first frame confirms it.
            assert manager.is_exec_timeout_unsupported(sandbox, 0) is cached, sandbox
            await _close(handle, kind)
    finally:
        await manager.aclose()


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_r12_start_and_read_auth_failures_drop_the_token(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, dropped, new_manager = scripted
    manager = new_manager()
    expired = _rpc_error(grpc.StatusCode.UNAUTHENTICATED, "expired")
    try:
        # Start: the first token is dropped and the retry runs on a fresh one.
        calls.extend([_ScriptedCall(start_error=expired), _ScriptedCall()])
        handle = await _start(AsyncSandboxStream(manager, f"sb_auth_start_{kind}"), kind)
        assert dropped == ["tok-1"]
        await _close(handle, kind)

        # Read, before any frame: the token that failed is dropped (tty retries auth once on read).
        dropped.clear()
        if kind == "tty":
            calls.extend([_ScriptedCall(read_error=expired), _ScriptedCall(read_error=expired)])
        else:
            calls.append(_ScriptedCall(read_error=expired))
        stream = AsyncSandboxStream(manager, f"sb_auth_read_{kind}")
        with pytest.raises(SandboxStreamError) as err:
            if kind == "spawn":
                async with await stream.spawn(["sh"]) as proc:
                    await proc.wait()
            else:
                async with stream.exec_tty(["sh"]) as tty:
                    async for _ in tty.read_output():
                        pass
        assert err.value.code == "unauthenticated"
        expected_dropped = {"tok-3", "tok-4"} if kind == "tty" else {"tok-3"}
        assert dropped and set(dropped) == expected_dropped, dropped
    finally:
        await manager.aclose()


async def test_r12_logs_and_port_forward_auth_failures_drop_the_token(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, dropped, new_manager = scripted
    manager = new_manager()
    expired = _rpc_error(grpc.StatusCode.UNAUTHENTICATED, "expired")
    try:
        calls.extend([_ScriptedCall(read_error=expired), _ScriptedCall(read_error=expired)])
        with pytest.raises(SandboxStreamError) as err:
            async for _ in AsyncSandboxStream(manager, "sb_logs").logs():
                pass
        assert err.value.code == "unauthenticated"
        assert dropped == ["tok-1", "tok-2"]

        dropped.clear()
        calls.extend([_ScriptedCall(start_error=expired), _ScriptedCall(start_error=expired)])
        async with AsyncSandboxStream(manager, "sb_pf").port_forward(8080) as forward:
            host, port = forward.address
            _reader, writer = await asyncio.open_connection(host, port)
            deadline = time.monotonic() + 10.0
            while len(calls[-1].frames) == 0:
                assert time.monotonic() < deadline, "the forward never retried"
                await asyncio.sleep(0.01)
            writer.close()
        assert dropped == ["tok-3", "tok-4"], "both rejected tokens are evicted without a third attempt"
        assert len(calls) == 4  # 2 logs calls + 2 port-forward attempts (no 3rd attempt)
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ T1 R30


async def test_r30_terminate_wait_volume_delete_and_snapshot_listing() -> None:
    gets = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gets
        path = request.url.path
        if request.method == "POST" and path.endswith("/stop"):
            return httpx.Response(200, json={"id": path.split("/")[-2], "status": "stopping"})
        if request.method == "GET" and path == "/v3/sandboxes/sb_gone":
            gets += 1
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
        if request.method == "GET" and path == "/v3/sandboxes/sb_unserved":
            return httpx.Response(404, text="404 page not found")
        if request.method == "DELETE" and path.endswith("/gone-vol"):
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Volume not found."}})
        if request.method == "DELETE" and path.endswith("/unserved-vol"):
            return httpx.Response(404, text="404 page not found")
        if request.method == "GET" and path == "/v3/sandboxes/snapshots":
            if request.url.params.get("cursor") == "c2":
                return httpx.Response(200, json={"data": [{"id": "snap_2"}]})
            return httpx.Response(
                200,
                json={
                    "snapshots": [
                        {
                            "id": "snap_1",
                            "status": "failed",
                            "image_ref": "reg/img@sha256:1",
                            "size_bytes": "12",
                            "failure": "disk full",
                            "finished_at": "2026-12-01T00:00:00Z",
                        }
                    ],
                    "next_cursor": "c2",
                },
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = _client(handler)
    await AsyncSandbox(client, {"id": "sb_gone", "status": "active"}).terminate(wait=True, poll_interval=0.01)
    assert gets == 1
    with pytest.raises(SandboxStreamError) as unserved:
        await AsyncSandbox(client, {"id": "sb_unserved", "status": "active"}).terminate(wait=True, poll_interval=0.01)
    assert unserved.value.code == "unimplemented"

    await Volume("gone-vol", client=client).adelete()
    with pytest.raises(SandboxStreamError) as vol_unserved:
        await Volume("unserved-vol", client=client).adelete()
    assert vol_unserved.value.code == "unimplemented"

    snaps = await AsyncSandbox.list_snapshots(client)
    assert [s.id for s in snaps] == ["snap_1", "snap_2"]
    first = snaps[0]
    assert first.image == "reg/img@sha256:1" and first.size_bytes == 12
    assert first.failure == {"message": "disk full"} and first.completed_at is not None
    await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ rename (real sh, busybox, mv without -T)


class _RealShBroker(session_pb2_grpc.SessionServiceServicer):
    def __init__(self, shell: list[str], path_prefix: str | None) -> None:
        self._shell = shell
        self._env = dict(os.environ)
        if path_prefix is not None:
            self._env["PATH"] = f"{path_prefix}{os.pathsep}{self._env.get('PATH', '')}"

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        first = await request_iterator.__anext__()
        argv = list(first.start.argv)
        proc = await asyncio.create_subprocess_exec(
            *self._shell,
            *argv[1:],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
        )
        out, err = await proc.communicate()
        if out:
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=out))
        if err:
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=err))
        yield session_pb2.ExecServerFrame(exit_code=proc.returncode or 0)

    async def FsStat(self, request: Any, context: Any) -> Any:
        path = Path(request.path)
        st = path.lstat()
        return session_pb2.FsStatResponse(
            info=session_pb2.FsFileInfo(
                path=request.path,
                name=path.name,
                type=session_pb2.FS_FILE_TYPE_DIRECTORY if path.is_dir() else session_pb2.FS_FILE_TYPE_FILE,
                size=st.st_size,
                mode=st.st_mode & 0o7777,
            )
        )


def _no_t_mv(bin_dir: Path) -> str:
    """An ``mv`` that rejects ``-T`` like an older busybox, so ``rename`` takes its fallback."""
    bin_dir.mkdir()
    real_mv = shutil.which("mv")
    assert real_mv is not None
    script = bin_dir / "mv"
    script.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do case "$a" in -*T*) echo "mv: invalid option -- \'T\'" >&2; exit 1 ;; esac; done\n'
        f'exec {real_mv} "$@"\n'
    )
    script.chmod(0o755)
    return str(bin_dir)


@pytest.mark.parametrize(
    "shell, no_t",
    [
        pytest.param(["sh"], False, id="system-sh"),
        pytest.param(["sh"], True, id="mv-without-T"),
        pytest.param(
            ["busybox", "sh"],
            False,
            id="busybox",
            marks=pytest.mark.skipif(shutil.which("busybox") is None, reason="busybox is not installed"),
        ),
    ],
)
async def test_n4_rename_maps_impossible_moves_and_keeps_the_link_when_the_move_fails(
    shell: list[str], no_t: bool, tmp_path: Path
) -> None:
    work = tmp_path / "w"
    work.mkdir()
    path_prefix = _no_t_mv(tmp_path / "bin") if no_t else None
    if shell[0] == "busybox":
        # Busybox's own mv, not the GNU one a busybox without "prefer applets" finds on PATH.
        path_prefix = busybox_bin_dir(tmp_path)
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RealShBroker(shell, path_prefix), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok", broker_url=f"127.0.0.1:{port}", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    fs = AsyncSandboxStream(manager, "sb_rename_r5").fs
    try:
        src_dir = work / "srcdir"
        src_dir.mkdir()
        (src_dir / "inner").write_bytes(b"i")
        a_file = work / "file.txt"
        a_file.write_bytes(b"f")
        file_link = work / "flink"
        file_link.symlink_to(a_file)
        dangling = work / "dangling"
        dangling.symlink_to(work / "missing")

        # A directory can't replace a file, a link to a file or a dangling link.
        for dst in (a_file, file_link, dangling):
            with pytest.raises(SandboxStreamError) as err:
                await fs.rename(str(src_dir), str(dst))
            assert err.value.code == "invalid_argument", (dst, err.value)
            assert (src_dir / "inner").read_bytes() == b"i"
        assert file_link.is_symlink() and dangling.is_symlink() and a_file.read_bytes() == b"f"

        # A directory moved into itself is refused, also when the target is a link to a directory,
        # and that link is still there afterwards.
        other = work / "other"
        other.mkdir()
        (src_dir / "sub").mkdir()
        inner_link = src_dir / "sub" / "lnk"
        inner_link.symlink_to(other)
        for dst in (src_dir / "sub" / "moved", inner_link):
            with pytest.raises(SandboxStreamError) as err:
                await fs.rename(str(src_dir), str(dst))
            assert err.value.code == "invalid_argument", (dst, err.value)
            # The error names the caller's path, never the staging entry.
            assert ".hedra-rename-" not in err.value.message, err.value
        assert inner_link.is_symlink() and os.readlink(inner_link) == str(other)
        assert list(other.iterdir()) == [] and (src_dir / "inner").exists()

        # A file onto a dangling link replaces the link, as rename(2) does.
        mover = work / "mover.txt"
        mover.write_bytes(b"m")
        await fs.rename(str(mover), str(dangling))
        assert not dangling.is_symlink() and dangling.read_bytes() == b"m"

        # A plain file move works with every mv.
        plain = work / "plain.txt"
        plain.write_bytes(b"p")
        info = await fs.rename(str(plain), str(work / "renamed.txt"))
        assert info is not None and (work / "renamed.txt").read_bytes() == b"p" and not plain.exists()

        # A directory onto a link to a directory replaces the link and leaves no staging entry.
        real = work / "real"
        real.mkdir()
        dir_link = work / "dlink"
        dir_link.symlink_to(real)
        (work / "s2").mkdir()
        await fs.rename(str(work / "s2"), str(dir_link))
        assert not dir_link.is_symlink() and dir_link.is_dir() and list(real.iterdir()) == []
        assert not any(p.name.startswith(".hedra-rename-") for p in work.iterdir())
    finally:
        await manager.aclose()
        await server.stop(grace=0.2)


# ------------------------------------------------------------------ _extract_tar


def test_extract_tar_hard_link_to_a_symlink_member_and_to_a_directory(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"t"
        info = tarfile.TarInfo("target.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
        sym = tarfile.TarInfo("sym")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "target.txt"
        tf.addfile(sym)
        hard = tarfile.TarInfo("hard_to_sym")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "sym"
        tf.addfile(hard)
    buf.seek(0)
    dest = tmp_path / "out"
    dest.mkdir()
    _extract_tar(buf, str(dest), ".", ".", umask=0o022)  # type: ignore[arg-type]  # any reader with read()
    assert os.readlink(dest / "sym") == "target.txt"
    assert os.readlink(dest / "hard_to_sym") == "target.txt"
    assert (dest / "hard_to_sym").read_bytes() == b"t"

    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w") as tf:
        d = tarfile.TarInfo("d")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        hard = tarfile.TarInfo("hard_to_dir")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "d"
        tf.addfile(hard)
    buf2.seek(0)
    dest2 = tmp_path / "out2"
    dest2.mkdir()
    with pytest.raises(SandboxStreamError) as err:
        _extract_tar(buf2, str(dest2), ".", ".", umask=0o022)  # type: ignore[arg-type]
    assert err.value.code == "invalid_argument"
    assert "directory" in err.value.message


# ------------------------------------------------------------------ .dockerignore


def test_dockerignore_dotdot_names_cleaned_roots_and_classes_crossing_slash(tmp_path: Path) -> None:
    for rel in ("..foo", "keep.txt", "secret", "k/y", "kay", "kby"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v")
    (tmp_path / ".dockerignore").write_text("..foo\n/../secret\nk[^a]y\n../outside\n", encoding="utf-8")
    tar_bytes, _ = _pack_build_context(str(tmp_path))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "..foo" not in names, "a name starting with '..' is a pattern, not a parent reference"
    assert "secret" not in names, "'/../secret' cleans to 'secret'"
    assert "k/y" not in names and "kby" not in names, "a class matches '/' as in BuildKit"
    assert "kay" in names and "keep.txt" in names


# ------------------------------------------------------------------ session owner pid


async def test_cancelled_session_close_still_clears_the_grpc_owner_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_mod, "_GRPC_OWNER_PID", None)
    monkeypatch.setattr(session_mod, "_ACTIVE_GRPC_CHANNELS", 0)

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok", broker_url="127.0.0.1:59996", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    channel = manager._get_or_create_channel("127.0.0.1:59996")
    assert session_mod._GRPC_OWNER_PID == os.getpid()
    closing = asyncio.Event()
    real_close = channel.close

    async def slow_close(*_args: Any, **_kwargs: Any) -> None:
        closing.set()
        await asyncio.sleep(30.0)

    channel.close = slow_close  # type: ignore[method-assign]
    task = asyncio.create_task(manager.aclose())
    await asyncio.wait_for(closing.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session_mod._GRPC_OWNER_PID is None
    await real_close()


# ------------------------------------------------------------------ blob pack temp file


async def test_cancel_as_the_pack_thread_returns_closes_its_temp_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entered = threading.Event()
    release = threading.Event()
    packed_files: list[Any] = []

    def fake_pack(*_args: Any) -> tuple[Any, int, str]:
        entered.set()
        assert release.wait(timeout=10.0)
        tmp = tempfile.TemporaryFile()
        packed_files.append(tmp)
        return tmp, 1, "0" * 64

    monkeypatch.setattr(sandbox_mod, "_pack_deterministic_tar_gz_to_tempfile", fake_pack)
    src = tmp_path / "big.bin"
    src.write_bytes(b"Z" * 512)
    client = _client(lambda request: httpx.Response(500))
    sb = AsyncSandbox(client, {"id": "sb_pack", "status": "active"})
    task = asyncio.create_task(sb._try_blob_cp_to(src, "/work/big.bin", blob_threshold_bytes=64))
    assert await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    deadline = time.monotonic() + 5.0
    while not (packed_files and packed_files[0].closed) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert packed_files and packed_files[0].closed
    await client.aclose_sandbox_streams()


# ================================================================== Round 6 (review of 2b6c947)

# ------------------------------------------------------------------ N5-lock


class _Cyclic:
    def __init__(self) -> None:
        self.me = self


def _run_in_thread(fn: Callable[[], None], timeout: float = 5.0) -> bool:
    done = threading.Event()

    def body() -> None:
        fn()
        done.set()

    threading.Thread(target=body, daemon=True).start()
    return done.wait(timeout)


def test_n5_lock_a_handle_collected_while_the_runner_lock_is_held_does_not_deadlock() -> None:
    runner = sync_mod._SyncLoopRunner()
    runner._retain(_Cyclic())  # only a cycle keeps it alive, so the GC collects it wherever it runs

    def collect_under_the_lock() -> None:
        with runner._lock:  # e.g. run()'s finally, or _release_handle itself
            gc.collect()

    assert _run_in_thread(collect_under_the_lock), "the handle finalizer deadlocked on the runner lock"
    assert runner._handles == 0
    runner.close()


def test_n5_lock_a_nested_idle_close_and_close_close_the_runner_once(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = sync_mod._SyncLoopRunner()
    assert runner.run(asyncio.sleep(0, result=1)) == 1
    finishes: list[int] = []
    real_finish = runner._finish_close

    def counting_finish(*args: Any) -> None:
        finishes.append(1)
        real_finish(*args)

    monkeypatch.setattr(runner, "_finish_close", counting_finish)
    runner._retain(_Cyclic())
    runner.close_when_idle()
    assert not runner._closed

    def collect_then_close() -> None:
        with runner._lock:
            gc.collect()  # the finalizer claims the idle close inside the held lock
        runner.close()

    assert _run_in_thread(collect_then_close)
    deadline = time.monotonic() + 5.0
    while not finishes and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    assert runner._closed and finishes == [1]


# ------------------------------------------------------------------ N5-C1


def test_n5_c1_close_cancels_other_calls_when_every_recovery_outlives_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 1.0)
    client = _client(lambda _request: httpx.Response(500))
    runner = sync_mod._SyncLoopRunner(on_close=client.aclose_sandbox_streams)
    other_cancelled = threading.Event()

    async def stuck_recovery() -> None:
        await asyncio.sleep(60.0)

    async def other_call() -> None:
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            other_cancelled.set()
            raise

    async def schedule() -> None:
        sandbox_mod._track_recovery_task(client, asyncio.ensure_future(stuck_recovery()), idempotency_key="key-stuck")
        asyncio.ensure_future(other_call())

    runner.run(schedule())
    t0 = time.monotonic()
    runner.close()
    elapsed = time.monotonic() - t0
    assert other_cancelled.is_set(), "close() left the other call running"
    # One deadline: aclose_sandbox_streams doesn't wait again on the recovery the drain gave up on.
    assert elapsed < 1.8, elapsed


# ------------------------------------------------------------------ T1: drain-timeout error metadata


def test_t1_a_call_still_running_at_its_drain_deadline_gets_its_create_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 0.5)
    runner = sync_mod._SyncLoopRunner()
    started = threading.Event()
    errors: list[BaseException] = []

    async def ignores_cancel() -> None:
        task = asyncio.current_task()
        getattr(task, "_hedra_create_meta").update(idempotency_key="key-drain", sandbox_id="sb_drain")
        started.set()
        while True:
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                continue

    def worker() -> None:
        try:
            runner.run(ignores_cancel())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert started.wait(5.0)
    runner.close()
    thread.join(10.0)
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError), errors
    assert "key-drain" in str(errors[0]) and "sb_drain" in str(errors[0])
    assert getattr(errors[0], "sandbox_id", None) == "sb_drain"


# ------------------------------------------------------------------ T1: every sync handle holds the runner


def test_t1_every_sync_handle_holds_the_runner_until_collected() -> None:
    runner = sync_mod._SyncLoopRunner()
    inner_proc = type("_Inner", (), {"stdout": object(), "stderr": object()})()
    makers: list[tuple[str, Callable[[], Any], int]] = [
        ("SyncPortForward", lambda: sync_mod.SyncPortForward(runner, object()), 1),  # type: ignore[arg-type]
        ("SyncSandboxFile", lambda: sync_mod.SyncSandboxFile(runner, object()), 1),  # type: ignore[arg-type]
        ("SyncSandboxFilesystem", lambda: sync_mod.SyncSandboxFilesystem(runner, object()), 1),  # type: ignore[arg-type]
        ("SyncProcessStream", lambda: sync_mod.SyncProcessStream(runner, object()), 1),  # type: ignore[arg-type]
        ("SyncTTYSession", lambda: sync_mod.SyncTTYSession(runner, object()), 1),
        ("SyncProcess", lambda: sync_mod.SyncProcess(runner, inner_proc), 3),  # its stdout/stderr streams too
    ]
    for name, make, count in makers:
        handle = make()
        assert runner._handles == count, name
        del handle
        gc.collect()
        assert runner._handles == 0, name
    runner.close()


# ------------------------------------------------------------------ N5-exitwrite + N2-stdin (TTY)


class _ExitedCall(_ScriptedCall):
    """Sends output, exit code 7 and EOF; every later write fails with grpc.aio's failed-write INTERNAL."""

    def __init__(self) -> None:
        super().__init__(write_error=_rpc_error(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS))
        self.pending = [
            session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"out")),
            session_pb2.ExecServerFrame(exit_code=7),
        ]

    async def read(self) -> Any:
        await asyncio.sleep(0)
        if self.pending:
            return self.pending.pop(0)
        return grpc.aio.EOF


async def _until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_n5_exitwrite_a_write_after_the_exit_frame_is_failed_precondition(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_ExitedCall())
    try:
        handle = await _start(AsyncSandboxStream(manager, f"sb_exitwrite_{kind}"), kind)
        await _until(lambda: (handle.returncode if kind == "spawn" else handle.exit_code) == 7)
        with pytest.raises(SandboxStreamError) as err:
            await _write(handle, kind, b"late")
        assert err.value.code == "failed_precondition", err.value
        if kind == "tty":
            await handle.aclose()
            assert [c async for c in handle.read_output()] == [b"out"]
        else:
            assert await handle.stdout.read() == b"out"
            await _close(handle, kind)
    finally:
        await manager.aclose()


class _ExitBeforeInputBroker(session_pb2_grpc.SessionServiceServicer):
    """The program prints and exits 7 at once, without reading stdin."""

    async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
        await request_iterator.__anext__()
        for _ in range(100):
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"x" * 1024)
            )
        yield session_pb2.ExecServerFrame(exit_code=7)


async def test_n2_stdin_tty_keeps_output_and_exit_code_when_stdin_follows_the_exit() -> None:
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_ExitBeforeInputBroker(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok", broker_url=f"127.0.0.1:{port}", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        for _ in range(5):
            async with AsyncSandboxStream(manager, "sb_tty_exit").exec_tty(["sh"]) as tty:
                await _until(lambda: tty.exit_code is not None)
                with pytest.raises(SandboxStreamError) as err:
                    await tty.send_stdin(b"too late")
                assert err.value.code == "failed_precondition", err.value
                assert b"".join([c async for c in tty.read_output()]) == b"x" * (100 * 1024)
                assert tty.exit_code == 7
    finally:
        await manager.aclose()
        await server.stop(grace=0.2)


# ------------------------------------------------------------------ N5-fswrite


async def test_n5_fswrite_an_answer_mid_upload_is_reported_for_the_file(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, dropped, new_manager = scripted
    manager = new_manager()
    fs = AsyncSandboxStream(manager, "sb_fswrite").fs
    data = b"x" * (3 * 1024 * 1024)
    try:
        # grpc.aio's failed-write INTERNAL with no earlier status: a file-specific error, not exit_status_lost.
        calls.append(_ScriptedCall(write_error=_rpc_error(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS)))
        with pytest.raises(SandboxStreamError) as masked:
            await fs.write_bytes("/data/big.bin", data)
        assert masked.value.code == "internal" and "/data/big.bin" in masked.value.message
        assert "partly written" in masked.value.message

        # The broker answered first and the next write raised InvalidStateError: its status is reported.
        refused = _ScriptedCall(write_error=asyncio.InvalidStateError("RPC already finished"))
        refused.status_code = grpc.StatusCode.PERMISSION_DENIED
        calls.append(refused)
        with pytest.raises(SandboxStreamError) as denied:
            await fs.write_bytes("/data/big.bin", data)
        assert denied.value.code == "permission_denied", denied.value

        # An expired token answered mid-upload still gets the one retry with a fresh token.
        dropped.clear()
        expired = _ScriptedCall(write_error=asyncio.InvalidStateError("RPC already finished"))
        expired.status_code = grpc.StatusCode.UNAUTHENTICATED
        ok = _ScriptedCall()
        ok.response = session_pb2.FsWriteResponse(bytes_written=len(data))
        calls.extend([expired, ok])
        info = await fs.write_bytes("/data/big.bin", data)
        assert info.size == len(data) and dropped == ["tok-1"]
    finally:
        await manager.aclose()

    # A status that landed before grpc.aio masked it is unmasked (and an auth one retried).
    masking: list[_MaskingCall] = []

    class _Stub:
        def __init__(self, _channel: Any) -> None:
            pass

        def FsWrite(self, **_kwargs: Any) -> _MaskingCall:
            call = _MaskingCall("write", first_codes.pop(0))
            masking.append(call)
            return call

    monkeypatch.setattr(session_pb2_grpc, "SessionServiceStub", _Stub)
    first_codes = [grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.UNAUTHENTICATED]
    manager2 = new_manager()
    fs2 = AsyncSandboxStream(manager2, "sb_fswrite_mask").fs
    try:
        with pytest.raises(SandboxStreamError) as perm:
            await fs2.write_bytes("/data/a", b"a")
        assert perm.value.code == "permission_denied"
        with pytest.raises(SandboxStreamError) as auth:
            await fs2.write_bytes("/data/a", b"a")
        assert auth.value.code == "unauthenticated" and len(masking) == 3
    finally:
        await manager2.aclose()


# ------------------------------------------------------------------ T1 + N3-A1 nit: kill / minter errors in the reconnect


@pytest.mark.parametrize("reconnect", ["ok", "fails"])
async def test_spawn_killed_during_the_fallback_reconnect_starts_nothing(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]], reconnect: str
) -> None:
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    servicer.refusal_delay = 0.2
    manager = new_manager()
    real_get_session = manager.get_session
    reconnecting = asyncio.Event()
    release = asyncio.Event()
    sessions = 0

    async def get_session(*args: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        if sessions == 2:
            reconnecting.set()
            # A minter that finishes despite kill()'s cancel: the process's own checks must stop it.
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            if reconnect == "fails":
                raise SandboxStreamError("unavailable", "could not mint a session")
        return await real_get_session(*args, **kwargs)

    manager.get_session = get_session  # type: ignore[method-assign]
    proc = await AsyncSandboxStream(manager, f"sb_spawn_killed_{reconnect}").spawn(["true"], timeout=30)
    await asyncio.wait_for(reconnecting.wait(), timeout=10.0)
    killing = asyncio.create_task(proc.kill())
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.wait_for(killing, timeout=10.0)
    # Killed: no error from the abandoned reconnect, and the command is not started again.
    assert await asyncio.wait_for(proc.wait(), timeout=10.0) == -9
    await asyncio.sleep(0.2)
    assert len(servicer.starts) == 1


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_n3_a1_a_custom_minters_error_during_the_reconnect_is_reported(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    servicer.refusal_delay = 0.2
    manager = new_manager()
    real_get_session = manager.get_session
    sessions = 0

    async def get_session(*args: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        if sessions == 2:
            raise LookupError("vault is sealed")
        return await real_get_session(*args, **kwargs)

    manager.get_session = get_session  # type: ignore[method-assign]
    stream = AsyncSandboxStream(manager, f"sb_minter_{kind}")
    with pytest.raises(SandboxStreamError) as err:
        if kind == "spawn":
            proc = await stream.spawn(["true"], timeout=30)
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        else:
            async with stream.exec_tty(["sh"], timeout=30) as tty:
                async for _ in tty.read_output():
                    pass
    assert err.value.code == "internal" and "vault is sealed" in err.value.message, err.value
    assert err.value.message.startswith("reconnecting without timeout_seconds failed"), err.value


async def test_tty_a_read_failure_of_another_type_is_reported_not_dropped(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_ScriptedCall(read_error=RuntimeError("frame decoder broke")))
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_tty_read_error"), "tty")
        with pytest.raises(SandboxStreamError) as err:
            async for _ in tty.read_output():
                pass
        assert err.value.code == "internal" and "frame decoder broke" in err.value.message, err.value
        await tty.aclose()
    finally:
        await manager.aclose()


async def test_tty_aclose_stops_the_read_ahead_while_it_waits_on_a_reconnect(
    broker: tuple[_Broker, Callable[[], AsyncSandboxSessionManager]],
) -> None:
    servicer, new_manager = broker
    servicer.mode = "refuse_timeout"
    servicer.refusal_delay = 0.2
    manager = new_manager()
    real_get_session = manager.get_session
    reconnecting = asyncio.Event()
    sessions = 0

    async def get_session(*args: Any, **kwargs: Any) -> Any:
        nonlocal sessions
        sessions += 1
        if sessions == 2:
            reconnecting.set()
            await asyncio.Event().wait()  # a minter that never answers
        return await real_get_session(*args, **kwargs)

    manager.get_session = get_session  # type: ignore[method-assign]
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_tty_aclose_pump"), "tty", timeout=30)
        await asyncio.wait_for(reconnecting.wait(), timeout=10.0)
        t0 = time.monotonic()
        await asyncio.wait_for(tty.aclose(), timeout=5.0)
        assert time.monotonic() - t0 < 2.0
        assert len(servicer.starts) == 1
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ N2-cache nit: evicted before its first sandbox call


def test_n2_cache_a_client_evicted_before_its_first_sandbox_call_still_closes_its_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setattr(sync_mod, "_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE", 1)
    monkeypatch.setenv("HEDRA_API_KEY", "key-early-a")
    c0 = sync_mod._resolve_sync_client(None)
    monkeypatch.setenv("HEDRA_API_KEY", "key-early-b")
    c1 = sync_mod._resolve_sync_client(None)  # evicts c0, which has no runner yet

    r0, _ = c0._get_sandbox_sync_bridge()
    assert r0.run(asyncio.sleep(0, result="works")) == "works"
    assert not r0._closed
    del c0
    gc.collect()
    deadline = time.monotonic() + 10.0
    while not r0._closed and time.monotonic() < deadline:
        time.sleep(0.02)
    assert r0._closed, "a runner made after the eviction must close once its client is gone"
    sync_mod._close_evicted_default_sync_client(c1, same_pid=True)


# ------------------------------------------------------------------ N3-EP2 nit: the id under wait_for


async def test_n3_ep2_the_id_is_on_the_cancelled_error_under_wait_for() -> None:
    posts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/v3/sandboxes":
            posts += 1
            if posts == 1:
                await asyncio.sleep(30.0)
            return httpx.Response(201, json={"id": "sb_ctx", "status": "active"})
        raise AssertionError(request.url)

    client = _client(handler)
    with pytest.raises(asyncio.TimeoutError) as err:
        await asyncio.wait_for(
            AsyncSandbox.create(client, image="python:3.12-slim", idempotency_key="key-ctx", wait=False), timeout=0.3
        )
    chain: list[BaseException] = []
    exc: BaseException | None = err.value
    while exc is not None and len(chain) < 5:
        chain.append(exc)
        exc = exc.__context__
    depth = next(i for i, e in enumerate(chain) if getattr(e, "sandbox_id", None) == "sb_ctx")
    assert isinstance(chain[depth], asyncio.CancelledError)
    assert depth == (2 if sys.version_info < (3, 11) else 1), [type(e).__name__ for e in chain]
    await client.aclose_sandbox_streams()


# ------------------------------------------------------------------ rename: messages and signals


def test_rename_error_mapping_covers_gnu_and_busybox_messages() -> None:
    invalid = [
        "mv: cannot overwrite non-directory '/w/f' with directory '/w/d'",  # GNU
        "mv: cannot move '/w/d' to a subdirectory of itself, '/w/d/sub/x'",  # GNU
        "mv: cannot overwrite directory '/w/d2' with non-directory",  # GNU
        "mv: can't rename '/w/d': Not a directory",  # busybox
        "mv: can't rename '/w/d': Invalid argument",  # busybox
        "mv: '/w/d2' is a directory",  # busybox
    ]
    for message in invalid:
        assert _rename_error_code(1, message) == "invalid_argument", message
    assert _rename_error_code(1, "mv: can't rename '/w/a': Permission denied") == "permission_denied"
    assert _rename_error_code(1, "mv: cannot move '/w/a' to '/ro/a': Read-only file system") == "permission_denied"
    assert _rename_error_code(1, "mv: error writing '/w/a': Input/output error") == "internal"


def _final_step_mv(bin_dir: Path, mark: Path, action: str) -> dict[str, str]:
    """An ``mv`` whose first call with the staging entry as source (the last step) fails or stalls."""
    bin_dir.mkdir()
    real_mv = shutil.which("mv")
    assert real_mv is not None
    body = (
        "echo \"mv: cannot move '$3' to '$4': Device or resource busy\" >&2; exit 1"
        if action == "fail"
        else ': > "$MARK.ready"; sleep 1; exit 1'
    )
    script = bin_dir / "mv"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ ! -e "$MARK" ]; then case "$3" in *.hedra-rename-*) : > "$MARK"; {body} ;; esac; fi\n'
        f'exec {real_mv} "$@"\n'
    )
    script.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["MARK"] = str(mark)
    return env


def _dir_link_case(work: Path) -> tuple[Path, Path, Path]:
    real = work / "real"
    real.mkdir()
    link = work / "dlink"
    link.symlink_to(real)
    src = work / "src"
    src.mkdir()
    (src / "f").write_bytes(b"s")
    return src, link, real


def _assert_both_paths_back(work: Path, src: Path, link: Path, real: Path) -> None:
    assert (src / "f").read_bytes() == b"s"
    assert link.is_symlink() and os.readlink(link) == str(real)
    assert not any(p.name.startswith(".hedra-rename-") for p in work.iterdir())


def test_rename_a_signal_between_the_two_steps_puts_both_paths_back(tmp_path: Path) -> None:
    work = tmp_path / "w"
    work.mkdir()
    src, link, real = _dir_link_case(work)
    env = _final_step_mv(tmp_path / "bin", tmp_path / "mark", "stall")
    proc = subprocess.Popen(["sh", "-c", _RENAME_SCRIPT, "hedra-rename", str(src), str(link)], env=env)
    deadline = time.monotonic() + 10.0
    while not (tmp_path / "mark.ready").exists():
        assert time.monotonic() < deadline and proc.poll() is None, "the last step never started"
        time.sleep(0.01)
    proc.terminate()
    assert proc.wait(10.0) != 0
    _assert_both_paths_back(work, src, link, real)


async def test_rename_a_failed_last_step_names_the_callers_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "w"
    work.mkdir()
    src, link, real = _dir_link_case(work)
    env = _final_step_mv(tmp_path / "bin", tmp_path / "mark", "fail")
    monkeypatch.setenv("MARK", env["MARK"])
    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(
        _RealShBroker(["sh"], env["PATH"].split(os.pathsep)[0]), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sandbox: str, _replica: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok", broker_url=f"127.0.0.1:{port}", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        with pytest.raises(SandboxStreamError) as err:
            await AsyncSandboxStream(manager, "sb_rename_last").fs.rename(str(src), str(link))
    finally:
        await manager.aclose()
        await server.stop(grace=0.2)
    assert ".hedra-rename-" not in err.value.message and str(src) in err.value.message, err.value
    _assert_both_paths_back(work, src, link, real)


# ------------------------------------------------------------------ .dockerignore classes and tar OSError


def test_dockerignore_a_class_that_spells_slash_is_not_split() -> None:
    assert _dockerignore_pattern_matches("k/y", "k[a-z/]y")
    assert _dockerignore_pattern_matches("kay", "k[a-z/]y")
    assert _dockerignore_pattern_matches("k/y/deep", "k[a-z/]y")
    assert not _dockerignore_pattern_matches("k/y", "k[a-z]y")
    assert _dockerignore_pattern_matches("a/b/c", "a/b[/]c")


def test_extract_tar_hard_link_errors_other_than_unlinkable_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def archive() -> io.BytesIO:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            info = tarfile.TarInfo("a.txt")
            info.size = 1
            tf.addfile(info, io.BytesIO(b"a"))
            hard = tarfile.TarInfo("b.txt")
            hard.type = tarfile.LNKTYPE
            hard.linkname = "a.txt"
            tf.addfile(hard)
        buf.seek(0)
        return buf

    for errno_value, expected in ((errno.ENOSPC, OSError), (errno.EPERM, SandboxStreamError)):
        dest = tmp_path / f"out-{errno_value}"
        dest.mkdir()

        def failing_link(*_args: Any, _e: int = errno_value, **_kwargs: Any) -> None:
            raise OSError(_e, os.strerror(_e))

        monkeypatch.setattr(os, "link", failing_link)
        with pytest.raises(expected) as err:
            _extract_tar(archive(), str(dest), ".", ".", umask=0o022)  # type: ignore[arg-type]
        if expected is OSError:
            assert isinstance(err.value, OSError) and err.value.errno == errno.ENOSPC
        else:
            assert isinstance(err.value, SandboxStreamError) and err.value.code == "invalid_argument"
            assert "not linkable" in err.value.message
        monkeypatch.undo()


# ================================================================== Round 7 (review of e76a6a2)

# ------------------------------------------------------------------ N6-C1: aclose before the read-ahead starts


async def test_n6_c1_a_tty_closed_before_its_read_ahead_ran_still_ends_its_readers(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    stream = AsyncSandboxStream(manager, "sb_n6_c1")

    async def consume(tty: Any) -> list[bytes]:
        return [chunk async for chunk in tty.read_output()]

    try:
        # The body raises before any await, so __aexit__ cancels a read-ahead that never ran.
        calls.append(_ScriptedCall())
        with pytest.raises(TypeError):
            async with stream.exec_tty(["sh"]) as tty:
                reader = asyncio.create_task(consume(tty))
                await tty.send_stdin("not bytes")  # type: ignore[arg-type]
        assert await asyncio.wait_for(reader, timeout=5.0) == []

        # A bare aclose() straight after __aenter__, then a read.
        calls.append(_ScriptedCall())
        ctx = stream.exec_tty(["sh"])
        tty2 = await ctx.__aenter__()
        await tty2.aclose()
        assert tty2._pump_task.done()
        assert await asyncio.wait_for(consume(tty2), timeout=5.0) == []
        await ctx.__aexit__(None, None, None)
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ N6-lock


def test_n6_lock_a_finalizer_reentering_the_decrement_never_loses_a_release(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = sync_mod._SyncLoopRunner()
    runner._handles = 2
    nested: list[int] = []
    real_max = max

    def reentrant_max(*args: Any, **kwargs: Any) -> Any:
        # A call between the read and the write is where the GC can run a handle's finalizer.
        if not nested:
            nested.append(1)
            runner._release_handle()
        return real_max(*args, **kwargs)

    monkeypatch.setattr(sync_mod, "max", reentrant_max, raising=False)
    runner._release_handle()
    assert runner._handles == 2 - 1 - len(nested), "a nested release was overwritten by a stale count"
    monkeypatch.undo()

    # With the count right, an idle-close runner closes once its last handle is released.
    runner.close_when_idle()
    for _ in range(runner._handles):
        runner._release_handle()
    deadline = time.monotonic() + 5.0
    while not runner._closed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert runner._closed and runner._handles == 0


# ------------------------------------------------------------------ N5-exitwrite: the pump not done yet


class _LateExitCall(_ScriptedCall):
    """Output, then exit 7 and EOF; the exit frame reaches the reader only just after a write failed."""

    def __init__(self) -> None:
        super().__init__(write_error=_rpc_error(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS))
        self.write_failed = asyncio.Event()
        self.pending = [
            session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"out")),
            session_pb2.ExecServerFrame(exit_code=7),
        ]

    def done(self) -> bool:
        return self.write_failed.is_set()

    async def write(self, frame: Any) -> None:
        self.frames.append(frame)
        if len(self.frames) > 1:
            self.write_failed.set()
            assert self.write_error is not None
            raise self.write_error

    async def read(self) -> Any:
        await asyncio.sleep(0)
        if not self.pending:
            return grpc.aio.EOF
        if len(self.pending) == 1:
            await self.write_failed.wait()
            await asyncio.sleep(0.05)
        return self.pending.pop(0)


@pytest.mark.parametrize("kind", ["spawn", "tty"])
@pytest.mark.parametrize("invalid_state", [False, True])
async def test_n5_exitwrite_a_write_waits_for_an_exit_frame_the_pump_has_not_read_yet(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
    kind: str,
    invalid_state: bool,
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    call = _LateExitCall()
    if invalid_state:
        call.write_error = asyncio.InvalidStateError("RPC already finished")
    calls.append(call)
    try:
        handle = await _start(AsyncSandboxStream(manager, f"sb_late_exit_{kind}"), kind)
        with pytest.raises(SandboxStreamError) as err:
            await _write(handle, kind, b"late")
        assert err.value.code == "failed_precondition", err.value
        if kind == "spawn":
            assert await asyncio.wait_for(handle.wait(), timeout=5.0) == 7
            assert await handle.stdout.read() == b"out"
            await _close(handle, kind)
        else:
            assert handle.exit_code == 7
            assert await asyncio.wait_for(_collect(handle), timeout=5.0) == [b"out"]
            await handle.aclose()
    finally:
        await manager.aclose()


@pytest.mark.parametrize("done", ["missing", "raises", "running", "finished"])
async def test_invalid_state_waits_for_the_exit_pump_only_on_a_finished_call(
    monkeypatch: pytest.MonkeyPatch, done: str
) -> None:
    from unittest.mock import AsyncMock, Mock

    from hedra.sandbox_stream import process

    call = Mock(spec=[])
    if done != "missing":
        call.done = Mock(return_value=done == "finished", side_effect=RuntimeError() if done == "raises" else None)
    pump = Mock()
    pump.done.return_value = False
    wait = AsyncMock()
    monkeypatch.setattr(process.asyncio, "wait", wait)
    await process._await_exit_frame(pump, call, asyncio.InvalidStateError())
    if done == "finished":
        wait.assert_awaited_once_with({pump}, timeout=process._EXIT_FRAME_GRACE_SECONDS)
    else:
        wait.assert_not_awaited()


async def test_fs_write_retries_an_unavailable_status_until_the_broker_answers() -> None:
    from unittest.mock import AsyncMock, Mock

    from hedra.sandbox_stream.filesystem import AsyncSandboxFilesystem

    call = Mock()
    call.code = AsyncMock(side_effect=[None, grpc.StatusCode.PERMISSION_DENIED])
    call.details = AsyncMock(side_effect=["", "policy"])
    call.trailing_metadata = AsyncMock(return_value=())
    result = await AsyncSandboxFilesystem._settled_write_status(call, asyncio.InvalidStateError(), None)
    assert result == (grpc.StatusCode.PERMISSION_DENIED, "policy", ())
    assert call.code.await_count == 2


async def test_fs_write_status_read_cancels_a_stuck_broker_at_its_deadline() -> None:
    from hedra.sandbox_stream.filesystem import AsyncSandboxFilesystem

    cancelled = asyncio.Event()

    class Call:
        async def code(self) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    # The outer bound also makes a regression that drops the inner timeout fail promptly.
    result = await asyncio.wait_for(AsyncSandboxFilesystem._read_call_status(Call(), 0.02), timeout=2)
    assert result == (None, "", None)
    assert cancelled.is_set()


async def _collect(tty: Any) -> list[bytes]:
    return [chunk async for chunk in tty.read_output()]


class _RunningCall(_ScriptedCall):
    """A call still running whose writes raise InvalidStateError (stdin was half-closed underneath)."""

    def __init__(self) -> None:
        super().__init__(write_error=asyncio.InvalidStateError("done_writing was called"))


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_n5_exitwrite_a_local_stdin_error_on_a_running_call_does_not_wait(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_RunningCall())
    try:
        handle = await _start(AsyncSandboxStream(manager, f"sb_running_{kind}"), kind)
        t0 = time.monotonic()
        with pytest.raises(SandboxStreamError) as err:
            await _write(handle, kind, b"x")
        assert err.value.code == "failed_precondition" and "stdin already closed" in err.value.message
        assert time.monotonic() - t0 < 0.5, "waited for an exit frame on a call that is still running"
        await _close(handle, kind)
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ N6-queue: TTY read-ahead backpressure


class _FloodCall(_ScriptedCall):
    """``chunks`` numbered output frames (endless if None), then exit 7 and EOF; counts frames read."""

    def __init__(self, chunks: int | None) -> None:
        super().__init__()
        self.chunks = chunks
        self.reads = 0

    async def read(self) -> Any:
        await asyncio.sleep(0)
        if self.cancelled.is_set():
            return grpc.aio.EOF
        self.reads += 1
        if self.chunks is None or self.reads <= self.chunks:
            chunk = b"%d," % self.reads
            return session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=chunk))
        if self.reads == self.chunks + 1:
            return session_pb2.ExecServerFrame(exit_code=7)
        return grpc.aio.EOF


def _numbered(count: int) -> list[bytes]:
    return [b"%d," % n for n in range(1, count + 1)]


async def test_unread_tty_backpressure_and_close(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Five two-byte frames fill the budget including their queue overhead.
    budget = 5 * (2 + 64)
    monkeypatch.setattr("hedra.sandbox_stream.stream._TTY_READ_AHEAD_BYTES", budget)
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    flood = _FloodCall(None)
    calls.append(flood)
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_flood"), "tty")
        await _until(lambda: tty._buffered_bytes == budget)
        assert flood.reads == 5
        assert await anext(tty.read_output()) == b"1,"
        await _until(lambda: tty._buffered_bytes == budget)
        assert flood.reads == 6
        await asyncio.wait_for(tty.aclose(), timeout=5.0)
        assert tty._pump_task.done()
        assert await asyncio.wait_for(_collect(tty), timeout=5.0) == _numbered(6)[1:]
        assert tty._buffered_bytes == 0
    finally:
        await manager.aclose()


async def test_unread_tty_deadline_still_fires_under_backpressure(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Five two-byte frames fill the budget including their queue overhead.
    budget = 5 * (2 + 64)
    monkeypatch.setattr("hedra.sandbox_stream.stream._TTY_READ_AHEAD_BYTES", budget)
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_FloodCall(None))
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_timeout"), "tty", timeout=1)
        await asyncio.wait_for(tty._pump_task, 5.0)
        assert tty.exit_code == 124
        assert await _collect(tty) == _numbered(5)
        await tty.aclose()
    finally:
        await manager.aclose()


async def test_tty_records_exit_before_slow_readers_drain_many_short_frames(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_FloodCall(200))
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_full"), "tty", timeout=5)
        await asyncio.wait_for(tty._pump_task, 3.0)
        assert tty.exit_code == 7
        readers = await asyncio.wait_for(asyncio.gather(_collect(tty), _collect(tty)), 5.0)
        assert sorted(readers[0] + readers[1]) == sorted(_numbered(200))
        await tty.aclose()
    finally:
        await manager.aclose()


async def test_two_waiting_tty_readers_both_finish_after_exit(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    call = _LateExitCall()
    calls.append(call)
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_readers"), "tty")
        readers = [asyncio.create_task(_collect(tty)) for _ in range(2)]
        await _until(lambda: len(call.pending) == 1 and tty._output_q.empty())
        assert not any(reader.done() for reader in readers)
        call.write_failed.set()
        left, right = await asyncio.wait_for(asyncio.gather(*readers), 5.0)
        assert left + right == [b"out"]
        assert tty.exit_code == 7
        await tty.aclose()
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ TTY: second read_output, aclose awaits the pump


async def test_tty_a_second_read_output_raises_the_sessions_error_again(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_ScriptedCall(read_error=_rpc_error(grpc.StatusCode.PERMISSION_DENIED, "no")))
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_tty_second_read"), "tty")
        for _ in range(2):
            with pytest.raises(SandboxStreamError) as err:
                await asyncio.wait_for(_collect(tty), timeout=5.0)
            assert err.value.code == "permission_denied"
        await tty.aclose()
    finally:
        await manager.aclose()


async def test_tty_aclose_returns_only_once_the_read_ahead_has_stopped(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_ScriptedCall())
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_tty_aclose_waits"), "tty")
        await asyncio.sleep(0.05)  # the read-ahead is now waiting on a read
        assert not tty._pump_task.done()
        await tty.aclose()
        assert tty._pump_task.done()
        await tty.aclose()  # idempotent
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ N6-fswrite


class _LateStatusCall(_ScriptedCall):
    """Data writes fail with grpc.aio's failed-write INTERNAL; the broker's status lands ``delay`` later."""

    def __init__(self, code: Any, delay: float = 0.1) -> None:
        super().__init__(write_error=_rpc_error(grpc.StatusCode.INTERNAL, _CORE_WRITE_FAILURE_DETAILS))
        self.real_code = code
        self.delay = delay
        self.failed_at: float | None = None

    def _landed(self) -> bool:
        return self.failed_at is not None and time.monotonic() - self.failed_at >= self.delay

    async def write(self, frame: Any) -> None:
        self.frames.append(frame)
        if len(self.frames) > 1:
            if self.failed_at is None:
                self.failed_at = time.monotonic()
            assert self.write_error is not None
            raise self.write_error

    async def code(self) -> Any:
        return self.real_code if self._landed() else grpc.StatusCode.INTERNAL

    async def details(self) -> str:
        return "refused" if self._landed() else _CORE_WRITE_FAILURE_DETAILS

    def done(self) -> bool:
        return True


def _written(size: int) -> _ScriptedCall:
    ok = _ScriptedCall()
    ok.response = session_pb2.FsWriteResponse(bytes_written=size)
    return ok


async def test_n6_fswrite_a_status_that_lands_after_the_failed_write_is_reported(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, dropped, new_manager = scripted
    manager = new_manager()
    fs = AsyncSandboxStream(manager, "sb_fswrite_late").fs
    data = b"y" * (1024 * 1024)
    try:
        calls.append(_LateStatusCall(grpc.StatusCode.PERMISSION_DENIED))
        with pytest.raises(SandboxStreamError) as denied:
            await fs.write_bytes("/data/late.bin", data)
        assert denied.value.code == "permission_denied", denied.value

        # A late UNAUTHENTICATED is retried with a fresh token (a plain write starts over safely).
        calls.extend([_LateStatusCall(grpc.StatusCode.UNAUTHENTICATED), _written(len(data))])
        info = await fs.write_bytes("/data/late.bin", data)
        assert info.size == len(data) and dropped == ["tok-1"]
    finally:
        await manager.aclose()


async def test_n6_fswrite_an_append_that_may_have_written_data_is_not_retried(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, dropped, new_manager = scripted
    manager = new_manager()
    fs = AsyncSandboxStream(manager, "sb_fswrite_append").fs
    data = b"z" * (1024 * 1024)
    try:
        expired = _LateStatusCall(grpc.StatusCode.UNAUTHENTICATED)
        calls.append(expired)
        with pytest.raises(SandboxStreamError) as err:
            await fs.write_bytes("/data/log.txt", data, append=True)
        assert err.value.code == "unauthenticated" and "not retried" in err.value.message, err.value
        assert dropped == ["tok-1"], "the expired token is still dropped for the next call"

        # Refused on the header, before any data was sent: the append is retried.
        calls.extend(
            [_ScriptedCall(start_error=_rpc_error(grpc.StatusCode.UNAUTHENTICATED, "expired")), _written(len(data))]
        )
        info = await fs.write_bytes("/data/log.txt", data, append=True)
        assert info.size == len(data)
        assert len(calls) == 3
    finally:
        await manager.aclose()


class _DelayedStatusCall(_ScriptedCall):
    def __init__(self, *, hang: bool) -> None:
        super().__init__(write_error=asyncio.InvalidStateError("RPC already finished"))
        self.hang = hang
        self.polls = 0

    async def code(self) -> Any:
        self.polls += 1
        if self.hang:
            await asyncio.Event().wait()
        return None if self.polls == 1 else grpc.StatusCode.PERMISSION_DENIED


@pytest.mark.parametrize("hang", [False, True])
async def test_fswrite_waits_for_late_refusal_but_bounds_status_read(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
    hang: bool,
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    call = _DelayedStatusCall(hang=hang)
    calls.append(call)
    try:
        fs = AsyncSandboxStream(manager, "sb_status").fs
        with pytest.raises(SandboxStreamError) as err:
            await asyncio.wait_for(fs.write_bytes("/data/p.bin", b"payload"), 5)
        assert err.value.code == ("internal" if hang else "permission_denied")
        assert call.polls == (1 if hang else 2)
    finally:
        await manager.aclose()


@pytest.mark.parametrize("status", ["none", "ok"])
async def test_n6_fswrite_no_status_or_ok_after_a_failed_write_is_reported_as_partly_written(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], status: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    fs = AsyncSandboxStream(manager, f"sb_fswrite_{status}").fs
    try:
        call = _ScriptedCall(write_error=asyncio.InvalidStateError("RPC already finished"))
        call.status_code = None if status == "none" else grpc.StatusCode.OK
        calls.append(call)
        t0 = time.monotonic()
        with pytest.raises(SandboxStreamError) as err:
            await fs.write_bytes("/data/p.bin", b"p" * 1024)
        assert err.value.code == "internal" and "partly written" in err.value.message, err.value
        # An OK status is final; only a missing one is waited on (briefly).
        assert time.monotonic() - t0 < (0.5 if status == "ok" else 3.0)
    finally:
        await manager.aclose()


# ------------------------------------------------------------------ N6-trap: signals during either rename step


def _slow_mv(bin_dir: Path, mark: Path, step: str, real_mv: list[str]) -> str:
    """An ``mv`` whose first call for ``step`` (the staging or final move) stalls before completing or failing."""
    bin_dir.mkdir()
    match = "*:*.hedra-rename-*" if step != "final" else "*.hedra-rename-*:*"
    script = bin_dir / "mv"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ ! -e "$MARK" ]; then case "$3:$4" in {match}) : > "$MARK"; : > "$MARK.ready"; sleep 1 ;; esac; fi\n'
        + ("rc=1\n" if step == "not-moved" else f'{" ".join(real_mv)} "$@"; rc=$?\n')
        + 'if [ -e "$MARK.ready" ]; then : > "$MARK.done"; fi\n'
        "exit $rc\n"
    )
    script.chmod(0o755)
    return str(bin_dir)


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
@pytest.mark.parametrize("step", ["not-moved", "staging", "final"])
def test_n6_trap_sigterm_during_either_step_restores_both_paths_or_completes(
    tmp_path: Path, shell: list[str], step: str
) -> None:
    work = tmp_path / "w"
    work.mkdir()
    src, link, real = _dir_link_case(work)
    mark = tmp_path / "mark"
    if shell[0] == "busybox":
        applets = busybox_bin_dir(tmp_path)
        real_mv = [str(shutil.which("busybox")), "mv"]
        path = f"{_slow_mv(tmp_path / 'slow', mark, step, real_mv)}{os.pathsep}{applets}"
    else:
        gnu_mv = shutil.which("mv")
        assert gnu_mv is not None
        path = _slow_mv(tmp_path / "slow", mark, step, [gnu_mv])
    env = dict(os.environ)
    env["PATH"] = f"{path}{os.pathsep}{env.get('PATH', '')}"
    env["MARK"] = str(mark)
    probe = subprocess.run([*shell, "-c", "command -v mv"], env=env, capture_output=True, text=True)
    if shell[0] == "busybox" and not probe.stdout.strip().startswith(str(tmp_path / "slow")):
        pytest.skip("this busybox runs its own mv applet before PATH, so mv can't be slowed down")

    proc = subprocess.Popen([*shell, "-c", _RENAME_SCRIPT, "hedra-rename", str(src), str(link)], env=env)
    deadline = time.monotonic() + 10.0
    while not (tmp_path / "mark.ready").exists():
        assert time.monotonic() < deadline and proc.poll() is None, f"the {step} step never started"
        time.sleep(0.01)
    proc.terminate()  # SIGTERM to the shell only: the slowed mv still finishes
    rc = proc.wait(10.0)
    while not (tmp_path / "mark.done").exists():
        assert time.monotonic() < deadline + 10.0, "the slowed mv never finished"
        time.sleep(0.01)
    if step != "final":
        assert rc == 1
        _assert_both_paths_back(work, src, link, real)
    else:
        assert rc == 0, "the move had finished: the trap must report success"
        assert not link.is_symlink() and (link / "f").read_bytes() == b"s"
        assert not src.exists() and list(real.iterdir()) == []
        assert not any(p.name.startswith(".hedra-rename-") for p in work.iterdir())


def test_rename_docstring_says_a_cancelled_call_can_leave_the_staging_entry() -> None:
    from hedra.sandbox_stream.filesystem import AsyncSandboxFilesystem

    doc = " ".join((AsyncSandboxFilesystem.rename.__doc__ or "").split())
    assert "cancelled or times out" in doc and "SIGKILL" in doc


# ------------------------------------------------------------------ .dockerignore patterns BuildKit refuses


def test_dockerignore_patterns_buildkit_refuses_raise_and_the_rest_are_kept(tmp_path: Path) -> None:
    # Verdicts of moby/patternmatcher v0.6.1 (Go 1.27) for these cleaned patterns.
    refused = ["x/[", "w[a/", "q[]]z", "*.py[", "a*[", "[a-]", "a\\", "[^]", "logs/*.[ch", "a\\q", "a*{2}", "**/*["]
    accepted = ["x/[a-z]", "k[a-z/]y", "[!x]", "a]b", "[\\]]", "a\\[b", "a{2}", "x|y", "!keep"]
    accepted.extend([r"*[\x{10FFFF}]", r"*[\x{000010ffff}]", r"*[\x{0}]"])
    refused.extend([r"*[\x{110000}]", r"*[\x{0000110000}]", r"*[\x{}]"])
    for pattern in refused:
        assert not _buildkit_accepts_pattern(pattern), pattern
    for pattern in accepted:
        assert _buildkit_accepts_pattern(pattern.lstrip("!")), pattern

    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n")
    for line in ["!", "! ", "!/", "!//", "./!", "! /", "/!"]:
        (ctx / ".dockerignore").write_text(f"{line}\n")
        with pytest.raises(ValueError, match="illegal exclusion pattern"):
            _pack_build_context(str(ctx))
    for line in ["x/[", "!w[a/", "  q[]]z  ", r"*[\x{110000}]", r"*[\x{FFFFFFFFFFFFFFFFFFFF}]"]:
        (ctx / ".dockerignore").write_text(f"node_modules\n{line}\n")
        with pytest.raises(ValueError) as err:
            _pack_build_context(str(ctx))
        assert "syntax error in pattern" in str(err.value) and repr(line.strip()) in str(err.value)

    (ctx / ".dockerignore").write_text("\n".join([*accepted, "!./"]) + "\n# x/[ in a comment is fine\n")
    _pack_build_context(str(ctx))


# ------------------------------------------------------------------ N2-cache: the evicted client's own HTTP client


def test_n2_cache_an_evicted_clients_http_client_closes_with_its_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setattr(sync_mod, "_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE", 1)

    def sync_http(client: Hedra) -> httpx.Client:
        return client._client_wrapper.httpx_client.httpx_client  # type: ignore[no-any-return]

    def wait_closed(http: httpx.Client, what: str) -> None:
        deadline = time.monotonic() + 10.0
        while not http.is_closed and time.monotonic() < deadline:
            gc.collect()
            time.sleep(0.02)
        assert http.is_closed, what

    # Evicted with a runner: the runner's close also closes the client's HTTP client.
    monkeypatch.setenv("HEDRA_API_KEY", "key-http-a")
    c0 = sync_mod._resolve_sync_client(None)
    r0, _ = c0._get_sandbox_sync_bridge()
    http0 = sync_http(c0)
    monkeypatch.setenv("HEDRA_API_KEY", "key-http-b")
    c1 = sync_mod._resolve_sync_client(None)
    assert not http0.is_closed, "a client still referenced keeps its HTTP client"
    del c0
    wait_closed(http0, "the evicted runner closed without closing the client's HTTP client")
    assert r0._closed

    # Evicted before its first sandbox call, then used: the later runner closes it.
    http1 = sync_http(c1)
    monkeypatch.setenv("HEDRA_API_KEY", "key-http-c")
    c2 = sync_mod._resolve_sync_client(None)
    r1, _ = c1._get_sandbox_sync_bridge()
    assert r1.run(asyncio.sleep(0, result=1)) == 1
    del c1
    wait_closed(http1, "a runner made after the eviction did not close the client's HTTP client")
    assert r1._closed

    # Evicted and never used for a sandbox: collecting the client closes it.
    http2 = sync_http(c2)
    monkeypatch.setenv("HEDRA_API_KEY", "key-http-d")
    c3 = sync_mod._resolve_sync_client(None)
    del c2
    wait_closed(http2, "an evicted client without a runner kept its HTTP client open")
    sync_mod._close_evicted_default_sync_client(c3, same_pid=True)


# ------------------------------------------------------------------ _extract_tar: EMLINK / EXDEV


@pytest.mark.parametrize("errno_value", [errno.EMLINK, errno.EXDEV])
def test_extract_tar_a_hard_link_the_filesystem_cannot_make_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, errno_value: int
) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"a"))
        hard = tarfile.TarInfo("b.txt")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "a.txt"
        tf.addfile(hard)
    buf.seek(0)

    def failing_link(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno_value, os.strerror(errno_value))

    monkeypatch.setattr(os, "link", failing_link)
    with pytest.raises(SandboxStreamError) as err:
        _extract_tar(buf, str(tmp_path), ".", ".", umask=0o022)  # type: ignore[arg-type]
    assert err.value.code == "invalid_argument" and "not linkable" in err.value.message
    assert os.strerror(errno_value) in err.value.message


# ------------------------------------------------------------------ A write after the exit frame, call still open


class _ExitedButOpenCall(_ScriptedCall):
    """Output and exit 7, then the call stays open: writes still succeed, as before its status lands."""

    def __init__(self) -> None:
        super().__init__()
        self.pending = [
            session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"out")),
            session_pb2.ExecServerFrame(exit_code=7),
        ]

    async def read(self) -> Any:
        await asyncio.sleep(0)
        if self.pending:
            return self.pending.pop(0)
        await self.cancelled.wait()
        return grpc.aio.EOF


@pytest.mark.parametrize("kind", ["spawn", "tty"])
async def test_a_write_after_the_exit_frame_is_refused_even_if_the_call_accepts_it(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]], kind: str
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    call = _ExitedButOpenCall()
    calls.append(call)
    try:
        handle = await _start(AsyncSandboxStream(manager, f"sb_exited_open_{kind}"), kind)
        await _until(lambda: (handle.returncode if kind == "spawn" else handle.exit_code) == 7)
        with pytest.raises(SandboxStreamError) as err:
            await _write(handle, kind, b"late")
        assert err.value.code == "failed_precondition" and "already exited" in err.value.message
        assert len(call.frames) == 1, "nothing but the start frame was sent"
        await _close(handle, kind)
    finally:
        await manager.aclose()


async def test_two_tty_readers_share_output_and_both_observe_eof(
    scripted: tuple[list[_ScriptedCall], list[str], Callable[[], AsyncSandboxSessionManager]],
) -> None:
    calls, _dropped, new_manager = scripted
    manager = new_manager()
    calls.append(_FloodCall(32))
    try:
        tty = await _start(AsyncSandboxStream(manager, "sb_two_readers"), "tty")
        left, right = await asyncio.wait_for(asyncio.gather(_collect(tty), _collect(tty)), timeout=5.0)
        assert sorted(left + right) == sorted(_numbered(32))
        assert tty.exit_code == 7
        assert tty._buffered_bytes == 0
    finally:
        await manager.aclose()
