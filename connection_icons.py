"""Host-scoped cross-device custom connection icon store and FastAPI routes.

Exposes `/connection-icons/v1` under the Wing Companion dashboard API so Wing
clients can upload small (<= 45 KB, <= 256x256) PNG/JPEG/WebP icons for custom
MCP servers, self-hosted apps, tool keys, or providers and cache them locally
across devices by SHA-256 hash.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

MAX_ICON_BYTES = 45 * 1024  # 46080 bytes
MAX_ICON_DIMENSION = 256
_MAX_ICON_JSON_BYTES = 80 * 1024

_EXTENSIONS = (".png", ".jpg", ".webp")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,79}$")

router = APIRouter(prefix="/connection-icons/v1")


def default_hermes_home() -> Path:
    """Resolve the host's default Hermes root directory (shared across profiles)."""
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root()).expanduser()
    except ImportError:
        raw = os.environ.get("HERMES_HOME", "").strip()
        path = Path(raw).expanduser() if raw else Path.home() / ".hermes"
        if (
            path.parent.name == "profiles"
            and path.name != "default"
            and _SLUG_RE.fullmatch(path.name.lower())
        ):
            return path.parent.parent
        return path


def icons_dir(default_home: Path | None = None) -> Path:
    """Return the host-scoped custom connection icons directory."""
    home = default_home if default_home is not None else default_hermes_home()
    return Path(home) / "plugin-data" / "wing" / "connection-icons"


def validate_icon_slug(raw_slug: str) -> str:
    """Validate and normalize a connection icon slug (e.g. ``cellar-door``)."""
    if not isinstance(raw_slug, str):
        raise ValueError("Connection icon slug must be a string.")
    slug = raw_slug.strip().lower()
    if not slug or ".." in slug or "/" in slug or "\\" in slug:
        raise ValueError("Invalid connection icon slug.")
    if not _SLUG_RE.match(slug):
        raise ValueError(
            "Connection icon slug must start with a letter or digit and use only "
            "lowercase letters, digits, hyphens, underscores, or dots (max 80 chars)."
        )
    return slug


def normalize_content_type(content_type: str | None) -> str | None:
    if not content_type:
        return None
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "image/jpg":
        return "image/jpeg"
    return media


