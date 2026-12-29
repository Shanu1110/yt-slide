"""Optional Cloudflare R2 offload for video exports larger than the relay limit."""
import os
from urllib.parse import urlsplit


def r2_configured():
    return all(
        os.environ.get(name)
        for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    )


def is_valid_video_url(url):
    """Allow only HTTPS presigned links on Cloudflare R2 storage hosts."""
    if type(url) is not str or len(url) > 2048:
        return False
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and parsed.username is None
        and parsed.port in (None, 443)
        and host.endswith(".r2.cloudflarestorage.com")
    )


def upload_large_video(local_path, job_key, expires_seconds=3600):
    """Upload a video file to Cloudflare R2 and return a temporary signed download URL.

    Requires optional boto3 package and R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
    R2_SECRET_ACCESS_KEY, R2_BUCKET environment variables on the worker host.
    """
    if not r2_configured():
        raise RuntimeError("Cloudflare R2 is not configured.")
    import boto3

    account_id = os.environ["R2_ACCOUNT_ID"].strip()
    bucket = os.environ["R2_BUCKET"].strip()
    ext = local_path.suffix.lower() if local_path.suffix.lower() in (".mp4", ".webm") else ".mp4"
    object_key = f"slidenotes/{job_key}/video{ext}"
    content_type = "video/mp4" if ext == ".mp4" else "video/webm"
    endpoint = f"https://{account_id}.r2.cloudflarestorage.com"

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        region_name="auto",
    )
    client.upload_file(
        str(local_path),
        bucket,
        object_key,
        ExtraArgs={"ContentType": content_type},
    )
    return client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": object_key},
        ExpiresIn=expires_seconds,
    )
