"""Runtime compatibility exports for the shared immutable S3 adapter."""

from urllib.parse import urlparse

import httpx
from platform_common.object_store import (
    InventoryObject,
    ObjectInventoryPage,
    S3SigV4ObjectStore,
    _sign_s3_v4_headers,
)

from agent_runtime.settings import RuntimeSettings


def create_object_store(settings: RuntimeSettings) -> S3SigV4ObjectStore:
    """Create the process-owned S3/MinIO object store adapter from runtime settings."""
    client = (
        httpx.AsyncClient(timeout=settings.s3_timeout_seconds)
        if settings.s3_endpoint and settings.s3_access_key and settings.s3_secret_key
        else None
    )
    return S3SigV4ObjectStore(
        endpoint=settings.s3_endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
        region=settings.s3_region,
        timeout_seconds=settings.s3_timeout_seconds,
        client=client,
        owns_client=client is not None,
    )


def probe_object_store_sync(
    settings: RuntimeSettings,
    *,
    timeout_seconds: float = 0.8,
) -> bool:
    """Bounded synchronous SigV4 HEAD /<bucket> readiness check (never leaks secrets)."""
    endpoint = settings.s3_endpoint.rstrip("/")
    bucket = settings.s3_bucket.strip()
    parsed = urlparse(endpoint) if endpoint else None
    host = parsed.netloc if parsed else ""
    if not (endpoint and host and settings.s3_access_key and settings.s3_secret_key and bucket):
        return False
    if "/" in bucket or "\\" in bucket or ".." in bucket:
        return False
    uri_path = f"/{bucket}"
    headers = _sign_s3_v4_headers(
        method="HEAD",
        host=host,
        uri_path=uri_path,
        payload=b"",
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        region=settings.s3_region,
    )
    try:
        with httpx.Client(timeout=timeout_seconds, trust_env=False) as client:
            resp = client.head(f"{endpoint}{uri_path}", headers=headers)
            return bool(resp.status_code == 200)
    except (httpx.TimeoutException, httpx.TransportError, OSError, ValueError):
        return False


__all__ = [
    "InventoryObject",
    "ObjectInventoryPage",
    "S3SigV4ObjectStore",
    "_sign_s3_v4_headers",
    "create_object_store",
    "probe_object_store_sync",
]
