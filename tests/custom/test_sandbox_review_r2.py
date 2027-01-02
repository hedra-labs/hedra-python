"""Regression and mutation-killing tests for Round-2 sandbox review items.

Covers:
- Create recovery (R1r, R2r, N-C2, N-C3, R3r) + all is_uncertain_post arms & shield/error notes
- Shared default sync client (N-F2, N-C4) & fork safety (R25r)
- 1 h idle default (N-A3) & forwarding on all 7 create entry points
- Feature-disabled 404 / shadowed list routes -> unimplemented (R30)
- Volume list_files prefix/after pagination & non-recursive filtering (R24)
- Docker-semantics .dockerignore & COPY '$' refusal (R21)
- Bounded blob transfer staging & _MAX_BLOB_TRANSFER_BYTES cap fallback (R14)
- Filesystem rename onto dir, missing src parent dir, stat error swallowing (N-F6, R27r)
- exec_tty write-before-read auth invalidation & write-after-deadline mapping (R12)
- Process/stream nits (grace >= 2.0, late EOF after exit frame, builtin TimeoutError,
  older-supervisor timeout_seconds unsupported fallback, stacklevel, long-poll timeout)
- Mutation-test gap closures (R31, R16, R19, R10, R28 -z, leaf symlink O_EXCL|O_NOFOLLOW +
  _replace_non_dir, non-GNU cp_from on Linux CI, terminate 403/409, close_sandbox_streams
  on_close, injected-client R20/R23 list).
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import os
import queue
import tarfile
import threading
import time
import warnings
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

import hedra.sandbox_stream.sandbox as sandbox_mod
import hedra.sandbox_stream.session as session_mod
import hedra.sandbox_stream.stream as stream_mod
import hedra.sandbox_stream.sync as sync_mod
from hedra import AsyncHedra, AsyncSandbox, Hedra, Image, Sandbox, SyncSandbox, Volume
from hedra.sandbox_stream import (
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    SandboxSnapshot,
    SandboxStreamError,
    SandboxUnreachableError,
    SessionCredentials,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.image import _pack_build_context
from hedra.sandbox_stream.process import _client_exec_deadline
from hedra.sandbox_stream.stream import _DOWNLOAD_SCRIPT_GZ, _extract_tar, _QueueReader


async def _wait_rpc_done(call: Any) -> None:
    """Wait until the broker has ended ``call``, so the next client write fails for certain."""
    deadline = time.monotonic() + 5.0
    while not call.done():
        assert time.monotonic() < deadline, "the RPC did not finish"
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------ 1. Create recovery (R1r, R2r, N-C2, N-C3, R3r)


async def test_r1r_in_progress_budget_starts_at_first_409_and_honors_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1r: budget starts on first 409 in-progress (not before POST #1) and honors Retry-After."""
    # Backoff floor is 0.25 -> 0.5 -> 1.0 (= 1.75s total across 3 in-progress retries).
    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 2.5)
    attempts = 0
    seen_keys: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_keys.append(request.headers["Idempotency-Key"])
        if attempts == 1:
            # First POST takes LONGER than a short window (simulating 30s up_window -> 503).
            await asyncio.sleep(0.15)
            return httpx.Response(
                503,
                headers={"Retry-After": "0.02"},
                json={"error": {"code": "UNAVAILABLE", "message": "retry with same Idempotency-Key"}},
            )
        if attempts in (2, 3, 4):
            return httpx.Response(
                409,
                headers={"Retry-After": "0.03"},
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "sandbox creation in progress"}},
            )
        return httpx.Response(201, json={"id": "sb_r1r_ok", "name": "ok", "status": "active"})

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sb = await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert sb.id == "sb_r1r_ok"
    assert attempts == 5
    assert len(set(seen_keys)) == 1

    # When 409 in-progress outlasts the entire budget, error keeps idempotency_key in details.
    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 0.08)
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 0.06)

    async def always_409(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            headers={"Retry-After": "0.02"},
            json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "still creating"}},
        )

    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(always_409)),
    )
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(client2, image="python:3.12-slim", wait=False, idempotency_key="caller-k1")
    assert exc_info.value.code == "already_in_progress"
    assert exc_info.value.details.get("idempotency_key") == "caller-k1"


