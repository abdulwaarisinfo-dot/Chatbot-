"""Private file storage behind one interface. Keys are random server-generated names; objects are never public.
LocalStorage is the tested default. S3Storage targets any S3-compatible private bucket (AWS S3, Cloudflare R2,
Backblaze B2, MinIO) and is UNTESTED in this repo: it needs real bucket credentials (see docs/STORAGE.md)."""
from __future__ import annotations

import os
import re
from typing import Protocol

KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")  # server-generated names only: no slashes, no dots-only, no traversal


class StorageError(Exception):
    """Backend unavailable or refused the operation. Never carries object contents."""


def check_key(key: str) -> str:
    if not isinstance(key, str) or not KEY_RE.match(key) or ".." in key:
        raise ValueError("bad key")
    return key


class Storage(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def delete(self, key: str) -> None: ...


class LocalStorage:
    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def _path(self, key: str) -> str | None:
        p = os.path.realpath(os.path.join(self.root, key))
        return p if p.startswith(self.root + os.sep) else None  # blocks traversal even if a key were ever tampered with

    def put(self, key: str, data: bytes) -> None:
        os.makedirs(self.root, exist_ok=True)
        p = self._path(key)
        if p is None:
            raise ValueError("bad key")
        check_key(key)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    def get(self, key: str) -> bytes | None:
        p = self._path(key)
        if p is None or not os.path.isfile(p):
            return None
        with open(p, "rb") as f:
            return f.read()

    def delete(self, key: str) -> None:
        p = self._path(key)
        if p:
            try:
                os.remove(p)
            except OSError:
                pass


class S3Storage:
    """S3-compatible private bucket. Objects are written with an optional server-side-encryption header (S3_SSE, e.g. 'AES256' or 'aws:kms')
    and are never served directly: downloads go through an authenticated, ownership-checked app route, so no public or pre-signed URL exists.
    'Block all public access' and bucket policy are bucket-level settings (docs/STORAGE.md). Tested only against an in-memory fake client
    (tests/test_storage_s3.py); NOT verified against a real bucket."""

    def __init__(self, bucket: str, endpoint: str | None, region: str | None, access_key: str, secret_key: str, sse: str | None = None, client=None):
        self.bucket, self.sse = bucket, (sse or None)
        if client is None:
            import boto3  # type: ignore[import-not-found]  # lazy: only needed when STORAGE_BACKEND=s3 (add boto3 to requirements then)
            client = boto3.client("s3", endpoint_url=endpoint or None, region_name=region or None,
                                  aws_access_key_id=access_key, aws_secret_access_key=secret_key)
        self.s3 = client

    def put(self, key: str, data: bytes) -> None:
        check_key(key)
        extra = {"ServerSideEncryption": self.sse} if self.sse else {}
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, **extra)
        except Exception as e:
            raise StorageError(type(e).__name__) from None

    def get(self, key: str) -> bytes | None:
        check_key(key)
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except Exception as e:
            resp = getattr(e, "response", None)
            code = resp.get("Error", {}).get("Code") if isinstance(resp, dict) else None
            if type(e).__name__ in ("NoSuchKey", "NoSuchBucket") or code in ("NoSuchKey", "404"):
                return None
            raise StorageError(type(e).__name__) from None

    def delete(self, key: str) -> None:
        check_key(key)
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key)  # S3 delete is idempotent: a missing key is not an error
        except Exception as e:
            raise StorageError(type(e).__name__) from None


def make_storage(settings) -> Storage:
    backend = os.environ.get("STORAGE_BACKEND", "local")
    if backend == "s3":
        e = os.environ
        return S3Storage(e["S3_BUCKET"], e.get("S3_ENDPOINT"), e.get("S3_REGION"), e["S3_ACCESS_KEY_ID"], e["S3_SECRET_ACCESS_KEY"], e.get("S3_SSE"))
    return LocalStorage(settings.upload_dir)
