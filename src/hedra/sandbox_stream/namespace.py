"""Ergonomic ``client.sandboxes`` handle namespaces (``AsyncSandboxesClient`` and ``SyncSandboxesClient``)."""

from __future__ import annotations

import inspect
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ._http import _api_request, _generated_sandboxes_client, _to_dict
from .errors import SandboxStreamError
from .image import Image
from .sandbox import (
    _DEFAULT_SANDBOX_IMAGE,
    _UNSET,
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
_VALID_ENV_VAR_TYPES = frozenset({"config", "secret"})


def _validate_env_var_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("environment variable name must be a non-empty string")
    return name.strip()


def _validate_env_var_type(variable_type: str) -> str:
    if not isinstance(variable_type, str) or variable_type not in _VALID_ENV_VAR_TYPES:
        raise ValueError(f"variable_type must be one of {sorted(_VALID_ENV_VAR_TYPES)}, got {variable_type!r}")
    return variable_type


_METRICS_BODY_KEYS = frozenset(
    {
        "window",
        "metrics",
        "series",
        "buckets",
        "summary",
        "usage",
        "gpu_seconds",
        "cpu_seconds",
        "active_sandboxes",
        "total_sandboxes",
        "cost_usd",
    }
)


def _ensure_metrics_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Reject a sandbox resource body returned if ``GET /sandboxes/metrics`` matched a sandbox named ``metrics``."""
    if (
        isinstance(data.get("id"), str)
        and isinstance(data.get("status"), str)
        and not any(k in data for k in _METRICS_BODY_KEYS)
    ):
        raise SandboxStreamError(
            "unimplemented",
            "sandbox metrics are not enabled on this server",
            {"http_status": 404},
        )
    return data


def _unwrap_data_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [_to_dict(item) for item in payload]
    dumped = _to_dict(payload)
    items = dumped.get("data", [])
    if isinstance(items, list):
        return [_to_dict(item) for item in items]
    return []


class AsyncSandboxesClient:
    """Handle-first ``client.sandboxes`` namespace on ``AsyncHedra``.

    Exposes live ``AsyncSandbox`` lifecycle methods directly while transparently
    delegating non-overridden generated REST methods (``list_gpus``, ``get_quota``,
    ``list_env_vars``, ``set_env_var``, ``delete_env_var``, ``rotate_signing_key``,
    etc.) to the underlying generated sandboxes client.
    """

    _is_sandbox_handle_namespace: bool = True

    def __init__(self, client: AsyncHedra, *, generated: Any = None) -> None:
        self._client = client
        self._generated = generated

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        generated = self._generated
        if generated is None:
            raise AttributeError(f"'{type(self).__name__}' object has no attribute {name!r}")
        return getattr(generated, name)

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

    async def list_snapshots(self) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        return await AsyncSandbox.list_snapshots(self._client)

    async def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        await AsyncSandbox.delete_snapshot(self._client, snapshot_id)

    # ------------------------------------------------------------ workspace endpoints

    async def list_gpus(self) -> _List[dict[str, Any]]:
        """List GPU models available to your workspace via ``GET /sandboxes/gpus``."""
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "list_gpus", None)
        if callable(fn):
            return _unwrap_data_list(await fn())
        _, data = await _api_request(self._client, "GET", "sandboxes/gpus")
        return _unwrap_data_list(data)

    async def get_quota(self) -> dict[str, Any]:
        """Get workspace GPU quota status via ``GET /sandboxes/quota``."""
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "get_quota", None)
        if callable(fn):
            return _to_dict(await fn())
        _, data = await _api_request(self._client, "GET", "sandboxes/quota")
        return _to_dict(data)

    async def list_env_vars(
        self,
        *,
        variable_type: str | None = None,
    ) -> _List[dict[str, Any]]:
        """List workspace environment variables via ``GET /sandboxes/environment-variables``."""
        clean_type = _validate_env_var_type(variable_type) if variable_type is not None else None
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "list_env_vars", None) or getattr(gen, "list_environment_variables", None)

        results: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None

        while True:
            if callable(fn):
                kwargs: dict[str, Any] = {}
                if clean_type is not None:
                    kwargs["type"] = clean_type
                if cursor is not None:
                    kwargs["cursor"] = cursor
                try:
                    resp = await fn(**kwargs)
                except TypeError:
                    if clean_type is not None and "type" in kwargs:
                        kwargs["variable_type"] = kwargs.pop("type")
                        resp = await fn(**kwargs)
                    else:
                        raise
                if isinstance(resp, list):
                    results.extend(_to_dict(item) for item in resp)
                    return results
                dumped = _to_dict(resp)
            else:
                params: dict[str, Any] = {}
                if clean_type is not None:
                    params["type"] = clean_type
                if cursor is not None:
                    params["cursor"] = cursor
                _, data = await _api_request(
                    self._client,
                    "GET",
                    "sandboxes/environment-variables",
                    params=params or None,
                )
                if isinstance(data, list):
                    results.extend(_to_dict(item) for item in data)
                    return results
                dumped = _to_dict(data)

            items = dumped.get("data", [])
            if isinstance(items, list):
                results.extend(_to_dict(item) for item in items)
            next_cursor = dumped.get("next_cursor")
            if not next_cursor or not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                return results
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def get_env_var(self, name: str) -> dict[str, Any]:
        """Get one workspace environment variable via ``GET /sandboxes/environment-variables/{name}``."""
        clean_name = _validate_env_var_name(name)
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "get_env_var", None) or getattr(gen, "get_environment_variable", None)
        if callable(fn):
            return _to_dict(await fn(clean_name))
        quoted = urllib.parse.quote(clean_name, safe="")
        _, data = await _api_request(self._client, "GET", f"sandboxes/environment-variables/{quoted}")
        return _to_dict(data)

    async def set_env_var(
        self,
        name: str,
        value: str,
        *,
        variable_type: str = "config",
    ) -> dict[str, Any]:
        """Create or replace a workspace environment variable via ``POST /sandboxes/environment-variables``."""
        clean_name = _validate_env_var_name(name)
        clean_type = _validate_env_var_type(variable_type)
        if not isinstance(value, str):
            raise TypeError(f"environment variable value must be a str, not {type(value).__name__}")
        payload = {"name": clean_name, "type": clean_type, "value": value}
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "set_env_var", None) or getattr(gen, "set_environment_variable", None)
        if callable(fn):
            return _to_dict(await fn(**payload))
        _, data = await _api_request(
            self._client,
            "POST",
            "sandboxes/environment-variables",
            json=payload,
        )
        return _to_dict(data)

    async def delete_env_var(self, name: str) -> dict[str, Any]:
        """Delete a workspace environment variable via ``DELETE /sandboxes/environment-variables/{name}``."""
        clean_name = _validate_env_var_name(name)
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "delete_env_var", None) or getattr(gen, "delete_environment_variable", None)
        if callable(fn):
            return _to_dict(await fn(clean_name))
        quoted = urllib.parse.quote(clean_name, safe="")
        _, data = await _api_request(self._client, "DELETE", f"sandboxes/environment-variables/{quoted}")
        return _to_dict(data)

    async def rotate_signing_key(self) -> dict[str, Any]:
        """Rotate the workspace sandbox signing key via ``POST /sandboxes/signing-key/rotate``."""
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "rotate_signing_key", None)
        if callable(fn):
            return _to_dict(await fn())
        _, data = await _api_request(self._client, "POST", "sandboxes/signing-key/rotate")
        return _to_dict(data)

    async def metrics(self, *, window: str = "24h") -> dict[str, Any]:
        """Fetch workspace / GPU sandbox metrics via ``GET /sandboxes/metrics``."""
        if not isinstance(window, str) or not window.strip():
            raise ValueError(f"window must be a non-empty string, got {window!r}")
        clean_window = window.strip()
        gen = _generated_sandboxes_client(self._client)
        fn = getattr(gen, "metrics", None) or getattr(gen, "get_metrics", None)
        try:
            if callable(fn):
                return _ensure_metrics_payload(_to_dict(await fn(window=clean_window)))
            _, data = await _api_request(
                self._client,
                "GET",
                "sandboxes/metrics",
                params={"window": clean_window},
            )
            return _ensure_metrics_payload(_to_dict(data))
        except SandboxStreamError as exc:
            status = exc.details.get("http_status")
            if status in (404, 405, 501) or exc.code == "unimplemented":
                raise SandboxStreamError(
                    "unimplemented",
                    "sandbox metrics are not enabled on this server",
                    exc.details,
                ) from None
            raise


class SyncSandboxesClient:
    """Handle-first ``client.sandboxes`` namespace on synchronous ``Hedra``."""

    _is_sandbox_handle_namespace: bool = True

    def __init__(self, client: Hedra, *, generated: Any = None) -> None:
        self._client = client
        self._generated = generated

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        generated = self._generated
        if generated is None:
            raise AttributeError(f"'{type(self).__name__}' object has no attribute {name!r}")
        return getattr(generated, name)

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
        snapshot: SyncSandbox | SandboxSnapshot | str,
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

    def list_snapshots(self) -> _List[SandboxSnapshot]:
        """List filesystem snapshots in the workspace."""
        return SyncSandbox.list_snapshots(self._client)

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a filesystem snapshot (idempotent on 404)."""
        SyncSandbox.delete_snapshot(self._client, snapshot_id)

    # ------------------------------------------------------------ workspace endpoints

    def _sync_generated_fn(self, *names: str) -> Any:
        gen = self._generated
        if gen is None:
            return None
        for attr in names:
            fn = getattr(gen, attr, None)
            if callable(fn) and not inspect.iscoroutinefunction(fn):
                return fn
        return None

    def list_gpus(self) -> _List[dict[str, Any]]:
        """List GPU models available to your workspace via ``GET /sandboxes/gpus``."""
        fn = self._sync_generated_fn("list_gpus")
        if fn is not None:
            return _unwrap_data_list(fn())
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.list_gpus())

    def get_quota(self) -> dict[str, Any]:
        """Get workspace GPU quota status via ``GET /sandboxes/quota``."""
        fn = self._sync_generated_fn("get_quota")
        if fn is not None:
            return _to_dict(fn())
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.get_quota())

    def list_env_vars(
        self,
        *,
        variable_type: str | None = None,
    ) -> _List[dict[str, Any]]:
        """List workspace environment variables via ``GET /sandboxes/environment-variables``."""
        clean_type = _validate_env_var_type(variable_type) if variable_type is not None else None
        fn = self._sync_generated_fn("list_env_vars", "list_environment_variables")
        if fn is not None:
            kwargs: dict[str, Any] = {}
            if clean_type is not None:
                kwargs["type"] = clean_type
            try:
                resp = fn(**kwargs)
            except TypeError:
                if clean_type is not None and "type" in kwargs:
                    kwargs["variable_type"] = kwargs.pop("type")
                    resp = fn(**kwargs)
                else:
                    raise
            return _unwrap_data_list(resp)
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.list_env_vars(variable_type=clean_type))

    def get_env_var(self, name: str) -> dict[str, Any]:
        """Get one workspace environment variable via ``GET /sandboxes/environment-variables/{name}``."""
        clean_name = _validate_env_var_name(name)
        fn = self._sync_generated_fn("get_env_var", "get_environment_variable")
        if fn is not None:
            return _to_dict(fn(clean_name))
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.get_env_var(clean_name))

    def set_env_var(
        self,
        name: str,
        value: str,
        *,
        variable_type: str = "config",
    ) -> dict[str, Any]:
        """Create or replace a workspace environment variable via ``POST /sandboxes/environment-variables``."""
        clean_name = _validate_env_var_name(name)
        clean_type = _validate_env_var_type(variable_type)
        if not isinstance(value, str):
            raise TypeError(f"environment variable value must be a str, not {type(value).__name__}")
        fn = self._sync_generated_fn("set_env_var", "set_environment_variable")
        if fn is not None:
            return _to_dict(fn(name=clean_name, type=clean_type, value=value))
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.set_env_var(clean_name, value, variable_type=clean_type))

    def delete_env_var(self, name: str) -> dict[str, Any]:
        """Delete a workspace environment variable via ``DELETE /sandboxes/environment-variables/{name}``."""
        clean_name = _validate_env_var_name(name)
        fn = self._sync_generated_fn("delete_env_var", "delete_environment_variable")
        if fn is not None:
            return _to_dict(fn(clean_name))
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.delete_env_var(clean_name))

    def rotate_signing_key(self) -> dict[str, Any]:
        """Rotate the workspace sandbox signing key via ``POST /sandboxes/signing-key/rotate``."""
        fn = self._sync_generated_fn("rotate_signing_key")
        if fn is not None:
            return _to_dict(fn())
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.rotate_signing_key())

    def metrics(self, *, window: str = "24h") -> dict[str, Any]:
        """Fetch workspace / GPU sandbox metrics via ``GET /sandboxes/metrics``."""
        if not isinstance(window, str) or not window.strip():
            raise ValueError(f"window must be a non-empty string, got {window!r}")
        clean_window = window.strip()
        fn = self._sync_generated_fn("metrics", "get_metrics")
        if fn is not None:
            try:
                return _ensure_metrics_payload(_to_dict(fn(window=clean_window)))
            except SandboxStreamError as exc:
                status = exc.details.get("http_status")
                if status in (404, 405, 501) or exc.code == "unimplemented":
                    raise SandboxStreamError(
                        "unimplemented",
                        "sandbox metrics are not enabled on this server",
                        exc.details,
                    ) from None
                raise
        runner, async_client = self._client._get_sandbox_sync_bridge()
        return runner.run(async_client.sandboxes.metrics(window=clean_window))


__all__ = [
    "AsyncSandboxesClient",
    "SyncSandboxesClient",
]
