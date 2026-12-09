"""Modal-style async ``AsyncSandbox`` handle built on ``AsyncHedra`` and ``AsyncSandboxStream``."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import urllib.parse
from collections.abc import AsyncIterable, Coroutine, Generator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from types import TracebackType
from typing import TYPE_CHECKING, Any

from ._http import _api_request, _to_dict
from .errors import (
    SandboxDisconnectedError,
    SandboxStreamError,
    SandboxUnreachableError,
)
from .filesystem import AsyncSandboxFilesystem, _AsyncFileOpenContext
from .image import Image
from .process import _AsyncProcessSpawnContext
from .stream import (
    AsyncPortForward,
    AsyncSandboxStream,
    AsyncTTYSession,
    ExecResult,
    OutputCallback,
)

if TYPE_CHECKING:
    from ..client import AsyncHedra

_List = list

_TERMINAL_SANDBOX_STATUSES = frozenset(
    {"ended", "failed", "stopping", "stopped", "terminated", "error", "deleted"}
)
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
        raise ValueError(
            "cannot combine egress with block_network, cidr_allowlist, or host_allowlist"
        )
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
    """Filesystem snapshot captured from a sandbox."""

    id: str
    status: str
    image: str | None = None
    size_bytes: int | None = None
    created_at: datetime | None = None
    completed_at: datetime | None = None
    failure: dict[str, Any] | None = None

    def to_image(self) -> Image:
        """Return an ``Image`` referencing this snapshot's built OCI image."""
        if not self.image:
            raise SandboxStreamError(
                "sandbox_not_ready",
                f"snapshot {self.id} has no image reference (status={self.status!r})",
                {"snapshot_id": self.id, "status": self.status},
            )
        return Image.from_registry(self.image)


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
        unencrypted_host=(
            str(raw["unencrypted_host"]) if raw.get("unencrypted_host") is not None else None
        ),
        unencrypted_port=int(unenc_port) if unenc_port is not None else None,
        inbound_cidr_allowlist=tuple(str(c) for c in cidrs_raw),
        created_at=_parse_optional_dt(raw.get("created_at")),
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
    failure = _to_dict(failure_raw) if failure_raw is not None else None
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
    ) -> None:
        self._client = client
        self._data: dict[str, Any] = dict(data)
        self._replica = replica
        self._stream: AsyncSandboxStream | None = None

    # ------------------------------------------------------------ constructors

    @classmethod
    def create(
        cls,
        client: AsyncHedra,
        *,
        image: str | Image,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str]] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = None,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        ports: Sequence[Mapping[str, Any]] | None = None,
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
        ``gpu`` may be a single shape (``"H100"`` / ``"h100:1"``) or an ordered
        fallback list (``["H100", "A100:2"]``, mapped to ``gpu`` + ``gpu_fallbacks``).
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
                labels=labels,
                timeout=timeout,
                idle_timeout=idle_timeout,
                egress=egress,
                block_network=block_network,
                cidr_allowlist=cidr_allowlist,
                host_allowlist=host_allowlist,
                spot=spot,
                ports=ports,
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
        client: AsyncHedra,
        *,
        image: str | Image,
        name: str | None = None,
        gpu: str | Sequence[str] | None = None,
        cpu: int | None = None,
        memory_gb: int | None = None,
        scratch_gb: int | None = None,
        shm_gb: int | None = None,
        command: Sequence[str] | None = None,
        idle: bool | None = None,
        env: Mapping[str, str | Mapping[str, str]] | None = None,
        labels: Mapping[str, str] | None = None,
        timeout: int | None = None,
        idle_timeout: int | None = None,
        egress: Mapping[str, Any] | None = None,
        block_network: bool = False,
        cidr_allowlist: Sequence[str] | None = None,
        host_allowlist: Sequence[str] | None = None,
        spot: bool = False,
        ports: Sequence[Mapping[str, Any]] | None = None,
        replicas: int = 1,
        replica: int = 0,
        wait: bool = True,
        ready_timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
        force_build: bool = False,
        idempotency_key: str | None = None,
    ) -> AsyncSandbox:
        if isinstance(image, Image):
            image_ref = await image.build(client, force=force_build, poll_interval=poll_interval)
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

        if env is not None:
            payload["env"] = {
                k: (dict(v) if isinstance(v, Mapping) else v) for k, v in env.items()
            }
        if labels is not None:
            payload["labels"] = dict(labels)

        if timeout is not None:
            payload["ttl_seconds"] = timeout
        if idle_timeout is not None:
            payload["stop_after_inactive_seconds"] = idle_timeout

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
        if ports is not None:
            payload["ports"] = [dict(p) for p in ports]
        if replicas != 1:
            payload["replicas"] = replicas

        created_data = await _create_sandbox_request(
            client, payload, idempotency_key=idempotency_key
        )
        sandbox = cls(client, created_data, replica=replica)

        if wait:
            try:
                await sandbox.wait_until_active(
                    timeout=ready_timeout,
                    poll_interval=poll_interval,
                    probe_exec=probe_exec,
                )
            except BaseException:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(sandbox.terminate())
                raise

        return sandbox

    @classmethod
    async def from_id(
        cls,
        client: AsyncHedra,
        sandbox_id: str,
        *,
        replica: int = 0,
    ) -> AsyncSandbox:
        """Fetch an existing sandbox by id or name and return an ``AsyncSandbox`` handle."""
        data = await _get_sandbox_request(client, sandbox_id)
        return cls(client, data, replica=replica)

    @classmethod
    async def list(
        cls,
        client: AsyncHedra,
        *,
        labels: Mapping[str, str] | None = None,
    ) -> list[AsyncSandbox]:
        """List sandboxes visible to the client's API key (optionally filtered by ``labels``)."""
        items = await _list_sandboxes_request(client, labels=labels)
        return [cls(client, item) for item in items]

    @classmethod
    async def list_snapshots(cls, client: AsyncHedra) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        items = await _list_snapshots_request(client)
        return [_snapshot_from_dict(item) for item in items]

    @classmethod
    async def delete_snapshot(cls, client: AsyncHedra, snapshot_id: str) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        try:
            await _delete_snapshot_request(client, snapshot_id)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or exc.details.get("http_status") == 404:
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
    def stream(self) -> AsyncSandboxStream:
        """Lazily bound ``AsyncSandboxStream`` for this sandbox and replica."""
        if self._stream is None:
            self._stream = self._client.sandbox_stream(self.id, replica=self._replica)
        return self._stream

    @property
    def fs(self) -> AsyncSandboxFilesystem:
        """Native gRPC ``Fs*`` filesystem client for this sandbox."""
        return self.stream.fs

    # ------------------------------------------------------------ lifecycle

    async def refresh(self) -> AsyncSandbox:
        """Reload the sandbox state from ``GET /sandboxes/{id}``."""
        self._data = await _get_sandbox_request(self._client, self.id)
        return self

    async def wait_until_active(
        self,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        probe_exec: bool = True,
    ) -> AsyncSandbox:
        """Poll ``GET /sandboxes/{id}`` until the target replica instance is ``running``,
        then optionally probe ``exec(["true"])`` so the broker stream is ready.
        """
        deadline = time.monotonic() + timeout
        refreshed_once = False

        while True:
            st = self.status
            if st in _TERMINAL_SANDBOX_STATUSES:
                reason = str(self._data.get("end_reason") or "sandbox_not_ready")
                end_msg = self._data.get("end_message")
                message = (
                    str(end_msg)
                    if end_msg
                    else f"sandbox {self.id} entered status {st!r} ({reason})"
                )
                raise SandboxStreamError(
                    reason,
                    message,
                    {"sandbox_id": self.id, "status": st},
                )

            if st == "active":
                instances = self._data.get("instances")
                if instances is None and not refreshed_once:
                    # `POST /sandboxes` returns `status="active", instances=None` while the
                    # replica is still starting; refresh once to inspect replica state.
                    await self.refresh()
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
                                target_inst.get("failure_reason")
                                or self._data.get("end_reason")
                                or "sandbox_not_ready"
                            )
                            fail_msg = (
                                target_inst.get("failure_message")
                                or self._data.get("end_message")
                            )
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
            await asyncio.sleep(min(poll_interval, remaining))
            await self.refresh()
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
    ) -> AsyncSandbox:
        """Update mutable sandbox settings via ``PATCH /sandboxes/{id}``."""
        patch: dict[str, Any] = {}
        if ttl_ends_at is not _UNSET:
            patch["ttl_ends_at"] = (
                _format_utc_iso(ttl_ends_at) if ttl_ends_at is not None else None
            )
        if stop_after_inactive_seconds is not _UNSET:
            patch["stop_after_inactive_seconds"] = stop_after_inactive_seconds
        if not patch:
            raise ValueError("update requires at least one field to update")
        self._data = await _update_sandbox_request(self._client, self.id, patch)
        return self

    async def set_ttl(self, ttl_ends_at: datetime | None) -> AsyncSandbox:
        """Update or clear the sandbox's end time via ``PATCH /sandboxes/{id}``."""
        return await self.update(ttl_ends_at=ttl_ends_at)

    async def set_idle_timeout(self, seconds: int | None) -> AsyncSandbox:
        """Update or clear ``stop_after_inactive_seconds`` via ``PATCH /sandboxes/{id}``."""
        return await self.update(stop_after_inactive_seconds=seconds)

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
            raise ValueError(
                "set_egress requires egress, block_network=True, cidr_allowlist, or host_allowlist"
            )
        updated = await _update_egress_request(self._client, self.id, egress_payload)
        if isinstance(updated, Mapping) and "id" in updated:
            self._data = dict(updated)
        return self

    # ------------------------------------------------------------ tunnels

    async def tunnels(self) -> dict[int, SandboxTunnel]:
        """List active dynamic tunnels exposed on this sandbox, keyed by port."""
        return await _list_tunnels_request(self._client, self.id, replica=self._replica)

    async def expose_port(
        self,
        port: int,
        *,
        protocol: str = "encrypted",
        auth_mode: str = "none",
        inbound_cidr_allowlist: Sequence[str] | None = None,
    ) -> SandboxTunnel:
        """Expose a port dynamically via ``POST /sandboxes/{id}/tunnels``."""
        if not (1 <= port <= 65535):
            raise ValueError(f"port must be between 1 and 65535, got {port}")
        payload: dict[str, Any] = {
            "port": port,
            "protocol": protocol,
            "auth_mode": auth_mode,
        }
        if inbound_cidr_allowlist is not None:
            payload["inbound_cidr_allowlist"] = list(inbound_cidr_allowlist)
        if self._replica != 0:
            payload["replica"] = self._replica
        raw = await _create_tunnel_request(self._client, self.id, payload)
        return _tunnel_from_dict(raw, default_port=port)

    async def close_tunnel(self, port: int) -> None:
        """Close an exposed tunnel via ``DELETE /sandboxes/{id}/tunnels/{port}`` (idempotent on 404)."""
        try:
            await _delete_tunnel_request(self._client, self.id, port, replica=self._replica)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or exc.details.get("http_status") == 404:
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
            payload["user_metadata"] = (
                dict(user_metadata) if isinstance(user_metadata, Mapping) else user_metadata
            )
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

    async def terminate(self) -> None:
        """Stop the sandbox via ``POST /sandboxes/{id}/stop`` (idempotent on 404)."""
        try:
            self._data = await _stop_sandbox_request(self._client, self.id)
        except SandboxStreamError as exc:
            if exc.code == "not_found" or exc.details.get("http_status") == 404:
                return
            raise

    async def stop(self) -> None:
        """Alias for ``terminate()``."""
        await self.terminate()

    # ------------------------------------------------------------ streaming

    async def exec(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | AsyncIterable[bytes] | None = None,
        on_stdout: OutputCallback | None = None,
        on_stderr: OutputCallback | None = None,
        workdir: str | None = None,
        timeout_seconds: int | None = None,
        secret_names: Sequence[str] | None = None,
    ) -> ExecResult:
        """Run a command inside the sandbox.

        Passing a ``str`` executes it via ``["bash", "-c", argv]``; passing a
        sequence of strings executes it directly as ``argv``.
        """
        return await self.stream.exec(
            _normalize_argv(argv),
            env=env,
            stdin=stdin,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            secret_names=secret_names,
        )

    def exec_tty(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        rows: int = 24,
        cols: int = 80,
        workdir: str | None = None,
        timeout_seconds: int | None = None,
        secret_names: Sequence[str] | None = None,
    ) -> AbstractAsyncContextManager[AsyncTTYSession]:
        """Open an interactive PTY session as an async context manager."""
        return self.stream.exec_tty(
            _normalize_argv(argv),
            env=env,
            rows=rows,
            cols=cols,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            secret_names=secret_names,
        )

    def spawn(
        self,
        argv: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        timeout_seconds: int | None = None,
        secret_names: Sequence[str] | None = None,
    ) -> _AsyncProcessSpawnContext:
        """Spawn a detached live process inside the sandbox."""
        return self.stream.spawn(
            _normalize_argv(argv),
            env=env,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            secret_names=secret_names,
        )

    def open(
        self,
        path: str,
        mode: str = "r",
        *,
        encoding: str = "utf-8",
        create_parents: bool = True,
    ) -> _AsyncFileOpenContext:
        """Open a file inside the sandbox via native ``FsRead`` / ``FsWrite`` RPCs."""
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
    ) -> None:
        """Copy a local file or directory into ``remote_path`` in the sandbox."""
        await self.stream.cp_to(local_path, remote_path)

    async def cp_from(
        self,
        remote_path: str,
        local_path: str | os.PathLike[str],
    ) -> None:
        """Copy a remote file or directory from ``remote_path`` to ``local_path``."""
        await self.stream.cp_from(remote_path, local_path)

    def port_forward(
        self,
        remote_port: int,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 0,
    ) -> AsyncPortForward:
        """Return an ``AsyncPortForward`` context manager for ``remote_port``."""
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


