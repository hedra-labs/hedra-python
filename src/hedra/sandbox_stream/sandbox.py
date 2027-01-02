"""Modal-style async ``AsyncSandbox`` handle built on ``AsyncHedra`` and ``AsyncSandboxStream``."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import gzip
import hashlib
import io
import json
import logging
import math
import os
import posixpath
import queue
import stat
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Coroutine, Generator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import IO, TYPE_CHECKING, Any, Literal, overload

import httpx
from ._http import _api_request, _generated_sandboxes_client, _to_dict
from .errors import (
    SandboxDisconnectedError,
    SandboxStreamError,
    SandboxUnreachableError,
    _add_note,
)
from .filesystem import AsyncSandboxFilesystem, _AsyncFileOpenContext
from .image import Image
from .process import _AsyncProcessSpawnContext
from .secret import Secret, _has_named_workspace_secret_ref, _merge_create_env_and_secrets
from .stream import (
    _QUEUE_DEPTH,
    AsyncPortForward,
    AsyncSandboxStream,
    AsyncTTYSession,
    CommandResult,
    OutputCallback,
    _AutoGunzipDecoder,
    _extract_tar,
    _local_target,
    _process_umask,
    _put_queue_item,
    _QueueReader,
    _StreamEnded,
    _validate_extract_limits,
    _validate_remote,
    _wait_for_extractor,
)
from .volume import Volume

if TYPE_CHECKING:
    from ..client import AsyncHedra

_List = list
_logger = logging.getLogger(__name__)
_MAX_RETRY_AFTER_SECONDS: float = 60.0

_DEFAULT_SANDBOX_IMAGE = "python:3.12-slim"
_DEFAULT_IDLE_TIMEOUT_SECONDS = 3600
_IN_PROGRESS_RETRY_WINDOW_SECONDS = 95.0
_POST_RECOVERY_BUDGET_SECONDS = 95.0
_POST_CREATE_DEFAULT_MAX_RETRIES = 2
_MAX_BLOB_TRANSFER_BYTES = 512 << 20
_BLOB_UPLOAD_CHUNK_BYTES = 64 << 10
_CPU_SECRET_HINT = (
    "Hint: CPU MicroVM sandboxes do not support workspace Secret refs at create time; "
    "use Secret.from_config(...) for non-sensitive configs, or pass "
    "secrets=[Secret.from_name(...)] to sb.exec()/sb.spawn() instead."
)


def _resolve_async_client(client: AsyncHedra | None) -> AsyncHedra:
    if client is not None:
        return client
    from ..client import AsyncHedra

    return AsyncHedra()


def _resolve_timeout_ends_at(
    value: int | float | timedelta | datetime | None,
) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, timedelta):
        secs = value.total_seconds()
        if not math.isfinite(secs) or secs <= 0:
            raise ValueError("timeout must be > 0")
        return datetime.now(timezone.utc) + value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"timeout must be a finite number > 0, got {value!r}")
        return datetime.now(timezone.utc) + timedelta(seconds=float(value))
    raise TypeError(f"timeout must be int, float, timedelta, datetime, or None, got {type(value).__name__}")


def _resolve_client_and_id(
    client_or_id: AsyncHedra | str | None,
    resource_id: str | None,
    *,
    method: str,
    param_name: str,
) -> tuple[AsyncHedra, str]:
    if isinstance(client_or_id, str):
        if resource_id is not None:
            raise TypeError(f"{method}() received duplicate {param_name!r} arguments")
        return _resolve_async_client(None), client_or_id
    if resource_id is None:
        raise TypeError(f"{method}() missing required argument: {param_name!r}")
    return _resolve_async_client(client_or_id), resource_id


_TERMINAL_SANDBOX_STATUSES = frozenset({"ended", "failed", "stopping", "stopped", "terminated", "error", "deleted"})
_FINAL_SANDBOX_STATUSES = frozenset({"ended", "failed", "stopped", "terminated", "error", "deleted"})
_LONG_POLL_MAX_SECONDS = 15.0
_TRANSIENT_PROBE_ERROR_CODES = frozenset(
    {
        "sandbox_disconnected",
        "sandbox_not_ready",
        "failed_precondition",
        "broker_unavailable",
        "pool_unavailable",
        "unreachable",
    }
)


def _normalize_argv(argv: str | Sequence[str]) -> Sequence[str]:
    if isinstance(argv, str):
        return ("bash", "-c", argv)
    return argv


def _normalize_gpu_shape(value: str) -> str:
    """Normalize Modal-style GPU shapes (``"H100"`` -> ``"h100:1"``, ``"H100:2"`` -> ``"h100:2"``)."""
    cleaned = value.strip().lower()
    if not cleaned:
        raise ValueError("gpu shape must be a non-empty string")
    if ":" not in cleaned:
        return f"{cleaned}:1"
    return cleaned


_UNSET: Any = object()


def _format_utc_iso(dt: datetime) -> str:
    aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return aware.isoformat()


def _parse_optional_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _build_egress_payload(
    *,
    egress: Mapping[str, Any] | None = None,
    block_network: bool = False,
    cidr_allowlist: Sequence[str] | None = None,
    host_allowlist: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    has_shorthand = block_network or cidr_allowlist is not None or host_allowlist is not None
    if egress is not None and has_shorthand:
        raise ValueError("cannot combine egress with block_network, cidr_allowlist, or host_allowlist")
    if block_network and (cidr_allowlist is not None or host_allowlist is not None):
        raise ValueError("cannot combine block_network=True with cidr_allowlist or host_allowlist")
    if egress is not None:
        return dict(egress)
    if block_network:
        return {"mode": "none"}
    if cidr_allowlist is not None or host_allowlist is not None:
        rules: dict[str, Any] = {}
        if cidr_allowlist is not None:
            rules["cidrs"] = list(cidr_allowlist)
        if host_allowlist is not None:
            rules["hosts"] = list(host_allowlist)
        if not rules.get("cidrs") and not rules.get("hosts"):
            raise ValueError(
                "cidr_allowlist/host_allowlist must contain at least one entry; "
                "use block_network=True to block all egress"
            )
        return rules
    return None


@dataclass(frozen=True)
class SandboxEvent:
    """One lifecycle event for a sandbox instance."""

    kind: str
    at: datetime | None = None
    message: str | None = None
    replica: int | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxTunnel:
    """Dynamic inbound tunnel exposed on a running sandbox."""

    id: str
    port: int
    protocol: str
    auth_mode: str
    url: str | None = None
    tls_socket: str | None = None
    tcp_socket: str | None = None
    unencrypted_host: str | None = None
    unencrypted_port: int | None = None
    inbound_cidr_allowlist: tuple[str, ...] = ()
    created_at: datetime | None = None
    custom_domain: str | None = None


@dataclass(frozen=True)
class SandboxConnectToken:
    """Short-lived connect token for an authenticated sandbox tunnel."""

    url: str
    token: str
    expires_at: datetime | None = None
    port: int | None = None

    def __repr__(self) -> str:
        return (
            f"SandboxConnectToken(url={self.url!r}, token='<redacted>', "
            f"expires_at={self.expires_at!r}, port={self.port!r})"
        )


@dataclass(frozen=True)
class SandboxSnapshot:
    """Filesystem snapshot or native pause checkpoint captured from a sandbox."""

    id: str
    status: str
    image: str | None = None
    size_bytes: int | None = None
    created_at: datetime | None = None
    completed_at: datetime | None = None
    failure: dict[str, Any] | None = None
    source_config: dict[str, Any] | None = None
    sandbox_id: str | None = None
    native_pause: bool = False

    def to_image(self) -> Image:
        """Return an ``Image`` referencing this snapshot's built OCI image."""
        if not self.image:
            raise SandboxStreamError(
                "sandbox_not_ready",
                f"snapshot {self.id} has no image reference (status={self.status!r})",
                {"snapshot_id": self.id, "status": self.status},
            )
        return Image.from_registry(self.image)


def _event_from_dict(raw: Mapping[str, Any], *, default_replica: int | None = None) -> SandboxEvent:
    msg_raw = raw.get("message")
    rep_raw = raw.get("replica")
    replica_val: int | None = default_replica
    if rep_raw is not None and not isinstance(rep_raw, bool):
        try:
            replica_val = int(rep_raw)
        except (TypeError, ValueError):
            replica_val = default_replica
    return SandboxEvent(
        kind=str(raw.get("kind") or ""),
        at=_parse_optional_dt(raw.get("at") or raw.get("created_at") or raw.get("timestamp")),
        message=str(msg_raw) if msg_raw is not None else None,
        replica=replica_val,
        data=dict(raw),
    )


def _tunnel_from_dict(raw: Mapping[str, Any], *, default_port: int | None = None) -> SandboxTunnel:
    port_val = raw.get("port", default_port)
    if port_val is None:
        raise SandboxStreamError("internal", f"tunnel response missing port: {raw!r}")
    cidrs_raw = raw.get("inbound_cidr_allowlist") or ()
    unenc_port = raw.get("unencrypted_port")
    return SandboxTunnel(
        id=str(raw.get("id") or ""),
        port=int(port_val),
        protocol=str(raw.get("protocol") or "http"),
        auth_mode=str(raw.get("auth_mode") or "none"),
        url=str(raw["url"]) if raw.get("url") is not None else None,
        tls_socket=str(raw["tls_socket"]) if raw.get("tls_socket") is not None else None,
        tcp_socket=str(raw["tcp_socket"]) if raw.get("tcp_socket") is not None else None,
        unencrypted_host=(str(raw["unencrypted_host"]) if raw.get("unencrypted_host") is not None else None),
        unencrypted_port=int(unenc_port) if unenc_port is not None else None,
        inbound_cidr_allowlist=tuple(str(c) for c in cidrs_raw),
        created_at=_parse_optional_dt(raw.get("created_at")),
        custom_domain=(str(raw["custom_domain"]) if raw.get("custom_domain") is not None else None),
    )


def _connect_token_from_dict(raw: Mapping[str, Any]) -> SandboxConnectToken:
    port_val = raw.get("port")
    return SandboxConnectToken(
        url=str(raw.get("url") or ""),
        token=str(raw.get("token") or ""),
        expires_at=_parse_optional_dt(raw.get("expires_at")),
        port=int(port_val) if port_val is not None else None,
    )


def _snapshot_from_dict(raw: Mapping[str, Any]) -> SandboxSnapshot:
    size_val = raw.get("size_bytes")
    failure_raw = raw.get("failure")
    if failure_raw is None:
        failure: dict[str, Any] | None = None
    elif isinstance(failure_raw, str):
        failure = {"message": failure_raw}
    else:
        failure = _to_dict(failure_raw)
    image_raw = raw.get("image") or raw.get("image_ref")
    return SandboxSnapshot(
        id=str(raw["id"]),
        status=str(raw.get("status") or ""),
        image=str(image_raw) if image_raw is not None else None,
        size_bytes=int(size_val) if size_val is not None else None,
        created_at=_parse_optional_dt(raw.get("created_at")),
        completed_at=_parse_optional_dt(raw.get("completed_at") or raw.get("finished_at")),
        failure=failure,
    )


class _SandboxCreateContext:
    """Awaitable and async context manager returned by ``AsyncSandbox.create`` / ``AsyncHedra.create_sandbox``.

    Supports all three ergonomic forms:
    - ``sb = await AsyncSandbox.create(client, ...)``
    - ``async with AsyncSandbox.create(client, ...) as sb:``
    - ``async with await AsyncSandbox.create(client, ...) as sb:``
    """

    def __init__(self, coro: Coroutine[Any, Any, AsyncSandbox]) -> None:
        self._coro = coro
        self._sandbox: AsyncSandbox | None = None

    def __await__(self) -> Generator[Any, None, AsyncSandbox]:
        return self._coro.__await__()

    async def __aenter__(self) -> AsyncSandbox:
        self._sandbox = await self._coro
        return await self._sandbox.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._sandbox is not None:
            await self._sandbox.__aexit__(exc_type, exc_val, exc_tb)