async def test_r2r_cancel_mid_post_recovery_handles_409_503_and_unreachable_past_5_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2r: recovery is time-bounded (not capped at 5 attempts), survives 409 + 503 + unreachable."""
    # Backoff floor is 0.15 -> 0.3 -> 0.6 -> 1.2 -> 2.0 -> 2.0 (= 6.25s for 7 replay attempts). The
    # budget leaves room for a loaded machine; the test ends at the 7th attempt either way.
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 30.0)
    post_started = asyncio.Event()
    stopped_ids: list[str] = []
    seen_keys: list[str] = []
    replay_attempts = 0
    post_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count, replay_attempts
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            post_count += 1
            seen_keys.append(request.headers["Idempotency-Key"])
            if post_count == 1:
                post_started.set()
                await asyncio.sleep(10.0)
            replay_attempts += 1
            # Real server behavior: answers 409 in-progress while POST #1's up window runs,
            # plus a 503 burst and an unreachable error, across > 5 replays before committing!
            if replay_attempts in (1, 2, 3):
                return httpx.Response(
                    409,
                    headers={"Retry-After": "0.02"},
                    json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}},
                )
            if replay_attempts in (4, 5):
                return httpx.Response(
                    503,
                    headers={"Retry-After": "0.02"},
                    json={"error": {"code": "UNAVAILABLE", "message": "burst"}},
                )
            if replay_attempts == 6:
                raise httpx.ReadTimeout("transient read timeout during recovery")
            return httpx.Response(201, json={"id": "sb_r2r_leaked", "name": "slow", "status": "active"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_r2r_leaked/stop":
            stopped_ids.append("sb_r2r_leaked")
            return httpx.Response(200, json={"id": "sb_r2r_leaked", "name": "slow", "status": "ended"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    caught_cancel: list[asyncio.CancelledError] = []

    async def _run() -> AsyncSandbox:
        try:
            return await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
        except asyncio.CancelledError as ce:
            caught_cancel.append(ce)
            raise

    task = asyncio.create_task(_run())
    await asyncio.wait_for(post_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert replay_attempts == 7  # > old 5-attempt cap!
    assert len(set(seen_keys)) == 1
    assert stopped_ids == ["sb_r2r_leaked"]
    assert len(caught_cancel) == 1
    assert getattr(caught_cancel[0], "idempotency_key", None) == seen_keys[0]
    assert getattr(caught_cancel[0], "sandbox_id", None) == "sb_r2r_leaked"
    notes = getattr(caught_cancel[0], "__notes__", [])
    assert any("sb_r2r_leaked" in n and seen_keys[0] in n for n in notes)


async def test_nc2_unsent_errors_never_replay_and_all_uncertain_arms_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N-C2 + T1 mutation gaps: ConnectError/ConnectTimeout/PoolTimeout never replay;
    ReadTimeout, 5xx, and earlier-502-then-ConnectError DO recover and attach details.
    """
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 1.0)

    # 1. Unsent errors (ConnectError, ConnectTimeout, PoolTimeout) must NOT trigger recovery replay!
    for exc_factory in (
        lambda: httpx.ConnectError("connection refused"),
        lambda: httpx.ConnectTimeout("connect timed out"),
        lambda: httpx.PoolTimeout("pool exhausted"),
    ):
        calls = 0

        def unsent_handler(request: httpx.Request, _factory: Any = exc_factory) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise _factory()

        client = AsyncHedra(
            api_key="test-key",
            max_retries=0,
            httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(unsent_handler)),
        )
        with pytest.raises(SandboxUnreachableError) as exc_info:
            await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
        assert calls == 1, f"unsent error must not replay POST; got {calls} calls"
        assert "idempotency_key" in exc_info.value.details

    # 2. ReadTimeout IS uncertain -> triggers recovery and stops leaked sandbox
    rt_calls = 0
    rt_stopped: list[str] = []

    def rt_handler(request: httpx.Request) -> httpx.Response:
        nonlocal rt_calls
        if request.url.path == "/v3/sandboxes":
            rt_calls += 1
            if rt_calls == 1:
                raise httpx.ReadTimeout("timed out reading response")
            return httpx.Response(201, json={"id": "sb_rt", "name": "rt", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_rt/stop":
            rt_stopped.append("sb_rt")
            return httpx.Response(200, json={"id": "sb_rt", "name": "rt", "status": "ended"})
        raise AssertionError(request.url)

    rt_client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(rt_handler)),
    )
    with pytest.raises(SandboxUnreachableError) as rt_exc:
        await AsyncSandbox.create(rt_client, image="python:3.12-slim", wait=False)
    assert rt_stopped == ["sb_rt"]
    assert rt_exc.value.details.get("sandbox_id") == "sb_rt"
    assert "idempotency_key" in rt_exc.value.details

    # 3. A bare 5xx (a load balancer's 503, no API error envelope) IS uncertain -> triggers
    # recovery and stops the leaked sandbox. An enveloped 503 is the API's own refusal, which
    # released the key (test_n2_429_enveloped_503_refusal_skips_recovery_but_bare_503_recovers).
    s503_calls = 0
    s503_stopped: list[str] = []

    def s503_handler(request: httpx.Request) -> httpx.Response:
        nonlocal s503_calls
        if request.url.path == "/v3/sandboxes":
            s503_calls += 1
            if s503_calls == 1:
                return httpx.Response(503, text="upstream connect error or disconnect/reset before headers")
            return httpx.Response(201, json={"id": "sb_503", "name": "s", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_503/stop":
            s503_stopped.append("sb_503")
            return httpx.Response(200, json={"id": "sb_503", "name": "s", "status": "ended"})
        raise AssertionError(request.url)

    s503_client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(s503_handler)),
    )
    with pytest.raises(SandboxStreamError) as s503_exc:
        await AsyncSandbox.create(s503_client, image="python:3.12-slim", wait=False)
    assert s503_stopped == ["sb_503"]
    assert s503_exc.value.details.get("sandbox_id") == "sb_503"
    assert "idempotency_key" in s503_exc.value.details

    # 4. Attempt 1 returns 502, retries 2 & 3 hit ConnectError -> ever_uncertain=True -> recovery STILL runs!
    multi_calls = 0
    multi_stopped: list[str] = []

    def multi_handler(request: httpx.Request) -> httpx.Response:
        nonlocal multi_calls
        if request.url.path == "/v3/sandboxes":
            multi_calls += 1
            if multi_calls == 1:
                return httpx.Response(
                    502, headers={"Retry-After": "0.01"}, json={"error": {"code": "INTERNAL", "message": "bad gateway"}}
                )
            if multi_calls in (2, 3):
                raise httpx.ConnectError("LB restarting")
            return httpx.Response(201, json={"id": "sb_multi", "name": "m", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_multi/stop":
            multi_stopped.append("sb_multi")
            return httpx.Response(200, json={"id": "sb_multi", "name": "m", "status": "ended"})
        raise AssertionError(request.url)

    multi_client = AsyncHedra(
        api_key="test-key",
        max_retries=2,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(multi_handler)),
    )
    with pytest.raises(SandboxUnreachableError) as multi_exc:
        await AsyncSandbox.create(multi_client, image="python:3.12-slim", wait=False)
    assert multi_stopped == ["sb_multi"]
    assert multi_exc.value.details.get("sandbox_id") == "sb_multi"
    assert "idempotency_key" in multi_exc.value.details


async def test_nc3_caller_supplied_idempotency_key_never_stops_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N-C3: when caller passes idempotency_key, recovery reports sandbox_id without calling /stop."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 1.0)
    post_calls = 0
    stopped_ids: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            post_calls += 1
            assert request.headers["Idempotency-Key"] == "job-42"
            if post_calls == 1:
                raise httpx.ReadTimeout("timed out reading reply")
            return httpx.Response(201, json={"id": "sb_worker_a", "name": "a", "status": "active"})
        if request.url.path.endswith("/stop"):
            stopped_ids.append(request.url.path)
            return httpx.Response(200, json={})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(SandboxUnreachableError) as exc_info:
        await AsyncSandbox.create(client, image="python:3.12-slim", idempotency_key="job-42", wait=False)
    assert stopped_ids == [], "must NEVER stop a sandbox recovered through a caller-supplied Idempotency-Key"
    assert exc_info.value.details.get("idempotency_key") == "job-42"
    assert exc_info.value.details.get("sandbox_id") == "sb_worker_a"


async def test_create_double_cancel_shield_keeps_cleanup_running_and_aclose_awaits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 mutation gap: asyncio.shield prevents a second cancel from aborting terminate/recovery."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 2.0)
    stop_started = asyncio.Event()
    stop_finished = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_shield", "name": "s", "status": "starting"})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sb_shield":
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"id": "sb_shield", "name": "s", "status": "starting"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_shield/stop":
            stop_started.set()
            await asyncio.sleep(0.15)
            stop_finished.set()
            return httpx.Response(200, json={"id": "sb_shield", "name": "s", "status": "ended"})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    caught_cancel: list[asyncio.CancelledError] = []

    async def _run() -> AsyncSandbox:
        try:
            return await AsyncSandbox.create(client, image="python:3.12-slim", wait=True, probe_exec=False)
        except asyncio.CancelledError as ce:
            caught_cancel.append(ce)
            raise

    task = asyncio.create_task(_run())
    await asyncio.sleep(0.05)
    # First cancel triggers shielded sandbox.terminate()
    task.cancel()
    await asyncio.wait_for(stop_started.wait(), timeout=2.0)
    # Second cancel arrives WHILE terminate() is running!
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Cleanup error attached because second cancel broke out of shield wait,
    # YET shielded terminate task MUST keep running and aclose_sandbox_streams awaits it!
    assert len(caught_cancel) == 1
    assert getattr(caught_cancel[0], "sandbox_id", None) == "sb_shield"
    assert getattr(caught_cancel[0], "cleanup_error", None) is not None
    await client.aclose_sandbox_streams()
    assert stop_finished.is_set(), "shielded terminate must finish despite double cancel"


def test_r3r_sync_keyboard_interrupt_on_real_create_copies_attrs_and_warns_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3r + T1: real SyncSandbox.create() under KeyboardInterrupt copies key/sandbox_id & warns on timeout."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 1.5)
    monkeypatch.setattr(sync_mod, "_SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS", 2.0)

    post_started = threading.Event()
    stopped_ids: list[str] = []
    post_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            post_count += 1
            if post_count == 1:
                post_started.set()
                await asyncio.sleep(10.0)
            return httpx.Response(201, json={"id": "sb_sync_kb", "name": "kb", "status": "active"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_sync_kb/stop":
            stopped_ids.append("sb_sync_kb")
            return httpx.Response(200, json={"id": "sb_sync_kb", "name": "kb", "status": "ended"})
        raise AssertionError(request.url)

    async_backend = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    client = Hedra(api_key="test-key", sandbox_async_client=async_backend)
    orig_rc = asyncio.run_coroutine_threadsafe

    def interrupting_rc(coro: Any, loop: Any) -> Any:
        fut = orig_rc(coro, loop)

        class _KBIFuture:
            def result(self, timeout: float | None = None) -> Any:
                assert post_started.wait(timeout=3.0)
                raise KeyboardInterrupt()

            def cancel(self) -> bool:
                return fut.cancel()

        return _KBIFuture()

    try:
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", interrupting_rc)
        with pytest.raises(KeyboardInterrupt) as kb_info:
            SyncSandbox.create(client, image="python:3.12-slim", idempotency_key=None, wait=False)
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", orig_rc)

        assert stopped_ids == ["sb_sync_kb"]
        assert getattr(kb_info.value, "sandbox_id", None) == "sb_sync_kb"
        assert getattr(kb_info.value, "idempotency_key", None) is not None
    finally:
        client.close_sandbox_streams()

    # Case 2: wait timeout emits RuntimeWarning containing the idempotency_key
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(sync_mod, "_SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS", 0.05)
    post_started2 = threading.Event()

    async def slow_recovery_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            if not post_started2.is_set():
                post_started2.set()
                await asyncio.sleep(10.0)
            await asyncio.sleep(0.5)
            return httpx.Response(409, json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "in progress"}})
        return httpx.Response(200, json={})

    async_backend2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(slow_recovery_handler)),
    )
    client2 = Hedra(api_key="test-key", sandbox_async_client=async_backend2)

    def interrupting_rc2(coro: Any, loop: Any) -> Any:
        fut = orig_rc(coro, loop)

        class _KBIFuture2:
            def result(self, timeout: float | None = None) -> Any:
                assert post_started2.wait(timeout=3.0)
                raise KeyboardInterrupt()

            def cancel(self) -> bool:
                return fut.cancel()

        return _KBIFuture2()

    try:
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", interrupting_rc2)
        with pytest.warns(RuntimeWarning, match="idempotency_key=sync-warn-key"):
            with pytest.raises(KeyboardInterrupt) as kb_info2:
                SyncSandbox.create(client2, image="python:3.12-slim", idempotency_key="sync-warn-key", wait=False)
        assert getattr(kb_info2.value, "idempotency_key", None) == "sync-warn-key"
    finally:
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", orig_rc)
        client2.close_sandbox_streams()


