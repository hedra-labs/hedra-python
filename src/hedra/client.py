# Hand-maintained wrapper around the Fern-generated BaseHedra/AsyncBaseHedra.
# Listed in .fernignore so it survives regeneration (base_client.py regenerates).
#
# Customization: the API key is read from HEDRA_API_KEY at *construction* time
# rather than as an import-time default argument, so `load_dotenv(); Hedra()`
# works regardless of import order. AsyncHedra also exposes the built-in async
# gRPC sandbox streaming client (`sandbox_stream` / `aclose_sandbox_streams`).

import asyncio
import contextlib
import os
import sys
import threading
import typing
import urllib.parse
import warnings
import weakref
from datetime import datetime, timezone

import httpx
from .base_client import AsyncBaseHedra, BaseHedra
from .core.logging import LogConfig, Logger
from .environment import HedraEnvironment

if typing.TYPE_CHECKING:
    from .sandbox_stream import (
        AsyncPortForward,
        AsyncProcess,
        AsyncProcessStream,
        AsyncSandbox,
        AsyncSandboxesClient,
        AsyncSandboxFile,
        AsyncSandboxFilesystem,
        AsyncSandboxSessionManager,
        AsyncSandboxStream,
        AsyncTTYSession,
        CommandResult,
        ExecResult,
        FileInfo,
        FileWatchEvent,
        Image,
        LogChunk,
        Sandbox,
        SandboxBuildError,
        SandboxConnectToken,
        SandboxDisconnectedError,
        SandboxEvent,
        SandboxSnapshot,
        SandboxStreamError,
        SandboxTunnel,
        SandboxUnreachableError,
        Secret,
        SessionCredentials,
        SyncPortForward,
        SyncProcess,
        SyncProcessStream,
        SyncSandbox,
        SyncSandboxesClient,
        SyncSandboxFile,
        SyncSandboxFilesystem,
        SyncTTYSession,
        Volume,
        VolumeCommit,
        VolumeFileEntry,
    )
    from .sandbox_stream.sandbox import _SandboxCreateContext
    from .sandbox_stream.sync import _SyncLoopRunner


def _user_stacklevel() -> int:
    """Return the warnings stacklevel pointing at the first frame outside the ``hedra`` package."""
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    frame: typing.Any = sys._getframe(1)
    level = 1
    while frame is not None:
        filename = os.path.abspath(frame.f_code.co_filename)
        if not filename.startswith(pkg_dir + os.sep):
            return level
        frame = frame.f_back
        level += 1
    return 2


_UNSET_SENTINEL: typing.Any = object()


_LAZY_SANDBOX_EXPORTS = frozenset(
    {
        "AsyncPortForward",
        "AsyncProcess",
        "AsyncProcessStream",
        "AsyncSandbox",
        "AsyncSandboxesClient",
        "AsyncSandboxFile",
        "AsyncSandboxFilesystem",
        "AsyncSandboxSessionManager",
        "AsyncSandboxStream",
        "AsyncTTYSession",
        "CommandResult",
        "ExecResult",
        "FileInfo",
        "FileWatchEvent",
        "Image",
        "LogChunk",
        "Sandbox",
        "SandboxBuildError",
        "SandboxConnectToken",
        "SandboxDisconnectedError",
        "SandboxEvent",
        "SandboxSnapshot",
        "SandboxStreamError",
        "SandboxTunnel",
        "SandboxUnreachableError",
        "Secret",
        "SessionCredentials",
        "SyncPortForward",
        "SyncProcess",
        "SyncProcessStream",
        "SyncSandbox",
        "SyncSandboxesClient",
        "SyncSandboxFile",
        "SyncSandboxFilesystem",
        "SyncTTYSession",
        "Volume",
        "VolumeCommit",
        "VolumeFileEntry",
    }
)


