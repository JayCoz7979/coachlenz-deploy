import boto3
import os
import re
from datetime import datetime, timedelta
from botocore.config import Config
from backend.config import settings

LOCAL_STORAGE_DIR = "/tmp/coachlenz-files"

# Internal worker presigned-GET lifetime. Long enough for one 5-minute ffmpeg window
# plus a probe retry and clock skew; short enough that a leaked URL dies quickly.
# Workers must mint a fresh URL for EVERY ffmpeg/ffprobe call (never one per job).
R2_WORKER_PRESIGN_TTL_SECONDS = 600
_r2_available = None

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def safe_object_name(filename: str) -> str:
    """Reduce a user-supplied filename to a safe object-key segment: strip any
    path components (basename), allow only [A-Za-z0-9._-], and cap length. Stops
    key injection / path traversal via the filename when building 'games/<org>/.../<name>'."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    base = _SAFE_NAME_RE.sub("_", base).lstrip(".") or "file"
    return base[:180]


def _safe_local_path(key: str) -> str:
    """Resolve `key` under LOCAL_STORAGE_DIR and refuse anything that escapes it.
    Without this, a key like '../../etc/passwd' on the unauthenticated /files/{key:path}
    endpoints is an arbitrary host-file read/write in local (no-R2) mode."""
    base = os.path.realpath(LOCAL_STORAGE_DIR)
    path = os.path.realpath(os.path.join(base, key.replace("/", os.sep)))
    if path != base and not path.startswith(base + os.sep):
        raise ValueError("Invalid file key")
    return path


def _use_local() -> bool:
    global _r2_available
    if _r2_available is None:
        _r2_available = bool(settings.R2_ACCOUNT_ID and settings.R2_ACCESS_KEY_ID and settings.R2_SECRET_ACCESS_KEY)
    return not _r2_available


def _base_url() -> str:
    return settings.APP_URL.rstrip("/")


def get_r2_client():
    return boto3.client(
        "s3",
        endpoint_url=f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=settings.R2_ACCESS_KEY_ID,
        aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


def generate_presigned_upload_url(key: str, content_type: str = "video/mp4") -> dict:
    if _use_local():
        os.makedirs(LOCAL_STORAGE_DIR, exist_ok=True)
        upload_url = f"{_base_url()}/files/upload/{key}"
        return {"upload_url": upload_url, "key": key}
    client = get_r2_client()
    url = client.generate_presigned_url(
        "put_object",
        Params={"Bucket": settings.R2_BUCKET_NAME, "Key": key, "ContentType": content_type},
        ExpiresIn=3600,
    )
    return {"upload_url": url, "key": key}


def upload_fileobj(key: str, fileobj, content_type: str = "video/mp4"):
    """Stream a file-like object straight to R2 server-side (multipart under the
    hood — bounded memory). Used by the proxy-upload endpoint so the browser never
    has to PUT to R2 directly, sidestepping the need for R2 bucket CORS."""
    if _use_local():
        os.makedirs(LOCAL_STORAGE_DIR, exist_ok=True)
        save_local_file(key, fileobj.read())
        return {"key": key}
    client = get_r2_client()
    client.upload_fileobj(
        fileobj, settings.R2_BUCKET_NAME, key,
        ExtraArgs={"ContentType": content_type},
    )
    return {"key": key}


def generate_presigned_download_url(key: str, expires_in: int = 604800) -> str:
    if _use_local():
        return f"{_base_url()}/files/{key}"
    client = get_r2_client()
    return client.generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.R2_BUCKET_NAME, "Key": key},
        ExpiresIn=expires_in,
    )


def safe_download_url(key: str, expires_in: int = 604800):
    """A freshly presigned download URL for `key`, or None when there's no key or R2
    can't be reached. Never raises: a stale or unavailable clip URL must never 500 a
    share page — the caller shows 'video unavailable' instead. Presigning on read (vs
    storing a URL) is what keeps long-lived share links playable past the old expiry."""
    if not key:
        return None
    try:
        return generate_presigned_download_url(key, expires_in=expires_in)
    except Exception:
        return None


def delete_object(key: str):
    if _use_local():
        path = _safe_local_path(key)
        if os.path.exists(path):
            os.remove(path)
        return
    client = get_r2_client()
    client.delete_object(Bucket=settings.R2_BUCKET_NAME, Key=key)


def get_download_expiry() -> datetime:
    return datetime.utcnow() + timedelta(days=7)


def save_local_file(key: str, data: bytes):
    path = _safe_local_path(key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def read_local_file(key: str) -> bytes | None:
    path = _safe_local_path(key)
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return f.read()
