"""Regression and mutation-killing tests for Round-3 sandbox review items.

Covers:
- R5: sync & async `client.sandboxes` ignore generated base `sandboxes` property
- N2-429: 429 quota/rate-limit refusals do not trigger uncertain-POST recovery replay
- N2-RA: Retry-After: 0 / past HTTP-date never hot-loops; transient Retry-After honored up to 60s
- R2r & N-F2: aclose_sandbox_streams shield(wait), warning logs + CancelledError re-raise on recovery,
  second KeyboardInterrupt metadata copy + warning sandbox_id & stacklevel,
  _SyncLoopRunner.close() leaves tracked recoveries out of cancel pass & fails pending futures on timeout,
  409 in-progress double-budget avoidance & code-only _is_in_progress_conflict
- N-C3r: create_if_not_exists never stops a recovered sandbox
- N2-cache: bounded LRU default sync client cache with explicit api_key; an evicted client closes once unused
- N2-tty: send_stdin / resize after send_eof fail immediately without blocking on call.code()
- N2-stdin: any non-OK gRPC status after exit_code frame is a clean end across exec/spawn/exec_tty;
  per-(sandbox, replica) unsupported timeout_seconds cache, exact client deadline fallback,
  and spawn / exec_tty unsupported fallback
- N-A3: real pause() -> resume() preserves explicit stop_after_inactive_seconds=None,
  while resume(snap, command=[...]) of an idle-defaulted sandbox does not inherit 3600
- N-F6 & rename nits: symlink-to-directory replacement, rename(p, p), dir named "No such file"
- Remaining nits: session owner pid cleared on last channel close, metrics() sandbox-body rejection,
  blob cp_to ENOSPC fallback + cancel abort, hardlink to missing member -> invalid_argument,
  BuildKit .dockerignore edge cases (BOM, [!a], [^a], backslash escapes, d1/../x, indented #, ?, **)
- T1 mutation survivors: recovery outcome, close() drain, POST loop arms, R30 every site & phrase,
  R12 send_eof/resize/process invalidation, I8 stdin_stream non-retry on auth & unsupported,
  .env secret redaction & ENV \\$ escape
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tarfile
import threading
import time
import warnings
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

import hedra.sandbox_stream.sandbox as sandbox_mod
import hedra.sandbox_stream.session as session_mod
import hedra.sandbox_stream.sync as sync_mod
from hedra import AsyncHedra, AsyncSandbox, Hedra, Image, Secret, SyncSandbox
from hedra.sandbox_stream import (
    AsyncSandboxSessionManager,
    AsyncSandboxStream,
    SandboxStreamError,
    SessionCredentials,
)
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.image import _pack_build_context
from hedra.sandbox_stream.stream import _extract_tar


async def _wait_rpc_done(call: Any) -> None:
    """Wait until the broker has ended ``call``, so the next client write fails for certain."""
    deadline = time.monotonic() + 30.0
    while not call.done():
        assert time.monotonic() < deadline, "the RPC did not finish"
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------ 1. R5: generated sandboxes isolation


async def test_r5_sync_and_async_sandboxes_ignore_generated_base_property() -> None:
    """R5: even when BaseHedra exposes a generated `sandboxes` property, `client.sandboxes`
    ignores it so sync `list_env_vars()` paginates all pages and 404s raise SandboxStreamError.
    """

    class _FakeGeneratedNotFound(Exception):
        pass

    class _FakeGeneratedSyncSandboxes:
        def list_env_vars(self, **_kw: Any) -> Any:
            # Simulates a generated single-page method (no pagination).
            return {"data": [{"name": "ONLY_PAGE_1", "type": "config"}], "next_cursor": "p2"}

        def delete_env_var(self, _name: str) -> Any:
            raise _FakeGeneratedNotFound("generated 404")

        def metrics(self, **_kw: Any) -> Any:
            raise _FakeGeneratedNotFound("generated 404")

    class _FakeGeneratedAsyncSandboxes:
        async def list_env_vars(self, **_kw: Any) -> Any:
            return {"data": [{"name": "ONLY_PAGE_1", "type": "config"}], "next_cursor": "p2"}

        async def delete_env_var(self, _name: str) -> Any:
            raise _FakeGeneratedNotFound("generated 404")

        async def metrics(self, **_kw: Any) -> Any:
            raise _FakeGeneratedNotFound("generated 404")

    class _GeneratedBaseSync:
        @property
        def sandboxes(self) -> Any:
            return _FakeGeneratedSyncSandboxes()

    class _GeneratedBaseAsync:
        @property
        def sandboxes(self) -> Any:
            return _FakeGeneratedAsyncSandboxes()

    class _SyncWithGeneratedBase(Hedra, _GeneratedBaseSync):
        pass

    class _AsyncWithGeneratedBase(AsyncHedra, _GeneratedBaseAsync):
        pass

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v3/sandboxes/environment-variables":
            cursor = request.url.params.get("cursor")
            if cursor is None:
                return httpx.Response(200, json={"data": [{"name": "V1", "type": "config"}], "next_cursor": "p2"})
            return httpx.Response(200, json={"data": [{"name": "V2", "type": "secret"}], "next_cursor": None})
        if request.method == "DELETE" and request.url.path == "/v3/sandboxes/environment-variables/MISSING":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "env var not found"}})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/metrics":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not enabled"}})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    async_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_http = httpx.Client(transport=httpx.MockTransport(handler))
    ac = _AsyncWithGeneratedBase(base_url="https://api.hedra.test/v3", api_key="k", httpx_client=async_http)
    sc = _SyncWithGeneratedBase(
        base_url="https://api.hedra.test/v3",
        api_key="k",
        httpx_client=sync_http,
        sandbox_async_client=ac,
    )
    try:
        # Both async and sync paginate ALL pages (never calling the generated single-page method).
        assert [v["name"] for v in await ac.sandboxes.list_env_vars()] == ["V1", "V2"]
        assert [v["name"] for v in sc.sandboxes.list_env_vars()] == ["V1", "V2"]

        # Both async and sync raise SandboxStreamError on 404 (not _FakeGeneratedNotFound).
        with pytest.raises(SandboxStreamError) as async_del:
            await ac.sandboxes.delete_env_var("MISSING")
        assert async_del.value.code == "not_found"

        with pytest.raises(SandboxStreamError) as sync_del:
            sc.sandboxes.delete_env_var("MISSING")
        assert sync_del.value.code == "not_found"

        with pytest.raises(SandboxStreamError) as sync_met:
            sc.sandboxes.metrics()
        assert sync_met.value.code == "unimplemented"
    finally:
        sc.close_sandbox_streams()
        sync_http.close()
        await ac.aclose_sandbox_streams()
        await async_http.aclose()


# ------------------------------------------------------------------ 2. N2-429 & N2-RA


async def test_n2_429_quota_refusal_never_triggers_recovery_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """N2-429: a 429 quota/rate-limit refusal fails fast without starting the 95s recovery replay."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 5.0)
    post_calls = 0
    stop_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls, stop_calls
        if request.url.path == "/v3/sandboxes":
            post_calls += 1
            if post_calls == 1:
                return httpx.Response(
                    429,
                    json={"error": {"code": "QUOTA_EXCEEDED", "message": "workspace sandbox quota reached"}},
                )
            # If recovery ever ran, it would create a brand-new sandbox!
            return httpx.Response(201, json={"id": "sb_should_never_create", "name": "x", "status": "active"})
        if request.url.path.endswith("/stop"):
            stop_calls += 1
            return httpx.Response(200, json={})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    t0 = time.monotonic()
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    elapsed = time.monotonic() - t0
    assert exc_info.value.code == "quota_exceeded"
    assert post_calls == 1, f"429 must not trigger recovery replay; saw {post_calls} POSTs"
    assert stop_calls == 0
    assert elapsed < 1.0


