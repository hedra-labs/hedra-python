"""Errors raised by the built-in async sandbox gRPC streaming client."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._grpc import require_grpc, require_status_pb2

if TYPE_CHECKING:
    import grpc.aio  # type: ignore[import-untyped]

_ERROR_DOMAIN = "sandbox.hedra.dev"
_ERROR_INFO_TYPE_NAME = "google.rpc.ErrorInfo"


def _restore_error(cls: type[BaseException], args: tuple[Any, ...], state: dict[str, Any]) -> Any:
    error = cls.__new__(cls, *args)
    error.args = args
    error.__dict__.update(state)
    return error


class SandboxStreamError(Exception):
    """A failure reported by the sandbox streaming broker or session layer.

    ``code`` is the wire error reason (e.g., ``sandbox_disconnected``,
    ``not_found``, ``invalid_argument``, ``unauthenticated``, ``timeout``).
    """

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code: str = code
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}

    def __reduce__(self) -> tuple[Any, ...]:
        return (_restore_error, (type(self), self.args, self.__dict__))


class SandboxDisconnectedError(SandboxStreamError):
    """The sandbox supervisor disconnected during the stream."""

    def __init__(
        self,
        message: str = "the sandbox disconnected during the call",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__("sandbox_disconnected", message, details)


class SandboxUnreachableError(SandboxStreamError):
    """The sandbox broker or session API could not be reached."""

    def __init__(
        self,
        message: str = "the broker is unreachable",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__("unreachable", message, details)


class SandboxBuildError(SandboxStreamError):
    """A sandbox image build failed, timed out, or was cancelled."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        build_id: str | None = None,
        log_tail: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if build_id is not None:
            merged.setdefault("build_id", build_id)
        if log_tail is not None:
            merged.setdefault("log_tail", log_tail)
        super().__init__(code, message, merged or None)
        self.build_id: str | None = build_id
        self.log_tail: str | None = log_tail


def _from_rpc_parts(
    code: Any,
    message: str = "",
    trailing: Any = None,
) -> SandboxStreamError:
    """Decode gRPC status code, details message, and trailing metadata into a ``SandboxStreamError``."""
    grpc, _ = require_grpc()
    status_pb2, DecodeError = require_status_pb2()
    reason = ""
    metadata: dict[str, Any] | None = None

    if trailing:
        for key, value in trailing:
            if key != "grpc-status-details-bin":
                continue
            if not isinstance(value, (bytes, bytearray, memoryview)):
                continue
            try:
                status = status_pb2.Status.FromString(bytes(value))
            except DecodeError:
                continue
            for detail in status.details:
                type_name = detail.type_url.rsplit("/", 1)[-1]
                if type_name != _ERROR_INFO_TYPE_NAME:
                    continue
                try:
                    info = status_pb2.ErrorInfo.FromString(detail.value)
                except DecodeError:
                    continue
                if info.domain == _ERROR_DOMAIN:
                    reason = info.reason
                    if info.metadata:
                        metadata = dict(info.metadata)

    if reason == "sandbox_disconnected":
        return SandboxDisconnectedError(
            message or "the sandbox disconnected during the call",
            details=metadata,
        )
    if reason:
        return SandboxStreamError(reason, message, details=metadata)

    if code == grpc.StatusCode.UNAVAILABLE:
        return SandboxUnreachableError(
            f"the broker is unreachable: {message}" if message else "the broker is unreachable"
        )
    if code == grpc.StatusCode.DEADLINE_EXCEEDED:
        return SandboxStreamError(
            "timeout",
            message or "the sandbox did not answer within the deadline",
        )
    if code == grpc.StatusCode.CANCELLED:
        return SandboxStreamError("cancelled", message or "the operation was cancelled")
    if code == grpc.StatusCode.UNAUTHENTICATED:
        return SandboxStreamError("unauthenticated", message or "unauthenticated")
    if code == grpc.StatusCode.PERMISSION_DENIED:
        return SandboxStreamError("permission_denied", message or "permission denied")
    if code == grpc.StatusCode.NOT_FOUND:
        return SandboxStreamError("not_found", message or "not found")
    if code == grpc.StatusCode.INVALID_ARGUMENT:
        return SandboxStreamError("invalid_argument", message or "invalid argument")
    if code == grpc.StatusCode.ALREADY_EXISTS:
        return SandboxStreamError("already_exists", message or "already exists")
    if code == grpc.StatusCode.FAILED_PRECONDITION:
        return SandboxStreamError("failed_precondition", message or "failed precondition")
    if code == grpc.StatusCode.UNIMPLEMENTED:
        return SandboxStreamError("unimplemented", message or "unimplemented")
    if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
        return SandboxStreamError("resource_exhausted", message or "resource exhausted")
    code_name = code.name if hasattr(code, "name") else str(code)
    return SandboxStreamError("internal", f"{code_name}: {message}" if message else code_name)


def _from_rpc(exc: grpc.aio.AioRpcError) -> SandboxStreamError:
    """Decode a ``grpc.aio.AioRpcError`` into a ``SandboxStreamError``.

    Extracts ``google.rpc.ErrorInfo`` with ``domain == "sandbox.hedra.dev"``
    from the ``grpc-status-details-bin`` trailing metadata when present.
    """
    return _from_rpc_parts(exc.code(), exc.details() or "", exc.trailing_metadata())


__all__ = [
    "SandboxBuildError",
    "SandboxDisconnectedError",
    "SandboxStreamError",
    "SandboxUnreachableError",
    "_from_rpc",
    "_from_rpc_parts",
]
