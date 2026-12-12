"""Tests for out-of-band ``Volume`` file I/O and workspace ``client.sandboxes.metrics()``."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

import hedra
import hedra.client
from hedra import AsyncHedra, Hedra, Volume, VolumeCommit, VolumeFileEntry
from hedra.sandbox_stream import SandboxStreamError
from hedra.sandbox_stream import volume as volume_mod


def test_volume_commit_exports_and_path_validation() -> None:
    assert VolumeCommit is hedra.VolumeCommit is hedra.client.VolumeCommit
    assert "VolumeCommit" in hedra.__all__
    assert "VolumeCommit" in hedra.client.__all__

    # Valid paths normalize cleanly
    assert volume_mod._normalize_volume_file_path("/a/b/c.txt") == "a/b/c.txt"
    assert volume_mod._normalize_volume_file_path("///dir//file.bin") == "dir/file.bin"
    assert volume_mod._normalize_volume_file_path("hello.txt") == "hello.txt"

    # Invalid paths rejected
    for bad in (
        "",
        "/",
        "dir/",
        "../secret",
        "a/../b",
        "./a",
        "a\\b",
        "a\x00b",
        "a\nb",
        "a\u2028b",
        "a\u2029b",
    ):
        with pytest.raises(ValueError):
            volume_mod._normalize_volume_file_path(bad)


async def test_volume_out_of_band_io_async_and_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage: dict[str, bytes] = {}
    storage_requests: list[tuple[str, str, dict[str, str]]] = []
    api_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    vol_state: dict[str, Any] = {
        "id": "vol_123",
        "name": "weights",
        "generation": 1,
        "file_count": 0,
        "total_bytes": 0,
        "storage_class": "STANDARD",
        "created_at": "2026-12-09T12:00:00Z",
        "updated_at": "2026-12-09T12:00:00Z",
    }
    manifest: dict[str, dict[str, Any]] = {}
    commits_log: list[dict[str, Any]] = []
    inject_conflict_once = {"remaining": 0}
    corrupt_download = {"enabled": False}
    verify_calls: list[dict[str, Any]] = []

    def blob_handler(request: httpx.Request) -> httpx.Response:
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        storage_requests.append((request.method, str(request.url), hdrs))
        # MUST NEVER leak Hedra API key or Bearer auth to presigned object storage!
        assert "x-api-key" not in hdrs
        assert "authorization" not in hdrs
        key = request.url.path.lstrip("/")
        if request.method == "PUT":
            assert hdrs.get("x-presigned-sig") == "sig-put"
            storage[key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "GET":
            assert hdrs.get("x-presigned-sig") == "sig-get"
            data = storage[key]
            if corrupt_download["enabled"]:
                data = b"CORRUPTED" + data
            return httpx.Response(200, content=data)
        return httpx.Response(405)

    monkeypatch.setattr(
        volume_mod,
        "_make_blob_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(blob_handler)),
    )

    def api_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        qs = dict(request.url.params)
        body = json.loads(request.content.decode()) if request.content else None
        api_calls.append((request.method, path, body))

        if request.method == "POST" and path == "/v3/sandboxes/volumes":
            assert isinstance(body, dict)
            vol_state["name"] = body["name"]
            vol_state["storage_class"] = body["storage_class"]
            return httpx.Response(201, json=dict(vol_state))

        if request.method == "GET" and path == "/v3/sandboxes/volumes/weights":
            return httpx.Response(200, json=dict(vol_state))

        if request.method == "POST" and path == "/v3/sandboxes/volumes/weights/fork":
            assert isinstance(body, dict)
            forked = {**vol_state, "id": "vol_fork", "name": body["name"]}
            return httpx.Response(201, json=forked)

        if request.method == "POST" and path == "/v3/sandboxes/volumes/weights/files/upload-url":
            assert isinstance(body, dict)
            sha = body["sha256"]
            blob_key = f"blobs/{sha}"
            exists = blob_key in storage
            if exists:
                return httpx.Response(200, json={"exists": True, "upload": None})
            return httpx.Response(
                200,
                json={
                    "exists": False,
                    "upload": {
                        "url": f"https://storage.tigris.test/{blob_key}",
                        "headers": {"x-presigned-sig": "sig-put"},
                    },
                },
            )

        if request.method == "POST" and path == "/v3/sandboxes/volumes/weights/files/verify":
            assert isinstance(body, dict)
            verify_calls.append(body)
            return httpx.Response(200, json={"verified": True})

        if request.method == "POST" and path == "/v3/sandboxes/volumes/weights/commit":
            assert isinstance(body, dict)
            if inject_conflict_once["remaining"] > 0:
                inject_conflict_once["remaining"] -= 1
                vol_state["generation"] += 1
                return httpx.Response(
                    409,
                    json={"error": {"code": "CONFLICT", "message": "stale generation"}},
                )
            assert body["expected_generation"] == vol_state["generation"]
            assert body["expected_volume_id"] == vol_state["id"]
            parent_gen = vol_state["generation"]
            vol_state["generation"] = parent_gen + 1
            for entry in body.get("puts", []):
                manifest[entry["path"]] = dict(entry)
            for del_path in body.get("deletes", []):
                manifest.pop(del_path, None)
            vol_state["file_count"] = len(manifest)
            vol_state["total_bytes"] = sum(int(e["size_bytes"]) for e in manifest.values())
            commit_obj = {
                "id": f"commit_{vol_state['generation']}",
                "volume_id": vol_state["id"],
                "generation": vol_state["generation"],
                "parent_generation": parent_gen,
                "manifest_key": f"manifests/{vol_state['generation']}",
                "manifest_sha256": hashlib.sha256(str(vol_state["generation"]).encode()).hexdigest(),
                "total_bytes": vol_state["total_bytes"],
                "file_count": vol_state["file_count"],
                "committed_by": "usr_1",
                "created_at": "2026-12-09T15:00:00Z",
            }
            commits_log.append(commit_obj)
            return httpx.Response(200, json=commit_obj)

        if request.method == "GET" and path == "/v3/sandboxes/volumes/weights/files/download-url":
            rel = qs["path"]
            entry = manifest.get(rel)
            if entry is None:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "file missing"}})
            sha = entry["sha256"]
            return httpx.Response(
                200,
                json={
                    "url": {
                        "url": f"https://storage.tigris.test/blobs/{sha}",
                        "headers": {"x-presigned-sig": "sig-get"},
                    },
                    "sha256": sha,
                    "size_bytes": entry["size_bytes"],
                },
            )

        if request.method == "GET" and path == "/v3/sandboxes/volumes/weights/files":
            after = qs.get("after")
            prefix = qs.get("prefix", "")
            all_files = [
                {
                    "path": p,
                    "name": p.rsplit("/", 1)[-1],
                    "type": "file",
                    "size_bytes": e["size_bytes"],
                    "mode": e.get("mode", 0o644),
                    "sha256": e["sha256"],
                }
                for p, e in sorted(manifest.items())
                if not prefix or p.startswith(prefix)
            ]
            if after is None and len(all_files) > 1:
                return httpx.Response(200, json={"files": all_files[:1], "next": "p2"})
            if after == "p2":
                return httpx.Response(200, json={"files": all_files[1:], "next": None})
            return httpx.Response(200, json={"files": all_files, "next": None})

        if request.method == "GET" and path == "/v3/sandboxes/volumes/weights/commits":
            return httpx.Response(200, json={"data": list(reversed(commits_log))})

        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(api_handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="hedra-secret-key",
        httpx_client=httpx_client,
    )
    sync_httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(api_handler))
    sync_backend = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="hedra-secret-key",
        httpx_client=sync_httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="hedra-secret-key",
        sandbox_async_client=sync_backend,
    )
    try:
        # 1. acreate + aensure payload check + VolumeView metadata + areload
        vol = await Volume.acreate("weights", client=async_client)
        assert api_calls[-1] == (
            "POST",
            "/v3/sandboxes/volumes",
            {"name": "weights", "create_if_missing": False, "storage_class": "STANDARD"},
        )
        assert vol.id == "vol_123"
        assert vol.generation == 1
        assert vol.file_count == 0
        assert vol.total_bytes == 0
        assert vol.storage_class == "STANDARD"
        assert vol.updated_at == datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)

        ensured = await Volume.aensure("weights", client=async_client)
        assert api_calls[-1][2] == {
            "name": "weights",
            "create_if_missing": True,
            "storage_class": "STANDARD",
        }
        assert ensured.generation == 1

        forked = await vol.afork("weights-copy")
        assert forked.name == "weights-copy"
        assert api_calls[-1] == ("POST", "/v3/sandboxes/volumes/weights/fork", {"name": "weights-copy"})

        # 2. aput_bytes: exists=False -> presigned PUT + commit
        c1 = await vol.aput_bytes("/models/hello.txt", "hello world", mode=0o600)
        assert isinstance(c1, VolumeCommit)
        assert c1.generation == 2
        assert c1.parent_generation == 1
        assert c1.file_count == 1
        assert c1.total_bytes == 11
        assert vol.generation == 2
        assert len(storage_requests) == 1 and storage_requests[0][0] == "PUT"

        # 3. aput_bytes: exists=True dedup skips presigned PUT
        puts_before = len(storage_requests)
        c2 = await vol.aput_bytes("models/dup.txt", b"hello world")
        assert c2.generation == 3
        assert len(storage_requests) == puts_before  # skipped PUT!

        # 4. aput_bytes: 409 CAS retry reloads generation and succeeds
        inject_conflict_once["remaining"] = 1
        c3 = await vol.aput_bytes("models/retry.txt", b"retry-body")
        assert c3.generation == 5  # gen bumped 3->4 on conflict, then committed 5
        assert vol.generation == 5

        # 5. aput_bytes > 8 MiB calls /files/verify
        big_payload = b"A" * (8 * 1024 * 1024 + 1)
        c4 = await vol.aput_bytes("models/big.bin", big_payload)
        assert c4.generation == 6
        assert len(verify_calls) == 1
        assert verify_calls[0]["size_bytes"] == len(big_payload)
        assert verify_calls[0]["sha256"] == hashlib.sha256(big_payload).hexdigest()

        # 6. alist_files parses {"files": [...], "next": ...} with prefix/after pagination
        listed = await vol.alist_files("/", recursive=True)
        assert len(listed) == 4
        assert all(isinstance(e, VolumeFileEntry) for e in listed)
        assert {e.path for e in listed} == {
            "models/hello.txt",
            "models/dup.txt",
            "models/retry.txt",
            "models/big.bin",
        }
        # Non-recursive under /models returns direct children; under / returns synthesized 'models' dir entry
        assert len(await vol.alist_files("/models")) == 4
        root_non_rec = await vol.alist_files("/")
        assert len(root_non_rec) == 1
        assert root_non_rec[0].path == "models"
        assert root_non_rec[0].name == "models"
        assert root_non_rec[0].is_dir is True
        with pytest.raises(ValueError, match="generation"):
            await vol.alist_files("/", generation=1)

        # 7. aread_file happy path + SHA-256 mismatch error
        got = await vol.aread_file("/models/hello.txt", generation=2)
        assert got == b"hello world"
        corrupt_download["enabled"] = True
        with pytest.raises(SandboxStreamError, match="SHA-256 mismatch") as mismatch_err:
            await vol.aread_file("models/hello.txt")
        assert mismatch_err.value.code == "internal"
        corrupt_download["enabled"] = False

        # 8. aput_file & adownload_file (atomic write)
        local_src = tmp_path / "src.bin"
        local_src.write_bytes(b"file-content-123")
        local_src.chmod(0o755)
        c5 = await vol.aput_file(local_src, "/uploads/src.bin")
        assert c5.generation == 7
        assert manifest["uploads/src.bin"]["mode"] == 0o755

        local_dst = tmp_path / "nested" / "downloaded.bin"
        await vol.adownload_file("uploads/src.bin", local_dst)
        assert local_dst.read_bytes() == b"file-content-123"
        assert not any(p.name.endswith(".tmp") for p in local_dst.parent.iterdir())

        # 9. aremove_file with CAS retry
        inject_conflict_once["remaining"] = 1
        c6 = await vol.aremove_file("models/dup.txt")
        assert c6.generation == 9
        assert "models/dup.txt" not in manifest

        # 10. acommits
        history = await vol.acommits(limit=10)
        assert len(history) >= 6
        assert all(isinstance(c, VolumeCommit) for c in history)
        assert history[0].generation == 9

        # 11. Lazy handle (generation=None) reloads automatically before commit + sync mirrors
        lazy_sync = Volume.from_name("weights", sync_client=sync_client)
        assert lazy_sync.generation is None
        lazy_sync.reload()
        assert lazy_sync.generation == 9

        sc1 = lazy_sync.put_bytes("sync/hello.txt", "from-sync")
        assert sc1.generation == 10
        assert lazy_sync.read_file("sync/hello.txt") == b"from-sync"

        sync_src = tmp_path / "sync_src.txt"
        sync_src.write_text("sync-file", encoding="utf-8")
        sc2 = lazy_sync.put_file(sync_src, "sync/file.txt")
        assert sc2.generation == 11

        sync_dst = tmp_path / "sync_out.txt"
        lazy_sync.download_file("sync/file.txt", sync_dst)
        assert sync_dst.read_text(encoding="utf-8") == "sync-file"

        sc3 = lazy_sync.remove_file("sync/hello.txt")
        assert sc3.generation == 12
        assert len(lazy_sync.commits(limit=5)) >= 5
        assert len(lazy_sync.list_files("/", recursive=True)) >= 1
        assert len(lazy_sync.list_files("/sync")) == 1
    finally:
        sync_client.close_sandbox_streams()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()
        await sync_httpx_client.aclose()


async def test_sandboxes_metrics_async_and_sync() -> None:
    seen: list[str] = []
    mode = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}?{request.url.query.decode()}")
        if mode["status"] != 200:
            return httpx.Response(
                mode["status"],
                json={"error": {"code": "not_found", "message": "not found"}},
            )
        return httpx.Response(
            200,
            json={
                "window": request.url.params.get("window", "24h"),
                "active_sandboxes": 3,
                "gpu_hours": 12.5,
            },
        )

    httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async_client = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=httpx_client,
    )
    sync_httpx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sync_backend = AsyncHedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        httpx_client=sync_httpx_client,
    )
    sync_client = Hedra(
        base_url="https://api.hedra.test/v3",
        api_key="test-key",
        sandbox_async_client=sync_backend,
    )
    try:
        m = await async_client.sandboxes.metrics(window="7d")
        assert m == {"window": "7d", "active_sandboxes": 3, "gpu_hours": 12.5}
        assert seen[-1] == "GET /v3/sandboxes/metrics?window=7d"

        m_sync = sync_client.sandboxes.metrics()
        assert m_sync["window"] == "24h"
        assert seen[-1] == "GET /v3/sandboxes/metrics?window=24h"

        for status_code in (404, 405, 501):
            mode["status"] = status_code
            with pytest.raises(SandboxStreamError, match="sandbox metrics are not enabled on this server") as exc_a:
                await async_client.sandboxes.metrics()
            assert exc_a.value.code == "unimplemented"

            with pytest.raises(SandboxStreamError, match="sandbox metrics are not enabled on this server") as exc_s:
                sync_client.sandboxes.metrics()
            assert exc_s.value.code == "unimplemented"
    finally:
        sync_client.close_sandbox_streams()
        await async_client.aclose_sandbox_streams()
        await httpx_client.aclose()
        await sync_httpx_client.aclose()