def __getattr__(name: str) -> typing.Any:
    if name in _LAZY_SANDBOX_EXPORTS:
        from . import sandbox_stream

        return getattr(sandbox_stream, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AsyncHedra",
    "AsyncPortForward",
    "AsyncProcess",
    "AsyncProcessStream",
    "AsyncSandbox",
    "AsyncSandboxesClient",
    "AsyncSandboxFile",
    "AsyncSandboxFilesystem",
    "AsyncSandboxSessionManager",
    "AsyncSandboxStream",
    "AsyncTTYSession",
    "CommandResult",
    "ExecResult",
    "FileInfo",
    "FileWatchEvent",
    "Hedra",
    "Image",
    "LogChunk",
    "Sandbox",
    "SandboxBuildError",
    "SandboxConnectToken",
    "SandboxDisconnectedError",
    "SandboxEvent",
    "SandboxSnapshot",
    "SandboxStreamError",
    "SandboxTunnel",
    "SandboxUnreachableError",
    "Secret",
    "SessionCredentials",
    "SyncPortForward",
    "SyncProcess",
    "SyncProcessStream",
    "SyncSandbox",
    "SyncSandboxesClient",
    "SyncSandboxFile",
    "SyncSandboxFilesystem",
    "SyncTTYSession",
    "Volume",
    "VolumeCommit",
    "VolumeFileEntry",
]


def _resolve_api_key(api_key: typing.Optional[str]) -> typing.Optional[str]:
    return api_key if api_key is not None else os.environ.get("HEDRA_API_KEY")


def _parse_expires_at(value: typing.Any) -> datetime:
    from .sandbox_stream import SandboxStreamError

    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise SandboxStreamError("internal", f"invalid session expires_at: {value!r}") from exc
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    raise SandboxStreamError("internal", f"invalid session expires_at: {value!r}")


def _parse_session_credentials(payload: typing.Any) -> "SessionCredentials":
    from .sandbox_stream import SandboxStreamError, SessionCredentials

    if isinstance(payload, typing.Mapping):
        token = payload.get("token")
        broker_url = payload.get("broker_url")
        expires_at = payload.get("expires_at")
    else:
        token = getattr(payload, "token", None)
        broker_url = getattr(payload, "broker_url", None)
        expires_at = getattr(payload, "expires_at", None)

    if not isinstance(token, str) or not token:
        raise SandboxStreamError("internal", "sandbox session response omitted token")
    if not isinstance(broker_url, str) or not broker_url:
        raise SandboxStreamError("internal", "sandbox session response omitted broker_url")
    return SessionCredentials(
        token=token,
        broker_url=broker_url,
        expires_at=_parse_expires_at(expires_at),
    )


