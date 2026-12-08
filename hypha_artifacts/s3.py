"""S3 operations — file upload, download, presigned URLs, multipart.

Write operations (put_object, delete_object) use a custom aiohttp-based S3
client with manual AWS Signature V4 signing.  This bypasses aiobotocore's
put_object which hangs with MinIO and produces signature errors with GCS.

Read operations, listing, presigned URLs, and multipart uploads continue to
use aiobotocore (no known issues there).
"""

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
        """Create an S3 client context manager.

        public=True signs against the public endpoint (presigned URLs handed to clients):
        SigV4 covers the Host header, so the URL must be signed for the host it is used on.
        """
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

        async def stream():
            async with self._get_client() as client:
                resp = await client.get_object(
                    Bucket=self.config.bucket,
                    Key=key,
                )
                async for chunk in resp["Body"].iter_chunks(chunk_size=8192):
                    yield chunk

        return StreamingResponse(stream(), media_type=content_type)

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
    ) -> List[Dict[str, Any]]:
        """List files in an artifact version."""
        base_key = self._make_key(workspace, artifact_id, version_index, prefix)
        files = []
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(
                Bucket=self.config.bucket,
                Prefix=base_key,
            ):
                for obj in page.get("Contents", []):
                    # Strip the base prefix to get relative path
                    full_prefix = self._make_key(workspace, artifact_id, version_index, "")
                    rel_path = obj["Key"][len(full_prefix):]
                    files.append({
                        "path": rel_path,
                        "size": obj["Size"],
                        "last_modified": obj["LastModified"].isoformat(),
                    })
        return files

    async def remove_artifact_files(self, workspace: str, artifact_id: str):
        """Delete all files for an artifact.

        Uses individual delete_object calls for GCS compatibility
        (GCS S3-compatible API does not implement DeleteObjects).
        """
        prefix = self._make_artifact_prefix(workspace, artifact_id)
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(
                Bucket=self.config.bucket,
                Prefix=prefix,
            ):
                for obj in page.get("Contents", []):
                    try:
                        await client.delete_object(
                            Bucket=self.config.bucket,
                            Key=obj["Key"],
                        )
                    except ClientError as e:
                        logger.warning(f"Failed to delete {obj['Key']}: {e}")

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
            async for chunk in resp["Body"].iter_chunks(chunk_size=65536):
                yield chunk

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
                await client.head_object(Bucket=self.config.bucket, Key=src)
            except ClientError:
                return  # new file: nothing committed to protect
            try:
                await client.copy_object(Bucket=self.config.bucket, Key=dst,
                                         CopySource={"Bucket": self.config.bucket, "Key": src})
            except ClientError as e:
                logger.warning("stage backup of %s failed: %s", src, e)

    async def restore_stage_backup(self, workspace: str, artifact_id: str, version_index: int) -> set:
        root = self._stage_backup_root(workspace, artifact_id)
        restored = set()
        async with self._get_client() as client:
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.config.bucket, Prefix=root):
                for obj in page.get("Contents", []):
                    rel = obj["Key"][len(root):]
                    try:
                        await client.copy_object(
                            Bucket=self.config.bucket,
                            Key=self._make_key(workspace, artifact_id, version_index, rel),
                            CopySource={"Bucket": self.config.bucket, "Key": obj["Key"]},
                        )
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
                    await client.copy_object(
                        Bucket=self.config.bucket,
                        CopySource={"Bucket": self.config.bucket, "Key": obj["Key"]},
                        Key=target_key,
                    )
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