async def test_n2_429_enveloped_503_refusal_skips_recovery_but_bare_503_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N2-429: a 503 in the API's error envelope released the key, so it starts no recovery replay.

    A bare 503 (a load balancer's) says nothing about the POST and still does.
    """
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 5.0)
    enveloped = SandboxStreamError("unavailable", "no capacity", {"http_status": 503})
    bare = SandboxStreamError("internal", "POST /sandboxes: HTTP 503", {"http_status": 503})
    assert sandbox_mod._is_uncertain_post_error(enveloped) is False
    assert sandbox_mod._is_uncertain_post_error(bare) is True
    assert sandbox_mod._is_retryable_create_error(enveloped) is True

    async def run(first: httpx.Response) -> tuple[SandboxStreamError, int, int]:
        posts = 0
        stops = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal posts, stops
            if request.url.path == "/v3/sandboxes":
                posts += 1
                if posts == 1:
                    return first
                return httpx.Response(201, json={"id": "sb_replayed", "name": "x", "status": "active"})
            if request.url.path.endswith("/stop"):
                stops += 1
                return httpx.Response(200, json={})
            raise AssertionError(request.url)

        client = AsyncHedra(
            api_key="test-key",
            max_retries=0,
            httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        with pytest.raises(SandboxStreamError) as exc_info:
            await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
        await client.aclose_sandbox_streams()
        return exc_info.value, posts, stops

    err, posts, stops = await run(
        httpx.Response(503, json={"error": {"code": "UNAVAILABLE", "message": "no capacity", "retryable": True}})
    )
    assert err.code == "unavailable"
    assert (posts, stops) == (1, 0), "an enveloped 503 refusal must not be replayed"

    err, posts, stops = await run(httpx.Response(503, text="upstream connect error"))
    assert err.details.get("http_status") == 503
    assert (posts, stops) == (2, 1), "a bare 503 may have reached the API: replay with the key and stop it"


async def test_n2_ra_retry_after_zero_floor_and_transient_retry_after_honored_up_to_60s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N2-RA: Retry-After: 0 / past HTTP-date never hot-loops; transient Retry-After is honored up to 60s."""
    # 1. Retry-After: 0 and past HTTP-date are clamped up to default_backoff floor (no 0-sleep hot loop!).
    err_zero = SandboxStreamError("already_in_progress", "creating", {"http_status": 409, "retry_after": 0.0})
    assert sandbox_mod._retry_delay(err_zero, 0.25, 10.0) == 0.25

    err_small = SandboxStreamError("already_in_progress", "creating", {"http_status": 409, "retry_after": 0.02})
    assert sandbox_mod._retry_delay(err_small, 0.25, 10.0) == 0.25

    err_longer = SandboxStreamError("resource_exhausted", "settling", {"http_status": 429, "retry_after": 5.0})
    assert sandbox_mod._retry_delay(err_longer, 0.25, 60.0) == 5.0
    assert sandbox_mod._retry_delay(err_longer, 0.25, 2.0) == 2.0

    # 2. Transient retry honors Retry-After: 5 (NOT capped at 0.25s!) and caps Retry-After: 120 at 60.0s!
    recorded_sleeps: list[float] = []

    async def fake_sleep(secs: float) -> None:
        recorded_sleeps.append(secs)

    monkeypatch.setattr(sandbox_mod.asyncio, "sleep", fake_sleep)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "5"},
                json={"error": {"code": "RESOURCE_EXHAUSTED", "message": "quota settling"}},
            )
        if attempts == 2:
            return httpx.Response(
                429,
                headers={"Retry-After": "120"},
                json={"error": {"code": "RESOURCE_EXHAUSTED", "message": "still settling"}},
            )
        return httpx.Response(201, json={"id": "sb_ra_ok", "name": "ra", "status": "active"})

    client = AsyncHedra(
        api_key="test-key",
        max_retries=2,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sb = await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    assert sb.id == "sb_ra_ok"
    assert attempts == 3
    assert recorded_sleeps == [5.0, 60.0]


# ------------------------------------------------------------------ 3. R2r, N-F2, 409 double-budget, N-C3r


async def test_r2r_aclose_wait_for_timeout_does_not_cancel_pending_recoveries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2r: wait_for(client.aclose_sandbox_streams(), 0.05) must NOT cancel pending create recoveries."""
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 5.0)
    stop_called = asyncio.Event()
    recovery_started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            recovery_started.set()
            await asyncio.sleep(0.2)
            return httpx.Response(201, json={"id": "sb_aclose_survive", "name": "s", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_aclose_survive/stop":
            stop_called.set()
            return httpx.Response(200, json={"id": "sb_aclose_survive", "status": "ended"})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    rec_task = asyncio.create_task(
        sandbox_mod._recover_and_stop_post_leak(client, {"image": "x"}, "k-aclose-1", stop_recovered=True)
    )
    sandbox_mod._track_recovery_task(client, rec_task)
    await asyncio.wait_for(recovery_started.wait(), timeout=2.0)

    # Short wait_for times out aclose_sandbox_streams(), but MUST NOT cancel rec_task!
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(client.aclose_sandbox_streams(), timeout=0.05)

    assert not rec_task.cancelled(), "aclose_sandbox_streams timeout must not cancel pending recoveries"
    await asyncio.wait_for(stop_called.wait(), timeout=2.0)
    await client.aclose_sandbox_streams()


async def test_r2r_recovery_logs_warning_and_reraises_cancelled_error(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2r: cancelling recovery logs a warning with idempotency_key and re-raises CancelledError;
    every other non-confirmed-stop exit also logs a warning with idempotency_key.
    """
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 2.0)
    started = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(10.0)
        return httpx.Response(201, json={"id": "sb_never"})

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)),
    )
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):
        t = asyncio.create_task(
            sandbox_mod._recover_and_stop_post_leak(client, {"image": "x"}, "key-cancel-log-1", stop_recovered=True)
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    assert any("key-cancel-log-1" in rec.message for rec in caplog.records)

    # Failed /stop (500) returns cleanup_err AND logs warning with key!
    caplog.clear()

    def stop_fail_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_stopfail", "status": "active"})
        return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "stop failed"}})

    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(stop_fail_handler)),
    )
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):
        leaked_id, err = await sandbox_mod._recover_and_stop_post_leak(
            client2, {"image": "x"}, "key-stopfail-1", stop_recovered=True
        )
    assert leaked_id == "sb_stopfail"
    assert isinstance(err, SandboxStreamError)
    assert any("key-stopfail-1" in rec.message and "sb_stopfail" in rec.message for rec in caplog.records)


