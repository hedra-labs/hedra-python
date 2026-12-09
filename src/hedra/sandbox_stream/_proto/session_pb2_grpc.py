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
        self.FsStat = channel.unary_unary(
            f"/{SERVICE_NAME}/FsStat",
            request_serializer=session_pb2.FsStatRequest.SerializeToString,
            response_deserializer=session_pb2.FsStatResponse.FromString,
        )
        self.FsList = channel.unary_stream(
            f"/{SERVICE_NAME}/FsList",
            request_serializer=session_pb2.FsListRequest.SerializeToString,
            response_deserializer=session_pb2.FsListChunk.FromString,
        )
        self.FsRead = channel.unary_stream(
            f"/{SERVICE_NAME}/FsRead",
            request_serializer=session_pb2.FsReadRequest.SerializeToString,
            response_deserializer=session_pb2.FsReadChunk.FromString,
        )
        self.FsWrite = channel.stream_unary(
            f"/{SERVICE_NAME}/FsWrite",
            request_serializer=session_pb2.FsWriteChunk.SerializeToString,
            response_deserializer=session_pb2.FsWriteResponse.FromString,
        )
        self.FsMkdir = channel.unary_unary(
            f"/{SERVICE_NAME}/FsMkdir",
            request_serializer=session_pb2.FsMkdirRequest.SerializeToString,
            response_deserializer=session_pb2.FsMkdirResponse.FromString,
        )
        self.FsRemove = channel.unary_unary(
            f"/{SERVICE_NAME}/FsRemove",
            request_serializer=session_pb2.FsRemoveRequest.SerializeToString,
            response_deserializer=session_pb2.FsRemoveResponse.FromString,
        )
        self.FsRename = channel.unary_unary(
            f"/{SERVICE_NAME}/FsRename",
            request_serializer=session_pb2.FsRenameRequest.SerializeToString,
            response_deserializer=session_pb2.FsRenameResponse.FromString,
        )
        self.FsWatch = channel.unary_stream(
            f"/{SERVICE_NAME}/FsWatch",
            request_serializer=session_pb2.FsWatchRequest.SerializeToString,
            response_deserializer=session_pb2.FsWatchEvent.FromString,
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

    def FsStat(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsList(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsRead(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsWrite(self, request_iterator: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsMkdir(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsRemove(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsRename(self, request: Any, context: Any) -> Any:
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details("Method not implemented!")
        raise NotImplementedError("Method not implemented!")

    def FsWatch(self, request: Any, context: Any) -> Any:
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
        "FsStat": grpc.unary_unary_rpc_method_handler(
            servicer.FsStat,
            request_deserializer=session_pb2.FsStatRequest.FromString,
            response_serializer=session_pb2.FsStatResponse.SerializeToString,
        ),
        "FsList": grpc.unary_stream_rpc_method_handler(
            servicer.FsList,
            request_deserializer=session_pb2.FsListRequest.FromString,
            response_serializer=session_pb2.FsListChunk.SerializeToString,
        ),
        "FsRead": grpc.unary_stream_rpc_method_handler(
            servicer.FsRead,
            request_deserializer=session_pb2.FsReadRequest.FromString,
            response_serializer=session_pb2.FsReadChunk.SerializeToString,
        ),
        "FsWrite": grpc.stream_unary_rpc_method_handler(
            servicer.FsWrite,
            request_deserializer=session_pb2.FsWriteChunk.FromString,
            response_serializer=session_pb2.FsWriteResponse.SerializeToString,
        ),
        "FsMkdir": grpc.unary_unary_rpc_method_handler(
            servicer.FsMkdir,
            request_deserializer=session_pb2.FsMkdirRequest.FromString,
            response_serializer=session_pb2.FsMkdirResponse.SerializeToString,
        ),
        "FsRemove": grpc.unary_unary_rpc_method_handler(
            servicer.FsRemove,
            request_deserializer=session_pb2.FsRemoveRequest.FromString,
            response_serializer=session_pb2.FsRemoveResponse.SerializeToString,
        ),
        "FsRename": grpc.unary_unary_rpc_method_handler(
            servicer.FsRename,
            request_deserializer=session_pb2.FsRenameRequest.FromString,
            response_serializer=session_pb2.FsRenameResponse.SerializeToString,
        ),
        "FsWatch": grpc.unary_stream_rpc_method_handler(
            servicer.FsWatch,
            request_deserializer=session_pb2.FsWatchRequest.FromString,
            response_serializer=session_pb2.FsWatchEvent.SerializeToString,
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