class Hedra(BaseHedra):
    """Synchronous Hedra SDK client with built-in sandbox streaming support.

    When passing ``sandbox_async_client``, that ``AsyncHedra`` instance remains
    caller-owned: closing or garbage-collecting the ``Hedra`` wrapper stops its
    background sync thread and closes only broker channels opened on that sync
    runner loop, leaving the external client's ``httpx.AsyncClient`` and any
    active streams on other event loops untouched.
    """

    def __init__(
        self,
        *,
        base_url: typing.Optional[str] = None,
        environment: HedraEnvironment = HedraEnvironment.PRODUCTION,
        api_key: typing.Optional[str] = None,
        headers: typing.Optional[typing.Dict[str, str]] = None,
        timeout: typing.Optional[float] = None,
        max_retries: typing.Optional[int] = None,
        stream_reconnection_enabled: typing.Optional[bool] = None,
        max_stream_reconnection_attempts: typing.Optional[int] = None,
        follow_redirects: typing.Optional[bool] = True,
        httpx_client: typing.Optional[httpx.Client] = None,
        logging: typing.Optional[typing.Union[LogConfig, Logger]] = None,
        sandbox_broker_insecure: bool = False,
        sandbox_broker_root_certificates: typing.Optional[bytes] = None,
        sandbox_async_client: typing.Optional["AsyncHedra"] = None,
    ):
        resolved_api_key = _resolve_api_key(api_key)
        super().__init__(
            base_url=base_url,
            environment=environment,
            api_key=resolved_api_key,
            headers=headers,
            timeout=timeout,
            max_retries=max_retries,
            stream_reconnection_enabled=stream_reconnection_enabled,
            max_stream_reconnection_attempts=max_stream_reconnection_attempts,
            follow_redirects=follow_redirects,
            httpx_client=httpx_client,
            logging=logging,
        )
        self._sandbox_broker_insecure = sandbox_broker_insecure
        self._sandbox_broker_root_certificates = sandbox_broker_root_certificates
        self._sandbox_external_async_client = sandbox_async_client
        self._sandbox_custom_httpx_client = httpx_client is not None
        self._sandbox_sync_lock = threading.Lock()
        self._sandbox_sync_runner: typing.Optional["_SyncLoopRunner"] = None
        self._sandbox_async_client: typing.Optional["AsyncHedra"] = None
        self._sandbox_owns_async_client: bool = False
        self._sandbox_follow_redirects = follow_redirects
        self._sandboxes_client: typing.Optional["SyncSandboxesClient"] = None
        self._sandboxes_generated_override: typing.Any = None

    @property
    def sandboxes(self) -> "SyncSandboxesClient":  # type: ignore[override]
        """Handle-first sandboxes namespace returning live ``SyncSandbox`` handles."""
        if self._sandboxes_client is None:
            from .sandbox_stream import SyncSandboxesClient

            self._sandboxes_client = SyncSandboxesClient(self, generated=self._sandboxes_generated_override)
        return self._sandboxes_client

    @sandboxes.setter
    def sandboxes(self, value: typing.Any) -> None:
        self._sandboxes_generated_override = value
        if self._sandboxes_client is not None:
            self._sandboxes_client._generated = value

    def _get_sandbox_sync_bridge(self) -> typing.Tuple["_SyncLoopRunner", "AsyncHedra"]:
        with self._sandbox_sync_lock:
            if self._sandbox_sync_runner is not None and self._sandbox_async_client is not None:
                return self._sandbox_sync_runner, self._sandbox_async_client

            owns_async = self._sandbox_external_async_client is None
            if self._sandbox_external_async_client is not None:
                async_client = self._sandbox_external_async_client
            else:
                if self._sandbox_custom_httpx_client:
                    warnings.warn(
                        "Hedra(httpx_client=...) cannot be forwarded to the async sandbox bridge; "
                        "pass sandbox_async_client=AsyncHedra(httpx_client=httpx.AsyncClient(...)) "
                        "to reuse custom transports, proxies, or CA bundles.",
                        UserWarning,
                        stacklevel=_user_stacklevel(),
                    )
                wrapper = self._client_wrapper
                async_client = AsyncHedra(
                    base_url=wrapper.get_base_url(),
                    api_key=wrapper._get_api_key(),
                    headers=wrapper.get_custom_headers(),
                    timeout=wrapper.get_timeout(),
                    max_retries=wrapper.get_max_retries(),
                    follow_redirects=self._sandbox_follow_redirects,
                    logging=wrapper._logging,
                    sandbox_broker_insecure=self._sandbox_broker_insecure,
                    sandbox_broker_root_certificates=self._sandbox_broker_root_certificates,
                )

            async def _cleanup() -> None:
                if owns_async:
                    await async_client._aclose_sandbox_streams_internal(close_other_loops=True)
                    with contextlib.suppress(Exception):
                        await async_client._client_wrapper.httpx_client.httpx_client.aclose()
                else:
                    await async_client._aclose_sandbox_streams_for_loop(asyncio.get_running_loop())

            from . import sandbox_stream

            _ = sandbox_stream
            from .sandbox_stream.sync import _SyncLoopRunner

            runner = _SyncLoopRunner(on_close=_cleanup)
            runner._retain(self)
            self._sandbox_sync_runner = runner
            self._sandbox_async_client = async_client
            self._sandbox_owns_async_client = owns_async
            evicted_post_close = getattr(self, "_sandbox_evicted_post_close", None)
            if evicted_post_close is not None:
                # The default-client cache evicted this client before its first sandbox call: this
                # runner closes once the client and its handles are gone, like one that existed then.
                runner._post_close = evicted_post_close
                runner.close_when_idle()
            elif not getattr(self, "_is_shared_default_sync_client", False):
                # Explicit Hedra() clients (including sandbox_async_client=...) stay retained while
                # referenced or while any sync handle survives, and stop their background thread
                # automatically once collected (without closing an external httpx client).
                runner.close_when_idle()
            return runner, async_client

    def create_sandbox(
        self,
        *,
        image: typing.Union[str, "Image"] = "python:3.12-slim",
        name: typing.Optional[str] = None,
        gpu: typing.Optional[typing.Union[str, typing.Sequence[str]]] = None,
        cpu: typing.Optional[int] = None,
        memory_gb: typing.Optional[int] = None,
        scratch_gb: typing.Optional[int] = None,
        shm_gb: typing.Optional[int] = None,
        command: typing.Optional[typing.Sequence[str]] = None,
        idle: typing.Optional[bool] = None,
        env: typing.Optional[typing.Mapping[str, typing.Union[str, typing.Mapping[str, str], "Secret"]]] = None,
        secrets: typing.Optional[typing.Sequence[typing.Union["Secret", str]]] = None,
        labels: typing.Optional[typing.Mapping[str, str]] = None,
        timeout: typing.Optional[int] = None,
        idle_timeout: typing.Optional[int] = _UNSET_SENTINEL,
        stop_after_inactive_seconds: typing.Optional[int] = _UNSET_SENTINEL,
        egress: typing.Optional[typing.Mapping[str, typing.Any]] = None,
        block_network: bool = False,
        cidr_allowlist: typing.Optional[typing.Sequence[str]] = None,
        host_allowlist: typing.Optional[typing.Sequence[str]] = None,
        spot: bool = False,
        dind: bool = False,
        volumes: typing.Optional[
            typing.Union[
                typing.Mapping[str, typing.Union[str, "Volume"]],
                typing.Sequence[typing.Mapping[str, str]],
            ]
        ] = None,
        ports: typing.Optional[typing.Sequence[typing.Mapping[str, typing.Any]]] = None,
        encrypted_ports: typing.Optional[typing.Sequence[int]] = None,
        h2_ports: typing.Optional[typing.Sequence[int]] = None,
        unencrypted_ports: typing.Optional[typing.Sequence[int]] = None,
        inbound_cidr_allowlist: typing.Optional[typing.Sequence[str]] = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: typing.Optional[str] = None,
    ) -> "SyncSandbox":
        """Create a sandbox synchronously (alias for ``self.sandboxes.create(...)``)."""
        extra_kwargs: typing.Dict[str, typing.Any] = {}
        if idle_timeout is not _UNSET_SENTINEL:
            extra_kwargs["idle_timeout"] = idle_timeout
        if stop_after_inactive_seconds is not _UNSET_SENTINEL:
            extra_kwargs["stop_after_inactive_seconds"] = stop_after_inactive_seconds
        return self.sandboxes.create(
            image=image,
            name=name,
            gpu=gpu,
            cpu=cpu,
            memory_gb=memory_gb,
            scratch_gb=scratch_gb,
            shm_gb=shm_gb,
            command=command,
            idle=idle,
            env=env,
            secrets=secrets,
            labels=labels,
            timeout=timeout,
            egress=egress,
            block_network=block_network,
            cidr_allowlist=cidr_allowlist,
            host_allowlist=host_allowlist,
            spot=spot,
            dind=dind,
            volumes=volumes,
            ports=ports,
            encrypted_ports=encrypted_ports,
            h2_ports=h2_ports,
            unencrypted_ports=unencrypted_ports,
            inbound_cidr_allowlist=inbound_cidr_allowlist,
            replicas=replicas,
            replica=replica,
            wait=wait,
            ready_timeout=ready_timeout,
            poll_interval=poll_interval,
            probe_exec=probe_exec,
            force_build=force_build,
            idempotency_key=idempotency_key,
            **extra_kwargs,
        )

    def close_sandbox_streams(self) -> None:
        """Close owned sandbox gRPC channels and stop the background sync event loop.

        When an external ``sandbox_async_client`` was passed to ``Hedra(...)``,
        this stops the background sync thread and closes only broker channels
        opened on that runner loop, leaving the external client's
        ``httpx.AsyncClient`` and active streams on other loops untouched (the
        caller owns its lifecycle). No-op on the shared process-wide default
        client (created when no explicit ``client`` is passed to
        ``SyncSandbox`` / ``Volume`` / ``Secret``), so closing one handle never
        disrupts other threads; that shared client is cleaned up at process exit.
        """
        if getattr(self, "_is_shared_default_sync_client", False):
            return
        with self._sandbox_sync_lock:
            runner = self._sandbox_sync_runner
            self._sandbox_sync_runner = None
            self._sandbox_async_client = None
            self._sandbox_owns_async_client = False
        if runner is not None:
            runner.close()