def test_r2r_sync_second_keyboard_interrupt_copies_meta_and_warning_has_sandbox_id_and_caller_stacklevel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2r + nit: second Ctrl-C during sync cleanup wait copies create_meta; timed-out wait warning
    includes sandbox_id and points at caller file (not sync.py).
    """
    post_started = threading.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            post_started.set()
            await asyncio.sleep(10.0)
        return httpx.Response(200, json={})

    async_backend = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)),
    )
    client = Hedra(api_key="test-key", sandbox_async_client=async_backend)
    orig_rc = asyncio.run_coroutine_threadsafe

    # 1. Second KeyboardInterrupt during finished.wait() must still carry idempotency_key!
    orig_event_cls = sync_mod.threading.Event

    # Start the bridge first so Thread._started uses the real Event class.
    runner, _ = client._get_sandbox_sync_bridge()
    runner._ensure_started()

    class _SecondKBIEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            if timeout is not None:
                raise KeyboardInterrupt("second ctrl-c")
            return super().wait(timeout)

    def first_kbi_rc(coro: Any, loop: Any) -> Any:
        fut = orig_rc(coro, loop)

        class _Fut:
            def result(self, timeout: float | None = None) -> Any:
                assert post_started.wait(timeout=3.0)
                raise KeyboardInterrupt("first ctrl-c")

            def cancel(self) -> bool:
                return fut.cancel()

        return _Fut()

    try:
        monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 0.2)
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", first_kbi_rc)
        monkeypatch.setattr(sync_mod.threading, "Event", _SecondKBIEvent)
        with pytest.raises(KeyboardInterrupt) as kb2_info:
            SyncSandbox.create(client, image="python:3.12-slim", idempotency_key="second-kbi-key", wait=False)
        assert getattr(kb2_info.value, "idempotency_key", None) == "second-kbi-key"
        assert any("second-kbi-key" in n for n in getattr(kb2_info.value, "__notes__", []))
    finally:
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", orig_rc)
        monkeypatch.setattr(sync_mod.threading, "Event", orig_event_cls)
        client.close_sandbox_streams()

    # 2. Timed-out wait warning includes sandbox_id (when known during wait_until_active) AND caller stacklevel!
    wait_started = threading.Event()
    sent_keys: list[str] = []

    async def wait_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            sent_keys.append(request.headers["Idempotency-Key"])
            return httpx.Response(201, json={"id": "sb_warn_id", "name": "w", "status": "starting"})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sb_warn_id":
            wait_started.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"id": "sb_warn_id", "status": "starting"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_warn_id/stop":
            await asyncio.sleep(0.5)
            return httpx.Response(200, json={"id": "sb_warn_id", "status": "ended"})
        raise AssertionError(request.url)

    async_backend2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(wait_handler)),
    )
    client2 = Hedra(api_key="test-key", sandbox_async_client=async_backend2)

    def wait_kbi_rc(coro: Any, loop: Any) -> Any:
        fut = orig_rc(coro, loop)

        class _Fut2:
            def result(self, timeout: float | None = None) -> Any:
                assert wait_started.wait(timeout=3.0)
                raise KeyboardInterrupt("ctrl-c during wait")

            def cancel(self) -> bool:
                return fut.cancel()

        return _Fut2()

    try:
        monkeypatch.setattr(sync_mod, "_SYNC_INTERRUPT_CLEANUP_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", wait_kbi_rc)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(KeyboardInterrupt):
                SyncSandbox.create(client2, image="python:3.12-slim", probe_exec=False)
        rt_warns = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        assert len(rt_warns) == 1
        msg = str(rt_warns[0].message)
        assert sent_keys and f"idempotency_key={sent_keys[0]}" in msg
        assert "sandbox_id=sb_warn_id" in msg
        assert os.path.basename(rt_warns[0].filename) == os.path.basename(__file__)
    finally:
        monkeypatch.setattr(sync_mod.asyncio, "run_coroutine_threadsafe", orig_rc)
        client2.close_sandbox_streams()


def test_nf2_close_preserves_tracked_recovery_and_unblocks_futures_on_drain_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N-F2: close_sandbox_streams awaits tracked create recoveries without cancelling them,
    and on drain timeout fails pending runner futures before stopping the loop.
    """
    # Part 1: B's POST gets 502 -> recovery is running -> A calls close_sandbox_streams()
    # -> recovery MUST NOT be cancelled, /stop runs, and B gets sandbox_id with NO cleanup_error!
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 5.0)
    recovery_entered = threading.Event()
    stopped_ids: list[str] = []
    post_count = 0

    async def handler_502(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.url.path == "/v3/sandboxes":
            post_count += 1
            if post_count == 1:
                return httpx.Response(502, json={"error": {"code": "INTERNAL", "message": "bad gateway"}})
            recovery_entered.set()
            await asyncio.sleep(0.25)
            return httpx.Response(201, json={"id": "sb_502_rec", "name": "r", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_502_rec/stop":
            stopped_ids.append("sb_502_rec")
            return httpx.Response(200, json={"id": "sb_502_rec", "status": "ended"})
        raise AssertionError(request.url)

    ac1 = AsyncHedra(
        api_key="k",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_502)),
    )
    sc1 = Hedra(api_key="k", sandbox_async_client=ac1)
    b_exc: list[BaseException] = []

    def worker_b() -> None:
        try:
            SyncSandbox.create(sc1, image="python:3.12-slim", wait=False)
        except BaseException as exc:
            b_exc.append(exc)

    tb = threading.Thread(target=worker_b)
    tb.start()
    assert recovery_entered.wait(timeout=3.0)
    sc1.close_sandbox_streams()
    tb.join(timeout=5.0)
    assert not tb.is_alive()
    assert stopped_ids == ["sb_502_rec"]
    assert len(b_exc) == 1 and isinstance(b_exc[0], SandboxStreamError)
    assert b_exc[0].details.get("sandbox_id") == "sb_502_rec"
    assert "cleanup_error" not in b_exc[0].details

    # Part 2: Drain timeout MUST fail pending runner futures before loop.stop() so Thread B never hangs!
    monkeypatch.setattr(sync_mod, "_SYNC_CLOSE_DRAIN_TIMEOUT_SECONDS", 0.1)
    entered_hung = threading.Event()
    runner = sync_mod._SyncLoopRunner()

    async def uncancelable_recovery() -> None:
        task = asyncio.current_task()
        assert task is not None
        setattr(task, "_hedra_create_recovery", True)
        entered_hung.set()
        await asyncio.sleep(30.0)

    b2_exc: list[BaseException] = []

    def worker_b2() -> None:
        try:
            runner.run(uncancelable_recovery())
        except BaseException as exc:
            b2_exc.append(exc)

    tb2 = threading.Thread(target=worker_b2)
    tb2.start()
    assert entered_hung.wait(timeout=3.0)
    runner.close()
    tb2.join(timeout=3.0)
    assert not tb2.is_alive(), "Thread B hung forever after drain timeout!"
    assert len(b2_exc) == 1 and isinstance(b2_exc[0], RuntimeError)


async def test_409_in_progress_double_budget_avoided_and_code_only_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nits: exhausted 409 in-progress does NOT replay a second full window;
    _is_in_progress_conflict matches code=='already_in_progress' only.
    """
    assert sandbox_mod._is_in_progress_conflict(
        SandboxStreamError("already_in_progress", "anything", {"http_status": 409})
    )
    assert not sandbox_mod._is_in_progress_conflict(
        SandboxStreamError("conflict", "operation in progress", {"http_status": 409})
    )

    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 0.05)
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 5.0)
    post_count = 0

    def always_409(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        post_count += 1
        return httpx.Response(
            409,
            headers={"Retry-After": "0.02"},
            json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "still creating"}},
        )

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(always_409)),
    )
    t0 = time.monotonic()
    with pytest.raises(SandboxStreamError) as exc_info:
        await AsyncSandbox.create(client, image="python:3.12-slim", wait=False)
    elapsed = time.monotonic() - t0
    assert exc_info.value.code == "already_in_progress"
    assert "cleanup_error" not in exc_info.value.details
    assert elapsed < 1.0, f"exhausted 409 window must not run a second 5s recovery window (took {elapsed:.2f}s)"


async def test_nc3r_create_if_not_exists_recovery_never_stops_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """N-C3r: create_if_not_exists recovery skips /stop, so another worker that adopted
    the name through from_name is never disrupted (plain create(name=...) is in r5's N3-EP2 test).
    """
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 2.0)
    post_started = asyncio.Event()
    stopped_ids: list[str] = []
    post_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "GET" and request.url.path == "/v3/sandboxes/shared-worker":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            post_count += 1
            if post_count == 1:
                post_started.set()
                await asyncio.sleep(10.0)
            return httpx.Response(201, json={"id": "sb_named_1", "name": "shared-worker", "status": "active"})
        if request.url.path.endswith("/stop"):
            stopped_ids.append(request.url.path)
            return httpx.Response(200, json={})
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    caught: list[asyncio.CancelledError] = []

    async def _run() -> AsyncSandbox:
        try:
            return await AsyncSandbox.create_if_not_exists(client, "shared-worker", wait=False)
        except asyncio.CancelledError as ce:
            caught.append(ce)
            raise

    t = asyncio.create_task(_run())
    await asyncio.wait_for(post_started.wait(), timeout=2.0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t

    assert stopped_ids == [], "must NEVER stop a named sandbox during recovery"
    assert len(caught) == 1
    assert getattr(caught[0], "sandbox_id", None) == "sb_named_1"
    assert getattr(caught[0], "idempotency_key", None) is not None


# ------------------------------------------------------------------ 4. N2-cache


def test_n2_cache_bounded_lru_evicts_and_closes_idle_and_in_flight_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N2-cache: default sync client cache is bounded LRU, passes api_key explicitly,
    and closes an evicted client once nothing is in flight and the client is gone.
    """
    monkeypatch.setattr(sync_mod, "_default_sync_clients", {})
    monkeypatch.setattr(sync_mod, "_DEFAULT_SYNC_CLIENT_CACHE_MAXSIZE", 3)

    # Start an in-flight call on key-0 before evicting it!
    monkeypatch.setenv("HEDRA_API_KEY", "key-0")
    c0 = sync_mod._resolve_sync_client(None)
    assert c0._client_wrapper._get_api_key() == "key-0"
    r0, _ = c0._get_sandbox_sync_bridge()
    started = threading.Event()
    release = threading.Event()

    async def slow_op() -> str:
        started.set()
        # Long enough that only release.set() below ends it, however slow the machine is.
        await asyncio.to_thread(release.wait, 120.0)
        return "done-0"

    res_holder: list[str] = []
    worker = threading.Thread(target=lambda: res_holder.append(r0.run(slow_op())))
    worker.start()
    assert started.wait(timeout=3.0)

    # Cycle through 12 more distinct keys, starting runners on each to verify thread count stays bounded!
    for i in range(1, 13):
        monkeypatch.setenv("HEDRA_API_KEY", f"key-{i}")
        ci = sync_mod._resolve_sync_client(None)
        assert ci._client_wrapper._get_api_key() == f"key-{i}"
        ri, _ = ci._get_sandbox_sync_bridge()
        assert ri.run(asyncio.sleep(0, result=i)) == i

    assert len(sync_mod._default_sync_clients) == 3
    # r0 was evicted while in-flight -> NOT closed yet until slow_op returns and its client is gone.
    assert not r0._closed
    del c0
    assert not r0._closed, "the in-flight call still uses the runner"
    release.set()
    worker.join(timeout=30.0)
    assert res_holder == ["done-0"]
    assert r0._closed, "evicted runner must close once its call finished and its client was collected"

    # Clean up remaining 3 cached clients so test leaves no threads behind
    for rem in list(sync_mod._default_sync_clients.values()):
        sync_mod._close_evicted_default_sync_client(rem, same_pid=True)
    sync_mod._default_sync_clients.clear()


# ------------------------------------------------------------------ 5. N2-tty & N2-stdin


async def test_n2_tty_write_after_send_eof_fails_immediately_without_blocking() -> None:
    """N2-tty: after send_eof() on a live TTY process, send_stdin() and resize() fail
    immediately with failed_precondition instead of blocking on call.code().
    """

    class _KeepAliveTTYServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            async for frame in request_iterator:
                if frame.WhichOneof("frame") == "stdin_eof":
                    break
            # Process stays alive for 10s after stdin EOF (like a shell ignoring EOF or running a job)
            await asyncio.sleep(10.0)
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_KeepAliveTTYServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty_eof")
    try:
        async with stream.exec_tty(["sh"]) as tty:
            await tty.send_eof()
            t0 = time.monotonic()
            with pytest.raises(SandboxStreamError) as e1:
                await asyncio.wait_for(tty.send_stdin(b"after-eof"), timeout=1.0)
            assert e1.value.code == "failed_precondition"
            with pytest.raises(SandboxStreamError) as e2:
                await asyncio.wait_for(tty.resize(30, 100), timeout=1.0)
            assert e2.value.code == "failed_precondition"
            assert time.monotonic() - t0 < 1.0

        # Also test _handle_write_error directly when call.done() is False (no _stdin_closed short-circuit)
        class _HalfClosedCall:
            def done(self) -> bool:
                return False

            async def code(self) -> Any:
                raise AssertionError("must NOT await call.code() when call.done() is False!")

        from hedra.sandbox_stream.process import AsyncProcess
        from hedra.sandbox_stream.stream import AsyncTTYSession

        fake_tty = AsyncTTYSession(_HalfClosedCall())
        with pytest.raises(SandboxStreamError) as e3:
            await fake_tty._handle_write_error(asyncio.InvalidStateError("half-closed"))
        assert e3.value.code == "failed_precondition"

        class _HalfClosedProcCall(_HalfClosedCall):
            async def read(self) -> Any:
                await asyncio.sleep(10.0)
                return grpc.aio.EOF

            def cancel(self) -> bool:
                return True

        fake_proc = AsyncProcess(_HalfClosedProcCall())
        try:
            with pytest.raises(SandboxStreamError) as e4:
                await fake_proc._handle_write_error(asyncio.InvalidStateError("half-closed"))
            assert e4.value.code == "failed_precondition"
        finally:
            await fake_proc.kill()
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


async def test_n2_stdin_internal_after_exit_is_clean_and_unsupported_timeout_cached_across_exec_spawn_tty() -> None:
    """N2-stdin + nit:
    (a) INTERNAL status after exit_code frame is a clean end across exec, spawn, exec_tty;
    (b) unsupported timeout_seconds refusal is cached per (sandbox, replica) so subsequent
        exec (including large bytes stdin), spawn, and exec_tty omit timeout_seconds up front
        with exact client deadline;
    (c) spawn and exec_tty also transparently fall back on unsupported when called first.
    """
    seen_calls: list[tuple[list[str], int]] = []

    class _N2StdinServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            t_sec = int(first.start.timeout_seconds)
            seen_calls.append((argv, t_sec))
            if argv[0] == "exit-then-internal":
                yield session_pb2.ExecServerFrame(
                    data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"ok")
                )
                yield session_pb2.ExecServerFrame(exit_code=0)
                await context.abort(grpc.StatusCode.INTERNAL, "Internal error from Core")
            if argv[0] == "old-sup" and t_sec > 0:
                info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
                st = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="timeout unsupported")
                d = st.details.add()
                d.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
                d.value = info.SerializeToString()
                context.set_trailing_metadata((("grpc-status-details-bin", st.SerializeToString()),))
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds unsupported")
            buf = bytearray()
            if argv[0] == "old-sup" and len(argv) > 1 and argv[1] == "echo-stdin":
                async for frame in request_iterator:
                    if frame.WhichOneof("frame") == "stdin":
                        buf.extend(frame.stdin)
                    elif frame.WhichOneof("frame") == "stdin_eof":
                        break
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=bytes(buf) or b"ran")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_N2StdinServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        # (a) INTERNAL after exit_code=0 is clean on exec, spawn, exec_tty
        s1 = AsyncSandboxStream(mgr, "sb_int")
        res = await s1.exec(["exit-then-internal"], stdin=b"x" * 1024)
        assert res.exit_code == 0 and res.stdout == b"ok"

        async with await s1.spawn(["exit-then-internal"]) as p:
            assert await p.wait() == 0
            assert await p.stdout.read() == b"ok"

        async with s1.exec_tty(["exit-then-internal"]) as tty:
            out = b"".join([c async for c in tty.read_output()])
            assert out == b"ok" and tty.exit_code == 0

        # (b) First exec caches unsupported per (sandbox, replica); next exec with 200 KB bytes stdin omits timeout_seconds!
        seen_calls.clear()
        s_exec = AsyncSandboxStream(mgr, "sb_old_exec")
        r1 = await s_exec.exec(["old-sup"], timeout=30)
        assert r1.exit_code == 0
        assert mgr.is_exec_timeout_unsupported("sb_old_exec", 0) is True
        big_stdin = b"A" * 200_000
        r2 = await s_exec.exec(["old-sup", "echo-stdin"], stdin=big_stdin, timeout=30)
        assert r2.exit_code == 0 and len(r2.stdout) == 200_000
        # 1st call sent 30 -> retried 0; 2nd call sent 0 up front!
        assert [t for _, t in seen_calls] == [30, 0, 0]

        # (c) spawn fallback when called first on a fresh sandbox
        seen_calls.clear()
        s_spawn = AsyncSandboxStream(mgr, "sb_old_spawn")
        async with await s_spawn.spawn(["old-sup"], timeout=25) as p2:
            assert await p2.wait() == 0
            assert await p2.stdout.read() == b"ran"
        assert mgr.is_exec_timeout_unsupported("sb_old_spawn", 0) is True
        assert [t for _, t in seen_calls] == [25, 0]

        # (d) exec_tty fallback when called first on a fresh sandbox
        seen_calls.clear()
        s_tty = AsyncSandboxStream(mgr, "sb_old_tty")
        async with s_tty.exec_tty(["old-sup"], timeout=20) as tty2:
            out2 = b"".join([c async for c in tty2.read_output()])
            assert out2 == b"ran" and tty2.exit_code == 0
        assert mgr.is_exec_timeout_unsupported("sb_old_tty", 0) is True
        assert [t for _, t in seen_calls] == [20, 0]

        # (e) After unsupported fallback (cached), timeout=3600 uses exact 3600s client timeout (not 3960s)!
        captured_call_timeouts: list[float | None] = []
        orig_stub_cls = session_pb2_grpc.SessionServiceStub

        class _SpyStub(orig_stub_cls):  # type: ignore[misc,valid-type]
            def __init__(self, ch: Any) -> None:
                super().__init__(ch)
                orig_exec = self.Exec

                def _wrapped_exec(*args: Any, **kwargs: Any) -> Any:
                    captured_call_timeouts.append(kwargs.get("timeout"))
                    return orig_exec(*args, **kwargs)

                self.Exec = _wrapped_exec

        setattr(session_pb2_grpc, "SessionServiceStub", _SpyStub)
        try:
            r_exact = await s_exec.exec(["old-sup"], timeout=3600)
            assert r_exact.exit_code == 0
            assert captured_call_timeouts == [3600.0]
        finally:
            setattr(session_pb2_grpc, "SessionServiceStub", orig_stub_cls)
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ 6. N-A3 real pause() -> resume()


