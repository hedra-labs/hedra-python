"""Regression tests for sandbox tar/gzip/link safety, blob fallback, create ownership, and stream reliability."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gzip
import http.server
import io
import json
import logging
import os
import queue
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zlib
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, get_type_hints

import grpc  # type: ignore[import-untyped]
import grpc.aio  # type: ignore[import-untyped]
import httpx
import pytest

from hedra import AsyncHedra, SyncSandbox
from hedra.core.request_options import RequestOptions
from hedra.sandbox_stream import sandbox as sandbox_mod
from hedra.sandbox_stream import stream as stream_mod
from hedra.sandbox_stream._proto import session_pb2, session_pb2_grpc, status_pb2
from hedra.sandbox_stream.errors import SandboxStreamError
from hedra.sandbox_stream.sandbox import AsyncSandbox
from hedra.sandbox_stream.session import AsyncSandboxSessionManager, SessionCredentials
from hedra.sandbox_stream.stream import (
    AsyncSandboxStream,
    _AutoGunzipDecoder,
    _extract_tar,
    _QueueReader,
)


def _make_tar_bytes(builder: Any, *, format: int = tarfile.DEFAULT_FORMAT) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=format) as tf:
        builder(tf)
    return buf.getvalue()


def _make_queue_reader(payload: bytes) -> _QueueReader:
    q: queue.Queue[bytes | stream_mod._StreamEnded | None] = queue.Queue()
    q.put(payload)
    q.put(None)
    return _QueueReader(q)


def _rpc_error(code: grpc.StatusCode, details: str = "") -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(
        code=code,
        initial_metadata=grpc.aio.Metadata(),
        trailing_metadata=grpc.aio.Metadata(),
        details=details,
    )


# ------------------------------------------------------------------ Gzip & tar extraction safety


def test_auto_gunzip_decoder_streams_bounded_chunks_for_high_expansion() -> None:
    raw = b"\x00" * (512 * 1024)
    compressed = gzip.compress(raw, compresslevel=9)
    assert len(compressed) < 4096

    dec = _AutoGunzipDecoder()
    chunks = list(dec.iter_feed(compressed))
    chunks.extend(dec.iter_finish())

    assert len(chunks) >= 8
    assert all(len(c) <= 65536 for c in chunks)
    assert b"".join(chunks) == raw
    assert dec.tar_bytes == len(raw)
    assert dec.wire_bytes == len(compressed)


def test_auto_gunzip_decoder_bounds_multi_member_nul_padded_and_raw_chunks() -> None:
    p1 = b"A" * 4000
    p2 = b"B" * 4000
    combined = gzip.compress(p1) + gzip.compress(p2) + (b"\x00" * 2048)

    dec = _AutoGunzipDecoder(max_chunk_size=1024)
    chunks: list[bytes] = []
    # Split header across two 1-byte chunks to exercise pending header accumulation.
    chunks.extend(dec.iter_feed(combined[:1]))
    chunks.extend(dec.iter_feed(combined[1:]))
    chunks.extend(dec.iter_finish())
    assert all(len(c) <= 1024 for c in chunks)
    assert b"".join(chunks) == p1 + p2

    raw_dec = _AutoGunzipDecoder(max_chunk_size=1024)
    raw_chunks = list(raw_dec.iter_feed(b"R" * 3500))
    raw_chunks.extend(raw_dec.iter_finish())
    assert all(len(c) <= 1024 for c in raw_chunks)
    assert b"".join(raw_chunks) == b"R" * 3500


def test_auto_gunzip_decoder_iter_finish_guards_zero_progress_tail() -> None:
    class _StuckDecomp:
        eof = False
        unused_data = b""
        unconsumed_tail = b"stuck"

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            return b""

        def flush(self) -> bytes:
            return b""

    dec = _AutoGunzipDecoder(max_chunk_size=64)
    dec._mode = "gzip"
    dec._decomp = _StuckDecomp()
    with pytest.raises(zlib.error, match="truncated gzip stream"):
        list(dec.iter_finish())


def test_extract_tar_rejects_nested_compressed_stream() -> None:
    inner = _make_tar_bytes(
        lambda tf: tf.addfile(tarfile.TarInfo("pkg/a.txt"), io.BytesIO(b"")),
    )
    gz_tar = gzip.compress(inner)
    dest = Path(os.path.abspath(os.curdir))  # not written to
    with pytest.raises(SandboxStreamError) as exc_info:
        _extract_tar(_make_queue_reader(gz_tar), str(dest), "pkg", "pkg", umask=0o022)
    assert exc_info.value.code == "internal"
    assert "corrupt tar stream" in exc_info.value.message


def test_extract_tar_enforces_byte_cap_including_sparse_files_and_member_cap(tmp_path: Path) -> None:
    # 0. Defaults are unlimited (None), and invalid/non-int/negative/bool limits raise ValueError.
    assert stream_mod._MAX_EXTRACT_BYTES is None
    assert stream_mod._MAX_EXTRACT_MEMBERS is None
    for bad_val in (-1, True, False, "100", 1.5, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="max_bytes"):
            _extract_tar(
                _make_queue_reader(b""),
                str(tmp_path),
                "pkg",
                "pkg",
                umask=0o022,
                max_bytes=bad_val,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="max_members"):
            _extract_tar(
                _make_queue_reader(b""),
                str(tmp_path),
                "pkg",
                "pkg",
                umask=0o022,
                max_members=bad_val,  # type: ignore[arg-type]
            )

    # 1. Regular file exceeding max_bytes is rejected and unlinked.
    def add_big(tf: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("pkg/big.bin")
        info.size = 2048
        tf.addfile(info, io.BytesIO(b"x" * 2048))

    big_tar = _make_tar_bytes(add_big)
    dest1 = tmp_path / "cap_regular"
    dest1.mkdir()
    with pytest.raises(SandboxStreamError) as err1:
        _extract_tar(_make_queue_reader(big_tar), str(dest1), "pkg", "pkg", umask=0o022, max_bytes=1024)
    assert err1.value.code == "resource_exhausted"
    assert not (dest1 / "pkg" / "big.bin").exists()

    # 2. Sparse file exceeding max_bytes is caught by actual written bytes in the copy loop.
    sparse_buf = io.BytesIO()
    with tarfile.open(fileobj=sparse_buf, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("pkg/sparse.bin")
        info.pax_headers = {"GNU.sparse.map": "0,0", "GNU.sparse.size": str(256 * 1024)}
        tf.addfile(info)
    dest2 = tmp_path / "cap_sparse"
    dest2.mkdir()
    with pytest.raises(SandboxStreamError) as err2:
        _extract_tar(
            _make_queue_reader(sparse_buf.getvalue()),
            str(dest2),
            "pkg",
            "pkg",
            umask=0o022,
            max_bytes=16384,
        )
    assert err2.value.code == "resource_exhausted"
    assert not (dest2 / "pkg" / "sparse.bin").exists()

    # 3. Member count cap is enforced.
    def add_five(tf: tarfile.TarFile) -> None:
        for idx in range(5):
            ti = tarfile.TarInfo(f"pkg/f{idx}.txt")
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"a"))

    many_tar = _make_tar_bytes(add_five)
    dest3 = tmp_path / "cap_members"
    dest3.mkdir()
    with pytest.raises(SandboxStreamError) as err3:
        _extract_tar(_make_queue_reader(many_tar), str(dest3), "pkg", "pkg", umask=0o022, max_members=3)
    assert err3.value.code == "resource_exhausted"


async def test_cp_from_and_blob_cp_from_abort_gzip_tar_bomb_early(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def build_bomb(tf: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("pkg/zeros.bin")
        data = b"\x00" * (1 << 20)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    gz_bomb = gzip.compress(_make_tar_bytes(build_bomb), compresslevel=9)

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-bomb",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_bomb")

    async def fake_exec(argv: Any, *, on_stdout: Any = None, on_stderr: Any = None, **kwargs: Any) -> Any:
        assert on_stdout is not None
        await on_stdout(gz_bomb)
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = fake_exec  # type: ignore[method-assign]
    dest_stream = tmp_path / "stream_bomb"
    with pytest.raises(SandboxStreamError) as err_stream:
        await stream.cp_from("/pkg", dest_stream, compress=True, max_bytes=16384)
    assert err_stream.value.code == "resource_exhausted"
    assert not (dest_stream / "zeros.bin").exists()

    # Default unlimited (max_bytes=None, max_members=None) extracts the 1 MiB file cleanly.
    dest_unlim = tmp_path / "stream_unlimited"
    await stream.cp_from("/pkg", dest_unlim, compress=True)
    assert (dest_unlim / "zeros.bin").stat().st_size == (1 << 20)

    # Same bomb via sb.cp_from(..., use_blob_transfer=True, max_bytes=16384) and max_members=0
    real_async_client = httpx.AsyncClient

    class _BombStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield gz_bomb

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            return httpx.Response(
                201,
                json={"upload_url": "https://blob.test/up", "download_url": "https://blob.test/down"},
            )
        if request.url.host == "blob.test":
            return httpx.Response(200, stream=_BombStream())
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=real_async_client(transport=httpx.MockTransport(handler)),
    )
    sb = AsyncSandbox(client, {"id": "sb_blob_bomb", "name": "b", "status": "active"})

    async def fake_push_exec(*args: Any, **kwargs: Any) -> Any:
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    sb._stream = stream
    stream.exec = fake_push_exec  # type: ignore[method-assign]

    def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_client)
    dest_blob = tmp_path / "blob_bomb"
    with pytest.raises(SandboxStreamError) as err_blob:
        await sb.cp_from("/pkg", dest_blob, use_blob_transfer=True, max_bytes=16384)
    assert err_blob.value.code == "resource_exhausted"
    assert not (dest_blob / "zeros.bin").exists()

    dest_blob_mem = tmp_path / "blob_bomb_members"
    with pytest.raises(SandboxStreamError) as err_blob_mem:
        await sb.download("/pkg", dest_blob_mem, use_blob_transfer=True, max_members=0)
    assert err_blob_mem.value.code == "resource_exhausted"
    assert not (dest_blob_mem / "zeros.bin").exists()


def test_extract_tar_hardlink_safety_no_host_files_no_dir_creation_windows_and_lstat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Pre-existing host file inside dest_root cannot be hardlinked by the archive.
    dest1 = tmp_path / "host_file"
    (dest1 / "pkg").mkdir(parents=True)
    host_secret = dest1 / "pkg" / "existing.txt"
    host_secret.write_text("host-secret", encoding="utf-8")

    def link_to_host(tf: tarfile.TarFile) -> None:
        lnk = tarfile.TarInfo("pkg/stolen.txt")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg/existing.txt"
        tf.addfile(lnk)

    with pytest.raises(SandboxStreamError) as err1:
        _extract_tar(_make_queue_reader(_make_tar_bytes(link_to_host)), str(dest1), "pkg", "pkg", umask=0o022)
    assert err1.value.code == "invalid_argument"
    assert not (dest1 / "pkg" / "stolen.txt").exists()

    # 2. Hardlink to a missing nested path must NOT create intermediate 0o700 directories on disk.
    dest2 = tmp_path / "no_mkdir"
    dest2.mkdir()

    def link_to_missing_nested(tf: tarfile.TarFile) -> None:
        lnk = tarfile.TarInfo("pkg/badlink")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg/ghost_a/ghost_b/target.txt"
        tf.addfile(lnk)

    with pytest.raises(SandboxStreamError) as err2:
        _extract_tar(
            _make_queue_reader(_make_tar_bytes(link_to_missing_nested)),
            str(dest2),
            "pkg",
            "pkg",
            umask=0o022,
        )
    assert err2.value.code == "invalid_argument"
    assert not (dest2 / "pkg" / "ghost_a").exists()

    # 3. Overwriting an extracted file with a symlink discards it from extracted_files.
    dest3 = tmp_path / "overwrite_discard"
    dest3.mkdir()

    def overwrite_then_link(tf: tarfile.TarFile) -> None:
        f1 = tarfile.TarInfo("pkg/a.txt")
        f1.size = 3
        tf.addfile(f1, io.BytesIO(b"old"))
        f2 = tarfile.TarInfo("pkg/real.txt")
        f2.size = 3
        tf.addfile(f2, io.BytesIO(b"new"))
        sym = tarfile.TarInfo("pkg/a.txt")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "real.txt"
        tf.addfile(sym)
        lnk = tarfile.TarInfo("pkg/b.txt")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg/a.txt"
        tf.addfile(lnk)

    _extract_tar(_make_queue_reader(_make_tar_bytes(overwrite_then_link)), str(dest3), "pkg", "pkg", umask=0o022)
    assert (dest3 / "pkg" / "b.txt").is_symlink()
    assert os.readlink(dest3 / "pkg" / "b.txt") == "real.txt"

    # 4. Windows fallback (os.link not in os.supports_follow_symlinks) calls os.link without follow_symlinks.
    dest4 = tmp_path / "windows_link"
    dest4.mkdir()
    link_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_link = os.link

    def spy_link(*args: Any, **kwargs: Any) -> None:
        link_calls.append((args, kwargs))
        real_link(*args, **kwargs)

    def regular_and_hardlink(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/orig.txt")
        f.size = 2
        tf.addfile(f, io.BytesIO(b"ok"))
        lnk = tarfile.TarInfo("pkg/dup.txt")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg/orig.txt"
        tf.addfile(lnk)

    monkeypatch.setattr(os, "supports_follow_symlinks", set())
    monkeypatch.setattr(os, "link", spy_link)
    _extract_tar(_make_queue_reader(_make_tar_bytes(regular_and_hardlink)), str(dest4), "pkg", "pkg", umask=0o022)
    assert len(link_calls) == 1
    assert "follow_symlinks" not in link_calls[0][1]
    assert (dest4 / "pkg" / "dup.txt").read_bytes() == b"ok"
    monkeypatch.undo()

    # 5. OSError classification uses lstat (not os.path.isdir which follows symlinks).
    dest5 = tmp_path / "lstat_classify"
    dest5.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()

    def swapped_symlink_eperm(src: str, dst: str, **kwargs: Any) -> None:
        os.unlink(src)
        os.symlink(str(outside_dir), src)
        raise OSError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(os, "link", swapped_symlink_eperm)
    with pytest.raises(SandboxStreamError) as err5:
        _extract_tar(_make_queue_reader(_make_tar_bytes(regular_and_hardlink)), str(dest5), "pkg", "pkg", umask=0o022)
    assert err5.value.code == "invalid_argument"
    assert "not linkable" in err5.value.message
    assert "a directory" not in err5.value.message


def test_extract_tar_symlink_validation_skips_unsafe_and_completes_copy(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_targets = [
        ("pkg/nul_link", "foo\x00bar"),
        ("pkg/abs_link", "/usr/bin/python3"),
        ("pkg/esc_link", "../outside.txt"),
        ("pkg/sub/esc_link", "../../blobs/sha256_abc"),
        ("pkg/self_link", "self_link"),
        ("pkg/overlong_link", "a/" * 2500 + "end"),
    ]
    for member_name, target_text in bad_targets:
        caplog.clear()
        dest = tmp_path / f"bad_{member_name.replace('/', '_')}"
        dest.mkdir()

        def build(tf: tarfile.TarFile, mname: str = member_name, ltarget: str = target_text) -> None:
            ok_file = tarfile.TarInfo("pkg/keep.txt")
            ok_file.size = 4
            tf.addfile(ok_file, io.BytesIO(b"keep"))
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            if "\x00" in ltarget or len(ltarget) > 100:
                sym.pax_headers = {"linkpath": ltarget}
            else:
                sym.linkname = ltarget
            tf.addfile(sym)

        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(
                _make_queue_reader(_make_tar_bytes(build, format=tarfile.PAX_FORMAT)),
                str(dest),
                "pkg",
                "pkg",
                umask=0o022,
            )
        assert (dest / "pkg" / "keep.txt").read_bytes() == b"keep"
        assert not (dest / member_name).exists() and not (dest / member_name).is_symlink()
        assert any("skipping unsafe symlink" in r.message for r in caplog.records), (
            f"expected warning for {member_name}"
        )

    # Hardlink to a valid nested symlink whose relative target escapes at the shallower hardlink location:
    # the valid nested symlink succeeds while the escaping hardlink copy is skipped with a warning.
    caplog.clear()
    dest_hard = tmp_path / "hard_sym_escape"
    dest_hard.mkdir()

    def build_hard_escape(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/ok.txt")
        f.size = 2
        tf.addfile(f, io.BytesIO(b"ok"))
        sym = tarfile.TarInfo("pkg/sub/s")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../ok.txt"
        tf.addfile(sym)
        hard = tarfile.TarInfo("pkg/h")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "pkg/sub/s"
        tf.addfile(hard)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_hard_escape)), str(dest_hard), "pkg", "pkg", umask=0o022)
    assert (dest_hard / "pkg" / "sub" / "s").is_symlink()
    assert (dest_hard / "pkg" / "sub" / "s").read_bytes() == b"ok"
    assert not (dest_hard / "pkg" / "h").is_symlink()
    assert any("skipping unsafe symlink" in r.message for r in caplog.records)

    # Valid internal relative symlink succeeds without warnings.
    caplog.clear()
    dest_ok = tmp_path / "valid_sym"
    dest_ok.mkdir()

    def build_ok(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/ok.txt")
        f.size = 2
        tf.addfile(f, io.BytesIO(b"hi"))
        sym = tarfile.TarInfo("pkg/sub/link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../ok.txt"
        tf.addfile(sym)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_ok)), str(dest_ok), "pkg", "pkg", umask=0o022)
    assert (dest_ok / "pkg" / "sub" / "link").is_symlink()
    assert (dest_ok / "pkg" / "sub" / "link").read_bytes() == b"hi"
    assert caplog.records == []


def test_extract_tar_skips_symlink_chain_preexisting_cycle_and_preserves_preexisting_on_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("host-secret", encoding="utf-8")

    # 1. Two-member symlink-chain escape (both member orders):
    #    pkg/a/s1 -> .. (safe) and pkg/s2 -> a/s1/../../outside.txt (unsafe -> skipped).
    for order_name, reverse_members in (("s1_then_s2", False), ("s2_then_s1", True)):
        caplog.clear()
        dest = tmp_path / f"chain_{order_name}"
        dest.mkdir()

        def build_chain(tf: tarfile.TarFile, rev: bool = reverse_members) -> None:
            f = tarfile.TarInfo("pkg/data.txt")
            f.size = 4
            tf.addfile(f, io.BytesIO(b"data"))
            entries = [("pkg/a/s1", ".."), ("pkg/s2", "a/s1/../../outside.txt")]
            if rev:
                entries.reverse()
            for mname, ltarget in entries:
                sym = tarfile.TarInfo(mname)
                sym.type = tarfile.SYMTYPE
                sym.linkname = ltarget
                tf.addfile(sym)

        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(_make_queue_reader(_make_tar_bytes(build_chain)), str(dest), "pkg", "pkg", umask=0o022)
        assert (dest / "pkg" / "data.txt").read_bytes() == b"data"
        assert (dest / "pkg" / "a" / "s1").is_symlink()
        assert not (dest / "pkg" / "s2").is_symlink()
        assert any("pkg/s2" in r.message for r in caplog.records)

    # 2a. Traversing a pre-existing relative symlink inside dest_root skips the escaping link
    #     while keeping the pre-existing link intact.
    caplog.clear()
    dest_pre_rel = tmp_path / "pre_rel"
    (dest_pre_rel / "pkg" / "a").mkdir(parents=True)
    os.symlink("..", dest_pre_rel / "pkg" / "a" / "s1")

    def build_via_pre_rel(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/ok.txt")
        f.size = 2
        tf.addfile(f, io.BytesIO(b"ok"))
        sym = tarfile.TarInfo("pkg/s2")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "a/s1/../../outside.txt"
        tf.addfile(sym)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(
            _make_queue_reader(_make_tar_bytes(build_via_pre_rel)),
            str(dest_pre_rel),
            "pkg",
            "pkg",
            umask=0o022,
        )
    assert (dest_pre_rel / "pkg" / "ok.txt").read_bytes() == b"ok"
    assert (dest_pre_rel / "pkg" / "a" / "s1").is_symlink()
    assert not (dest_pre_rel / "pkg" / "s2").is_symlink()
    assert any("skipping unsafe symlink" in r.message for r in caplog.records)

    # 2b. Traversing a pre-existing absolute symlink inside dest_root skips the escaping link.
    caplog.clear()
    dest_pre_abs = tmp_path / "pre_abs"
    (dest_pre_abs / "pkg").mkdir(parents=True)
    os.symlink(str(tmp_path), dest_pre_abs / "pkg" / "host_dir")

    def build_via_pre_abs(tf: tarfile.TarFile) -> None:
        sym = tarfile.TarInfo("pkg/escape")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "host_dir/outside.txt"
        tf.addfile(sym)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(
            _make_queue_reader(_make_tar_bytes(build_via_pre_abs)),
            str(dest_pre_abs),
            "pkg",
            "pkg",
            umask=0o022,
        )
    assert (dest_pre_abs / "pkg" / "host_dir").is_symlink()
    assert not (dest_pre_abs / "pkg" / "escape").is_symlink()
    assert any("skipping unsafe symlink" in r.message for r in caplog.records)

    # 3. Symlink cycle is skipped with warnings and still extracts regular files.
    caplog.clear()
    dest_cycle = tmp_path / "cycle"
    dest_cycle.mkdir()

    def build_cycle(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/file.txt")
        f.size = 3
        tf.addfile(f, io.BytesIO(b"yes"))
        for mname, ltarget in (("pkg/c1", "c2"), ("pkg/c2", "c1")):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_cycle)), str(dest_cycle), "pkg", "pkg", umask=0o022)
    assert (dest_cycle / "pkg" / "file.txt").read_bytes() == b"yes"
    assert not (dest_cycle / "pkg" / "c1").is_symlink()
    assert not (dest_cycle / "pkg" / "c2").is_symlink()
    assert len([r for r in caplog.records if "skipping unsafe symlink" in r.message]) == 2

    # 4. Post-materialization realpath check drops escaping link, keeps safe link,
    #    and restores any pre-existing symlink or regular file that predated the copy.
    caplog.clear()
    dest_rb = tmp_path / "rollback"
    (dest_rb / "pkg").mkdir(parents=True)
    os.symlink("pre_existing_target", dest_rb / "pkg" / "s2")
    pre_reg = dest_rb / "pkg" / "s3"
    pre_reg.write_bytes(b"original-regular-file")
    pre_reg.chmod(0o640)
    pre_reg_ino = pre_reg.lstat().st_ino

    def build_chain_rb(tf: tarfile.TarFile) -> None:
        for mname, ltarget in (
            ("pkg/a/s1", ".."),
            ("pkg/s2", "a/s1/../../outside.txt"),
            ("pkg/s3", "a/s1/../../outside.txt"),
        ):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    monkeypatch.setattr(stream_mod, "_resolve_pending_symlink_target", lambda *args, **kwargs: "")
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_chain_rb)), str(dest_rb), "pkg", "pkg", umask=0o022)
    assert (dest_rb / "pkg" / "a" / "s1").is_symlink()
    assert (dest_rb / "pkg" / "s2").is_symlink()
    assert os.readlink(dest_rb / "pkg" / "s2") == "pre_existing_target"
    assert not pre_reg.is_symlink()
    assert pre_reg.read_bytes() == b"original-regular-file"
    assert stat.S_IMODE(pre_reg.lstat().st_mode) == 0o640
    assert pre_reg.lstat().st_ino == pre_reg_ino
    assert not any(p.name.startswith(".hedra-link-bak.") for p in (dest_rb / "pkg").iterdir())
    assert any("dropping unsafe symlink" in r.message for r in caplog.records)
    monkeypatch.undo()

    # 5. Rollback on directory collision during symlink materialization restores pre-existing
    #    symlinks AND regular files without leaking backup temp files.
    dest_dir_col = tmp_path / "dir_collision_rb"
    (dest_dir_col / "pkg" / "existing_dir").mkdir(parents=True)
    os.symlink("keep_me", dest_dir_col / "pkg" / "pre_link")
    pre_reg_col = dest_dir_col / "pkg" / "pre_file"
    pre_reg_col.write_bytes(b"keep-file-bytes")
    pre_reg_col_ino = pre_reg_col.lstat().st_ino

    def build_dir_collision(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/ok.txt")
        f.size = 2
        tf.addfile(f, io.BytesIO(b"ok"))
        s1 = tarfile.TarInfo("pkg/pre_link")
        s1.type = tarfile.SYMTYPE
        s1.linkname = "ok.txt"
        tf.addfile(s1)
        s_reg = tarfile.TarInfo("pkg/pre_file")
        s_reg.type = tarfile.SYMTYPE
        s_reg.linkname = "ok.txt"
        tf.addfile(s_reg)
        s2 = tarfile.TarInfo("pkg/new_link")
        s2.type = tarfile.SYMTYPE
        s2.linkname = "ok.txt"
        tf.addfile(s2)
        s_bad = tarfile.TarInfo("pkg/existing_dir")
        s_bad.type = tarfile.SYMTYPE
        s_bad.linkname = "ok.txt"
        tf.addfile(s_bad)

    with pytest.raises(SandboxStreamError) as err_col:
        _extract_tar(
            _make_queue_reader(_make_tar_bytes(build_dir_collision)),
            str(dest_dir_col),
            "pkg",
            "pkg",
            umask=0o022,
        )
    assert err_col.value.code == "invalid_argument"
    assert (dest_dir_col / "pkg" / "pre_link").is_symlink()
    assert os.readlink(dest_dir_col / "pkg" / "pre_link") == "keep_me"
    assert not pre_reg_col.is_symlink()
    assert pre_reg_col.read_bytes() == b"keep-file-bytes"
    assert pre_reg_col.lstat().st_ino == pre_reg_col_ino
    assert not (dest_dir_col / "pkg" / "new_link").is_symlink()
    assert not any(p.name.startswith(".hedra-link-bak.") for p in (dest_dir_col / "pkg").iterdir())

    # 6. Valid 2-member internal symlink chain succeeds.
    dest_valid_chain = tmp_path / "valid_chain"
    dest_valid_chain.mkdir()

    def build_valid_chain(tf: tarfile.TarFile) -> None:
        f = tarfile.TarInfo("pkg/ok.txt")
        f.size = 4
        tf.addfile(f, io.BytesIO(b"safe"))
        s1 = tarfile.TarInfo("pkg/a/s1")
        s1.type = tarfile.SYMTYPE
        s1.linkname = ".."
        tf.addfile(s1)
        s2 = tarfile.TarInfo("pkg/b/s2")
        s2.type = tarfile.SYMTYPE
        s2.linkname = "../a/s1/ok.txt"
        tf.addfile(s2)

    _extract_tar(
        _make_queue_reader(_make_tar_bytes(build_valid_chain)),
        str(dest_valid_chain),
        "pkg",
        "pkg",
        umask=0o022,
    )
    assert (dest_valid_chain / "pkg" / "b" / "s2").is_symlink()
    assert (dest_valid_chain / "pkg" / "b" / "s2").read_bytes() == b"safe"


def test_extract_tar_rate_limits_skipped_symlink_warnings_and_docs_explain_behavior(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def build_many_unsafe(tf: tarfile.TarFile) -> None:
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        for idx in range(120):
            sym = tarfile.TarInfo(f"pkg/bad_{idx:03d}")
            sym.type = tarfile.SYMTYPE
            sym.linkname = f"/abs/target/{idx}"
            tf.addfile(sym)

    dest = tmp_path / "many_unsafe"
    dest.mkdir()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_many_unsafe)), str(dest), "pkg", "pkg", umask=0o022)

    assert (dest / "pkg" / "ok.txt").read_bytes() == b"ok"
    assert not (dest / "pkg" / "bad_000").is_symlink()
    individual = [r for r in caplog.records if "skipping unsafe symlink" in r.message]
    summary = [r for r in caplog.records if "skipped 120 unsafe symlinks in total" in r.message]
    assert len(individual) == stream_mod._MAX_SKIPPED_SYMLINK_WARNINGS == 5
    assert len(summary) == 1
    assert len(caplog.records) == 6

    for method in (
        AsyncSandbox.cp_from,
        SyncSandbox.cp_from,
        AsyncSandboxStream.cp_from,
        AsyncSandbox.download,
        SyncSandbox.download,
    ):
        doc = " ".join((method.__doc__ or "").split())
        assert "absolute" in doc
        assert ".." in doc
        assert "after a path name" in doc
        assert "4096" in doc
        assert "parent directory" in doc


async def test_sandbox_cp_from_omits_none_extract_limits_for_legacy_stream_doubles(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str | os.PathLike[str], bool]] = []

    class _LegacyStream:
        async def cp_from(
            self,
            remote_path: str,
            local_path: str | os.PathLike[str],
            *,
            compress: bool = True,
        ) -> None:
            calls.append((remote_path, local_path, compress))

    client = AsyncHedra(api_key="test-key")
    sb = AsyncSandbox(client, {"id": "sb_legacy_cp", "name": "l", "status": "active"})
    sb._stream = _LegacyStream()  # type: ignore[assignment]

    dest = tmp_path / "out.txt"
    await sb.cp_from("/work/out.txt", dest, compress=False)
    assert calls == [("/work/out.txt", dest, False)]

    with pytest.raises(TypeError):
        await sb.cp_from("/work/out.txt", dest, max_bytes=1024)


# ------------------------------------------------------------------ Blob transfer mid-stream & script safety


async def test_blob_cp_from_falls_back_mid_stream_without_nesting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_async_client = httpx.AsyncClient

    def build_two_files(tf: tarfile.TarFile) -> None:
        # Exceed 64 KiB so resp.aiter_bytes(65536) yields a first chunk before mid-stream failure.
        for fname, content in (("pkg/a.txt", b"a" * 80_000), ("pkg/b.txt", b"b" * 80_000)):
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))

    good_tar = _make_tar_bytes(build_two_files)

    # Incompressible payload ensures compressed stream exceeds 64 KiB so chunk 1 is yielded before truncation.
    random_payload = os.urandom(90_000)

    def build_random(tf: tarfile.TarFile) -> None:
        ti = tarfile.TarInfo("pkg/rand.bin")
        ti.size = len(random_payload)
        tf.addfile(ti, io.BytesIO(random_payload))

    random_tar = _make_tar_bytes(build_random)
    good_gz = gzip.compress(random_tar, compresslevel=1)
    assert len(good_gz) > 70_000

    async def make_sb(stream_cls: type[httpx.AsyncByteStream], fallback_tar: bytes) -> tuple[AsyncSandbox, list[bool]]:
        fallback_used: list[bool] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/transfers"):
                return httpx.Response(
                    201,
                    json={"upload_url": "https://blob-fb.test/up", "download_url": "https://blob-fb.test/down"},
                )
            if request.url.host == "blob-fb.test":
                return httpx.Response(200, stream=stream_cls())
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

        client = AsyncHedra(
            api_key="test-key",
            httpx_client=real_async_client(transport=httpx.MockTransport(handler)),
        )
        sb = AsyncSandbox(client, {"id": "sb_fb", "name": "fb", "status": "active"})

        async def mint(_sb: str, _rep: int) -> SessionCredentials:
            return SessionCredentials(
                token="tok",
                broker_url="127.0.0.1:1",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )

        stream = AsyncSandboxStream(AsyncSandboxSessionManager(mint, insecure=True), "sb_fb")

        async def fake_exec(argv: Any, *, on_stdout: Any = None, on_stderr: Any = None, **kwargs: Any) -> Any:
            if on_stdout is not None:
                fallback_used.append(True)
                await on_stdout(fallback_tar)
            return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

        stream.exec = fake_exec  # type: ignore[method-assign]
        sb._stream = stream

        def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", patched_client)
        return sb, fallback_used

    # 1. Pre-extraction HTTPError -> returns False and falls back cleanly.
    class _FailBeforeBytes(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            raise httpx.ReadError("connection reset before first byte")
            yield b""  # pragma: no cover

    sb1, _ = await make_sb(_FailBeforeBytes, good_tar)
    assert await sb1._try_blob_cp_from("/pkg", tmp_path / "pre_http") is False

    # 2. Pre-extraction zlib.error -> returns False.
    class _CorruptGzipHeader(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"\x1f\x8b\xff\xff\xff\xff"

    sb2, _ = await make_sb(_CorruptGzipHeader, good_tar)
    assert await sb2._try_blob_cp_from("/pkg", tmp_path / "pre_zlib") is False

    async def _wait_dir_created(path: Path) -> None:
        deadline = time.monotonic() + 5.0
        while not path.is_dir():
            assert time.monotonic() < deadline, f"extractor never created {path}"
            await asyncio.sleep(0.005)

    # 3. Mid-stream HTTPError AFTER destination dir was created -> falls back to gRPC WITHOUT nesting!
    dest_mid_http = tmp_path / "mid_http"

    class _FailMidStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield good_tar[:90_000]
            await _wait_dir_created(dest_mid_http)
            raise httpx.ReadError("connection dropped mid-stream")

    sb3, fb3 = await make_sb(_FailMidStream, good_tar)
    await sb3.cp_from("/pkg", dest_mid_http, compress=False, use_blob_transfer=True)
    assert fb3 == [True]
    assert (dest_mid_http / "a.txt").read_bytes() == b"a" * 80_000
    assert (dest_mid_http / "b.txt").read_bytes() == b"b" * 80_000
    assert not (dest_mid_http / "pkg").exists(), "mid-stream gRPC fallback must not nest into dest/pkg"

    # 4. Mid-stream zlib.error (truncated gzip AFTER bytes queued) -> falls back to gRPC WITHOUT nesting!
    dest_mid_zlib = tmp_path / "mid_zlib"

    class _TruncatedGzipMidStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield good_gz[:70_000]
            await _wait_dir_created(dest_mid_zlib)

    sb4, fb4 = await make_sb(_TruncatedGzipMidStream, random_tar)
    await sb4.cp_from("/pkg", dest_mid_zlib, compress=False, use_blob_transfer=True)
    assert fb4 == [True]
    assert (dest_mid_zlib / "rand.bin").read_bytes() == random_payload
    assert not (dest_mid_zlib / "pkg").exists(), "mid-stream gRPC fallback must not nest into dest/pkg"


def test_blob_pull_script_stages_new_mode_in_tmp_has_timeouts_and_rejects_bad_urls(tmp_path: Path) -> None:
    # 1. Verify timeout, signal traps, non-destructive staging, and protocol restriction flags on both scripts.
    assert "timeout=30" in sandbox_mod._BLOB_PULL_SCRIPT
    assert "timeout=300" in sandbox_mod._BLOB_PUSH_SCRIPT
    assert 'rm -rf -- "$1"' not in sandbox_mod._BLOB_PULL_SCRIPT
    assert "--connect-timeout 15 --speed-time 30 --speed-limit 1" in sandbox_mod._BLOB_PULL_SCRIPT
    assert "--connect-timeout 15 --speed-time 300 --speed-limit 1" in sandbox_mod._BLOB_PUSH_SCRIPT
    for script in (sandbox_mod._BLOB_PULL_SCRIPT, sandbox_mod._BLOB_PUSH_SCRIPT):
        assert "http://*|https://*" in script
        assert "--proto =http,https --proto-redir =http,https" in script
        for sig in ("HUP", "INT", "TERM", "EXIT"):
            assert sig in script

    # 2. Spin up a tiny local HTTP server serving both valid and truncated gzip tarballs.
    def build_same_name(tf: tarfile.TarFile) -> None:
        ti = tarfile.TarInfo("pkg/file.txt")
        data = b"hello-atomic"
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    def build_dot_merge(tf: tarfile.TarFile) -> None:
        ti = tarfile.TarInfo("inner.txt")
        data = b"dot-contents"
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    valid_same_gz = gzip.compress(_make_tar_bytes(build_same_name))
    valid_dot_gz = gzip.compress(_make_tar_bytes(build_dot_merge))
    truncated_gz = valid_same_gz[:20]

    routes = {
        "/valid-same": (200, valid_same_gz),
        "/valid-dot": (200, valid_dot_gz),
        "/truncated": (200, truncated_gz),
    }
    recorded_requests: list[tuple[str, str]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            recorded_requests.append(("GET", self.path))
            status, body = routes.get(self.path, (404, b"missing"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self) -> None:
            recorded_requests.append(("PUT", self.path))
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"

        # 2a. mode=new with $3 == $4 ("pkg" == "pkg") on truncated download leaves NO target or temp dir!
        parent1 = tmp_path / "p1"
        parent1.mkdir()
        target1 = parent1 / "pkg"
        env1 = {**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/truncated"}
        res1 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "pkg"],
            env=env1,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res1.returncode != 0
        assert not target1.exists()
        assert list(parent1.iterdir()) == []

        # 2b. mode=new with $3 == "." on truncated download leaves NO target or temp dir!
        parent2 = tmp_path / "p2"
        parent2.mkdir()
        target2 = parent2 / "newdir"
        env2 = {**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/truncated"}
        res2 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), ".", "newdir"],
            env=env2,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res2.returncode != 0
        assert not target2.exists()
        assert list(parent2.iterdir()) == []

        # 2c. mode=new with $3 == $4 on valid download succeeds and cleans up temp dir.
        env3 = {**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/valid-same"}
        res3 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "pkg"],
            env=env3,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res3.returncode == 0, res3.stderr
        assert (target1 / "file.txt").read_bytes() == b"hello-atomic"
        assert [p.name for p in parent1.iterdir()] == ["pkg"]

        # 2d. mode=new with $3 == "." on valid download succeeds and cleans up temp dir.
        env4 = {**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/valid-dot"}
        res4 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), ".", "newdir"],
            env=env4,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res4.returncode == 0, res4.stderr
        assert (target2 / "inner.txt").read_bytes() == b"dot-contents"
        assert [p.name for p in parent2.iterdir()] == ["newdir"]

        # 3. Transfer URLs with non-http(s)/uppercase scheme, whitespace, empty netloc, quote, backslash,
        #    or control chars are rejected with exit code 2 and ZERO server requests.
        assert sandbox_mod._is_safe_transfer_url(f"{base_url}/valid-same") is True
        assert sandbox_mod._is_safe_transfer_url("https://blob.test/ok?sig=1") is True
        for empty_or_bad in (
            "",
            "http://",
            "https:///only-path",
            "ftp://example.com/a",
            "HTTP://example.com/a",
            "HTTPS://example.com/a",
            " http://example.com/a",
            "http://example.com/a ",
            "http://a\x00b",
        ):
            assert sandbox_mod._is_safe_transfer_url(empty_or_bad) is False

        push_src = tmp_path / "push_src"
        push_src.mkdir()
        (push_src / "data.txt").write_text("payload", encoding="utf-8")

        recorded_requests.clear()
        for idx, bad_url in enumerate(
            (
                "file:///etc/passwd",
                f"HTTP://127.0.0.1:{port}/valid-same",
                f"HTTPS://127.0.0.1:{port}/valid-same",
                f" {base_url}/valid-same",
                f"{base_url}/valid-same ",
                f"{base_url}/valid-same\\",
                f"{base_url}/valid-same\\n",
                f'{base_url}/valid-same"\noutput = /tmp/pwn',
                f"{base_url}/valid-same\nfoo",
                f"{base_url}/valid-same\rbar",
                f"{base_url}/valid-same\x07bell",
                f"{base_url}/valid-same\tTab",
                f"{base_url}/valid-same\x1fsep",
                f"{base_url}/valid-same\x7fdel",
            )
        ):
            assert sandbox_mod._is_safe_transfer_url(bad_url) is False
            parent_bad = tmp_path / f"bad_{idx}"
            parent_bad.mkdir()
            target_bad = parent_bad / "pkg"
            res_pull = subprocess.run(
                ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target_bad), str(parent_bad), "pkg", "pkg"],
                env={**os.environ, "_HEDRA_TRANSFER_URL": bad_url},
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_pull.returncode == 2, f"expected exit 2 for pull bad_url={bad_url!r}, got {res_pull.returncode}"
            assert not target_bad.exists()

            res_push = subprocess.run(
                ["sh", "-c", sandbox_mod._BLOB_PUSH_SCRIPT, "cp", str(push_src), "data.txt"],
                env={**os.environ, "_HEDRA_TRANSFER_URL": bad_url},
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_push.returncode == 2, f"expected exit 2 for push bad_url={bad_url!r}, got {res_push.returncode}"

        assert recorded_requests == [], f"bad URLs must make zero server requests, saw {recorded_requests!r}"
    finally:
        server.shutdown()
        server.server_close()


def test_blob_pull_script_parallel_dir_race_merges_safely_and_cleans_up_on_sigterm(tmp_path: Path) -> None:
    def build_dir_tar(root: str, files: dict[str, bytes]) -> bytes:
        def _add(tf: tarfile.TarFile) -> None:
            for rel, content in files.items():
                name = rel if root == "." else f"{root}/{rel}"
                ti = tarfile.TarInfo(name)
                ti.size = len(content)
                tf.addfile(ti, io.BytesIO(content))

        return gzip.compress(_make_tar_bytes(_add))

    def build_file_tar(fname: str, content: bytes) -> bytes:
        def _add(tf: tarfile.TarFile) -> None:
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))

        return gzip.compress(_make_tar_bytes(_add))

    tar_pkg = build_dir_tar("pkg", {"from_upload_2.txt": b"upload-2", "victim_link": b"overwritten-safely"})
    tar_dot = build_dir_tar(
        ".", {"dot_upload_2.txt": b"dot-2", ".hidden_dot": b"dot-hidden", "victim_link": b"dot-safe"}
    )
    tar_file = build_file_tar("single.txt", b"single-file")

    fetch_started = threading.Event()
    release_fetch = threading.Event()
    sig_fetch_started = threading.Event()
    release_sig_fetch = threading.Event()

    payloads = {
        "/pkg": tar_pkg,
        "/dot": tar_dot,
        "/file": tar_file,
    }

    class _RaceHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/hang":
                sig_fetch_started.set()
                release_sig_fetch.wait(timeout=5.0)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            fetch_started.set()
            release_fetch.wait(timeout=5.0)
            body = payloads[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RaceHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"

        # 1. Named directory upload ($3="pkg") racing against newly-appearing 0700 target dir with existing file + symlink.
        outside_victim = tmp_path / "outside_victim.txt"
        outside_victim.write_text("DO-NOT-TOUCH", encoding="utf-8")
        parent1 = tmp_path / "race_pkg"
        parent1.mkdir()
        target1 = parent1 / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc1 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "dest"],
            env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/pkg"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert fetch_started.wait(timeout=5.0)
        # Concurrent upload finishes first and creates target1 (mode 0700) with its own file and a symlink to outside_victim.
        target1.mkdir(mode=0o700)
        target1.chmod(0o700)
        (target1 / "from_upload_1.txt").write_bytes(b"upload-1")
        os.symlink(str(outside_victim), target1 / "victim_link")
        release_fetch.set()
        _out1, err1 = proc1.communicate(timeout=10.0)
        assert proc1.returncode == 0, err1
        assert stat.S_IMODE(target1.stat().st_mode) == 0o700
        assert (target1 / "from_upload_1.txt").read_bytes() == b"upload-1"
        assert (target1 / "from_upload_2.txt").read_bytes() == b"upload-2"
        assert (target1 / "victim_link").read_bytes() == b"overwritten-safely"
        assert not (target1 / "victim_link").is_symlink()
        assert outside_victim.read_text(encoding="utf-8") == "DO-NOT-TOUCH"
        assert [p.name for p in parent1.iterdir()] == ["dest"]

        # 2. Dot-merge upload ($3=".") racing against newly-appearing 0700 target dir preserves 0700 mode.
        parent2 = tmp_path / "race_dot"
        parent2.mkdir()
        target2 = parent2 / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc2 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), ".", "dest"],
            env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/dot"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert fetch_started.wait(timeout=5.0)
        target2.mkdir(mode=0o700)
        target2.chmod(0o700)
        (target2 / "dot_upload_1.txt").write_bytes(b"dot-1")
        os.symlink(str(outside_victim), target2 / "victim_link")
        release_fetch.set()
        _out2, err2 = proc2.communicate(timeout=10.0)
        assert proc2.returncode == 0, err2
        assert stat.S_IMODE(target2.stat().st_mode) == 0o700
        assert (target2 / "dot_upload_1.txt").read_bytes() == b"dot-1"
        assert (target2 / "dot_upload_2.txt").read_bytes() == b"dot-2"
        assert outside_victim.read_text(encoding="utf-8") == "DO-NOT-TOUCH"
        assert [p.name for p in parent2.iterdir()] == ["dest"]

        # 2b. Non-GNU tar fallback (without --no-overwrite-dir) also preserves 0700 dir mode and dotfiles.
        real_tar = shutil.which("tar")
        assert real_tar is not None
        fake_bin = tmp_path / "tar_no_nod"
        fake_bin.mkdir()
        tar_wrap = fake_bin / "tar"
        tar_wrap.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "--no-overwrite-dir" ]; then exit 1; fi\n'
            "done\n"
            f'exec "{real_tar}" "$@"\n',
            encoding="utf-8",
        )
        tar_wrap.chmod(0o755)
        parent2b = tmp_path / "race_dot_busybox_tar"
        parent2b.mkdir()
        target2b = parent2b / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc2b = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2b), str(parent2b), ".", "dest"],
            env={
                **os.environ,
                "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "_HEDRA_TRANSFER_URL": f"{base_url}/dot",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert fetch_started.wait(timeout=5.0)
        target2b.mkdir(mode=0o700)
        target2b.chmod(0o700)
        (target2b / "existing_dot.txt").write_bytes(b"keep")
        release_fetch.set()
        _out2b, err2b = proc2b.communicate(timeout=10.0)
        assert proc2b.returncode == 0, err2b
        assert stat.S_IMODE(target2b.stat().st_mode) == 0o700
        assert (target2b / "existing_dot.txt").read_bytes() == b"keep"
        assert (target2b / "dot_upload_2.txt").read_bytes() == b"dot-2"
        assert (target2b / ".hidden_dot").read_bytes() == b"dot-hidden"
        assert [p.name for p in parent2b.iterdir()] == ["dest"]

        # 3. Single-file upload ($3="single.txt") racing against newly-appearing target dir merges file inside dir.
        parent3 = tmp_path / "race_file"
        parent3.mkdir()
        target3 = parent3 / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc3 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target3), str(parent3), "single.txt", "dest"],
            env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/file"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert fetch_started.wait(timeout=5.0)
        target3.mkdir()
        (target3 / "existing.txt").write_bytes(b"keep")
        release_fetch.set()
        _out3, err3 = proc3.communicate(timeout=10.0)
        assert proc3.returncode == 0, err3
        assert (target3 / "existing.txt").read_bytes() == b"keep"
        assert (target3 / "single.txt").read_bytes() == b"single-file"
        assert [p.name for p in parent3.iterdir()] == ["dest"]

        # 4. SIGTERM while staging in mode=new cleans up .hedra-cp.* temp dir even under dash.
        parent_sig = tmp_path / "sig_clean"
        parent_sig.mkdir()
        target_sig = parent_sig / "dest"
        sig_fetch_started.clear()
        release_sig_fetch.clear()
        proc_sig = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target_sig), str(parent_sig), "pkg", "dest"],
            env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}/hang"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        assert sig_fetch_started.wait(timeout=5.0)
        # Wait briefly to confirm .hedra-cp.* exists, then SIGTERM the process group.
        deadline = time.monotonic() + 2.0
        while not any(p.name.startswith(".hedra-cp.") for p in parent_sig.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        os.killpg(proc_sig.pid, signal.SIGTERM)
        release_sig_fetch.set()
        proc_sig.communicate(timeout=5.0)
        assert list(parent_sig.iterdir()) == [], (
            f"expected .hedra-cp.* cleanup on SIGTERM, found {list(parent_sig.iterdir())}"
        )
    finally:
        release_fetch.set()
        release_sig_fetch.set()
        server.shutdown()
        server.server_close()


def test_blob_pull_script_simultaneous_concurrent_uploads_never_nest(tmp_path: Path) -> None:
    """Two uploads released simultaneously into the same new directory merge without nesting."""

    def build_tar(root: str, fname: str, content: bytes) -> bytes:
        def _add(tf: tarfile.TarFile) -> None:
            member = fname if root == "." else f"{root}/{fname}"
            ti = tarfile.TarInfo(member)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))

        return gzip.compress(_make_tar_bytes(_add))

    payloads = {
        "/named-a": build_tar("data", "from_a.txt", b"alpha"),
        "/named-b": build_tar("data", "from_b.txt", b"beta"),
        "/dot-a": build_tar(".", "dot_a.txt", b"dot-alpha"),
        "/dot-b": build_tar(".", "dot_b.txt", b"dot-beta"),
    }
    barrier = threading.Barrier(2)

    class _BarrierHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = payloads[self.path]
            barrier.wait(timeout=5.0)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BarrierHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        for mode_label, top_name, path_a, path_b, file_a, file_b in (
            ("named", "data", "/named-a", "/named-b", "from_a.txt", "from_b.txt"),
            ("dot", ".", "/dot-a", "/dot-b", "dot_a.txt", "dot_b.txt"),
        ):
            for idx in range(8):
                barrier.reset()
                parent = tmp_path / f"sim_{mode_label}_{idx}"
                parent.mkdir()
                target = parent / "data"
                proc_a = subprocess.Popen(
                    ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target), str(parent), top_name, "data"],
                    env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}{path_a}"},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                proc_b = subprocess.Popen(
                    ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target), str(parent), top_name, "data"],
                    env={**os.environ, "_HEDRA_TRANSFER_URL": f"{base_url}{path_b}"},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                _out_a, err_a = proc_a.communicate(timeout=10.0)
                _out_b, err_b = proc_b.communicate(timeout=10.0)
                assert proc_a.returncode == 0, f"{mode_label} #{idx} proc_a failed: {err_a}"
                assert proc_b.returncode == 0, f"{mode_label} #{idx} proc_b failed: {err_b}"
                assert (target / file_a).is_file()
                assert (target / file_b).is_file()
                assert not (target / "data").exists(), f"{mode_label} #{idx} nested target/data!"
                assert not (target / "out").exists(), f"{mode_label} #{idx} nested target/out!"
                assert [p.name for p in parent.iterdir()] == ["data"]
    finally:
        barrier.abort()
        server.shutdown()
        server.server_close()


async def test_try_blob_cp_to_and_from_reject_unsafe_transfer_urls(tmp_path: Path) -> None:
    src_file = tmp_path / "data.bin"
    src_file.write_bytes(b"z" * 128)
    exec_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/transfers"):
            return httpx.Response(
                201,
                json={
                    "reused": True,
                    "upload_url": 'https://evil.test/up"\nheader = X:1',
                    "download_url": 'https://evil.test/down"\noutput = /tmp/x',
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sb = AsyncSandbox(client, {"id": "sb_badurl", "name": "bu", "status": "active"})

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    stream = AsyncSandboxStream(AsyncSandboxSessionManager(mint, insecure=True), "sb_badurl")

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:
        nonlocal exec_called
        exec_called = True
        return stream_mod.ExecResult(exit_code=0, stdout=b"", stderr=b"")

    stream.exec = fake_exec  # type: ignore[method-assign]
    sb._stream = stream

    assert await sb._try_blob_cp_to(src_file, "/work/data.bin", blob_threshold_bytes=64) is False
    assert await sb._try_blob_cp_from("/work/data.bin", tmp_path / "dl.bin") is False
    assert exec_called is False


# ------------------------------------------------------------------ AsyncSandbox._create cleanup ownership


async def test_create_wait_and_tunnel_failure_respects_cleanup_ownership(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stopped_ids: list[str] = []

    def make_handler(fail_stage: str) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path == "/v3/sandboxes/shared-name":
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
            if request.method == "POST" and path == "/v3/sandboxes":
                return httpx.Response(
                    201,
                    json={"id": "sb_own_1", "name": "shared-name", "status": "active", "instances": None},
                )
            if request.method == "GET" and path == "/v3/sandboxes/sb_own_1":
                if fail_stage == "wait":
                    return httpx.Response(
                        200,
                        json={
                            "id": "sb_own_1",
                            "name": "shared-name",
                            "status": "active",
                            "instances": [
                                {
                                    "replica": 0,
                                    "status": "failed",
                                    "restarting": False,
                                    "failure_reason": "image_pull_failed",
                                    "failure_message": "pull failed",
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": "sb_own_1",
                        "name": "shared-name",
                        "status": "active",
                        "instances": [{"replica": 0, "status": "running", "restarting": False}],
                    },
                )
            if request.method == "POST" and path == "/v3/sandboxes/sb_own_1/tunnels":
                return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "tunnel boom"}})
            if request.method == "POST" and path == "/v3/sandboxes/sb_own_1/stop":
                stopped_ids.append("sb_own_1")
                return httpx.Response(200, json={"id": "sb_own_1", "status": "stopping"})
            raise AssertionError(f"unexpected {request.method} {request.url}")

        return handler

    # 1. Caller-supplied idempotency_key + wait failure -> skips stop, logs WARNING, attaches sandbox_id.
    client1 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_handler("wait"))),
    )
    meta1: dict[str, Any] = {}
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):

        async def _run_wait() -> None:
            cur = asyncio.current_task()
            assert cur is not None
            setattr(cur, "_hedra_create_meta", meta1)
            await AsyncSandbox.create(
                client1,
                image="python:3.12-slim",
                name="shared-name",
                labels={"team": "infra"},
                idempotency_key="caller-key-1",
                poll_interval=0.01,
                probe_exec=False,
            )

        with pytest.raises(SandboxStreamError) as err1:
            await asyncio.create_task(_run_wait())

    assert stopped_ids == []
    assert err1.value.details.get("sandbox_id") == "sb_own_1"
    assert err1.value.details.get("idempotency_key") == "caller-key-1"
    assert meta1.get("sandbox_id") == "sb_own_1"
    assert any(
        "sb_own_1" in r.message
        and "caller-key-1" in r.message
        and "name=shared-name" in r.message
        and "labels=team=infra" in r.message
        for r in caplog.records
    )

    # 2. Caller-supplied idempotency_key + open_tunnel failure -> skips stop, logs WARNING, attaches sandbox_id.
    caplog.clear()
    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_handler("tunnel"))),
    )
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):
        with pytest.raises(SandboxStreamError) as err2:
            await AsyncSandbox.create(
                client2,
                image="python:3.12-slim",
                name="shared-name",
                labels={"env": "staging"},
                encrypted_ports=[8080],
                idempotency_key="caller-key-2",
                poll_interval=0.01,
                probe_exec=False,
            )
    assert stopped_ids == []
    assert err2.value.details.get("sandbox_id") == "sb_own_1"
    assert any(
        "sb_own_1" in r.message and "caller-key-2" in r.message and "labels=env=staging" in r.message
        for r in caplog.records
    )

    # 3a. create_if_not_exists without caller key + tunnel failure -> DOES stop the SDK-keyed 201 sandbox!
    caplog.clear()
    client3 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_handler("tunnel"))),
    )
    with pytest.raises(SandboxStreamError):
        await AsyncSandbox.create_if_not_exists(
            client3,
            "shared-name",
            image="python:3.12-slim",
            encrypted_ports=[8080],
            poll_interval=0.01,
            probe_exec=False,
        )
    assert stopped_ids == ["sb_own_1"]
    stopped_ids.clear()

    # 3b. create_if_not_exists WITH caller key + tunnel failure -> skips stop, logs WARNING, attaches sandbox_id.
    caplog.clear()
    client3b = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_handler("tunnel"))),
    )
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):
        with pytest.raises(SandboxStreamError) as err3b:
            await AsyncSandbox.create_if_not_exists(
                client3b,
                "shared-name",
                image="python:3.12-slim",
                encrypted_ports=[8080],
                idempotency_key="caller-key-3b",
                poll_interval=0.01,
                probe_exec=False,
            )
    assert stopped_ids == []
    assert err3b.value.details.get("sandbox_id") == "sb_own_1"
    assert any(
        "sb_own_1" in r.message and "caller-key-3b" in r.message and "name=shared-name" in r.message
        for r in caplog.records
    )

    # 4. Cancellation during wait with caller-supplied key attaches sandbox_id attribute + note and skips stop.
    wait_entered = asyncio.Event()

    async def slow_wait_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_own_cancel", "name": "cname", "status": "starting"})
        if request.method == "GET" and request.url.path == "/v3/sandboxes/sb_own_cancel":
            wait_entered.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"id": "sb_own_cancel", "status": "starting"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_own_cancel/stop":
            stopped_ids.append("sb_own_cancel")
            return httpx.Response(200, json={"id": "sb_own_cancel", "status": "stopping"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client4 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(slow_wait_handler)),
    )
    meta4: dict[str, Any] = {}
    caught_cancel: list[asyncio.CancelledError] = []

    async def _run_cancel() -> None:
        cur = asyncio.current_task()
        assert cur is not None
        setattr(cur, "_hedra_create_meta", meta4)
        try:
            await AsyncSandbox.create(
                client4,
                image="python:3.12-slim",
                idempotency_key="caller-key-cancel",
                probe_exec=False,
            )
        except asyncio.CancelledError as ce:
            caught_cancel.append(ce)
            raise

    t = asyncio.create_task(_run_cancel())
    await asyncio.wait_for(wait_entered.wait(), timeout=2.0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert stopped_ids == []
    assert meta4.get("sandbox_id") == "sb_own_cancel"
    assert caught_cancel and getattr(caught_cancel[0], "sandbox_id", None) == "sb_own_cancel"
    assert getattr(caught_cancel[0], "sandbox_name", None) == "cname"
    assert any(
        "sandbox_id=sb_own_cancel" in n and "sandbox_name=cname" in n
        for n in getattr(caught_cancel[0], "__notes__", [])
    )

    # 5. Server-assigned sandbox.name when caller omitted name is also recorded in SandboxStreamError.details.
    caplog.clear()
    client5 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_handler("wait"))),
    )
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.sandbox"):
        with pytest.raises(SandboxStreamError) as err5:
            await AsyncSandbox.create(
                client5,
                image="python:3.12-slim",
                idempotency_key="caller-key-server-name",
                poll_interval=0.01,
                probe_exec=False,
            )
    assert stopped_ids == []
    assert err5.value.details.get("sandbox_id") == "sb_own_1"
    assert err5.value.details.get("sandbox_name") == "shared-name"
    assert any("name=shared-name" in r.message for r in caplog.records)

    # 6. SyncSandbox.create docstring documents that caller-supplied idempotency_key disables auto-stop after 201.
    sync_doc = " ".join((SyncSandbox.create.__doc__ or "").split())
    assert "idempotency_key" in sync_doc and "201" in sync_doc and "automatic stop" in sync_doc


# ------------------------------------------------------------------ TTY auth retry & reconnect safety


async def test_tty_read_frames_retries_unauthenticated_once_before_frame_or_input() -> None:
    mints: list[str] = []
    seen_tokens: list[str] = []

    class _AuthOnceTTYServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            meta = dict(context.invocation_metadata())
            tok = str(meta.get("authorization") or "")
            seen_tokens.append(tok)
            await request_iterator.__anext__()
            if tok == "Bearer tok-1":
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale token")
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"recovered")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_AuthOnceTTYServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        tok = f"tok-{len(mints) + 1}"
        mints.append(tok)
        return SessionCredentials(
            token=tok,
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty_auth_retry")
    try:
        async with stream.exec_tty(["sh"]) as tty:
            out = b"".join([c async for c in tty.read_output()])
            assert out == b"recovered"
            assert tty.exit_code == 0
        assert seen_tokens == ["Bearer tok-1", "Bearer tok-2"]
        assert mints == ["tok-1", "tok-2"]
    finally:
        await mgr.aclose()
        await server.stop(0)


async def test_tty_read_frames_keeps_timeout_seconds_dropped_across_auth_retry() -> None:
    mints: list[str] = []
    seen_starts: list[tuple[str, int]] = []

    info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
    status = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="no timeout")
    detail = status.details.add()
    detail.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
    detail.value = info.SerializeToString()
    unsupported_trailers = (("grpc-status-details-bin", status.SerializeToString()),)

    class _UnsupportedThenUnauthTTYServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            meta = dict(context.invocation_metadata())
            tok = str(meta.get("authorization") or "")
            first = await request_iterator.__anext__()
            timeout_val = int(first.start.timeout_seconds)
            seen_starts.append((tok, timeout_val))
            if timeout_val != 0:
                context.set_trailing_metadata(unsupported_trailers)
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, "timeout_seconds unsupported")
            if tok == "Bearer tok-1":
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "token expired after drop")
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"ok-after-both")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_UnsupportedThenUnauthTTYServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        tok = f"tok-{len(mints) + 1}"
        mints.append(tok)
        return SessionCredentials(
            token=tok,
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty_drop_then_auth")
    try:
        async with stream.exec_tty(["sh"], timeout_seconds=15) as tty:
            out = b"".join([c async for c in tty.read_output()])
            assert out == b"ok-after-both"
            assert tty.exit_code == 0
        assert seen_starts == [
            ("Bearer tok-1", 15),
            ("Bearer tok-1", 0),
            ("Bearer tok-2", 0),
        ]
    finally:
        await mgr.aclose()
        await server.stop(0)


async def test_tty_auth_retry_bounds_token_mint_to_client_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mint_count = 0
    release_slow_mint = asyncio.Event()

    class _UnauthServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale token")
            yield  # pragma: no cover

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_UnauthServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_count
        mint_count += 1
        if mint_count == 2:
            await release_slow_mint.wait()
        return SessionCredentials(
            token=f"tok-{mint_count}",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    monkeypatch.setattr(stream_mod, "_client_exec_deadline", lambda t: t)
    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty_mint_deadline")
    try:
        t0 = time.monotonic()
        async with stream.exec_tty(["sh"], timeout=0.15) as tty:
            out = b"".join([c async for c in tty.read_output()])
            assert out == b""
            assert tty.timed_out is True
            assert tty.exit_code == 124
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"auth retry token mint hung past client deadline ({elapsed:.2f}s)"
        assert mint_count == 2
    finally:
        release_slow_mint.set()
        await mgr.aclose()
        await server.stop(0)


async def test_tty_auth_retry_surfaces_custom_minter_timeout_error_before_deadline() -> None:
    mint_count = 0

    class _UnauthServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "stale token")
            yield  # pragma: no cover

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_UnauthServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mint_count
        mint_count += 1
        if mint_count == 2:
            raise TimeoutError("custom minter HTTP timed out")
        return SessionCredentials(
            token=f"tok-{mint_count}",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_tty_minter_timeout")
    try:
        async with stream.exec_tty(["sh"], timeout=30.0) as tty:
            with pytest.raises(SandboxStreamError) as err:
                async for _ in tty.read_output():
                    pass
            assert err.value.code == "internal"
            assert "custom minter HTTP timed out" in err.value.message
            assert tty.timed_out is False
            assert tty.exit_code != 124
    finally:
        await mgr.aclose()
        await server.stop(0)


async def test_tty_reconnect_checks_input_under_write_lock_and_cancels_new_call_on_write_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_calls: list[Any] = []
    get_session_entered = asyncio.Event()
    release_get_session = asyncio.Event()

    class _FakeCall:
        def __init__(
            self,
            *,
            read_err: BaseException | None = None,
            write_err: BaseException | None = None,
        ) -> None:
            self.read_err = read_err
            self.write_err = write_err
            self.cancelled = False
            self.writes: list[Any] = []

        def add_done_callback(self, cb: Any) -> None:
            return

        def cancel(self) -> None:
            self.cancelled = True

        def done(self) -> bool:
            return False

        async def write(self, frame: Any) -> None:
            self.writes.append(frame)
            if self.write_err is not None:
                raise self.write_err

        async def read(self) -> Any:
            if self.read_err is not None:
                raise self.read_err
            return grpc.aio.EOF

    class _FakeStub:
        def __init__(self, _channel: Any) -> None:
            pass

        def Exec(self, **kwargs: Any) -> _FakeCall:
            call = _FakeCall(write_err=_rpc_error(grpc.StatusCode.UNAVAILABLE, "write failed"))
            created_calls.append(call)
            return call

    class _FakePb2Grpc:
        SessionServiceStub = _FakeStub

    monkeypatch.setattr(stream_mod, "require_proto", lambda: (session_pb2, _FakePb2Grpc))

    # Case 1: send_stdin sets _any_input_sent while get_session is suspended -> stub.Exec never called!
    first_call = _FakeCall(read_err=_rpc_error(grpc.StatusCode.UNAUTHENTICATED, "expired"))

    async def mint_slow(_sb: str, _rep: int) -> SessionCredentials:
        get_session_entered.set()
        await release_get_session.wait()
        return SessionCredentials(
            token="tok-new",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr1 = AsyncSandboxSessionManager(mint_slow, insecure=True)
    tty1 = stream_mod.AsyncTTYSession(
        first_call,
        manager=mgr1,
        sandbox="sb_race",
        replica=0,
        token="tok-old",
        start_kwargs={"argv": ["sh"], "tty": True, "env": {}},
    )
    try:
        await asyncio.wait_for(get_session_entered.wait(), timeout=2.0)
        await tty1.send_stdin(b"user-input")
        release_get_session.set()
        with pytest.raises(SandboxStreamError) as err1:
            async for _ in tty1.read_output():
                pass
        assert err1.value.code == "unauthenticated"
        assert created_calls == [], "stub.Exec must not be called once user input was sent"
    finally:
        await tty1.aclose()
        await mgr1.aclose()

    # Case 2: new_call.write failure cancels new_call cleanly.
    created_calls.clear()
    first_call2 = _FakeCall(read_err=_rpc_error(grpc.StatusCode.UNAUTHENTICATED, "expired"))

    async def mint_fast(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok-new-2",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr2 = AsyncSandboxSessionManager(mint_fast, insecure=True)
    tty2 = stream_mod.AsyncTTYSession(
        first_call2,
        manager=mgr2,
        sandbox="sb_write_fail",
        replica=0,
        token="tok-old-2",
        start_kwargs={"argv": ["sh"], "tty": True, "env": {}},
    )
    try:
        with pytest.raises(SandboxStreamError) as err2:
            async for _ in tty2.read_output():
                pass
        assert err2.value.code == "unreachable"
        assert len(created_calls) == 1
        assert created_calls[0].cancelled is True
    finally:
        await tty2.aclose()
        await mgr2.aclose()


# ------------------------------------------------------------------ exec() finally cancellation propagation


async def test_exec_finally_propagates_outer_cancelled_error(monkeypatch: pytest.MonkeyPatch) -> None:
    writer_started = asyncio.Event()
    writer_in_finally = asyncio.Event()
    release_writer = asyncio.Event()

    class _SlowCancelCall:
        def add_done_callback(self, cb: Any) -> None:
            return

        def cancel(self) -> None:
            return

        def done(self) -> bool:
            return False

        async def write(self, frame: Any) -> None:
            writer_started.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                writer_in_finally.set()
                await release_writer.wait()
                raise

        async def done_writing(self) -> None:
            return

        async def read(self) -> Any:
            await writer_started.wait()
            return grpc.aio.EOF

    class _Stub:
        def __init__(self, _ch: Any) -> None:
            pass

        def Exec(self, **kwargs: Any) -> _SlowCancelCall:
            return _SlowCancelCall()

    class _Pb2Grpc:
        SessionServiceStub = _Stub

    monkeypatch.setattr(stream_mod, "require_proto", lambda: (session_pb2, _Pb2Grpc))

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        return SessionCredentials(
            token="tok",
            broker_url="127.0.0.1:1",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    mgr = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(mgr, "sb_exec_cancel")
    task = asyncio.create_task(stream.exec(["true"]))
    try:
        await asyncio.wait_for(writer_in_finally.wait(), timeout=2.0)
        # Cancel exec() while it is waiting on writer_task inside finally:.
        task.cancel()
        await asyncio.sleep(0.02)
        release_writer.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
    finally:
        release_writer.set()
        await mgr.aclose()


# ------------------------------------------------------------------ create_if_not_exists, source_config, recovery, tunnels


async def test_create_if_not_exists_handles_in_progress_409_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_mod, "_IN_PROGRESS_RETRY_WINDOW_SECONDS", 0.05)
    monkeypatch.setattr(sandbox_mod, "_POST_RECOVERY_BUDGET_SECONDS", 0.05)

    # 1. Lookup raises 404 after in-progress 409 expires -> re-raises original already_in_progress.
    get_calls = 0

    def handler_404(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls
        if request.method == "GET" and request.url.path == "/v3/sandboxes/busy-sb":
            get_calls += 1
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                409,
                headers={"Retry-After": "0.02"},
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "create still in progress"}},
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client1 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_404)),
    )
    with pytest.raises(SandboxStreamError) as exc_info1:
        await AsyncSandbox.create_if_not_exists(client1, "busy-sb", image="python:3.12-slim", wait=False)
    assert exc_info1.value.code == "already_in_progress"
    assert get_calls == 2

    # 2. Lookup returns a terminal sandbox after in-progress 409 expires -> re-raises original already_in_progress.
    get_calls_term = 0

    def handler_terminal(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls_term
        if request.method == "GET" and request.url.path == "/v3/sandboxes/term-sb":
            get_calls_term += 1
            if get_calls_term == 1:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
            return httpx.Response(200, json={"id": "sb_old_term", "name": "term-sb", "status": "ended"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                409,
                headers={"Retry-After": "0.02"},
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "create still in progress"}},
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_terminal)),
    )
    with pytest.raises(SandboxStreamError) as exc_info2:
        await AsyncSandbox.create_if_not_exists(client2, "term-sb", image="python:3.12-slim", wait=False)
    assert exc_info2.value.code == "already_in_progress"
    assert get_calls_term == 2

    # 3. Lookup finds a live sandbox after in-progress 409 expires -> adopts and returns it.
    get_calls_live = 0

    def handler_live(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls_live
        if request.method == "GET" and request.url.path == "/v3/sandboxes/live-sb":
            get_calls_live += 1
            if get_calls_live == 1:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
            return httpx.Response(200, json={"id": "sb_raced_live", "name": "live-sb", "status": "active"})
        if request.method == "POST" and request.url.path == "/v3/sandboxes":
            return httpx.Response(
                409,
                headers={"Retry-After": "0.02"},
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "create still in progress"}},
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client3 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_live)),
    )
    raced = await AsyncSandbox.create_if_not_exists(client3, "live-sb", image="python:3.12-slim", wait=False)
    assert raced.id == "sb_raced_live"
    assert get_calls_live == 2

    # 4. Adopted sandbox after in-progress 409 (idempotency_key=None) stops on wait timeout, cancel, and tunnel failure.
    stopped_adopted: list[str] = []
    wait_started = asyncio.Event()

    def make_adopted_handler(mode: str) -> Any:
        get_by_name_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal get_by_name_calls
            if request.method == "GET" and request.url.path == "/v3/sandboxes/adopt-sb":
                get_by_name_calls += 1
                if get_by_name_calls == 1:
                    return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Sandbox not found."}})
                return httpx.Response(200, json={"id": "sb_adopt_1", "name": "adopt-sb", "status": "starting"})
            if request.method == "POST" and request.url.path == "/v3/sandboxes":
                if mode == "name_conflict":
                    return httpx.Response(
                        409,
                        json={"error": {"code": "ALREADY_EXISTS", "message": "name already exists"}},
                    )
                return httpx.Response(
                    409,
                    headers={"Retry-After": "0.02"},
                    json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "create still in progress"}},
                )
            if request.method == "GET" and request.url.path == "/v3/sandboxes/sb_adopt_1":
                if mode == "cancel":
                    wait_started.set()
                    await asyncio.sleep(10.0)
                if mode == "tunnel_fail":
                    return httpx.Response(
                        200,
                        json={
                            "id": "sb_adopt_1",
                            "name": "adopt-sb",
                            "status": "active",
                            "instances": [{"replica": 0, "status": "running", "restarting": False}],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": "sb_adopt_1",
                        "name": "adopt-sb",
                        "status": "starting",
                        "instances": [{"replica": 0, "status": "starting", "restarting": False}],
                    },
                )
            if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_adopt_1/tunnels":
                return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "tunnel boom"}})
            if request.method == "POST" and request.url.path == "/v3/sandboxes/sb_adopt_1/stop":
                stopped_adopted.append("sb_adopt_1")
                return httpx.Response(200, json={"id": "sb_adopt_1", "status": "stopping"})
            raise AssertionError(f"unexpected {request.method} {request.url}")

        return handler

    # 4a. Timeout during readiness wait -> auto-stops adopted sandbox.
    client_to = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_adopted_handler("timeout"))),
    )
    with pytest.raises(SandboxStreamError) as err_to:
        await AsyncSandbox.create_if_not_exists(
            client_to,
            "adopt-sb",
            image="python:3.12-slim",
            wait=True,
            ready_timeout=0.05,
            poll_interval=0.01,
            probe_exec=False,
        )
    assert err_to.value.code == "timeout"
    assert stopped_adopted == ["sb_adopt_1"]
    stopped_adopted.clear()

    # 4b. Cancellation during readiness wait -> auto-stops adopted sandbox.
    wait_started.clear()
    client_cancel = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_adopted_handler("cancel"))),
    )

    async def _run_cancel_adopted() -> AsyncSandbox:
        return await AsyncSandbox.create_if_not_exists(
            client_cancel,
            "adopt-sb",
            image="python:3.12-slim",
            wait=True,
            ready_timeout=5.0,
            poll_interval=0.01,
            probe_exec=False,
        )

    cancel_task: asyncio.Task[AsyncSandbox] = asyncio.create_task(_run_cancel_adopted())
    await asyncio.wait_for(wait_started.wait(), timeout=2.0)
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    assert stopped_adopted == ["sb_adopt_1"]
    stopped_adopted.clear()

    # 4c. Tunnel setup failure on adopted sandbox -> auto-stops adopted sandbox.
    client_tun = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_adopted_handler("tunnel_fail"))),
    )
    with pytest.raises(SandboxStreamError):
        await AsyncSandbox.create_if_not_exists(
            client_tun,
            "adopt-sb",
            image="python:3.12-slim",
            encrypted_ports=[8080],
            wait=True,
            poll_interval=0.01,
            probe_exec=False,
        )
    assert stopped_adopted == ["sb_adopt_1"]
    stopped_adopted.clear()

    # 4d. Caller-supplied idempotency_key skips auto-stop on adopted sandbox wait timeout.
    client_ck = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_adopted_handler("timeout"))),
    )
    with pytest.raises(SandboxStreamError) as err_ck:
        await AsyncSandbox.create_if_not_exists(
            client_ck,
            "adopt-sb",
            image="python:3.12-slim",
            idempotency_key="caller-adopt-key",
            wait=True,
            ready_timeout=0.05,
            poll_interval=0.01,
            probe_exec=False,
        )
    assert err_ck.value.code == "timeout"
    assert err_ck.value.details.get("sandbox_id") == "sb_adopt_1"
    assert err_ck.value.details.get("idempotency_key") == "caller-adopt-key"
    assert stopped_adopted == []

    # 4e. Regular 409 ALREADY_EXISTS (another worker's sandbox) does NOT auto-stop on wait timeout.
    client_nc = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(make_adopted_handler("name_conflict"))),
    )
    with pytest.raises(SandboxStreamError) as err_nc:
        await AsyncSandbox.create_if_not_exists(
            client_nc,
            "adopt-sb",
            image="python:3.12-slim",
            wait=True,
            ready_timeout=0.05,
            poll_interval=0.01,
            probe_exec=False,
        )
    assert err_nc.value.code == "timeout"
    assert stopped_adopted == []


async def test_set_labels_updates_stored_create_config_labels() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and request.url.path == "/v3/sandboxes/sb_lbl":
            # Simulate a server PATCH response that omits `labels`.
            return httpx.Response(200, json={"id": "sb_lbl", "name": "lbl", "status": "active"})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client = AsyncHedra(
        api_key="test-key",
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sb = AsyncSandbox(
        client,
        {"id": "sb_lbl", "name": "lbl", "status": "active"},
        create_config={"labels": {"team": "old"}},
    )
    await sb.set_labels({"team": "new", "env": "prod"})
    assert sb._extract_source_config()["labels"] == {"team": "new", "env": "prod"}

    await sb.set_labels({})
    assert sb._extract_source_config()["labels"] == {}


def test_extract_source_config_preserves_labels_and_volumes_when_omitted_or_none() -> None:
    client = AsyncHedra(api_key="test-key")
    create_cfg = {
        "labels": {"team": "ml"},
        "volumes": [{"name": "weights", "path": "/weights"}],
    }

    # 1. Omitted in self._data -> preserved from _create_config.
    sb_omitted = AsyncSandbox(
        client,
        {"id": "sb_1", "name": "n1", "status": "active"},
        create_config=create_cfg,
    )
    cfg1 = sb_omitted._extract_source_config()
    assert cfg1["labels"] == {"team": "ml"}
    assert cfg1["volumes"] == [{"name": "weights", "path": "/weights"}]

    # 2. Explicitly None in self._data -> still preserved from _create_config.
    sb_none = AsyncSandbox(
        client,
        {"id": "sb_2", "name": "n2", "status": "active", "labels": None, "volumes": None},
        create_config=create_cfg,
    )
    cfg2 = sb_none._extract_source_config()
    assert cfg2["labels"] == {"team": "ml"}
    assert cfg2["volumes"] == [{"name": "weights", "path": "/weights"}]

    # 3. Explicitly cleared in self._data (non-None empty dict/list) -> overlays _create_config.
    sb_cleared = AsyncSandbox(
        client,
        {"id": "sb_3", "name": "n3", "status": "active", "labels": {}, "volumes": []},
        create_config=create_cfg,
    )
    cfg3 = sb_cleared._extract_source_config()
    assert cfg3["labels"] == {}
    assert cfg3["volumes"] == []


async def test_retry_after_capped_at_60s_in_409_and_recovery_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Direct unit check of _retry_delay cap against remaining > 60s.
    err_big = SandboxStreamError("already_in_progress", "creating", {"http_status": 409, "retry_after": 90.0})
    assert sandbox_mod._retry_delay(err_big, 0.25, 95.0) == 60.0

    # End-to-end 409 in-progress loop & recovery loop sleep durations are capped at 60s.
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(sandbox_mod.asyncio, "sleep", fake_sleep)

    attempts = 0

    def handler_409(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                409,
                headers={"Retry-After": "90"},
                json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}},
            )
        return httpx.Response(201, json={"id": "sb_ra_ok", "status": "active"})

    client1 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_409)),
    )
    data = await sandbox_mod._create_sandbox_request(client1, {"image": "x"}, idempotency_key="k-ra-409")
    assert data["id"] == "sb_ra_ok"
    assert sleeps == [60.0]

    sleeps.clear()
    rec_attempts = 0

    def handler_rec(request: httpx.Request) -> httpx.Response:
        nonlocal rec_attempts
        if request.url.path == "/v3/sandboxes":
            rec_attempts += 1
            if rec_attempts == 1:
                return httpx.Response(
                    409,
                    headers={"Retry-After": "90"},
                    json={"error": {"code": "ALREADY_IN_PROGRESS", "message": "creating"}},
                )
            return httpx.Response(201, json={"id": "sb_ra_rec", "status": "active"})
        return httpx.Response(200, json={"id": "sb_ra_rec", "status": "ended"})

    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler_rec)),
    )
    leaked_id, rec_err = await sandbox_mod._recover_and_stop_post_leak(
        client2,
        {"image": "x"},
        "k-ra-rec",
        stop_recovered=True,
        budget_seconds=95.0,
    )
    assert leaked_id == "sb_ra_rec"
    assert rec_err is None
    assert sleeps == [60.0]


async def test_recovery_sets_task_sandbox_id_and_retries_503() -> None:
    # 1. Task attribute _hedra_recovery_sandbox_id is populated as soon as leaked_id is discovered,
    #    even while /stop is still running.
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    async def stop_slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/sandboxes":
            return httpx.Response(201, json={"id": "sb_discovered_42", "status": "active"})
        if request.url.path == "/v3/sandboxes/sb_discovered_42/stop":
            stop_started.set()
            await release_stop.wait()
            return httpx.Response(200, json={"id": "sb_discovered_42", "status": "ended"})
        raise AssertionError(request.url)

    client1 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(stop_slow_handler)),
    )
    rec_task = asyncio.create_task(
        sandbox_mod._recover_and_stop_post_leak(client1, {"image": "x"}, "k-disc", stop_recovered=True)
    )
    sandbox_mod._track_recovery_task(client1, rec_task, idempotency_key="k-disc")
    try:
        await asyncio.wait_for(stop_started.wait(), timeout=2.0)
        assert getattr(rec_task, "_hedra_recovery_sandbox_id", None) == "sb_discovered_42"
    finally:
        release_stop.set()
        await asyncio.wait_for(rec_task, timeout=2.0)

    # 2. Enveloped 503 burst keeps replaying in recovery until resolved.
    calls_503 = 0

    def enveloped_503_burst_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_503
        if request.url.path == "/v3/sandboxes":
            calls_503 += 1
            if calls_503 == 1:
                return httpx.Response(
                    503,
                    headers={"Retry-After": "0.01"},
                    json={"error": {"code": "UNAVAILABLE", "message": "temporary burst"}},
                )
            return httpx.Response(201, json={"id": "sb_503_burst", "status": "active"})
        return httpx.Response(200, json={"id": "sb_503_burst", "status": "ended"})

    client2 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(enveloped_503_burst_handler)),
    )
    leaked2, err2 = await sandbox_mod._recover_and_stop_post_leak(
        client2,
        {"image": "x"},
        "k-503-burst",
        budget_seconds=5.0,
    )
    assert leaked2 == "sb_503_burst"
    assert err2 is None
    assert calls_503 == 2

    # 3. Undecided 503 (legacy message) still retries in recovery until resolved.
    calls_undecided = 0

    def undecided_503_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_undecided
        if request.url.path == "/v3/sandboxes":
            calls_undecided += 1
            if calls_undecided == 1:
                return httpx.Response(
                    503,
                    json={
                        "error": {
                            "code": "UNAVAILABLE",
                            "message": "could not tell whether the sandbox started",
                        }
                    },
                )
            return httpx.Response(201, json={"id": "sb_undecided", "status": "active"})
        return httpx.Response(200, json={"id": "sb_undecided", "status": "ended"})

    client3 = AsyncHedra(
        api_key="test-key",
        max_retries=0,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(undecided_503_handler)),
    )
    leaked3, err3 = await sandbox_mod._recover_and_stop_post_leak(
        client3,
        {"image": "x"},
        "k-503-undecided",
        budget_seconds=5.0,
    )
    assert leaked3 == "sb_undecided"
    assert err3 is None
    assert calls_undecided == 2


async def test_list_tunnels_request_extends_http_timeout_for_long_poll() -> None:
    seen_timeouts: list[Any] = []

    class _RecordingHttpClient:
        async def request(self, path: str, **kwargs: Any) -> httpx.Response:
            req_opts = kwargs.get("request_options") or {}
            seen_timeouts.append((path, kwargs.get("params"), req_opts.get("timeout")))
            return httpx.Response(
                200,
                json={"data": [{"id": "t1", "port": 8080, "protocol": "encrypted", "auth_mode": "none"}]},
            )

    class _FakeWrapper:
        def __init__(self, timeout: float | None) -> None:
            self._timeout = timeout
            self.httpx_client = _RecordingHttpClient()

        def get_timeout(self) -> float | None:
            return self._timeout

    class _FakeClient:
        def __init__(self, timeout: float | None) -> None:
            self._client_wrapper = _FakeWrapper(timeout)

    # client_timeout=30, long-poll timeout=45 -> max(30, 45+10) = 55.0
    tunnels1 = await sandbox_mod._list_tunnels_request(_FakeClient(30.0), "sb_tun", timeout=45.0)
    assert 8080 in tunnels1
    assert seen_timeouts[-1] == ("sandboxes/sb_tun/tunnels", {"timeout": 45.0}, 55.0)

    # client_timeout=120, long-poll timeout=45 -> max(120, 55) = 120.0
    await sandbox_mod._list_tunnels_request(_FakeClient(120.0), "sb_tun", timeout=45.0)
    assert seen_timeouts[-1] == ("sandboxes/sb_tun/tunnels", {"timeout": 45.0}, 120.0)

    # client_timeout=None, long-poll timeout=20 -> 30.0
    await sandbox_mod._list_tunnels_request(_FakeClient(None), "sb_tun", timeout=20.0)
    assert seen_timeouts[-1] == ("sandboxes/sb_tun/tunnels", {"timeout": 20.0}, 30.0)

    # timeout=None -> no timeout override
    await sandbox_mod._list_tunnels_request(_FakeClient(30.0), "sb_tun", timeout=None)
    assert seen_timeouts[-1] == ("sandboxes/sb_tun/tunnels", None, None)


async def test_list_tunnels_request_callable_override_uses_request_options_timeout() -> None:
    # Confirm generated RequestOptions defines ``timeout`` (primary float key).
    assert "timeout" in get_type_hints(RequestOptions)

    recorded_calls: list[tuple[str, dict[str, Any]]] = []

    class _OverrideWithRequestOptions:
        async def list_tunnels(self, sandbox_id: str, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append((sandbox_id, kwargs))
            return {"data": [{"id": "t_ov", "port": 9000, "protocol": "encrypted", "auth_mode": "none"}]}

    class _OverrideWithoutRequestOptions:
        async def list_tunnels(
            self,
            sandbox_id: str,
            *,
            replica: int = 0,
            timeout: float | None = None,
        ) -> list[dict[str, Any]]:
            recorded_calls.append((sandbox_id, {"replica": replica, "timeout": timeout}))
            return [{"id": "t_fb", "port": 9001, "protocol": "encrypted", "auth_mode": "none"}]

    class _FakeWrapper:
        def __init__(self, timeout: float | None) -> None:
            self._timeout = timeout

        def get_timeout(self) -> float | None:
            return self._timeout

    class _FakeOverrideClient:
        def __init__(self, override: Any, timeout: float | None = 30.0) -> None:
            self._sandboxes_generated_override = override
            self._client_wrapper = _FakeWrapper(timeout)

    # 1. Callable override accepting request_options receives request_options={"timeout": 55.0}.
    c1 = _FakeOverrideClient(_OverrideWithRequestOptions(), timeout=30.0)
    res1 = await sandbox_mod._list_tunnels_request(c1, "sb_ov", replica=1, timeout=45.0)
    assert 9000 in res1
    assert recorded_calls[-1] == (
        "sb_ov",
        {"replica": 1, "timeout": 45.0, "request_options": {"timeout": 55.0}},
    )

    # 2. Callable override with timeout=None omits request_options.
    await sandbox_mod._list_tunnels_request(c1, "sb_ov", timeout=None)
    assert recorded_calls[-1] == ("sb_ov", {})

    # 3. Callable override that raises TypeError on request_options falls back cleanly.
    c2 = _FakeOverrideClient(_OverrideWithoutRequestOptions(), timeout=30.0)
    res2 = await sandbox_mod._list_tunnels_request(c2, "sb_fb", timeout=25.0)
    assert 9001 in res2
    assert recorded_calls[-1] == ("sb_fb", {"replica": 0, "timeout": 25.0})


def test_blob_pull_script_non_gnu_tar_streams_dot_and_preserves_dir_mode(tmp_path: Path) -> None:
    """Non-GNU tar merge copies target owner/mode onto staged dir before packing '.' and creates fresh dir with staged mode."""
    real_tar = shutil.which("tar")
    real_mv = shutil.which("mv")
    real_chmod = shutil.which("chmod")
    real_chown = shutil.which("chown")
    real_mkdir = shutil.which("mkdir")
    assert (
        real_tar is not None
        and real_mv is not None
        and real_chmod is not None
        and real_chown is not None
        and real_mkdir is not None
    )

    def build_tar_with_mode(dir_mode: int) -> bytes:
        def _add(tf: tarfile.TarFile) -> None:
            d = tarfile.TarInfo("pkg")
            d.type = tarfile.DIRTYPE
            d.mode = dir_mode
            tf.addfile(d)
            for fname, content in (
                ("pkg/alpha.txt", b"a"),
                ("pkg/beta.txt", b"b"),
                ("pkg/.hidden", b"h"),
            ):
                ti = tarfile.TarInfo(fname)
                ti.size = len(content)
                tf.addfile(ti, io.BytesIO(content))

        return gzip.compress(_make_tar_bytes(_add))

    tar_existing = build_tar_with_mode(0o755)
    tar_fresh = build_tar_with_mode(0o750)
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    payloads = {"/existing": tar_existing, "/fresh": tar_fresh}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/existing":
                fetch_started.set()
                release_fetch.wait(timeout=5.0)
            body = payloads[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    tar_log = tmp_path / "tar_argv.log"
    chmod_log = tmp_path / "chmod_argv.log"
    chown_log = tmp_path / "chown_argv.log"
    mkdir_log = tmp_path / "mkdir_argv.log"
    op_log = tmp_path / "op_order.log"
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()

    tar_wrap = fake_bin / "tar"
    tar_wrap.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{tar_log}"\n'
        f'printf "tar %s\\n" "$*" >> "{op_log}"\n'
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "--no-overwrite-dir" ]; then exit 1; fi\n'
        "done\n"
        f'exec "{real_tar}" "$@"\n',
        encoding="utf-8",
    )
    tar_wrap.chmod(0o755)

    mv_wrap = fake_bin / "mv"
    mv_wrap.write_text(
        f'#!/bin/sh\nfor arg in "$@"; do\n  if [ "$arg" = "-T" ]; then exit 1; fi\ndone\nexec "{real_mv}" "$@"\n',
        encoding="utf-8",
    )
    mv_wrap.chmod(0o755)

    chmod_wrap = fake_bin / "chmod"
    chmod_wrap.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{chmod_log}"\nprintf "chmod %s\\n" "$*" >> "{op_log}"\nexec "{real_chmod}" "$@"\n',
        encoding="utf-8",
    )
    chmod_wrap.chmod(0o755)

    chown_wrap = fake_bin / "chown"
    chown_wrap.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{chown_log}"\nprintf "chown %s\\n" "$*" >> "{op_log}"\nexec "{real_chown}" "$@"\n',
        encoding="utf-8",
    )
    chown_wrap.chmod(0o755)

    mkdir_wrap = fake_bin / "mkdir"
    mkdir_wrap.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{mkdir_log}"\nexec "{real_mkdir}" "$@"\n',
        encoding="utf-8",
    )
    mkdir_wrap.chmod(0o755)

    env_base = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    try:
        base_url = f"http://127.0.0.1:{port}"

        # Case 1: Target directory appears concurrently with mode 0700 -> copies owner/mode onto $staged before tar -cf '.'.
        parent1 = tmp_path / "existing_case"
        parent1.mkdir()
        target1 = parent1 / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc1 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "dest"],
            env={**env_base, "_HEDRA_TRANSFER_URL": f"{base_url}/existing"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            umask=0o022,
        )
        assert fetch_started.wait(timeout=5.0)
        target1.mkdir(mode=0o700)
        target1.chmod(0o700)
        (target1 / "keep.txt").write_bytes(b"keep")
        release_fetch.set()
        _out1, err1 = proc1.communicate(timeout=10.0)
        assert proc1.returncode == 0, err1
        assert stat.S_IMODE(target1.stat().st_mode) == 0o700
        assert (target1 / "keep.txt").read_bytes() == b"keep"
        assert (target1 / "alpha.txt").read_bytes() == b"a"
        assert (target1 / "beta.txt").read_bytes() == b"b"
        assert (target1 / ".hidden").read_bytes() == b"h"

        tar_calls = tar_log.read_text(encoding="utf-8").splitlines()
        pack_calls = [line for line in tar_calls if line.startswith("-cf - -C ")]
        assert len(pack_calls) == 1
        assert pack_calls[0].endswith(" .")
        assert "alpha.txt" not in pack_calls[0]
        assert ".hidden" not in pack_calls[0]

        chmod_calls_1 = chmod_log.read_text(encoding="utf-8").splitlines()
        assert any("700" in line and ".hedra-cp." in line for line in chmod_calls_1)
        assert not any(str(target1) in line for line in chmod_calls_1)

        target1_st = target1.stat()
        expected_owner = f"{target1_st.st_uid}:{target1_st.st_gid}"
        chown_calls_1 = chown_log.read_text(encoding="utf-8").splitlines()
        assert any(expected_owner in line and ".hedra-cp." in line for line in chown_calls_1)
        assert not any(str(target1) in line for line in chown_calls_1)

        ops_1 = op_log.read_text(encoding="utf-8").splitlines()
        chown_idx = next(i for i, line in enumerate(ops_1) if line.startswith("chown "))
        chmod_idx = next(i for i, line in enumerate(ops_1) if line.startswith("chmod "))
        pack_idx = next(i for i, line in enumerate(ops_1) if line.startswith("tar -cf - -C "))
        assert chown_idx < chmod_idx < pack_idx

        # Case 2: Target directory is freshly created (mv -T unsupported) -> mkdir -m uses archive mode 0750, no chmod/chown.
        tar_log.write_text("", encoding="utf-8")
        chmod_log.write_text("", encoding="utf-8")
        chown_log.write_text("", encoding="utf-8")
        mkdir_log.write_text("", encoding="utf-8")
        op_log.write_text("", encoding="utf-8")
        parent2 = tmp_path / "fresh_case"
        parent2.mkdir()
        target2 = parent2 / "dest"
        proc2 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), "pkg", "dest"],
            env={**env_base, "_HEDRA_TRANSFER_URL": f"{base_url}/fresh"},
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            umask=0o022,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert stat.S_IMODE(target2.stat().st_mode) == 0o750
        assert (target2 / "alpha.txt").read_bytes() == b"a"
        assert (target2 / ".hidden").read_bytes() == b"h"
        mkdir_calls_2 = mkdir_log.read_text(encoding="utf-8").splitlines()
        assert any("-m 750" in line and str(target2) in line for line in mkdir_calls_2)
        assert chmod_log.read_text(encoding="utf-8").strip() == ""
        assert chown_log.read_text(encoding="utf-8").strip() == ""
        pack_calls_2 = [
            line for line in tar_log.read_text(encoding="utf-8").splitlines() if line.startswith("-cf - -C ")
        ]
        assert len(pack_calls_2) == 1
        assert pack_calls_2[0].endswith(" .")
    finally:
        release_fetch.set()
        server.shutdown()
        server.server_close()


def test_blob_pull_script_bsd_stat_and_posix_chmod_chown_portability(tmp_path: Path) -> None:
    """Non-GNU tar path works with BSD stat (-f instead of -c) and non-permuting BSD chmod/chown."""
    real_tar = shutil.which("tar")
    real_mv = shutil.which("mv")
    real_chmod = shutil.which("chmod")
    real_chown = shutil.which("chown")
    real_mkdir = shutil.which("mkdir")
    assert (
        real_tar is not None
        and real_mv is not None
        and real_chmod is not None
        and real_chown is not None
        and real_mkdir is not None
    )

    def build_tar_with_mode(dir_mode: int) -> bytes:
        def _add(tf: tarfile.TarFile) -> None:
            d = tarfile.TarInfo("pkg")
            d.type = tarfile.DIRTYPE
            d.mode = dir_mode
            tf.addfile(d)
            ti = tarfile.TarInfo("pkg/item.txt")
            ti.size = 2
            tf.addfile(ti, io.BytesIO(b"ok"))

        return gzip.compress(_make_tar_bytes(_add))

    tar_existing = build_tar_with_mode(0o755)
    tar_fresh = build_tar_with_mode(0o750)
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    payloads = {"/existing": tar_existing, "/fresh": tar_fresh}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/existing":
                fetch_started.set()
                release_fetch.wait(timeout=5.0)
            body = payloads[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    chmod_log = tmp_path / "bsd_chmod.log"
    chown_log = tmp_path / "bsd_chown.log"
    mkdir_log = tmp_path / "bsd_mkdir.log"
    fake_bin = tmp_path / "bsd_bin"
    fake_bin.mkdir()

    # Simulate BSD stat: reject GNU -c and support BSD -L -f '%u:%g' and -L -f '%Mp%03Lp'.
    stat_wrap = fake_bin / "stat"
    stat_wrap.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "follow = False\n"
        "fmt = None\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    a = args[i]\n"
        "    if a == '--':\n"
        "        i += 1\n"
        "        break\n"
        "    if a == '-L':\n"
        "        follow = True\n"
        "        i += 1\n"
        "    elif a == '-f' and i + 1 < len(args):\n"
        "        fmt = args[i + 1]\n"
        "        i += 2\n"
        "    else:\n"
        "        sys.exit(1)\n"
        "if fmt is None or i >= len(args):\n"
        "    sys.exit(1)\n"
        "st = os.stat(args[i]) if follow else os.lstat(args[i])\n"
        "if fmt == '%u:%g':\n"
        "    print(f'{st.st_uid}:{st.st_gid}')\n"
        "elif fmt == '%Mp%03Lp':\n"
        "    print(f'{(st.st_mode >> 9) & 0o7:o}{st.st_mode & 0o777:03o}')\n"
        "else:\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    stat_wrap.chmod(0o755)

    tar_wrap = fake_bin / "tar"
    tar_wrap.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "--no-overwrite-dir" ]; then exit 1; fi\n'
        "done\n"
        f'exec "{real_tar}" "$@"\n',
        encoding="utf-8",
    )
    tar_wrap.chmod(0o755)

    mv_wrap = fake_bin / "mv"
    mv_wrap.write_text(
        f'#!/bin/sh\nfor arg in "$@"; do\n  if [ "$arg" = "-T" ]; then exit 1; fi\ndone\nexec "{real_mv}" "$@"\n',
        encoding="utf-8",
    )
    mv_wrap.chmod(0o755)

    # Enforce BSD non-permuting getopt: reject '--' appearing after a non-option positional operand.
    for tool_name, real_tool, log_path in (
        ("chmod", real_chmod, chmod_log),
        ("chown", real_chown, chown_log),
    ):
        wrap = fake_bin / tool_name
        wrap.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log_path}"\n'
            "seen_pos=\n"
            'for arg in "$@"; do\n'
            '  if [ -n "$seen_pos" ] && [ "$arg" = "--" ]; then exit 1; fi\n'
            '  case "$arg" in --) break ;; -*) ;; *) seen_pos=1 ;; esac\n'
            "done\n"
            f'exec "{real_tool}" "$@"\n',
            encoding="utf-8",
        )
        wrap.chmod(0o755)

    mkdir_wrap = fake_bin / "mkdir"
    mkdir_wrap.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{mkdir_log}"\nexec "{real_mkdir}" "$@"\n',
        encoding="utf-8",
    )
    mkdir_wrap.chmod(0o755)

    env_base = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    try:
        base_url = f"http://127.0.0.1:{port}"

        # 1. Existing 0700 directory preserves mode and invokes POSIX chmod/chown with BSD stat -f.
        parent1 = tmp_path / "bsd_existing"
        parent1.mkdir()
        target1 = parent1 / "dest"
        proc1 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "dest"],
            env={**env_base, "_HEDRA_TRANSFER_URL": f"{base_url}/existing"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            umask=0o022,
        )
        assert fetch_started.wait(timeout=5.0)
        target1.mkdir(mode=0o700)
        target1.chmod(0o700)
        release_fetch.set()
        _out1, err1 = proc1.communicate(timeout=10.0)
        assert proc1.returncode == 0, err1
        assert stat.S_IMODE(target1.stat().st_mode) == 0o700
        assert (target1 / "item.txt").read_bytes() == b"ok"
        target1_st = target1.stat()
        expected_owner = f"{target1_st.st_uid}:{target1_st.st_gid}"
        assert any(
            "-- 700 " in line and ".hedra-cp." in line for line in chmod_log.read_text(encoding="utf-8").splitlines()
        )
        assert any(
            f"-- {expected_owner} " in line and ".hedra-cp." in line
            for line in chown_log.read_text(encoding="utf-8").splitlines()
        )

        # 2. Fresh directory creates target with mkdir -m 750 via BSD stat -f %Mp%03Lp.
        parent2 = tmp_path / "bsd_fresh"
        parent2.mkdir()
        target2 = parent2 / "dest"
        proc2 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), "pkg", "dest"],
            env={**env_base, "_HEDRA_TRANSFER_URL": f"{base_url}/fresh"},
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            umask=0o022,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert stat.S_IMODE(target2.stat().st_mode) == 0o750
        assert (target2 / "item.txt").read_bytes() == b"ok"
        assert any(
            "-m 750" in line and str(target2) in line for line in mkdir_log.read_text(encoding="utf-8").splitlines()
        )

        # 3. GNU/BusyBox stat -f emits filesystem info when -c fails: stat_owner must reject both
        #    non-zero exit and non-uid:gid output so chown is never invoked with filesystem info.
        for case_name, fs_exit_code in (("gnu_fs_nonzero", 1), ("gnu_fs_zero", 0)):
            gnu_bin = tmp_path / f"bin_{case_name}"
            gnu_bin.mkdir()
            gnu_chown_log = tmp_path / f"chown_{case_name}.log"
            for tool in ("tar", "mv", "chmod", "mkdir"):
                shutil.copy2(fake_bin / tool, gnu_bin / tool)
            gnu_chown_wrap = gnu_bin / "chown"
            gnu_chown_wrap.write_text(
                f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{gnu_chown_log}"\nexec "{real_chown}" "$@"\n',
                encoding="utf-8",
            )
            gnu_chown_wrap.chmod(0o755)
            gnu_stat_wrap = gnu_bin / "stat"
            gnu_stat_wrap.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "args = sys.argv[1:]\n"
                "if '-c' in args:\n"
                "    fmt = args[args.index('-c') + 1]\n"
                "    if fmt == '%a':\n"
                "        st = os.stat(args[-1])\n"
                "        print(f'{st.st_mode & 0o777:o}')\n"
                "        sys.exit(0)\n"
                "    sys.exit(1)\n"
                "if '-f' in args:\n"
                "    print('  File: \"' + args[-1] + '\"')\n"
                "    print('    ID: 12345678 Namelen: 255     Type: ext2/ext3')\n"
                f"    sys.exit({fs_exit_code})\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            gnu_stat_wrap.chmod(0o755)
            parent3 = tmp_path / f"parent_{case_name}"
            parent3.mkdir()
            target3 = parent3 / "dest"
            fetch_started.clear()
            release_fetch.clear()
            proc3 = subprocess.Popen(
                ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target3), str(parent3), "pkg", "dest"],
                env={
                    **os.environ,
                    "PATH": f"{gnu_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                    "_HEDRA_TRANSFER_URL": f"{base_url}/existing",
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                umask=0o022,
            )
            assert fetch_started.wait(timeout=5.0)
            target3.mkdir(mode=0o700)
            target3.chmod(0o700)
            release_fetch.set()
            _out3, err3 = proc3.communicate(timeout=10.0)
            assert proc3.returncode == 0, err3
            assert stat.S_IMODE(target3.stat().st_mode) == 0o700
            assert (target3 / "item.txt").read_bytes() == b"ok"
            assert not gnu_chown_log.exists(), (
                f"chown must not be called with filesystem info ({case_name}): "
                f"{gnu_chown_log.read_text(encoding='utf-8') if gnu_chown_log.exists() else ''}"
            )
    finally:
        release_fetch.set()
        server.shutdown()
        server.server_close()


async def test_stream_never_retries_after_first_frame_arrives() -> None:
    """Neither TTY nor exec streams retry or re-mint once a first server frame has arrived."""
    abort_code = grpc.StatusCode.UNAUTHENTICATED
    exec_calls = 0

    class _Servicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            nonlocal exec_calls
            exec_calls += 1
            await request_iterator.__anext__()
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"partial")
            )
            if abort_code == grpc.StatusCode.UNIMPLEMENTED:
                info = status_pb2.ErrorInfo(reason="unsupported", domain="sandbox.hedra.dev")
                st = status_pb2.Status(code=int(grpc.StatusCode.UNIMPLEMENTED.value[0]), message="no timeout")
                d = st.details.add()
                d.type_url = "type.googleapis.com/google.rpc.ErrorInfo"
                d.value = info.SerializeToString()
                context.set_trailing_metadata((("grpc-status-details-bin", st.SerializeToString()),))
            await context.abort(abort_code, "mid-stream failure")

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    mints = 0

    async def mint(_sb: str, _rep: int) -> SessionCredentials:
        nonlocal mints
        mints += 1
        return SessionCredentials(
            token=f"tok-{mints}",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    manager = AsyncSandboxSessionManager(mint, insecure=True)
    stream = AsyncSandboxStream(manager, "sb_no_retry")
    try:
        # 1. TTY stream receiving UNAUTHENTICATED after first data frame does not retry.
        abort_code = grpc.StatusCode.UNAUTHENTICATED
        exec_calls = 0
        mints = 0
        seen_tty_auth: list[bytes] = []
        with pytest.raises(SandboxStreamError) as exc_tty_auth:
            async with stream.exec_tty(["sh"]) as tty:
                async for chunk in tty.read_output():
                    seen_tty_auth.append(chunk)
        assert exc_tty_auth.value.code == "unauthenticated"
        assert seen_tty_auth == [b"partial"]
        assert exec_calls == 1
        assert mints == 1

        # 2. TTY stream receiving UNIMPLEMENTED with timeout after first data frame does not retry.
        abort_code = grpc.StatusCode.UNIMPLEMENTED
        exec_calls = 0
        seen_tty_unimpl: list[bytes] = []
        with pytest.raises(SandboxStreamError) as exc_tty_unimpl:
            async with stream.exec_tty(["sh"], timeout=5.0) as tty:
                async for chunk in tty.read_output():
                    seen_tty_unimpl.append(chunk)
        assert exc_tty_unimpl.value.code == "unsupported"
        assert seen_tty_unimpl == [b"partial"]
        assert exec_calls == 1
        assert mints == 1

        # 3. Non-TTY exec receiving UNAUTHENTICATED after first data frame does not retry.
        abort_code = grpc.StatusCode.UNAUTHENTICATED
        exec_calls = 0
        seen_exec: list[bytes] = []
        with pytest.raises(SandboxStreamError) as exc_exec:
            await stream.exec(["sh"], on_stdout=seen_exec.append)
        assert exc_exec.value.code == "unauthenticated"
        assert seen_exec == [b"partial"]
        assert exec_calls == 1
        assert mints == 1

        # 4. Non-TTY exec receiving UNIMPLEMENTED with timeout after first data frame does not retry.
        abort_code = grpc.StatusCode.UNIMPLEMENTED
        exec_calls = 0
        mints = 0
        seen_exec_unimpl: list[bytes] = []
        with pytest.raises(SandboxStreamError) as exc_exec_unimpl:
            await stream.exec(["sh"], timeout=5.0, on_stdout=seen_exec_unimpl.append)
        assert exc_exec_unimpl.value.code == "unsupported"
        assert seen_exec_unimpl == [b"partial"]
        assert exec_calls == 1
        assert mints == 1
        assert not manager.is_exec_timeout_unsupported("sb_no_retry", 0)
    finally:
        await manager.aclose()
        await server.stop(grace=0.5)


def test_extract_tar_rolls_back_replaced_files_on_oserror_and_cancelled_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_extract_tar restores stashed backups on OSError, CancelledError, and cancel_event."""

    def build_links_tar(tf: tarfile.TarFile) -> None:
        target = tarfile.TarInfo("pkg/target.txt")
        data = b"target-data"
        target.size = len(data)
        tf.addfile(target, io.BytesIO(data))
        for link_name in ("pkg/link1", "pkg/link2"):
            sym = tarfile.TarInfo(link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "target.txt"
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_links_tar)
    real_symlink = os.symlink

    for label, exc_to_raise in (
        ("oserror", OSError(errno.ENOSPC, "No space left on device")),
        ("cancelled", asyncio.CancelledError()),
    ):
        dest = tmp_path / f"rollback_{label}"
        pkg_dir = dest / "pkg"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "link1").write_bytes(b"original-1")
        (pkg_dir / "link2").write_bytes(b"original-2")

        calls = 0

        def failing_symlink(
            src: str,
            dst: str,
            *,
            _exc: BaseException = exc_to_raise,
        ) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                real_symlink(src, dst)
                return
            raise _exc

        monkeypatch.setattr(os, "symlink", failing_symlink)
        with pytest.raises(type(exc_to_raise)):
            _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
        monkeypatch.setattr(os, "symlink", real_symlink)

        assert not (pkg_dir / "link1").is_symlink()
        assert (pkg_dir / "link1").read_bytes() == b"original-1"
        assert not (pkg_dir / "link2").is_symlink()
        assert (pkg_dir / "link2").read_bytes() == b"original-2"
        assert sorted(p.name for p in pkg_dir.iterdir()) == ["link1", "link2", "target.txt"]

    # Also verify cancel_event raising _StreamEnded between symlink creations rolls back link1.
    dest_cancel = tmp_path / "rollback_stream_ended"
    pkg_cancel = dest_cancel / "pkg"
    pkg_cancel.mkdir(parents=True)
    (pkg_cancel / "link1").write_bytes(b"original-1")
    (pkg_cancel / "link2").write_bytes(b"original-2")
    cancel_ev = threading.Event()
    cancel_calls = 0

    def cancelling_symlink(src: str, dst: str) -> None:
        nonlocal cancel_calls
        cancel_calls += 1
        real_symlink(src, dst)
        cancel_ev.set()

    monkeypatch.setattr(os, "symlink", cancelling_symlink)
    with pytest.raises(stream_mod._StreamEnded):
        _extract_tar(
            _make_queue_reader(archive_bytes),
            str(dest_cancel),
            "pkg",
            "pkg",
            umask=0o022,
            cancel_event=cancel_ev,
        )
    monkeypatch.setattr(os, "symlink", real_symlink)
    assert not (pkg_cancel / "link1").is_symlink()
    assert (pkg_cancel / "link1").read_bytes() == b"original-1"
    assert not (pkg_cancel / "link2").is_symlink()
    assert (pkg_cancel / "link2").read_bytes() == b"original-2"
    assert sorted(p.name for p in pkg_cancel.iterdir()) == ["link1", "link2", "target.txt"]


