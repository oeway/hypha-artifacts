"""S3 operations — file upload, download, presigned URLs, multipart.

Write operations (put_object, delete_object) use a custom aiohttp-based S3
client with manual AWS Signature V4 signing.  This bypasses aiobotocore's
put_object which hangs with MinIO and produces signature errors with GCS.

Read operations, listing, presigned URLs, and multipart uploads continue to
use aiobotocore (no known issues there).
"""

import asyncio
import logging
import mimetypes
from datetime import datetime
from typing import Any, Dict, List, Optional

from aiobotocore.session import get_session
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from hypha_artifacts.git.s3_async import AsyncS3Client

logger = logging.getLogger("hypha_artifacts.s3")


_ACTIVE_EXT = (".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".xsl", ".js", ".mjs", ".shtml", ".swf")


def _is_active_content(path: str) -> bool:
    return path.lower().endswith(_ACTIVE_EXT)


class S3Config(BaseModel):
    """S3 connection configuration."""
    endpoint_url: str
    access_key_id: str
    secret_access_key: str
    region_name: str = "us-east-1"
    bucket: str = "hypha-artifacts"
    prefix: str = "artifacts"
    # Absolute key prefix that REPLACES "{workspace}/{prefix}" (hypha's per-artifact
    # S3_PREFIX semantics: key = join(key_prefix, "{id}/v{n}/{path}")). None = default layout.
    key_prefix: Optional[str] = None
    # Host used to SIGN presigned URLs handed to clients (hypha's ENDPOINT_URL_PUBLIC).
    public_endpoint_url: Optional[str] = None


def _parse_range(header: str, size: int):
    """Single `bytes=a-b` / `bytes=a-` / `bytes=-n` range -> (start, end) inclusive, or None."""
    import re as _re
    m = _re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header or "")
    if not m or (not m.group(1) and not m.group(2)) or size == 0:
        return None
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:
        n = int(m.group(2))
        start, end = max(0, size - n), size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return None
    return start, end


class _SharedClient:
    """`async with ctl._get_client() as c:` without creating/closing a client each time."""

    def __init__(self, ctl, public):
        self._ctl, self._public = ctl, public

    async def __aenter__(self):
        return await self._ctl._shared_client(self._public)

    async def __aexit__(self, *exc):
        return False


MAX_SINGLE_COPY = 5 * 1024 ** 3      # S3 CopyObject limit
COPY_PART = 1024 ** 3                # multipart-copy part size (1 GiB)


