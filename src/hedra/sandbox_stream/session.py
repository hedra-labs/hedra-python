"""Session JWT caching and shared ``grpc.aio.Channel`` management for sandboxes."""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import TYPE_CHECKING, Any

from ._grpc import require_grpc
from .errors import SandboxStreamError

if TYPE_CHECKING:
    import grpc.aio  # type: ignore[import-untyped]

_GRPC_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("grpc.max_receive_message_length", 8 << 20),
    ("grpc.keepalive_time_ms", 30_000),
)
_DEFAULT_REFRESH_MARGIN = timedelta(seconds=60)
_GRPC_OWNER_PID: int | None = None
_ACTIVE_GRPC_CHANNELS: int = 0
_GRPC_PID_LOCK = threading.Lock()

SessionMinter = Callable[..., Awaitable["SessionCredentials"]]


def _minter_accepts_scopes(mint_session: SessionMinter) -> bool:
    try:
        sig = inspect.signature(mint_session)
    except (TypeError, ValueError):
        return False
    scopes_param = sig.parameters.get("scopes")
    if scopes_param is not None and scopes_param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


_SessionCacheKey = tuple[str, int] | tuple[str, int, tuple[str, ...]]


def _canonical_scopes(scopes: Sequence[str] | None) -> tuple[str, ...]:
    if isinstance(scopes, (str, bytes)):
        raise TypeError("scopes must be a sequence of scope strings, not str/bytes")
    if not scopes:
        return ()
    return tuple(sorted(set(scopes)))


def _cache_key(sandbox: str, replica: int, scopes: Sequence[str] | None = None) -> _SessionCacheKey:
    scope_key = _canonical_scopes(scopes)
    if scope_key:
        return (sandbox, replica, scope_key)
    return (sandbox, replica)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_broker_target(broker_url: str, *, default_insecure: bool) -> tuple[str, bool]:
    raw = broker_url.strip()
    if raw.startswith("http://"):
        return raw[len("http://") :].rstrip("/"), True
    if raw.startswith("https://"):
        return raw[len("https://") :].rstrip("/"), False
    return raw.rstrip("/"), default_insecure


def _is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, SandboxStreamError):
        return exc.code == "unauthenticated"
    grpc_aio = sys.modules.get("grpc.aio")
    grpc_mod = sys.modules.get("grpc")
    if grpc_aio is not None and grpc_mod is not None:
        aio_err = getattr(grpc_aio, "AioRpcError", None)
        if isinstance(aio_err, type) and isinstance(exc, aio_err):
            code_fn = getattr(exc, "code", None)
            return callable(code_fn) and bool(code_fn() == grpc_mod.StatusCode.UNAUTHENTICATED)
    return False


@dataclass(frozen=True)
class SessionCredentials:
    """Short-lived broker JWT and endpoint returned by ``POST /sandboxes/{sandbox}/session``."""

    token: str
    broker_url: str
    expires_at: datetime

    def __repr__(self) -> str:
        return f"SessionCredentials(token='<redacted>', broker_url={self.broker_url!r}, expires_at={self.expires_at!r})"


