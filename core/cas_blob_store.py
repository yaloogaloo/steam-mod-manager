"""Content-addressed blob store for covers and offline-page snapshots.

Objects are stored by SHA-256. Covers use ``blobs/covers/<prefix>/<sha256>``.
Offline pages are compressed and stored as
``blobs/snapshots/<prefix>/<sha256>.zst``. The same bytes are written only once.

``DirectoryBlobStore`` is the offline Mock S3 (a folder with the same keys).
``S3BlobStore`` speaks the S3 API when boto3 and a real endpoint are configured.
Neither store records a local filesystem path.
"""
from __future__ import annotations

import hashlib
import zlib
from pathlib import Path

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_FALLBACK_MAGIC = b"SMMZ1"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cover_object_key(digest: str) -> str:
    token = str(digest or "").strip().lower()
    return f"blobs/covers/{token[:2]}/{token}"


def snapshot_object_key(digest: str) -> str:
    token = str(digest or "").strip().lower()
    return f"blobs/snapshots/{token[:2]}/{token}.zst"


def game_cover_object_key(digest: str) -> str:
    token = str(digest or "").strip().lower()
    return f"blobs/game_covers/{token[:2]}/{token}"


def game_cover_object_key(digest: str) -> str:
    token = str(digest or "").strip().lower()
    return f"blobs/game_covers/{token[:2]}/{token}"


def compress_snapshot(html: bytes) -> bytes:
    """Compress an offline page. Real Zstd when the package is installed."""
    try:
        import zstandard as zstd
    except ImportError:
        return _FALLBACK_MAGIC + zlib.compress(html, 9)
    return zstd.ZstdCompressor(level=3).compress(html)


def decompress_snapshot(blob: bytes) -> bytes:
    if blob.startswith(_FALLBACK_MAGIC):
        return zlib.decompress(blob[len(_FALLBACK_MAGIC):])
    if blob.startswith(_ZSTD_MAGIC):
        import zstandard as zstd
        return zstd.ZstdDecompressor().decompress(blob)
    raise ValueError("snapshot blob is not a compressed offline page")


class DirectoryBlobStore:
    """Folder-backed Mock S3. Keys are relative object names, not local asset paths."""

    def __init__(self, root: Path, *, fail_puts: int = 0) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.fail_puts = int(fail_puts)

    def put(self, key: str, data: bytes) -> None:
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise OSError(f"blob upload failed: {key}")
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".part")
        temporary.write_bytes(data)
        temporary.replace(path)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return path.read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def _path(self, key: str) -> Path:
        relative = Path(str(key).replace("\\", "/"))
        if relative.is_absolute() or any(part == ".." for part in relative.parts):
            raise ValueError(f"refusing blob key: {key}")
        return self.root / relative


class S3BlobStore:
    """S3-compatible store (Cloudflare R2, Aliyun OSS, MinIO)."""

    def __init__(self, *, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str = "auto") -> None:
        import boto3
        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint or None,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region or "auto",
        )

    def put(self, key: str, data: bytes) -> None:
        self._client.put_object(Bucket=self._bucket, Key=key, Body=data)

    def get(self, key: str) -> bytes:
        body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"].read()
        return bytes(body)

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            code = str(getattr(exc, "response", {}) and exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        return True
