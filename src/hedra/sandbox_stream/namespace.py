"""Ergonomic ``client.sandboxes`` handle namespaces (``AsyncSandboxesClient`` and ``SyncSandboxesClient``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .image import Image
from .sandbox import (
    _DEFAULT_SANDBOX_IMAGE,
    AsyncSandbox,
    SandboxSnapshot,
    _SandboxCreateContext,
)
from .secret import Secret
from .sync import SyncSandbox
from .volume import Volume

if TYPE_CHECKING:
    from ..client import AsyncHedra, Hedra

_List = list

_RAW_UNAVAILABLE_MSG = (
    "raw REST sandboxes client is not available on this Hedra SDK build; "
    "raw generated endpoints (e.g. list_gpus, get_quota, list_env_vars) "
    "appear automatically once Fern regenerates the /v3/sandboxes OpenAPI spec"
)


class AsyncSandboxesClient:
    """Handle-first ``client.sandboxes`` namespace on ``AsyncHedra``.

    Exposes live ``AsyncSandbox`` lifecycle methods directly while delegating
    raw generated REST methods (``list_gpus``, ``get_quota``, ``list_env_vars``,
    ``create_session``, ``create_build``, etc.) to ``.raw``.
    """

    _is_sandbox_handle_namespace: bool = True

    def __init__(self, client: AsyncHedra) -> None:
        self._client = client

    def _resolve_raw(self) -> Any:
        getter = getattr(self._client, "_get_raw_sandboxes_client", None)
        raw_client = getter() if callable(getter) else None
        if raw_client is None:
            raise AttributeError(_RAW_UNAVAILABLE_MSG)
        return raw_client

    @property
    def raw(self) -> Any:
        """Return the underlying Fern-generated raw REST sandboxes client."""
        return self._resolve_raw()

    def __getattr__(self, name: str) -> Any:
        if name == "raw":
            raise AttributeError(_RAW_UNAVAILABLE_MSG)
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(self._resolve_raw(), name)

    def create(
        self,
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
        idle_timeout: int | None = None,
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
        """Create a sandbox and return a live ``AsyncSandbox`` handle (supports ``await`` and ``async with``)."""
        return AsyncSandbox.create(
            self._client,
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

    def create_if_not_exists(
        self,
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
        idle_timeout: int | None = None,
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
        """Idempotently get an active sandbox named ``name`` or create it."""
        return AsyncSandbox.create_if_not_exists(
            self._client,
            name,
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

    async def get(self, sandbox_id_or_name: str, *, replica: int = 0) -> AsyncSandbox:
        """Fetch an existing sandbox by id or name and return a live ``AsyncSandbox`` handle."""
        return await AsyncSandbox.from_id(self._client, sandbox_id_or_name, replica=replica)

    async def from_id(self, sandbox_id: str, *, replica: int = 0) -> AsyncSandbox:
        """Fetch an existing sandbox by id and return a live ``AsyncSandbox`` handle."""
        return await AsyncSandbox.from_id(self._client, sandbox_id, replica=replica)

    async def from_name(self, name: str, *, replica: int = 0) -> AsyncSandbox:
        """Fetch an existing sandbox by name and return a live ``AsyncSandbox`` handle."""
        return await AsyncSandbox.from_name(self._client, name, replica=replica)

    async def list(
        self,
        *,
        labels: Mapping[str, str] | None = None,
        name: str | None = None,
        all: bool = False,
        members: bool = False,
        replica: int = 0,
    ) -> _List[AsyncSandbox]:
        """List sandboxes visible to the client's API key as live ``AsyncSandbox`` handles."""
        return await AsyncSandbox.list(
            self._client,
            labels=labels,
            name=name,
            all=all,
            members=members,
            replica=replica,
        )

    def resume(
        self,
        snapshot: SandboxSnapshot | str,
        *,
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
        idle_timeout: int | None = None,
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
        idempotency_key: str | None = None,
    ) -> _SandboxCreateContext:
        """Start a new sandbox from a ``SandboxSnapshot`` or snapshot ID string."""
        return AsyncSandbox.resume(
            self._client,
            snapshot,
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

    async def list_snapshots(self) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        return await AsyncSandbox.list_snapshots(self._client)

    async def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        await AsyncSandbox.delete_snapshot(self._client, snapshot_id)


class SyncSandboxesClient:
    """Handle-first ``client.sandboxes`` namespace on synchronous ``Hedra``."""

    _is_sandbox_handle_namespace: bool = True

    def __init__(self, client: Hedra) -> None:
        self._client = client

    def _resolve_raw(self) -> Any:
        getter = getattr(self._client, "_get_raw_sandboxes_client", None)
        raw_client = getter() if callable(getter) else None
        if raw_client is None:
            raise AttributeError(_RAW_UNAVAILABLE_MSG)
        return raw_client

    @property
    def raw(self) -> Any:
        """Return the underlying Fern-generated raw REST sandboxes client."""
        return self._resolve_raw()

    def __getattr__(self, name: str) -> Any:
        if name == "raw":
            raise AttributeError(_RAW_UNAVAILABLE_MSG)
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(self._resolve_raw(), name)

    def create(
        self,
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
        idle_timeout: int | None = None,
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
    ) -> SyncSandbox:
        """Create a sandbox synchronously and return a live ``SyncSandbox`` handle."""
        return SyncSandbox.create(
            self._client,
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

    def create_if_not_exists(
        self,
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
        idle_timeout: int | None = None,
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
    ) -> SyncSandbox:
        """Idempotently get an active sandbox named ``name`` or create it."""
        return SyncSandbox.create_if_not_exists(
            self._client,
            name,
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

    def get(self, sandbox_id_or_name: str, *, replica: int = 0) -> SyncSandbox:
        """Fetch an existing sandbox by id or name and return a live ``SyncSandbox`` handle."""
        return SyncSandbox.from_id(self._client, sandbox_id_or_name, replica=replica)

    def from_id(self, sandbox_id: str, *, replica: int = 0) -> SyncSandbox:
        """Fetch an existing sandbox by id and return a live ``SyncSandbox`` handle."""
        return SyncSandbox.from_id(self._client, sandbox_id, replica=replica)

    def from_name(self, name: str, *, replica: int = 0) -> SyncSandbox:
        """Fetch an existing sandbox by name and return a live ``SyncSandbox`` handle."""
        return SyncSandbox.from_name(self._client, name, replica=replica)

    def list(
        self,
        *,
        labels: Mapping[str, str] | None = None,
        name: str | None = None,
        all: bool = False,
        members: bool = False,
        replica: int = 0,
    ) -> _List[SyncSandbox]:
        """List sandboxes visible to the client's API key as live ``SyncSandbox`` handles."""
        return SyncSandbox.list(
            self._client,
            labels=labels,
            name=name,
            all=all,
            members=members,
            replica=replica,
        )

    def resume(
        self,
        snapshot: SandboxSnapshot | str,
        *,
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
        idle_timeout: int | None = None,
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
        idempotency_key: str | None = None,
    ) -> SyncSandbox:
        """Start a new sandbox synchronously from a ``SandboxSnapshot`` or snapshot ID string."""
        return SyncSandbox.resume(
            self._client,
            snapshot,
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

    def list_snapshots(self) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        return SyncSandbox.list_snapshots(self._client)

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        SyncSandbox.delete_snapshot(self._client, snapshot_id)


__all__ = [
    "AsyncSandboxesClient",
    "SyncSandboxesClient",
]