# ------------------------------------------------------------------ 2. Shared default sync client & fork safety (N-F2, N-C4, R25r)


def test_nf2_close_unblocks_other_threads_and_stops_sandbox_and_default_close_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N-F2: close_sandbox_streams cancels pending tasks cleanly (no hang + /stop runs);
    closing the shared default client from a handle is a safe no-op.
    """
    waiting_started = threading.Event()
    stopped = threading.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_nf2", "name": "nf2", "status": "starting"})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sb_nf2":
            waiting_started.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"id": "sb_nf2", "name": "nf2", "status": "starting"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_nf2/stop":
            stopped.set()
            return httpx.Response(200, json={"id": "sb_nf2", "name": "nf2", "status": "ended"})
        raise AssertionError(request.url)

    async_backend = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    shared = Hedra(api_key="test-key", sandbox_async_client=async_backend)

    worker_err: list[BaseException] = []

    def thread_b() -> None:
        try:
            SyncSandbox.create(shared, image="python:3.12-slim", ready_timeout=20.0, probe_exec=False)
        except BaseException as exc:
            worker_err.append(exc)

    t = threading.Thread(target=thread_b)
    t.start()
    assert waiting_started.wait(timeout=3.0)
    # Thread A closes shared client while Thread B is blocked in create/wait_until_active
    shared.close_sandbox_streams()
    t.join(timeout=5.0)
    assert not t.is_alive(), "Thread B hung forever after close_sandbox_streams()"
    assert worker_err, "Thread B should have woken up with an exception"
    assert stopped.is_set(), "create's shielded /stop must run before httpx closes"

    # Shared default client close_sandbox_streams() must be a no-op
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setenv("HEDRA_API_KEY", "key-nf2")
    default_c = sync_mod._resolve_sync_client(None)
    runner, _ = default_c._get_sandbox_sync_bridge()
    assert runner.run(asyncio.sleep(0, result="alive")) == "alive"
    default_c.close_sandbox_streams()
    # Still usable by other threads!
    assert runner.run(asyncio.sleep(0, result="still-alive")) == "still-alive"
    runner.close()


def test_nc4_default_sync_client_rebuilds_when_env_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """N-C4: default sync client is keyed on (pid, HEDRA_API_KEY)."""
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setenv("HEDRA_API_KEY", "tenant-key-1")

    c1 = sync_mod._resolve_sync_client(None)
    c1_again = sync_mod._resolve_sync_client(None)
    assert c1 is c1_again
    assert c1._client_wrapper._get_api_key() == "tenant-key-1"

    # Switch HEDRA_API_KEY -> gets a new client with the new key without closing c1 while within LRU
    monkeypatch.setenv("HEDRA_API_KEY", "tenant-key-2")
    c2 = sync_mod._resolve_sync_client(None)
    assert c2 is not c1
    assert c2._client_wrapper._get_api_key() == "tenant-key-2"


async def test_r25r_grpc_channel_rejects_forked_pid_even_with_brand_new_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R25r: once parent creates a gRPC channel, a forked child PID raises clear RuntimeError."""
    monkeypatch.setattr(session_mod, "_GRPC_OWNER_PID", None)

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url="127.0.0.1:59999",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    parent_mgr = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        ch = parent_mgr._get_or_create_channel("127.0.0.1:59999")
        assert ch is not None

        # Simulate forked child process creating a BRAND NEW manager/client
        child_pid = os.getpid() + 12345
        monkeypatch.setattr(os, "getpid", lambda: child_pid)
        child_mgr = AsyncSandboxSessionManager(mint, insecure=True)
        with pytest.raises(RuntimeError, match="os.fork.*spawn"):
            child_mgr._get_or_create_channel("127.0.0.1:59999")
    finally:
        monkeypatch.undo()
        await parent_mgr.aclose()


# ------------------------------------------------------------------ 3. N-A3 idle default & all 7 entry points