def _image_dimensions(raw: bytes, content_type: str) -> tuple[int, int]:
    """Extract (width, height) from PNG, JPEG, or WebP headers without external deps."""
    if content_type == "image/png":
        if len(raw) < 24 or raw[12:16] != b"IHDR":
            raise ValueError("Invalid PNG icon header.")
        return (
            int.from_bytes(raw[16:20], "big"),
            int.from_bytes(raw[20:24], "big"),
        )
    if content_type == "image/jpeg":
        i = 2
        n = len(raw)
        while i + 4 <= n:
            if raw[i] != 0xFF:
                break
            while i < n and raw[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = int.from_bytes(raw[i : i + 2], "big")
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (
                0xC0,
                0xC1,
                0xC2,
                0xC3,
                0xC5,
                0xC6,
                0xC7,
                0xC9,
                0xCA,
                0xCB,
                0xCD,
                0xCE,
                0xCF,
            ):
                if seg_len < 7:
                    break
                height = int.from_bytes(raw[i + 3 : i + 5], "big")
                width = int.from_bytes(raw[i + 5 : i + 7], "big")
                return width, height
            i += seg_len
        raise ValueError("Invalid JPEG icon header.")
    if content_type == "image/webp":
        if len(raw) < 30:
            raise ValueError("Invalid WebP icon header.")
        chunk = raw[12:16]
        if chunk == b"VP8X":
            width = 1 + int.from_bytes(raw[24:27], "little")
            height = 1 + int.from_bytes(raw[27:30], "little")
            return width, height
        if chunk == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            width = int.from_bytes(raw[26:28], "little") & 0x3FFF
            height = int.from_bytes(raw[28:30], "little") & 0x3FFF
            return width, height
        if chunk == b"VP8L" and raw[20] == 0x2F:
            bits = int.from_bytes(raw[21:25], "little")
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
            return width, height
        raise ValueError("Invalid WebP icon header.")
    raise ValueError("Upload a valid PNG, JPEG, or WebP image.")


def detect_image_type(data: bytes) -> tuple[str, str]:
    """Identify PNG, JPEG, or WebP strictly from headers and enforce size/dimension caps."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("Icon image cannot be empty.")
    raw = bytes(data)
    if len(raw) > MAX_ICON_BYTES:
        raise ValueError(f"Icon image must be at most {MAX_ICON_BYTES} bytes.")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type, ext = "image/png", ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        content_type, ext = "image/jpeg", ".jpg"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        content_type, ext = "image/webp", ".webp"
    else:
        raise ValueError("Upload a valid PNG, JPEG, or WebP image.")
    width, height = _image_dimensions(raw, content_type)
    if width <= 0 or height <= 0 or width > MAX_ICON_DIMENSION or height > MAX_ICON_DIMENSION:
        raise ValueError(
            f"Icon dimensions must be at most {MAX_ICON_DIMENSION}x{MAX_ICON_DIMENSION} pixels."
        )
    return content_type, ext


def _safe_icon_path(directory: Path, slug: str, ext: str) -> Path:
    validated = validate_icon_slug(slug)
    if ext not in _EXTENSIONS:
        raise ValueError("Unsupported icon image extension.")
    candidate = directory / f"{validated}{ext}"
    if candidate.resolve().parent != directory.resolve():
        raise ValueError("Invalid icon path.")
    return candidate


def _find_icon_file(slug: str, default_home: Path | None = None) -> Path | None:
    validated = validate_icon_slug(slug)
    directory = icons_dir(default_home)
    if not directory.is_dir():
        return None
    for ext in _EXTENSIONS:
        candidate = _safe_icon_path(directory, validated, ext)
        if candidate.is_file():
            return candidate
    return None


def read_icon(
    slug: str,
    default_home: Path | None = None,
) -> tuple[bytes, str, str] | None:
    """Read a custom connection icon as ``(bytes, content_type, sha256_hex)``."""
    path = _find_icon_file(slug, default_home)
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_ICON_BYTES:
        return None
    try:
        content_type, _ = detect_image_type(data)
    except ValueError:
        return None
    return data, content_type, hashlib.sha256(data).hexdigest()


def list_icons(default_home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return a manifest of all valid stored custom connection icons."""
    directory = icons_dir(default_home)
    if not directory.is_dir():
        return {}
    manifest: dict[str, dict[str, Any]] = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.name.startswith("."):
            continue
        ext = entry.suffix.lower()
        if ext not in _EXTENSIONS:
            continue
        stem = entry.stem.lower()
        try:
            slug = validate_icon_slug(stem)
        except ValueError:
            continue
        if slug in manifest:
            continue
        try:
            data = entry.read_bytes()
            content_type, _ = detect_image_type(data)
        except (OSError, ValueError):
            continue
        manifest[slug] = {
            "hash": hashlib.sha256(data).hexdigest(),
            "content_type": content_type,
            "bytes": len(data),
        }
    return manifest


def save_icon(
    slug: str,
    data: bytes,
    *,
    expected_content_type: str | None = None,
    default_home: Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically store a custom connection icon."""
    validated = validate_icon_slug(slug)
    raw = bytes(data)
    content_type, ext = detect_image_type(raw)

    normalized_ct = normalize_content_type(expected_content_type)
    if (
        normalized_ct is not None
        and normalized_ct != "application/octet-stream"
        and normalized_ct != content_type
    ):
        raise ValueError(f"Content-Type {normalized_ct} does not match detected {content_type}.")

    directory = icons_dir(default_home)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _safe_icon_path(directory, validated, ext)
    tmp = directory / f".{validated}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise

    for other_ext in _EXTENSIONS:
        if other_ext == ext:
            continue
        other_path = _safe_icon_path(directory, validated, other_ext)
        if other_path.is_file():
            with contextlib.suppress(OSError):
                other_path.unlink()

    return {
        "slug": validated,
        "hash": hashlib.sha256(raw).hexdigest(),
        "content_type": content_type,
        "bytes": len(raw),
    }


def delete_icon(slug: str, default_home: Path | None = None) -> bool:
    """Remove any stored custom icon file for a slug."""
    validated = validate_icon_slug(slug)
    directory = icons_dir(default_home)
    if not directory.is_dir():
        return False
    removed = False
    for ext in _EXTENSIONS:
        path = _safe_icon_path(directory, validated, ext)
        if path.is_file():
            with contextlib.suppress(OSError):
                path.unlink()
                removed = True
    return removed


def _extract_upload(raw_body: bytes, header_ct: str | None) -> tuple[bytes, str | None]:
    media = normalize_content_type(header_ct)
    if media == "application/json":
        if len(raw_body) > _MAX_ICON_JSON_BYTES:
            raise HTTPException(413, "Icon upload exceeds 45 KB limit.")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HTTPException(400, "Invalid JSON icon payload.") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data_base64"), str):
            raise HTTPException(400, "Supply data_base64 for JSON icon uploads.")
        expected_ct = payload.get("content_type")
        if expected_ct is not None and not isinstance(expected_ct, str):
            raise HTTPException(400, "Invalid content_type.")
        try:
            image_bytes = base64.b64decode(payload["data_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, "Invalid base64 icon image.") from None
        if len(image_bytes) > MAX_ICON_BYTES:
            raise HTTPException(413, "Icon image must be at most 45 KB.")
        return image_bytes, expected_ct

    if len(raw_body) > MAX_ICON_BYTES:
        raise HTTPException(413, "Icon image must be at most 45 KB.")
    return raw_body, media


@router.get("")
def get_connection_icons():
    return {"icons": list_icons()}


@router.get("/{slug}")
def get_connection_icon(slug: str, request: Request):
    try:
        validated = validate_icon_slug(slug)
    except ValueError:
        raise HTTPException(404, "Icon not found.") from None

    found = read_icon(validated)
    if found is None:
        raise HTTPException(404, "Icon not found.")
    data, content_type, icon_hash = found
    etag = f'"{icon_hash}"'
    inm = request.headers.get("if-none-match", "").strip()
    if inm and inm.removeprefix("W/").strip('"') == icon_hash:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "private, max-age=300"},
        )
    return Response(
        content=data,
        media_type=content_type,
        headers={"ETag": etag, "Cache-Control": "private, max-age=300"},
    )


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Stream request body up to ``max_bytes`` to avoid unbounded memory buffering."""
    declared = request.headers.get("content-length", "").strip()
    if declared:
        try:
            if int(declared) > max_bytes:
                raise HTTPException(413, "Icon upload exceeds 45 KB limit.")
        except ValueError:
            pass

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(413, "Icon upload exceeds 45 KB limit.")
        buf.extend(chunk)
    return bytes(buf)


@router.put("/{slug}")
async def put_connection_icon(slug: str, request: Request):
    try:
        validated = validate_icon_slug(slug)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    header_ct = request.headers.get("content-type")
    max_body = (
        _MAX_ICON_JSON_BYTES
        if normalize_content_type(header_ct) == "application/json"
        else MAX_ICON_BYTES
    )
    raw_body = await _read_bounded_body(request, max_body)
    image_bytes, expected_ct = _extract_upload(raw_body, header_ct)
    try:
        return save_icon(validated, image_bytes, expected_content_type=expected_ct)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/{slug}")
def delete_connection_icon(slug: str):
    try:
        validated = validate_icon_slug(slug)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    deleted = delete_icon(validated)
    return {"slug": validated, "deleted": deleted}
