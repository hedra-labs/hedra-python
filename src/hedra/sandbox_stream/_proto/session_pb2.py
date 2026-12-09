"""Wire-compatible protobuf definitions for ``hedra.sandbox.v1.SessionService``.

Matches ``hedra/sandbox/v1/{session,agent,blob,errors}.proto`` (including the
wire-safe additive protocol-level-3 fields on ``ExecStart`` and
``ExecServerFrame``) using an isolated ``DescriptorPool`` so ``hedra-sdk``:
- works across ``protobuf >= 5.28.0`` (5.x / 6.x / 7.x) without runtime version
  pinning;
- requires no ``googleapis-common-protos`` dependency; and
- never collides with ``descriptor_pool.Default()`` if ``hedra-sandbox`` is
  installed in the same Python process.
"""

from __future__ import annotations

from typing import Any

from google.protobuf import (  # type: ignore[import-untyped]
    descriptor_pb2,
    descriptor_pool,
    message_factory,
    timestamp_pb2,
)

_F = descriptor_pb2.FieldDescriptorProto

_POOL = descriptor_pool.DescriptorPool()
_POOL.AddSerializedFile(timestamp_pb2.DESCRIPTOR.serialized_pb)


def _add_field(
    msg: Any,
    name: str,
    number: int,
    field_type: int,
    *,
    label: int = _F.LABEL_OPTIONAL,
    type_name: str | None = None,
    oneof_index: int | None = None,
) -> Any:
    field = msg.field.add()
    field.name = name
    field.number = number
    field.label = label
    field.type = field_type
    if type_name is not None:
        field.type_name = type_name
    if oneof_index is not None:
        field.oneof_index = oneof_index
    return field


def _add_map_field(msg: Any, name: str, number: int, entry_name: str, package_prefix: str) -> None:
    entry = msg.nested_type.add()
    entry.name = entry_name
    entry.options.map_entry = True
    _add_field(entry, "key", 1, _F.TYPE_STRING)
    _add_field(entry, "value", 2, _F.TYPE_STRING)
    _add_field(
        msg,
        name,
        number,
        _F.TYPE_MESSAGE,
        label=_F.LABEL_REPEATED,
        type_name=f"{package_prefix}.{msg.name}.{entry_name}",
    )


def _add_enum(parent: Any, name: str, values: tuple[tuple[str, int], ...]) -> Any:
    enum_proto = parent.enum_type.add()
    enum_proto.name = name
    for val_name, val_num in values:
        v = enum_proto.value.add()
        v.name = val_name
        v.number = val_num
    return enum_proto