class AsyncHedra(AsyncBaseHedra):
    def __init__(
        self,
        *,
        base_url: typing.Optional[str] = None,
        environment: HedraEnvironment = HedraEnvironment.PRODUCTION,
        api_key: typing.Optional[str] = None,
        headers: typing.Optional[typing.Dict[str, str]] = None,
        timeout: typing.Optional[float] = None,
        max_retries: typing.Optional[int] = None,
        stream_reconnection_enabled: typing.Optional[bool] = None,
        max_stream_reconnection_attempts: typing.Optional[int] = None,
        follow_redirects: typing.Optional[bool] = True,
        httpx_client: typing.Optional[httpx.AsyncClient] = None,
        logging: typing.Optional[typing.Union[LogConfig, Logger]] = None,
        sandbox_broker_insecure: bool = False,
        sandbox_broker_root_certificates: typing.Optional[bytes] = None,
    ):
        super().__init__(
            base_url=base_url,
            environment=environment,
            api_key=_resolve_api_key(api_key),
            headers=headers,
            timeout=timeout,
            max_retries=max_retries,
            stream_reconnection_enabled=stream_reconnection_enabled,
            max_stream_reconnection_attempts=max_stream_reconnection_attempts,
            follow_redirects=follow_redirects,
            httpx_client=httpx_client,
            logging=logging,
        )
        self._sandbox_broker_insecure = sandbox_broker_insecure
        self._sandbox_broker_root_certificates = sandbox_broker_root_certificates
        self._sandbox_managers_lock = threading.Lock()
        self._sandbox_session_manager: typing.Optional["AsyncSandboxSessionManager"] = None
        self._retired_sandbox_session_managers: weakref.WeakSet["AsyncSandboxSessionManager"] = weakref.WeakSet()
        self._retired_active_session_managers: typing.Set["AsyncSandboxSessionManager"] = set()
        self._sandboxes_client: typing.Optional["AsyncSandboxesClient"] = None
        self._sandboxes_generated_override: typing.Any = None
        self._pending_create_recoveries: typing.Set[asyncio.Task[typing.Any]] = set()

    @property
    def sandboxes(self) -> "AsyncSandboxesClient":  # type: ignore[override]
        """Handle-first sandboxes namespace returning live ``AsyncSandbox`` handles."""
        if self._sandboxes_client is None:
            from .sandbox_stream import AsyncSandboxesClient

            self._sandboxes_client = AsyncSandboxesClient(self, generated=self._sandboxes_generated_override)
        return self._sandboxes_client

    @sandboxes.setter
    def sandboxes(self, value: typing.Any) -> None:
        self._sandboxes_generated_override = value
        if self._sandboxes_client is not None:
            self._sandboxes_client._generated = value

    async def _mint_sandbox_session(
        self,
        sandbox: str,
        replica: int,
        scopes: typing.Optional[typing.Sequence[str]] = None,
    ) -> "SessionCredentials":
        import inspect

        from .sandbox_stream import SandboxStreamError, SandboxUnreachableError
        from .sandbox_stream._http import _generated_sandboxes_client

        scope_list = list(scopes) if scopes else None
        sandboxes_client = _generated_sandboxes_client(self)
        create_session = getattr(sandboxes_client, "create_session", None)
        if callable(create_session):
            if scope_list is not None:
                try:
                    sig = inspect.signature(create_session)
                    accepts_scopes = "scopes" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_scopes = False
                if accepts_scopes:
                    session_obj = await create_session(sandbox, replica=replica, scopes=scope_list)
                else:
                    warnings.warn(
                        "injected sandboxes.create_session does not accept 'scopes'; "
                        "minting an unscoped session may resume a paused sandbox",
                        UserWarning,
                        stacklevel=_user_stacklevel(),
                    )
                    session_obj = await create_session(sandbox, replica=replica)
            else:
                session_obj = await create_session(sandbox, replica=replica)
            return _parse_session_credentials(session_obj)

        path = f"sandboxes/{urllib.parse.quote(sandbox, safe='')}/session"
        req_kwargs: typing.Dict[str, typing.Any] = {
            "method": "POST",
            "params": {"replica": replica},
        }
        if scope_list is not None:
            req_kwargs["json"] = {"scopes": scope_list}
        try:
            response = await self._client_wrapper.httpx_client.request(path, **req_kwargs)
        except httpx.HTTPError as exc:
            raise SandboxUnreachableError(f"failed to mint sandbox session: {exc}") from exc

        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                err = body["error"]
                code = str(err.get("code") or "internal").lower()
                message = str(err.get("message") or f"HTTP {response.status_code}")
                raw_details = err.get("details")
                if isinstance(raw_details, dict):
                    details: typing.Dict[str, typing.Any] = {
                        **raw_details,
                        "http_status": response.status_code,
                    }
                elif raw_details is not None:
                    details = {"details": raw_details, "http_status": response.status_code}
                else:
                    details = {"http_status": response.status_code}
                raise SandboxStreamError(code, message, details)
            raise SandboxStreamError(
                "internal",
                f"POST /{path}: HTTP {response.status_code}",
                {"http_status": response.status_code},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise SandboxStreamError("internal", f"invalid JSON from POST /{path}: {exc}") from exc
        return _parse_session_credentials(payload)

    def _on_session_manager_channel_opened(self, manager: "AsyncSandboxSessionManager") -> None:
        with self._sandbox_managers_lock:
            if manager is not self._sandbox_session_manager and manager in self._retired_sandbox_session_managers:
                with manager._state_lock:
                    has_channels = bool(manager._channels)
                if has_channels:
                    self._retired_active_session_managers.add(manager)

    def _get_sandbox_session_manager(self) -> "AsyncSandboxSessionManager":
        with self._sandbox_managers_lock:
            if self._sandbox_session_manager is not None:
                return self._sandbox_session_manager
        from .sandbox_stream import AsyncSandboxSessionManager

        with self._sandbox_managers_lock:
            if self._sandbox_session_manager is None:
                manager = AsyncSandboxSessionManager(
                    self._mint_sandbox_session,
                    insecure=self._sandbox_broker_insecure,
                    root_certificates=self._sandbox_broker_root_certificates,
                )
                manager._on_channel_opened = self._on_session_manager_channel_opened
                self._sandbox_session_manager = manager
            return self._sandbox_session_manager

    def create_sandbox(
        self,
        *,
        image: typing.Union[str, "Image"] = "python:3.12-slim",
        name: typing.Optional[str] = None,
        gpu: typing.Optional[typing.Union[str, typing.Sequence[str]]] = None,
        cpu: typing.Optional[int] = None,
        memory_gb: typing.Optional[int] = None,
        scratch_gb: typing.Optional[int] = None,
        shm_gb: typing.Optional[int] = None,
        command: typing.Optional[typing.Sequence[str]] = None,
        idle: typing.Optional[bool] = None,
        env: typing.Optional[typing.Mapping[str, typing.Union[str, typing.Mapping[str, str], "Secret"]]] = None,
        secrets: typing.Optional[typing.Sequence[typing.Union["Secret", str]]] = None,
        labels: typing.Optional[typing.Mapping[str, str]] = None,
        timeout: typing.Optional[int] = None,
        idle_timeout: typing.Optional[int] = _UNSET_SENTINEL,
        stop_after_inactive_seconds: typing.Optional[int] = _UNSET_SENTINEL,
        egress: typing.Optional[typing.Mapping[str, typing.Any]] = None,
        block_network: bool = False,
        cidr_allowlist: typing.Optional[typing.Sequence[str]] = None,
        host_allowlist: typing.Optional[typing.Sequence[str]] = None,
        spot: bool = False,
        dind: bool = False,
        volumes: typing.Optional[
            typing.Union[
                typing.Mapping[str, typing.Union[str, "Volume"]],
                typing.Sequence[typing.Mapping[str, str]],
            ]
        ] = None,
        ports: typing.Optional[typing.Sequence[typing.Mapping[str, typing.Any]]] = None,
        encrypted_ports: typing.Optional[typing.Sequence[int]] = None,
        h2_ports: typing.Optional[typing.Sequence[int]] = None,
        unencrypted_ports: typing.Optional[typing.Sequence[int]] = None,
        inbound_cidr_allowlist: typing.Optional[typing.Sequence[str]] = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: typing.Optional[str] = None,
    ) -> "_SandboxCreateContext":
        """Create a sandbox (alias for ``self.sandboxes.create(...)``).

        Supports both ``await client.create_sandbox(...)`` and
        ``async with client.create_sandbox(...) as sb:``.
        """
        extra_kwargs: typing.Dict[str, typing.Any] = {}
        if idle_timeout is not _UNSET_SENTINEL:
            extra_kwargs["idle_timeout"] = idle_timeout
        if stop_after_inactive_seconds is not _UNSET_SENTINEL:
            extra_kwargs["stop_after_inactive_seconds"] = stop_after_inactive_seconds
        return self.sandboxes.create(
            image=image,
            name=name,
            gpu=gpu,
            cpu=cpu,
            memory_gb=memory_gb,
            scratch_gb=scratch_gb,
            shm_gb=shm_gb,
            command=command,
            idle=idle,
            env=env,
            secrets=secrets,
            labels=labels,
            timeout=timeout,
            egress=egress,
            block_network=block_network,
            cidr_allowlist=cidr_allowlist,
            host_allowlist=host_allowlist,
            spot=spot,
            dind=dind,
            volumes=volumes,
            ports=ports,
            encrypted_ports=encrypted_ports,
            h2_ports=h2_ports,
            unencrypted_ports=unencrypted_ports,
            inbound_cidr_allowlist=inbound_cidr_allowlist,
            replicas=replicas,
            replica=replica,
            wait=wait,
            ready_timeout=ready_timeout,
            poll_interval=poll_interval,
            probe_exec=probe_exec,
            force_build=force_build,
            idempotency_key=idempotency_key,
            **extra_kwargs,
        )

    def sandbox_stream(self, sandbox: str, *, replica: int = 0) -> "AsyncSandboxStream":
        """Return an async gRPC streaming handle bound to ``(sandbox, replica)``.

        Shares one ``grpc.aio.Channel`` per ``broker_url`` and caches session
        JWTs on this ``AsyncHedra`` client. Call ``await client.aclose_sandbox_streams()``
        when finished to close open broker channels.
        """
        from .sandbox_stream import AsyncSandboxStream

        return AsyncSandboxStream(
            self._get_sandbox_session_manager(),
            sandbox,
            replica=replica,
        )

    async def _aclose_sandbox_streams_for_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._sandbox_managers_lock:
            managers: typing.List["AsyncSandboxSessionManager"] = []
            current = self._sandbox_session_manager
            if current is not None:
                managers.append(current)
            for m in self._retired_sandbox_session_managers:
                if m not in managers:
                    managers.append(m)
            for m in self._retired_active_session_managers:
                if m not in managers:
                    managers.append(m)
        for manager in managers:
            await manager.aclose_for_loop(loop)
        with self._sandbox_managers_lock:
            for m in list(self._retired_active_session_managers):
                with m._state_lock:
                    has_channels = bool(m._channels)
                if not has_channels:
                    self._retired_active_session_managers.discard(m)

    async def _aclose_sandbox_streams_internal(self, *, close_other_loops: bool = False) -> None:
        # A recovery the sync runner's close() already gave up on (and logged) is not waited on again.
        pending = [t for t in self._pending_create_recoveries if not getattr(t, "_hedra_drain_abandoned", False)]
        if pending:
            done, _ = await asyncio.shield(asyncio.wait(pending))
            for task in done:
                if not task.cancelled():
                    with contextlib.suppress(BaseException):
                        task.exception()
        with self._sandbox_managers_lock:
            retired: typing.List["AsyncSandboxSessionManager"] = list(self._retired_sandbox_session_managers)
            for m in self._retired_active_session_managers:
                if m not in retired:
                    retired.append(m)
            manager = self._sandbox_session_manager
            self._sandbox_session_manager = None
            if manager is not None:
                self._retired_sandbox_session_managers.add(manager)
        running_loop: typing.Optional[asyncio.AbstractEventLoop]
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        try:
            for retired_manager in retired:
                if close_other_loops:
                    await retired_manager.aclose(close_other_loops=True)
                elif running_loop is not None:
                    await retired_manager.aclose_for_loop(running_loop)
            if manager is not None:
                await manager.aclose(close_other_loops=close_other_loops)
        finally:
            with self._sandbox_managers_lock:
                if manager is not None:
                    with manager._state_lock:
                        if manager._channels:
                            self._retired_active_session_managers.add(manager)
                for m in list(self._retired_active_session_managers):
                    with m._state_lock:
                        has_channels = bool(m._channels)
                    if not has_channels:
                        self._retired_active_session_managers.discard(m)

    async def aclose_sandbox_streams(self) -> None:
        """Await any pending create-recovery tasks and close open sandbox broker gRPC channels on this loop."""
        await self._aclose_sandbox_streams_internal(close_other_loops=False)
