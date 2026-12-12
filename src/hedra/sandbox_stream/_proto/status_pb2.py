"""Private protobuf definitions for ``google.rpc.Status`` and ``google.rpc.ErrorInfo``.

Built in an isolated ``DescriptorPool`` so ``hedra-sdk`` has zero runtime
dependency on ``googleapis-common-protos`` and never collides with symbols
registered in ``descriptor_pool.Default()``.
"""

from __future__ import annotations

from typing import Any

from google.protobuf import (  # type: ignore[import-untyped]
    any_pb2,
    descriptor_pb2,
    descriptor_pool,
    message_factory,
)

_POOL = descriptor_pool.DescriptorPool()
_POOL.AddSerializedFile(any_pb2.DESCRIPTOR.serialized_pb)


def _add_map_entry(
    parent: Any,
    name: str,
    *,
    key_type: int = descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
    value_type: int = descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
) -> None:
    entry = parent.nested_type.add()
    entry.name = name
    entry.options.map_entry = True

    key_field = entry.field.add()
    key_field.name = "key"
    key_field.number = 1
    key_field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    key_field.type = key_type

    val_field = entry.field.add()
    val_field.name = "value"
    val_field.number = 2
    val_field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    val_field.type = value_type


def _build_status_file() -> Any:
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "hedra_sandbox_stream/google/rpc/status.proto"
    file_proto.package = "google.rpc"
    file_proto.syntax = "proto3"
    file_proto.dependency.append("google/protobuf/any.proto")

    status_msg = file_proto.message_type.add()
    status_msg.name = "Status"

    f_code = status_msg.field.add()
    f_code.name = "code"
    f_code.number = 1
    f_code.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    f_code.type = descriptor_pb2.FieldDescriptorProto.TYPE_INT32

    f_message = status_msg.field.add()
    f_message.name = "message"
    f_message.number = 2
    f_message.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    f_message.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    f_details = status_msg.field.add()
    f_details.name = "details"
    f_details.number = 3
    f_details.label = descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
    f_details.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
    f_details.type_name = ".google.protobuf.Any"

    return _POOL.AddSerializedFile(file_proto.SerializeToString())


def _build_error_details_file() -> Any:
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "hedra_sandbox_stream/google/rpc/error_details.proto"
    file_proto.package = "google.rpc"
    file_proto.syntax = "proto3"

    err_msg = file_proto.message_type.add()
    err_msg.name = "ErrorInfo"

    f_reason = err_msg.field.add()
    f_reason.name = "reason"
    f_reason.number = 1
    f_reason.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    f_reason.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    f_domain = err_msg.field.add()
    f_domain.name = "domain"
    f_domain.number = 2
    f_domain.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    f_domain.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING

    _add_map_entry(err_msg, "MetadataEntry")
    f_metadata = err_msg.field.add()
    f_metadata.name = "metadata"
    f_metadata.number = 3
    f_metadata.label = descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
    f_metadata.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
    f_metadata.type_name = ".google.rpc.ErrorInfo.MetadataEntry"

    return _POOL.AddSerializedFile(file_proto.SerializeToString())


_STATUS_FILE = _build_status_file()
_ERROR_DETAILS_FILE = _build_error_details_file()

Status: Any = message_factory.GetMessageClass(_POOL.FindMessageTypeByName("google.rpc.Status"))
ErrorInfo: Any = message_factory.GetMessageClass(_POOL.FindMessageTypeByName("google.rpc.ErrorInfo"))
AnyMessage: Any = message_factory.GetMessageClass(_POOL.FindMessageTypeByName("google.protobuf.Any"))

__all__ = ["AnyMessage", "ErrorInfo", "Status"]