async def test_tty_reconnect_supports_future_returning_session_minter() -> None:
    """AsyncTTYSession reconnect handles custom session managers whose get_session returns an asyncio.Future."""
    exec_calls = 0

    class _Servicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            nonlocal exec_calls
            exec_calls += 1
            await request_iterator.__anext__()
            if exec_calls == 1:
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"reconnected")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    loop = asyncio.get_running_loop()

    class _FutureManager:
        def __init__(self) -> None:
            self.calls = 0
            self.invalidated: list[str | None] = []
            self.pending_future: asyncio.Future[tuple[Any, SessionCredentials]] | None = None
            self.return_pending = False

        def get_session(
            self,
            sandbox_id: str,
            replica: int = 0,
            *,
            force_refresh: bool = False,
            stale_token: str | None = None,
            scopes: Any = None,
        ) -> asyncio.Future[tuple[Any, SessionCredentials]]:
            self.calls += 1
            fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
            if self.return_pending:
                self.pending_future = fut
                return fut
            creds = SessionCredentials(
                token=f"fut-tok-{self.calls}",
                broker_url=f"127.0.0.1:{port}",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            loop.call_soon(fut.set_result, (channel, creds))
            return fut

        def invalidate(self, sandbox_id: str, replica: int = 0, *, token: str | None = None) -> None:
            self.invalidated.append(token)

    mgr = _FutureManager()
    stream = AsyncSandboxStream(mgr, "sb_future")  # type: ignore[arg-type]
    try:
        # 1. Auth retry with active client deadline awaits a Future returned by get_session.
        async with stream.exec_tty(["sh"], timeout=5.0) as tty:
            tty._client_deadline = time.monotonic() + 5.0
            chunks = [c async for c in tty.read_output()]
            assert b"".join(chunks) == b"reconnected"
            assert tty.exit_code == 0
        assert exec_calls == 2
        assert mgr.calls == 2
        assert mgr.invalidated == ["fut-tok-1"]

        # 2. Already-expired deadline leaves a caller-owned pending Future uncancelled without AttributeError.
        mgr.return_pending = True
        stub = session_pb2_grpc.SessionServiceStub(channel)
        call = stub.Exec(metadata=(("authorization", "Bearer fut-tok-2"),))
        tty_expired = stream_mod.AsyncTTYSession(
            call,
            manager=mgr,  # type: ignore[arg-type]
            sandbox="sb_future",
            replica=0,
            token="fut-tok-2",
            client_timeout=0.0,
            start_kwargs={"argv": ["sh"], "tty": True},
        )
        try:
            tty_expired._client_deadline = time.monotonic() - 1.0
            ok = await tty_expired._reconnect_without_timeout(
                {"argv": ["sh"], "tty": True},
                None,
                session_pb2,
                session_pb2_grpc,
                force_refresh=True,
                stale_token="fut-tok-2",
            )
            assert ok is False
            assert tty_expired.timed_out is True
            assert tty_expired.exit_code == 124
            assert mgr.pending_future is not None and not mgr.pending_future.cancelled()
        finally:
            await tty_expired.aclose()
    finally:
        await channel.close()
        await server.stop(grace=0.5)


async def test_blob_cp_to_grpc_fallback_does_not_nest_after_target_dir_appears(
    tmp_path: Path,
) -> None:
    """When blob cp_to fails after the destination dir appears, gRPC fallback merges without nesting into data/data."""
    src_data = tmp_path / "data"
    src_data.mkdir()
    (src_data / "a.txt").write_bytes(b"alpha-" * 20)
    (src_data / "b.txt").write_bytes(b"beta-" * 20)

    work = tmp_path / "work"
    work.mkdir()
    target = work / "data"

    blob_storage: dict[str, bytes] = {}
    fail_blob_get = True

    class _StoreHandler(http.server.BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            blob_storage[self.path] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            if fail_blob_get:
                # Simulate the destination directory appearing while blob pull is running, then failing.
                target.mkdir(exist_ok=True)
                (target / "concurrent.txt").write_bytes(b"from-concurrent")
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = blob_storage.get(self.path, b"")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StoreHandler)
    store_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    exec_argvs: list[list[str]] = []

    class _RealShServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            exec_argvs.append(argv)
            env = {**os.environ, **dict(first.start.env)}
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out_q: asyncio.Queue[Any] = asyncio.Queue()

            async def pump_stdin() -> None:
                assert proc.stdin is not None
                try:
                    async for req in request_iterator:
                        which = req.WhichOneof("frame")
                        if which == "stdin":
                            proc.stdin.write(req.stdin)
                            await proc.stdin.drain()
                        elif which == "stdin_eof":
                            break
                except Exception:
                    pass
                finally:
                    with contextlib.suppress(Exception):
                        proc.stdin.close()

            async def pump_stream(sr: asyncio.StreamReader, kind: int) -> None:
                while True:
                    chunk = await sr.read(16384)
                    if not chunk:
                        return
                    await out_q.put(session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=kind, chunk=chunk)))

            assert proc.stdout is not None and proc.stderr is not None
            t_in = asyncio.create_task(pump_stdin())
            t_out = asyncio.create_task(pump_stream(proc.stdout, session_pb2.STREAM_STDOUT))
            t_err = asyncio.create_task(pump_stream(proc.stderr, session_pb2.STREAM_STDERR))

            async def waiter() -> None:
                await asyncio.gather(t_out, t_err)
                rc = await proc.wait()
                await out_q.put(session_pb2.ExecServerFrame(exit_code=rc))
                await out_q.put(None)

            t_wait = asyncio.create_task(waiter())
            try:
                while True:
                    item = await out_q.get()
                    if item is None:
                        break
                    yield item
            finally:
                for t in (t_in, t_out, t_err, t_wait):
                    if not t.done():
                        t.cancel()
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                await asyncio.gather(t_in, t_out, t_err, t_wait, return_exceptions=True)

    grpc_server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RealShServicer(), grpc_server)
    grpc_port = grpc_server.add_insecure_port("127.0.0.1:0")
    await grpc_server.start()
    broker_url = f"127.0.0.1:{grpc_port}"

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/transfers"):
            body = json.loads(request.content.decode())
            key = f"/b/{body['sha256']}"
            return httpx.Response(
                200,
                json={
                    "reused": False,
                    "upload_url": f"{store_url}{key}",
                    "download_url": f"{store_url}{key}",
                },
            )
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        sandbox_broker_insecure=True,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(api_handler)),
    )
    sb = AsyncSandbox(client, {"id": "sb_cp_to_fb", "name": "fb", "status": "active"})
    try:
        assert not target.exists()
        await sb.cp_to(src_data, str(target), use_blob_transfer=True, blob_threshold_bytes=16)

        assert len(exec_argvs) == 2
        assert exec_argvs[-1][-1] == "new"
        assert (target / "a.txt").read_bytes() == b"alpha-" * 20
        assert (target / "b.txt").read_bytes() == b"beta-" * 20
        assert (target / "concurrent.txt").read_bytes() == b"from-concurrent"
        assert not (target / "data").exists(), "gRPC fallback after target appeared must not nest into data/data"
    finally:
        await client.aclose_sandbox_streams()
        httpd.shutdown()
        httpd.server_close()
        await grpc_server.stop(grace=0.5)


