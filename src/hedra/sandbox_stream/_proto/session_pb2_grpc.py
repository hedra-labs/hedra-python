"""gRPC client stub and servicer for ``hedra.sandbox.v1.SessionService``."""

from __future__ import annotations

from typing import Any

import grpc  # type: ignore[import-untyped]
from . import session_pb2

SERVICE_NAME = "hedra.sandbox.v1.SessionService"


class SessionServiceStub:
    """Client stub for ``hedra.sandbox.v1.SessionService`` (compatible with ``grpc.aio.Channel``)."""

    def __init__(self, channel: Any) -> None:
        self.Exec = channel.stream_stream(
            f"/{SERVICE_NAME}/Exec",
            request_serializer=session_pb2.ExecClientFrame.SerializeToString,
            response_deserializer=session_pb2.ExecServerFrame.FromString,
        )
        self.Logs = channel.unary_stream(
            f"/{SERVICE_NAME}/Logs",
            request_serializer=session_pb2.LogsRequest.SerializeToString,
            response_deserializer=session_pb2.LogChunk.FromString,
        )
        self.PortForward = channel.stream_stream(
            f"/{SERVICE_NAME}/PortForward",
            request_serializer=session_pb2.PortClientFrame.SerializeToString,
            response_deserializer=session_pb2.PortServerFrame.FromString,
        )
        self.Invoke = channel.stream_stream(
            f"/{SERVICE_NAME}/Invoke",
            request_serializer=session_pb2.InvokeClientFrame.SerializeToString,
            response_deserializer=session_pb2.InvokeServerFrame.FromString,
        )


class SessionServiceServicer:
    """Server base class for ``hedra.sandbox.v1.SessionService``."""

    def Exec(self, request_iterator: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def Logs(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def PortForward(self, request_iterator: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def Invoke(self, request_iterator: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")


def add_SessionServiceServicer_to_server(servicer: Any, server: Any) -> None:
    rpc_method_handlers = {
        "Exec": grpc.stream_stream_rpc_method_handler(
            servicer.Exec,
            request_deserializer=session_pb2.ExecClientFrame.FromString,
            response_serializer=session_pb2.ExecServerFrame.SerializeToString,
        ),
        "Logs": grpc.unary_stream_rpc_method_handler(
            servicer.Logs,
            request_deserializer=session_pb2.LogsRequest.FromString,
            response_serializer=session_pb2.LogChunk.SerializeToString,
        ),
        "PortForward": grpc.stream_stream_rpc_method_handler(
            servicer.PortForward,
            request_deserializer=session_pb2.PortClientFrame.FromString,
            response_serializer=session_pb2.PortServerFrame.SerializeToString,
        ),
        "Invoke": grpc.stream_stream_rpc_method_handler(
            servicer.Invoke,
            request_deserializer=session_pb2.InvokeClientFrame.FromString,
            response_serializer=session_pb2.InvokeServerFrame.SerializeToString,
        ),
    }
    generic_handler = grpc.method_handlers_generic_handler(SERVICE_NAME, rpc_method_handlers)
    server.add_generic_rpc_handlers((generic_handler,))


__all__ = [
    "SERVICE_NAME",
    "SessionServiceServicer",
    "SessionServiceStub",
    "add_SessionServiceServicer_to_server",
]