async def _create_sandbox_request(
    client: Any,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "create", None)
    if callable(fn):
        kwargs: dict[str, Any] = dict(payload)
        if idempotency_key is not None:
            kwargs["request_options"] = {"additional_headers": {"Idempotency-Key": idempotency_key}}
        return _to_dict(await fn(**kwargs))
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key is not None else None
    _, data = await _api_request(client, "POST", "sandboxes", json=payload, headers=headers)
    return _to_dict(data)


async def _get_sandbox_request(client: Any, sandbox_id: str) -> dict[str, Any]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "get", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(client, "GET", f"sandboxes/{quoted}")
    return _to_dict(data)


async def _list_sandboxes_request(
    client: Any,
    *,
    labels: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "list", None)
    label_params = [f"{k}={v}" for k, v in labels.items()] if labels else None

    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    while True:
        if callable(fn):
            kwargs: dict[str, Any] = {}
            if cursor is not None:
                kwargs["cursor"] = cursor
            if label_params is not None:
                kwargs["label"] = label_params
            resp = await fn(**kwargs)
            if hasattr(resp, "__aiter__"):
                async for item in resp:
                    results.append(_to_dict(item))
                return results
            if isinstance(resp, list):
                results.extend(_to_dict(item) for item in resp)
                return results
            dumped = _to_dict(resp)
        else:
            params: dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            if label_params is not None:
                params["label"] = label_params
            _, data = await _api_request(client, "GET", "sandboxes", params=params or None)
            if isinstance(data, list):
                results.extend(_to_dict(item) for item in data)
                return results
            dumped = _to_dict(data)

        items = dumped.get("data", [])
        results.extend(_to_dict(item) for item in items)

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
    sandboxes = getattr(client, "sandboxes", None)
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
    sandboxes = getattr(client, "sandboxes", None)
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