async def test_blob_cp_to_grpc_fallback_handles_vanished_dir_and_single_file_dir_race(
    tmp_path: Path,
) -> None:
    """gRPC fallback creates target if saved 'dir' vanished, and single-file fallback does not pass 'new' over a dir."""
    src_dir = tmp_path / "pkg"
    src_dir.mkdir()
    (src_dir / "one.txt").write_bytes(b"one-" * 16)

    src_file = tmp_path / "note.txt"
    src_file.write_bytes(b"file-body-" * 10)

    work = tmp_path / "work"
    work.mkdir()
    vanished_target = work / "vanished"
    vanished_target.mkdir()
    empty_dir_target = work / "empty_dir"
    nonempty_dir_target = work / "nonempty_dir"

    blob_storage: dict[str, bytes] = {}
    on_get_action: list[str] = ["vanish"]

    class _StoreHandler(http.server.BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            blob_storage[self.path] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            action = on_get_action[0]
            if action == "vanish" and vanished_target.exists():
                vanished_target.rmdir()
            elif action == "make_empty_dir":
                empty_dir_target.mkdir(exist_ok=True)
            elif action == "make_nonempty_dir":
                nonempty_dir_target.mkdir(exist_ok=True)
                (nonempty_dir_target / "existing.txt").write_bytes(b"stay")
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StoreHandler)
    store_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    exec_argvs: list[list[str]] = []

    class _RealShServicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            first = await request_iterator.__anext__()
            argv = list(first.start.argv)
            exec_argvs.append(argv)
            env = {**os.environ, **dict(first.start.env)}
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out_q: asyncio.Queue[Any] = asyncio.Queue()

            async def pump_stdin() -> None:
                assert proc.stdin is not None
                try:
                    async for req in request_iterator:
                        which = req.WhichOneof("frame")
                        if which == "stdin":
                            proc.stdin.write(req.stdin)
                            await proc.stdin.drain()
                        elif which == "stdin_eof":
                            break
                except Exception:
                    pass
                finally:
                    with contextlib.suppress(Exception):
                        proc.stdin.close()

            async def pump_stream(sr: asyncio.StreamReader, kind: int) -> None:
                while True:
                    chunk = await sr.read(16384)
                    if not chunk:
                        return
                    await out_q.put(session_pb2.ExecServerFrame(data=session_pb2.ExecData(stream=kind, chunk=chunk)))

            assert proc.stdout is not None and proc.stderr is not None
            t_in = asyncio.create_task(pump_stdin())
            t_out = asyncio.create_task(pump_stream(proc.stdout, session_pb2.STREAM_STDOUT))
            t_err = asyncio.create_task(pump_stream(proc.stderr, session_pb2.STREAM_STDERR))

            async def waiter() -> None:
                await asyncio.gather(t_out, t_err)
                rc = await proc.wait()
                await out_q.put(session_pb2.ExecServerFrame(exit_code=rc))
                await out_q.put(None)

            t_wait = asyncio.create_task(waiter())
            try:
                while True:
                    item = await out_q.get()
                    if item is None:
                        break
                    yield item
            finally:
                for t in (t_in, t_out, t_err, t_wait):
                    if not t.done():
                        t.cancel()
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                await asyncio.gather(t_in, t_out, t_err, t_wait, return_exceptions=True)

    grpc_server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_RealShServicer(), grpc_server)
    grpc_port = grpc_server.add_insecure_port("127.0.0.1:0")
    await grpc_server.start()
    broker_url = f"127.0.0.1:{grpc_port}"

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "token": "jwt",
                    "broker_url": f"http://{broker_url}",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith("/transfers"):
            body = json.loads(request.content.decode())
            key = f"/b/{body['sha256']}"
            return httpx.Response(
                200,
                json={
                    "reused": False,
                    "upload_url": f"{store_url}{key}",
                    "download_url": f"{store_url}{key}",
                },
            )
        raise AssertionError(request.url)

    client = AsyncHedra(
        api_key="test-key",
        sandbox_broker_insecure=True,
        httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(api_handler)),
    )
    sb = AsyncSandbox(client, {"id": "sb_cp_to_edges", "name": "edges", "status": "active"})
    try:
        # (a) Saved mode is 'dir', but target directory disappeared before fallback -> creates target cleanly.
        on_get_action[0] = "vanish"
        await sb.cp_to(src_dir, str(vanished_target), use_blob_transfer=True, blob_threshold_bytes=16)
        assert exec_argvs[-1][-1] == "dir"
        assert vanished_target.is_dir()
        assert (vanished_target / "one.txt").read_bytes() == b"one-" * 16

        # (b1) Single-file upload where an empty directory appears at destination -> does not replace dir.
        on_get_action[0] = "make_empty_dir"
        await sb.cp_to(src_file, str(empty_dir_target), use_blob_transfer=True, blob_threshold_bytes=16)
        assert exec_argvs[-1][-1] != "new"
        assert empty_dir_target.is_dir()
        assert (empty_dir_target / "note.txt").read_bytes() == b"file-body-" * 10

        # (b2) Single-file upload where a non-empty directory appears at destination -> places file inside dir.
        on_get_action[0] = "make_nonempty_dir"
        await sb.cp_to(src_file, str(nonempty_dir_target), use_blob_transfer=True, blob_threshold_bytes=16)
        assert exec_argvs[-1][-1] != "new"
        assert nonempty_dir_target.is_dir()
        assert (nonempty_dir_target / "existing.txt").read_bytes() == b"stay"
        assert (nonempty_dir_target / "note.txt").read_bytes() == b"file-body-" * 10

        # (b3) Direct stream.cp_to with single file and _resolved_mode="new" also omits 'new' over a dir.
        direct_empty_dir = work / "direct_empty_dir"
        direct_empty_dir.mkdir()
        await sb.stream.cp_to(src_file, str(direct_empty_dir), _resolved_mode="new")
        assert exec_argvs[-1][-1] != "new"
        assert direct_empty_dir.is_dir()
        assert (direct_empty_dir / "note.txt").read_bytes() == b"file-body-" * 10
    finally:
        await client.aclose_sandbox_streams()
        httpd.shutdown()
        httpd.server_close()
        await grpc_server.stop(grace=0.5)