async def test_na3_real_pause_and_resume_preserves_explicit_none_and_skips_3600_for_command() -> None:
    """N-A3: real sb.pause() (fallback snapshot) preserves explicit stop_after_inactive_seconds=None
    on resume(snap), while resume(snap, command=[...]) of an idle-defaulted sandbox never inherits 3600.
    """
    create_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            body = json.loads(request.content.decode())
            create_bodies.append(body)
            return httpx.Response(201, json={"id": f"sb_{len(create_bodies)}", "name": "x", "status": "active"})
        if request.method == "POST" and request.url.path.endswith("/pause"):
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not enabled"}})
        if request.method == "POST" and request.url.path.endswith("/snapshots"):
            return httpx.Response(
                201, json={"id": f"snap_{len(create_bodies)}", "status": "ready", "image": "reg/snap@sha256:abc"}
            )
        if request.method == "POST" and request.url.path.endswith("/stop"):
            return httpx.Response(200, json={"id": "x", "status": "ended"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    # 1. Explicit None -> real pause() -> resume() must keep None (no 3600!)
    sb_none = await AsyncSandbox.create(client, stop_after_inactive_seconds=None, wait=False)
    assert "stop_after_inactive_seconds" not in create_bodies[0]
    snap_none = await sb_none.pause()
    assert snap_none.source_config is not None
    assert "stop_after_inactive_seconds" in snap_none.source_config
    assert snap_none.source_config["stop_after_inactive_seconds"] is None
    await AsyncSandbox.resume(client, snap_none, wait=False)
    assert "stop_after_inactive_seconds" not in create_bodies[1]

    # 2. Idle-defaulted -> real pause() -> resume(command=[...]) must NOT inherit 3600!
    sb_def = await AsyncSandbox.create(client, wait=False)
    assert create_bodies[2]["stop_after_inactive_seconds"] == 3600
    snap_def = await sb_def.pause()
    assert snap_def.source_config is not None
    assert "stop_after_inactive_seconds" not in snap_def.source_config
    await AsyncSandbox.resume(client, snap_def, command=["python", "train.py"], wait=False)
    assert "stop_after_inactive_seconds" not in create_bodies[3]


# ------------------------------------------------------------------ 7. N-F6 & rename nits


async def test_nf6_rename_symlink_to_dir_same_path_and_tricky_dir_name(tmp_path: Path) -> None:
    """N-F6 + nits:
    - rename('/w/f', '/w/lnk') where lnk -> /w/real_dir replaces the symlink (doesn't move into /w/real_dir/f);
    - rename(p, p) succeeds for existing p and raises not_found for missing p;
    - rename(f, '/w/No such file') where target is a dir raises invalid_argument (not not_found).
    """

    class _RealShServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            proc = await asyncio.create_subprocess_exec(
                *list(first.start.argv),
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
            p = Path(request.path)
            st = p.lstat()
            return session_pb2.FsStatResponse(
                info=session_pb2.FsFileInfo(
                    path=request.path,
                    name=p.name,
                    type=session_pb2.FS_FILE_TYPE_FILE,
                    size=st.st_size,
                    mode=st.st_mode & 0o7777,
                )
            )

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RealShServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_ren_r3")
    try:
        # 1. Symlink to directory is replaced (POSIX rename(2) semantics), NOT moved into target dir!
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        lnk = tmp_path / "lnk"
        lnk.symlink_to(real_dir)
        src = tmp_path / "f.txt"
        src.write_bytes(b"hello")
        info = await stream.fs.rename(str(src), str(lnk))
        assert info is not None and info.path == str(lnk)
        assert not lnk.is_symlink() and lnk.is_file() and lnk.read_bytes() == b"hello"
        assert not src.exists()
        assert not (real_dir / "f.txt").exists()

        # 2. rename(p, p) succeeds for existing file and raises not_found for missing file
        same_info = await stream.fs.rename(str(lnk), str(lnk))
        assert same_info is not None and same_info.path == str(lnk)
        with pytest.raises(SandboxStreamError) as miss_same:
            await stream.fs.rename(str(tmp_path / "ghost"), str(tmp_path / "ghost"))
        assert miss_same.value.code == "not_found"

        # 3. Directory named "No such file" maps to invalid_argument (not not_found!)
        tricky_dir = tmp_path / "No such file"
        tricky_dir.mkdir()
        with pytest.raises(SandboxStreamError) as dir_exc:
            await stream.fs.rename(str(lnk), str(tricky_dir))
        assert dir_exc.value.code == "invalid_argument"
        assert lnk.exists()
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)


# ------------------------------------------------------------------ 8. Remaining nits


async def test_nits_session_pid_reset_metrics_sandbox_body_enospc_hardlink_and_dockerignore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers session.py owner-pid reset on close, namespace.py metrics sandbox-body guard,
    sandbox.py ENOSPC blob fallback, stream.py missing hardlink target -> invalid_argument,
    and image.py BuildKit .dockerignore edge cases.
    """
    # 1. session.py: use -> aclose() -> fork succeeds (owner pid cleared when last channel closes)
    monkeypatch.setattr(session_mod, "_GRPC_OWNER_PID", None)
    monkeypatch.setattr(session_mod, "_ACTIVE_GRPC_CHANNELS", 0)

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url="127.0.0.1:59998",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr1 = AsyncSandboxSessionManager(mint, insecure=True)
    mgr1._get_or_create_channel("127.0.0.1:59998")
    assert session_mod._GRPC_OWNER_PID == os.getpid()
    await mgr1.aclose()
    assert session_mod._GRPC_OWNER_PID is None

    fake_child_pid = os.getpid() + 54321
    monkeypatch.setattr(os, "getpid", lambda: fake_child_pid)
    mgr2 = AsyncSandboxSessionManager(mint, insecure=True)
    try:
        ch = mgr2._get_or_create_channel("127.0.0.1:59998")
        assert ch is not None
    finally:
        await mgr2.aclose()
        monkeypatch.undo()

    # 2. namespace.py: metrics() rejects a sandbox resource body when a sandbox named "metrics" exists
    def metrics_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "sb_m", "name": "metrics", "status": "active"})

    ac = AsyncHedra(api_key="k", httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(metrics_handler)))
    sc = Hedra(api_key="k", sandbox_async_client=ac)
    try:
        with pytest.raises(SandboxStreamError) as am_exc:
            await ac.sandboxes.metrics()
        assert am_exc.value.code == "unimplemented"
        with pytest.raises(SandboxStreamError) as sm_exc:
            sc.sandboxes.metrics()
        assert sm_exc.value.code == "unimplemented"
    finally:
        sc.close_sandbox_streams()
        await ac.aclose_sandbox_streams()

    # 3. sandbox.py: ENOSPC (OSError) in _pack_deterministic_tar_gz_to_tempfile falls back cleanly to gRPC
    src_file = tmp_path / "enospc.bin"
    src_file.write_bytes(b"Z" * 512)
    monkeypatch.setattr(
        sandbox_mod,
        "_pack_deterministic_tar_gz_to_tempfile",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(28, "No space left on device")),
    )
    sb_enospc = AsyncSandbox(ac, {"id": "sb_enospc", "status": "active"})
    assert await sb_enospc._try_blob_cp_to(src_file, "/work/enospc.bin", blob_threshold_bytes=64) is False
    monkeypatch.undo()

    # 4. stream.py: hardlink to a missing tar member raises SandboxStreamError("invalid_argument"), not FileNotFoundError
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        lnk_ti = tarfile.TarInfo(name="dangling_hardlink")
        lnk_ti.type = tarfile.LNKTYPE
        lnk_ti.linkname = "missing_target.txt"
        tf.addfile(lnk_ti)
    buf.seek(0)
    dest = tmp_path / "extract_hl"
    dest.mkdir()
    with pytest.raises(SandboxStreamError) as hl_exc:
        _extract_tar(buf, str(dest), ".", ".", umask=0o022)
    assert hl_exc.value.code == "invalid_argument"

    # 5. image.py: BuildKit .dockerignore edge cases + T1 dockerignore mutants (?, a/**/b, trailing **, [^x], [!x])
    ctx = tmp_path / "dk_ctx"
    for rel in (
        "bom.tmp",
        "!bang.txt",
        "a.txt",
        "b.txt",
        "star*.txt",
        "starX.txt",
        "x_norm.txt",
        "#indented.txt",
        "#col0.txt",
        "q1.dat",
        "q12.dat",
        "q/.dat",
        "a/b",
        "a/m/n/b",
        "trail/deep/file.txt",
        "neg_a.log",
        "neg_z.log",
    ):
        p = ctx / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v")
    (ctx / ".dockerignore").write_text(
        "\ufeff*.tmp\n"
        "# col0 comment (#col0.txt should NOT be ignored)\n"
        "  #indented.txt\n"
        "[!a].txt\n"
        "star\\*.txt\n"
        "d1/../x_norm.txt\n"
        "q?.dat\n"
        "a/**/b\n"
        "trail/**\n"
        "neg_[^a].log\n",
        encoding="utf-8",
    )
    tar_bytes, _ = _pack_build_context(str(ctx))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "bom.tmp" not in names  # BOM stripped on line 1
    assert "#col0.txt" in names  # column-0 # is a comment
    assert "#indented.txt" not in names  # indented # is NOT a comment in BuildKit
    assert "!bang.txt" not in names or "a.txt" not in names  # [!a].txt matches literal ! or a (not b!)
    assert "a.txt" not in names
    assert "b.txt" in names  # [!a] is NOT negation in BuildKit!
    assert "star*.txt" not in names  # backslash-escaped \* matches literal *
    assert "starX.txt" in names  # backslash-escaped \* does NOT act as wildcard
    assert "x_norm.txt" not in names  # d1/../x_norm.txt normalized to x_norm.txt
    assert "q1.dat" not in names and "q12.dat" in names  # ? matches single char
    assert "q/.dat" in names  # ? never matches "/"
    assert "a/b" not in names and "a/m/n/b" not in names  # a/**/b matches 0+ dirs
    assert "trail/deep/file.txt" not in names  # trailing /** matches descendants
    assert "neg_z.log" not in names and "neg_a.log" in names  # [^a] negates a


# ------------------------------------------------------------------ 9. T1 mutation survivors


async def test_t1_mutation_survivors_post_loop_r30_r12_i8_secret_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills remaining T1 mutation survivors:
    - POST loop: in-window 5xx arm, full retryable set (408/429/500/502/503/504), permanent 4xx during recovery
    - Double-cancel shield on POST recovery + aclose registration
    - R30: every site (Secret.adelete, create_if_not_exists, terminate, close_tunnel, recovery stop) & every token
    - R12: send_eof / resize / process write & read UNAUTHENTICATED invalidation
    - I8: stdin_stream (AsyncIterable) never retried on UNAUTHENTICATED or unsupported
    - .env error never leaks secret value; Image.env escapes \\$
    """
    # 1. POST loop in-window 5xx arm (max_retries=0, 409 then two 503s -> still succeeds inside 409 window!)
    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 3.0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(sandbox_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    seq_calls = 0

    def in_window_5xx(request: httpx.Request) -> httpx.Response:
        nonlocal seq_calls
        seq_calls += 1
        if seq_calls == 1:
            return httpx.Response(409, json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}})
        if seq_calls in (2, 3):
            return httpx.Response(503, json={"error": {"code": "UNAVAILABLE", "message": "blip"}})
        return httpx.Response(201, json={"id": "sb_inwin", "status": "active"})

    c_win = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(in_window_5xx))
    )
    sb_win = await AsyncSandbox.create(c_win, wait=False)
    assert sb_win.id == "sb_inwin" and seq_calls == 4

    # 2. Full retryable HTTP status set (408, 429, 500, 502, 503, 504)
    for code in (408, 429, 500, 502, 503, 504):
        n = 0

        def status_handler(request: httpx.Request, _code: int = code) -> httpx.Response:
            nonlocal n
            n += 1
            if n == 1:
                return httpx.Response(_code, json={"error": {"code": "RETRYABLE", "message": "try again"}})
            return httpx.Response(201, json={"id": f"sb_{_code}", "status": "active"})

        c_st = AsyncHedra(
            api_key="k", max_retries=1, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(status_handler))
        )
        sb_st = await AsyncSandbox.create(c_st, wait=False)
        assert sb_st.id == f"sb_{code}" and n == 2

    # 3. Permanent 4xx during recovery aborts immediately on attempt 1 (does NOT loop until budget!)
    rec_4xx_calls = 0

    def rec_4xx(request: httpx.Request) -> httpx.Response:
        nonlocal rec_4xx_calls
        rec_4xx_calls += 1
        return httpx.Response(400, json={"error": {"code": "INVALID_ARGUMENT", "message": "bad payload"}})

    c_4xx = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(rec_4xx))
    )
    leaked, rec_err = await sandbox_mod._recover_and_stop_post_leak(c_4xx, {"image": "x"}, "k-4xx", budget_seconds=5.0)
    assert leaked is None and isinstance(rec_err, SandboxStreamError) and rec_4xx_calls == 1

    # 4. Double-cancel shield on POST recovery + aclose registration
    monkeypatch.undo()
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 3.0)
    post1_in = asyncio.Event()
    rec_in = asyncio.Event()
    rec_stopped = asyncio.Event()
    p_cnt = 0

    async def dbl_cancel_handler(request: httpx.Request) -> httpx.Response:
        nonlocal p_cnt
        if request.url.path == "/v3/sandboxes":
            p_cnt += 1
            if p_cnt == 1:
                post1_in.set()
                await asyncio.sleep(10.0)
            rec_in.set()
            await asyncio.sleep(0.15)
            return httpx.Response(201, json={"id": "sb_dbl_post", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_dbl_post/stop":
            rec_stopped.set()
            return httpx.Response(200, json={"id": "sb_dbl_post", "status": "ended"})
        raise AssertionError(request.url)

    c_dbl = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(dbl_cancel_handler))
    )
    caught_dbl: list[asyncio.CancelledError] = []

    async def _run_dbl() -> AsyncSandbox:
        try:
            return await AsyncSandbox.create(c_dbl, wait=False)
        except asyncio.CancelledError as ce:
            caught_dbl.append(ce)
            raise

    t_dbl = asyncio.create_task(_run_dbl())
    await asyncio.wait_for(post1_in.wait(), timeout=2.0)
    t_dbl.cancel()  # 1st cancel -> starts shielded POST recovery
    await asyncio.wait_for(rec_in.wait(), timeout=2.0)
    t_dbl.cancel()  # 2nd cancel during POST recovery -> shield keeps recovery alive!
    with pytest.raises(asyncio.CancelledError):
        await t_dbl
    assert getattr(caught_dbl[0], "cleanup_error", None) is not None
    await c_dbl.aclose_sandbox_streams()
    assert rec_stopped.is_set(), "shielded POST recovery must finish and aclose must await it"

    # 5. R30: EVERY token in _UNAVAILABLE_404_PHRASES + EVERY site (Secret.adelete, create_if_not_exists,
    #    terminate, close_tunnel, recovery stop) must raise unimplemented (NOT swallow 404)!
    for phrase in ("is not available", "not enabled", "disabled", "unhandled", "Not Found"):

        def unimpl_404(request: httpx.Request, _msg: str = phrase) -> httpx.Response:
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": _msg}})

        c_r30 = AsyncHedra(
            api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(unimpl_404))
        )
        with pytest.raises(SandboxStreamError) as e_sec:
            await Secret.adelete("MY_SEC", client=c_r30)
        assert e_sec.value.code == "unimplemented"

        with pytest.raises(SandboxStreamError) as e_cine:
            await AsyncSandbox.create_if_not_exists(c_r30, "named-sb", wait=False)
        assert e_cine.value.code == "unimplemented"

        sb_r30 = AsyncSandbox(c_r30, {"id": "sb_r30", "status": "active"})
        with pytest.raises(SandboxStreamError) as e_term:
            await sb_r30.terminate()
        assert e_term.value.code == "unimplemented"

        with pytest.raises(SandboxStreamError) as e_tun:
            await sb_r30.close_tunnel(8080)
        assert e_tun.value.code == "unimplemented"

    # Recovery stop hitting unimplemented 404 must return cleanup_err (NOT treat as already stopped!)
    def rec_stop_unimpl(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_r30_rec", "status": "active"})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not enabled"}})

    c_rec30 = AsyncHedra(
        api_key="k", max_retries=0, httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(rec_stop_unimpl))
    )
    lid, lerr = await sandbox_mod._recover_and_stop_post_leak(c_rec30, {"image": "x"}, "k-r30", stop_recovered=True)
    assert lid == "sb_r30_rec" and isinstance(lerr, SandboxStreamError) and lerr.code == "unimplemented"

    # 6. R12 (send_eof, resize, process write & read invalidation) + I8 (stdin_stream never retried)
    r12_mode = "unauth_all"
    exec_attempts = 0

    class _R12I8Servicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            nonlocal exec_attempts
            exec_attempts += 1
            await request_iterator.__anext__()
            if r12_mode == "unauth_all":
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
            if r12_mode == "unsupported":
                info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
                st = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="no timeout")
                d = st.details.add()
                d.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
                d.value = info.SerializeToString()
                context.set_trailing_metadata((("grpc-status-details-bin", st.SerializeToString()),))
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, "unsupported")
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_R12I8Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    mint_count = 0

    async def mint_r12(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_count
        mint_count += 1
        return SessionCredentials(
            token=f"tok-{mint_count}",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint_r12, insecure=True)
    s_r12 = AsyncSandboxStream(mgr, "sb_r12_all")
    try:
        # TTY send_eof invalidates token
        async with s_r12.exec_tty(["sh"]) as tty_eof:
            await asyncio.wait_for(asyncio.shield(tty_eof._pump_task), timeout=5.0)
            await _wait_rpc_done(tty_eof._call)
            with pytest.raises(SandboxStreamError) as e_eof:
                await tty_eof.send_eof()
            assert e_eof.value.code == "unauthenticated"
        assert ("sb_r12_all", 0) not in mgr._credentials

        # TTY resize invalidates token
        async with s_r12.exec_tty(["sh"]) as tty_rsz:
            await asyncio.wait_for(asyncio.shield(tty_rsz._pump_task), timeout=5.0)
            await _wait_rpc_done(tty_rsz._call)
            with pytest.raises(SandboxStreamError) as e_rsz:
                await tty_rsz.resize(40, 120)
            assert e_rsz.value.code == "unauthenticated"
        assert ("sb_r12_all", 0) not in mgr._credentials

        # AsyncProcess write_stdin invalidates token
        async with await s_r12.spawn(["sh"]) as p_wr:
            await _wait_rpc_done(p_wr._call)
            with pytest.raises(SandboxStreamError) as e_pwr:
                await p_wr.write_stdin(b"hi")
            assert e_pwr.value.code == "unauthenticated"
        assert ("sb_r12_all", 0) not in mgr._credentials

        # AsyncProcess read (_pump) invalidates token
        async with await s_r12.spawn(["sh"]) as p_rd:
            with pytest.raises(SandboxStreamError) as e_prd:
                await p_rd.wait()
            assert e_prd.value.code == "unauthenticated"
        assert ("sb_r12_all", 0) not in mgr._credentials

        # I8: AsyncIterable stdin_stream MUST NOT retry on UNAUTHENTICATED or unsupported
        async def one_shot_stdin() -> AsyncIterator[bytes]:
            await asyncio.sleep(0.05)
            yield b"payload"

        exec_attempts = 0
        with pytest.raises(SandboxStreamError) as e_i8_auth:
            await s_r12.exec(["cat"], stdin=one_shot_stdin())
        assert e_i8_auth.value.code == "unauthenticated"
        assert exec_attempts == 1, "AsyncIterable stdin must not be retried on UNAUTHENTICATED"

        r12_mode = "unsupported"
        exec_attempts = 0
        s_i8 = AsyncSandboxStream(mgr, "sb_i8_unsup")
        with pytest.raises(SandboxStreamError) as e_i8_unsup:
            await s_i8.exec(["cat"], stdin=one_shot_stdin(), timeout=10)
        assert e_i8_unsup.value.code == "unsupported"
        assert exec_attempts == 1, "AsyncIterable stdin must not be retried on unsupported"
    finally:
        await mgr.aclose()
        await server.stop(grace=0.5)

    # 7. .env error never leaks secret value; Image.env escapes \$
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("SUPER_SECRET_TOKEN_LINE_WITHOUT_EQUALS_XYZ987\n", encoding="utf-8")
    with pytest.raises(ValueError) as env_err:
        Secret.from_dotenv(dotenv_path)
    assert "SUPER_SECRET_TOKEN_LINE_WITHOUT_EQUALS_XYZ987" not in str(env_err.value)

    df = Image.debian_slim().env({"API_PASS": "p@ss$WORD"}).to_dockerfile()
    assert r"p@ss\$WORD" in df


def test_t1_close_drain_cancels_and_awaits_pending_task() -> None:
    """T1 mutation gap: close() cancels non-recovery pending tasks AND awaits their finally cleanup."""
    runner = sync_mod._SyncLoopRunner()
    started = threading.Event()
    cancelled = threading.Event()
    cleanup_finished = threading.Event()

    async def task_with_async_finally() -> None:
        started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            await asyncio.sleep(0.08)  # > 0.01s mutant drain timeout!
            cleanup_finished.set()

    def run_bg() -> None:
        try:
            runner.run(task_with_async_finally())
        except BaseException:
            pass

    t = threading.Thread(target=run_bg)
    t.start()
    assert started.wait(timeout=3.0)
    close_started = time.monotonic()
    runner.close()
    assert time.monotonic() - close_started < 5.0, "close() must cancel the task, not wait out its 10 s sleep"
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert cancelled.is_set(), "close() must cancel non-recovery pending tasks"
    assert cleanup_finished.is_set(), "close() must cancel AND await non-recovery pending tasks past 0.08s"