async def _list_tunnels_request(
    client: Any,
    sandbox_id: str,
    *,
    replica: int = 0,
) -> dict[int, SandboxTunnel]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "list_tunnels", None) or getattr(sandboxes, "tunnels", None)
    if callable(fn):
        raw = await (fn(sandbox_id, replica=replica) if replica != 0 else fn(sandbox_id))
    else:
        quoted = urllib.parse.quote(sandbox_id, safe="")
        params = {"replica": replica} if replica != 0 else None
        _, raw = await _api_request(client, "GET", f"sandboxes/{quoted}/tunnels", params=params)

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
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "create_tunnel", None) or getattr(sandboxes, "expose_port", None)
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
    sandboxes = getattr(client, "sandboxes", None)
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
    sandboxes = getattr(client, "sandboxes", None)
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
    sandboxes = getattr(client, "sandboxes", None)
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
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "get_snapshot", None)
    if callable(fn):
        return _to_dict(await fn(snapshot_id))
    quoted = urllib.parse.quote(snapshot_id, safe="")
    _, data = await _api_request(client, "GET", f"sandboxes/snapshots/{quoted}")
    return _to_dict(data)


async def _list_snapshots_request(client: Any) -> list[dict[str, Any]]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "list_snapshots", None)
    results: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    while True:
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

        items = dumped.get("data", [])
        results.extend(_to_dict(item) for item in items)

        next_cursor = dumped.get("next_cursor")
        if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
            return results
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def _delete_snapshot_request(client: Any, snapshot_id: str) -> None:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "delete_snapshot", None)
    if callable(fn):
        await fn(snapshot_id)
        return
    quoted = urllib.parse.quote(snapshot_id, safe="")
    await _api_request(client, "DELETE", f"sandboxes/snapshots/{quoted}")


async def _stop_sandbox_request(client: Any, sandbox_id: str) -> dict[str, Any]:
    sandboxes = getattr(client, "sandboxes", None)
    fn = getattr(sandboxes, "stop", None)
    if callable(fn):
        return _to_dict(await fn(sandbox_id))
    quoted = urllib.parse.quote(sandbox_id, safe="")
    _, data = await _api_request(client, "POST", f"sandboxes/{quoted}/stop")
    return _to_dict(data)


# Backwards-compatible alias inside hedra.sandbox_stream only (top-level `hedra`
# exports `AsyncSandbox` so it never collides with generated `hedra.types.Sandbox`).
Sandbox = AsyncSandbox

__all__ = [
    "AsyncSandbox",
    "Sandbox",
    "SandboxConnectToken",
    "SandboxSnapshot",
    "SandboxTunnel",
]