async def test_na3_idle_default_skips_command_jobs_and_persists_through_resume() -> None:
    """N-A3: 1 h idle default applies only to idle sandboxes, and create_config preserves None across resume."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            body = json.loads(request.content.decode())
            bodies.append(body)
            return httpx.Response(201, json={"id": f"sb_{len(bodies)}", "name": "x", "status": "active"})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    # 1. Idle sandbox -> gets 3600 default (not persisted as an explicit caller choice)
    sb_idle = await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert bodies[0]["stop_after_inactive_seconds"] == 3600
    assert "stop_after_inactive_seconds" not in sb_idle._create_config

    # 2. command= job -> NO 3600 default!
    sb_cmd = await AsyncSandbox.create(client, image="python:3.12-slim", command=["python", "train.py"], wait=False)
    assert "stop_after_inactive_seconds" not in bodies[1]
    assert "stop_after_inactive_seconds" not in sb_cmd._create_config

    # 3. Explicit idle_timeout on command= job IS honored and persisted
    sb_explicit = await AsyncSandbox.create(
        client, image="python:3.12-slim", command=["python", "train.py"], idle_timeout=900, wait=False
    )
    assert bodies[2]["stop_after_inactive_seconds"] == 900
    assert sb_explicit._create_config["stop_after_inactive_seconds"] == 900

    # 4. Explicit stop_after_inactive_seconds=None on idle sandbox is recorded and preserved by _extract_source_config + resume()!
    sb_optout = await AsyncSandbox.create(
        client, image="python:3.12-slim", stop_after_inactive_seconds=None, wait=False
    )
    assert "stop_after_inactive_seconds" not in bodies[3]
    assert sb_optout._create_config["stop_after_inactive_seconds"] is None
    extracted_optout = sb_optout._extract_source_config()
    assert "stop_after_inactive_seconds" in extracted_optout
    assert extracted_optout["stop_after_inactive_seconds"] is None

    snap = SandboxSnapshot(
        id="snap_1",
        status="ready",
        image="reg/snap@sha256:1",
        source_config=extracted_optout,
    )
    await AsyncSandbox.resume(client, snap, wait=False)
    assert "stop_after_inactive_seconds" not in bodies[4], "resume() must inherit None, not re-apply 3600"

    # 5. Resuming an idle-defaulted sandbox with command=[...] must NOT inherit 3600!
    snap_idle = SandboxSnapshot(
        id="snap_idle",
        status="ready",
        image="reg/snap@sha256:2",
        source_config=sb_idle._extract_source_config(),
    )
    await AsyncSandbox.resume(client, snap_idle, command=["python", "batch.py"], wait=False)
    assert "stop_after_inactive_seconds" not in bodies[5]


async def test_idle_timeout_and_stop_after_inactive_seconds_forwarded_on_all_7_entry_points() -> None:
    """T1 mutation gap: verify idle_timeout & stop_after_inactive_seconds forwarding on all 7 entry points."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v3/sandboxes/"):
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            body = json.loads(request.content.decode())
            bodies.append(body)
            return httpx.Response(201, json={"id": f"sb_{len(bodies)}", "name": "ep", "status": "active"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    async_client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sync_client = Hedra(api_key="test-key", sandbox_async_client=async_client)
    snap = SandboxSnapshot(id="snap_ep", status="ready", image="reg/ep@sha256:1")

    try:
        # 1. AsyncSandbox.create
        await AsyncSandbox.create(async_client, idle_timeout=111, wait=False)
        await AsyncSandbox.create(async_client, stop_after_inactive_seconds=222, wait=False)
        # 2. AsyncSandbox.create_if_not_exists
        await AsyncSandbox.create_if_not_exists(async_client, "n1", idle_timeout=112, wait=False)
        await AsyncSandbox.create_if_not_exists(async_client, "n2", stop_after_inactive_seconds=223, wait=False)
        # 3. AsyncSandbox.resume
        await AsyncSandbox.resume(async_client, snap, idle_timeout=113, wait=False)
        await AsyncSandbox.resume(async_client, snap, stop_after_inactive_seconds=224, wait=False)
        # 4. AsyncHedra.create_sandbox
        await async_client.create_sandbox(idle_timeout=114, wait=False)
        await async_client.create_sandbox(stop_after_inactive_seconds=225, wait=False)
        # 5. AsyncHedra.sandboxes.create / create_if_not_exists / resume
        await async_client.sandboxes.create(idle_timeout=115, wait=False)
        await async_client.sandboxes.create(stop_after_inactive_seconds=226, wait=False)
        await async_client.sandboxes.create_if_not_exists("n3", idle_timeout=116, wait=False)
        await async_client.sandboxes.resume(snap, stop_after_inactive_seconds=227, wait=False)
        # 6. SyncSandbox.create / Sandbox.create / create_if_not_exists / resume
        Sandbox.create(sync_client, idle_timeout=117, wait=False)
        SyncSandbox.create(sync_client, stop_after_inactive_seconds=228, wait=False)
        SyncSandbox.create_if_not_exists(sync_client, "n4", idle_timeout=118, wait=False)
        SyncSandbox.resume(sync_client, snap, stop_after_inactive_seconds=229, wait=False)
        # 7. Hedra.create_sandbox & Hedra.sandboxes.create / create_if_not_exists / resume
        sync_client.create_sandbox(idle_timeout=119, wait=False)
        sync_client.create_sandbox(stop_after_inactive_seconds=230, wait=False)
        sync_client.sandboxes.create(idle_timeout=120, wait=False)
        sync_client.sandboxes.create(stop_after_inactive_seconds=231, wait=False)
        sync_client.sandboxes.create_if_not_exists("n5", idle_timeout=121, wait=False)
        sync_client.sandboxes.resume(snap, stop_after_inactive_seconds=232, wait=False)
    finally:
        sync_client.close_sandbox_streams()

    got = [b["stop_after_inactive_seconds"] for b in bodies]
    assert got == [
        111,
        222,
        112,
        223,
        113,
        224,
        114,
        225,
        115,
        226,
        116,
        227,
        117,
        228,
        118,
        229,
        119,
        230,
        120,
        231,
        121,
        232,
    ]


# ------------------------------------------------------------------ 4. R30, R24, R21, R14


async def test_r30_feature_disabled_404_and_shadowed_lists_map_to_unimplemented() -> None:
    """R30: feature-flag-disabled 404 ('... are not available.'), 405, router 404, and
    shadowed list responses map to 'unimplemented'; delete_snapshot / Volume.adelete do NOT swallow it.
    """
    mode = "disabled"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if mode == "disabled":
            if "snapshots" in path:
                return httpx.Response(
                    404,
                    json={"error": {"code": "NOT_FOUND", "message": "Sandbox snapshots are not available."}},
                )
            if "volumes" in path:
                return httpx.Response(
                    404,
                    json={"error": {"code": "NOT_FOUND", "message": "Sandbox volumes are not available."}},
                )
            if "builds" in path:
                return httpx.Response(
                    405,
                    json={"error": {"code": "INVALID_ARGUMENT", "message": "Method Not Allowed"}},
                )
        if mode == "shadowed":
            # A sandbox named "snapshots" or "volumes" shadows the list route -> 200 without `data` list!
            return httpx.Response(200, json={"id": "sb_shadow", "name": "snapshots", "status": "ended"})
        if mode == "not_found_domain":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Snapshot not found."}})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Not Found"}})

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(SandboxStreamError) as e1:
        await AsyncSandbox.list_snapshots(client)
    assert e1.value.code == "unimplemented"

    # delete_snapshot MUST NOT silently succeed when snapshots are disabled!
    with pytest.raises(SandboxStreamError) as e2:
        await AsyncSandbox.delete_snapshot(client, "snap_1")
    assert e2.value.code == "unimplemented"

    # Volume._map_unimplemented and adelete MUST NOT swallow "are not available" 404!
    with pytest.raises(SandboxStreamError) as e3:
        await Volume.aget("v1", client=client)
    assert e3.value.code == "unimplemented"

    with pytest.raises(SandboxStreamError) as e4:
        await Volume("v1", client=client).adelete()
    assert e4.value.code == "unimplemented"

    with pytest.raises(SandboxStreamError) as e5:
        await Image.debian_slim().run_commands("echo hi").build(client)
    assert e5.value.code == "unimplemented"

    # Shadowed 200 without `data` list -> unimplemented (not silent [])
    mode = "shadowed"
    with pytest.raises(SandboxStreamError) as e6:
        await AsyncSandbox.list_snapshots(client)
    assert e6.value.code == "unimplemented"
    with pytest.raises(SandboxStreamError) as e7:
        await Volume.alist(client=client)
    assert e7.value.code == "unimplemented"

    # Genuine domain not_found on delete_snapshot IS still idempotent!
    mode = "not_found_domain"
    await AsyncSandbox.delete_snapshot(client, "snap_missing")


