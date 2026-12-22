"""完整性校验与可选清单验签（Ed25519，使用已有依赖 cryptography）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .contract import FileEntry, ReleaseManifest
from .errors import IntegrityError, SignatureError

CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path, *, chunk_size: int = CHUNK_BYTES) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_signature(manifest_bytes: bytes, signature: bytes, public_key_pem: bytes) -> None:
    """验签失败直接抛 SignatureError，绝不静默通过。"""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:  # pragma: no cover
        raise SignatureError("cryptography 不可用，无法验签", detail=str(exc)) from exc
    try:
        key = load_pem_public_key(public_key_pem)
        if not isinstance(key, Ed25519PublicKey):
            raise SignatureError("仅支持 Ed25519 公钥")
        key.verify(signature, manifest_bytes)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise SignatureError("manifest 验签失败", detail=str(exc)) from exc


def verify_file(path: Path, entry: FileEntry, *, chunk_size: int = CHUNK_BYTES) -> None:
    if not path.is_file():
        raise IntegrityError(f"文件缺失: {entry.path}")
    size = path.stat().st_size
    if size != entry.size:
        raise IntegrityError(f"大小不符: {entry.path}", detail=f"期望 {entry.size}，实际 {size}")
    digest = sha256_file(path, chunk_size=chunk_size)
    if digest != entry.sha256:
        raise IntegrityError(f"哈希不符: {entry.path}", detail=f"期望 {entry.sha256}，实际 {digest}")


def verify_manifest_files(
    manifest: ReleaseManifest,
    root: Path,
    entries: list[FileEntry] | None = None,
    *,
    chunk_size: int = CHUNK_BYTES,
) -> None:
    for entry in entries if entries is not None else list(manifest.files):
        verify_file(root / entry.path, entry, chunk_size=chunk_size)