def test_extract_tar_preserves_backup_and_warns_when_rollback_restore_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When restoring a stashed backup raises OSError during rollback, the backup remains on disk and is warned."""

    def build_links_tar(tf: tarfile.TarFile) -> None:
        target = tarfile.TarInfo("pkg/target.txt")
        data = b"target-data"
        target.size = len(data)
        tf.addfile(target, io.BytesIO(data))
        for link_name in ("pkg/link1", "pkg/link2"):
            sym = tarfile.TarInfo(link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "target.txt"
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_links_tar)
    dest = tmp_path / "rollback_restore_fail"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "link1").write_bytes(b"original-1")
    (pkg_dir / "link2").write_bytes(b"original-2")

    real_symlink = os.symlink
    real_replace = os.replace
    symlink_calls = 0

    def failing_symlink(src: str, dst: str) -> None:
        nonlocal symlink_calls
        symlink_calls += 1
        if symlink_calls == 1:
            real_symlink(src, dst)
            return
        raise OSError(errno.ENOSPC, "No space left on device")

    def failing_restore_replace(src: str, dst: str) -> None:
        if os.path.basename(src).startswith(".hedra-link-bak."):
            raise OSError(errno.EIO, "Simulated restore failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "symlink", failing_symlink)
    monkeypatch.setattr(os, "replace", failing_restore_replace)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        with pytest.raises(OSError, match="No space left on device"):
            _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os, "symlink", real_symlink)
    monkeypatch.setattr(os, "replace", real_replace)

    backups = sorted(p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak."))
    assert len(backups) == 2
    assert sorted(p.read_bytes() for p in backups) == [b"original-1", b"original-2"]
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    for backup in backups:
        assert any(str(backup) in msg for msg in warning_messages), (
            f"expected warning naming preserved backup {backup}, got {warning_messages}"
        )


async def test_tty_reconnect_shields_shared_caller_future_on_timeout() -> None:
    """When two sessions share one custom-minter Future, a timeout in one does not cancel the Future for the other."""
    received_tokens: list[str] = []

    class _Servicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            auth = dict(context.invocation_metadata()).get("authorization", "")
            received_tokens.append(auth)
            if auth == "Bearer stale-tok":
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"resolved-ok")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    loop = asyncio.get_running_loop()
    shared_fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
    both_waiting = asyncio.Event()

    class _SharedFutureManager:
        def __init__(self) -> None:
            self.refresh_calls = 0

        def get_session(
            self,
            sandbox_id: str,
            replica: int = 0,
            *,
            force_refresh: bool = False,
            stale_token: str | None = None,
            scopes: Any = None,
        ) -> asyncio.Future[tuple[Any, SessionCredentials]]:
            if force_refresh:
                self.refresh_calls += 1
                if self.refresh_calls >= 2:
                    both_waiting.set()
                return shared_fut
            fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
            creds = SessionCredentials(
                token="stale-tok",
                broker_url=f"127.0.0.1:{port}",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            fut.set_result((channel, creds))
            return fut

        def invalidate(self, sandbox_id: str, replica: int = 0, *, token: str | None = None) -> None:
            return

    mgr = _SharedFutureManager()
    stream = AsyncSandboxStream(mgr, "sb_shared_fut")  # type: ignore[arg-type]

    async def run_session(timeout_s: float) -> tuple[bytes, int | None, bool]:
        async with stream.exec_tty(["sh"], timeout=timeout_s) as tty:
            tty._client_deadline = time.monotonic() + timeout_s
            chunks = [c async for c in tty.read_output()]
            return b"".join(chunks), tty.exit_code, tty.timed_out

    try:
        task_a = asyncio.create_task(run_session(0.15))
        task_b = asyncio.create_task(run_session(5.0))

        await asyncio.wait_for(both_waiting.wait(), timeout=2.0)

        out_a, code_a, timed_out_a = await task_a
        assert out_a == b""
        assert code_a == 124
        assert timed_out_a is True
        assert not shared_fut.cancelled()
        assert not shared_fut.done()

        fresh_creds = SessionCredentials(
            token="shared-minted-tok",
            broker_url=f"127.0.0.1:{port}",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        shared_fut.set_result((channel, fresh_creds))

        out_b, code_b, timed_out_b = await task_b
        assert out_b == b"resolved-ok"
        assert code_b == 0
        assert timed_out_b is False
        assert mgr.refresh_calls == 2
        assert "Bearer shared-minted-tok" in received_tokens
    finally:
        await channel.close()
        await server.stop(grace=0.5)


async def test_tty_reconnect_caller_future_timeout_error_propagates_and_deadline_preserves_shared_future() -> None:
    """A caller-owned Future failing with TimeoutError propagates as an error rather than exit code 124."""
    received_tokens: list[str] = []

    class _Servicer(session_pb2_grpc.SessionServiceServicer):
        async def Exec(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:
            await request_iterator.__anext__()
            auth = dict(context.invocation_metadata()).get("authorization", "")
            received_tokens.append(auth)
            if auth == "Bearer stale-tok":
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, "expired")
            yield session_pb2.ExecServerFrame(
                data=session_pb2.ExecData(stream=session_pb2.STREAM_STDOUT, chunk=b"shared-ok")
            )
            yield session_pb2.ExecServerFrame(exit_code=0)

    server = grpc.aio.server()
    session_pb2_grpc.add_SessionServiceServicer_to_server(_Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    loop = asyncio.get_running_loop()
    mode = "fail_timeout"
    timeout_exc_cls: type[Exception] = TimeoutError
    shared_fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
    both_waiting = asyncio.Event()

    class _FutureManager:
        def __init__(self) -> None:
            self.shared_refresh_calls = 0

        def get_session(
            self,
            sandbox_id: str,
            replica: int = 0,
            *,
            force_refresh: bool = False,
            stale_token: str | None = None,
            scopes: Any = None,
        ) -> asyncio.Future[tuple[Any, SessionCredentials]]:
            if force_refresh:
                if mode == "fail_timeout":
                    err_fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
                    err_fut.set_exception(timeout_exc_cls("upstream session minter timed out"))
                    return err_fut
                self.shared_refresh_calls += 1
                if self.shared_refresh_calls >= 2:
                    both_waiting.set()
                return shared_fut
            fut: asyncio.Future[tuple[Any, SessionCredentials]] = loop.create_future()
            creds = SessionCredentials(
                token="stale-tok",
                broker_url=f"127.0.0.1:{port}",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            fut.set_result((channel, creds))
            return fut

        def invalidate(self, sandbox_id: str, replica: int = 0, *, token: str | None = None) -> None:
            return

    mgr = _FutureManager()
    stream = AsyncSandboxStream(mgr, "sb_caller_fut_timeout")  # type: ignore[arg-type]

    try:
        # 1. With a client deadline active, a caller Future failing with TimeoutError or asyncio.TimeoutError
        #    propagates as SandboxStreamError instead of returning exit code 124.
        for exc_cls in (TimeoutError, asyncio.TimeoutError):
            timeout_exc_cls = exc_cls
            with pytest.raises(SandboxStreamError) as exc_with_deadline:
                async with stream.exec_tty(["sh"], timeout=5.0) as tty:
                    tty._client_deadline = time.monotonic() + 5.0
                    async for _ in tty.read_output():
                        pass
            assert exc_with_deadline.value.code == "internal"
            assert isinstance(exc_with_deadline.value.__cause__, exc_cls)
            assert tty.timed_out is False
            assert tty.exit_code is None

        # 2. Without a client deadline, a caller Future failing with TimeoutError also propagates cleanly.
        timeout_exc_cls = TimeoutError
        with pytest.raises(SandboxStreamError) as exc_no_deadline:
            async with stream.exec_tty(["sh"]) as tty_nd:
                assert tty_nd._client_deadline is None
                async for _ in tty_nd.read_output():
                    pass
        assert exc_no_deadline.value.code == "internal"
        assert isinstance(exc_no_deadline.value.__cause__, TimeoutError)
        assert tty_nd.timed_out is False
        assert tty_nd.exit_code is None

        # 3. A client deadline expiry still leaves a shared caller Future uncancelled for another waiter.
        mode = "shared"

        async def run_shared(timeout_s: float) -> tuple[bytes, int | None, bool]:
            async with stream.exec_tty(["sh"], timeout=timeout_s) as tty_shared:
                tty_shared._client_deadline = time.monotonic() + timeout_s
                chunks = [c async for c in tty_shared.read_output()]
                return b"".join(chunks), tty_shared.exit_code, tty_shared.timed_out

        task_a = asyncio.create_task(run_shared(0.15))
        task_b = asyncio.create_task(run_shared(5.0))
        await asyncio.wait_for(both_waiting.wait(), timeout=2.0)

        out_a, code_a, timed_out_a = await task_a
        assert out_a == b""
        assert code_a == 124
        assert timed_out_a is True
        assert not shared_fut.cancelled()
        assert not shared_fut.done()

        shared_fut.set_result(
            (
                channel,
                SessionCredentials(
                    token="fresh-shared-tok",
                    broker_url=f"127.0.0.1:{port}",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                ),
            )
        )
        out_b, code_b, timed_out_b = await task_b
        assert out_b == b"shared-ok"
        assert code_b == 0
        assert timed_out_b is False
        assert "Bearer fresh-shared-tok" in received_tokens
    finally:
        await channel.close()
        await server.stop(grace=0.5)


def test_blob_pull_gnu_tar_passes_preserve_permissions_under_restrictive_umask(tmp_path: Path) -> None:
    """Initial staging respects umask (no -p), while GNU tar merge passes --no-overwrite-dir -p."""
    real_tar = shutil.which("tar")
    real_mv = shutil.which("mv")
    if real_tar is None or real_mv is None:
        pytest.skip("tar/mv not installed")
    probe = subprocess.run(
        [real_tar, "--no-overwrite-dir", "--version"],
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("GNU tar with --no-overwrite-dir not available")

    def build_tar(tf: tarfile.TarFile) -> None:
        root_dir = tarfile.TarInfo("pkg")
        root_dir.type = tarfile.DIRTYPE
        root_dir.mode = 0o775
        tf.addfile(root_dir)
        sub_dir = tarfile.TarInfo("pkg/sub")
        sub_dir.type = tarfile.DIRTYPE
        sub_dir.mode = 0o775
        tf.addfile(sub_dir)
        script_info = tarfile.TarInfo("pkg/script.sh")
        script_info.mode = 0o775
        script_info.size = 4
        tf.addfile(script_info, io.BytesIO(b"#!/x"))
        group_info = tarfile.TarInfo("pkg/group.txt")
        group_info.mode = 0o664
        group_info.size = 5
        tf.addfile(group_info, io.BytesIO(b"group"))
        world_info = tarfile.TarInfo("pkg/world.txt")
        world_info.mode = 0o777
        world_info.size = 5
        tf.addfile(world_info, io.BytesIO(b"world"))
        suid_info = tarfile.TarInfo("pkg/suid.sh")
        suid_info.mode = 0o4755
        suid_info.size = 4
        tf.addfile(suid_info, io.BytesIO(b"#!/s"))

    payload = gzip.compress(_make_tar_bytes(build_tar))
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/race":
                fetch_started.set()
                release_fetch.wait(timeout=5.0)
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    tar_log = tmp_path / "gnu_tar_argv.log"
    fake_bin_merge = tmp_path / "gnu_tar_wrap_merge"
    fake_bin_merge.mkdir()
    tar_wrap_merge = fake_bin_merge / "tar"
    tar_wrap_merge.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{tar_log}"\nexec "{real_tar}" "$@"\n',
        encoding="utf-8",
    )
    tar_wrap_merge.chmod(0o755)

    mv_wrap = fake_bin_merge / "mv"
    mv_wrap.write_text(
        f'#!/bin/sh\nfor arg in "$@"; do\n  if [ "$arg" = "-T" ]; then exit 1; fi\ndone\nexec "{real_mv}" "$@"\n',
        encoding="utf-8",
    )
    mv_wrap.chmod(0o755)

    fake_bin_stage = tmp_path / "gnu_tar_wrap_stage"
    fake_bin_stage.mkdir()
    tar_wrap_stage = fake_bin_stage / "tar"
    tar_wrap_stage.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{tar_log}"\nexec "{real_tar}" "$@"\n',
        encoding="utf-8",
    )
    tar_wrap_stage.chmod(0o755)

    env_merge = {
        **os.environ,
        "PATH": f"{fake_bin_merge}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    env_stage = {
        **os.environ,
        "PATH": f"{fake_bin_stage}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0

    try:
        base_url = f"http://127.0.0.1:{port}"

        # 1. Existing 0700 target dir stays 0700; non-root staging applies umask 0022 and strips setuid,
        #    while GNU tar merge passes --no-overwrite-dir -p.
        parent1 = tmp_path / "merge_existing"
        parent1.mkdir()
        target1 = parent1 / "dest"
        fetch_started.clear()
        release_fetch.clear()
        proc1 = subprocess.Popen(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target1), str(parent1), "pkg", "dest"],
            env={**env_merge, "_HEDRA_TRANSFER_URL": f"{base_url}/race"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            umask=0o022,
        )
        assert fetch_started.wait(timeout=5.0)
        target1.mkdir(mode=0o700)
        target1.chmod(0o700)
        (target1 / "keep.txt").write_bytes(b"keep")
        release_fetch.set()
        _out1, err1 = proc1.communicate(timeout=10.0)
        assert proc1.returncode == 0, err1
        assert stat.S_IMODE(target1.stat().st_mode) == 0o700
        if is_root:
            assert stat.S_IMODE((target1 / "sub").stat().st_mode) == 0o775
            assert stat.S_IMODE((target1 / "script.sh").stat().st_mode) == 0o775
            assert stat.S_IMODE((target1 / "group.txt").stat().st_mode) == 0o664
        else:
            assert stat.S_IMODE((target1 / "sub").stat().st_mode) == (0o775 & ~0o022)
            assert stat.S_IMODE((target1 / "script.sh").stat().st_mode) == (0o775 & ~0o022)
            assert stat.S_IMODE((target1 / "group.txt").stat().st_mode) == (0o664 & ~0o022)
            assert stat.S_IMODE((target1 / "world.txt").stat().st_mode) == (0o777 & ~0o022)
            suid_mode_1 = stat.S_IMODE((target1 / "suid.sh").stat().st_mode)
            assert suid_mode_1 == (0o755 & ~0o022)
            assert not (suid_mode_1 & stat.S_ISUID)
        assert (target1 / "keep.txt").read_bytes() == b"keep"

        tar_calls_1 = tar_log.read_text(encoding="utf-8").splitlines()
        staging_calls_1 = [line.split() for line in tar_calls_1 if "-xzf" in line.split()]
        assert staging_calls_1, f"expected initial staging tar -xzf call, got {tar_calls_1}"
        assert all("-p" not in argv for argv in staging_calls_1), (
            f"initial staging tar must not pass -p, got {staging_calls_1}"
        )
        assert any(
            "--no-overwrite-dir" in line.split() and "-p" in line.split() and "-xf" in line.split()
            for line in tar_calls_1
        ), f"expected GNU tar merge extract with --no-overwrite-dir and -p, got {tar_calls_1}"

        # 2. Fresh target dir with mv -T unavailable applies restrictive umask 0077 on non-root staging
        #    and keeps --no-overwrite-dir -p on the GNU tar merge path.
        tar_log.write_text("", encoding="utf-8")
        parent2 = tmp_path / "merge_fresh"
        parent2.mkdir()
        target2 = parent2 / "dest"
        proc2 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target2), str(parent2), "pkg", "dest"],
            env={**env_merge, "_HEDRA_TRANSFER_URL": f"{base_url}/fresh"},
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            umask=0o077,
        )
        assert proc2.returncode == 0, proc2.stderr
        if is_root:
            assert stat.S_IMODE(target2.stat().st_mode) == 0o775
            assert stat.S_IMODE((target2 / "sub").stat().st_mode) == 0o775
            assert stat.S_IMODE((target2 / "script.sh").stat().st_mode) == 0o775
            assert stat.S_IMODE((target2 / "group.txt").stat().st_mode) == 0o664
        else:
            assert stat.S_IMODE(target2.stat().st_mode) == (0o775 & ~0o077)
            assert stat.S_IMODE((target2 / "sub").stat().st_mode) == (0o775 & ~0o077)
            assert stat.S_IMODE((target2 / "script.sh").stat().st_mode) == (0o775 & ~0o077)
            assert stat.S_IMODE((target2 / "group.txt").stat().st_mode) == (0o664 & ~0o077)
            assert stat.S_IMODE((target2 / "world.txt").stat().st_mode) == (0o777 & ~0o077)
            suid_mode_2 = stat.S_IMODE((target2 / "suid.sh").stat().st_mode)
            assert suid_mode_2 == (0o755 & ~0o077)
            assert not (suid_mode_2 & stat.S_ISUID)
        tar_calls_2 = tar_log.read_text(encoding="utf-8").splitlines()
        staging_calls_2 = [line.split() for line in tar_calls_2 if "-xzf" in line.split()]
        assert staging_calls_2, f"expected initial staging tar -xzf call, got {tar_calls_2}"
        assert all("-p" not in argv for argv in staging_calls_2), (
            f"initial staging tar must not pass -p, got {staging_calls_2}"
        )
        assert any(
            "--no-overwrite-dir" in line.split() and "-p" in line.split() and "-xf" in line.split()
            for line in tar_calls_2
        ), f"expected GNU tar merge extract with --no-overwrite-dir and -p, got {tar_calls_2}"

        # 3. Direct fresh upload (mv -T succeeds) does not preserve 0777 or setuid bits under non-root umask.
        tar_log.write_text("", encoding="utf-8")
        parent3 = tmp_path / "direct_fresh"
        parent3.mkdir()
        target3 = parent3 / "dest"
        proc3 = subprocess.run(
            ["sh", "-c", sandbox_mod._BLOB_PULL_SCRIPT, "cp", str(target3), str(parent3), "pkg", "dest"],
            env={**env_stage, "_HEDRA_TRANSFER_URL": f"{base_url}/direct"},
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            umask=0o022,
        )
        assert proc3.returncode == 0, proc3.stderr
        if not is_root:
            assert stat.S_IMODE((target3 / "world.txt").stat().st_mode) == (0o777 & ~0o022)
            suid_mode_3 = stat.S_IMODE((target3 / "suid.sh").stat().st_mode)
            assert suid_mode_3 == (0o755 & ~0o022)
            assert not (suid_mode_3 & stat.S_ISUID)
            assert stat.S_IMODE((target3 / "group.txt").stat().st_mode) == (0o664 & ~0o022)
        tar_calls_3 = tar_log.read_text(encoding="utf-8").splitlines()
        staging_calls_3 = [line.split() for line in tar_calls_3 if "-xzf" in line.split()]
        assert staging_calls_3, f"expected initial staging tar -xzf call, got {tar_calls_3}"
        assert all("-p" not in argv for argv in staging_calls_3), (
            f"initial staging tar must not pass -p, got {staging_calls_3}"
        )
    finally:
        release_fetch.set()
        server.shutdown()
        server.server_close()


def test_extract_tar_rollback_skips_reused_inode_foreign_entry_and_preserves_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Matching (st_dev, st_ino) for a foreign regular file or symlink with a different target preserves backup."""

    class _ReusedInodeStat:
        def __init__(self, base: os.stat_result, *, st_dev: int, st_ino: int, st_ctime_ns: int) -> None:
            self._base = base
            self.st_dev = st_dev
            self.st_ino = st_ino
            self.st_ctime_ns = st_ctime_ns

        def __getattr__(self, name: str) -> Any:
            return getattr(self._base, name)

    def build_links_tar(tf: tarfile.TarFile) -> None:
        target = tarfile.TarInfo("pkg/target.txt")
        data = b"target-data"
        target.size = len(data)
        tf.addfile(target, io.BytesIO(data))
        for link_name in ("pkg/link1", "pkg/link2", "pkg/link3"):
            sym = tarfile.TarInfo(link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "target.txt"
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_links_tar)
    dest = tmp_path / "rollback_inode_reuse"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    link1_path = pkg_dir / "link1"
    link2_path = pkg_dir / "link2"
    link3_path = pkg_dir / "link3"
    link1_path.write_bytes(b"original-1")
    link2_path.write_bytes(b"original-2")
    link3_path.write_bytes(b"original-3")

    real_symlink = os.symlink
    real_lstat = os.lstat
    real_readlink = os.readlink
    symlink_calls = 0
    created_stats: dict[str, os.stat_result] = {}
    foreign_replaced = False
    rollback_readlink_calls: list[str] = []
    tracked_links = {str(link1_path), str(link2_path)}

    def racing_symlink(src: str, dst: str) -> None:
        nonlocal symlink_calls, foreign_replaced
        symlink_calls += 1
        if symlink_calls <= 2:
            real_symlink(src, dst)
            dst_path = os.fspath(dst)
            if dst_path in tracked_links:
                created_stats[dst_path] = real_lstat(dst_path)
            return
        # Simulate another process replacing link1 with a regular file and link2 with a symlink to a different target.
        link1_path.unlink()
        link1_path.write_bytes(b"foreign-process-file")
        link2_path.unlink()
        real_symlink("other-target.txt", str(link2_path))
        foreign_replaced = True
        raise OSError(errno.ENOSPC, "No space left on device")

    def reused_inode_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_lstat(path, *args, **kwargs)
        p = os.fspath(path)
        if foreign_replaced and p in created_stats:
            orig = created_stats[p]
            return _ReusedInodeStat(
                st,
                st_dev=orig.st_dev,
                st_ino=orig.st_ino,
                st_ctime_ns=orig.st_ctime_ns,
            )
        return st

    def tracking_readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
        p = os.fspath(path)
        if foreign_replaced:
            rollback_readlink_calls.append(p)
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "symlink", racing_symlink)
    monkeypatch.setattr(os, "lstat", reused_inode_lstat)
    monkeypatch.setattr(os, "readlink", tracking_readlink)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        with pytest.raises(OSError, match="No space left on device"):
            _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os, "symlink", real_symlink)
    monkeypatch.setattr(os, "lstat", real_lstat)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert str(link1_path) in created_stats
    assert str(link2_path) in created_stats
    assert stat.S_ISLNK(created_stats[str(link1_path)].st_mode)
    assert stat.S_ISLNK(created_stats[str(link2_path)].st_mode)
    # Rollback rejects link1 at S_ISLNK without calling os.readlink, and reaches os.readlink for link2.
    assert str(link1_path) not in rollback_readlink_calls
    assert str(link2_path) in rollback_readlink_calls
    # Foreign regular file at link1 was NOT overwritten or unlinked.
    assert not link1_path.is_symlink()
    assert link1_path.read_bytes() == b"foreign-process-file"
    # Foreign symlink with different target at link2 was NOT overwritten or unlinked.
    assert link2_path.is_symlink()
    assert os.readlink(link2_path) == "other-target.txt"
    # link3 (which failed during symlink creation) was rolled back normally.
    assert not link3_path.is_symlink()
    assert link3_path.read_bytes() == b"original-3"
    # Stashed backups for link1 and link2 were preserved on disk and logged in warnings.
    backups = sorted(p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak."))
    assert len(backups) == 2
    assert {b.read_bytes() for b in backups} == {b"original-1", b"original-2"}
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    for path_str, expected_bytes in ((str(link1_path), b"original-1"), (str(link2_path), b"original-2")):
        matching_backup = next(b for b in backups if b.read_bytes() == expected_bytes)
        assert any(path_str in msg and str(matching_backup) in msg for msg in warning_messages), (
            f"expected warning naming {path_str} and preserved backup {matching_backup}, got {warning_messages}"
        )


def test_extract_tar_rollback_removes_escaping_symlink_after_ctime_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An escaping symlink whose st_ctime_ns changed before rollback is still removed and its backup restored."""

    class _MutatedCtimeStat:
        def __init__(self, base: os.stat_result, *, st_ctime_ns: int) -> None:
            self._base = base
            self.st_ctime_ns = st_ctime_ns

        def __getattr__(self, name: str) -> Any:
            return getattr(self._base, name)

    def build_tar(tf: tarfile.TarFile) -> None:
        safe_file = tarfile.TarInfo("pkg/target")
        data = b"inside"
        safe_file.size = len(data)
        tf.addfile(safe_file, io.BytesIO(data))
        for link_name in ("pkg/escape", "pkg/escape_fresh"):
            sym = tarfile.TarInfo(link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "target"
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    alias_dir = tmp_path / "aliases"
    alias_dir.mkdir()

    dest = tmp_path / "rollback_ctime_change"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    escape_path = pkg_dir / "escape"
    escape_fresh_path = pkg_dir / "escape_fresh"
    target_path = pkg_dir / "target"
    escape_path.write_bytes(b"original-escape")

    real_realpath = os.path.realpath
    real_lstat = os.lstat
    mutated = False
    rollback_lstat_hits = 0

    def racing_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated
        p = os.fspath(path)
        if not mutated and p in (str(escape_path), str(escape_fresh_path)):
            mutated = True
            # Replace target with a symlink pointing outside dest so created links escape on realpath check.
            target_path.unlink()
            os.symlink(str(outside_dir), str(target_path))
            # Create hard links to the created symlinks (updating real inode ctime on POSIX filesystems).
            with contextlib.suppress(OSError):
                os.link(str(escape_path), str(alias_dir / "escape_hardlink"), follow_symlinks=False)
            with contextlib.suppress(OSError):
                os.link(str(escape_fresh_path), str(alias_dir / "escape_fresh_hardlink"), follow_symlinks=False)
        return real_realpath(path, *args, **kwargs)

    def mutated_ctime_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal rollback_lstat_hits
        st = real_lstat(path, *args, **kwargs)
        p = os.fspath(path)
        if mutated and p in (str(escape_path), str(escape_fresh_path)):
            rollback_lstat_hits += 1
            return _MutatedCtimeStat(st, st_ctime_ns=st.st_ctime_ns + 1_000_000_000)
        return st

    monkeypatch.setattr(os.path, "realpath", racing_realpath)
    monkeypatch.setattr(os, "lstat", mutated_ctime_lstat)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "lstat", real_lstat)

    assert mutated is True
    assert rollback_lstat_hits >= 2
    # Escaping symlink with a pre-existing file was removed and its original file restored.
    assert not escape_path.is_symlink()
    assert escape_path.read_bytes() == b"original-escape"
    # Escaping symlink without a pre-existing file was unlinked.
    assert not escape_fresh_path.exists()
    assert not escape_fresh_path.is_symlink()
    # No stale backup files remain on disk.
    backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert backups == []
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("dropping unsafe symlink" in msg and "pkg/escape" in msg for msg in warning_messages)


def test_extract_tar_iterative_symlink_rollback_drops_transitively_escaping_links(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rolling back an unsafe symlink that restores a pre-existing link re-checks remaining created links to fixpoint."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "pkg").mkdir(parents=True)
    (elsewhere / "pkg" / "ok").write_bytes(b"outside-secret")

    dest = tmp_path / "dest"
    pkg_dir = dest / "pkg"
    (pkg_dir / "deep" / "er").mkdir(parents=True)
    os.symlink("..", pkg_dir / "u")
    os.symlink(str(elsewhere), pkg_dir / "l")

    def build_tar(tf: tarfile.TarFile) -> None:
        for member_name, linkname in (
            ("pkg/z", "deep/er"),
            ("pkg/u", os.path.realpath(pkg_dir / "deep")),
            ("pkg/l", "u"),
            ("pkg/m", "l/pkg/ok"),
        ):
            sym = tarfile.TarInfo(member_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = linkname
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)

    # Safe archive link z remains in place.
    assert (pkg_dir / "z").is_symlink()
    assert os.readlink(pkg_dir / "z") == "deep/er"
    # Pre-existing u and l symlinks are preserved/restored.
    assert (pkg_dir / "u").is_symlink()
    assert os.readlink(pkg_dir / "u") == ".."
    assert (pkg_dir / "l").is_symlink()
    assert os.readlink(pkg_dir / "l") == str(elsewhere)
    # Archive link m escapes via restored pre-existing l -> elsewhere, so fixpoint rollback must drop m too.
    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()
    # No stale backup files remain on disk.
    backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert backups == []
    # Warnings logged for skipping pkg/u and dropping both pkg/l and pkg/m.
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("skipping unsafe symlink" in msg and "pkg/u" in msg for msg in warning_messages)
    assert any("dropping unsafe symlink" in msg and "pkg/l" in msg for msg in warning_messages)
    assert any("dropping unsafe symlink" in msg and "pkg/m" in msg for msg in warning_messages)


def test_extract_tar_symlink_rollback_groups_same_inode_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Created symlink entries aliasing the same (st_dev, st_ino) are dropped together on rollback."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    dest = tmp_path / "same_inode_dest"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    alias_a = pkg_dir / "Link"
    alias_b = pkg_dir / "link"
    unrelated = pkg_dir / "keep"
    alias_a.write_bytes(b"original-alias-a")
    if alias_b.exists():
        pytest.skip("requires a case-sensitive filesystem")

    def build_tar(tf: tarfile.TarFile) -> None:
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        for member_name in ("pkg/Link", "pkg/link", "pkg/keep"):
            sym = tarfile.TarInfo(member_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "ok.txt"
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)

    real_lstat = os.lstat
    real_realpath = os.path.realpath
    real_unlink = os.unlink
    alias_b_created = False
    alias_b_rolled_back = False

    def aliasing_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal alias_b_created
        p = os.fspath(path)
        st = real_lstat(path, *args, **kwargs)
        if p == str(alias_b) and stat.S_ISLNK(st.st_mode):
            alias_b_created = True
        # While alias_b is live (before rollback removes it), alias_a aliases alias_b's (st_dev, st_ino).
        if p == str(alias_a) and alias_b_created and not alias_b_rolled_back:
            return real_lstat(str(alias_b))
        return st

    def escaping_b_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        p = os.fspath(path)
        # Only alias_b reports an outside path; alias_a reports inside so dropping alias_a proves same-inode grouping.
        if p == str(alias_b) and alias_b_created and not alias_b_rolled_back:
            return str(outside_dir)
        return real_realpath(path, *args, **kwargs)

    def tracking_unlink(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal alias_b_rolled_back
        if os.fspath(path) == str(alias_b):
            alias_b_rolled_back = True
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", aliasing_lstat)
    monkeypatch.setattr(os.path, "realpath", escaping_b_realpath)
    monkeypatch.setattr(os, "unlink", tracking_unlink)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os, "lstat", real_lstat)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert alias_b_created is True
    assert alias_b_rolled_back is True
    # alias_b was removed and alias_a was grouped with it and rolled back to its original file.
    assert not alias_b.exists()
    assert not alias_b.is_symlink()
    assert not alias_a.is_symlink()
    assert alias_a.read_bytes() == b"original-alias-a"
    # Unrelated safe symlink with a distinct inode was kept.
    assert unrelated.is_symlink()
    assert os.readlink(unrelated) == "ok.txt"
    backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert backups == []
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("dropping unsafe symlink" in msg and "pkg/Link" in msg for msg in warning_messages)
    assert any("dropping unsafe symlink" in msg and "pkg/link" in msg for msg in warning_messages)


def test_rollback_symlink_unlinks_unsafe_link_when_backup_restore_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When os.replace fails to restore a backup during rollback, the unsafe symlink is still unlinked and backup preserved."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    dest = tmp_path / "restore_fail_dest"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    escape_path = pkg_dir / "escape"
    target_path = pkg_dir / "target"
    escape_path.write_bytes(b"original-user-file")

    def build_tar(tf: tarfile.TarFile) -> None:
        tgt = tarfile.TarInfo("pkg/target")
        tgt.size = 6
        tf.addfile(tgt, io.BytesIO(b"inside"))
        sym = tarfile.TarInfo("pkg/escape")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "target"
        tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)

    real_realpath = os.path.realpath
    real_replace = os.replace
    mutated = False
    restore_failed = False

    def racing_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated
        if not mutated and os.fspath(path) == str(escape_path):
            mutated = True
            target_path.unlink()
            os.symlink(str(outside_dir), str(target_path))
        return real_realpath(path, *args, **kwargs)

    def failing_restore_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal restore_failed
        if os.fspath(dst) == str(escape_path):
            restore_failed = True
            raise OSError(errno.EACCES, "Permission denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath)
    monkeypatch.setattr(os, "replace", failing_restore_replace)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "replace", real_replace)

    assert mutated is True
    assert restore_failed is True
    # Unsafe symlink at escape_path was unlinked even though restoring its backup failed.
    assert not escape_path.exists()
    assert not escape_path.is_symlink()
    # Backup file was preserved on disk with the original user content.
    backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"original-user-file"
    # Warning was logged naming both link_target and the preserved backup path.
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any(
        "failed to restore" in msg and str(escape_path) in msg and str(backups[0]) in msg for msg in warning_messages
    )


def test_extract_tar_multi_copy_refuses_dotdot_after_non_directory_symlink_component(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Copy 1 refuses m -> d/x/../secret when d/x is not a real directory so copy 2 (d/x -> ..) cannot escape."""
    dest = tmp_path / "multi_copy_dotdot"
    dest.mkdir()
    (dest / "secret").write_bytes(b"outside-secret")

    def build_copy1(tf: tarfile.TarFile) -> None:
        d = tarfile.TarInfo("pkg/d")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "d/x/../secret"
        tf.addfile(m)

    def build_copy2(tf: tarfile.TarFile) -> None:
        dx = tarfile.TarInfo("pkg/d/x")
        dx.type = tarfile.SYMTYPE
        dx.linkname = ".."
        tf.addfile(dx)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy1)), str(dest), "pkg", "pkg", umask=0o022)

    pkg_dir = dest / "pkg"
    assert (pkg_dir / "ok.txt").read_bytes() == b"ok"
    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()
    assert any(
        "skipping unsafe symlink" in r.message and "pkg/m" in r.message and "has '..' after a name" in r.message
        for r in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy2)), str(dest), "pkg", "pkg", umask=0o022)

    assert (pkg_dir / "d" / "x").is_symlink()
    assert os.readlink(pkg_dir / "d" / "x") == ".."
    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()

    # Even when d/realdir IS a real directory on disk, '..' after a name is skipped;
    # leading '..' components remain allowed.
    dest_real = tmp_path / "real_dir_dotdot"
    dest_real.mkdir()

    def build_real_dir_dotdot(tf: tarfile.TarFile) -> None:
        d = tarfile.TarInfo("pkg/d/realdir")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        ok = tarfile.TarInfo("pkg/d/ok.txt")
        ok.size = 4
        tf.addfile(ok, io.BytesIO(b"safe"))
        sym = tarfile.TarInfo("pkg/safe")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "d/realdir/../ok.txt"
        tf.addfile(sym)
        leading = tarfile.TarInfo("pkg/d/realdir/leading")
        leading.type = tarfile.SYMTYPE
        leading.linkname = "../ok.txt"
        tf.addfile(leading)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(
            _make_queue_reader(_make_tar_bytes(build_real_dir_dotdot)),
            str(dest_real),
            "pkg",
            "pkg",
            umask=0o022,
        )
    assert not (dest_real / "pkg" / "safe").exists()
    assert not (dest_real / "pkg" / "safe").is_symlink()
    assert any(
        "skipping unsafe symlink" in r.message and "pkg/safe" in r.message and "has '..' after a name" in r.message
        for r in caplog.records
    )
    assert (dest_real / "pkg" / "d" / "realdir" / "leading").is_symlink()
    assert (dest_real / "pkg" / "d" / "realdir" / "leading").read_bytes() == b"safe"


