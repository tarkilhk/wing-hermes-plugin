"""Tests for host-scoped custom connection icons (/connection-icons/v1)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import struct
import zlib

from conftest import ROOT
from fastapi import FastAPI
from fastapi.testclient import TestClient

_spec = importlib.util.spec_from_file_location(
    "connection_icons_test", ROOT / "connection_icons.py"
)
connection_icons = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(connection_icons)


def _make_png(width: int = 16, height: int = 16) -> bytes:
    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\xaa\x55\x22" * width) for _ in range(height))
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _make_jpeg(width: int = 16, height: int = 16) -> bytes:
    sof0_payload = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(connection_icons, "default_hermes_home", lambda: tmp_path)
    app = FastAPI()
    app.include_router(connection_icons.router)
    return TestClient(app)


def test_list_upload_get_etag_replace_and_delete(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    # Empty initially
    resp = client.get("/connection-icons/v1")
    assert resp.status_code == 200
    assert resp.json() == {"icons": {}}

    # Upload via JSON base64 (as Wing sends through AdministrationRepository)
    png_bytes = _make_png(64, 64)
    expected_hash = hashlib.sha256(png_bytes).hexdigest()
    put = client.put(
        "/connection-icons/v1/cellar-door",
        json={
            "data_base64": base64.b64encode(png_bytes).decode("ascii"),
            "content_type": "image/png",
        },
    )
    assert put.status_code == 200
    assert put.json() == {
        "slug": "cellar-door",
        "hash": expected_hash,
        "content_type": "image/png",
        "bytes": len(png_bytes),
    }

    # Manifest lists uploaded icon
    manifest = client.get("/connection-icons/v1")
    assert manifest.status_code == 200
    assert manifest.json() == {
        "icons": {
            "cellar-door": {
                "hash": expected_hash,
                "content_type": "image/png",
                "bytes": len(png_bytes),
            }
        }
    }

    # GET returns raw bytes + ETag; If-None-Match yields 304
    fetched = client.get("/connection-icons/v1/cellar-door")
    assert fetched.status_code == 200
    assert fetched.content == png_bytes
    assert fetched.headers["content-type"] == "image/png"
    assert fetched.headers["etag"] == f'"{expected_hash}"'

    not_modified = client.get(
        "/connection-icons/v1/cellar-door",
        headers={"If-None-Match": f'"{expected_hash}"'},
    )
    assert not_modified.status_code == 304

    # Replace with raw JPEG upload removes old .png file cleanly
    jpg_bytes = _make_jpeg(32, 32)
    put_jpg = client.put(
        "/connection-icons/v1/cellar-door",
        content=jpg_bytes,
        headers={"Content-Type": "image/jpeg"},
    )
    assert put_jpg.status_code == 200
    assert put_jpg.json()["content_type"] == "image/jpeg"
    stored_files = list(connection_icons.icons_dir(tmp_path).iterdir())
    assert [p.name for p in stored_files] == ["cellar-door.jpg"]

    # Delete removes file and returns deleted=True
    deleted = client.delete("/connection-icons/v1/cellar-door")
    assert deleted.status_code == 200
    assert deleted.json() == {"slug": "cellar-door", "deleted": True}
    assert client.get("/connection-icons/v1/cellar-door").status_code == 404
    assert client.get("/connection-icons/v1").json() == {"icons": {}}


def test_validation_rejects_oversized_invalid_type_and_bad_slugs(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    # Bad slug
    assert client.put("/connection-icons/v1/..bad", content=_make_png()).status_code == 400
    assert client.get("/connection-icons/v1/..bad").status_code == 404

    # Non-image bytes
    assert (
        client.put(
            "/connection-icons/v1/cellar-door",
            content=b"not an image",
            headers={"Content-Type": "image/png"},
        ).status_code
        == 400
    )

    # Oversized dimensions (> 256px)
    too_wide = _make_png(300, 64)
    assert (
        client.put(
            "/connection-icons/v1/cellar-door",
            content=too_wide,
            headers={"Content-Type": "image/png"},
        ).status_code
        == 400
    )

    # Oversized byte payload (> 45 KB)
    too_big = _make_png(16, 16) + (b"\x00" * (connection_icons.MAX_ICON_BYTES + 10))
    assert (
        client.put(
            "/connection-icons/v1/cellar-door",
            content=too_big,
            headers={"Content-Type": "image/png"},
        ).status_code
        == 413
    )

    # Content-Type mismatch rejected
    assert (
        client.put(
            "/connection-icons/v1/cellar-door",
            json={
                "data_base64": base64.b64encode(_make_png()).decode("ascii"),
                "content_type": "image/jpeg",
            },
        ).status_code
        == 400
    )