class AsyncSandboxSessionManager:
    """Caches sandbox session JWTs and shares one ``grpc.aio.Channel`` per ``broker_url``.

    - Maintains a single ``grpc.aio.Channel`` per ``broker_url`` configured with
      an 8 MiB max receive message size and 30 s HTTP/2 keepalive.
    - Caches minted JWTs keyed by ``(sandbox_id, replica)`` for unscoped
      sessions and ``(sandbox_id, replica, scopes)`` for scoped sessions (such
      as ``("sandbox:read",)`` for ``logs()``), transparently re-minting when
      ``now >= expires_at - 60s`` or upon an auth failure.
    - When ``scopes`` are requested, ``mint_session`` is called with the
      ``scopes=...`` keyword argument if its signature accepts ``scopes`` or
      ``**kwargs``; otherwise it is called as ``mint_session(sandbox, replica)``.
    """

    def __init__(
        self,
        mint_session: SessionMinter,
        *,
        insecure: bool = False,
        root_certificates: bytes | None = None,
        refresh_margin: timedelta = _DEFAULT_REFRESH_MARGIN,
        clock: Callable[[], datetime] | None = None,
        grpc_options: Sequence[tuple[str, Any]] | None = None,
    ) -> None:
        self._mint_session = mint_session
        self._mint_accepts_scopes = _minter_accepts_scopes(mint_session)
        self._insecure = insecure
        self._root_certificates = root_certificates
        self._refresh_margin = refresh_margin
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self._grpc_options: tuple[tuple[str, Any], ...] = (
            tuple(grpc_options) if grpc_options is not None else _GRPC_OPTIONS
        )
        self._state_lock = threading.Lock()
        self._channels: dict[tuple[str, int], grpc.aio.Channel] = {}
        self._channel_loops: dict[tuple[str, int], asyncio.AbstractEventLoop | None] = {}
        self._credentials: dict[_SessionCacheKey, SessionCredentials] = {}
        self._key_locks: dict[tuple[_SessionCacheKey, int], asyncio.Lock] = {}
        self._lock_loops: dict[tuple[_SessionCacheKey, int], asyncio.AbstractEventLoop | None] = {}
        self._unsupported_exec_timeout: set[tuple[str, int]] = set()
        self._close_generation: int = 0
        self._on_channel_opened: Callable[[AsyncSandboxSessionManager], None] | None = None

    def is_exec_timeout_unsupported(self, sandbox: str, replica: int = 0) -> bool:
        """Return True if ``(sandbox, replica)`` previously rejected ``ExecStart.timeout_seconds``."""
        return (sandbox, replica) in self._unsupported_exec_timeout

    def mark_exec_timeout_unsupported(self, sandbox: str, replica: int = 0) -> None:
        """Remember that ``(sandbox, replica)`` rejects ``ExecStart.timeout_seconds``."""
        self._unsupported_exec_timeout.add((sandbox, replica))

    def _now(self) -> datetime:
        return _ensure_utc(self._clock())

    def _is_valid(self, creds: SessionCredentials) -> bool:
        return self._now() < (_ensure_utc(creds.expires_at) - self._refresh_margin)

    @staticmethod
    def _current_loop() -> asyncio.AbstractEventLoop | None:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _lock_for(self, key: _SessionCacheKey) -> asyncio.Lock:
        loop = self._current_loop()
        lock_key = (key, id(loop) if loop is not None else 0)
        with self._state_lock:
            lock = self._key_locks.get(lock_key)
            if lock is None:
                lock = asyncio.Lock()
                self._key_locks[lock_key] = lock
                self._lock_loops[lock_key] = loop
            return lock

    def _drop_closed_loop_channels(self) -> None:
        global _GRPC_OWNER_PID, _ACTIVE_GRPC_CHANNELS
        with self._state_lock:
            stale_keys = [
                ch_key
                for ch_key, ch_loop in list(self._channel_loops.items())
                if ch_loop is not None and ch_loop.is_closed()
            ]
            for ch_key in stale_keys:
                self._channels.pop(ch_key, None)
                self._channel_loops.pop(ch_key, None)
            stale_lock_keys = [
                lock_key
                for lock_key, lock_loop in list(self._lock_loops.items())
                if lock_loop is not None and lock_loop.is_closed()
            ]
            for lock_key in stale_lock_keys:
                self._key_locks.pop(lock_key, None)
                self._lock_loops.pop(lock_key, None)
        if not stale_keys:
            return
        with _GRPC_PID_LOCK:
            if _GRPC_OWNER_PID == os.getpid():
                _ACTIVE_GRPC_CHANNELS = max(0, _ACTIVE_GRPC_CHANNELS - len(stale_keys))
                if _ACTIVE_GRPC_CHANNELS == 0:
                    _GRPC_OWNER_PID = None

    def _get_or_create_channel(self, broker_url: str) -> grpc.aio.Channel:
        global _GRPC_OWNER_PID, _ACTIVE_GRPC_CHANNELS
        self._drop_closed_loop_channels()
        current_pid = os.getpid()
        with _GRPC_PID_LOCK:
            if _GRPC_OWNER_PID is not None and _GRPC_OWNER_PID != current_pid:
                raise RuntimeError(
                    "gRPC was used before os.fork(); use multiprocessing 'spawn' or 'forkserver' start method"
                )
        if not broker_url or not broker_url.strip():
            raise SandboxStreamError("internal", "the api named no broker for this session")
        loop = self._current_loop()
        ch_key = (broker_url, id(loop) if loop is not None else 0)
        with self._state_lock:
            channel = self._channels.get(ch_key)
        if channel is not None:
            return channel

        target, use_insecure = _parse_broker_target(broker_url, default_insecure=self._insecure)
        if not target:
            raise SandboxStreamError("internal", "the api named no broker for this session")

        grpc, grpc_aio = require_grpc()
        if use_insecure:
            channel = grpc_aio.insecure_channel(target, options=self._grpc_options)
        else:
            creds = grpc.ssl_channel_credentials(root_certificates=self._root_certificates)
            channel = grpc_aio.secure_channel(target, creds, options=self._grpc_options)
        with _GRPC_PID_LOCK:
            if _GRPC_OWNER_PID is None:
                _GRPC_OWNER_PID = current_pid
                _ACTIVE_GRPC_CHANNELS = 1
            elif _GRPC_OWNER_PID != current_pid:
                raise RuntimeError(
                    "gRPC was used before os.fork(); use multiprocessing 'spawn' or 'forkserver' start method"
                )
            else:
                _ACTIVE_GRPC_CHANNELS += 1
        with self._state_lock:
            self._channels[ch_key] = channel
            self._channel_loops[ch_key] = loop
        on_opened = self._on_channel_opened
        if on_opened is not None:
            on_opened(self)
        return channel

    async def get_session(
        self,
        sandbox: str,
        replica: int = 0,
        *,
        force_refresh: bool = False,
        stale_token: str | None = None,
        scopes: Sequence[str] | None = None,
    ) -> tuple[grpc.aio.Channel, SessionCredentials]:
        """Return ``(channel, credentials)`` for ``(sandbox, replica, scopes)``.

        Reuses a cached JWT while ``now < expires_at - 60s`` unless
        ``force_refresh=True``. When ``stale_token`` is provided with
        ``force_refresh=True``, another coroutine's concurrent refresh to a
        newer token is reused instead of double-minting.
        """
        scope_key = _canonical_scopes(scopes)
        key = _cache_key(sandbox, replica, scope_key)
        generation = self._close_generation
        cached = self._credentials.get(key)
        if not force_refresh and cached is not None and self._is_valid(cached):
            return self._get_or_create_channel(cached.broker_url), cached

        async with self._lock_for(key):
            if self._close_generation != generation:
                raise SandboxStreamError("cancelled", "session manager closed during session mint")
            cached = self._credentials.get(key)
            if cached is not None and self._is_valid(cached):
                if not force_refresh:
                    return self._get_or_create_channel(cached.broker_url), cached
                if stale_token is not None and cached.token != stale_token:
                    return self._get_or_create_channel(cached.broker_url), cached

            if scope_key and self._mint_accepts_scopes:
                creds = await self._mint_session(sandbox, replica, scopes=list(scope_key))
            else:
                creds = await self._mint_session(sandbox, replica)
            if self._close_generation != generation:
                raise SandboxStreamError("cancelled", "session manager closed during session mint")
            self._credentials[key] = creds
            return self._get_or_create_channel(creds.broker_url), creds

    def invalidate(
        self,
        sandbox: str,
        replica: int = 0,
        *,
        token: str | None = None,
        scopes: Sequence[str] | None = None,
    ) -> None:
        """Evict the cached JWT for ``(sandbox, replica, scopes)``.

        If ``token`` is given, evicts only when the cached entry still holds
        that exact token. If both ``token`` and ``scopes`` are omitted, evicts
        every cached scope bucket for ``(sandbox, replica)``.
        """
        if token is None and scopes is None:
            for existing_key in [k for k in self._credentials if k[0] == sandbox and k[1] == replica]:
                self._credentials.pop(existing_key, None)
            return
        key = _cache_key(sandbox, replica, scopes)
        cached = self._credentials.get(key)
        if cached is None:
            return
        if token is not None and cached.token != token:
            return
        self._credentials.pop(key, None)

    async def aclose_for_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Close only channels created on ``loop`` (leaving channels on other loops untouched)."""
        global _GRPC_OWNER_PID, _ACTIVE_GRPC_CHANNELS
        self._drop_closed_loop_channels()
        loop_id = id(loop)
        channels: list[grpc.aio.Channel] = []
        with self._state_lock:
            matching_keys = [ch_key for ch_key, ch_loop in list(self._channel_loops.items()) if ch_loop is loop]
            for ch_key in matching_keys:
                ch = self._channels.pop(ch_key, None)
                self._channel_loops.pop(ch_key, None)
                if ch is not None:
                    channels.append(ch)
            for lock_key in [k for k in list(self._key_locks) if k[1] == loop_id]:
                self._key_locks.pop(lock_key, None)
                self._lock_loops.pop(lock_key, None)
        if channels:
            try:
                await asyncio.gather(*(ch.close() for ch in channels), return_exceptions=True)
            finally:
                with _GRPC_PID_LOCK:
                    if _GRPC_OWNER_PID == os.getpid():
                        _ACTIVE_GRPC_CHANNELS = max(0, _ACTIVE_GRPC_CHANNELS - len(channels))
                        if _ACTIVE_GRPC_CHANNELS == 0:
                            _GRPC_OWNER_PID = None

    async def aclose(self, *, close_other_loops: bool = False) -> None:
        """Close shared gRPC channels owned by the current loop and clear cached credentials.

        By default (``close_other_loops=False``), live channels created on other
        still-open event loops are kept tracked (preserving ``_ACTIVE_GRPC_CHANNELS``
        and the fork guard) so their own loop can close them cleanly via
        ``aclose_for_loop()``. Pass ``close_other_loops=True`` for full shutdown of
        a privately owned manager.
        """
        global _GRPC_OWNER_PID, _ACTIVE_GRPC_CHANNELS
        self._close_generation += 1
        running_loop = self._current_loop()
        closeable: list[grpc.aio.Channel] = []
        removed_count = 0
        with self._state_lock:
            for ch_key, ch in list(self._channels.items()):
                ch_loop = self._channel_loops.get(ch_key)
                if ch_loop is None or ch_loop is running_loop or (close_other_loops and not ch_loop.is_closed()):
                    self._channels.pop(ch_key, None)
                    self._channel_loops.pop(ch_key, None)
                    closeable.append(ch)
                    removed_count += 1
                elif ch_loop.is_closed():
                    self._channels.pop(ch_key, None)
                    self._channel_loops.pop(ch_key, None)
                    removed_count += 1
            for lock_key, lock_loop in list(self._lock_loops.items()):
                if close_other_loops or lock_loop is None or lock_loop is running_loop or lock_loop.is_closed():
                    self._key_locks.pop(lock_key, None)
                    self._lock_loops.pop(lock_key, None)
            self._credentials.clear()
            self._unsupported_exec_timeout.clear()
        if removed_count:
            try:
                if closeable:
                    await asyncio.gather(*(ch.close() for ch in closeable), return_exceptions=True)
            finally:
                # Also when the close is cancelled: the removed channels are gone from this manager
                # either way, and a stale owner pid would make a later fork refuse to use gRPC.
                with _GRPC_PID_LOCK:
                    if _GRPC_OWNER_PID == os.getpid():
                        _ACTIVE_GRPC_CHANNELS = max(0, _ACTIVE_GRPC_CHANNELS - removed_count)
                        if _ACTIVE_GRPC_CHANNELS == 0:
                            _GRPC_OWNER_PID = None

    async def __aenter__(self) -> AsyncSandboxSessionManager:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()


__all__ = [
    "AsyncSandboxSessionManager",
    "SessionCredentials",
    "SessionMinter",
    "_GRPC_OPTIONS",
    "_is_auth_error",
]