async def test_r24_volume_list_files_uses_prefix_and_after_and_filters_non_recursive() -> None:
    """R24: list_files sends prefix/after (not path/cursor), never duplicates page 1, filters non-recursive."""
    seen_params: list[dict[str, str]] = []
    files_db: list[dict[str, Any]] = [
        {"path": "a.txt", "name": "a.txt", "type": "file", "size_bytes": 1},
        {"path": "b.txt", "name": "b.txt", "type": "file", "size_bytes": 2},
        {"path": "sub/c.txt", "name": "c.txt", "type": "file", "size_bytes": 3},
        {"path": "sub/d.txt", "name": "d.txt", "type": "file", "size_bytes": 4},
        {"path": "sub/deep/e.txt", "name": "e.txt", "type": "file", "size_bytes": 5},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        qs = dict(request.url.params)
        seen_params.append(qs)
        assert "path" not in qs and "cursor" not in qs and "recursive" not in qs
        prefix = qs.get("prefix", "")
        after = qs.get("after")
        matched = [f for f in files_db if f["path"].startswith(prefix)]
        if after is None:
            page = matched[:2]
            nxt = "p2" if len(matched) > 2 else None
        elif after == "p2":
            page = matched[2:]
            nxt = None
        else:
            page = []
            nxt = None
        return httpx.Response(200, json={"files": page, "next": nxt})

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    vol = Volume("v", client=client)

    # Root non-recursive -> a.txt, b.txt, plus synthesized 'sub' directory (no duplicates!)
    root_entries = await vol.alist_files("/")
    assert [(e.path, e.is_dir) for e in root_entries] == [
        ("a.txt", False),
        ("b.txt", False),
        ("sub", True),
    ]
    assert seen_params[0] == {"prefix": ""}
    assert seen_params[1] == {"prefix": "", "after": "p2"}

    # Root recursive -> all 5 files across both pages
    all_entries = await vol.alist_files("/", recursive=True)
    assert [e.path for e in all_entries] == ["a.txt", "b.txt", "sub/c.txt", "sub/d.txt", "sub/deep/e.txt"]

    # Subdir non-recursive -> sub/c.txt, sub/d.txt, plus synthesized 'sub/deep' directory
    sub_entries = await vol.alist_files("/sub")
    assert [(e.path, e.is_dir) for e in sub_entries] == [
        ("sub/c.txt", False),
        ("sub/d.txt", False),
        ("sub/deep", True),
    ]
    assert seen_params[-1]["prefix"] == "sub/"

    # generation= is refused cleanly
    with pytest.raises(ValueError, match="generation"):
        await vol.alist_files("/", generation=3)


def test_r21_dockerignore_docker_semantics_and_copy_dollar_refusal(tmp_path: Path) -> None:
    """R21 + COPY nit: .dockerignore is root-anchored (* doesn't cross /); add_local_dir keeps any-depth;
    COPY refuses '$' in remote_path.
    """
    ctx = tmp_path / "ctx"
    (ctx / "data").mkdir(parents=True)
    (ctx / "data" / "drop.bin").write_text("drop")
    (ctx / "src" / "app" / "data").mkdir(parents=True)
    (ctx / "src" / "app" / "data" / "schema.json").write_text("{}")
    (ctx / "logs").mkdir(parents=True)
    (ctx / "logs" / "app.log").write_text("keep nested log")
    (ctx / "root.log").write_text("drop root log")
    (ctx / "build").mkdir(parents=True)
    (ctx / "build" / "out.bin").write_text("drop build child")
    (ctx / "src" / "build").mkdir(parents=True)
    (ctx / "src" / "build" / "keep.py").write_text("keep nested build")
    (ctx / ".dockerignore").write_text("data\n*.log\nbuild/*\n")

    tar_bytes, _ = _pack_build_context(str(ctx))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())

    # Docker keeps logs/app.log and src/app/data/schema.json and src/build/keep.py!
    assert "logs/app.log" in names
    assert "src/app/data/schema.json" in names
    assert "src/build/keep.py" in names
    # Docker drops root-anchored matches and their descendants!
    assert "root.log" not in names
    assert "data/drop.bin" not in names
    assert "build/out.bin" not in names

    # add_local_dir(ignore=...) still matches __pycache__ and *.pyc at any depth!
    local_dir = tmp_path / "pkg"
    (local_dir / "sub" / "__pycache__").mkdir(parents=True)
    (local_dir / "sub" / "__pycache__" / "a.pyc").write_bytes(b"x")
    (local_dir / "sub" / "mod.pyc").write_bytes(b"y")
    (local_dir / "sub" / "mod.py").write_text("ok = 1\n")
    img = Image.debian_slim().add_local_dir(local_dir, "/app/pkg", ignore=["__pycache__", "*.pyc"])
    staged_tar, _ = _pack_build_context(None, img._collect_staged_sources())
    with tarfile.open(fileobj=io.BytesIO(staged_tar), mode="r:gz") as tf2:
        staged_names = set(tf2.getnames())
    assert any(n.endswith("sub/mod.py") for n in staged_names)
    assert not any("__pycache__" in n or n.endswith(".pyc") for n in staged_names)

    # COPY nit: refuse '$' in remote_path
    sample = tmp_path / "x.txt"
    sample.write_text("hi")
    with pytest.raises(ValueError, match=r"\$"):
        Image.debian_slim().add_local_file(sample, "/opt/$HOME/x.txt")
    with pytest.raises(ValueError, match=r"\$"):
        Image.debian_slim().add_local_dir(local_dir, "/opt/$DIR")


