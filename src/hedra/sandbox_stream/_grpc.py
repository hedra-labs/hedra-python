"""Lazy import helpers for the optional ``sandbox`` extra (``grpcio`` + ``protobuf``)."""

from __future__ import annotations

import sys
from typing import Any

_SANDBOX_EXTRA_INSTALL_HINT = "Install the sandbox extra to use sandbox streaming: pip install 'hedra-sdk[sandbox]'"


def require_grpc() -> tuple[Any, Any]:
    """Lazily import ``grpc`` and ``grpc.aio``, raising a clear ``ImportError`` if missing."""
    try:
        import grpc  # type: ignore[import-untyped]
        import grpc.aio  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(_SANDBOX_EXTRA_INSTALL_HINT) from exc
    return grpc, grpc.aio


def require_proto() -> tuple[Any, Any]:
    """Lazily import ``session_pb2`` and ``session_pb2_grpc`` (requires ``grpcio`` + ``protobuf``)."""
    require_grpc()
    try:
        from ._proto import session_pb2, session_pb2_grpc
    except ImportError as exc:
        raise ImportError(_SANDBOX_EXTRA_INSTALL_HINT) from exc
    return session_pb2, session_pb2_grpc


def require_status_pb2() -> tuple[Any, Any]:
    """Lazily import ``status_pb2`` and ``google.protobuf.message.DecodeError``."""
    try:
        from ._proto import status_pb2
        from google.protobuf.message import DecodeError  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(_SANDBOX_EXTRA_INSTALL_HINT) from exc
    return status_pb2, DecodeError


def is_aio_rpc_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is a ``grpc.aio.AioRpcError`` without importing ``grpc``."""
    grpc_aio = sys.modules.get("grpc.aio")
    if grpc_aio is None:
        return False
    aio_err = getattr(grpc_aio, "AioRpcError", None)
    return isinstance(aio_err, type) and isinstance(exc, aio_err)


__all__ = [
    "_SANDBOX_EXTRA_INSTALL_HINT",
    "is_aio_rpc_error",
    "require_grpc",
    "require_proto",
    "require_status_pb2",
]