class AsyncSandbox:
    """High-level async handle for a Hedra sandbox lifecycle and gRPC streams.

    Supports ``async with AsyncSandbox.create(client, ...) as sb:`` to ensure
    the sandbox is terminated on context exit.
    """

    def __init__(
        self,
        client: AsyncHedra,
        data: Mapping[str, Any],
        *,
        replica: int = 0,
        create_config: Mapping[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._data: dict[str, Any] = dict(data)
        self._replica = replica
        self._stream: AsyncSandboxStream | None = None
        self._create_config: dict[str, Any] = dict(create_config) if create_config else {}

    # ------------------------------------------------------------ constructors

    @classmethod
    def create(
        cls,
        client: AsyncHedra | None = None,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext:
        """Create a sandbox (building ``Image`` first if needed) and optionally wait until active.

        Supports both ``await AsyncSandbox.create(client, ...)`` and
        ``async with AsyncSandbox.create(client, ...) as sb:``.
        When ``name`` is omitted, ``POST /sandboxes`` auto-generates a name.
        For idle sandboxes (no explicit ``command``), defaults
        ``stop_after_inactive_seconds`` to ``3600`` (1 hour) so abandoned
        interactive sandboxes auto-stop; pass ``stop_after_inactive_seconds=None``
        (or ``idle_timeout=None``) to explicitly opt out. Sandboxes started with
        ``command=...`` (or ``idle=False``) do not receive the 1-hour idle default.
        Note that port-forward traffic, the main container ``command``, and
        detached background processes do not count as activity for idle-stop.
        Automatically generates a UUID ``Idempotency-Key`` when omitted and
        reuses it across retries and cancel/timeout recovery. If ``create()``
        is cancelled or times out while ``POST /sandboxes`` is in flight, it
        replays the request with the same ``Idempotency-Key`` for up to ~95 s
        to discover and stop any sandbox that may have been created on the
        server. The stop is skipped when the caller supplied an explicit
        ``idempotency_key`` (and during uncertain POST recovery for
        ``create_if_not_exists``, where another worker may already use that
        name); the discovered ``sandbox_id`` is then attached to the raised
        exception (``details`` on a ``SandboxStreamError``, an attribute and a
        note otherwise) and named in a WARNING log together with the sandbox
        ``name`` and ``labels``. Likewise, if readiness waiting (``wait=True``)
        or initial tunnel setup fails or is cancelled after ``POST /sandboxes``
        returns, the created sandbox is automatically stopped unless the caller
        supplied an explicit ``idempotency_key`` (in which case the stop is
        skipped, a WARNING is logged, and ``sandbox_id`` is attached).
        When the cancel comes from an outer ``asyncio.wait_for`` or
        ``asyncio.timeout``, the ``TimeoutError`` they raise is a new exception:
        the id is on the ``CancelledError`` further down its ``__context__``
        chain (one level on Python 3.11+, two on 3.10).
        The ~95 s is the recovery replay alone. Before it, a failing POST is
        retried (the client's ``max_retries``, each wait honouring
        ``Retry-After`` up to 60 s, each attempt bounded by the client
        timeout) and a ``409`` in-progress answer for up to 95 s, so with the
        default client a create whose POSTs keep failing can take up to about
        7.5 minutes to raise.
        ``gpu`` may be a single shape (``"H100"`` / ``"h100:1"``) or an ordered
        fallback list (``["H100", "A100:2"]``, mapped to ``gpu`` + ``gpu_fallbacks``).
        ``ports`` configures the routed HTTP endpoint in ``POST /sandboxes``;
        ``encrypted_ports``, ``h2_ports``, and ``unencrypted_ports`` (with
        optional ``inbound_cidr_allowlist``) open dynamic tunnels via
        ``POST /sandboxes/{id}/tunnels`` once the sandbox is created.
        """
        return _SandboxCreateContext(
            cls._create(
                client,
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
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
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
            )
        )

    @classmethod
    async def _create(
        cls,
        client: AsyncHedra | None = None,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
        _adopt_existing_name: bool = False,
    ) -> AsyncSandbox:
        if dind and gpu is not None:
            raise ValueError("dind=True is only supported on CPU MicroVM sandboxes (omit gpu)")

        tunnel_specs = _collect_tunnel_specs(
            encrypted_ports=encrypted_ports,
            h2_ports=h2_ports,
            unencrypted_ports=unencrypted_ports,
            inbound_cidr_allowlist=inbound_cidr_allowlist,
        )
        normalized_volumes = _normalize_volumes(volumes) if volumes is not None else []
        resolved_client = _resolve_async_client(client)

        if isinstance(image, Image):
            image_ref = await image.build(resolved_client, force=force_build, poll_interval=poll_interval)
        elif isinstance(image, str) and image.strip():
            image_ref = image
        else:
            raise ValueError("image must be a non-empty image reference or an Image instance")

        payload: dict[str, Any] = {"image": image_ref}
        if name is not None:
            payload["name"] = name

        if gpu is not None:
            if isinstance(gpu, str):
                payload["gpu"] = _normalize_gpu_shape(gpu)
            else:
                gpu_list = [_normalize_gpu_shape(g) for g in gpu]
                if not gpu_list:
                    raise ValueError("gpu sequence must not be empty")
                payload["gpu"] = gpu_list[0]
                if len(gpu_list) > 1:
                    payload["gpu_fallbacks"] = gpu_list[1:]

        resources: dict[str, int] = {}
        if cpu is not None:
            resources["cpu"] = cpu
        if memory_gb is not None:
            resources["memory_gb"] = memory_gb
        if scratch_gb is not None:
            resources["scratch_gb"] = scratch_gb
        if shm_gb is not None:
            resources["shm_gb"] = shm_gb
        if resources:
            payload["resources"] = resources

        effective_idle = (command is None) if idle is None else idle
        if command is not None and effective_idle:
            raise ValueError("cannot specify both command and idle=True")
        if command is not None:
            payload["command"] = list(command)
        payload["idle"] = effective_idle

        merged_env = _merge_create_env_and_secrets(env, secrets)
        if merged_env is not None:
            payload["env"] = merged_env
        if labels is not None:
            payload["labels"] = dict(labels)

        if timeout is not None:
            payload["ttl_seconds"] = timeout
        if idle_timeout is not _UNSET and stop_after_inactive_seconds is not _UNSET:
            raise ValueError("specify either 'stop_after_inactive_seconds' or 'idle_timeout', not both")
        explicit_idle_timeout = (stop_after_inactive_seconds is not _UNSET) or (idle_timeout is not _UNSET)
        if stop_after_inactive_seconds is not _UNSET:
            effective_idle_timeout: int | None = stop_after_inactive_seconds
        elif idle_timeout is not _UNSET:
            effective_idle_timeout = idle_timeout
        elif effective_idle:
            # Default 1 h idle-stop applies only to idle sandboxes (not `command=` jobs).
            # Note: port-forward traffic, the main container command, and detached
            # background processes do not count as activity on the server.
            effective_idle_timeout = _DEFAULT_IDLE_TIMEOUT_SECONDS
        else:
            effective_idle_timeout = None
        if effective_idle_timeout is not None:
            payload["stop_after_inactive_seconds"] = effective_idle_timeout

        egress_payload = _build_egress_payload(
            egress=egress,
            block_network=block_network,
            cidr_allowlist=cidr_allowlist,
            host_allowlist=host_allowlist,
        )
        if egress_payload is not None:
            payload["egress"] = egress_payload

        if spot:
            payload["spot"] = {}
        if dind:
            payload["dind"] = True
        if normalized_volumes:
            payload["volumes"] = normalized_volumes
        if ports is not None:
            payload["ports"] = [dict(p) for p in ports]
        if replicas != 1:
            payload["replicas"] = replicas

        has_workspace_secret_ref = _has_named_workspace_secret_ref(env, secrets)
        caller_supplied_key = idempotency_key is not None
        effective_idempotency_key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        cur_task = asyncio.current_task()
        create_meta = getattr(cur_task, "_hedra_create_meta", None) if cur_task is not None else None
        if isinstance(create_meta, dict):
            create_meta["idempotency_key"] = effective_idempotency_key

        attempt_state: dict[str, Any] = {"ever_uncertain": False, "in_flight": False}
        try:
            created_data = await _create_sandbox_request(
                resolved_client,
                payload,
                idempotency_key=effective_idempotency_key,
                attempt_state=attempt_state,
            )
        except BaseException as exc:
            if isinstance(exc, SandboxStreamError):
                exc.details.setdefault("idempotency_key", effective_idempotency_key)
                http_status = exc.details.get("http_status")
                is_client_error = http_status in (400, 422) or (
                    http_status is None
                    and exc.code in ("invalid_argument", "failed_precondition", "bad_request", "unprocessable_entity")
                )
                if gpu is None and has_workspace_secret_ref and is_client_error:
                    raise SandboxStreamError(
                        exc.code,
                        f"{exc.message} {_CPU_SECRET_HINT}",
                        exc.details,
                    ) from exc

            if attempt_state.get("ever_uncertain"):
                leaked_id: str | None = None
                cleanup_err: BaseException | None = None
                in_progress_deadline = attempt_state.get("in_progress_deadline")
                recovery_budget: float | None = None
                should_run_recovery = True
                if attempt_state.get("in_progress_exhausted"):
                    should_run_recovery = False
                    _logger.warning(
                        "sandbox create failed after exhausting in-progress window without confirming stop "
                        "(idempotency_key=%s%s)",
                        effective_idempotency_key,
                        _describe_create_payload(payload),
                    )
                elif isinstance(in_progress_deadline, (int, float)):
                    remaining_window = float(in_progress_deadline) - time.monotonic()
                    if remaining_window > 0:
                        recovery_budget = min(_POST_RECOVERY_BUDGET_SECONDS, remaining_window)

                if should_run_recovery:
                    recovery_task: asyncio.Task[tuple[str | None, BaseException | None]] = asyncio.create_task(
                        _recover_and_stop_post_leak(
                            resolved_client,
                            payload,
                            effective_idempotency_key,
                            # A plain create(name=...) under an SDK-generated key can only replay its
                            # own sandbox, so it is stopped like an unnamed one. create_if_not_exists
                            # skips the stop: another worker may already have adopted that name.
                            stop_recovered=(not caller_supplied_key) and not _adopt_existing_name,
                            budget_seconds=recovery_budget,
                        )
                    )
                    _track_recovery_task(resolved_client, recovery_task, idempotency_key=effective_idempotency_key)
                    try:
                        leaked_id, cleanup_err = await asyncio.shield(recovery_task)
                    except BaseException as rec_exc:
                        cleanup_err = rec_exc
                if isinstance(create_meta, dict):
                    if leaked_id is not None:
                        create_meta["sandbox_id"] = leaked_id
                    if cleanup_err is not None:
                        create_meta["cleanup_error"] = cleanup_err
                if isinstance(exc, SandboxStreamError):
                    exc.details["idempotency_key"] = effective_idempotency_key
                    if name is not None:
                        exc.details.setdefault("sandbox_name", name)
                    if leaked_id is not None:
                        exc.details["sandbox_id"] = leaked_id
                    if cleanup_err is not None:
                        exc.details["cleanup_error"] = str(cleanup_err)
                else:
                    with contextlib.suppress(Exception):
                        setattr(exc, "idempotency_key", effective_idempotency_key)
                        if leaked_id is not None:
                            setattr(exc, "sandbox_id", leaked_id)
                        if cleanup_err is not None:
                            setattr(exc, "cleanup_error", cleanup_err)
                    note_parts = [f"idempotency_key={effective_idempotency_key}"]
                    if name is not None:
                        note_parts.append(f"sandbox_name={name}")
                    if leaked_id is not None:
                        note_parts.append(f"sandbox_id={leaked_id}")
                    if cleanup_err is not None:
                        note_parts.append(f"cleanup_error={cleanup_err}")
                    _add_note(exc, " ".join(note_parts))
            raise

        create_config: dict[str, Any] = {}
        if "gpu" in payload:
            create_config["gpu"] = payload["gpu"]
        if cpu is not None:
            create_config["cpu"] = cpu
        if memory_gb is not None:
            create_config["memory_gb"] = memory_gb
        if scratch_gb is not None:
            create_config["scratch_gb"] = scratch_gb
        if shm_gb is not None:
            create_config["shm_gb"] = shm_gb
        if labels is not None:
            create_config["labels"] = dict(labels)
        if dind:
            create_config["dind"] = True
        if normalized_volumes:
            create_config["volumes"] = [dict(v) for v in normalized_volumes]
        create_config["idle"] = effective_idle
        if explicit_idle_timeout:
            create_config["stop_after_inactive_seconds"] = effective_idle_timeout
        if command is not None:
            create_config["command"] = list(command)
        if egress_payload is not None:
            create_config["egress"] = dict(egress_payload)
        if ports is not None:
            create_config["ports"] = [dict(p) for p in ports]

        sandbox = cls(
            resolved_client,
            created_data,
            replica=replica,
            create_config=create_config,
        )
        await _finalize_created_sandbox(
            sandbox,
            resolved_client,
            wait=wait,
            ready_timeout=ready_timeout,
            poll_interval=poll_interval,
            probe_exec=probe_exec,
            tunnel_specs=tunnel_specs,
            inbound_cidr_allowlist=inbound_cidr_allowlist,
            should_stop=not caller_supplied_key,
            effective_idempotency_key=effective_idempotency_key,
            name=name,
            payload=payload,
        )

        return sandbox

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        client: AsyncHedra,
        name: str,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        client: str,
        /,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @overload
    @classmethod
    def create_if_not_exists(
        cls,
        *,
        name: str,
        client: AsyncHedra | None = None,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @classmethod
    def create_if_not_exists(
        cls,
        client: AsyncHedra | str | None = None,
        name: str | None = None,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext:
        """Idempotently fetch an existing non-terminal sandbox by ``name`` or create it.

        Handles concurrent creation races (HTTP 409 / ``already_exists`` / ``conflict``)
        by re-fetching the existing sandbox. Supports both ``await`` and ``async with``.
        """
        resolved_client, resolved_name = _resolve_client_and_id(
            client, name, method="create_if_not_exists", param_name="name"
        )
        return _SandboxCreateContext(
            cls._create_if_not_exists(
                resolved_client,
                resolved_name,
                image=image,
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
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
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
            )
        )

    @classmethod
    async def _create_if_not_exists(
        cls,
        client: AsyncHedra,
        name: str,
        *,
        image: str | Image = _DEFAULT_SANDBOX_IMAGE,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = False,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = None,
        ports: Sequence[Mapping[str, Any]] | None = None,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> AsyncSandbox:
        existing: AsyncSandbox | None = None
        try:
            existing = await cls.from_name(client, name, replica=replica)
        except SandboxStreamError as exc:
            if exc.code != "not_found" and not (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                raise
        if existing is not None and existing.status not in _TERMINAL_SANDBOX_STATUSES:
            if wait:
                await existing.wait_until_active(
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                )
            return existing

        try:
            return await cls._create(
                client,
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
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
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
                _adopt_existing_name=True,
            )
        except SandboxStreamError as exc:
            in_progress = _is_in_progress_conflict(exc)
            is_conflict = in_progress or (
                exc.code in ("conflict", "already_exists") or exc.details.get("http_status") == 409
            )
            if not is_conflict:
                raise
            try:
                raced = await cls.from_name(client, name, replica=replica)
            except SandboxStreamError:
                if in_progress:
                    raise exc from None
                raise
            if in_progress and raced.status in _TERMINAL_SANDBOX_STATUSES:
                raise
            if in_progress:
                tunnel_specs = _collect_tunnel_specs(
                    encrypted_ports=encrypted_ports,
                    h2_ports=h2_ports,
                    unencrypted_ports=unencrypted_ports,
                    inbound_cidr_allowlist=inbound_cidr_allowlist,
                )
                effective_key = idempotency_key or str(exc.details.get("idempotency_key") or "")
                log_payload: dict[str, Any] = {"name": name}
                if labels is not None:
                    log_payload["labels"] = dict(labels)
                await _finalize_created_sandbox(
                    raced,
                    client,
                    wait=wait,
                    ready_timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                    tunnel_specs=tunnel_specs,
                    inbound_cidr_allowlist=inbound_cidr_allowlist,
                    should_stop=idempotency_key is None,
                    effective_idempotency_key=effective_key,
                    name=name,
                    payload=log_payload,
                )
            elif wait:
                await raced.wait_until_active(
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                )
            return raced

    @overload
    @classmethod
    def resume(
        cls,
        client: AsyncHedra,
        snapshot: AsyncSandbox | SandboxSnapshot | str,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @overload
    @classmethod
    def resume(
        cls,
        client: AsyncSandbox | SandboxSnapshot | str,
        /,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @overload
    @classmethod
    def resume(
        cls,
        *,
        snapshot: AsyncSandbox | SandboxSnapshot | str,
        client: AsyncHedra | None = None,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext: ...

    @classmethod
    def resume(
        cls,
        client: AsyncHedra | AsyncSandbox | SandboxSnapshot | str | None = None,
        snapshot: AsyncSandbox | SandboxSnapshot | str | None = None,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext:
        """Resume a paused sandbox in place or recreate one from a filesystem snapshot.

        - When given a native-paused ``SandboxSnapshot`` (``native_pause=True``), an
          ``AsyncSandbox`` handle, or a sandbox ID/name string (not starting with
          ``"snap_"``), calls ``POST /sandboxes/{id}/resume`` to resume the same
          sandbox ID in place.
        - When given a filesystem ``SandboxSnapshot`` (``native_pause=False``) or a
          ``snap_...`` snapshot ID string, creates a new sandbox from the snapshot's
          OCI image, automatically inheriting non-sensitive ``source_config`` shape
          fields unless explicitly overridden.

        An in-place resume keeps the sandbox's own configuration: the shape, idle
        and network arguments apply only when a new sandbox is created from a
        snapshot. Use ``update()`` / ``set_idle_timeout()`` on the returned handle
        to change a resumed sandbox.
        """
        if isinstance(client, (AsyncSandbox, SandboxSnapshot, str)):
            if snapshot is not None:
                raise TypeError("resume() received duplicate 'snapshot' arguments")
            resolved_client = client._client if isinstance(client, AsyncSandbox) else _resolve_async_client(None)
            resolved_snap: AsyncSandbox | SandboxSnapshot | str = client
        else:
            if snapshot is None:
                raise TypeError("resume() missing required argument: 'snapshot'")
            resolved_client = (
                snapshot._client
                if client is None and isinstance(snapshot, AsyncSandbox)
                else _resolve_async_client(client)
            )
            resolved_snap = snapshot

        return _SandboxCreateContext(
            cls._resume(
                resolved_client,
                resolved_snap,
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
                idle_timeout=idle_timeout,
                stop_after_inactive_seconds=stop_after_inactive_seconds,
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
                idempotency_key=idempotency_key,
            )
        )

    @classmethod
    async def _resume(
        cls,
        client: AsyncHedra,
        snapshot: AsyncSandbox | SandboxSnapshot | str,
        *,
        name: str | None = None,
        gpu: str | Sequence[str] | None = _UNSET,
        cpu: int | None = _UNSET,
        memory_gb: int | None = _UNSET,
        scratch_gb: int | None = _UNSET,
        shm_gb: int | None = _UNSET,
        command: Sequence[str] | None = _UNSET,
        idle: bool | None = _UNSET,
        env: Mapping[str, str | Mapping[str, str] | Secret] | None = None,
        secrets: Sequence[Secret | str] | None = None,
        labels: Mapping[str, str] | None = _UNSET,
        timeout: int | None = None,
        idle_timeout: int | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        egress: Mapping[str, Any] | None = _UNSET,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        dind: bool = _UNSET,
        volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = _UNSET,
        ports: Sequence[Mapping[str, Any]] | None = _UNSET,
        encrypted_ports: Sequence[int] | None = None,
        h2_ports: Sequence[int] | None = None,
        unencrypted_ports: Sequence[int] | None = None,
        inbound_cidr_allowlist: Sequence[str] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        idempotency_key: str | None = None,
    ) -> AsyncSandbox:
        native_target_id: str | None = None
        native_create_cfg: dict[str, Any] | None = None
        fallback_snap: SandboxSnapshot | None = None

        if isinstance(snapshot, AsyncSandbox):
            native_target_id = snapshot.id
            native_create_cfg = dict(snapshot._create_config)
        elif isinstance(snapshot, SandboxSnapshot):
            if snapshot.native_pause and snapshot.sandbox_id:
                native_target_id = snapshot.sandbox_id
                if isinstance(snapshot.source_config, Mapping):
                    native_create_cfg = dict(snapshot.source_config)
                fallback_snap = snapshot
        elif isinstance(snapshot, str):
            if not snapshot.startswith("snap_"):
                native_target_id = snapshot
        else:
            raise TypeError(f"snapshot must be AsyncSandbox, SandboxSnapshot, or str, got {type(snapshot).__name__}")

        if native_target_id is not None:
            try:
                resumed_data = await _resume_sandbox_request(client, native_target_id)
                resumed_sb = cls(
                    client,
                    resumed_data,
                    replica=replica,
                    create_config=native_create_cfg,
                )
                if wait:
                    await resumed_sb.wait_until_active(
                        timeout=ready_timeout,
                        poll_interval=poll_interval,
                        probe_exec=probe_exec,
                    )
                return resumed_sb
            except SandboxStreamError as exc:
                if _is_endpoint_unavailable(exc) and fallback_snap is not None and fallback_snap.image:
                    snapshot = fallback_snap
                else:
                    raise

        if isinstance(snapshot, str):
            raw = await _get_snapshot_request(client, snapshot)
            snap_obj = _snapshot_from_dict(raw)
        elif isinstance(snapshot, SandboxSnapshot):
            snap_obj = snapshot
        else:  # pragma: no cover - unreachable
            raise TypeError(f"snapshot must be SandboxSnapshot or str, got {type(snapshot).__name__}")

        src = snap_obj.source_config if isinstance(snap_obj.source_config, Mapping) else {}
        effective_gpu: str | Sequence[str] | None = src.get("gpu") if gpu is _UNSET else gpu
        effective_cpu: int | None = src.get("cpu") if cpu is _UNSET else cpu
        effective_memory_gb: int | None = src.get("memory_gb") if memory_gb is _UNSET else memory_gb
        effective_scratch_gb: int | None = src.get("scratch_gb") if scratch_gb is _UNSET else scratch_gb
        effective_shm_gb: int | None = src.get("shm_gb") if shm_gb is _UNSET else shm_gb

        if labels is _UNSET:
            src_labels = src.get("labels")
            effective_labels: Mapping[str, str] | None = (
                dict(src_labels) if isinstance(src_labels, Mapping) and src_labels else None
            )
        else:
            effective_labels = labels

        if dind is _UNSET:
            effective_dind = bool(src.get("dind", False)) if effective_gpu is None else False
        else:
            effective_dind = dind

        if volumes is _UNSET:
            src_volumes = src.get("volumes")
            effective_volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]] | None = (
                src_volumes if src_volumes else None
            )
        else:
            effective_volumes = volumes

        if command is _UNSET:
            effective_command: Sequence[str] | None = None if idle is True else src.get("command")
        else:
            effective_command = command

        if idle is _UNSET:
            if command is not _UNSET and command is not None:
                effective_idle: bool | None = None
            else:
                effective_idle = src.get("idle")
        else:
            effective_idle = idle

        has_egress_shorthand = block_network or cidr_allowlist is not None or host_allowlist is not None
        if egress is _UNSET:
            effective_egress: Mapping[str, Any] | None = None if has_egress_shorthand else src.get("egress")
        else:
            effective_egress = egress

        if ports is _UNSET:
            src_ports = src.get("ports")
            effective_ports: Sequence[Mapping[str, Any]] | None = src_ports if src_ports else None
        else:
            effective_ports = ports

        effective_stop_after_inactive: int | None = stop_after_inactive_seconds
        if idle_timeout is _UNSET and stop_after_inactive_seconds is _UNSET and "stop_after_inactive_seconds" in src:
            effective_stop_after_inactive = src["stop_after_inactive_seconds"]

        return await cls._create(
            client,
            image=snap_obj.to_image(),
            name=name,
            gpu=effective_gpu,
            cpu=effective_cpu,
            memory_gb=effective_memory_gb,
            scratch_gb=effective_scratch_gb,
            shm_gb=effective_shm_gb,
            command=effective_command,
            idle=effective_idle,
            env=env,
            secrets=secrets,
            labels=effective_labels,
            timeout=timeout,
            idle_timeout=idle_timeout,
            stop_after_inactive_seconds=effective_stop_after_inactive,
            egress=effective_egress,
            block_network=block_network,
            cidr_allowlist=cidr_allowlist,
            host_allowlist=host_allowlist,
            spot=spot,
            dind=effective_dind,
            volumes=effective_volumes,
            ports=effective_ports,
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
            idempotency_key=idempotency_key,
        )

    @overload
    @classmethod
    async def from_id(
        cls,
        client: AsyncHedra,
        sandbox_id: str,
        *,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @overload
    @classmethod
    async def from_id(
        cls,
        client: str,
        /,
        *,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @overload
    @classmethod
    async def from_id(
        cls,
        *,
        sandbox_id: str,
        client: AsyncHedra | None = None,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @classmethod
    async def from_id(
        cls,
        client: AsyncHedra | str | None = None,
        sandbox_id: str | None = None,
        *,
        replica: int = 0,
    ) -> AsyncSandbox:
        """Fetch an existing sandbox by id or name and return an ``AsyncSandbox`` handle.

        Accepts ``AsyncSandbox.from_id(client, sandbox_id)``,
        ``AsyncSandbox.from_id(sandbox_id)`` (creating a default ``AsyncHedra()``),
        or keyword arguments.
        """
        resolved_client, resolved_id = _resolve_client_and_id(
            client, sandbox_id, method="from_id", param_name="sandbox_id"
        )
        data = await _get_sandbox_request(resolved_client, resolved_id)
        return cls(resolved_client, data, replica=replica)

    @overload
    @classmethod
    async def from_name(
        cls,
        client: AsyncHedra,
        name: str,
        *,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @overload
    @classmethod
    async def from_name(
        cls,
        client: str,
        /,
        *,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @overload
    @classmethod
    async def from_name(
        cls,
        *,
        name: str,
        client: AsyncHedra | None = None,
        replica: int = 0,
    ) -> AsyncSandbox: ...

    @classmethod
    async def from_name(
        cls,
        client: AsyncHedra | str | None = None,
        name: str | None = None,
        *,
        replica: int = 0,
    ) -> AsyncSandbox:
        """Fetch an existing sandbox by name (Modal-style alias for ``from_id``)."""
        resolved_client, resolved_name = _resolve_client_and_id(client, name, method="from_name", param_name="name")
        return await cls.from_id(resolved_client, resolved_name, replica=replica)

    @classmethod
    async def list(
        cls,
        client: AsyncHedra | None = None,
        *,
        labels: Mapping[str, str] | None = None,
        name: str | None = None,
        all: bool = False,
        members: bool = False,
        replica: int = 0,
    ) -> list[AsyncSandbox]:
        """List sandboxes visible to the client's API key (optionally filtered by ``labels``/``name``)."""
        resolved_client = _resolve_async_client(client)
        items = await _list_sandboxes_request(
            resolved_client,
            labels=labels,
            name=name,
            include_all=all,
            members=members,
        )
        return [cls(resolved_client, item, replica=replica) for item in items]

    @classmethod
    async def list_snapshots(cls, client: AsyncHedra | None = None) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        resolved_client = _resolve_async_client(client)
        items = await _list_snapshots_request(resolved_client)
        return [_snapshot_from_dict(item) for item in items]

    @overload
    @classmethod
    async def delete_snapshot(cls, client: AsyncHedra, snapshot_id: str) -> None: ...

    @overload
    @classmethod
    async def delete_snapshot(cls, client: str, /) -> None: ...

    @overload
    @classmethod
    async def delete_snapshot(cls, *, snapshot_id: str, client: AsyncHedra | None = None) -> None: ...

    @classmethod
    async def delete_snapshot(
        cls,
        client: AsyncHedra | str | None = None,
        snapshot_id: str | None = None,
    ) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        resolved_client, resolved_id = _resolve_client_and_id(
            client, snapshot_id, method="delete_snapshot", param_name="snapshot_id"
        )
        try:
            await _delete_snapshot_request(resolved_client, resolved_id)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                return
            raise

    # ------------------------------------------------------------ properties

    @property
    def client(self) -> AsyncHedra:
        return self._client

    @property
    def data(self) -> dict[str, Any]:
        return self._data

    @property
    def id(self) -> str:
        return str(self._data["id"])

    @property
    def name(self) -> str:
        return str(self._data.get("name") or "")

    @property
    def status(self) -> str:
        return str(self._data.get("status") or "")

    @property
    def url(self) -> str | None:
        val = self._data.get("url")
        return str(val) if val is not None else None

    @property
    def internet_url(self) -> str | None:
        val = self._data.get("internet_url")
        return str(val) if val is not None else None

    @property
    def gpu(self) -> str | None:
        val = self._data.get("gpu")
        return str(val) if val is not None else None

    @property
    def replica(self) -> int:
        return self._replica

    @property
    def labels(self) -> dict[str, str]:
        raw = self._data.get("labels")
        if isinstance(raw, Mapping):
            return {str(k): str(v) for k, v in raw.items()}
        return {}

    @property
    def volumes(self) -> _List[dict[str, str]]:
        """Attached volumes as ``[{"name": ..., "path": ...}, ...]``."""
        raw = self._data.get("volumes")
        if isinstance(raw, list):
            out: list[dict[str, str]] = []
            for entry in raw:
                if isinstance(entry, Mapping) and "name" in entry and "path" in entry:
                    out.append({"name": str(entry["name"]), "path": str(entry["path"])})
            return out
        if isinstance(raw, Mapping):
            return [{"name": str(name), "path": str(path)} for path, name in raw.items()]
        return []

    @property
    def stream(self) -> AsyncSandboxStream:
        """Lazily bound ``AsyncSandboxStream`` for this sandbox and replica."""
        if self._stream is None:
            self._stream = self._client.sandbox_stream(self.id, replica=self._replica)
        return self._stream

    @property
    def fs(self) -> AsyncSandboxFilesystem:
        """Native gRPC ``Fs*`` filesystem client for this sandbox."""
        return self.stream.fs

    def with_replica(self, replica: int) -> AsyncSandbox:
        """Return a new ``AsyncSandbox`` handle bound to ``replica`` on the same sandbox."""
        if isinstance(replica, bool) or not isinstance(replica, int) or replica < 0:
            raise ValueError(f"replica must be a non-negative integer, got {replica!r}")
        return AsyncSandbox(
            self._client,
            dict(self._data),
            replica=replica,
            create_config=dict(self._create_config),
        )

    # ------------------------------------------------------------ lifecycle

    async def refresh(self, *, wait_seconds: float | None = None) -> AsyncSandbox:
        """Reload the sandbox state from ``GET /sandboxes/{id}``."""
        self._data = await _get_sandbox_request(self._client, self.id, wait_seconds=wait_seconds)
        return self

    async def poll(self) -> str | None:
        """Refresh sandbox state and return ``None`` while active/starting, or its
        terminal status (``"ended"``, ``"stopped"``, ``"failed"``, etc.) once finished.
        """
        await self.refresh()
        st = self.status
        if st in _FINAL_SANDBOX_STATUSES:
            return st
        return None

    async def wait_until_active(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> AsyncSandbox:
        """Long-poll ``GET /sandboxes/{id}?wait_seconds=...`` until the target replica
        instance is ``running``, then optionally probe ``exec(["true"])`` so the broker
        stream is ready.
        """
        deadline = time.monotonic() + timeout
        refreshed_once = False
        last_get_elapsed: float | None = None

        while True:
            st = self.status
            if st in _TERMINAL_SANDBOX_STATUSES:
                reason = str(self._data.get("end_reason") or "sandbox_not_ready")
                end_msg = self._data.get("end_message")
                message = str(end_msg) if end_msg else f"sandbox {self.id} entered status {st!r} ({reason})"
                raise SandboxStreamError(
                    reason,
                    message,
                    {"sandbox_id": self.id, "status": st},
                )

            if st == "active":
                instances = self._data.get("instances")
                if instances is None and not refreshed_once:
                    # `POST /sandboxes` returns `status="active", instances=None` while the
                    # replica is still starting; long-poll immediately to inspect replica state.
                    remaining = deadline - time.monotonic()
                    wait_s = min(remaining, _LONG_POLL_MAX_SECONDS) if remaining > 0 else None
                    t0 = time.monotonic()
                    await self.refresh(wait_seconds=wait_s)
                    last_get_elapsed = time.monotonic() - t0
                    refreshed_once = True
                    continue

                if instances is None:
                    # Server omitted `instances` even on GET; treat top-level active as ready.
                    break

                if isinstance(instances, list) and instances:
                    target_inst: Mapping[str, Any] | None = None
                    for entry in instances:
                        if isinstance(entry, Mapping) and entry.get("replica") == self._replica:
                            target_inst = entry
                            break
                    if target_inst is not None:
                        inst_status = str(target_inst.get("status") or "")
                        restarting = bool(target_inst.get("restarting", False))
                        if inst_status == "running" and not restarting:
                            break
                        if inst_status in ("failed", "stopped"):
                            reason = str(
                                target_inst.get("failure_reason") or self._data.get("end_reason") or "sandbox_not_ready"
                            )
                            fail_msg = target_inst.get("failure_message") or self._data.get("end_message")
                            message = (
                                str(fail_msg)
                                if fail_msg
                                else (
                                    f"sandbox {self.id} replica {self._replica} entered "
                                    f"status {inst_status!r} ({reason})"
                                )
                            )
                            raise SandboxStreamError(
                                reason,
                                message,
                                {
                                    "sandbox_id": self.id,
                                    "replica": self._replica,
                                    "status": inst_status,
                                    "failure_reason": reason,
                                },
                            )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxStreamError(
                    "timeout",
                    f"sandbox {self.id} did not become ready within {timeout}s (status={st!r})",
                    {"sandbox_id": self.id, "status": st},
                )
            # Only sleep if the previous GET returned faster than `poll_interval`
            # (e.g. an older server that ignores `?wait_seconds=`), preventing busy-spin
            # while giving zero jitter against long-polling servers.
            if last_get_elapsed is not None and last_get_elapsed < poll_interval:
                sleep_for = min(poll_interval - last_get_elapsed, remaining)
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxStreamError(
                        "timeout",
                        f"sandbox {self.id} did not become ready within {timeout}s (status={st!r})",
                        {"sandbox_id": self.id, "status": st},
                    )
            wait_s = min(remaining, _LONG_POLL_MAX_SECONDS)
            t0 = time.monotonic()
            await self.refresh(wait_seconds=wait_s)
            last_get_elapsed = time.monotonic() - t0
            refreshed_once = True

        if probe_exec:
            backoff = min(0.25, max(0.01, poll_interval))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxStreamError(
                        "timeout",
                        f"sandbox {self.id} exec readiness probe timed out after {timeout}s",
                        {"sandbox_id": self.id, "replica": self._replica},
                    )
                try:
                    await asyncio.wait_for(self.stream.exec(["true"]), timeout=remaining)
                    break
                except asyncio.TimeoutError as exc:
                    raise SandboxStreamError(
                        "timeout",
                        f"sandbox {self.id} exec readiness probe timed out after {timeout}s",
                        {"sandbox_id": self.id, "replica": self._replica},
                    ) from exc
                except (SandboxDisconnectedError, SandboxUnreachableError):
                    pass
                except SandboxStreamError as exc:
                    if exc.code == "permission_denied":
                        break
                    if exc.code not in _TRANSIENT_PROBE_ERROR_CODES:
                        raise

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxStreamError(
                        "timeout",
                        f"sandbox {self.id} exec readiness probe timed out after {timeout}s",
                        {"sandbox_id": self.id, "replica": self._replica},
                    )
                await asyncio.sleep(min(backoff, remaining))
                backoff = min(backoff * 2.0, 2.0)

        return self

    async def update(
        self,
        *,
        ttl_ends_at: datetime | None = _UNSET,
        stop_after_inactive_seconds: int | None = _UNSET,
        labels: Mapping[str, str] = _UNSET,
    ) -> AsyncSandbox:
        """Update mutable sandbox settings via ``PATCH /sandboxes/{id}``."""
        patch: dict[str, Any] = {}
        if ttl_ends_at is not _UNSET:
            patch["ttl_ends_at"] = _format_utc_iso(ttl_ends_at) if ttl_ends_at is not None else None
        if stop_after_inactive_seconds is not _UNSET:
            patch["stop_after_inactive_seconds"] = stop_after_inactive_seconds
        if labels is not _UNSET:
            patch["labels"] = dict(labels)
        if not patch:
            raise ValueError("update requires at least one field to update")
        self._data = await _update_sandbox_request(self._client, self.id, patch)
        # Keep the create-time config that pause/resume replays in step with the live value.
        if stop_after_inactive_seconds is not _UNSET:
            self._create_config["stop_after_inactive_seconds"] = stop_after_inactive_seconds
        if labels is not _UNSET:
            self._create_config["labels"] = dict(labels)
        return self

    async def set_timeout(
        self,
        timeout: int | float | timedelta | datetime | None,
    ) -> AsyncSandbox:
        """Update or clear the sandbox's lifetime via ``PATCH /sandboxes/{id}``.

        Accepts relative seconds (``int``/``float``), a ``timedelta``, an
        absolute ``datetime``, or ``None`` to clear the end time.
        """
        return await self.update(ttl_ends_at=_resolve_timeout_ends_at(timeout))

    async def set_ttl(
        self,
        ttl_ends_at: int | float | timedelta | datetime | None,
    ) -> AsyncSandbox:
        """Update or clear the sandbox's end time (delegates to ``set_timeout``)."""
        return await self.set_timeout(ttl_ends_at)

    async def set_idle_timeout(self, seconds: int | timedelta | None) -> AsyncSandbox:
        """Update or clear ``stop_after_inactive_seconds`` via ``PATCH /sandboxes/{id}``."""
        resolved: int | None
        if isinstance(seconds, timedelta):
            total = seconds.total_seconds()
            if not math.isfinite(total) or total <= 0:
                raise ValueError("idle timeout must be > 0")
            resolved = max(1, int(math.ceil(total)))
        elif isinstance(seconds, bool):
            raise ValueError(f"idle timeout must be an int, timedelta, or None, got {seconds!r}")
        else:
            resolved = seconds
        return await self.update(stop_after_inactive_seconds=resolved)

    async def set_labels(self, labels: Mapping[str, str]) -> AsyncSandbox:
        """Replace sandbox labels via ``PATCH /sandboxes/{id}`` (pass ``{}`` to clear)."""
        return await self.update(labels=dict(labels))

    async def set_egress(
        self,
        *,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
    ) -> AsyncSandbox:
        """Update egress rules at runtime via ``PATCH /sandboxes/{id}/egress``."""
        egress_payload = _build_egress_payload(
            egress=egress,
            block_network=block_network,
            cidr_allowlist=cidr_allowlist,
            host_allowlist=host_allowlist,
        )
        if egress_payload is None:
            raise ValueError("set_egress requires egress, block_network=True, cidr_allowlist, or host_allowlist")
        updated = await _update_egress_request(self._client, self.id, egress_payload)
        if isinstance(updated, Mapping) and "id" in updated:
            self._data = dict(updated)
        self._create_config["egress"] = dict(egress_payload)
        return self

    async def restart(
        self,
        *,
        replica: int | None = None,
        wait: bool = False,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> AsyncSandbox:
        """Restart one replica's container in place via ``POST /sandboxes/{id}/restart``."""
        target_replica = self._replica if replica is None else replica
        if isinstance(target_replica, bool) or not isinstance(target_replica, int) or target_replica < 0:
            raise ValueError(f"replica must be a non-negative integer, got {target_replica!r}")
        restarted = await _restart_sandbox_request(self._client, self.id, replica=target_replica)
        if isinstance(restarted, Mapping) and "id" in restarted:
            self._data = dict(restarted)
        else:
            await self.refresh()
        if wait:
            if target_replica == self._replica:
                await self.wait_until_active(
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                )
            else:
                other = self.with_replica(target_replica)
                await other.wait_until_active(
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                )
                self._data = dict(other._data)
        return self

    async def events(self, *, replica: int | None = None) -> _List[SandboxEvent]:
        """List lifecycle events for a sandbox replica via ``GET /sandboxes/{id}/events``."""
        target_replica = self._replica if replica is None else replica
        if isinstance(target_replica, bool) or not isinstance(target_replica, int) or target_replica < 0:
            raise ValueError(f"replica must be a non-negative integer, got {target_replica!r}")
        raw_items = await _list_events_request(self._client, self.id, replica=target_replica)
        return [_event_from_dict(item, default_replica=target_replica) for item in raw_items]

    # ------------------------------------------------------------ tunnels

    async def tunnels(self, timeout: float | None = None) -> dict[int, SandboxTunnel]:
        """List active dynamic tunnels exposed on this sandbox, keyed by port.

        When ``timeout`` is provided, validates ``timeout >= 0``, clamps to
        ``50.0`` seconds, and forwards ``timeout`` as a query parameter to
        ``GET /sandboxes/{id}/tunnels``.
        """
        clamped_timeout: float | None = None
        if timeout is not None:
            if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
                raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")
            clamped_timeout = min(float(timeout), 50.0)
        return await _list_tunnels_request(
            self._client,
            self.id,
            replica=self._replica,
            timeout=clamped_timeout,
        )

    async def open_tunnel(
        self,
        port: int,
        *,
        protocol: str = "encrypted",
        auth_mode: str = "none",
        inbound_cidr_allowlist: Sequence[str] | None = None,
        custom_domain: str | None = None,
    ) -> SandboxTunnel:
        """Open a dynamic inbound tunnel via ``POST /sandboxes/{id}/tunnels``."""
        if isinstance(port, bool) or not (1 <= port <= 65535):
            raise ValueError(f"port must be between 1 and 65535, got {port}")
        payload: dict[str, Any] = {
            "port": port,
            "protocol": protocol,
            "auth_mode": auth_mode,
        }
        if inbound_cidr_allowlist is not None:
            payload["inbound_cidr_allowlist"] = list(inbound_cidr_allowlist)
        if custom_domain is not None:
            if (
                not isinstance(custom_domain, str)
                or not custom_domain.strip()
                or any(ch.isspace() for ch in custom_domain.strip())
            ):
                raise ValueError(f"invalid custom_domain {custom_domain!r}")
            payload["custom_domain"] = custom_domain.strip()
        if self._replica != 0:
            payload["replica"] = self._replica
        raw = await _create_tunnel_request(self._client, self.id, payload)
        return _tunnel_from_dict(raw, default_port=port)

    async def close_tunnel(self, port: int) -> None:
        """Close an exposed tunnel via ``DELETE /sandboxes/{id}/tunnels/{port}`` (idempotent on 404)."""
        try:
            await _delete_tunnel_request(self._client, self.id, port, replica=self._replica)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                return
            raise

    async def create_connect_token(
        self,
        port: int | None = None,
        *,
        user_metadata: str | Mapping[str, Any] | None = None,
        ttl_seconds: int | None = None,
    ) -> SandboxConnectToken:
        """Mint a connect token for an authenticated sandbox tunnel."""
        payload: dict[str, Any] = {}
        if port is not None:
            payload["port"] = port
        if user_metadata is not None:
            payload["user_metadata"] = dict(user_metadata) if isinstance(user_metadata, Mapping) else user_metadata
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds
        if self._replica != 0:
            payload["replica"] = self._replica
        raw = await _create_connect_token_request(self._client, self.id, payload)
        return _connect_token_from_dict(raw)

    # ------------------------------------------------------------ snapshots

    async def snapshot_filesystem(
        self,
        *,
        exclude_paths: Sequence[str] | None = None,
        wait: bool = True,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
    ) -> SandboxSnapshot:
        """Capture a filesystem snapshot via ``POST /sandboxes/{id}/snapshots``."""
        payload: dict[str, Any] = {}
        if exclude_paths is not None:
            payload["exclude_paths"] = list(exclude_paths)
        raw = await _create_snapshot_request(self._client, self.id, payload)
        snap = _snapshot_from_dict(raw)
        if not wait:
            return snap

        deadline = time.monotonic() + timeout
        while True:
            if snap.status in ("ready", "succeeded"):
                return snap
            if snap.status in ("failed", "cancelled"):
                failure = snap.failure or {}
                code = str(failure.get("code") or ("cancelled" if snap.status == "cancelled" else "snapshot_failed"))
                msg = str(failure.get("message") or f"snapshot {snap.id} {snap.status}")
                raise SandboxStreamError(code, msg, {"snapshot_id": snap.id, "status": snap.status})
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxStreamError(
                    "timeout",
                    f"snapshot {snap.id} did not complete within {timeout}s (status={snap.status!r})",
                    {"snapshot_id": snap.id, "status": snap.status},
                )
            await asyncio.sleep(min(poll_interval, remaining))
            raw = await _get_snapshot_request(self._client, snap.id)
            snap = _snapshot_from_dict(raw)

    def _extract_source_config(self) -> dict[str, Any]:
        """Extract non-sensitive creation defaults from live state and original create config.

        NEVER includes environment variable values or secrets.
        """
        cfg: dict[str, Any] = {
            "sandbox_id": self.id,
            "sandbox_name": self.name,
        }
        # Start from non-sensitive create-time defaults (if created in this process).
        for key in (
            "gpu",
            "cpu",
            "memory_gb",
            "scratch_gb",
            "shm_gb",
            "labels",
            "dind",
            "volumes",
            "idle",
            "stop_after_inactive_seconds",
            "command",
            "egress",
            "ports",
        ):
            if key in self._create_config:
                val = self._create_config[key]
                if isinstance(val, Mapping):
                    cfg[key] = dict(val)
                elif isinstance(val, list):
                    cfg[key] = [dict(x) if isinstance(x, Mapping) else x for x in val]
                else:
                    cfg[key] = val

        # Overlay live values from self._data.
        if "gpu" in self._data:
            cfg["gpu"] = self.gpu
        resources = self._data.get("resources")
        res_map = resources if isinstance(resources, Mapping) else {}
        for rk in ("cpu", "memory_gb", "scratch_gb", "shm_gb"):
            if rk in res_map and res_map[rk] is not None:
                cfg[rk] = int(res_map[rk])
            elif rk in self._data and self._data[rk] is not None:
                cfg[rk] = int(self._data[rk])
        if "labels" in self._data and self._data["labels"] is not None:
            cfg["labels"] = self.labels
        if "dind" in self._data and self._data["dind"] is not None:
            cfg["dind"] = bool(self._data["dind"])
        if "volumes" in self._data and self._data["volumes"] is not None:
            cfg["volumes"] = self.volumes
        if "idle" in self._data and self._data["idle"] is not None:
            cfg["idle"] = bool(self._data["idle"])
        if "command" in self._data and isinstance(self._data["command"], list):
            cfg["command"] = [str(c) for c in self._data["command"]]
        if "egress" in self._data and isinstance(self._data["egress"], Mapping):
            cfg["egress"] = dict(self._data["egress"])
        if "ports" in self._data and isinstance(self._data["ports"], list):
            cfg["ports"] = [dict(p) for p in self._data["ports"] if isinstance(p, Mapping)]

        return cfg

    async def pause(
        self,
        *,
        keep_memory: bool = True,
        exclude_paths: Sequence[str] | None = None,
        wait: bool = True,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
    ) -> SandboxSnapshot:
        """Pause the sandbox via native ``POST /sandboxes/{id}/pause`` when supported,
        falling back to ``snapshot_filesystem()`` + ``terminate()`` when the server
        does not yet expose native pause (HTTP 404/405/501).

        Restore later with ``AsyncSandbox.resume(snapshot, ...)`` (or ``resume(sb)``
        for native pause).

        The snapshot records an explicit ``idle_timeout`` /
        ``stop_after_inactive_seconds`` choice (``None`` included) only on the
        handle ``create()`` returned: the API does not report the setting, so a
        handle from ``from_id`` / ``from_name`` / ``list`` does not know it. On
        the fallback path, ``resume()`` of such a snapshot applies the 1 h idle
        default again unless you pass the value.
        """
        source_config = self._extract_source_config()
        try:
            paused = await _pause_sandbox_request(
                self._client,
                self.id,
                {"keep_memory": keep_memory},
            )
        except SandboxStreamError as exc:
            if not _is_endpoint_unavailable(exc):
                raise
        else:
            if isinstance(paused, Mapping) and "id" in paused:
                self._data = dict(paused)
            else:
                await self.refresh()

            if wait and self.status == "pausing":
                deadline = time.monotonic() + timeout
                while self.status == "pausing":
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SandboxStreamError(
                            "timeout",
                            f"sandbox {self.id} did not finish pausing within {timeout}s",
                            {"sandbox_id": self.id, "status": self.status},
                        )
                    await asyncio.sleep(min(poll_interval, remaining))
                    await self.refresh()
                if self.status in _TERMINAL_SANDBOX_STATUSES:
                    raise SandboxStreamError(
                        str(self._data.get("end_reason") or "pause_failed"),
                        f"sandbox {self.id} entered status {self.status!r} while pausing",
                        {"sandbox_id": self.id, "status": self.status},
                    )

            paused_at = _parse_optional_dt(self._data.get("paused_at") or self._data.get("updated_at"))
            image_val = self._data.get("image")
            return SandboxSnapshot(
                id=self.id,
                status=str(self._data.get("status") or "paused"),
                image=str(image_val) if isinstance(image_val, str) and image_val else None,
                created_at=paused_at,
                completed_at=paused_at,
                source_config=source_config,
                sandbox_id=self.id,
                native_pause=True,
            )

        snap = await self.snapshot_filesystem(
            exclude_paths=exclude_paths,
            wait=True,
            timeout=timeout,
            poll_interval=poll_interval,
        )
        await self.terminate(wait=wait, timeout=timeout, poll_interval=poll_interval)
        return SandboxSnapshot(
            id=snap.id,
            status=snap.status,
            image=snap.image,
            size_bytes=snap.size_bytes,
            created_at=snap.created_at,
            completed_at=snap.completed_at,
            failure=snap.failure,
            source_config=source_config,
            sandbox_id=self.id,
            native_pause=False,
        )

    async def terminate(
        self,
        *,
        wait: bool = False,
        timeout: float = 60.0,
        poll_interval: float = 0.5,
    ) -> None:
        """Stop the sandbox via ``POST /sandboxes/{id}/stop`` (idempotent on 404).

        When ``wait=True``, polls ``GET /sandboxes/{id}`` until the sandbox
        reaches a terminal state (or returns 404).
        """
        try:
            self._data = await _stop_sandbox_request(self._client, self.id)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                return
            raise

        if not wait:
            return

        deadline = time.monotonic() + timeout
        while self.status not in _FINAL_SANDBOX_STATUSES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxStreamError(
                    "timeout",
                    f"sandbox {self.id} did not terminate within {timeout}s (status={self.status!r})",
                    {"sandbox_id": self.id, "status": self.status},
                )
            await asyncio.sleep(min(poll_interval, remaining))
            try:
                await self.refresh()
            except SandboxStreamError as exc:
                if exc.code == "not_found" or (exc.details.get("http_status") == 404 and exc.code != "unimplemented"):
                    return
                raise

    async def stop(
        self,
        *,
        wait: bool = False,
        timeout: float = 60.0,
        poll_interval: float = 0.5,
    ) -> None:
        """Alias for ``terminate()``."""
        await self.terminate(wait=wait, timeout=timeout, poll_interval=poll_interval)

    # ------------------------------------------------------------ streaming

    async def exec(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | bytes | AsyncIterable[bytes] | None = None,
        on_stdout: OutputCallback | None = None,
        on_stderr: OutputCallback | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> CommandResult:
        """Run a command inside the sandbox and return a text-first ``CommandResult``.

        Passing a ``str`` executes it via ``["bash", "-c", argv]``; passing a
        sequence of strings executes it directly as ``argv``.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        raw = await self.stream.exec(
            _normalize_argv(argv),
            env=env,
            stdin=stdin,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            workdir=workdir,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            timeout=timeout,
            secret_names=secret_names,
            secrets=secrets,
        )
        return CommandResult.from_exec_result(raw)

    def exec_tty(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        rows: int = 24,
        cols: int = 80,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> AbstractAsyncContextManager[AsyncTTYSession]:
        """Open an interactive PTY session as an async context manager.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        return self.stream.exec_tty(
            _normalize_argv(argv),
            env=env,
            rows=rows,
            cols=cols,
            workdir=workdir,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            timeout=timeout,
            secret_names=secret_names,
            secrets=secrets,
        )

    def spawn(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        timeout: int | float | None = None,
        secret_names: Sequence[str] | None = None,
        secrets: Sequence[Secret | str] | None = None,
    ) -> _AsyncProcessSpawnContext:
        """Spawn a detached live process inside the sandbox.

        ``workdir`` / ``cwd`` and ``secrets`` / ``secret_names`` need a sandbox
        broker recent enough to support them. An older broker ignores them
        and reports no error: the command runs in the image's default directory
        and without those secrets.
        """
        return self.stream.spawn(
            _normalize_argv(argv),
            env=env,
            workdir=workdir,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            timeout=timeout,
            secret_names=secret_names,
            secrets=secrets,
        )

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: Literal[False] = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> AsyncIterator[str]: ...

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: Literal[True],
        lines: Literal[False] = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> AsyncIterator[bytes]: ...

    @overload
    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: bool = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> AsyncIterator[str | bytes]: ...

    def logs(
        self,
        *,
        follow: bool = False,
        since: datetime | None = None,
        raw: bool = False,
        lines: bool = False,
        keepends: bool = False,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> AsyncIterator[str | bytes]:
        """Stream sandbox container logs incrementally as decoded ``str`` (or ``bytes`` if ``raw=True``).

        When ``lines=True``, incrementally splits decoded text on ``\\r\\n`` / ``\\n``
        (safe across split multi-byte UTF-8 chunks and trailing partial lines on EOF).
        Raises ``ValueError`` if both ``lines=True`` and ``raw=True`` are set.
        """
        if lines and raw:
            raise ValueError("cannot combine lines=True with raw=True")

        async def _iter() -> AsyncIterator[str | bytes]:
            if raw:
                async for chunk in self.stream.logs(follow=follow, since=since):
                    if chunk.data:
                        yield chunk.data
                return

            decoder = codecs.getincrementaldecoder(encoding)(errors)
            if not lines:
                async for chunk in self.stream.logs(follow=follow, since=since):
                    if chunk.data:
                        text = decoder.decode(chunk.data, final=False)
                        if text:
                            yield text
                tail = decoder.decode(b"", final=True)
                if tail:
                    yield tail
                return

            buf = ""
            async for chunk in self.stream.logs(follow=follow, since=since):
                if chunk.data:
                    buf += decoder.decode(chunk.data, final=False)
                    while True:
                        idx = buf.find("\n")
                        if idx < 0:
                            break
                        raw_line = buf[: idx + 1]
                        buf = buf[idx + 1 :]
                        if keepends:
                            yield raw_line
                        else:
                            yield raw_line[:-2] if raw_line.endswith("\r\n") else raw_line[:-1]
            tail = decoder.decode(b"", final=True)
            if tail:
                buf += tail
            if buf:
                while True:
                    idx = buf.find("\n")
                    if idx < 0:
                        break
                    raw_line = buf[: idx + 1]
                    buf = buf[idx + 1 :]
                    if keepends:
                        yield raw_line
                    else:
                        yield raw_line[:-2] if raw_line.endswith("\r\n") else raw_line[:-1]
                if buf:
                    yield buf if keepends else (buf[:-1] if buf.endswith("\r") else buf)

        return _iter()

    def open(
        self,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> _AsyncFileOpenContext:
        """Open a file inside the sandbox via native ``FsRead`` / ``FsWrite`` RPCs.

        Exiting an ``async with`` block flushes buffered writes (including on
        normal exceptions, ``SystemExit``, and ``GeneratorExit``) unless a prior
        ``flush()`` already failed or exit was caused by ``asyncio.CancelledError``
        or ``KeyboardInterrupt``.
        """
        return self.fs.open(
            path,
            mode=mode,
            encoding=encoding,
            create_parents=create_parents,
        )

    async def cp_to(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Copy a local file or directory into ``remote_path`` in the sandbox.

        When ``compress=True`` (default), streams gzip-compressed tar over gRPC
        whenever ``gzip`` is available in the sandbox. When
        ``use_blob_transfer=True`` and the local transfer size is at least
        ``blob_threshold_bytes``, uploads via ``POST /sandboxes/{id}/transfers``
        and extracts from presigned storage inside the sandbox, transparently
        falling back to gRPC streaming if transfers are unavailable or egress is
        blocked.
        """
        resolved_mode: str | None = None
        if use_blob_transfer:
            resolved_mode_out: list[str] = []
            transferred = await self._try_blob_cp_to(
                local_path,
                remote_path,
                blob_threshold_bytes=blob_threshold_bytes,
                _resolved_mode_out=resolved_mode_out,
            )
            if transferred:
                return
            if resolved_mode_out:
                resolved_mode = resolved_mode_out[0]
        if resolved_mode is not None:
            await self.stream.cp_to(local_path, remote_path, compress=compress, _resolved_mode=resolved_mode)
        else:
            await self.stream.cp_to(local_path, remote_path, compress=compress)

    async def cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
        max_bytes: int | None = None,
        max_members: int | None = None,
    ) -> None:
        """Copy a remote file or directory from ``remote_path`` to ``local_path``.

        When ``compress=True`` (default), streams gzip-compressed tar over gRPC
        whenever ``gzip`` is available in the sandbox. If cancelled or timed out
        while extracting locally, waits for any in-progress file write to finish
        before raising so no background extractor thread can race with a retry. When
        ``use_blob_transfer=True``, attempts presigned object-storage transfer
        via ``POST /sandboxes/{id}/transfers`` and transparently falls back to
        gRPC streaming (using the target path resolved once before download so
        mid-stream fallbacks do not nest) if transfers are unavailable, egress is
        blocked, or the blob download fails. ``max_bytes`` and ``max_members``
        optionally bound total extracted bytes and archive members (``None`` for
        unlimited). Symlinks whose targets are absolute, contain ``..`` after a
        path name, form a loop, exceed 4096 bytes, or resolve outside the copied
        directory are skipped with a warning; copy a parent directory holding
        both the symlink and its target to preserve them. Archive symlinks are
        validated against what is on disk during the copy (not against future
        symlink creations by later copies).
        """
        _ = blob_threshold_bytes  # symmetric knob with cp_to
        _validate_extract_limits(max_bytes, max_members)
        resolved_target: tuple[str, str] | None = None
        if use_blob_transfer:
            clean_remote = _validate_remote(remote_path)
            if clean_remote == "/":
                raise ValueError("cannot cp_from '/' directly")
            stripped_remote = remote_path.rstrip("/") or "/"
            base = "." if stripped_remote.endswith("/.") else posixpath.basename(clean_remote)
            resolved_target = _local_target(os.fspath(local_path), base)
            transferred = await self._try_blob_cp_from(
                remote_path,
                local_path,
                max_bytes=max_bytes,
                max_members=max_members,
                _resolved_target=resolved_target,
            )
            if transferred:
                return
        cp_kwargs: dict[str, Any] = {"compress": compress}
        if max_bytes is not None:
            cp_kwargs["max_bytes"] = max_bytes
        if max_members is not None:
            cp_kwargs["max_members"] = max_members
        if resolved_target is not None:
            cp_kwargs["_resolved_target"] = resolved_target
        await self.stream.cp_from(remote_path, local_path, **cp_kwargs)

    async def upload(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
    ) -> None:
        """Alias for ``cp_to(...)``."""
        await self.cp_to(
            local_path,
            remote_path,
            compress=compress,
            use_blob_transfer=use_blob_transfer,
            blob_threshold_bytes=blob_threshold_bytes,
        )

    async def download(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        compress: bool = True,
        use_blob_transfer: bool = False,
        blob_threshold_bytes: int = 4 << 20,
        max_bytes: int | None = None,
        max_members: int | None = None,
    ) -> None:
        """Alias for ``cp_from(...)``.

        Symlinks whose targets are absolute, contain ``..`` after a path name,
        form a loop, exceed 4096 bytes, or resolve outside the copied directory
        are skipped with a warning; copy a parent directory holding both the
        symlink and its target to preserve them. Archive symlinks are validated
        against what is on disk during the copy (not against future symlink
        creations by later copies).
        """
        await self.cp_from(
            remote_path,
            local_path,
            compress=compress,
            use_blob_transfer=use_blob_transfer,
            blob_threshold_bytes=blob_threshold_bytes,
            max_bytes=max_bytes,
            max_members=max_members,
        )

    async def _try_blob_cp_to(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        blob_threshold_bytes: int,
        _resolved_mode_out: _List[str] | None = None,
    ) -> bool:
        local_str = os.fspath(local_path)
        abs_local = os.path.abspath(local_str)
        if os.path.dirname(abs_local) == abs_local:
            raise ValueError("copy what is under the root, not the root itself")
        src = os.path.realpath(abs_local)
        st = os.stat(src)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise ValueError(f"{local_str} is not a file or a directory")
        clean_remote = _validate_remote(remote_path)
        parent_remote = posixpath.dirname(clean_remote) or "/"

        raw_size = await asyncio.to_thread(_local_path_size, src, blob_threshold_bytes)
        if raw_size < blob_threshold_bytes:
            return False

        stripped_local = local_str.rstrip("/" + os.sep) or local_str
        merge_contents = stripped_local == "." or stripped_local.endswith(("/.", f"{os.sep}."))
        top_name = "." if merge_contents else os.path.basename(abs_local)
        target_basename = posixpath.basename(clean_remote)

        cancel_pack = threading.Event()
        # Shielded so a cancel that lands after the pack thread returns still sees its temp file,
        # which the done-callback then closes.
        pack_task = asyncio.ensure_future(
            asyncio.to_thread(
                _pack_deterministic_tar_gz_to_tempfile,
                src,
                top_name,
                _MAX_BLOB_TRANSFER_BYTES,
                cancel_pack,
            )
        )
        try:
            packed = await asyncio.shield(pack_task)
        except OSError:
            return False
        except BaseException:
            cancel_pack.set()
            pack_task.add_done_callback(_close_abandoned_pack)
            raise
        if packed is None:
            return False
        tmp_file, size_bytes, sha256_hex = packed
        try:
            try:
                transfer = await _create_transfer_request(
                    self._client,
                    self.id,
                    {
                        "direction": "upload",
                        "sha256": sha256_hex,
                        "size_bytes": size_bytes,
                        "replica": self._replica,
                    },
                )
            except SandboxStreamError as exc:
                if _is_transfer_unavailable(exc):
                    return False
                raise

            reused = bool(transfer.get("reused", False))
            upload_url = transfer.get("upload_url")
            upload_headers = _extract_str_headers(transfer.get("upload_headers"))
            download_url = transfer.get("download_url")
            download_headers = _extract_str_headers(transfer.get("download_headers"))
            if not _is_safe_transfer_url(download_url):
                return False
            assert isinstance(download_url, str)

            if not reused:
                if not _is_safe_transfer_url(upload_url):
                    return False
                assert isinstance(upload_url, str)
                put_headers = dict(upload_headers)
                if not any(k.lower() == "content-length" for k in put_headers):
                    put_headers["Content-Length"] = str(size_bytes)

                async def _iter_tmp_chunks() -> AsyncIterator[bytes]:
                    tmp_file.seek(0)
                    while True:
                        chunk = await asyncio.to_thread(tmp_file.read, _BLOB_UPLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        yield chunk

                try:
                    async with httpx.AsyncClient(timeout=300.0) as upload_client:
                        resp = await upload_client.put(
                            upload_url,
                            content=_iter_tmp_chunks(),
                            headers=put_headers,
                        )
                except httpx.HTTPError:
                    return False
                if resp.status_code >= 300:
                    return False
        finally:
            tmp_file.close()

        pull_env: dict[str, str] = {"_HEDRA_TRANSFER_URL": download_url}
        if download_headers:
            pull_env["_HEDRA_TRANSFER_HEADERS"] = json.dumps(download_headers)

        capture_mode_out = _resolved_mode_out if stat.S_ISDIR(st.st_mode) else None
        mode_buf = bytearray()

        def _capture_mode(chunk: bytes) -> None:
            if capture_mode_out is None or capture_mode_out:
                return
            remaining = 64 - len(mode_buf)
            if remaining > 0:
                mode_buf.extend(chunk[:remaining])
            nl = mode_buf.find(b"\n")
            if nl >= 0:
                line = mode_buf[:nl].decode("utf-8", "replace").strip()
                if line in ("__hedra_cp_mode:dir", "__hedra_cp_mode:new"):
                    capture_mode_out.append(line.split(":", 1)[1])

        exec_kwargs: dict[str, Any] = {"env": pull_env}
        if capture_mode_out is not None:
            exec_kwargs["on_stdout"] = _capture_mode

        try:
            res = await self.stream.exec(
                [
                    "sh",
                    "-c",
                    _BLOB_PULL_SCRIPT,
                    "cp",
                    remote_path,
                    parent_remote,
                    top_name,
                    target_basename,
                ],
                **exec_kwargs,
            )
        except SandboxStreamError:
            return False
        if capture_mode_out is not None and not capture_mode_out and res.stdout:
            _capture_mode(res.stdout)
        return res.exit_code == 0

    async def _try_blob_cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
        *,
        max_bytes: int | None = None,
        max_members: int | None = None,
        _resolved_target: tuple[str, str] | None = None,
    ) -> bool:
        _validate_extract_limits(max_bytes, max_members)
        clean_remote = _validate_remote(remote_path)
        if clean_remote == "/":
            raise ValueError("cannot cp_from '/' directly")
        stripped_remote = remote_path.rstrip("/") or "/"
        if stripped_remote.endswith("/."):
            parent, base = clean_remote, "."
        else:
            parent = posixpath.dirname(clean_remote) or "/"
            base = posixpath.basename(clean_remote)

        dest_dir, target_name = (
            _resolved_target if _resolved_target is not None else _local_target(os.fspath(local_path), base)
        )
        umask = _process_umask()

        try:
            transfer = await _create_transfer_request(
                self._client,
                self.id,
                {
                    "direction": "download",
                    "replica": self._replica,
                },
            )
        except SandboxStreamError as exc:
            if _is_transfer_unavailable(exc):
                return False
            raise

        upload_url = transfer.get("upload_url")
        upload_headers = _extract_str_headers(transfer.get("upload_headers"))
        download_url = transfer.get("download_url")
        download_headers = _extract_str_headers(transfer.get("download_headers"))
        if not _is_safe_transfer_url(upload_url) or not _is_safe_transfer_url(download_url):
            return False
        assert isinstance(upload_url, str) and isinstance(download_url, str)

        push_env: dict[str, str] = {"_HEDRA_TRANSFER_URL": upload_url}
        if upload_headers:
            push_env["_HEDRA_TRANSFER_HEADERS"] = json.dumps(upload_headers)

        try:
            res = await self.stream.exec(
                ["sh", "-c", _BLOB_PUSH_SCRIPT, "cp", parent, base],
                env=push_env,
            )
        except SandboxStreamError:
            return False
        if res.exit_code != 0:
            return False

        recv_q: queue.Queue[bytes | _StreamEnded | None] = queue.Queue(maxsize=_QUEUE_DEPTH)
        reader = _QueueReader(recv_q)
        extract_err: list[BaseException] = []
        extract_failed = threading.Event()
        cancel_extract = threading.Event()

        def run_extract() -> None:
            try:
                _extract_tar(
                    reader,
                    dest_dir,
                    base,
                    target_name,
                    umask=umask,
                    cancel_event=cancel_extract,
                    max_bytes=max_bytes,
                    max_members=max_members,
                )
            except _StreamEnded:
                pass
            except BaseException as exc:
                extract_err.append(exc)
                extract_failed.set()
            finally:
                reader.drain()

        extractor = threading.Thread(target=run_extract, daemon=True)
        extractor.start()
        decoder = _AutoGunzipDecoder()
        download_failed = False
        completed = False
        transfer_cancelled = False
        try:
            async with (
                httpx.AsyncClient(timeout=300.0) as dl_client,
                dl_client.stream("GET", download_url, headers=download_headers) as resp,
            ):
                if resp.status_code >= 300:
                    download_failed = True
                else:
                    async for chunk in resp.aiter_bytes(65536):
                        if extract_failed.is_set():
                            break
                        for decoded in decoder.iter_feed(chunk):
                            if not await _put_queue_item(recv_q, decoded, stop_event=extract_failed):
                                break
                        if extract_failed.is_set():
                            break
                    if not extract_failed.is_set():
                        for tail in decoder.iter_finish():
                            if not await _put_queue_item(recv_q, tail, stop_event=extract_failed):
                                break
                    if not extract_failed.is_set():
                        completed = True
        except (httpx.HTTPError, zlib.error):
            download_failed = True
        except asyncio.CancelledError:
            transfer_cancelled = True
            raise
        finally:

            def _abort_blob_queue() -> None:
                cancel_extract.set()
                while True:
                    try:
                        recv_q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    recv_q.put_nowait(_StreamEnded())
                except queue.Full:
                    with contextlib.suppress(queue.Empty):
                        recv_q.get_nowait()
                    with contextlib.suppress(queue.Full):
                        recv_q.put_nowait(_StreamEnded())

            cancel_exc: asyncio.CancelledError | None = None
            put_exc: BaseException | None = None
            wait_cancel: asyncio.CancelledError | None = None
            try:
                if completed and not download_failed and not transfer_cancelled:
                    try:
                        await _put_queue_item(recv_q, None)
                    except asyncio.CancelledError as exc:
                        cancel_exc = exc
                        _abort_blob_queue()
                    except BaseException as exc:
                        put_exc = exc
                        _abort_blob_queue()
                else:
                    _abort_blob_queue()

                wait_cancel = await _wait_for_extractor(extractor, _abort_blob_queue)
                if wait_cancel is not None and cancel_exc is None:
                    cancel_exc = wait_cancel
                if transfer_cancelled or cancel_exc is not None or put_exc is not None:
                    extract_err.clear()  # not raised below, and its traceback holds this list
                if put_exc is not None:
                    raise put_exc
                if cancel_exc is not None and not transfer_cancelled:
                    raise cancel_exc
            finally:
                cancel_exc = None
                wait_cancel = None
                put_exc = None

        try:
            if extract_err:
                # Taken off the list: its traceback holds this frame, which would be a cycle.
                raise extract_err.pop(0)
            return not download_failed
        finally:
            extract_err.clear()

    def port_forward(
        self,
        remote_port: int,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 0,
    ) -> AsyncPortForward:
        """Return an ``AsyncPortForward`` context manager for ``remote_port``.

        Note: traffic over ``port_forward`` does not count as sandbox activity
        for ``stop_after_inactive_seconds``; pass ``idle_timeout=None`` on
        create (or ``set_idle_timeout(None)``) for long-lived port-forwarded
        services.
        """
        return self.stream.port_forward(
            remote_port,
            local_host=local_host,
            local_port=local_port,
        )

    # ------------------------------------------------------------ context manager

    async def __aenter__(self) -> AsyncSandbox:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.terminate()

    def __repr__(self) -> str:
        return f"<AsyncSandbox id={self.id!r} name={self.name!r} status={self.status!r}>"


# ------------------------------------------------------------------ REST wrappers


def _track_recovery_task(
    client: Any,
    task: asyncio.Task[Any],
    *,
    idempotency_key: str | None = None,
    sandbox_id: str | None = None,
) -> None:
    """Register a background create-recovery/cleanup task so client close awaits it."""
    setattr(task, "_hedra_create_recovery", True)
    # Named in the sync runner's close() log if the task outlives its drain deadline.
    setattr(task, "_hedra_recovery_idempotency_key", idempotency_key)
    setattr(task, "_hedra_recovery_sandbox_id", sandbox_id)
    pending = getattr(client, "_pending_create_recoveries", None)
    if isinstance(pending, set):
        pending.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            pending.discard(done_task)
            if not done_task.cancelled():
                with contextlib.suppress(BaseException):
                    done_task.exception()

        task.add_done_callback(_on_done)


def _is_in_progress_conflict(exc: SandboxStreamError) -> bool:
    return exc.code == "already_in_progress"


_UNSENT_HTTPX_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# The API's error code for a create whose start it could not confirm; the create may exist.
_START_UNKNOWN_CODE = "sandbox_start_unknown"
# The same answer from a server that predates that code: an enveloped 503 coded UNAVAILABLE,
# told apart from a refusal only by its message.
_UNDECIDED_CREATE_503_PHRASE = "could not tell whether the sandbox started"


def _is_definitely_unsent_error(exc: BaseException) -> bool:
    """Return True if the HTTP request could not have reached the server."""
    if isinstance(exc, _UNSENT_HTTPX_ERRORS):
        return True
    if isinstance(exc, SandboxUnreachableError):
        return isinstance(exc.__cause__, _UNSENT_HTTPX_ERRORS)
    return False


def _is_permanent_create_4xx(exc: BaseException) -> bool:
    """Return True if the server definitively rejected POST /sandboxes without creating one."""
    if not isinstance(exc, SandboxStreamError):
        return False
    if _is_in_progress_conflict(exc):
        return False
    status = exc.details.get("http_status")
    if status in (408, 429):
        return False
    if isinstance(status, int) and 400 <= status < 500:
        return True
    if status is None and exc.code in (
        "invalid_argument",
        "failed_precondition",
        "bad_request",
        "unprocessable_entity",
        "unauthenticated",
        "permission_denied",
        "not_found",
        "already_exists",
        "conflict",
        "unimplemented",
    ):
        return True
    return False


def _is_retryable_create_error(exc: BaseException) -> bool:
    """Return True if POST /sandboxes may be retried with the same Idempotency-Key."""
    if isinstance(exc, SandboxUnreachableError):
        return True
    if isinstance(exc, SandboxStreamError):
        status = exc.details.get("http_status")
        if status in (408, 429, 500, 502, 503, 504):
            return True
        if exc.code in ("unavailable", "timeout", "deadline_exceeded", "resource_exhausted", _START_UNKNOWN_CODE):
            return True
    return False


def _is_enveloped_503_refusal(exc: BaseException) -> bool:
    """Return True if ``exc`` is an API-enveloped 503 UNAVAILABLE refusal that released the key."""
    if not isinstance(exc, SandboxStreamError):
        return False
    return (
        exc.details.get("http_status") == 503
        and exc.code == "unavailable"
        and _UNDECIDED_CREATE_503_PHRASE not in exc.message.lower()
    )


def _is_uncertain_post_error(exc: BaseException) -> bool:
    """Return True if a failed POST /sandboxes attempt may have reached the server."""
    if _is_definitely_unsent_error(exc):
        return False
    if _is_permanent_create_4xx(exc):
        return False
    if isinstance(exc, (asyncio.CancelledError, asyncio.TimeoutError, TimeoutError, KeyboardInterrupt)):
        return True
    if isinstance(exc, SandboxUnreachableError):
        return True
    if isinstance(exc, SandboxStreamError):
        status = exc.details.get("http_status")
        # The API could not tell whether the sandbox started: the create stays pending under
        # the key, so it may exist.
        if exc.code == _START_UNKNOWN_CODE:
            return True
        # The server answers 429 before any row exists (quota, rate limit): nothing to recover.
        if status == 429:
            return False
        # A 503 in the API's own error envelope (code UNAVAILABLE) is a refusal that released the
        # key, so a replay would be a new create. Two 503s say nothing about the POST: a bare one
        # (a load balancer's, or another JSON shape such as a proxy's numeric code) and, from a
        # server that predates SANDBOX_START_UNKNOWN, the same undecided answer coded
        # UNAVAILABLE, which only its message tells apart.
        if _is_enveloped_503_refusal(exc):
            return False
        return True
    return False


def _retry_delay(exc: BaseException | None, default_backoff: float, remaining: float) -> float:
    """Compute the sleep: the backoff is a floor, and Retry-After is capped at 60 s."""
    delay = default_backoff
    if isinstance(exc, SandboxStreamError):
        ra = exc.details.get("retry_after")
        if isinstance(ra, (int, float)) and math.isfinite(ra) and ra >= 0:
            delay = max(min(float(ra), _MAX_RETRY_AFTER_SECONDS), default_backoff)
    return max(0.0, min(delay, remaining, _MAX_RETRY_AFTER_SECONDS))


def _client_max_retries(client: Any) -> int:
    wrapper = getattr(client, "_client_wrapper", None)
    getter = getattr(wrapper, "get_max_retries", None)
    if callable(getter):
        val = getter()
        if isinstance(val, int) and val >= 0:
            return val
    return _POST_CREATE_DEFAULT_MAX_RETRIES


def _client_timeout_seconds(client: Any) -> float | None:
    wrapper = getattr(client, "_client_wrapper", None)
    getter = getattr(wrapper, "get_timeout", None)
    if callable(getter):
        val = getter()
        if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
            return float(val)
    return None


async def _create_sandbox_once(
    client: Any,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    max_retries: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create", None)
    if callable(fn):
        kwargs: dict[str, Any] = dict(payload)
        kwargs["request_options"] = {"additional_headers": {"Idempotency-Key": idempotency_key}}
        return _to_dict(await fn(**kwargs))
    headers = {"Idempotency-Key": idempotency_key}
    _, data = await _api_request(
        client,
        "POST",
        "sandboxes",
        json=payload,
        headers=headers,
        max_retries=max_retries,
        timeout=timeout,
    )
    return _to_dict(data)


async def _create_sandbox_request(
    client: Any,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    in_progress_timeout: float | None = None,
    attempt_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    effective_key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
    effective_in_progress_timeout = (
        _IN_PROGRESS_RETRY_WINDOW_SECONDS if in_progress_timeout is None else in_progress_timeout
    )
    max_transient_retries = _client_max_retries(client)
    state = attempt_state if attempt_state is not None else {}
    state.setdefault("ever_uncertain", False)
    state.setdefault("in_flight", False)

    in_progress_deadline: float | None = None
    in_progress_backoff = 0.25
    transient_attempts = 0
    transient_backoff = 0.25

    while True:
        state["in_flight"] = True
        try:
            data = await _create_sandbox_once(
                client,
                payload,
                idempotency_key=effective_key,
                max_retries=0,
            )
            state["in_flight"] = False
            return data
        except SandboxStreamError as exc:
            state["in_flight"] = False
            if _is_uncertain_post_error(exc):
                state["ever_uncertain"] = True

            if _is_in_progress_conflict(exc):
                now = time.monotonic()
                if in_progress_deadline is None:
                    # Start the in-progress budget on the first 409 in-progress, not before POST #1.
                    in_progress_deadline = now + effective_in_progress_timeout
                    state["in_progress_deadline"] = in_progress_deadline
                remaining = in_progress_deadline - now
                if remaining <= 0:
                    exc.details["idempotency_key"] = effective_key
                    # Only this raise means the in-progress window itself ran out; a later,
                    # unrelated failure past the deadline still gets its own recovery.
                    state["in_progress_exhausted"] = True
                    raise
                sleep_for = _retry_delay(exc, in_progress_backoff, remaining)
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
                in_progress_backoff = min(in_progress_backoff * 2.0, 2.0)
                continue

            if _is_retryable_create_error(exc):
                if in_progress_deadline is not None:
                    remaining = in_progress_deadline - time.monotonic()
                    if remaining > 0:
                        sleep_for = _retry_delay(exc, in_progress_backoff, remaining)
                        if sleep_for > 0:
                            await asyncio.sleep(sleep_for)
                        in_progress_backoff = min(in_progress_backoff * 2.0, 2.0)
                        continue
                if transient_attempts < max_transient_retries:
                    transient_attempts += 1
                    sleep_for = _retry_delay(exc, transient_backoff, _MAX_RETRY_AFTER_SECONDS)
                    if sleep_for > 0:
                        await asyncio.sleep(sleep_for)
                    transient_backoff = min(transient_backoff * 2.0, 2.0)
                    continue

            exc.details["idempotency_key"] = effective_key
            raise
        except BaseException as exc:
            was_in_flight = bool(state.get("in_flight"))
            state["in_flight"] = False
            if was_in_flight and _is_uncertain_post_error(exc):
                state["ever_uncertain"] = True
            raise


def _describe_create_payload(payload: Mapping[str, Any]) -> str:
    """Return ``", name=..., labels=..."`` for recovery logs, so a caller can find the sandbox."""
    parts: list[str] = []
    name = payload.get("name")
    if isinstance(name, str) and name:
        parts.append(f"name={name}")
    labels = payload.get("labels")
    if isinstance(labels, Mapping) and labels:
        parts.append("labels=" + ",".join(f"{k}={v}" for k, v in sorted(labels.items())))
    return "".join(f", {part}" for part in parts)


async def _recover_and_stop_post_leak(
    client: Any,
    payload: dict[str, Any],
    idempotency_key: str,
    *,
    stop_recovered: bool = True,
    budget_seconds: float | None = None,
) -> tuple[str | None, BaseException | None]:
    """Replay ``POST /sandboxes`` under ``idempotency_key`` across the server create window.

    Stops the recovered sandbox only when ``stop_recovered=True`` (SDK-generated key,
    not ``create_if_not_exists``). When ``stop_recovered=False``, returns
    ``(leaked_id, None)`` without calling ``/stop`` so the caller can decide.
    """
    budget = _POST_RECOVERY_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    described = _describe_create_payload(payload)
    deadline = time.monotonic() + budget
    backoff = 0.15
    last_err: BaseException | None = None

    while True:
        remaining = deadline - time.monotonic()
        req_timeout = min(30.0, max(1.0, remaining)) if remaining > 0 else 1.0
        try:
            data = await _create_sandbox_once(
                client,
                payload,
                idempotency_key=idempotency_key,
                max_retries=0,
                timeout=req_timeout,
            )
        except asyncio.CancelledError:
            _logger.warning(
                "sandbox create recovery cancelled before confirming stop (idempotency_key=%s%s)",
                idempotency_key,
                described,
            )
            raise
        except SandboxStreamError as exc:
            last_err = exc
            if _is_permanent_create_4xx(exc):
                _logger.warning(
                    "sandbox create recovery aborted on non-retryable error without confirming stop "
                    "(idempotency_key=%s%s): %s",
                    idempotency_key,
                    described,
                    exc,
                )
                return None, exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _logger.warning(
                    "sandbox create recovery exhausted %.1fs budget without confirming stop (idempotency_key=%s%s): %s",
                    budget,
                    idempotency_key,
                    described,
                    last_err,
                )
                return None, last_err
            sleep_for = _retry_delay(exc, backoff, remaining)
            if sleep_for > 0:
                try:
                    await asyncio.sleep(sleep_for)
                except asyncio.CancelledError:
                    _logger.warning(
                        "sandbox create recovery cancelled while waiting to retry (idempotency_key=%s%s)",
                        idempotency_key,
                        described,
                    )
                    raise
            backoff = min(backoff * 2.0, 2.0)
            continue
        except BaseException as exc:
            _logger.warning(
                "sandbox create recovery failed without confirming stop (idempotency_key=%s%s): %s",
                idempotency_key,
                described,
                exc,
            )
            return None, exc

        leaked_id = data.get("id")
        if isinstance(leaked_id, str) and leaked_id:
            cur = asyncio.current_task()
            if cur is not None:
                setattr(cur, "_hedra_recovery_sandbox_id", leaked_id)
            if not stop_recovered:
                _logger.warning(
                    "sandbox create recovery found sandbox %s (idempotency_key=%s%s); automatic stop skipped",
                    leaked_id,
                    idempotency_key,
                    described,
                )
                return leaked_id, None
            try:
                await _stop_sandbox_request(client, leaked_id)
            except asyncio.CancelledError:
                _logger.warning(
                    "sandbox create recovery cancelled while stopping sandbox %s (idempotency_key=%s%s)",
                    leaked_id,
                    idempotency_key,
                    described,
                )
                raise
            except SandboxStreamError as stop_exc:
                if stop_exc.code == "not_found" or (
                    stop_exc.details.get("http_status") == 404 and stop_exc.code != "unimplemented"
                ):
                    return leaked_id, None
                _logger.warning(
                    "sandbox create recovery failed to stop sandbox %s (idempotency_key=%s%s): %s",
                    leaked_id,
                    idempotency_key,
                    described,
                    stop_exc,
                )
                return leaked_id, stop_exc
            except BaseException as stop_exc:
                _logger.warning(
                    "sandbox create recovery failed to stop sandbox %s (idempotency_key=%s%s): %s",
                    leaked_id,
                    idempotency_key,
                    described,
                    stop_exc,
                )
                return leaked_id, stop_exc
            return leaked_id, None
        _logger.warning(
            "sandbox create recovery received response without sandbox id (idempotency_key=%s%s)",
            idempotency_key,
            described,
        )
        return None, None


def _normalize_volumes(
    volumes: Mapping[str, str | Volume] | Sequence[Mapping[str, str]],
) -> list[dict[str, str]]:
    """Normalize Modal-style ``{mount_path: name | Volume}`` or ``[{"name": ..., "path": ...}]``."""
    if isinstance(volumes, (str, bytes)):
        raise ValueError("volumes must be a {mount_path: volume_name | Volume} mapping or a list of {name, path} dicts")

    raw_pairs: list[tuple[str, str]] = []
    if isinstance(volumes, Mapping):
        for mount_path, vol_spec in volumes.items():
            vol_name = vol_spec.name if isinstance(vol_spec, Volume) else vol_spec
            if not isinstance(mount_path, str) or not isinstance(vol_name, str):
                raise ValueError("volumes mapping keys (mount paths) and values (volume names or Volume) must be valid")
            raw_pairs.append((vol_name, mount_path))
    else:
        for entry in volumes:
            if not isinstance(entry, Mapping):
                raise ValueError("each volumes entry must be a mapping with 'name' and 'path'")
            extra_keys = set(entry.keys()) - {"name", "path"}
            if extra_keys:
                raise ValueError(f"unexpected keys in volume entry: {sorted(extra_keys)}")
            if "name" not in entry or "path" not in entry:
                raise ValueError("each volumes entry must contain both 'name' and 'path'")
            raw_name = entry["name"]
            vol_name = raw_name.name if isinstance(raw_name, Volume) else raw_name
            mount_path = entry["path"]
            if not isinstance(vol_name, str) or not isinstance(mount_path, str):
                raise ValueError("volume 'name' and 'path' must be strings")
            raw_pairs.append((vol_name, mount_path))

    normalized: list[dict[str, str]] = []
    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    for vol_name, mount_path in raw_pairs:
        clean_name = vol_name.strip()
        if not clean_name:
            raise ValueError("volume name must be a non-empty string")
        if not mount_path or "\x00" in mount_path or not mount_path.startswith("/"):
            raise ValueError(f"volume mount path must be an absolute POSIX path starting with '/': {mount_path!r}")
        if ".." in mount_path.split("/"):
            raise ValueError(f"volume mount path must not contain '..': {mount_path!r}")
        clean_path = posixpath.normpath(mount_path)
        if clean_path.startswith("//"):
            clean_path = "/" + clean_path.lstrip("/")
        if clean_name in seen_names:
            raise ValueError(f"duplicate volume name {clean_name!r}")
        if clean_path in seen_paths:
            raise ValueError(f"duplicate volume mount path {clean_path!r}")
        seen_names.add(clean_name)
        seen_paths.add(clean_path)
        normalized.append({"name": clean_name, "path": clean_path})

    return normalized


async def _get_sandbox_request(
    client: Any,
    sandbox_id: str,
    *,
    wait_seconds: float | None = None,
) -> dict[str, Any]:
    client_timeout = _client_timeout_seconds(client)
    req_timeout: float | None = None
    if wait_seconds is not None:
        min_timeout = wait_seconds + 10.0
        req_timeout = max(client_timeout, min_timeout) if client_timeout is not None else min_timeout

    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "get", None)
    if callable(fn):
        if wait_seconds is not None:
            try:
                return _to_dict(
                    await fn(
                        sandbox_id,
                        wait_seconds=round(wait_seconds, 3),
                        request_options={"timeout": req_timeout},
                    )
                )
            except TypeError:
                try:
                    return _to_dict(await fn(sandbox_id, wait_seconds=round(wait_seconds, 3)))
                except TypeError:
                    return _to_dict(await fn(sandbox_id))
        return _to_dict(await fn(sandbox_id))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    params = {"wait_seconds": round(wait_seconds, 3)} if wait_seconds is not None else None
    _, data = await _api_request(
        client,
        "GET",
        f"sandboxes/{quoted}",
        params=params,
        timeout=req_timeout,
    )
    return _to_dict(data)


def _matches_labels(item: Mapping[str, Any], labels: Mapping[str, str] | None) -> bool:
    if not labels:
        return True
    item_labels = item.get("labels")
    if not isinstance(item_labels, Mapping):
        return False
    return all(item_labels.get(k) == v for k, v in labels.items())


async def _list_sandboxes_request(
    client: Any,
    *,
    labels: Mapping[str, str] | None = None,
    name: str | None = None,
    include_all: bool = False,
    members: bool = False,
) -> list[dict[str, Any]]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "list", None)
    label_params = [f"{k}={v}" for k, v in labels.items()] if labels else None

    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    while True:
        if callable(fn):
            kwargs: dict[str, Any] = {"members": members}
            if cursor is not None:
                kwargs["cursor"] = cursor
            if label_params is not None:
                kwargs["label"] = label_params
            if name is not None:
                kwargs["name"] = name
            if include_all:
                kwargs["all"] = True
            resp = await fn(**kwargs)
            if hasattr(resp, "__aiter__"):
                async for item in resp:
                    d = _to_dict(item)
                    if _matches_labels(d, labels):
                        results.append(d)
                return results
            if isinstance(resp, list):
                for item in resp:
                    d = _to_dict(item)
                    if _matches_labels(d, labels):
                        results.append(d)
                return results
            dumped = _to_dict(resp)
        else:
            params: dict[str, Any] = {"members": members}
            if cursor is not None:
                params["cursor"] = cursor
            if label_params is not None:
                params["label"] = label_params
            if name is not None:
                params["name"] = name
            if include_all:
                params["all"] = True
            _, data = await _api_request(client, "GET", "sandboxes", params=params)
            if isinstance(data, list):
                for item in data:
                    d = _to_dict(item)
                    if _matches_labels(d, labels):
                        results.append(d)
                return results
            dumped = _to_dict(data)

        items = (_to_dict(item) for item in dumped.get("data", []))
        results.extend(item for item in items if _matches_labels(item, labels))

        next_cursor = dumped.get("next_cursor")
        if not next_cursor or not isinstance(next_cursor, str):
            return results
        if next_cursor in seen_cursors:
            return results
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def _update_sandbox_request(
    client: Any,
    sandbox_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "update", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **patch))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "PATCH",
        f"sandboxes/{quoted}",
        json=patch,
    )
    return _to_dict(data)


async def _update_egress_request(
    client: Any,
    sandbox_id: str,
    egress_payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "update_egress", None) or getattr(sandboxes, "set_egress", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, egress=egress_payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "PATCH",
        f"sandboxes/{quoted}/egress",
        json={"egress": egress_payload},
    )
    return _to_dict(data)


def _collect_tunnel_specs(
    *,
    encrypted_ports: Sequence[int] | None,
    h2_ports: Sequence[int] | None,
    unencrypted_ports: Sequence[int] | None,
    inbound_cidr_allowlist: Sequence[str] | None,
) -> list[tuple[int, str]]:
    specs: list[tuple[int, str]] = []
    seen_ports: set[int] = set()
    for protocol, port_list in (
        ("encrypted", encrypted_ports),
        ("h2", h2_ports),
        ("unencrypted", unencrypted_ports),
    ):
        if port_list is None:
            continue
        for port in port_list:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError(f"{protocol} port must be an integer between 1 and 65535, got {port!r}")
            if port in seen_ports:
                raise ValueError(f"duplicate tunnel port {port}")
            seen_ports.add(port)
            specs.append((port, protocol))
    if inbound_cidr_allowlist is not None and not specs:
        raise ValueError(
            "inbound_cidr_allowlist requires at least one of encrypted_ports, h2_ports, or unencrypted_ports"
        )
    return specs


async def _list_tunnels_request(
    client: Any,
    sandbox_id: str,
    *,
    replica: int = 0,
    timeout: float | None = None,
) -> dict[int, SandboxTunnel]:
    client_timeout = _client_timeout_seconds(client)
    req_timeout: float | None = None
    if timeout is not None:
        min_timeout = timeout + 10.0
        req_timeout = max(client_timeout, min_timeout) if client_timeout is not None else min_timeout

    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "list_tunnels", None) or getattr(sandboxes, "tunnels", None)
    params: dict[str, Any] = {}
    if replica != 0:
        params["replica"] = replica
    if timeout is not None:
        params["timeout"] = timeout
    if callable(fn):
        if req_timeout is not None:
            try:
                raw = await fn(sandbox_id, **params, request_options={"timeout": req_timeout})
            except TypeError:
                raw = await (fn(sandbox_id, **params) if params else fn(sandbox_id))
        else:
            raw = await (fn(sandbox_id, **params) if params else fn(sandbox_id))
    else:
        quoted = urllib.parse.quote(sandbox_id, safe="")
        _, raw = await _api_request(
            client,
            "GET",
            f"sandboxes/{quoted}/tunnels",
            params=params or None,
            timeout=req_timeout,
        )

    result: dict[int, SandboxTunnel] = {}
    if isinstance(raw, list):
        for item in raw:
            t = _tunnel_from_dict(_to_dict(item))
            result[t.port] = t
        return result

    dumped = _to_dict(raw)
    if "data" in dumped and isinstance(dumped["data"], list):
        for item in dumped["data"]:
            t = _tunnel_from_dict(_to_dict(item))
            result[t.port] = t
        return result

    # Accept `{port: {...}}` map form as well
    for key, val in dumped.items():
        if isinstance(val, Mapping):
            try:
                default_port = int(key)
            except (TypeError, ValueError):
                default_port = None
            t = _tunnel_from_dict(val, default_port=default_port)
            result[t.port] = t
    return result


async def _create_tunnel_request(
    client: Any,
    sandbox_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_tunnel", None) or getattr(sandboxes, "open_tunnel", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/tunnels",
        json=payload,
    )
    return _to_dict(data)


async def _delete_tunnel_request(
    client: Any,
    sandbox_id: str,
    port: int,
    *,
    replica: int = 0,
) -> None:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "delete_tunnel", None) or getattr(sandboxes, "close_tunnel", None)
    if callable(fn):
        if replica != 0:
            await fn(sandbox_id, port, replica=replica)
        else:
            await fn(sandbox_id, port)
        return
    quoted = urllib.parse.quote(sandbox_id, safe="")
    params = {"replica": replica} if replica != 0 else None
    await _api_request(client, "DELETE", f"sandboxes/{quoted}/tunnels/{port}", params=params)


async def _create_connect_token_request(
    client: Any,
    sandbox_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_connect_token", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/tunnels/connect-token",
        json=payload,
    )
    return _to_dict(data)


async def _create_snapshot_request(
    client: Any,
    sandbox_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_snapshot", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/snapshots",
        json=payload,
    )
    return _to_dict(data)


async def _get_snapshot_request(client: Any, snapshot_id: str) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "get_snapshot", None)
    if callable(fn):
        return _to_dict(await fn(snapshot_id))
    quoted = urllib.parse.quote(snapshot_id, safe="")
    _, data = await _api_request(client, "GET", f"sandboxes/snapshots/{quoted}")
    return _to_dict(data)


async def _list_snapshots_request(client: Any) -> list[dict[str, Any]]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "list_snapshots", None)
    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    while True:
        try:
            if callable(fn):
                resp = await (fn(cursor=cursor) if cursor is not None else fn())
                if hasattr(resp, "__aiter__"):
                    async for item in resp:
                        results.append(_to_dict(item))
                    return results
                if isinstance(resp, list):
                    results.extend(_to_dict(item) for item in resp)
                    return results
                dumped = _to_dict(resp)
            else:
                params = {"cursor": cursor} if cursor is not None else None
                _, data = await _api_request(client, "GET", "sandboxes/snapshots", params=params)
                if isinstance(data, list):
                    results.extend(_to_dict(item) for item in data)
                    return results
                dumped = _to_dict(data)
        except SandboxStreamError as exc:
            status = exc.details.get("http_status")
            if status in (404, 405, 501) or exc.code == "unimplemented":
                raise SandboxStreamError(
                    "unimplemented",
                    exc.message or "sandbox snapshots API is not available on this server",
                    exc.details,
                ) from None
            raise

        items = dumped.get("data")
        if not isinstance(items, list):
            items = dumped.get("snapshots")
        if not isinstance(items, list):
            raise SandboxStreamError(
                "unimplemented",
                "sandbox snapshots API is not available on this server",
            )
        results.extend(_to_dict(item) for item in items)

        next_cursor = dumped.get("next_cursor")
        if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
            return results
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def _delete_snapshot_request(client: Any, snapshot_id: str) -> None:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "delete_snapshot", None)
    if callable(fn):
        await fn(snapshot_id)
        return
    quoted = urllib.parse.quote(snapshot_id, safe="")
    await _api_request(client, "DELETE", f"sandboxes/snapshots/{quoted}")


async def _finalize_created_sandbox(
    sandbox: AsyncSandbox,
    resolved_client: Any,
    *,
    wait: bool,
    ready_timeout: float,
    poll_interval: float,
    probe_exec: bool,
    tunnel_specs: Sequence[tuple[int, str]],
    inbound_cidr_allowlist: Sequence[str] | None,
    should_stop: bool,
    effective_idempotency_key: str,
    name: str | None,
    payload: Mapping[str, Any],
) -> None:
    create_meta = getattr(asyncio.current_task(), "_hedra_create_meta", None)
    if isinstance(create_meta, dict):
        create_meta["sandbox_id"] = sandbox.id

    if not (wait or tunnel_specs):
        return

    try:
        if wait:
            await sandbox.wait_until_active(
                timeout=ready_timeout,
                poll_interval=poll_interval,
                probe_exec=probe_exec,
            )
        for tunnel_port, tunnel_protocol in tunnel_specs:
            await sandbox.open_tunnel(
                tunnel_port,
                protocol=tunnel_protocol,
                inbound_cidr_allowlist=inbound_cidr_allowlist,
            )
    except BaseException as exc:
        if not should_stop:
            effective_name = name or sandbox.name
            log_payload = dict(payload)
            if effective_name and not log_payload.get("name"):
                log_payload["name"] = effective_name
            _logger.warning(
                "sandbox create failed during readiness/tunnel setup for sandbox %s "
                "(idempotency_key=%s%s); automatic stop skipped",
                sandbox.id,
                effective_idempotency_key,
                _describe_create_payload(log_payload),
            )
            if isinstance(create_meta, dict):
                create_meta["sandbox_id"] = sandbox.id
            if isinstance(exc, SandboxStreamError):
                exc.details["idempotency_key"] = effective_idempotency_key
                exc.details["sandbox_id"] = sandbox.id
                if effective_name:
                    exc.details.setdefault("sandbox_name", effective_name)
            else:
                with contextlib.suppress(Exception):
                    setattr(exc, "idempotency_key", effective_idempotency_key)
                    setattr(exc, "sandbox_id", sandbox.id)
                    if effective_name:
                        setattr(exc, "sandbox_name", effective_name)
                note_parts = [f"idempotency_key={effective_idempotency_key}", f"sandbox_id={sandbox.id}"]
                if effective_name:
                    note_parts.append(f"sandbox_name={effective_name}")
                _add_note(exc, " ".join(note_parts))
            raise
        wait_cleanup_err: BaseException | None = None
        term_task: asyncio.Task[None] = asyncio.create_task(sandbox.terminate())
        _track_recovery_task(
            resolved_client,
            term_task,
            idempotency_key=effective_idempotency_key,
            sandbox_id=sandbox.id,
        )
        try:
            await asyncio.shield(term_task)
        except BaseException as term_exc:
            wait_cleanup_err = term_exc
        if isinstance(create_meta, dict) and wait_cleanup_err is not None:
            create_meta["cleanup_error"] = wait_cleanup_err
        if wait_cleanup_err is not None:
            if isinstance(exc, SandboxStreamError):
                exc.details["sandbox_id"] = sandbox.id
                exc.details["cleanup_error"] = str(wait_cleanup_err)
            else:
                with contextlib.suppress(Exception):
                    setattr(exc, "sandbox_id", sandbox.id)
                    setattr(exc, "cleanup_error", wait_cleanup_err)
                _add_note(exc, f"sandbox_id={sandbox.id} cleanup_error={wait_cleanup_err}")
        raise


def _is_safe_transfer_url(url: Any) -> bool:
    """Return True if ``url`` is a non-empty http(s) URL safe for curl config and HTTP requests."""
    if not isinstance(url, str) or not url:
        return False
    if url != url.strip() or not url.startswith(("http://", "https://")):
        return False
    if any(ch in ('"', "\\") or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


_BLOB_PULL_SCRIPT = (
    'if [ -d "$1" ]; then target_dir="$1"; mode=dir\n'
    'elif [ "${1%/}" != "$1" ]; then echo "__hedra_cp_mode:new"; exit 2\n'
    'else target_dir="$2"; mode=new; fi\n'
    'cd -- "$target_dir" || exit $?\n'
    'echo "__hedra_cp_mode:$mode"\n'
    'errf=$(mktemp "${TMPDIR:-/tmp}/.hedra-xfer-err.XXXXXX") || exit 1\n'
    "tmp=\n"
    'cleanup() { rm -f "$errf"; if [ -n "$tmp" ]; then rm -rf "$tmp" 2>/dev/null || { chmod -R u+rwx "$tmp" 2>/dev/null; rm -rf "$tmp"; }; fi; }\n'
    "trap cleanup EXIT\n"
    "trap 'cleanup; trap - HUP EXIT; kill -HUP $$' HUP\n"
    "trap 'cleanup; trap - INT EXIT; kill -INT $$' INT\n"
    "trap 'cleanup; trap - TERM EXIT; kill -TERM $$' TERM\n"
    "fetch_blob() {\n"
    '  case "$_HEDRA_TRANSFER_URL" in http://*|https://*) ;; *) return 2 ;; esac\n'
    "  case \"$_HEDRA_TRANSFER_URL\" in *'\"'*|*'\\'*|*'\n'*|*'\r'*|*' '|*'\t') return 2 ;; esac\n"
    "  if command -v python3 >/dev/null 2>&1; then\n"
    "    python3 -c 'import json, os, shutil, sys, urllib.parse, urllib.request\n"
    'url = os.environ["_HEDRA_TRANSFER_URL"]\n'
    "p = urllib.parse.urlsplit(url)\n"
    'if url != url.strip() or not url.startswith(("http://", "https://")) or p.scheme not in ("http", "https") or not p.netloc or any(c in ("\\"", "\\\\") or ord(c) <= 31 or ord(c) == 127 for c in url):\n'
    "    raise SystemExit(2)\n"
    'hdrs = json.loads(os.environ.get("_HEDRA_TRANSFER_HEADERS") or "{}")\n'
    'req = urllib.request.Request(url, headers=hdrs, method="GET")\n'
    "with urllib.request.urlopen(req, timeout=30) as resp:\n"
    "    shutil.copyfileobj(resp, sys.stdout.buffer, 65536)'\n"
    '  elif command -v curl >/dev/null 2>&1 && [ -z "${_HEDRA_TRANSFER_HEADERS:-}" ]; then\n'
    '    printf \'url = "%s"\\n\' "$_HEDRA_TRANSFER_URL" | curl -fsSL --proto =http,https --proto-redir =http,https --connect-timeout 15 --speed-time 30 --speed-limit 1 -K -\n'
    "  else\n"
    "    return 127\n"
    "  fi\n"
    "}\n"
    'if [ "$mode" = "dir" ]; then\n'
    '  (fetch_blob || echo $? > "$errf") | tar -xzf -\n'
    "  tar_rc=$?\n"
    '  if [ -s "$errf" ]; then exit "$(cat "$errf")"; fi\n'
    '  exit "$tar_rc"\n'
    "else\n"
    "  tar_x_opts=\n"
    '  if tar --no-overwrite-dir --version >/dev/null 2>&1; then tar_x_opts="--no-overwrite-dir -p"; fi\n'
    "  stat_mode() {\n"
    '    [ -e "$1" ] || return 1\n'
    '    stat -L -c %a -- "$1" 2>/dev/null && return 0\n'
    '    m=$(stat -L -f %Mp%03Lp -- "$1" 2>/dev/null) || return 1\n'
    '    case "$m" in 0???) m=${m#0} ;; esac\n'
    "    printf '%s\\n' \"$m\"\n"
    "  }\n"
    "  stat_owner() {\n"
    '    [ -e "$1" ] || return 1\n'
    "    o=$(stat -L -c '%u:%g' -- \"$1\" 2>/dev/null) || o=$(stat -L -f '%u:%g' -- \"$1\" 2>/dev/null) || return 1\n"
    '    case "$o" in\n'
    "      ''|*[!0-9:]*|*:*:*) return 1 ;;\n"
    "      [0-9]*:[0-9]*) printf '%s\\n' \"$o\" ;;\n"
    "      *) return 1 ;;\n"
    "    esac\n"
    "  }\n"
    '  tmp=$(mktemp -d "$target_dir/.hedra-cp.XXXXXX") || exit 1\n'
    '  if [ "$3" = "." ]; then\n'
    '    staged="$tmp/out"\n'
    '    mkdir -- "$staged" || exit 1\n'
    '    (fetch_blob || echo $? > "$errf") | tar -xzf - -C "$staged"\n'
    "  else\n"
    '    staged="$tmp/$3"\n'
    '    (fetch_blob || echo $? > "$errf") | tar -xzf - -C "$tmp"\n'
    "  fi\n"
    "  tar_rc=$?\n"
    '  if [ -s "$errf" ]; then exit "$(cat "$errf")"; fi\n'
    '  if [ "$tar_rc" -ne 0 ]; then exit "$tar_rc"; fi\n'
    "  fresh=\n"
    '  if [ ! -d "$1" ]; then\n'
    '    if [ -L "$1" ] || [ -e "$1" ]; then rm -f -- "$1" 2>/dev/null; fi\n'
    '    mv -T -- "$staged" "$1" 2>/dev/null && exit 0\n'
    '    if [ -d "$staged" ]; then\n'
    '      smode=$(stat_mode "$staged")\n'
    '      if [ -n "$smode" ]; then\n'
    '        if mkdir -m "$smode" -- "$1" 2>/dev/null; then fresh=1\n'
    '        elif [ ! -d "$1" ]; then mkdir -p -m "$smode" -- "$1" || exit $?; fi\n'
    "      else\n"
    '        if mkdir -- "$1" 2>/dev/null; then fresh=1\n'
    '        elif [ ! -d "$1" ]; then mkdir -p -- "$1" || exit $?; fi\n'
    "      fi\n"
    '    elif [ ! -d "$1" ]; then mv -- "$staged" "$1"; exit $?; fi\n'
    "  fi\n"
    '  if [ -d "$staged" ]; then\n'
    '    if [ -n "$tar_x_opts" ]; then\n'
    '      (tar -cf - -C "$staged" -- . || echo $? > "$errf") | tar $tar_x_opts -xf - -C "$1"\n'
    "    else\n"
    '      if [ -z "$fresh" ]; then\n'
    '        owner=$(stat_owner "$1")\n'
    '        perm=$(stat_mode "$1")\n'
    '        if [ -n "$owner" ]; then chown -- "$owner" "$staged" 2>/dev/null; fi\n'
    '        if [ -n "$perm" ]; then chmod -- "$perm" "$staged" 2>/dev/null; fi\n'
    "      fi\n"
    '      (tar -cf - -C "$staged" . || echo $? > "$errf") | tar -xf - -C "$1"\n'
    "    fi\n"
    "  else\n"
    '    (tar -cf - -C "$tmp" -- "$3" || echo $? > "$errf") | tar $tar_x_opts -xf - -C "$1"\n'
    "  fi\n"
    "  merge_rc=$?\n"
    '  if [ -s "$errf" ]; then exit "$(cat "$errf")"; fi\n'
    '  exit "$merge_rc"\n'
    "fi"
)

_BLOB_PUSH_SCRIPT = (
    'case "$_HEDRA_TRANSFER_URL" in http://*|https://*) ;; *) exit 2 ;; esac\n'
    "case \"$_HEDRA_TRANSFER_URL\" in *'\"'*|*'\\'*|*'\n'*|*'\r'*|*' '|*'\t') exit 2 ;; esac\n"
    'tmp=$(mktemp "${TMPDIR:-/tmp}/.hedra-xfer.XXXXXX") || exit 1\n'
    'cleanup() { rm -f "$tmp"; }\n'
    "trap cleanup EXIT\n"
    "trap 'cleanup; trap - HUP EXIT; kill -HUP $$' HUP\n"
    "trap 'cleanup; trap - INT EXIT; kill -INT $$' INT\n"
    "trap 'cleanup; trap - TERM EXIT; kill -TERM $$' TERM\n"
    "h=\n"
    'if [ -L "$1/$2" ]; then if [ -d "$1/$2" ]; then set -- "$1" "$2/."; else h=-h; fi; fi\n'
    'tar -czf "$tmp" $h -C "$1" -- "$2" || exit $?\n'
    'export _HEDRA_TRANSFER_TMP="$tmp"\n'
    "if command -v python3 >/dev/null 2>&1; then\n"
    "  python3 -c 'import json, os, urllib.parse, urllib.request\n"
    'url = os.environ["_HEDRA_TRANSFER_URL"]\n'
    "p = urllib.parse.urlsplit(url)\n"
    'if url != url.strip() or not url.startswith(("http://", "https://")) or p.scheme not in ("http", "https") or not p.netloc or any(c in ("\\"", "\\\\") or ord(c) <= 31 or ord(c) == 127 for c in url):\n'
    "    raise SystemExit(2)\n"
    'hdrs = json.loads(os.environ.get("_HEDRA_TRANSFER_HEADERS") or "{}")\n'
    'path = os.environ["_HEDRA_TRANSFER_TMP"]\n'
    'hdrs.setdefault("Content-Length", str(os.path.getsize(path)))\n'
    'with open(path, "rb") as f:\n'
    '    req = urllib.request.Request(url, data=f, headers=hdrs, method="PUT")\n'
    "    with urllib.request.urlopen(req, timeout=300) as resp:\n"
    "        if resp.status >= 400:\n"
    "            raise SystemExit(resp.status)'\n"
    'elif command -v curl >/dev/null 2>&1 && [ -z "${_HEDRA_TRANSFER_HEADERS:-}" ]; then\n'
    '  printf \'url = "%s"\\n\' "$_HEDRA_TRANSFER_URL" | curl -fsSL --proto =http,https --proto-redir =http,https --connect-timeout 15 --speed-time 300 --speed-limit 1 -X PUT -T "$tmp" -K -\n'
    "else\n"
    "  exit 127\n"
    "fi"
)


def _local_path_size(src: str, stop_at: int) -> int:
    st = os.stat(src)
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    total = 0
    for dirpath, _dirnames, filenames in os.walk(src):
        for fname in filenames:
            try:
                fst = os.lstat(os.path.join(dirpath, fname))
            except OSError:
                continue
            if stat.S_ISREG(fst.st_mode):
                total += fst.st_size
                if stop_at > 0 and total >= stop_at:
                    return total
    return total


def _deterministic_cp_tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if not (info.isfile() or info.isdir() or info.issym() or info.islnk()):
        return None
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = 0
    return info


def _add_sorted_to_tar(
    archive: tarfile.TarFile,
    path: str,
    arcname: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _TransferCancelled()
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        if arcname != ".":
            archive.add(path, arcname=arcname, recursive=False, filter=_deterministic_cp_tar_filter)
        for entry in sorted(os.listdir(path)):
            if cancel_event is not None and cancel_event.is_set():
                raise _TransferCancelled()
            child_path = os.path.join(path, entry)
            child_arc = entry if arcname == "." else posixpath.join(arcname, entry)
            _add_sorted_to_tar(archive, child_path, child_arc, cancel_event=cancel_event)
    else:
        archive.add(path, arcname=arcname, recursive=False, filter=_deterministic_cp_tar_filter)


class _TransferSizeExceeded(Exception):
    pass


class _TransferCancelled(Exception):
    pass


class _CappedHashFile:
    """File-like sink that hashes bytes into a TemporaryFile and aborts once ``limit`` is exceeded."""

    def __init__(
        self,
        tmp: IO[bytes],
        limit: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._tmp = tmp
        self._limit = limit
        self._cancel_event = cancel_event
        self._hasher = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise _TransferCancelled()
        mv = memoryview(data)
        n = mv.nbytes
        if self.size + n > self._limit:
            raise _TransferSizeExceeded()
        self._tmp.write(mv)
        self._hasher.update(mv)
        self.size += n
        return n

    def flush(self) -> None:
        self._tmp.flush()

    @property
    def sha256_hex(self) -> str:
        return self._hasher.hexdigest()


def _close_abandoned_pack(task: asyncio.Future[Any]) -> None:
    """Close the temp file of a pack whose caller was cancelled before it could use it."""
    if task.cancelled() or task.exception() is not None:
        return
    packed = task.result()
    if packed is not None:
        with contextlib.suppress(Exception):
            packed[0].close()


def _pack_deterministic_tar_gz_to_tempfile(
    src: str,
    arcname: str,
    max_bytes: int,
    cancel_event: threading.Event | None = None,
) -> tuple[IO[bytes], int, str] | None:
    tmp: IO[bytes] = tempfile.TemporaryFile(mode="w+b")
    sink = _CappedHashFile(tmp, max_bytes, cancel_event=cancel_event)
    try:
        with (
            gzip.GzipFile(fileobj=sink, mode="wb", compresslevel=1, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w", dereference=False) as archive,
        ):
            _add_sorted_to_tar(archive, src, arcname, cancel_event=cancel_event)
        sink.flush()
    except (_TransferSizeExceeded, _TransferCancelled):
        tmp.close()
        return None
    except BaseException:
        tmp.close()
        raise
    tmp.seek(0)
    return tmp, sink.size, sink.sha256_hex


def _pack_deterministic_tar_gz(src: str, arcname: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=1, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", dereference=False) as archive,
    ):
        _add_sorted_to_tar(archive, src, arcname)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _extract_str_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _is_transfer_unavailable(exc: SandboxStreamError) -> bool:
    http_status = exc.details.get("http_status")
    if http_status in (404, 405, 409, 501):
        return True
    return exc.code in ("not_found", "conflict", "unimplemented", "failed_precondition")


async def _create_transfer_request(
    client: Any,
    sandbox_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_transfer", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/transfers",
        json=payload,
    )
    return _to_dict(data)


async def _restart_sandbox_request(
    client: Any,
    sandbox_id: str,
    *,
    replica: int = 0,
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "restart", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, replica=replica))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/restart",
        params={"replica": replica},
    )
    return _to_dict(data)


async def _list_events_request(
    client: Any,
    sandbox_id: str,
    *,
    replica: int = 0,
) -> list[dict[str, Any]]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "list_events", None) or getattr(sandboxes, "events", None)
    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    quoted = urllib.parse.quote(sandbox_id, safe="")

    while True:
        if callable(fn):
            kwargs: dict[str, Any] = {"replica": replica}
            if cursor is not None:
                kwargs["cursor"] = cursor
            resp = await fn(sandbox_id, **kwargs)
            if isinstance(resp, list):
                results.extend(_to_dict(item) for item in resp)
                return results
            dumped = _to_dict(resp)
        else:
            params: dict[str, Any] = {"replica": replica}
            if cursor is not None:
                params["cursor"] = cursor
            _, data = await _api_request(
                client,
                "GET",
                f"sandboxes/{quoted}/events",
                params=params,
            )
            if isinstance(data, list):
                results.extend(_to_dict(item) for item in data)
                return results
            dumped = _to_dict(data)

        items = dumped.get("data", [])
        results.extend(_to_dict(item) for item in items)

        next_cursor = dumped.get("next_cursor")
        if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
            return results
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _is_endpoint_unavailable(exc: SandboxStreamError) -> bool:
    http_status = exc.details.get("http_status")
    return http_status in (404, 405, 501) or exc.code == "unimplemented"


async def _pause_sandbox_request(
    client: Any,
    sandbox_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "pause", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id, **payload))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/pause",
        json=payload,
    )
    return _to_dict(data)


async def _resume_sandbox_request(client: Any, sandbox_id: str) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "resume", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(
        client,
        "POST",
        f"sandboxes/{quoted}/resume",
    )
    return _to_dict(data)


async def _stop_sandbox_request(client: Any, sandbox_id: str) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "stop", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(client, "POST", f"sandboxes/{quoted}/stop")
    return _to_dict(data)


__all__ = [
    "AsyncSandbox",
    "SandboxConnectToken",
    "SandboxEvent",
    "SandboxSnapshot",
    "SandboxTunnel",
]