class S3Controller:
    """Manages S3 operations for artifact file storage."""

    def __init__(self, config: S3Config):
        self.config = config
        self._session = get_session()
        # Reliable aiohttp-based client for write operations (put/delete).
        # Bypasses aiobotocore put_object issues (hangs on MinIO, signature
        # errors on GCS).
        self._async_client = AsyncS3Client(
            endpoint_url=config.endpoint_url,
            access_key_id=config.access_key_id,
            secret_access_key=config.secret_access_key,
            region_name=config.region_name,
        )

    def _get_client(self, public: bool = False):
        """Context manager yielding a SHARED, long-lived S3 client (one per endpoint flavour).

        A new aiobotocore client per call costs ~9 ms (construction + fresh connection pool)
        vs ~1 ms reused (measured); aiobotocore clients are safe for concurrent use.
        public=True signs against the public endpoint (presigned URLs handed to clients):
        SigV4 covers the Host header, so the URL must be signed for the host it is used on.
        """
        return _SharedClient(self, public)

    async def _shared_client(self, public: bool):
        key = bool(public and self.config.public_endpoint_url)
        if not hasattr(self, "_clients"):
            self._clients = {}
            self._client_lock = asyncio.Lock()
        client = self._clients.get(key)
        if client is not None:
            return client[1]
        async with self._client_lock:
            if key not in self._clients:
                cm = self._new_client(public)
                self._clients[key] = (cm, await cm.__aenter__())
        return self._clients[key][1]

    async def close(self):
        for cm, _ in list(getattr(self, "_clients", {}).values()):
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass
        self._clients = {}
        await self._async_client.close()

    def _new_client(self, public: bool = False):
        return self._session.create_client(
            "s3",
            endpoint_url=(self.config.public_endpoint_url if public and self.config.public_endpoint_url
                          else self.config.endpoint_url),
            aws_access_key_id=self.config.access_key_id,
            aws_secret_access_key=self.config.secret_access_key,
            region_name=self.config.region_name,
            config=Config(
                signature_version="s3v4",
                s3={"payload_signing_enabled": True},
                connect_timeout=60,
                read_timeout=300,
                max_pool_connections=64,
                retries={"max_attempts": 4, "mode": "standard"},
            ),
        )

    def _base(self, workspace: str) -> str:
        """Key prefix under which an artifact's id directory lives ('' or 'a/b/')."""
        if self.config.key_prefix is not None:
            base = self.config.key_prefix.strip("/")
        else:
            base = f"{workspace}/{self.config.prefix}"
        return f"{base}/" if base else ""

    def _make_key(self, workspace: str, artifact_id: str, version_index: int, file_path: str) -> str:
        """Build an S3 key for a file (file_path validated here, so no caller can skip it)."""
        self._validate_file_path(file_path, allow_empty=True)
        return f"{self._base(workspace)}{artifact_id}/v{version_index}/{file_path}"

    def _make_artifact_prefix(self, workspace: str, artifact_id: str) -> str:
        """Build an S3 prefix for an artifact."""
        return f"{self._base(workspace)}{artifact_id}/"

    def same_storage(self, other: "S3Controller") -> bool:
        a, b = self.config, other.config
        return (a.endpoint_url, a.bucket, a.access_key_id) == (b.endpoint_url, b.bucket, b.access_key_id)

    async def ensure_bucket(self):
        """Create bucket if it doesn't exist."""
        async with self._get_client() as client:
            try:
                await client.head_bucket(Bucket=self.config.bucket)
                logger.info(f"Bucket exists: {self.config.bucket}")
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                if error_code in ("403", "Forbidden"):
                    # Bucket exists but we may not have ListBucket permission.
                    # This is fine for GCS — we can still read/write objects.
                    logger.warning(f"Bucket {self.config.bucket} returned 403 on HeadBucket — assuming it exists")
                    return
                try:
                    await client.create_bucket(Bucket=self.config.bucket)
                    logger.info(f"Created bucket: {self.config.bucket}")
                except ClientError as create_err:
                    logger.warning(f"Could not create bucket {self.config.bucket}: {create_err}. Assuming it exists.")

    async def put_file(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
        data: bytes,
    ) -> Dict[str, Any]:
        """Upload a file to S3.

        Uses the aiohttp-based AsyncS3Client with manual AWS SigV4 signing
        instead of aiobotocore's put_object (which hangs on MinIO and produces
        signature errors on GCS).
        """
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        await self._async_client.put_object(
            bucket=self.config.bucket,
            key=key,
            body=data,
        )
        return {"path": file_path, "size": len(data)}

    @staticmethod
    def _validate_file_path(file_path: str, allow_empty: bool = False) -> None:
        """Reject traversal / absolute / control-char paths. Applied to EVERY key we build."""
        if file_path == "" and allow_empty:
            return
        if not isinstance(file_path, str) or not file_path:
            raise ValueError("Invalid file path: empty")
        if len(file_path) > 1024:
            raise ValueError("Invalid file path: too long")
        if any(ord(c) < 32 or ord(c) == 127 for c in file_path):
            raise ValueError("Invalid file path: control characters not allowed")
        if file_path.startswith("/") or file_path.startswith("\\"):
            raise ValueError("Invalid file path: absolute paths not allowed")
        parts = file_path.replace("\\", "/").split("/")
        if any(p in (".", "..") for p in parts):
            raise ValueError("Invalid file path: path traversal not allowed")
        # Interior empty segments ("a//b") would alias other keys; a trailing "/" (directory
        # prefix) is allowed.
        if any(p == "" for p in parts[:-1]):
            raise ValueError("Invalid file path: empty path segment")

    async def get_file(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
        *,
        inject_head: Optional[str] = None,
        range_header: Optional[str] = None,
    ) -> StreamingResponse:
        """Get a file from S3 as a streaming response.

        Args:
            inject_head: Optional HTML snippet to inject before </head> in HTML
                files. Used for cross-origin bridge scripts when serving
                creations from an isolated content domain.
        """
        self._validate_file_path(file_path)
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

        # Pre-flight check: verify the file exists before starting the streaming
        # response. Without this, S3 errors occur mid-stream after 200 is sent,
        # causing ERR_HTTP2_PROTOCOL_ERROR in browsers.
        async with self._get_client() as client:
            try:
                head = await client.head_object(Bucket=self.config.bucket, Key=key)
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code in ("404", "NoSuchKey"):
                    raise KeyError(f"File not found: {file_path}")
                raise

        # For HTML files with injection, buffer and modify
        # (injection buffers the whole page in memory: only for reasonably sized HTML)
        if (inject_head and content_type and content_type.startswith("text/html")
                and head.get("ContentLength", 0) <= 5 * 1024 * 1024):
            async def stream_with_inject():
                chunks = []
                async with self._get_client() as client:
                    resp = await client.get_object(
                        Bucket=self.config.bucket,
                        Key=key,
                    )
                    async for chunk in resp["Body"].iter_chunks(chunk_size=8192):
                        chunks.append(chunk)
                html = b"".join(chunks)
                # Inject before </head> (case-insensitive)
                marker = b"</head>"
                marker_upper = b"</HEAD>"
                if marker in html:
                    html = html.replace(marker, inject_head.encode() + marker, 1)
                elif marker_upper in html:
                    html = html.replace(marker_upper, inject_head.encode() + marker_upper, 1)
                yield html

            return StreamingResponse(stream_with_inject(), media_type=content_type)

        size = int(head.get("ContentLength", 0))
        headers = {"Accept-Ranges": "bytes"}
        if head.get("ETag"):
            headers["ETag"] = head["ETag"]
        if head.get("LastModified"):
            from datetime import timezone as _tz
            from email.utils import format_datetime
            # botocore returns dateutil's tzutc; usegmt needs the stdlib UTC tzinfo
            headers["Last-Modified"] = format_datetime(head["LastModified"].astimezone(_tz.utc), usegmt=True)
        status, rng = 200, None
        if range_header:
            rng = _parse_range(range_header, size)
            if rng is None:
                from fastapi.responses import Response
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {rng[0]}-{rng[1]}/{size}"
            headers["Content-Length"] = str(rng[1] - rng[0] + 1)
        else:
            headers["Content-Length"] = str(size)

        async def stream():
            kwargs = {"Bucket": self.config.bucket, "Key": key}
            if rng:
                kwargs["Range"] = f"bytes={rng[0]}-{rng[1]}"
            async with self._get_client() as client:
                resp = await client.get_object(**kwargs)
                body = resp["Body"]
                try:
                    async for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                        yield chunk
                finally:
                    body.close()

        return StreamingResponse(stream(), status_code=status, media_type=content_type, headers=headers)

    async def get_file_info(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
    ) -> Dict[str, Any]:
        """Get file metadata from S3."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client() as client:
            try:
                resp = await client.head_object(Bucket=self.config.bucket, Key=key)
                return {
                    "path": file_path,
                    "size": resp["ContentLength"],
                    "last_modified": resp["LastModified"].isoformat(),
                    "etag": resp["ETag"],
                }
            except ClientError:
                return None

    async def remove_file(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
    ):
        """Delete a file from S3."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        await self._async_client.delete_object(
            bucket=self.config.bucket,
            key=key,
        )

    async def list_files(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        prefix: str = "",
        *,
        delimiter: Optional[str] = None,
        max_items: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """List files in an artifact version.

        delimiter="/" lists ONE directory level (sub-directories come back as
        ``{"type": "directory"}`` entries) — what a browser needs for huge artifacts.
        ``max_items`` stops paging once that many entries were collected (S3 returns keys in
        lexicographic order, so the result is a stable prefix of the full listing).
        """
        if prefix:
            self._validate_file_path(prefix.rstrip("/") or "x")
        base_key = self._make_key(workspace, artifact_id, version_index, prefix)
        full_prefix = self._make_key(workspace, artifact_id, version_index, "")
        files: List[Dict[str, Any]] = []
        kwargs = {"Bucket": self.config.bucket, "Prefix": base_key}
        if delimiter:
            kwargs["Delimiter"] = delimiter
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(**kwargs):
                for cp in page.get("CommonPrefixes", []) or []:
                    rel = cp["Prefix"][len(full_prefix):].rstrip("/")
                    files.append({"path": rel, "name": rel.rsplit("/", 1)[-1], "type": "directory"})
                for obj in page.get("Contents", []):
                    rel_path = obj["Key"][len(full_prefix):]
                    if not rel_path or rel_path.endswith("/"):
                        continue
                    entry = {
                        "path": rel_path,
                        "size": obj["Size"],
                        "last_modified": obj["LastModified"].isoformat(),
                    }
                    if delimiter:
                        entry["name"] = rel_path.rsplit("/", 1)[-1]
                        entry["type"] = "file"
                    files.append(entry)
                if max_items is not None and len(files) >= max_items:
                    break
        return files

    async def list_page(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        prefix: str = "",
        *,
        delimiter: Optional[str] = None,
        limit: int = 1000,
        start_after: Optional[str] = None,
    ):
        """ONE S3 request: up to ``limit`` entries after the relative key ``start_after``.

        Returns (entries, next_start_after). The cursor is a key RELATIVE to the version
        folder and is always applied together with the artifact's own prefix, so a forged
        cursor can never reach other keys. Cost per page is constant at any depth (offset
        paging re-lists everything before the offset).
        """
        if prefix:
            self._validate_file_path(prefix.rstrip("/") or "x")
        full_prefix = self._make_key(workspace, artifact_id, version_index, "")
        kwargs = {"Bucket": self.config.bucket, "Prefix": full_prefix + prefix,
                  "MaxKeys": max(1, min(int(limit), 1000))}
        if delimiter:
            kwargs["Delimiter"] = delimiter
        if start_after:
            # a cursor is a relative key we issued (optionally + "/\U0010FFFF" after a dir)
            base = start_after[:-2] if start_after.endswith("/\U0010FFFF") else start_after
            try:
                self._validate_file_path(base)
            except ValueError:
                raise ValueError("Invalid cursor")
            kwargs["StartAfter"] = full_prefix + start_after
        async with self._get_client() as client:
            page = await client.list_objects_v2(**kwargs)
        entries = []
        for cp in page.get("CommonPrefixes", []) or []:
            rel = cp["Prefix"][len(full_prefix):].rstrip("/")
            entries.append({"path": rel, "name": rel.rsplit("/", 1)[-1], "type": "directory"})
        for obj in page.get("Contents", []):
            rel = obj["Key"][len(full_prefix):]
            if not rel or rel.endswith("/"):
                continue
            entries.append({"path": rel, "name": rel.rsplit("/", 1)[-1], "type": "file",
                            "size": obj["Size"], "last_modified": obj["LastModified"].isoformat()})
        # S3 merges keys and common prefixes in key order; keep that order for the client
        entries.sort(key=lambda e: e["path"] + ("/" if e["type"] == "directory" else ""))
        nxt = None
        if page.get("IsTruncated") and entries:
            last = entries[-1]
            # after a directory, skip everything beneath it ("dir/" + highest code point)
            nxt = last["path"] + ("/\U0010FFFF" if last["type"] == "directory" else "")
        return entries, nxt

    async def remove_artifact_files(self, workspace: str, artifact_id: str) -> int:
        """Delete all objects of an artifact: DeleteObjects in batches of 1000 (per-object
        fallback for stores that lack it, e.g. GCS). Returns the number deleted."""
        prefix = self._make_artifact_prefix(workspace, artifact_id)
        deleted = 0
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.config.bucket, Prefix=prefix):
                keys = [o["Key"] for o in page.get("Contents", [])]
                for i in range(0, len(keys), 1000):
                    batch = keys[i:i + 1000]
                    try:
                        resp = await client.delete_objects(
                            Bucket=self.config.bucket,
                            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
                        )
                        errs = resp.get("Errors") or []
                        for e in errs:
                            logger.warning("delete %s failed: %s", e.get("Key"), e.get("Message"))
                        deleted += len(batch) - len(errs)
                    except ClientError as e:
                        code = e.response.get("Error", {}).get("Code", "")
                        if code not in ("NotImplemented", "MethodNotAllowed", "InvalidRequest"):
                            raise
                        for k in batch:
                            await client.delete_object(Bucket=self.config.bucket, Key=k)
                            deleted += 1
        return deleted

    async def _copy(self, client, src_key: str, dst_key: str, size: Optional[int] = None):
        """Server-side copy of any size: CopyObject up to 5 GiB, multipart UploadPartCopy above."""
        if size is None:
            size = (await client.head_object(Bucket=self.config.bucket, Key=src_key))["ContentLength"]
        source = {"Bucket": self.config.bucket, "Key": src_key}
        if size <= MAX_SINGLE_COPY:
            await client.copy_object(Bucket=self.config.bucket, Key=dst_key, CopySource=source)
            return
        up = await client.create_multipart_upload(Bucket=self.config.bucket, Key=dst_key)
        try:
            parts = []
            for n, start in enumerate(range(0, size, COPY_PART), start=1):
                end = min(start + COPY_PART, size) - 1
                r = await client.upload_part_copy(
                    Bucket=self.config.bucket, Key=dst_key, UploadId=up["UploadId"], PartNumber=n,
                    CopySource=source, CopySourceRange=f"bytes={start}-{end}",
                )
                parts.append({"PartNumber": n, "ETag": r["CopyPartResult"]["ETag"]})
            await client.complete_multipart_upload(
                Bucket=self.config.bucket, Key=dst_key, UploadId=up["UploadId"],
                MultipartUpload={"Parts": parts},
            )
        except BaseException:
            await client.abort_multipart_upload(Bucket=self.config.bucket, Key=dst_key, UploadId=up["UploadId"])
            raise

    async def generate_presigned_url(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
        method: str = "get_object",
        expires_in: int = 3600,
    ) -> str:
        """Generate a presigned URL for direct S3 access."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        params = {"Bucket": self.config.bucket, "Key": key}
        if method == "get_object" and _is_active_content(file_path):
            # HTML/SVG/XML/JS must never render inline on the storage origin either
            from urllib.parse import quote
            name = file_path.rsplit("/", 1)[-1]
            params["ResponseContentDisposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
            params["ResponseContentType"] = "application/octet-stream"
        async with self._get_client(public=True) as client:
            url = await client.generate_presigned_url(method, Params=params, ExpiresIn=expires_in)
        return url

    async def start_multipart_upload(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
    ) -> str:
        """Start a multipart upload. Returns upload_id."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        async with self._get_client() as client:
            resp = await client.create_multipart_upload(
                Bucket=self.config.bucket,
                Key=key,
                ContentType=content_type,
            )
        return resp["UploadId"]

    async def generate_presigned_upload_part(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
        upload_id: str,
        part_number: int,
        expires_in: int = 3600,
    ) -> str:
        """Generate a presigned URL for uploading a part."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client(public=True) as client:
            url = await client.generate_presigned_url(
                "upload_part",
                Params={
                    "Bucket": self.config.bucket,
                    "Key": key,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=expires_in,
            )
        return url

    async def complete_multipart_upload(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
        upload_id: str,
        parts: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Complete a multipart upload."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client() as client:
            resp = await client.complete_multipart_upload(
                Bucket=self.config.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={
                    "Parts": [
                        {"PartNumber": p["part_number"], "ETag": p["etag"]}
                        for p in parts
                    ]
                },
            )
        return {"path": file_path, "etag": resp.get("ETag")}

    async def list_multipart_parts(self, workspace, artifact_id, version_index, file_path, upload_id) -> list:
        """Parts already uploaded (for resuming an interrupted upload)."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        parts = []
        async with self._get_client() as client:
            paginator = client.get_paginator("list_parts")
            async for page in paginator.paginate(Bucket=self.config.bucket, Key=key, UploadId=upload_id):
                parts += [{"part_number": p["PartNumber"], "etag": p["ETag"], "size": p["Size"]}
                          for p in page.get("Parts", [])]
        return parts

    async def find_multipart_path(self, workspace, artifact_id, version_index, upload_id) -> Optional[str]:
        root = self._make_key(workspace, artifact_id, version_index, "")
        async with self._get_client() as client:
            paginator = client.get_paginator("list_multipart_uploads")
            async for page in paginator.paginate(Bucket=self.config.bucket, Prefix=root):
                for u in page.get("Uploads", []) or []:
                    if u.get("UploadId") == upload_id and u.get("Key", "").startswith(root):
                        return u["Key"][len(root):]
        return None

    async def abort_multipart_upload(self, workspace, artifact_id, version_index, file_path, upload_id):
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client() as client:
            await client.abort_multipart_upload(Bucket=self.config.bucket, Key=key, UploadId=upload_id)

    async def stream_file(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
    ):
        """Stream file content from S3 as an async generator of bytes."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client() as client:
            resp = await client.get_object(Bucket=self.config.bucket, Key=key)
            body = resp["Body"]
            try:
                async for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                    yield chunk
            finally:
                body.close()

    async def head_file(
        self,
        workspace: str,
        artifact_id: str,
        version_index: int,
        file_path: str,
    ) -> dict:
        """Get file metadata (size, etc.) from S3."""
        key = self._make_key(workspace, artifact_id, version_index, file_path)
        async with self._get_client() as client:
            resp = await client.head_object(Bucket=self.config.bucket, Key=key)
            return {
                "size": resp["ContentLength"],
                "last_modified": resp["LastModified"],
                "etag": resp.get("ETag", ""),
            }

    # ── In-place staged edit backup (hypha #1041-compatible layout) ─────
    # Pristine committed bytes are stashed at {prefix}/{id}/.stage_backup/{path} — the SAME
    # location hypha uses, so either server can discard an edit the other one staged.

    def _stage_backup_root(self, workspace: str, artifact_id: str) -> str:
        return f"{self._make_artifact_prefix(workspace, artifact_id)}.stage_backup/"

    async def backup_for_inplace_edit(self, workspace: str, artifact_id: str, version_index: int, path: str):
        """Copy committed v{version_index}/{path} aside once per staging session."""
        src = self._make_key(workspace, artifact_id, version_index, path)
        dst = self._stage_backup_root(workspace, artifact_id) + path
        async with self._get_client() as client:
            try:
                await client.head_object(Bucket=self.config.bucket, Key=dst)
                return  # already backed up this session — keep the pristine copy
            except ClientError:
                pass
            try:
                head = await client.head_object(Bucket=self.config.bucket, Key=src)
            except ClientError:
                return  # new file: nothing committed to protect
            # A failed backup must STOP the in-place write: otherwise discard could not restore
            # the committed bytes (silent data loss). _copy handles objects > 5 GiB.
            await self._copy(client, src, dst, head["ContentLength"])

    async def restore_stage_backup(self, workspace: str, artifact_id: str, version_index: int) -> set:
        root = self._stage_backup_root(workspace, artifact_id)
        restored = set()
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.config.bucket, Prefix=root):
                for obj in page.get("Contents", []):
                    rel = obj["Key"][len(root):]
                    try:
                        await self._copy(client, obj["Key"],
                                         self._make_key(workspace, artifact_id, version_index, rel), obj["Size"])
                        restored.add(rel)
                    except (ClientError, ValueError) as e:
                        logger.warning("stage restore of %s failed: %s", rel, e)
        return restored

    async def clear_stage_backup(self, workspace: str, artifact_id: str):
        root = self._stage_backup_root(workspace, artifact_id)
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.config.bucket, Prefix=root):
                for obj in page.get("Contents", []):
                    try:
                        await client.delete_object(Bucket=self.config.bucket, Key=obj["Key"])
                    except ClientError as e:
                        logger.warning("stage backup cleanup of %s failed: %s", obj["Key"], e)

    async def copy_artifact_files(
        self,
        source_workspace: str,
        source_artifact_id: str,
        source_version_index: int,
        target_workspace: str,
        target_artifact_id: str,
        target_version_index: int,
    ) -> int:
        """Copy all files from one artifact version to another. Returns count of files copied."""
        source_prefix = self._make_key(source_workspace, source_artifact_id, source_version_index, "")
        file_count = 0
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(
                Bucket=self.config.bucket,
                Prefix=source_prefix,
            ):
                for obj in page.get("Contents", []):
                    rel_path = obj["Key"][len(source_prefix):]
                    if not rel_path:
                        continue
                    target_key = self._make_key(
                        target_workspace, target_artifact_id, target_version_index, rel_path
                    )
                    await self._copy(client, obj["Key"], target_key, obj["Size"])
                    file_count += 1
        return file_count

    async def save_json(
        self,
        workspace: str,
        artifact_id: str,
        filename: str,
        data: dict,
    ):
        """Save a JSON file directly (for version metadata)."""
        import json
        key = f"{self._make_artifact_prefix(workspace, artifact_id)}{filename}"
        await self._async_client.put_object(
            bucket=self.config.bucket,
            key=key,
            body=json.dumps(data).encode(),
        )