async def test_r14_and_r19_blob_cap_constant_fallback_and_dot_merge_into_newdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14 + R19: _MAX_BLOB_TRANSFER_BYTES aborts packing early & falls back to gRPC;
    blob cp_to('src/.', '/work/newdir') creates newdir/a.txt (not /work/a.txt).
    """

    # Real subprocess Exec servicer for both R14 fallback and R19 script execution
    class _SubprocServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            env = {**os.environ, **dict(first.start.env)}
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            out_q: asyncio.Queue[Any] = asyncio.Queue()

            async def pump_in() -> None:
                stdin = proc.stdin
                assert stdin is not None
                try:
                    async for req in request_iterator:
                        w = req.WhichOneof("frame")
                        if w == "stdin":
                            stdin.write(req.stdin)
                            await stdin.drain()
                        elif w == "stdin_eof":
                            break
                finally:
                    stdin.close()

            async def pump_out(s: asyncio.StreamReader, kind: int) -> None:
                while True:
                    c = await s.read(16384)
                    if not c:
                        return
                    await out_q.put(session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=kind, chunk=c)))

            t_in = asyncio.create_task(pump_in())
            t_o = asyncio.create_task(pump_out(proc.stdout, session_pb2.STREAM_STDOUT))
            t_e = asyncio.create_task(pump_out(proc.stderr, session_pb2.STREAM_STDERR))

            async def wait_all() -> None:
                await asyncio.gather(t_o, t_e)
                rc = await proc.wait()
                await out_q.put(session_pb2.ExecServerFrame(exit_code=rc))
                await out_q.put(None)

            t_w = asyncio.create_task(wait_all())
            try:
                while True:
                    item = await out_q.get()
                    if item is None:
                        break
                    yield item
            finally:
                await asyncio.gather(t_in, t_o, t_e, t_w, return_exceptions=True)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_SubprocServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    broker_url = f"127.0.0.1:{port}"

    # Tiny local HTTP blob store for R19
    blobs: dict[str, bytes] = {}

    class _BlobHandler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            blobs[self.path] = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:
            data = blobs.get(self.path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    httpd = HTTPServer(("127.0.0.1", 0), _BlobHandler)
    store_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    transfer_calls: list[dict[str, Any]] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/transfers"):
            body = json.loads(request.content.decode())
            transfer_calls.append(body)
            key = f"/b/{body['sha256']}"
            return httpx.Response(
                200,
                json={
                    "reused": False,
                    "upload_url": f"{store_url}{key}",
                    "download_url": f"{store_url}{key}",
                },
            )
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        sandbox_broker_insecure=True,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(api_handler)),
    )
    sb = AsyncSandbox(client, {"id": "sb_blob", "name": "b", "status": "active"})
    try:
        # 1. R14: lower _MAX_BLOB_TRANSFER_BYTES -> aborts tar.gz early, skips /transfers, falls back to gRPC!
        incompressible = tmp_path / "big.bin"
        incompressible.write_bytes(os.urandom(2048))
        dst_r14 = tmp_path / "dst_r14"
        dst_r14.mkdir()
        monkeypatch.setattr(sandbox_mod, "_MAX_BLOB_TRANSFER_BYTES", 256)
        await sb.cp_to(incompressible, str(dst_r14), use_blob_transfer=True, blob_threshold_bytes=128)
        assert len(transfer_calls) == 0, "over-cap archive must skip /transfers and fall back to gRPC"
        assert (dst_r14 / "big.bin").read_bytes() == incompressible.read_bytes()

        # 2. R19: restore cap -> blob cp_to('src/.', '/work/newdir') creates newdir/a.txt!
        monkeypatch.setattr(sandbox_mod, "_MAX_BLOB_TRANSFER_BYTES", 512 << 20)
        src_dir = tmp_path / "data"
        src_dir.mkdir()
        (src_dir / "a.txt").write_bytes(b"hello-r19-" * 30)
        work = tmp_path / "work"
        work.mkdir()
        newdir = work / "newdir"
        await sb.cp_to(f"{src_dir}/.", str(newdir), use_blob_transfer=True, blob_threshold_bytes=64)
        assert len(transfer_calls) == 1
        assert (newdir / "a.txt").read_bytes() == b"hello-r19-" * 30
        assert not (work / "a.txt").exists()
    finally:
        await client.aclose_sandbox_streams()
        httpd.shutdown()
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ 5. N-F6, R27r, R12, Process/Stream nits


async def test_nf6_and_r27r_fs_rename_real_sh_semantics_and_stat_error_swallow(tmp_path: Path) -> None:
    """N-F6 & R27r: rename refuses existing directory, doesn't create parent when src missing,
    and swallows any SandboxStreamError (unsupported/unavailable) on follow-up stat.
    """
    stat_mode = "ok"

    class _RenameServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            # Execute the REAL sh -c rename script directly against tmp_path!
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
            if out:
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=out)
                )
            if err:
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(stream=session_pb2.STREAM_STDERR, chunk=err)
                )
            yield session_pb2.ExecServerFrame(exit_code=proc.returncode or 0)

        async def FsStat(self, request: Any, context: Any) -> Any:
            if stat_mode == "unsupported":
                info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
                st = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="old supervisor")
                d = st.details.add()
                d.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
                d.value = info.SerializeToString()
                await context.abort_with_status(
                    grpc.aio.AioRpcError(
                        grpc.StatusCode.UNIMPLEMENTED,
                        trailing_metadata=(("grpc-status-details-bin", st.SerializeToString()),),
                        details="old supervisor",
                    )
                )
            if stat_mode == "unavailable":
                await context.abort(grpc.StatusCode.UNAVAILABLE, "broker restarted")
            p = Path(request.path)
            st_res = p.lstat()
            return session_pb2.FsStatResponse(
                info=session_pb2.FsFileInfo(
                    path=request.path,
                    name=p.name,
                    type=session_pb2.FS_FILE_TYPE_FILE,
                    size=st_res.st_size,
                    mode=st_res.st_mode & 0o7777,
                )
            )

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RenameServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_ren")
    try:
        # 1. N-F6: rename onto existing directory must fail with Is a directory (not nest inside!)
        src = tmp_path / "out.bin"
        src.write_bytes(b"data")
        existing_dir = tmp_path / "results"
        existing_dir.mkdir()
        with pytest.raises(SandboxStreamError, match="Is a directory") as exc_dir:
            await stream.fs.rename(str(src), str(existing_dir))
        assert exc_dir.value.code == "invalid_argument"
        assert src.exists()
        assert not (existing_dir / "out.bin").exists()

        # 2. N-F6: missing source must NOT create target parent dir
        missing_parent = tmp_path / "should_not_exist"
        with pytest.raises(SandboxStreamError) as exc_miss:
            await stream.fs.rename(str(tmp_path / "nope.bin"), str(missing_parent / "dst.bin"))
        assert exc_miss.value.code == "not_found"
        assert not missing_parent.exists()

        # 3. R27r: follow-up stat failure with `unsupported` or `unavailable` returns None (move succeeded!)
        stat_mode = "unavailable"
        dst1 = tmp_path / "moved1.bin"
        assert await stream.fs.rename(str(src), str(dst1)) is None
        assert dst1.read_bytes() == b"data" and not src.exists()

        # Also test `unsupported` ErrorInfo on follow-up stat
        dst2 = tmp_path / "moved2.bin"

        async def _fake_stat(_p: str) -> Any:
            raise SandboxStreamError("unsupported", "FsStat not supported on older supervisor")

        stream.fs.stat = _fake_stat  # type: ignore[assignment,method-assign]
        assert await stream.fs.rename(str(dst1), str(dst2)) is None
        assert dst2.read_bytes() == b"data"
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


async def test_r12_exec_tty_write_before_read_and_write_after_deadline() -> None:
    """R12 + nit: TTY write-before-read on UNAUTHENTICATED invalidates token & raises SandboxStreamError;
    write after deadline on unread TTY and AsyncProcess.write_stdin maps to SandboxStreamError('timeout')
    and records timed_out=True, exit_code=124.
    """
    mode = "unauth_once"

    class _TTYServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            meta = dict(context.invocation_metadata())
            await request_iterator.__anext__()
            if mode == "unauth_once" and meta.get("authorization") in ("Bearer jwt-1", "Bearer jwt-2"):
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "token revoked")
            if mode == "hang":
                await asyncio.sleep(10.0)
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"ok"))
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_TTYServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    mints: list[int] = []

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        mints.append(len(mints) + 1)
        return SessionCredentials(
            token=f"jwt-{len(mints)}",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty")
    try:
        # 1. Write-before-read when server aborts UNAUTHENTICATED (including after 1 read auth retry)
        async with stream.exec_tty(["sh"]) as tty:
            # Wait until the pump finishes retrying and the final RPC has ended, so the write fails for certain.
            await asyncio.wait_for(asyncio.shield(tty._pump_task), timeout=5.0)
            await _wait_rpc_done(tty._call)
            with pytest.raises(SandboxStreamError) as exc_info:
                await tty.send_stdin(b"hello\n")
            assert exc_info.value.code == "unauthenticated"

        # Tokens jwt-1 and jwt-2 MUST have been invalidated so next call mints jwt-3 and succeeds!
        async with stream.exec_tty(["sh"]) as tty2:
            out = b"".join([c async for c in tty2.read_output()])
            assert out == b"ok"
            assert tty2.exit_code == 0
        assert len(mints) == 3

        # 2. Write-after-deadline on unread TTY and AsyncProcess
        mode = "hang"
        orig_deadline = stream_mod._client_exec_deadline
        stream_mod._client_exec_deadline = lambda t: t  # type: ignore[assignment]
        import hedra.sandbox_stream.process as proc_mod

        orig_proc_deadline = proc_mod._client_exec_deadline
        proc_mod._client_exec_deadline = lambda t: t  # type: ignore[assignment]
        try:
            async with stream.exec_tty(["sleep", "99"], timeout=0.05) as tty3:
                await asyncio.sleep(0.15)
                with pytest.raises(SandboxStreamError) as tty_to_exc:
                    await tty3.send_stdin(b"late")
                assert tty_to_exc.value.code == "timeout"
                assert tty3.timed_out is True
                assert tty3.exit_code == 124

            async with await stream.spawn(["sleep", "99"], timeout=0.05) as proc:
                await asyncio.sleep(0.15)
                with pytest.raises(SandboxStreamError) as proc_to_exc:
                    await proc.write_stdin(b"late")
                assert proc_to_exc.value.code == "timeout"
                assert proc.timed_out is True
                assert proc.returncode == 124
        finally:
            stream_mod._client_exec_deadline = orig_deadline  # type: ignore[assignment]
            proc_mod._client_exec_deadline = orig_proc_deadline  # type: ignore[assignment]
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


async def test_nits_grace_late_eof_builtin_timeout_unsupported_fallback_stacklevel_and_long_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All process/stream/client/long-poll nits + older-supervisor timeout_seconds fallback."""
    # 1. Grace >= 2.0s for small timeouts
    assert _client_exec_deadline(2.0) == 4.0
    assert _client_exec_deadline(30.0) == 33.0

    # 2. Late EOF after exit frame 0 must NOT turn exit 0 into 124; plus builtin TimeoutError in wait()
    #    and unsupported timeout_seconds fallback on older supervisors!
    seen_timeouts: list[int] = []

    class _NitServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            seen_timeouts.append(int(first.start.timeout_seconds))
            if argv == ["late-eof"]:
                yield session_pb2.ExecServerFrame(exit_code=0)
                await asyncio.sleep(0.5)  # EOF arrives AFTER the 0.25s deadline!
                return
            if argv == ["slow-wait"]:
                await asyncio.sleep(5.0)
                yield session_pb2.ExecServerFrame(exit_code=0)
                return
            if argv == ["old-sup"] and first.start.timeout_seconds > 0:
                info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
                st = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="timeout unsupported")
                d = st.details.add()
                d.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
                d.value = info.SerializeToString()
                context.set_trailing_metadata((("grpc-status-details-bin", st.SerializeToString()),))
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds unsupported")
            yield session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"ran"))
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_NitServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_nits")
    import hedra.sandbox_stream.process as proc_mod

    monkeypatch.setattr(stream_mod, "_client_exec_deadline", lambda t: t)
    monkeypatch.setattr(proc_mod, "_client_exec_deadline", lambda t: t)
    try:
        # Warm the channel first so the 0.25s deadlines below cover the late EOF, not connection setup.
        assert (await stream.exec(["warm"])).exit_code == 0
        # Late EOF after exit frame 0 keeps exit_code=0, timed_out=False on exec, spawn, exec_tty!
        res = await stream.exec(["late-eof"], timeout=0.25)
        assert res.exit_code == 0 and res.timed_out is False

        async with await stream.spawn(["late-eof"], timeout=0.25) as p:
            assert await p.wait() == 0
            assert p.timed_out is False

        async with stream.exec_tty(["late-eof"], timeout=0.25) as t:
            _ = [c async for c in t.read_output()]
            assert t.exit_code == 0 and t.timed_out is False

        # AsyncProcess.wait(timeout=) raises builtin TimeoutError (catchable by `except TimeoutError` on 3.10!)
        async with await stream.spawn(["slow-wait"]) as p2:
            with pytest.raises(TimeoutError) as to_exc:
                await p2.wait(timeout=0.03)
            assert type(to_exc.value) is TimeoutError

        # Older supervisor rejecting timeout_seconds with `unsupported` falls back to client-side deadline!
        seen_timeouts.clear()
        res_old = await stream.exec(["old-sup"], timeout=2.0)
        assert res_old.exit_code == 0 and res_old.stdout == b"ran"
        assert seen_timeouts == [2, 0]
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)

    # 3. client.py httpx_client warning stacklevel points at THIS test file, not sync.py!
    c_warn = Hedra(api_key="k", httpx_client=httpx.Client())
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            c_warn._get_sandbox_sync_bridge()
        assert caught
        assert Path(caught[0].filename).resolve() == Path(__file__).resolve()
    finally:
        c_warn.close_sandbox_streams()

    # 4. Long-poll timeout is max(client_timeout, wait_seconds + 10) (R10 + nit)
    recorded_timeouts: list[Any] = []

    class _CapturingHttp:
        async def request(self, path: str, **kwargs: Any) -> httpx.Response:
            recorded_timeouts.append((kwargs.get("request_options") or {}).get("timeout"))
            return httpx.Response(200, json={"id": "sb_lp", "name": "lp", "status": "active"})

    # Client timeout 60s, wait_seconds 15s -> must stay 60.0 (not shrink to 25.0!)
    fake_client_60 = SimpleNamespace(
        _client_wrapper=SimpleNamespace(get_timeout=lambda: 60.0, httpx_client=_CapturingHttp())
    )
    await sandbox_mod._get_sandbox_request(fake_client_60, "sb_lp", wait_seconds=15.0)
    assert recorded_timeouts[-1] == 60.0

    # Client timeout 2s, wait_seconds 15s -> must grow to 25.0!
    fake_client_2 = SimpleNamespace(
        _client_wrapper=SimpleNamespace(get_timeout=lambda: 2.0, httpx_client=_CapturingHttp())
    )
    await sandbox_mod._get_sandbox_request(fake_client_2, "sb_lp", wait_seconds=15.0)
    assert recorded_timeouts[-1] == 25.0


