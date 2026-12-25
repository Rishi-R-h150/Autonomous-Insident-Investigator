"""Blob storage for raw tool results: S3-compatible stores, or a local folder for tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


class BlobStore(Protocol):
    async def put(self, key: str, data: bytes) -> str:
        """Store ``data`` under ``key`` and return its URI."""
        ...

    async def get(self, uri: str) -> bytes:
        """Return the bytes stored at ``uri``."""
        ...


class LocalBlobStore:
    """Writes blobs under a folder. Used by unit tests and offline runs."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def put(self, key: str, data: bytes) -> str:
        path = self.root / key
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, data)
        return path.resolve().as_uri()

    async def get(self, uri: str) -> bytes:
        if not uri.startswith("file://"):
            raise ValueError(f"not a local blob URI: {uri}")
        return await asyncio.to_thread(Path(uri.removeprefix("file://")).read_bytes)


class S3BlobStore:
    """Any S3-compatible store (SeaweedFS locally, AWS S3 later), through boto3."""

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str = "us-east-1",
    ) -> None:
        self.bucket = bucket
        self._client: S3Client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
        )

    async def ensure_bucket(self) -> None:
        """Create the bucket if it doesn't exist yet."""

        def ensure() -> None:
            try:
                self._client.head_bucket(Bucket=self.bucket)
            except ClientError:
                self._client.create_bucket(Bucket=self.bucket)

        await asyncio.to_thread(ensure)

    async def put(self, key: str, data: bytes) -> str:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType="application/json",
        )
        return f"s3://{self.bucket}/{key}"

    async def get(self, uri: str) -> bytes:
        bucket, _, key = uri.removeprefix("s3://").partition("/")
        if not uri.startswith("s3://") or not key:
            raise ValueError(f"not an S3 URI: {uri}")
        response = await asyncio.to_thread(self._client.get_object, Bucket=bucket, Key=key)
        return await asyncio.to_thread(response["Body"].read)