def test_extract_tar_fails_closed_on_unreadable_directory_component(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unreadable mode-0 directory from an earlier copy cannot hide a symlink unlocked by a later copy."""
    dest = tmp_path / "unreadable_dir_dest"
    dest.mkdir()
    (dest / "secret").write_bytes(b"outside-secret")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "secret").write_bytes(b"host-secret")

    pkg_dir = dest / "pkg"
    lock_dir = pkg_dir / "lock"
    lock2_dir = pkg_dir / "lock2"

    def build_copy1(tf: tarfile.TarFile) -> None:
        lock = tarfile.TarInfo("pkg/lock")
        lock.type = tarfile.DIRTYPE
        lock.mode = 0o000
        tf.addfile(lock)
        sym = tarfile.TarInfo("pkg/lock/S")
        sym.type = tarfile.SYMTYPE
        sym.linkname = ".."
        tf.addfile(sym)

    def build_copy2(tf: tarfile.TarFile) -> None:
        lock = tarfile.TarInfo("pkg/lock")
        lock.type = tarfile.DIRTYPE
        lock.mode = 0o755
        tf.addfile(lock)
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "lock/S/../secret"
        tf.addfile(m)

    def build_copy3(tf: tarfile.TarFile) -> None:
        lock2 = tarfile.TarInfo("pkg/lock2")
        lock2.type = tarfile.DIRTYPE
        lock2.mode = 0o755
        tf.addfile(lock2)
        m2 = tarfile.TarInfo("pkg/m2")
        m2.type = tarfile.SYMTYPE
        m2.linkname = "lock2/S2/secret"
        tf.addfile(m2)

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    real_lstat = os.lstat

    try:
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy1)), str(dest), "pkg", "pkg", umask=0o022)
        assert stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0o000

        # Prepare a second mode-0 directory containing a pre-existing symlink to outside_dir
        # to exercise the direct component-traversal OSError fail-closed path without '..'.
        lock2_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(str(outside_dir), lock2_dir / "S2")
        lock2_dir.chmod(0o000)

        if is_root:
            locked_prefixes = (str(lock_dir) + os.sep, str(lock2_dir) + os.sep)

            def eacces_when_mode_zero(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = os.fspath(path)
                for locked_dir, prefix in ((lock_dir, locked_prefixes[0]), (lock2_dir, locked_prefixes[1])):
                    if p.startswith(prefix) and stat.S_IMODE(real_lstat(locked_dir).st_mode) == 0:
                        raise PermissionError(errno.EACCES, "Permission denied", p)
                return real_lstat(path, *args, **kwargs)

            monkeypatch.setattr(os, "lstat", eacces_when_mode_zero)

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy2)), str(dest), "pkg", "pkg", umask=0o022)
        assert not (pkg_dir / "m").exists()
        assert not (pkg_dir / "m").is_symlink()
        assert any("skipping unsafe symlink" in r.message and "pkg/m" in r.message for r in caplog.records)
        assert stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0o755
        assert (lock_dir / "S").is_symlink()
        assert os.readlink(lock_dir / "S") == ".."

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy3)), str(dest), "pkg", "pkg", umask=0o022)
        assert not (pkg_dir / "m2").exists()
        assert not (pkg_dir / "m2").is_symlink()
        assert any(
            "skipping unsafe symlink" in r.message and "pkg/m2" in r.message and "unable to check" in r.message
            for r in caplog.records
        )
        assert stat.S_IMODE(real_lstat(lock2_dir).st_mode) == 0o755
    finally:
        monkeypatch.setattr(os, "lstat", real_lstat)
        for locked_dir in (lock_dir, lock2_dir):
            if locked_dir.exists():
                with contextlib.suppress(OSError):
                    locked_dir.chmod(0o755)


def test_rollback_symlink_raises_when_restore_and_unlink_both_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When both os.replace and os.unlink fail during unsafe symlink rollback, _extract_tar raises SandboxStreamError."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    # 1. Pre-existing file stashed to backup; both restore (os.replace) and fallback os.unlink fail.
    dest = tmp_path / "both_fail_dest"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    escape_path = pkg_dir / "escape"
    keep_path = pkg_dir / "keep"
    target_path = pkg_dir / "target"
    escape_path.write_bytes(b"original-user-file")

    def build_tar(tf: tarfile.TarFile) -> None:
        for fname, content in (("pkg/target", b"inside"), ("pkg/safe.txt", b"ok")):
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))
        for mname, ltarget in (("pkg/keep", "safe.txt"), ("pkg/escape", "target")):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)

    real_realpath = os.path.realpath
    real_replace = os.replace
    real_unlink = os.unlink
    mutated = False
    replace_failed = False
    unlink_failed = False

    def racing_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated
        if not mutated and os.fspath(path) == str(escape_path):
            mutated = True
            target_path.unlink()
            os.symlink(str(outside_dir), str(target_path))
        return real_realpath(path, *args, **kwargs)

    def failing_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal replace_failed
        if os.fspath(dst) == str(escape_path):
            replace_failed = True
            raise OSError(errno.EACCES, "Permission denied")
        return real_replace(src, dst, *args, **kwargs)

    def failing_unlink(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal unlink_failed
        if os.fspath(path) == str(escape_path):
            unlink_failed = True
            raise OSError(errno.EACCES, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath)
    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "unlink", failing_unlink)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        with pytest.raises(SandboxStreamError) as exc_info:
            _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "replace", real_replace)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert mutated is True
    assert replace_failed is True
    assert unlink_failed is True
    assert exc_info.value.code == "internal"
    assert "failed to remove unsafe symlink" in exc_info.value.message
    assert "delete the listed symlink(s) before copying again" in exc_info.value.message
    assert str(escape_path) in exc_info.value.message
    # Unsafe symlink remained on disk (because unlink failed), backup was preserved, and keep was rolled back.
    assert escape_path.is_symlink()
    assert not keep_path.exists()
    assert not keep_path.is_symlink()
    backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"original-user-file"

    # 2. Fresh unsafe symlink (no backup) where os.unlink raises OSError also raises SandboxStreamError.
    dest2 = tmp_path / "fresh_unlink_fail_dest"
    pkg2_dir = dest2 / "pkg"
    pkg2_dir.mkdir(parents=True)
    escape2_path = pkg2_dir / "escape"
    target2_path = pkg2_dir / "target"
    mutated2 = False

    def racing_realpath2(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated2
        if not mutated2 and os.fspath(path) == str(escape2_path):
            mutated2 = True
            target2_path.unlink()
            os.symlink(str(outside_dir), str(target2_path))
        return real_realpath(path, *args, **kwargs)

    def failing_unlink2(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(path) == str(escape2_path):
            raise OSError(errno.EPERM, "Operation not permitted")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath2)
    monkeypatch.setattr(os, "unlink", failing_unlink2)
    with pytest.raises(SandboxStreamError) as exc_info2:
        _extract_tar(_make_queue_reader(archive_bytes), str(dest2), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert mutated2 is True
    assert exc_info2.value.code == "internal"
    assert "failed to remove unsafe symlink" in exc_info2.value.message
    assert "delete the listed symlink(s) before copying again" in exc_info2.value.message
    assert str(escape2_path) in exc_info2.value.message
    assert escape2_path.is_symlink()


def test_extract_tar_refuses_dotdot_after_real_dir_replaced_by_symlink(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Copy 1 refuses c/m -> ../a/b/../secret even when a/b is a real dir, preventing escape if a/b is later replaced."""
    dest = tmp_path / "deleted_real_dir"
    dest.mkdir()
    (dest / "secret").write_bytes(b"outside-secret")

    def build_copy1(tf: tarfile.TarFile) -> None:
        for dname in ("pkg/a", "pkg/a/b", "pkg/c"):
            d = tarfile.TarInfo(dname)
            d.type = tarfile.DIRTYPE
            d.mode = 0o755
            tf.addfile(d)
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        m = tarfile.TarInfo("pkg/c/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "../a/b/../secret"
        tf.addfile(m)
        safe = tarfile.TarInfo("pkg/c/ok")
        safe.type = tarfile.SYMTYPE
        safe.linkname = "../ok.txt"
        tf.addfile(safe)

    def build_copy2(tf: tarfile.TarFile) -> None:
        ab = tarfile.TarInfo("pkg/a/b")
        ab.type = tarfile.SYMTYPE
        ab.linkname = ".."
        tf.addfile(ab)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy1)), str(dest), "pkg", "pkg", umask=0o022)

    pkg_dir = dest / "pkg"
    assert not (pkg_dir / "c" / "m").exists()
    assert not (pkg_dir / "c" / "m").is_symlink()
    assert (pkg_dir / "c" / "ok").is_symlink()
    assert (pkg_dir / "c" / "ok").read_bytes() == b"ok"
    assert any(
        "skipping unsafe symlink" in r.message and "pkg/c/m" in r.message and "has '..' after a name" in r.message
        for r in caplog.records
    )

    # User deletes real directory a/b, then copy 2 replaces a/b with a '..' symlink.
    (pkg_dir / "a" / "b").rmdir()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy2)), str(dest), "pkg", "pkg", umask=0o022)

    assert (pkg_dir / "a" / "b").is_symlink()
    assert os.readlink(pkg_dir / "a" / "b") == ".."
    assert not (pkg_dir / "c" / "m").exists()
    assert not (pkg_dir / "c" / "m").is_symlink()
    assert (pkg_dir / "c" / "ok").read_bytes() == b"ok"