# ------------------------------------------------------------------ 6. Remaining mutation gaps (R31, R16, R28, T2, T3, R20/R23 injected)


async def test_r31_permission_denied_breaks_probe_immediately_and_r16_str_failure() -> None:
    """R31 + R16: PERMISSION_DENIED on exec probe breaks immediately without /stop;
    SandboxSnapshot.failure as plain str parses to {'message': ...}.
    """
    exec_calls = 0

    class _PermDeniedServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            nonlocal exec_calls
            exec_calls += 1
            await request_iterator.__anext__()
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "no sandboxes:exec scope")
            yield  # pragma: no cover

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_PermDeniedServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    broker_url = f"127.0.0.1:{port}"
    stopped: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "tok",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path == "/v3/sandboxes":
            return httpx.Response(
                201,
                json={
                    "id": "sb_perm",
                    "name": "p",
                    "status": "active",
                    "instances": [{"replica": 0, "status": "running", "restarting": False}],
                },
            )
        if request.url.path.endswith("/stop"):
            stopped.append(request.url.path)
            return httpx.Response(200, json={})
        if request.url.path == "/v3/sandboxes/snapshots":
            return httpx.Response(
                200,
                json={"data": [{"id": "snap_fail", "status": "failed", "failure": "disk full"}]},
            )
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        sandbox_broker_insecure=True,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        sb = await AsyncSandbox.create(client, image="python:3.12-slim", wait=True, probe_exec=True, ready_timeout=5.0)
        assert sb.id == "sb_perm"
        assert exec_calls == 1
        assert stopped == []

        # R16: string failure field in list_snapshots
        snaps = await AsyncSandbox.list_snapshots(client)
        assert len(snaps) == 1
        assert snaps[0].failure == {"message": "disk full"}
    finally:
        await client.aclose_sandbox_streams()
        await server.stop(grace=0.5)


