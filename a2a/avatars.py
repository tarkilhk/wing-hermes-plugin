"""Content-addressed custom avatar store for remote A2A agents."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import os
import secrets
import sys
from pathlib import Path

MAX_AVATAR_BYTES = 45 * 1024  # 46080 bytes
MAX_AVATAR_DIMENSION = 256

_EXTENSIONS = (".png", ".jpg", ".webp")
_CONTENT_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def _load_store():
    if __package__:
        from . import store

        return store
    target = Path(__file__).resolve().with_name("store.py")
    key = "_wing_a2a_store_standalone"
    existing = sys.modules.get(key)
    if existing is not None and getattr(existing, "__file__", None) == str(target):
        return existing
    spec = importlib.util.spec_from_file_location(key, target)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


def _image_dimensions(raw: bytes, content_type: str) -> tuple[int, int]:
    """Extract (width, height) from PNG, JPEG, or WebP headers without external deps."""
    if content_type == "image/png":
        if len(raw) < 24 or raw[12:16] != b"IHDR":
            raise ValueError("Invalid PNG avatar header.")
        width = int.from_bytes(raw[16:20], "big")
        height = int.from_bytes(raw[20:24], "big")
        return width, height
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
        raise ValueError("Invalid JPEG avatar header.")
    if content_type == "image/webp":
        if len(raw) < 30:
            raise ValueError("Invalid WebP avatar header.")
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
        raise ValueError("Invalid WebP avatar header.")
    raise ValueError("Upload a valid PNG, JPEG, or WebP image.")


def detect_image_type(data: bytes) -> tuple[str, str]:
    """Identify PNG, JPEG, or WebP strictly from headers and enforce 256 px / 45 KB bounds."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("Avatar image cannot be empty.")
    raw = bytes(data)
    if len(raw) > MAX_AVATAR_BYTES:
        raise ValueError(f"Avatar image must be at most {MAX_AVATAR_BYTES} bytes.")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type, ext = "image/png", ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        content_type, ext = "image/jpeg", ".jpg"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        content_type, ext = "image/webp", ".webp"
    else:
        raise ValueError("Upload a valid PNG, JPEG, or WebP image.")
    width, height = _image_dimensions(raw, content_type)
    if width <= 0 or height <= 0 or width > MAX_AVATAR_DIMENSION or height > MAX_AVATAR_DIMENSION:
        raise ValueError(
            f"Avatar dimensions must be at most {MAX_AVATAR_DIMENSION}x{MAX_AVATAR_DIMENSION} pixels."
        )
    return content_type, ext


def normalize_content_type(content_type: str | None) -> str | None:
    """Normalize a Content-Type header or media-type string."""
    if not content_type:
        return None
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "image/jpg":
        return "image/jpeg"
    return media


def avatars_dir(default_home: Path | None = None) -> Path:
    """Return the host-scoped avatar directory under <a2a_data_dir>/avatars."""
    store = _load_store()
    return store.a2a_data_dir(default_home) / "avatars"


def _safe_avatar_path(directory: Path, agent: str, ext: str) -> Path:
    store = _load_store()
    name = store.validate_agent_name(agent)
    if ext not in _EXTENSIONS:
        raise ValueError("Unsupported avatar image extension.")
    candidate = directory / f"{name}{ext}"
    resolved_dir = directory.resolve()
    if candidate.resolve().parent != resolved_dir:
        raise ValueError("Invalid avatar path.")
    return candidate


def _find_avatar_file(agent: str, default_home: Path | None = None) -> Path | None:
    store = _load_store()
    name = store.validate_agent_name(agent)
    directory = avatars_dir(default_home)
    if not directory.is_dir():
        return None
    for ext in _EXTENSIONS:
        candidate = _safe_avatar_path(directory, name, ext)
        if candidate.is_file():
            return candidate
    return None


def read_avatar(
    agent: str,
    default_home: Path | None = None,
) -> tuple[bytes, str, str] | None:
    """Read an agent's avatar as ``(bytes, content_type, sha256_hex)``, or None if absent."""
    path = _find_avatar_file(agent, default_home)
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_AVATAR_BYTES:
        return None
    try:
        content_type, _ = detect_image_type(data)
    except ValueError:
        return None
    return data, content_type, hashlib.sha256(data).hexdigest()


def avatar_hash_for(agent: str, default_home: Path | None = None) -> str | None:
    """Return the SHA-256 hex digest of an agent's stored avatar, or None if absent."""
    found = read_avatar(agent, default_home)
    return found[2] if found is not None else None


def save_avatar(
    agent: str,
    data: bytes,
    *,
    expected_content_type: str | None = None,
    default_home: Path | None = None,
) -> dict[str, object]:
    """Validate and atomically store an agent's avatar image."""
    store = _load_store()
    name = store.validate_agent_name(agent)
    raw = bytes(data)
    content_type, ext = detect_image_type(raw)

    normalized_ct = normalize_content_type(expected_content_type)
    if (
        normalized_ct is not None
        and normalized_ct != "application/octet-stream"
        and normalized_ct != content_type
    ):
        raise ValueError(f"Content-Type {normalized_ct} does not match detected {content_type}.")

    directory = avatars_dir(default_home)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _safe_avatar_path(directory, name, ext)
    tmp = directory / f".{name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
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
        other_path = _safe_avatar_path(directory, name, other_ext)
        if other_path.is_file():
            with contextlib.suppress(OSError):
                other_path.unlink()

    return {
        "avatar_hash": hashlib.sha256(raw).hexdigest(),
        "content_type": content_type,
        "bytes": len(raw),
    }


def delete_avatar(agent: str, default_home: Path | None = None) -> bool:
    """Remove any stored avatar file for an agent. Returns True if a file was deleted."""
    store = _load_store()
    name = store.validate_agent_name(agent)
    directory = avatars_dir(default_home)
    if not directory.is_dir():
        return False
    removed = False
    for ext in _EXTENSIONS:
        path = _safe_avatar_path(directory, name, ext)
        if path.is_file():
            with contextlib.suppress(OSError):
                path.unlink()
                removed = True
    return removed


def rename_avatar(
    old_agent: str,
    new_agent: str,
    default_home: Path | None = None,
) -> str | None:
    """Atomically move an agent's stored avatar file to a new agent name.

    Returns the SHA-256 hex digest of the moved avatar, or None if no avatar existed.
    """
    store = _load_store()
    old_name = store.validate_agent_name(old_agent)
    new_name = store.validate_agent_name(new_agent)
    if old_name == new_name:
        return avatar_hash_for(new_name, default_home)
    src = _find_avatar_file(old_name, default_home)
    if src is None:
        return None
    directory = avatars_dir(default_home)
    ext = src.suffix.lower()
    if ext not in _EXTENSIONS:
        return None
    dst = _safe_avatar_path(directory, new_name, ext)
    os.replace(src, dst)
    for other_ext in _EXTENSIONS:
        if other_ext == ext:
            continue
        other = _safe_avatar_path(directory, new_name, other_ext)
        if other.is_file():
            with contextlib.suppress(OSError):
                other.unlink()
    return avatar_hash_for(new_name, default_home)