def test_extract_tar_refuses_dotdot_inside_existing_user_symlink(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Copy 1 refuses m -> u/secret when pre-existing user symlink u -> d/x/.. has '..' after a name."""
    dest = tmp_path / "user_symlink_dotdot"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    (dest / "secret").write_bytes(b"outside-secret")
    os.symlink("d/x/..", pkg_dir / "u")

    def build_copy1(tf: tarfile.TarFile) -> None:
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "u/secret"
        tf.addfile(m)

    def build_copy2(tf: tarfile.TarFile) -> None:
        d = tarfile.TarInfo("pkg/d")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        dx = tarfile.TarInfo("pkg/d/x")
        dx.type = tarfile.SYMTYPE
        dx.linkname = ".."
        tf.addfile(dx)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy1)), str(dest), "pkg", "pkg", umask=0o022)

    assert (pkg_dir / "ok.txt").read_bytes() == b"ok"
    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()
    assert (pkg_dir / "u").is_symlink()
    assert os.readlink(pkg_dir / "u") == "d/x/.."
    assert any(
        "skipping unsafe symlink" in r.message and "pkg/m" in r.message and "has '..' after a name" in r.message
        for r in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_copy2)), str(dest), "pkg", "pkg", umask=0o022)

    assert (pkg_dir / "d" / "x").is_symlink()
    assert os.readlink(pkg_dir / "d" / "x") == ".."
    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()


def test_extract_tar_post_creation_recheck_refuses_unreadable_dir_behind_user_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Post-creation safety check catches an unreadable mode-0 dir behind a user symlink even when realpath stops early."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret").write_bytes(b"host-secret")

    dest = tmp_path / "unreadable_behind_user_link"
    pkg_dir = dest / "pkg"
    lock_dir = pkg_dir / "lock"
    lock_dir.mkdir(parents=True)
    os.symlink(str(outside_dir), lock_dir / "l")
    os.symlink("lock", pkg_dir / "k")

    def build_tar(tf: tarfile.TarFile) -> None:
        lock = tarfile.TarInfo("pkg/lock")
        lock.type = tarfile.DIRTYPE
        lock.mode = 0o755
        tf.addfile(lock)
        ok = tarfile.TarInfo("pkg/ok.txt")
        ok.size = 2
        tf.addfile(ok, io.BytesIO(b"ok"))
        # Refused absolute k hides pre-existing k -> lock in pending_real during pre-check.
        k = tarfile.TarInfo("pkg/k")
        k.type = tarfile.SYMTYPE
        k.linkname = os.path.realpath(pkg_dir / "dummy")
        tf.addfile(k)
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "k/l/secret"
        tf.addfile(m)
        safe = tarfile.TarInfo("pkg/safe")
        safe.type = tarfile.SYMTYPE
        safe.linkname = "ok.txt"
        tf.addfile(safe)

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    real_lstat = os.lstat

    try:
        lock_dir.chmod(0o000)
        assert stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0o000

        if is_root:
            locked_prefix = str(lock_dir) + os.sep

            def eacces_when_mode_zero(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = os.fspath(path)
                if p.startswith(locked_prefix) and stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0:
                    raise PermissionError(errno.EACCES, "Permission denied", p)
                return real_lstat(path, *args, **kwargs)

            monkeypatch.setattr(os, "lstat", eacces_when_mode_zero)

        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(_make_queue_reader(_make_tar_bytes(build_tar)), str(dest), "pkg", "pkg", umask=0o022)

        assert stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0o755
        assert not (pkg_dir / "m").exists()
        assert not (pkg_dir / "m").is_symlink()
        assert (pkg_dir / "k").is_symlink()
        assert os.readlink(pkg_dir / "k") == "lock"
        assert (lock_dir / "l").is_symlink()
        assert os.readlink(lock_dir / "l") == str(outside_dir)
        assert (pkg_dir / "safe").is_symlink()
        assert (pkg_dir / "safe").read_bytes() == b"ok"
        backups = [p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak.")]
        assert backups == []
        warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
        assert any("skipping unsafe symlink" in msg and "pkg/k" in msg for msg in warning_messages)
        assert any("dropping unsafe symlink" in msg and "pkg/m" in msg for msg in warning_messages)
    finally:
        monkeypatch.setattr(os, "lstat", real_lstat)
        if lock_dir.exists():
            with contextlib.suppress(OSError):
                lock_dir.chmod(0o755)


def test_rollback_symlink_fails_closed_when_readlink_raises_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If os.readlink fails with a non-ENOENT OSError during rollback, rollback fails closed and raises."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    def build_tar(tf: tarfile.TarFile) -> None:
        for fname, content in (("pkg/target", b"inside"), ("pkg/safe.txt", b"ok")):
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))
        for mname, ltarget in (("pkg/keep", "safe.txt"), ("pkg/escape", "target")):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)
    real_realpath = os.path.realpath
    real_readlink = os.readlink

    # 1. With pre-existing file stashed to backup: EACCES on readlink preserves backup and raises.
    dest1 = tmp_path / "readlink_fail_with_backup"
    pkg1 = dest1 / "pkg"
    pkg1.mkdir(parents=True)
    escape1 = pkg1 / "escape"
    keep1 = pkg1 / "keep"
    target1 = pkg1 / "target"
    escape1.write_bytes(b"original-user-file")
    mutated1 = False
    fail_readlink1 = False

    def racing_realpath1(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated1, fail_readlink1
        if not mutated1 and os.fspath(path) == str(escape1):
            mutated1 = True
            target1.unlink()
            os.symlink(str(outside_dir), str(target1))
            res = real_realpath(path, *args, **kwargs)
            fail_readlink1 = True
            return res
        return real_realpath(path, *args, **kwargs)

    def failing_readlink1(path: Any, *args: Any, **kwargs: Any) -> Any:
        if fail_readlink1 and os.fspath(path) == str(escape1):
            raise OSError(errno.EACCES, "Permission denied")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath1)
    monkeypatch.setattr(os, "readlink", failing_readlink1)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        with pytest.raises(SandboxStreamError) as exc_info1:
            _extract_tar(_make_queue_reader(archive_bytes), str(dest1), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert mutated1 is True
    assert exc_info1.value.code == "internal"
    assert "failed to remove unsafe symlink" in exc_info1.value.message
    assert "delete the listed symlink(s) before copying again" in exc_info1.value.message
    assert str(escape1) in exc_info1.value.message
    assert escape1.is_symlink()
    assert not keep1.exists()
    assert not keep1.is_symlink()
    backups1 = [p for p in pkg1.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert len(backups1) == 1
    assert backups1[0].read_bytes() == b"original-user-file"
    assert any(
        "failed to read symlink" in rec.getMessage() and str(escape1) in rec.getMessage() for rec in caplog.records
    )

    # 2. Without backup: EIO on readlink also fails closed and raises.
    dest2 = tmp_path / "readlink_fail_no_backup"
    pkg2 = dest2 / "pkg"
    pkg2.mkdir(parents=True)
    escape2 = pkg2 / "escape"
    target2 = pkg2 / "target"
    mutated2 = False
    fail_readlink2 = False

    def racing_realpath2(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated2, fail_readlink2
        if not mutated2 and os.fspath(path) == str(escape2):
            mutated2 = True
            target2.unlink()
            os.symlink(str(outside_dir), str(target2))
            res = real_realpath(path, *args, **kwargs)
            fail_readlink2 = True
            return res
        return real_realpath(path, *args, **kwargs)

    def failing_readlink2(path: Any, *args: Any, **kwargs: Any) -> Any:
        if fail_readlink2 and os.fspath(path) == str(escape2):
            raise OSError(errno.EIO, "Input/output error")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath2)
    monkeypatch.setattr(os, "readlink", failing_readlink2)
    with pytest.raises(SandboxStreamError) as exc_info2:
        _extract_tar(_make_queue_reader(archive_bytes), str(dest2), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert mutated2 is True
    assert exc_info2.value.code == "internal"
    assert "failed to remove unsafe symlink" in exc_info2.value.message
    assert "delete the listed symlink(s) before copying again" in exc_info2.value.message
    assert str(escape2) in exc_info2.value.message
    assert escape2.is_symlink()

    # 3. FileNotFoundError on readlink treats the link as already removed (preserves backup, does not raise).
    dest3 = tmp_path / "readlink_enoent"
    pkg3 = dest3 / "pkg"
    pkg3.mkdir(parents=True)
    escape3 = pkg3 / "escape"
    target3 = pkg3 / "target"
    escape3.write_bytes(b"original-user-file-3")
    mutated3 = False
    fail_readlink3 = False

    def racing_realpath3(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated3, fail_readlink3
        if not mutated3 and os.fspath(path) == str(escape3):
            mutated3 = True
            target3.unlink()
            os.symlink(str(outside_dir), str(target3))
            res = real_realpath(path, *args, **kwargs)
            fail_readlink3 = True
            return res
        return real_realpath(path, *args, **kwargs)

    def enoent_readlink3(path: Any, *args: Any, **kwargs: Any) -> Any:
        if fail_readlink3 and os.fspath(path) == str(escape3):
            escape3.unlink()
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(escape3))
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath3)
    monkeypatch.setattr(os, "readlink", enoent_readlink3)
    _extract_tar(_make_queue_reader(archive_bytes), str(dest3), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert mutated3 is True
    assert not escape3.exists()
    assert not escape3.is_symlink()
    backups3 = [p for p in pkg3.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert len(backups3) == 1
    assert backups3[0].read_bytes() == b"original-user-file-3"


def test_rollback_symlink_handles_einval_when_replaced_with_regular_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If another process replaces the symlink with a regular file before os.readlink, EINVAL does not fail rollback or unlink the file."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    def build_tar(tf: tarfile.TarFile) -> None:
        for fname, content in (("pkg/target", b"inside"), ("pkg/safe.txt", b"ok")):
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))
        for mname, ltarget in (("pkg/keep", "safe.txt"), ("pkg/escape", "target")):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)
    real_realpath = os.path.realpath
    real_readlink = os.readlink

    # 1. With pre-existing file stashed to backup: concurrent replacement with a regular file raises EINVAL in readlink.
    dest1 = tmp_path / "readlink_einval_with_backup"
    pkg1 = dest1 / "pkg"
    pkg1.mkdir(parents=True)
    escape1 = pkg1 / "escape"
    keep1 = pkg1 / "keep"
    target1 = pkg1 / "target"
    escape1.write_bytes(b"original-user-file")
    mutated1 = False
    trigger_einval1 = False
    saw_einval1 = False

    def racing_realpath1(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated1, trigger_einval1
        if not mutated1 and os.fspath(path) == str(escape1):
            mutated1 = True
            target1.unlink()
            os.symlink(str(outside_dir), str(target1))
            res = real_realpath(path, *args, **kwargs)
            trigger_einval1 = True
            return res
        return real_realpath(path, *args, **kwargs)

    def einval_readlink1(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal saw_einval1
        if trigger_einval1 and os.fspath(path) == str(escape1):
            escape1.unlink()
            escape1.write_bytes(b"concurrent-regular-file")
            try:
                return real_readlink(path, *args, **kwargs)
            except OSError as exc:
                assert exc.errno == errno.EINVAL
                saw_einval1 = True
                raise
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath1)
    monkeypatch.setattr(os, "readlink", einval_readlink1)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest1), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert mutated1 is True
    assert saw_einval1 is True
    assert escape1.is_file()
    assert not escape1.is_symlink()
    assert escape1.read_bytes() == b"concurrent-regular-file"
    assert keep1.is_symlink()
    assert keep1.read_bytes() == b"ok"
    backups1 = [p for p in pkg1.iterdir() if p.name.startswith(".hedra-link-bak.")]
    assert len(backups1) == 1
    assert backups1[0].read_bytes() == b"original-user-file"
    warnings1 = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("modified concurrently" in msg and str(escape1) in msg for msg in warnings1)
    assert not any("failed to read symlink" in msg for msg in warnings1)

    # 2. Without backup: concurrent replacement with a regular file also succeeds without unlinking the regular file.
    dest2 = tmp_path / "readlink_einval_no_backup"
    pkg2 = dest2 / "pkg"
    pkg2.mkdir(parents=True)
    escape2 = pkg2 / "escape"
    keep2 = pkg2 / "keep"
    target2 = pkg2 / "target"
    mutated2 = False
    trigger_einval2 = False
    saw_einval2 = False

    def racing_realpath2(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated2, trigger_einval2
        if not mutated2 and os.fspath(path) == str(escape2):
            mutated2 = True
            target2.unlink()
            os.symlink(str(outside_dir), str(target2))
            res = real_realpath(path, *args, **kwargs)
            trigger_einval2 = True
            return res
        return real_realpath(path, *args, **kwargs)

    def einval_readlink2(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal saw_einval2
        if trigger_einval2 and os.fspath(path) == str(escape2):
            escape2.unlink()
            escape2.write_bytes(b"concurrent-regular-file-2")
            try:
                return real_readlink(path, *args, **kwargs)
            except OSError as exc:
                assert exc.errno == errno.EINVAL
                saw_einval2 = True
                raise
        return real_readlink(path, *args, **kwargs)

    caplog.clear()
    monkeypatch.setattr(os.path, "realpath", racing_realpath2)
    monkeypatch.setattr(os, "readlink", einval_readlink2)
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(archive_bytes), str(dest2), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "readlink", real_readlink)

    assert mutated2 is True
    assert saw_einval2 is True
    assert escape2.is_file()
    assert not escape2.is_symlink()
    assert escape2.read_bytes() == b"concurrent-regular-file-2"
    assert keep2.is_symlink()
    assert keep2.read_bytes() == b"ok"
    assert not any("failed to read symlink" in rec.getMessage() for rec in caplog.records)


def test_post_creation_recheck_preserves_specific_error_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Post-creation on-disk validation preserves the specific _resolve_pending_symlink_target error reason in warnings."""
    dest = tmp_path / "post_check_reason"
    pkg_dir = dest / "pkg"
    lock_dir = pkg_dir / "lock"
    lock_dir.mkdir(parents=True)
    (lock_dir / "inner.txt").write_bytes(b"inner")
    os.symlink("lock", pkg_dir / "k")

    def build_tar(tf: tarfile.TarFile) -> None:
        lock = tarfile.TarInfo("pkg/lock")
        lock.type = tarfile.DIRTYPE
        lock.mode = 0o755
        tf.addfile(lock)
        # Refused absolute k hides on-disk k -> lock during pre-check.
        k = tarfile.TarInfo("pkg/k")
        k.type = tarfile.SYMTYPE
        k.linkname = os.path.realpath(pkg_dir / "dummy")
        tf.addfile(k)
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "k/inner.txt"
        tf.addfile(m)

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    real_lstat = os.lstat

    try:
        lock_dir.chmod(0o000)
        if is_root:
            locked_prefix = str(lock_dir) + os.sep

            def eacces_when_mode_zero(path: Any, *args: Any, **kwargs: Any) -> Any:
                p = os.fspath(path)
                if p.startswith(locked_prefix) and stat.S_IMODE(real_lstat(lock_dir).st_mode) == 0:
                    raise PermissionError(errno.EACCES, "Permission denied", p)
                return real_lstat(path, *args, **kwargs)

            monkeypatch.setattr(os, "lstat", eacces_when_mode_zero)

        with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
            _extract_tar(_make_queue_reader(_make_tar_bytes(build_tar)), str(dest), "pkg", "pkg", umask=0o022)

        assert not (pkg_dir / "m").exists()
        assert not (pkg_dir / "m").is_symlink()
        drop_warnings = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING
            and "dropping unsafe symlink" in rec.getMessage()
            and "pkg/m" in rec.getMessage()
        ]
        assert len(drop_warnings) == 1
        assert "unable to check" in drop_warnings[0]
        assert "symlink target escapes destination" not in drop_warnings[0]
    finally:
        monkeypatch.setattr(os, "lstat", real_lstat)
        if lock_dir.exists():
            with contextlib.suppress(OSError):
                lock_dir.chmod(0o755)


