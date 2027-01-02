"""Errors raised by the built-in async sandbox gRPC streaming client."""

from __future__ import annotations

import contextlib
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from ._grpc import require_grpc, require_status_pb2

if TYPE_CHECKING:
    import grpc.aio  # type: ignore[import-untyped]

_ERROR_DOMAIN = "sandbox.hedra.dev"
_ERROR_INFO_TYPE_NAME = "google.rpc.ErrorInfo"
# Details string grpc.aio puts on the INTERNAL status it invents when a write fails.
_CORE_WRITE_FAILURE_DETAILS = "Internal error from Core"
# Code for a call whose final status grpc.aio lost to a failed write (see ``_FirstRpcStatus``).
EXIT_STATUS_LOST = "exit_status_lost"
_EXIT_STATUS_LOST_MESSAGE = (
    "the stream ended while input was still being sent, so the sandbox's final status was lost "
    "(for a command: its exit code and any unread output); the command may already have run, "
    "so retrying it is not safe unless it is idempotent"
)


def _add_note(exc: BaseException, note: str) -> None:
    """``exc.add_note(note)``, also on Python 3.10, which has no ``add_note``, by setting ``__notes__``.

    Python 3.10 tracebacks don't print ``__notes__``, but callers can still read them there.
    """
    add_note = getattr(exc, "add_note", None)
    if callable(add_note):
        add_note(note)
        return
    with contextlib.suppress(Exception):
        notes = getattr(exc, "__notes__", None)
        if isinstance(notes, list):
            notes.append(note)
        else:
            exc.__notes__ = [note]  # type: ignore[attr-defined]


def _restore_error(cls: type[BaseException], args: tuple[Any, ...], state: dict[str, Any]) -> Any:
    error = cls.__new__(cls, *args)
    error.args = args
    error.__dict__.update(state)
    return error


class SandboxStreamError(Exception):
    """A failure reported by the sandbox streaming broker or session layer.

    ``code`` is the wire error reason (e.g., ``sandbox_disconnected``,
    ``not_found``, ``invalid_argument``, ``unauthenticated``, ``timeout``).
    ``exit_status_lost`` means the stream ended while the client was still
    sending input and the final status was lost: the command may have run, so
    retry it only if it is idempotent.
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
    if code == grpc.StatusCode.INTERNAL and message == _CORE_WRITE_FAILURE_DETAILS:
        return SandboxStreamError(EXIT_STATUS_LOST, _EXIT_STATUS_LOST_MESSAGE)
    code_name = code.name if hasattr(code, "name") else str(code)
    return SandboxStreamError("internal", f"{code_name}: {message}" if message else code_name)


def _from_rpc(exc: grpc.aio.AioRpcError) -> SandboxStreamError:
    """Decode a ``grpc.aio.AioRpcError`` into a ``SandboxStreamError``.

    Extracts ``google.rpc.ErrorInfo`` with ``domain == "sandbox.hedra.dev"``
    from the ``grpc-status-details-bin`` trailing metadata when present.
    """
    return _from_rpc_parts(exc.code(), exc.details() or "", exc.trailing_metadata())


class _FirstRpcStatus:
    """The first terminal status ``grpc.aio`` reported for one call.

    When a client write is still in flight as the server's trailers arrive,
    ``grpc.aio`` can replace the call's status with ``INTERNAL`` "Internal
    error from Core", hiding the broker's real answer (``UNAUTHENTICATED`` or
    ``UNIMPLEMENTED`` with an ``unsupported`` ``ErrorInfo``). Done callbacks
    run when the first status lands, before that replacement, so
    ``_watch_first_status`` records it there.

    This only helps when the broker's status reached the client first. When
    server messages the client has not read yet hold the trailers back (a
    command that exits without reading a large stdin), the failed write is the
    first status ``grpc.aio`` reports, the broker's status and exit frame never
    arrive, and nothing can be recovered on the client: that case maps to
    ``exit_status_lost``.
    """

    __slots__ = ("code", "details", "trailing")

    def __init__(self) -> None:
        self.code: Any = None
        self.details: str = ""
        self.trailing: Any = None


def _result_if_ready(coro: Coroutine[Any, Any, Any]) -> Any:
    """Return what ``coro`` returns if it finishes without suspending, else ``None``."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    except BaseException:
        return None
    coro.close()
    return None


def _watch_first_status(call: Any) -> _FirstRpcStatus:
    """Record the first terminal status of ``call`` (see ``_FirstRpcStatus``)."""
    first = _FirstRpcStatus()
    add_done_callback = getattr(call, "add_done_callback", None)
    if not callable(add_done_callback):
        return first

    def _on_done(done_call: Any) -> None:
        if first.code is not None:
            return
        # The status is already set when a done callback runs, so these complete at once.
        code = _result_if_ready(done_call.code())
        if code is None:
            return
        first.details = _result_if_ready(done_call.details()) or ""
        first.trailing = _result_if_ready(done_call.trailing_metadata())
        first.code = code

    with contextlib.suppress(Exception):
        add_done_callback(_on_done)
    return first


def _unmask_status(code: Any, details: str, trailing: Any, first: _FirstRpcStatus | None) -> tuple[Any, str, Any]:
    """Return the first status of the call when ``(code, details)`` is ``grpc.aio``'s failed-write ``INTERNAL``."""
    if first is None or first.code is None:
        return code, details, trailing
    grpc, _ = require_grpc()
    if code != grpc.StatusCode.INTERNAL or details != _CORE_WRITE_FAILURE_DETAILS:
        return code, details, trailing
    return first.code, first.details, first.trailing


def _unmask_rpc_error(exc: grpc.aio.AioRpcError, first: _FirstRpcStatus | None) -> grpc.aio.AioRpcError:
    """Return the broker's real status when ``grpc.aio`` masked it with a failed-write ``INTERNAL``.

    The result can carry ``StatusCode.OK`` (the stream ended cleanly while a
    write was in flight); callers treat that as a normal end of stream.
    """
    masked = (exc.code(), exc.details() or "", exc.trailing_metadata())
    code, details, trailing = _unmask_status(*masked, first)
    if (code, details) == masked[:2]:
        return exc
    _, grpc_aio = require_grpc()
    return grpc_aio.AioRpcError(
        code,
        exc.initial_metadata(),
        trailing if trailing is not None else grpc_aio.Metadata(),
        details=details,
        debug_error_string=exc.debug_error_string(),
    )


__all__ = [
    "EXIT_STATUS_LOST",
    "SandboxBuildError",
    "SandboxDisconnectedError",
    "SandboxStreamError",
    "SandboxUnreachableError",
    "_FirstRpcStatus",
    "_add_note",
    "_from_rpc",
    "_from_rpc_parts",
    "_unmask_rpc_error",
    "_unmask_status",
    "_watch_first_status",
]