def _build_blob_file() -> Any:
    f = descriptor_pb2.FileDescriptorProto()
    f.name = "hedra/sandbox/v1/blob.proto"
    f.package = "hedra.sandbox.v1"
    f.syntax = "proto3"
    f.dependency.append("google/protobuf/timestamp.proto")

    blob_ref = f.message_type.add()
    blob_ref.name = "BlobRef"
    _add_field(blob_ref, "uri", 1, _F.TYPE_STRING)
    _add_field(blob_ref, "sha256", 2, _F.TYPE_BYTES)
    _add_field(blob_ref, "size", 3, _F.TYPE_UINT64)

    presigned = f.message_type.add()
    presigned.name = "PresignedUrl"
    _add_field(presigned, "path", 1, _F.TYPE_STRING)
    _add_field(presigned, "url", 2, _F.TYPE_STRING)
    _add_field(presigned, "method", 3, _F.TYPE_STRING)
    _add_map_field(presigned, "headers", 4, "HeadersEntry", ".hedra.sandbox.v1")
    _add_field(presigned, "expires_at", 5, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")

    return _POOL.AddSerializedFile(f.SerializeToString())


def _build_errors_file() -> Any:
    f = descriptor_pb2.FileDescriptorProto()
    f.name = "hedra/sandbox/v1/errors.proto"
    f.package = "hedra.sandbox.v1"
    f.syntax = "proto3"

    _add_enum(
        f,
        "ErrorCode",
        (
            ("ERROR_CODE_UNSPECIFIED", 0),
            ("ERROR_CODE_INVALID_MANIFEST", 1),
            ("ERROR_CODE_INVALID_ARGUMENT", 2),
            ("ERROR_CODE_UNAUTHENTICATED", 3),
            ("ERROR_CODE_PERMISSION_DENIED", 4),
            ("ERROR_CODE_NOT_FOUND", 5),
            ("ERROR_CODE_CONFLICT", 6),
            ("ERROR_CODE_SANDBOX_NOT_READY", 7),
            ("ERROR_CODE_RUNNER_NOT_ATTACHED", 8),
            ("ERROR_CODE_QUOTA_EXCEEDED", 9),
            ("ERROR_CODE_RATE_LIMITED", 10),
            ("ERROR_CODE_PAYLOAD_TOO_LARGE", 11),
            ("ERROR_CODE_SANDBOX_DISCONNECTED", 12),
            ("ERROR_CODE_POOL_UNAVAILABLE", 13),
            ("ERROR_CODE_TIMEOUT", 14),
            ("ERROR_CODE_CANCELLED", 15),
            ("ERROR_CODE_INTERNAL", 16),
            ("ERROR_CODE_BROKER_UNAVAILABLE", 17),
            ("ERROR_CODE_FILE_TOO_LARGE", 21),
            ("ERROR_CODE_UNSUPPORTED", 22),
        ),
    )

    return _POOL.AddSerializedFile(f.SerializeToString())


def _build_agent_file() -> Any:
    f = descriptor_pb2.FileDescriptorProto()
    f.name = "hedra/sandbox/v1/agent.proto"
    f.package = "hedra.sandbox.v1"
    f.syntax = "proto3"
    f.dependency.append("google/protobuf/timestamp.proto")
    f.dependency.append("hedra/sandbox/v1/blob.proto")
    f.dependency.append("hedra/sandbox/v1/errors.proto")

    _add_enum(
        f,
        "Stream",
        (
            ("STREAM_UNSPECIFIED", 0),
            ("STREAM_STDOUT", 1),
            ("STREAM_STDERR", 2),
        ),
    )

    invoke_err = f.message_type.add()
    invoke_err.name = "InvokeError"
    _add_field(invoke_err, "type", 1, _F.TYPE_STRING)
    _add_field(invoke_err, "message", 2, _F.TYPE_STRING)
    _add_field(invoke_err, "traceback", 3, _F.TYPE_STRING)

    log_chunk = f.message_type.add()
    log_chunk.name = "LogChunk"
    _add_field(log_chunk, "data", 1, _F.TYPE_BYTES)
    _add_field(log_chunk, "at", 2, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")
    _add_field(log_chunk, "session_id", 3, _F.TYPE_STRING)
    _add_field(log_chunk, "eof", 4, _F.TYPE_BOOL)
    _add_field(log_chunk, "stream", 5, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.Stream")

    # Filesystem messages & enums (hedra-compute#1486)
    _add_enum(
        f,
        "FsFileType",
        (
            ("FS_FILE_TYPE_UNSPECIFIED", 0),
            ("FS_FILE_TYPE_FILE", 1),
            ("FS_FILE_TYPE_DIRECTORY", 2),
            ("FS_FILE_TYPE_SYMLINK", 3),
            ("FS_FILE_TYPE_OTHER", 4),
        ),
    )

    fs_file_info = f.message_type.add()
    fs_file_info.name = "FsFileInfo"
    _add_field(fs_file_info, "path", 1, _F.TYPE_STRING)
    _add_field(fs_file_info, "name", 2, _F.TYPE_STRING)
    _add_field(fs_file_info, "type", 3, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.FsFileType")
    _add_field(fs_file_info, "size", 4, _F.TYPE_UINT64)
    _add_field(fs_file_info, "mode", 5, _F.TYPE_UINT32)
    _add_field(fs_file_info, "modified_time", 6, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")
    _add_field(fs_file_info, "symlink_target", 7, _F.TYPE_STRING)

    fs_stat_req = f.message_type.add()
    fs_stat_req.name = "FsStatRequest"
    _add_field(fs_stat_req, "path", 1, _F.TYPE_STRING)

    fs_stat_resp = f.message_type.add()
    fs_stat_resp.name = "FsStatResponse"
    _add_field(fs_stat_resp, "info", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.FsFileInfo")

    fs_list_req = f.message_type.add()
    fs_list_req.name = "FsListRequest"
    _add_field(fs_list_req, "path", 1, _F.TYPE_STRING)
    _add_field(fs_list_req, "recursive", 2, _F.TYPE_BOOL)
    _add_field(fs_list_req, "max_entries", 3, _F.TYPE_UINT32)

    fs_list_chunk = f.message_type.add()
    fs_list_chunk.name = "FsListChunk"
    _add_field(
        fs_list_chunk,
        "entries",
        1,
        _F.TYPE_MESSAGE,
        label=_F.LABEL_REPEATED,
        type_name=".hedra.sandbox.v1.FsFileInfo",
    )

    fs_read_req = f.message_type.add()
    fs_read_req.name = "FsReadRequest"
    _add_field(fs_read_req, "path", 1, _F.TYPE_STRING)
    _add_field(fs_read_req, "offset", 2, _F.TYPE_UINT64)
    _add_field(fs_read_req, "length", 3, _F.TYPE_UINT64)

    fs_read_chunk = f.message_type.add()
    fs_read_chunk.name = "FsReadChunk"
    _add_field(fs_read_chunk, "data", 1, _F.TYPE_BYTES)
    _add_field(fs_read_chunk, "offset", 2, _F.TYPE_UINT64)
    _add_field(fs_read_chunk, "total_size", 3, _F.TYPE_UINT64)

    fs_write_header = f.message_type.add()
    fs_write_header.name = "FsWriteHeader"
    _add_field(fs_write_header, "path", 1, _F.TYPE_STRING)
    _add_field(fs_write_header, "create_parents", 2, _F.TYPE_BOOL)
    _add_field(fs_write_header, "mode", 3, _F.TYPE_UINT32)
    _add_field(fs_write_header, "append", 4, _F.TYPE_BOOL)
    _add_field(fs_write_header, "atomic", 5, _F.TYPE_BOOL)

    fs_write_resp = f.message_type.add()
    fs_write_resp.name = "FsWriteResponse"
    _add_field(fs_write_resp, "bytes_written", 1, _F.TYPE_UINT64)
    _add_field(fs_write_resp, "info", 2, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.FsFileInfo")

    fs_mkdir_req = f.message_type.add()
    fs_mkdir_req.name = "FsMkdirRequest"
    _add_field(fs_mkdir_req, "path", 1, _F.TYPE_STRING)
    _add_field(fs_mkdir_req, "create_parents", 2, _F.TYPE_BOOL)
    _add_field(fs_mkdir_req, "mode", 3, _F.TYPE_UINT32)

    fs_mkdir_resp = f.message_type.add()
    fs_mkdir_resp.name = "FsMkdirResponse"
    _add_field(fs_mkdir_resp, "info", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.FsFileInfo")

    fs_remove_req = f.message_type.add()
    fs_remove_req.name = "FsRemoveRequest"
    _add_field(fs_remove_req, "path", 1, _F.TYPE_STRING)
    _add_field(fs_remove_req, "recursive", 2, _F.TYPE_BOOL)

    fs_remove_resp = f.message_type.add()
    fs_remove_resp.name = "FsRemoveResponse"

    fs_rename_req = f.message_type.add()
    fs_rename_req.name = "FsRenameRequest"
    _add_field(fs_rename_req, "old_path", 1, _F.TYPE_STRING)
    _add_field(fs_rename_req, "new_path", 2, _F.TYPE_STRING)

    fs_rename_resp = f.message_type.add()
    fs_rename_resp.name = "FsRenameResponse"
    _add_field(fs_rename_resp, "info", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.FsFileInfo")

    _add_enum(
        f,
        "FsWatchEventType",
        (
            ("FS_WATCH_EVENT_TYPE_UNSPECIFIED", 0),
            ("FS_WATCH_EVENT_TYPE_CREATE", 1),
            ("FS_WATCH_EVENT_TYPE_MODIFY", 2),
            ("FS_WATCH_EVENT_TYPE_DELETE", 3),
            ("FS_WATCH_EVENT_TYPE_RENAME", 4),
            ("FS_WATCH_EVENT_TYPE_OVERFLOW", 5),
        ),
    )

    fs_watch_req = f.message_type.add()
    fs_watch_req.name = "FsWatchRequest"
    _add_field(fs_watch_req, "path", 1, _F.TYPE_STRING)
    _add_field(fs_watch_req, "recursive", 2, _F.TYPE_BOOL)
    _add_field(
        fs_watch_req,
        "filter",
        3,
        _F.TYPE_ENUM,
        label=_F.LABEL_REPEATED,
        type_name=".hedra.sandbox.v1.FsWatchEventType",
    )
    _add_field(fs_watch_req, "timeout_seconds", 4, _F.TYPE_UINT32)

    fs_watch_event = f.message_type.add()
    fs_watch_event.name = "FsWatchEvent"
    _add_field(fs_watch_event, "type", 1, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.FsWatchEventType")
    _add_field(fs_watch_event, "paths", 2, _F.TYPE_STRING, label=_F.LABEL_REPEATED)
    _add_field(fs_watch_event, "at", 3, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")

    return _POOL.AddSerializedFile(f.SerializeToString())


def _build_session_file() -> Any:
    f = descriptor_pb2.FileDescriptorProto()
    f.name = "hedra/sandbox/v1/session.proto"
    f.package = "hedra.sandbox.v1"
    f.syntax = "proto3"
    f.dependency.append("google/protobuf/timestamp.proto")
    f.dependency.append("hedra/sandbox/v1/agent.proto")
    f.dependency.append("hedra/sandbox/v1/blob.proto")
    f.dependency.append("hedra/sandbox/v1/errors.proto")

    # ExecClientFrame
    exec_client = f.message_type.add()
    exec_client.name = "ExecClientFrame"
    exec_client.oneof_decl.add().name = "frame"
    _add_field(exec_client, "start", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.ExecStart", oneof_index=0)
    _add_field(exec_client, "stdin", 2, _F.TYPE_BYTES, oneof_index=0)
    _add_field(exec_client, "resize", 3, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.ExecResize", oneof_index=0)
    _add_field(exec_client, "stdin_eof", 4, _F.TYPE_BOOL, oneof_index=0)

    # ExecStart (fields 1..5 base, fields 6..8 wire-safe protocol-level-3 exec parity)
    exec_start = f.message_type.add()
    exec_start.name = "ExecStart"
    _add_field(exec_start, "argv", 1, _F.TYPE_STRING, label=_F.LABEL_REPEATED)
    _add_field(exec_start, "tty", 2, _F.TYPE_BOOL)
    _add_map_field(exec_start, "env", 3, "EnvEntry", ".hedra.sandbox.v1")
    _add_field(exec_start, "rows", 4, _F.TYPE_UINT32)
    _add_field(exec_start, "cols", 5, _F.TYPE_UINT32)
    _add_field(exec_start, "workdir", 6, _F.TYPE_STRING)
    _add_field(exec_start, "timeout_seconds", 7, _F.TYPE_UINT32)
    _add_field(exec_start, "secret_names", 8, _F.TYPE_STRING, label=_F.LABEL_REPEATED)

    # ExecResize
    exec_resize = f.message_type.add()
    exec_resize.name = "ExecResize"
    _add_field(exec_resize, "rows", 1, _F.TYPE_UINT32)
    _add_field(exec_resize, "cols", 2, _F.TYPE_UINT32)

    # ExecServerFrame (fields 1..2 oneof base, field 10 wire-safe protocol-level-3 exit_timed_out)
    exec_server = f.message_type.add()
    exec_server.name = "ExecServerFrame"
    exec_server.oneof_decl.add().name = "frame"
    _add_field(exec_server, "data", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.ExecData", oneof_index=0)
    _add_field(exec_server, "exit_code", 2, _F.TYPE_INT32, oneof_index=0)
    _add_field(exec_server, "exit_timed_out", 10, _F.TYPE_BOOL)

    # ExecData
    exec_data = f.message_type.add()
    exec_data.name = "ExecData"
    _add_field(exec_data, "stream", 1, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.Stream")
    _add_field(exec_data, "chunk", 2, _F.TYPE_BYTES)

    # LogsRequest
    logs_req = f.message_type.add()
    logs_req.name = "LogsRequest"
    _add_field(logs_req, "since", 1, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")
    _add_field(logs_req, "follow", 2, _F.TYPE_BOOL)

    # PortClientFrame
    port_client = f.message_type.add()
    port_client.name = "PortClientFrame"
    port_client.oneof_decl.add().name = "frame"
    _add_field(port_client, "open", 1, _F.TYPE_UINT32, oneof_index=0)
    _add_field(port_client, "data", 2, _F.TYPE_BYTES, oneof_index=0)
    _add_field(port_client, "eof", 3, _F.TYPE_BOOL, oneof_index=0)

    # PortServerFrame
    port_server = f.message_type.add()
    port_server.name = "PortServerFrame"
    port_server.oneof_decl.add().name = "frame"
    _add_field(port_server, "data", 1, _F.TYPE_BYTES, oneof_index=0)
    _add_field(port_server, "eof", 2, _F.TYPE_BOOL, oneof_index=0)

    # WaitReason
    _add_enum(
        f,
        "WaitReason",
        (
            ("WAIT_REASON_UNSPECIFIED", 0),
            ("WAIT_REASON_JOB_SLOT", 1),
            ("WAIT_REASON_SHIP", 2),
        ),
    )

    # InvokeClientFrame
    invoke_client = f.message_type.add()
    invoke_client.name = "InvokeClientFrame"
    invoke_client.oneof_decl.add().name = "frame"
    _add_field(invoke_client, "start", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeStart", oneof_index=0)
    _add_field(invoke_client, "cancel", 2, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeCancel", oneof_index=0)
    _add_field(invoke_client, "upload", 3, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeUpload", oneof_index=0)

    invoke_cancel = f.message_type.add()
    invoke_cancel.name = "InvokeCancel"

    invoke_upload = f.message_type.add()
    invoke_upload.name = "InvokeUpload"
    _add_field(invoke_upload, "sha256", 1, _F.TYPE_BYTES)
    _add_field(invoke_upload, "size", 2, _F.TYPE_UINT64)

    invoke_upload_url = f.message_type.add()
    invoke_upload_url.name = "InvokeUploadUrl"
    _add_field(invoke_upload_url, "url", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.PresignedUrl")
    _add_field(invoke_upload_url, "args_ref", 2, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.BlobRef")

    invoke_start = f.message_type.add()
    invoke_start.name = "InvokeStart"
    invoke_start.oneof_decl.add().name = "payload"
    _add_field(invoke_start, "function_ref", 1, _F.TYPE_STRING)
    _add_field(invoke_start, "args", 2, _F.TYPE_BYTES, oneof_index=0)
    _add_field(invoke_start, "args_ref", 3, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.BlobRef", oneof_index=0)
    _add_field(invoke_start, "bundle_ref", 4, _F.TYPE_STRING)
    _add_field(invoke_start, "timeout_seconds", 5, _F.TYPE_UINT32)

    invoke_server = f.message_type.add()
    invoke_server.name = "InvokeServerFrame"
    invoke_server.oneof_decl.add().name = "frame"
    _add_field(invoke_server, "output", 1, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeChunk", oneof_index=0)
    _add_field(invoke_server, "result", 2, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeDone", oneof_index=0)
    _add_field(
        invoke_server, "upload", 3, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeUploadUrl", oneof_index=0
    )
    _add_field(invoke_server, "started", 4, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeRunning", oneof_index=0)
    _add_field(invoke_server, "queued", 5, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeQueued", oneof_index=0)

    invoke_running = f.message_type.add()
    invoke_running.name = "InvokeRunning"

    invoke_queued = f.message_type.add()
    invoke_queued.name = "InvokeQueued"
    _add_field(invoke_queued, "reason", 1, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.WaitReason")

    invoke_chunk = f.message_type.add()
    invoke_chunk.name = "InvokeChunk"
    _add_field(invoke_chunk, "stream", 1, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.Stream")
    _add_field(invoke_chunk, "chunk", 2, _F.TYPE_BYTES)

    invoke_done = f.message_type.add()
    invoke_done.name = "InvokeDone"
    invoke_done.oneof_decl.add().name = "payload"
    _add_field(invoke_done, "result", 1, _F.TYPE_BYTES, oneof_index=0)
    _add_field(invoke_done, "result_ref", 2, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.BlobRef", oneof_index=0)
    _add_field(invoke_done, "error", 3, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.InvokeError")
    _add_field(invoke_done, "code", 4, _F.TYPE_ENUM, type_name=".hedra.sandbox.v1.ErrorCode")
    _add_field(invoke_done, "result_url", 5, _F.TYPE_MESSAGE, type_name=".hedra.sandbox.v1.PresignedUrl")

    # FsWriteChunk (hedra-compute#1486)
    fs_write_chunk = f.message_type.add()
    fs_write_chunk.name = "FsWriteChunk"
    fs_write_chunk.oneof_decl.add().name = "frame"
    _add_field(
        fs_write_chunk,
        "header",
        1,
        _F.TYPE_MESSAGE,
        type_name=".hedra.sandbox.v1.FsWriteHeader",
        oneof_index=0,
    )
    _add_field(fs_write_chunk, "data", 2, _F.TYPE_BYTES, oneof_index=0)

    return _POOL.AddSerializedFile(f.SerializeToString())


_BLOB_FILE = _build_blob_file()
_ERRORS_FILE = _build_errors_file()
_AGENT_FILE = _build_agent_file()
_SESSION_FILE = _build_session_file()


def _msg(name: str) -> Any:
    return message_factory.GetMessageClass(_POOL.FindMessageTypeByName(f"hedra.sandbox.v1.{name}"))


# Enums (wire integers)
STREAM_UNSPECIFIED = 0
STREAM_STDOUT = 1
STREAM_STDERR = 2

WAIT_REASON_UNSPECIFIED = 0
WAIT_REASON_JOB_SLOT = 1
WAIT_REASON_SHIP = 2

ERROR_CODE_UNSPECIFIED = 0
ERROR_CODE_INVALID_MANIFEST = 1
ERROR_CODE_INVALID_ARGUMENT = 2
ERROR_CODE_UNAUTHENTICATED = 3
ERROR_CODE_PERMISSION_DENIED = 4
ERROR_CODE_NOT_FOUND = 5
ERROR_CODE_CONFLICT = 6
ERROR_CODE_SANDBOX_NOT_READY = 7
ERROR_CODE_RUNNER_NOT_ATTACHED = 8
ERROR_CODE_QUOTA_EXCEEDED = 9
ERROR_CODE_RATE_LIMITED = 10
ERROR_CODE_PAYLOAD_TOO_LARGE = 11
ERROR_CODE_SANDBOX_DISCONNECTED = 12
ERROR_CODE_POOL_UNAVAILABLE = 13
ERROR_CODE_TIMEOUT = 14
ERROR_CODE_CANCELLED = 15
ERROR_CODE_INTERNAL = 16
ERROR_CODE_BROKER_UNAVAILABLE = 17
ERROR_CODE_FILE_TOO_LARGE = 21
ERROR_CODE_UNSUPPORTED = 22

FS_FILE_TYPE_UNSPECIFIED = 0
FS_FILE_TYPE_FILE = 1
FS_FILE_TYPE_DIRECTORY = 2
FS_FILE_TYPE_SYMLINK = 3
FS_FILE_TYPE_OTHER = 4

FS_WATCH_EVENT_TYPE_UNSPECIFIED = 0
FS_WATCH_EVENT_TYPE_CREATE = 1
FS_WATCH_EVENT_TYPE_MODIFY = 2
FS_WATCH_EVENT_TYPE_DELETE = 3
FS_WATCH_EVENT_TYPE_RENAME = 4
FS_WATCH_EVENT_TYPE_OVERFLOW = 5

# Messages
BlobRef = _msg("BlobRef")
PresignedUrl = _msg("PresignedUrl")
InvokeError = _msg("InvokeError")
LogChunk = _msg("LogChunk")

ExecClientFrame = _msg("ExecClientFrame")
ExecStart = _msg("ExecStart")
ExecResize = _msg("ExecResize")
ExecServerFrame = _msg("ExecServerFrame")
ExecData = _msg("ExecData")
LogsRequest = _msg("LogsRequest")
PortClientFrame = _msg("PortClientFrame")
PortServerFrame = _msg("PortServerFrame")

InvokeClientFrame = _msg("InvokeClientFrame")
InvokeCancel = _msg("InvokeCancel")
InvokeUpload = _msg("InvokeUpload")
InvokeUploadUrl = _msg("InvokeUploadUrl")
InvokeStart = _msg("InvokeStart")
InvokeServerFrame = _msg("InvokeServerFrame")
InvokeRunning = _msg("InvokeRunning")
InvokeQueued = _msg("InvokeQueued")
InvokeChunk = _msg("InvokeChunk")
InvokeDone = _msg("InvokeDone")

FsFileInfo = _msg("FsFileInfo")
FsStatRequest = _msg("FsStatRequest")
FsStatResponse = _msg("FsStatResponse")
FsListRequest = _msg("FsListRequest")
FsListChunk = _msg("FsListChunk")
FsReadRequest = _msg("FsReadRequest")
FsReadChunk = _msg("FsReadChunk")
FsWriteHeader = _msg("FsWriteHeader")
FsWriteChunk = _msg("FsWriteChunk")
FsWriteResponse = _msg("FsWriteResponse")
FsMkdirRequest = _msg("FsMkdirRequest")
FsMkdirResponse = _msg("FsMkdirResponse")
FsRemoveRequest = _msg("FsRemoveRequest")
FsRemoveResponse = _msg("FsRemoveResponse")
FsRenameRequest = _msg("FsRenameRequest")
FsRenameResponse = _msg("FsRenameResponse")
FsWatchRequest = _msg("FsWatchRequest")
FsWatchEvent = _msg("FsWatchEvent")

__all__ = [
    "BlobRef",
    "ERROR_CODE_BROKER_UNAVAILABLE",
    "ERROR_CODE_CANCELLED",
    "ERROR_CODE_CONFLICT",
    "ERROR_CODE_FILE_TOO_LARGE",
    "ERROR_CODE_INTERNAL",
    "ERROR_CODE_INVALID_ARGUMENT",
    "ERROR_CODE_INVALID_MANIFEST",
    "ERROR_CODE_NOT_FOUND",
    "ERROR_CODE_PAYLOAD_TOO_LARGE",
    "ERROR_CODE_PERMISSION_DENIED",
    "ERROR_CODE_POOL_UNAVAILABLE",
    "ERROR_CODE_QUOTA_EXCEEDED",
    "ERROR_CODE_RATE_LIMITED",
    "ERROR_CODE_RUNNER_NOT_ATTACHED",
    "ERROR_CODE_SANDBOX_DISCONNECTED",
    "ERROR_CODE_SANDBOX_NOT_READY",
    "ERROR_CODE_TIMEOUT",
    "ERROR_CODE_UNAUTHENTICATED",
    "ERROR_CODE_UNSPECIFIED",
    "ERROR_CODE_UNSUPPORTED",
    "ExecClientFrame",
    "ExecData",
    "ExecResize",
    "ExecServerFrame",
    "ExecStart",
    "FS_FILE_TYPE_DIRECTORY",
    "FS_FILE_TYPE_FILE",
    "FS_FILE_TYPE_OTHER",
    "FS_FILE_TYPE_SYMLINK",
    "FS_FILE_TYPE_UNSPECIFIED",
    "FS_WATCH_EVENT_TYPE_CREATE",
    "FS_WATCH_EVENT_TYPE_DELETE",
    "FS_WATCH_EVENT_TYPE_MODIFY",
    "FS_WATCH_EVENT_TYPE_OVERFLOW",
    "FS_WATCH_EVENT_TYPE_RENAME",
    "FS_WATCH_EVENT_TYPE_UNSPECIFIED",
    "FsFileInfo",
    "FsListChunk",
    "FsListRequest",
    "FsMkdirRequest",
    "FsMkdirResponse",
    "FsReadChunk",
    "FsReadRequest",
    "FsRemoveRequest",
    "FsRemoveResponse",
    "FsRenameRequest",
    "FsRenameResponse",
    "FsStatRequest",
    "FsStatResponse",
    "FsWatchEvent",
    "FsWatchRequest",
    "FsWriteChunk",
    "FsWriteHeader",
    "FsWriteResponse",
    "InvokeCancel",
    "InvokeChunk",
    "InvokeClientFrame",
    "InvokeDone",
    "InvokeError",
    "InvokeQueued",
    "InvokeRunning",
    "InvokeServerFrame",
    "InvokeStart",
    "InvokeUpload",
    "InvokeUploadUrl",
    "LogChunk",
    "LogsRequest",
    "PortClientFrame",
    "PortServerFrame",
    "PresignedUrl",
    "STREAM_STDERR",
    "STREAM_STDOUT",
    "STREAM_UNSPECIFIED",
    "WAIT_REASON_JOB_SLOT",
    "WAIT_REASON_SHIP",
    "WAIT_REASON_UNSPECIFIED",
]
