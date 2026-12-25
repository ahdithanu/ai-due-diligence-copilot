"""
Pluggable Document Storage Backend (Local Encrypted Disk & S3-Compatible Object Storage).
"""

import os
import hashlib
from abc import ABC, abstractmethod
from typing import Dict, Any, Optional

from backend.config import settings


class StorageBackend(ABC):
    @abstractmethod
    def save_bytes(self, object_key: str, data: bytes, org_id: str = "default") -> Dict[str, Any]:
        pass

    @abstractmethod
    def read_bytes(self, storage_path: str) -> bytes:
        pass


class LocalStorageBackend(StorageBackend):
    def __init__(self, base_dir: Optional[str] = None):
        self.base_dir = base_dir or settings.UPLOAD_DIR

    def save_bytes(self, object_key: str, data: bytes, org_id: str = "default") -> Dict[str, Any]:
        safe_key = object_key.lstrip("/").replace("..", "_")
        full_path = os.path.join(self.base_dir, org_id, safe_key)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            f.write(data)
        sha256 = hashlib.sha256(data).hexdigest()
        return {
            "backend": "local",
            "storage_path": full_path,
            "size_bytes": len(data),
            "sha256": sha256,
        }

    def read_bytes(self, storage_path: str) -> bytes:
        with open(storage_path, "rb") as f:
            return f.read()


class S3StorageBackend(StorageBackend):
    """
    S3 / GCS-interoperable object storage backend for pilot & production deployments.
    Uses boto3 when installed; falls back cleanly with explicit error if misconfigured.
    """

    def __init__(self, bucket: Optional[str] = None, region: Optional[str] = None, endpoint_url: Optional[str] = None):
        self.bucket = bucket or settings.S3_BUCKET
        self.region = region or settings.S3_REGION
        self.endpoint_url = endpoint_url or settings.S3_ENDPOINT_URL or None

    def _get_client(self):
        try:
            import boto3  # type: ignore
        except ImportError as exc:
            raise RuntimeError("S3 storage backend requires 'boto3' package installed.") from exc
        if not self.bucket:
            raise RuntimeError("S3_BUCKET environment variable must be set when STORAGE_BACKEND=s3.")
        return boto3.client("s3", region_name=self.region, endpoint_url=self.endpoint_url)

    def save_bytes(self, object_key: str, data: bytes, org_id: str = "default") -> Dict[str, Any]:
        client = self._get_client()
        s3_key = f"tenants/{org_id}/{object_key.lstrip('/')}"
        client.put_object(
            Bucket=self.bucket,
            Key=s3_key,
            Body=data,
            ServerSideEncryption="AES256",
        )
        return {
            "backend": "s3",
            "storage_path": f"s3://{self.bucket}/{s3_key}",
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def read_bytes(self, storage_path: str) -> bytes:
        client = self._get_client()
        stripped = storage_path.replace("s3://", "", 1)
        bucket, key = stripped.split("/", 1)
        resp = client.get_object(Bucket=bucket, Key=key)
        return resp["Body"].read()


def get_storage_backend() -> StorageBackend:
    if settings.STORAGE_BACKEND.lower() == "s3":
        return S3StorageBackend()
    return LocalStorageBackend()


storage_backend = get_storage_backend()