def test_dotdot_error_attributes_existing_user_symlink_accurately(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When '..' after a name comes from an existing on-disk user symlink, the error names that symlink instead of blaming the archive member's target."""
    dest = tmp_path / "dotdot_attribution"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    user_link = pkg_dir / "u"
    os.symlink("d/x/..", user_link)

    # 1. Direct pre-check against existing user symlink.
    def build_tar(tf: tarfile.TarFile) -> None:
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "u/secret"
        tf.addfile(m)

    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_tar)), str(dest), "pkg", "pkg", umask=0o022)

    assert not (pkg_dir / "m").exists()
    assert not (pkg_dir / "m").is_symlink()
    skip_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
        and "skipping unsafe symlink" in rec.getMessage()
        and "pkg/m" in rec.getMessage()
    ]
    assert len(skip_warnings) == 1
    assert "existing symlink" in skip_warnings[0]
    assert "d/x/.." in skip_warnings[0]
    assert "has '..' after a name" in skip_warnings[0]
    assert "symlink target 'u/secret' has '..' after a name" not in skip_warnings[0]

    # 2. Post-creation re-check against existing user symlink hidden during pre-check by a refused absolute member.
    dest2 = tmp_path / "dotdot_post_check"
    pkg2 = dest2 / "pkg"
    pkg2.mkdir(parents=True)
    os.symlink("d/x/..", pkg2 / "k")

    def build_tar2(tf: tarfile.TarFile) -> None:
        k = tarfile.TarInfo("pkg/k")
        k.type = tarfile.SYMTYPE
        k.linkname = os.path.realpath(pkg2 / "dummy")
        tf.addfile(k)
        m = tarfile.TarInfo("pkg/m")
        m.type = tarfile.SYMTYPE
        m.linkname = "k/secret"
        tf.addfile(m)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hedra.sandbox_stream.stream"):
        _extract_tar(_make_queue_reader(_make_tar_bytes(build_tar2)), str(dest2), "pkg", "pkg", umask=0o022)

    assert not (pkg2 / "m").exists()
    assert not (pkg2 / "m").is_symlink()
    drop_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
        and "dropping unsafe symlink" in rec.getMessage()
        and "pkg/m" in rec.getMessage()
    ]
    assert len(drop_warnings) == 1
    assert "existing symlink" in drop_warnings[0]
    assert "d/x/.." in drop_warnings[0]
    assert "has '..' after a name" in drop_warnings[0]
    assert "symlink target escapes destination" not in drop_warnings[0]
    assert "symlink target 'k/secret' has '..' after a name" not in drop_warnings[0]


