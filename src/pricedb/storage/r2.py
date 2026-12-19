"""Cloudflare R2 ObjectStore (S3-compatible).

R2 is never public: `r2.dev` is rate-limited, documented as development-only and gets no
Cloudflare caching. The read API reaches these objects through a binding instead.

The client is shared across threads: botocore clients are safe for concurrent calls, but
the connection pool defaults to 10, so a job writing with more workers than that would
serialise on the pool and log `Connection pool is full`. MAX_POOL_CONNECTIONS sizes it
above any concurrency the jobs use.
"""

from __future__ import annotations

import os

from .base import StoredObject

REQUIRED_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")

# Headroom over the jobs' write concurrency; botocore's own default is 10.
MAX_POOL_CONNECTIONS = 64


def _require(name: str) -> str:
    """Fail with the variable name rather than a bare KeyError from deep in a job."""
    value = os.environ.get(name)
    if not value:
        missing = [n for n in REQUIRED_ENV if not os.environ.get(n)]
        raise RuntimeError(
            f"{name} is not set. Missing R2 settings: {', '.join(missing)}. "
            "See docs/SETUP.md; in CI these come from GitHub Secrets."
        )
    return value


class R2Store:
    def __init__(
        self,
        bucket: str | None = None,
        *,
        account_id: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        max_pool_connections: int = MAX_POOL_CONNECTIONS,
    ) -> None:
        import boto3
        from botocore.config import Config

        self.bucket = bucket or _require("R2_BUCKET")
        account = account_id or _require("R2_ACCOUNT_ID")
        self._client = boto3.client(
            "s3",
            endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
            aws_access_key_id=access_key_id or _require("R2_ACCESS_KEY_ID"),
            aws_secret_access_key=secret_access_key or _require("R2_SECRET_ACCESS_KEY"),
            region_name="auto",
            config=Config(max_pool_connections=max_pool_connections),
        )

    def put(
        self, key: str, body: bytes, *, content_type: str, content_encoding: str | None = None
    ) -> StoredObject:
        extra = {"ContentType": content_type}
        if content_encoding:
            extra["ContentEncoding"] = content_encoding
        resp = self._client.put_object(Bucket=self.bucket, Key=key, Body=body, **extra)
        return StoredObject(key=key, size=len(body), etag=resp.get("ETag"))

    def get(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError

        try:
            return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError:
            return False

    def delete(self, key: str) -> bool:
        """Delete one object. R2 returns success for a key that was never there, so the
        return value says the key is gone, not that this call removed it."""
        self._client.delete_object(Bucket=self.bucket, Key=key)
        return True

    def list(self, prefix: str) -> list[StoredObject]:
        out: list[StoredObject] = []
        token: str | None = None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            page = self._client.list_objects_v2(**kw)
            for obj in page.get("Contents", []):
                out.append(
                    StoredObject(key=obj["Key"], size=obj["Size"], etag=obj.get("ETag"))
                )
            if not page.get("IsTruncated"):
                return out
            token = page.get("NextContinuationToken")
