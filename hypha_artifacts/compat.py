"""Hypha-compatible HTTP surface.

Apps written against hypha's artifact manager (bioimage.io, RI-SCALE model-hub, …) use two
things: hypha's artifact URL shapes (``/{ws}/artifacts/{alias}/files/{path}``, ``/children``,
``/create-zip-file``, …) and the ``artifact-manager`` service methods (``create``, ``edit``,
``commit``, ``put_file`` → presigned URL, …). This module serves both over plain HTTP so such
an app can switch by changing its base URL:

* ``GET /{ws}/artifacts/``, ``/{ws}/artifacts/{alias}``, ``/children``, ``/-/search``
* ``GET /{ws}/artifacts/{alias}/files/`` (one directory level) and ``/files/{path}`` (a file:
  proxied by default, like a hypha with S3 proxy on; ``use_proxy=false`` → 307 to presigned S3)
* ``PUT /{ws}/artifacts/{alias}/files/{path}`` (≤ 200 MB through the API)
* ``POST /{ws}/artifacts/{alias}/create-multipart-upload`` / ``complete-multipart-upload``
* ``GET /{ws}/artifacts/{alias}/create-zip-file``
* ``GET|POST /{any-ws}/services/artifact-manager/{method}`` — keyword arguments as query
  parameters (GET) or a JSON object (POST), exactly as hypha's HTTP service gateway.

Everything goes through the same controller and permission checks as the native API; nothing
here grants access the native routes would not.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from hypha_artifacts.artifact import ArtifactController
from hypha_artifacts.auth import get_current_user, get_optional_user
from hypha_artifacts.models import UserInfo, anonymous_user

# hypha's default is the server's S3-proxy setting; ours: proxy unless configured otherwise.
COMPAT_USE_PROXY = os.environ.get("COMPAT_USE_PROXY", "true").lower() in ("1", "true", "yes")

SERVICE_IDS = ("artifact-manager", "public:artifact-manager", "public/artifact-manager")


def _stage_param(stage) -> Optional[str]:
    """hypha's HTTP 'stage' is a string: true / false / all (anything else = committed)."""
    if stage is None or stage is False:
        return None
    if stage is True:
        return "true"
    s = str(stage).lower()
    return s if s in ("true", "false", "all", "stage", "committed") else None


def _no_or_mode(mode: Optional[str]):
    if mode and str(mode).upper() not in ("AND",):
        raise HTTPException(status_code=400, detail="Only mode=AND is supported")


def _as_list(v) -> Optional[list]:
    if v is None or v == "":
        return None
    if isinstance(v, list):
        return v
    return [x for x in str(v).split(",") if x]


def _as_dict(v) -> Optional[dict]:
    if v in (None, ""):
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            raise HTTPException(status_code=400, detail="filters must be a JSON object")
    if not isinstance(v, dict):
        raise HTTPException(status_code=400, detail="filters must be a JSON object")
    return v


def _bool(v, default=False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).lower() in ("1", "true", "yes", "on")


_UUID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$")


def _split_id(artifact_id: Any, user: Optional[UserInfo]) -> tuple:
    """hypha ids: 'workspace/alias' or a bare alias in the caller's own workspace."""
    if not isinstance(artifact_id, str) or not artifact_id.strip("/"):
        raise HTTPException(status_code=400, detail="artifact_id is required")
    artifact_id = artifact_id.strip("/")
    if "/" in artifact_id:
        ws, alias = artifact_id.split("/", 1)
        if "/" in alias:
            raise HTTPException(status_code=400, detail="artifact_id must be 'workspace/alias'")
        return ws, alias
    if user is None or user.is_anonymous:
        raise HTTPException(status_code=400, detail="Use 'workspace/alias' (anonymous callers have no workspace)")
    return user.get_workspace(), artifact_id


_UPLOAD_TAG = "hart1:"


def _pack_upload(file_path: str, upload_id: str) -> str:
    """hypha's complete call names only the upload id, so carry the file path inside it
    (opaque to clients). The path is re-validated and permission-checked on completion."""
    return _UPLOAD_TAG + base64.urlsafe_b64encode(file_path.encode()).decode().rstrip("=") + ":" + upload_id