def test_rollback_error_message_includes_preserved_backup_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When rollback fails and preserves backup file(s) on disk, the raised SandboxStreamError includes the backup path(s)."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    def build_tar(tf: tarfile.TarFile) -> None:
        for fname, content in (("pkg/target", b"inside"), ("pkg/safe.txt", b"ok")):
            ti = tarfile.TarInfo(fname)
            ti.size = len(content)
            tf.addfile(ti, io.BytesIO(content))
        for mname, ltarget in (("pkg/keep", "safe.txt"), ("pkg/escape", "target")):
            sym = tarfile.TarInfo(mname)
            sym.type = tarfile.SYMTYPE
            sym.linkname = ltarget
            tf.addfile(sym)

    archive_bytes = _make_tar_bytes(build_tar)
    real_realpath = os.path.realpath
    real_replace = os.replace
    real_unlink = os.unlink

    # 1. Both the failing unsafe link and a sibling link have preserved backups; both paths appear in the raised error.
    dest = tmp_path / "rollback_error_backup_paths"
    pkg_dir = dest / "pkg"
    pkg_dir.mkdir(parents=True)
    escape_path = pkg_dir / "escape"
    keep_path = pkg_dir / "keep"
    target_path = pkg_dir / "target"
    escape_path.write_bytes(b"original-escape-file")
    keep_path.write_bytes(b"original-keep-file")
    mutated = False

    def racing_realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated
        if not mutated and os.fspath(path) == str(escape_path):
            mutated = True
            target_path.unlink()
            os.symlink(str(outside_dir), str(target_path))
        return real_realpath(path, *args, **kwargs)

    def failing_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(dst) in (str(escape_path), str(keep_path)):
            raise OSError(errno.EACCES, "Permission denied")
        return real_replace(src, dst, *args, **kwargs)

    def failing_unlink(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(path) == str(escape_path):
            raise OSError(errno.EACCES, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath)
    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "unlink", failing_unlink)
    with pytest.raises(SandboxStreamError) as exc_info:
        _extract_tar(_make_queue_reader(archive_bytes), str(dest), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "replace", real_replace)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert mutated is True
    backups = sorted(p for p in pkg_dir.iterdir() if p.name.startswith(".hedra-link-bak."))
    assert len(backups) == 2
    assert {p.read_bytes() for p in backups} == {b"original-escape-file", b"original-keep-file"}
    assert "preserved original file backup(s) at:" in exc_info.value.message
    for backup in backups:
        assert str(backup) in exc_info.value.message

    # 2. When no backup was created, the raised error does not mention preserved backups.
    dest2 = tmp_path / "rollback_error_no_backup"
    pkg2 = dest2 / "pkg"
    pkg2.mkdir(parents=True)
    escape2 = pkg2 / "escape"
    target2 = pkg2 / "target"
    mutated2 = False

    def racing_realpath2(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated2
        if not mutated2 and os.fspath(path) == str(escape2):
            mutated2 = True
            target2.unlink()
            os.symlink(str(outside_dir), str(target2))
        return real_realpath(path, *args, **kwargs)

    def failing_unlink2(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(path) == str(escape2):
            raise OSError(errno.EPERM, "Operation not permitted")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", racing_realpath2)
    monkeypatch.setattr(os, "unlink", failing_unlink2)
    with pytest.raises(SandboxStreamError) as exc_info2:
        _extract_tar(_make_queue_reader(archive_bytes), str(dest2), "pkg", "pkg", umask=0o022)
    monkeypatch.setattr(os.path, "realpath", real_realpath)
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert mutated2 is True
    assert "preserved original file backup" not in exc_info2.value.message