async def test_t2_leaf_symlink_protection_non_gnu_cp_from_and_r28_dash_z(tmp_path: Path) -> None:
    """T2 + R28: leaf symlink at extraction dest is unlinked (not followed); O_EXCL|O_NOFOLLOW enforced;
    non-GNU cp_from branch runs on Linux CI; GNU tar download script uses `-z` (not `-I`).
    """
    # 1. R28: _DOWNLOAD_SCRIPT_GZ uses `-z`, never `-I`
    assert " -z " in _DOWNLOAD_SCRIPT_GZ
    assert "-I " not in _DOWNLOAD_SCRIPT_GZ

    # 2. T2: existing leaf symlink at extraction target MUST be unlinked by _replace_non_dir,
    #    never followed to overwrite the external victim file!
    victim = tmp_path / "victim.txt"
    victim.write_text("UNTOUCHED")
    dest = tmp_path / "dest"
    (dest / "pkg").mkdir(parents=True)
    leaf_link = dest / "pkg" / "target.txt"
    leaf_link.symlink_to(victim)

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        ti = tarfile.TarInfo(name="pkg/target.txt")
        data = b"new-content"
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    q: queue.Queue[bytes | Any] = queue.Queue()
    q.put(tar_buf.getvalue())
    q.put(None)
    _extract_tar(_QueueReader(q), str(dest), "pkg", "pkg", umask=0o022)
    assert victim.read_text() == "UNTOUCHED", "extraction followed leaf symlink and overwrote victim!"
    assert not leaf_link.is_symlink()
    assert leaf_link.read_bytes() == b"new-content"

    # Also verify O_EXCL|O_NOFOLLOW refuses symlink even if _replace_non_dir is bypassed (race window)
    victim2 = tmp_path / "victim2.txt"
    victim2.write_text("UNTOUCHED2")
    dest2 = tmp_path / "dest2"
    (dest2 / "pkg").mkdir(parents=True)
    (dest2 / "pkg" / "race.txt").symlink_to(victim2)

    tar_buf2 = io.BytesIO()
    with tarfile.open(fileobj=tar_buf2, mode="w") as tf2:
        ti2 = tarfile.TarInfo(name="pkg/race.txt")
        ti2.size = 4
        tf2.addfile(ti2, io.BytesIO(b"race"))
    q2: queue.Queue[bytes | Any] = queue.Queue()
    q2.put(tar_buf2.getvalue())
    q2.put(None)
    orig_replace = stream_mod._replace_non_dir
    stream_mod._replace_non_dir = lambda _p: None  # type: ignore[assignment]
    try:
        with pytest.raises(OSError):
            _extract_tar(_QueueReader(q2), str(dest2), "pkg", "pkg", umask=0o022)
        assert victim2.read_text() == "UNTOUCHED2"
    finally:
        stream_mod._replace_non_dir = orig_replace  # type: ignore[assignment]

    # 3. T2: Non-GNU tar branch in cp_from tested on Linux CI (simulating bsdtar/busybox without --totals)
    remote_src = tmp_path / "remote_file.txt"
    remote_src.write_bytes(b"from-non-gnu-tar")
    raw_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=raw_tar_buf, mode="w") as tf3:
        tf3.add(remote_src, arcname="remote_file.txt")
    gz_bsdtar = gzip.compress(raw_tar_buf.getvalue()) + b"\x00" * 512

    seen_scripts: list[str] = []

    class _NonGnuTarServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            seen_scripts.append(first.start.argv[2])
            # Non-GNU branch: no `[hedra-cp] totals` on stderr, just bsdtar-padded gzip stdout!
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=gz_bsdtar)
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_NonGnuTarServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_nongnu")
    try:
        local_dst = tmp_path / "out_nongnu.txt"
        await stream.cp_from(str(remote_src), local_dst, compress=True)
        assert local_dst.read_bytes() == b"from-non-gnu-tar"
        assert '*) if [ "$gz" = 1 ]; then exec tar -czf -' in seen_scripts[0]
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


async def test_t3_terminate_does_not_swallow_403_409_and_close_calls_on_close_and_injected_list() -> None:
    """T3 + injected-client R20/R23 nit."""
    # 1. terminate() MUST propagate 403 and 409 (not swallow non-404 4xx!)
    for status_code, err_code in ((403, "PERMISSION_DENIED"), (409, "CONFLICT")):
        client = AsyncHedra(
            api_key="test-key",
            max_retries=0,
            httpx_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _r, sc=status_code, ec=err_code: httpx.Response(
                        sc, json={"error": {"code": ec, "message": "denied"}}
                    )
                )
            ),
        )
        sb = AsyncSandbox(client, {"id": "sb_t3", "name": "x", "status": "active"})
        with pytest.raises(SandboxStreamError) as exc_info:
            await sb.terminate()
        assert exc_info.value.details.get("http_status") == status_code

    # 2. close_sandbox_streams() on explicit Hedra() runs on_close -> closes gRPC channels AND owned httpx!
    sync_c = Hedra(api_key="test-key")
    runner, owned_async = sync_c._get_sandbox_sync_bridge()
    mgr = owned_async._get_sandbox_session_manager()
    # Trigger a real channel creation on the runner loop
    runner.run(asyncio.sleep(0))
    ch = mgr._get_or_create_channel("127.0.0.1:59998")
    assert len(mgr._channels) == 1
    owned_httpx = owned_async._client_wrapper.httpx_client.httpx_client
    assert not owned_httpx.is_closed
    sync_c.close_sandbox_streams()
    assert len(mgr._channels) == 0, "on_close must close gRPC channels"
    assert owned_httpx.is_closed, "on_close must close owned httpx.AsyncClient"
    assert ch is not None

    # 3. R20/R23 nit: injected-client path sends `members=False` and filters labels locally!
    seen_injected_kwargs: list[dict[str, Any]] = []

    async def fake_injected_list(**kwargs: Any) -> Any:
        seen_injected_kwargs.append(dict(kwargs))
        return [
            {"id": "sb_match", "name": "a", "status": "active", "labels": {"env": "prod"}},
            {"id": "sb_wrong", "name": "b", "status": "active", "labels": {"env": "dev"}},
        ]

    inj_client = AsyncHedra(api_key="test-key")
    inj_client.sandboxes = SimpleNamespace(list=fake_injected_list)  # type: ignore[assignment]
    matched = await AsyncSandbox.list(inj_client, labels={"env": "prod"})
    assert [s.id for s in matched] == ["sb_match"]
    assert seen_injected_kwargs[0]["members"] is False

    # Also test async-iterator shape on injected client
    async def fake_injected_aiter(**kwargs: Any) -> Any:
        seen_injected_kwargs.append(dict(kwargs))

        async def _gen() -> AsyncIterator[dict[str, Any]]:
            yield {"id": "sb_it1", "name": "a", "status": "active", "labels": {"env": "prod"}}
            yield {"id": "sb_it2", "name": "b", "status": "active", "labels": {"env": "staging"}}

        return _gen()

    inj_client.sandboxes = SimpleNamespace(list=fake_injected_aiter)  # type: ignore[assignment]
    matched_it = await AsyncSandbox.list(inj_client, labels={"env": "prod"})
    assert [s.id for s in matched_it] == ["sb_it1"]
    assert seen_injected_kwargs[-1]["members"] is False