def _unpack_upload(upload_id) -> tuple:
    if not isinstance(upload_id, str) or not upload_id:
        raise HTTPException(status_code=400, detail="upload_id is required")
    if not upload_id.startswith(_UPLOAD_TAG):
        return None, upload_id
    try:
        enc, raw = upload_id[len(_UPLOAD_TAG):].split(":", 1)
        path = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Malformed upload_id")
    if not raw:
        raise HTTPException(status_code=400, detail="Malformed upload_id")
    return path, raw


def _items_shape(entries: list) -> list:
    """Our listing entries → hypha's {name, type, size, last_modified} (dirs keep name+type)."""
    out = []
    for e in entries:
        item = {"name": e.get("name") or e.get("path", "").rstrip("/").rsplit("/", 1)[-1],
                "type": e.get("type", "file")}
        if item["type"] == "file":
            item["size"] = e.get("size", 0)
            item["last_modified"] = e.get("last_modified")
        out.append(item)
    return out


def create_compat_router(controller: ArtifactController, *, harden: Callable = None,
                         max_upload: int = 200 * 1024 * 1024, upload_slots=None) -> APIRouter:
    router = APIRouter(tags=["hypha-compatible"])

    async def _resolve(artifact_id, user) -> tuple:
        """(workspace, alias) for 'ws/alias', a bare alias (caller's workspace) or an internal id."""
        if isinstance(artifact_id, str) and _UUID.match(artifact_id.strip().lower()):
            ref = await controller.alias_of(artifact_id.strip().lower())
            if ref is not None:
                return ref
        return _split_id(artifact_id, user)

    # ── shared implementations (used by both the URL routes and the RPC shim) ──

    async def _list(user, ws, parent_alias=None, *, keywords=None, filters=None, offset=0, limit=100,
                    order_by=None, stage=None, pagination=False):
        kw = dict(keywords=_as_list(keywords), filters=_as_dict(filters), offset=int(offset),
                  limit=max(1, min(int(limit), 1000)), order_by=order_by, stage=_stage_param(stage),
                  pagination=_bool(pagination))
        if parent_alias:
            return await controller.list_children(user, f"{ws}/{parent_alias}", ws, **kw)
        return await controller.list(user, ws, **kw)

    async def _list_files(user, ws, alias, dir_path="", *, offset=0, limit=1000, version=None, stage=False):
        if _bool(stage):
            version = "stage"
        prefix = (dir_path or "").strip("/")
        prefix = f"{prefix}/" if prefix else ""
        entries = await controller.list_files(
            user, f"{ws}/{alias}", ws, version=version, stage=version == "stage", prefix=prefix,
            offset=max(0, int(offset)), limit=max(1, min(int(limit), 10000)), delimiter="/",
        )
        return _items_shape(entries)

    async def _upload_url(user, ws, alias, file_path, download_weight=0, expires_in=3600):
        return await controller.get_presigned_url(
            user, f"{ws}/{alias}", ws, file_path, method="put_object", expires_in=int(expires_in),
            download_weight=float(download_weight or 0),
        )

    async def _start_multipart(user, ws, alias, file_path, part_count, download_weight=0, expires_in=3600):
        try:
            part_count = int(part_count)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="part_count must be an integer")
        if not 1 <= part_count <= controller.MAX_PARTS:
            raise HTTPException(status_code=400, detail=f"part_count must be in 1..{controller.MAX_PARTS}")
        out = await controller.start_multipart_upload(
            user, f"{ws}/{alias}", ws, file_path, part_count=min(part_count, controller.MAX_URLS_PER_CALL),
            expires_in=int(expires_in), download_weight=float(download_weight or 0),
        )
        urls = dict(out.get("urls") or {})
        # hypha hands out every part URL at once; fetch the rest in batches of ≤ 1000
        for start in range(controller.MAX_URLS_PER_CALL + 1, part_count + 1, controller.MAX_URLS_PER_CALL):
            batch = list(range(start, min(start + controller.MAX_URLS_PER_CALL, part_count + 1)))
            urls.update(await controller.get_multipart_upload_urls(
                user, f"{ws}/{alias}", ws, file_path, out["upload_id"], batch, int(expires_in)))
        return {"upload_id": _pack_upload(file_path, out["upload_id"]),
                "parts": [{"part_number": n, "url": urls[str(n)]} for n in range(1, part_count + 1)]}

    async def _complete_multipart(user, ws, alias, upload_id, parts, file_path=None):
        if not isinstance(parts, list):
            raise HTTPException(status_code=400, detail="parts must be a list")
        norm = []
        for p in parts:
            if not isinstance(p, dict):
                raise HTTPException(status_code=400, detail="each part must be an object")
            norm.append({"part_number": p.get("part_number", p.get("PartNumber")),
                         "etag": p.get("etag", p.get("ETag"))})
        packed_path, upload_id = _unpack_upload(upload_id)
        file_path = file_path or packed_path
        if not file_path:   # a raw S3 upload id from the native API: look the path up
            file_path = await controller.find_multipart_path(user, f"{ws}/{alias}", ws, upload_id)
        await controller.complete_multipart_upload(user, f"{ws}/{alias}", ws, file_path, upload_id, norm)
        return {"success": True, "message": "File uploaded successfully"}

    def _zip_response(stream, total, name):
        return StreamingResponse(stream, media_type="application/zip", headers={
            "Content-Disposition": f"attachment; filename={name}.zip", "Content-Length": str(total)})

    # ── URL routes ──

    @router.get("/{workspace}/artifacts/-/search")
    async def search(workspace: str, keywords: Optional[str] = None, filters: Optional[str] = None,
                     offset: int = 0, limit: int = 100, order_by: Optional[str] = None,
                     mode: Optional[str] = None, pagination: bool = False, stage: Optional[str] = None,
                     user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: search a workspace's top-level artifacts (keywords, filters, order_by, pagination)."""
        _no_or_mode(mode)
        return await _list(user, workspace, keywords=keywords, filters=filters, offset=offset, limit=limit,
                           order_by=order_by, stage=stage, pagination=pagination)

    @router.get("/{workspace}/artifacts/")
    async def list_top(workspace: str, keywords: Optional[str] = None, filters: Optional[str] = None,
                       offset: int = 0, limit: int = 100, order_by: Optional[str] = None,
                       mode: Optional[str] = None, pagination: bool = False, stage: Optional[str] = None,
                       silent: bool = False, no_cache: bool = False,
                       user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: list a workspace's top-level artifacts (stage=true|false|all, pagination=true → {items,total})."""
        _no_or_mode(mode)
        return await _list(user, workspace, keywords=keywords, filters=filters, offset=offset, limit=limit,
                           order_by=order_by, stage=stage, pagination=pagination)

    @router.get("/{workspace}/artifacts/{alias}")
    async def read(workspace: str, alias: str, version: Optional[str] = None, silent: bool = False,
                   stage: bool = False, user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: read an artifact (manifest, config, versions, counters)."""
        return await controller.read(user or anonymous_user(), f"{workspace}/{alias}", workspace,
                                     version=version, stage=stage, silent=silent)

    @router.get("/{workspace}/artifacts/{alias}/children")
    async def children(workspace: str, alias: str, keywords: Optional[str] = None,
                       filters: Optional[str] = None, offset: int = 0, limit: int = 100,
                       order_by: Optional[str] = None, mode: Optional[str] = None,
                       pagination: bool = False, stage: Optional[str] = None, silent: bool = False,
                       no_cache: bool = False, user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: list a collection's children (stage, order_by with </> suffix, pagination=true → {items,total})."""
        _no_or_mode(mode)
        return await _list(user, workspace, alias, keywords=keywords, filters=filters, offset=offset,
                           limit=limit, order_by=order_by, stage=stage, pagination=pagination)

    @router.get("/{workspace}/artifacts/{alias}/files")
    @router.get("/{workspace}/artifacts/{alias}/files/{path:path}")
    async def files(request: Request, workspace: str, alias: str, path: str = "",
                    version: Optional[str] = None, stage: bool = False, silent: bool = False,
                    offset: int = 0, limit: int = 1000, use_proxy: Optional[bool] = None,
                    expires_in: int = 3600, user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: `/files/` or `/files/dir/` lists one level as [{name,type,size}]; `/files/<path>` returns the file (counts weighted downloads; use_proxy=false → 307 to presigned S3)."""
        if stage:
            if version not in (None, "stage"):
                raise HTTPException(status_code=400, detail="You cannot specify a version when using stage mode.")
            version = "stage"
        if path == "" or path.endswith("/"):
            items = await _list_files(user, workspace, alias, path, offset=offset, limit=limit, version=version)
            if not items:
                raise HTTPException(status_code=404, detail="File or directory not found")
            return items
        proxy = COMPAT_USE_PROXY if use_proxy is None else use_proxy
        if not proxy:
            url = await controller.get_presigned_url(
                user or anonymous_user(), f"{workspace}/{alias}", workspace, path,
                expires_in=expires_in, version=version, count_download=not silent)
            return RedirectResponse(url, status_code=307)
        response = await controller.get_file(user, f"{workspace}/{alias}", workspace, path, version=version,
                                             silent=silent, range_header=request.headers.get("range"))
        if harden:
            harden(response, path)
        return response

    @router.put("/{workspace}/artifacts/{alias}/files/{path:path}")
    async def upload(request: Request, workspace: str, alias: str, path: str, download_weight: float = 0,
                     user: UserInfo = Depends(get_current_user)):
        """hypha-compatible: upload a file body (≤ 200 MB; download_weight recorded for commit)."""
        if upload_slots is None:
            return await _upload(request, workspace, alias, path, download_weight, user)
        try:
            await asyncio.wait_for(upload_slots.acquire(), timeout=30)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=503, detail="Too many concurrent uploads through the API; "
                                "retry shortly or use create-multipart-upload", headers={"Retry-After": "5"})
        try:
            return await _upload(request, workspace, alias, path, download_weight, user)
        finally:
            upload_slots.release()

    async def _upload(request, workspace, alias, path, download_weight, user):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > max_upload:
            raise HTTPException(status_code=413, detail="File too large for the API; use create-multipart-upload")
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > max_upload:
                raise HTTPException(status_code=413, detail="File too large for the API; use create-multipart-upload")
            buf += chunk
        result = await controller.put_file(user, f"{workspace}/{alias}", workspace, path, bytes(buf),
                                           download_weight=download_weight or None)
        return {"success": True, **result} if isinstance(result, dict) else {"success": True}

    @router.post("/{workspace}/artifacts/{alias}/create-multipart-upload")
    async def create_multipart(workspace: str, alias: str, path: str, part_count: int,
                               download_weight: float = 0, expires_in: int = 3600,
                               user: UserInfo = Depends(get_current_user)):
        """hypha-compatible: start a multipart upload → {upload_id, parts:[{part_number,url}]} (PUT each part to its url)."""
        return await _start_multipart(user, workspace, alias, path, part_count, download_weight, expires_in)

    @router.post("/{workspace}/artifacts/{alias}/complete-multipart-upload")
    async def complete_multipart(request: Request, workspace: str, alias: str,
                                 user: UserInfo = Depends(get_current_user)):
        """hypha-compatible: finish a multipart upload. Body: upload_id, parts [{part_number, etag}]."""
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Body must be a JSON object")
        return await _complete_multipart(user, workspace, alias, body.get("upload_id"), body.get("parts"),
                                         body.get("path") or body.get("file_path"))

    @router.get("/{workspace}/artifacts/{alias}/create-zip-file")
    async def create_zip(workspace: str, alias: str, file: List[str] = Query(None), version: Optional[str] = None,
                         silent: bool = False, user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha-compatible: download files as one ZIP (`file=` repeated to select; version=)."""
        if file and len(file) > 1000:
            raise HTTPException(status_code=400, detail="At most 1000 `file` entries per zip request")
        stream, total, name = await controller.create_zip_stream(
            user, f"{workspace}/{alias}", workspace, files=file, version=version, silent=silent)
        return _zip_response(stream, total, name)

    # ── artifact-manager service methods over HTTP ──

    async def m_create(user, alias=None, workspace=None, parent_id=None, manifest=None, type="generic",
                       config=None, secrets=None, version=None, stage=False, overwrite=False, **_):
        if alias and "/" in alias:
            workspace, alias = alias.split("/", 1)
        if parent_id:
            pws, palias = await _resolve(parent_id, user)
            parent_id, workspace = f"{pws}/{palias}", pws
        workspace = workspace or user.get_workspace()
        if version == "stage":
            stage = True
        return await controller.create(user, workspace, alias=alias, parent_id=parent_id, manifest=manifest,
                                       type=type or "generic", config=config, secrets=secrets,
                                       version=None if version == "stage" else version,
                                       stage=_bool(stage), overwrite=_bool(overwrite))

    async def m_edit(user, artifact_id, manifest=None, type=None, config=None, secrets=None, version=None,
                     stage=False, **_):
        ws, alias = await _resolve(artifact_id, user)
        if version == "stage":
            version, stage = None, True
        return await controller.edit(user, f"{ws}/{alias}", ws, manifest=manifest, config=config,
                                     secrets=secrets, type=type, stage=_bool(stage), version=version)

    async def m_commit(user, artifact_id, version=None, comment=None, **_):
        ws, alias = await _resolve(artifact_id, user)
        return await controller.commit(user, f"{ws}/{alias}", ws, version=version, comment=comment)

    async def m_read(user, artifact_id, version=None, stage=False, silent=False, **_):
        ws, alias = await _resolve(artifact_id, user)
        if version == "stage":
            version, stage = None, True
        return await controller.read(user or anonymous_user(), f"{ws}/{alias}", ws, version=version,
                                     stage=_bool(stage), silent=_bool(silent))

    async def m_list(user, artifact_id=None, parent_id=None, keywords=None, filters=None, mode="AND",
                     offset=0, limit=100, order_by=None, stage=False, pagination=False, workspace=None, **_):
        if mode and str(mode).upper() != "AND":
            raise HTTPException(status_code=400, detail="Only mode=AND is supported")
        parent = artifact_id or parent_id
        if parent:
            ws, alias = await _resolve(parent, user)
            return await _list(user, ws, alias, keywords=keywords, filters=filters, offset=offset,
                               limit=limit, order_by=order_by, stage=stage, pagination=pagination)
        ws = workspace or (user.get_workspace() if user and not user.is_anonymous else None)
        if not ws:
            raise HTTPException(status_code=400, detail="workspace is required")
        return await _list(user, ws, keywords=keywords, filters=filters, offset=offset, limit=limit,
                           order_by=order_by, stage=stage, pagination=pagination)

    async def m_list_files(user, artifact_id, dir_path=None, offset=0, limit=1000, version=None, stage=False, **_):
        ws, alias = await _resolve(artifact_id, user)
        return await _list_files(user, ws, alias, dir_path or "", offset=offset, limit=limit,
                                 version=version, stage=stage)

    async def m_get_file(user, artifact_id, file_path, version=None, stage=False, silent=False,
                         expires_in=3600, **_):
        ws, alias = await _resolve(artifact_id, user)
        if _bool(stage):
            version = "stage"
        return await controller.get_presigned_url(user or anonymous_user(), f"{ws}/{alias}", ws, file_path,
                                                  expires_in=int(expires_in), version=version,
                                                  count_download=not _bool(silent))

    async def m_put_file(user, artifact_id, file_path, download_weight=0, expires_in=3600, **_):
        ws, alias = await _resolve(artifact_id, user)
        if isinstance(file_path, list):
            weights = download_weight if isinstance(download_weight, list) else [download_weight] * len(file_path)
            if len(weights) != len(file_path) or len(file_path) > 1000:
                raise HTTPException(status_code=400, detail="download_weight must match file_path (≤ 1000 files)")
            return {p: await _upload_url(user, ws, alias, p, w, expires_in) for p, w in zip(file_path, weights)}
        return await _upload_url(user, ws, alias, file_path, download_weight, expires_in)

    async def m_put_file_start_multipart(user, artifact_id, file_path, part_count, download_weight=0,
                                         expires_in=3600, **_):
        ws, alias = await _resolve(artifact_id, user)
        return await _start_multipart(user, ws, alias, file_path, part_count, download_weight, expires_in)

    async def m_put_file_complete_multipart(user, artifact_id, upload_id, parts, file_path=None, **_):
        ws, alias = await _resolve(artifact_id, user)
        return await _complete_multipart(user, ws, alias, upload_id, parts, file_path)

    async def m_remove_file(user, artifact_id, file_path, **_):
        ws, alias = await _resolve(artifact_id, user)
        await controller.remove_file(user, f"{ws}/{alias}", ws, file_path)
        return None

    async def m_discard(user, artifact_id, **_):
        ws, alias = await _resolve(artifact_id, user)
        return await controller.discard_changes(user, f"{ws}/{alias}", ws)

    async def m_delete(user, artifact_id, delete_files=False, recursive=False, version=None, **_):
        ws, alias = await _resolve(artifact_id, user)
        if version not in (None, ""):
            raise HTTPException(status_code=400, detail="Deleting a single version is not supported; "
                                "delete the artifact or edit+commit a new version")
        if not _bool(recursive):
            page = await controller.list_children(user, f"{ws}/{alias}", ws, limit=1, stage="all")
            if page:
                raise HTTPException(status_code=400, detail="Artifact has children; pass recursive=true")
        await controller.delete(user, f"{ws}/{alias}", ws)
        return None

    async def m_duplicate(user, source_artifact_id=None, artifact_id=None, target_alias=None,
                          target_workspace=None, target_parent_id=None, overwrite=False, stage=False, **_):
        ws, alias = await _resolve(source_artifact_id or artifact_id, user)
        return await controller.duplicate(user, f"{ws}/{alias}", ws, target_alias=target_alias,
                                          target_workspace=target_workspace, target_parent_id=target_parent_id,
                                          overwrite=_bool(overwrite), stage=_bool(stage))

    async def m_reset_stats(user, artifact_id, **_):
        ws, alias = await _resolve(artifact_id, user)
        await controller.reset_stats(user, f"{ws}/{alias}", ws)
        return None

    async def m_set_secret(user, artifact_id, secret_name=None, secret_value=None, secrets=None, **_):
        ws, alias = await _resolve(artifact_id, user)
        if secrets is None:
            if not secret_name:
                raise HTTPException(status_code=400, detail="secret_name is required")
            secrets = {secret_name: secret_value}
        await controller.set_secret(user, f"{ws}/{alias}", ws, secrets)
        return None

    async def m_get_secret(user, artifact_id, secret_name=None, **_):
        ws, alias = await _resolve(artifact_id, user)
        got = await controller.get_secret(user, f"{ws}/{alias}", ws, [secret_name] if secret_name else None)
        return got.get(secret_name) if secret_name else got

    METHODS: Dict[str, tuple] = {   # name → (impl, needs a signed-in caller)
        "create": (m_create, True), "edit": (m_edit, True), "commit": (m_commit, True),
        "read": (m_read, False), "list": (m_list, False), "list_children": (m_list, False),
        "list_files": (m_list_files, False), "get_file": (m_get_file, False),
        "put_file": (m_put_file, True), "put_file_start_multipart": (m_put_file_start_multipart, True),
        "put_file_complete_multipart": (m_put_file_complete_multipart, True),
        "remove_file": (m_remove_file, True), "discard": (m_discard, True), "delete": (m_delete, True),
        "duplicate": (m_duplicate, True), "reset_stats": (m_reset_stats, True),
        "set_secret": (m_set_secret, True), "get_secret": (m_get_secret, True),
    }

    @router.api_route("/{workspace}/services/{service_id}/{method}", methods=["GET", "POST"])
    async def service_call(request: Request, workspace: str, service_id: str, method: str,
                           user: Optional[UserInfo] = Depends(get_optional_user)):
        """hypha artifact-manager methods over HTTP: create, edit, commit, read, list, list_files, get_file, put_file, put_file_start_multipart, put_file_complete_multipart, remove_file, discard, delete, duplicate, reset_stats, set_secret, get_secret. Arguments = query params (GET) or a JSON object (POST); service_id `artifact-manager`."""
        if service_id not in SERVICE_IDS:
            raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
        entry = METHODS.get(method)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Method '{method}' is not available over HTTP here")
        impl, needs_user = entry
        if needs_user and (user is None or user.is_anonymous):
            raise HTTPException(status_code=401, detail="Sign in required")
        if request.method == "POST":
            try:
                kwargs = await request.json() if (await request.body()) else {}
            except ValueError:
                raise HTTPException(status_code=400, detail="Body must be JSON")
        else:
            kwargs = {}
            for k, v in request.query_params.multi_items():
                if k in kwargs:
                    kwargs[k] = (kwargs[k] if isinstance(kwargs[k], list) else [kwargs[k]]) + [v]
                    continue
                try:   # hypha's gateway JSON-decodes query values ({"a":1}, true, 3, …)
                    kwargs[k] = json.loads(v)
                except ValueError:
                    kwargs[k] = v
        if not isinstance(kwargs, dict):
            raise HTTPException(status_code=400, detail="Arguments must be a JSON object")
        kwargs.pop("context", None)   # never trust a caller-supplied hypha context
        kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
        try:
            result = await impl(user, **kwargs)
        except TypeError as e:
            raise HTTPException(status_code=400, detail=f"Bad arguments for {method}: {e}")
        except FileExistsError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return JSONResponse(result)

    return router
