"""FastAPI HTTP routes for artifact management."""

import asyncio
import os
import json
import logging
import mimetypes
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Body
from fastapi.responses import JSONResponse, StreamingResponse, Response
from typing import List as ListType

from hypha_artifacts.artifact import ArtifactController
from hypha_artifacts.pgvector import PgVectorSearchEngine
from hypha_artifacts.auth import get_current_user, get_optional_user, generate_token, create_scope, ADMIN_TOKEN, VIEW_COOKIE, decode_token
from hypha_artifacts.models import UserInfo, UserPermission, anonymous_user

logger = logging.getLogger("hypha_artifacts.routes")


# Types a browser may render inline from the API origin. Anything else (html, svg, xml,
# xhtml, js, unknown...) is forced to download, so user content can never execute script
# on artifact.aicell.io. Rendering sites goes through /view on per-artifact subdomains.
_INLINE_SAFE_PREFIXES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif",
                         "image/bmp", "video/", "audio/", "text/plain", "text/csv",
                         "application/json", "application/pdf")


def _harden_download(response, file_path: str) -> None:
    from urllib.parse import quote
    ctype = (response.headers.get("content-type") or mimetypes.guess_type(file_path)[0] or "").lower()
    response.headers["X-Content-Type-Options"] = "nosniff"
    if not ctype.startswith("application/pdf"):  # Chrome's PDF viewer refuses sandboxed docs
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"
    if not ctype.startswith(_INLINE_SAFE_PREFIXES):
        filename = file_path.rsplit("/", 1)[-1] or "download"
        response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
        if ctype.startswith(("text/html", "application/xhtml", "image/svg", "text/xml", "application/xml", "text/javascript", "application/javascript")):
            response.headers["Content-Type"] = "application/octet-stream"



MAX_FILTER_CHARS = 8192
MAX_KEYWORDS = 20


def _parse_keywords(keywords):
    if not keywords:
        return None
    kws = [k.strip() for k in (keywords if isinstance(keywords, list) else str(keywords).split(",")) if str(k).strip()]
    if len(kws) > MAX_KEYWORDS or any(len(str(k)) > 200 for k in kws):
        raise HTTPException(status_code=400, detail=f"At most {MAX_KEYWORDS} keywords of up to 200 characters")
    return kws or None


def _parse_filters(filters):
    if not filters:
        return None
    if isinstance(filters, str):
        if len(filters) > MAX_FILTER_CHARS:
            raise HTTPException(status_code=400, detail="filters too large")
        try:
            filters = json.loads(filters)
        except ValueError:
            raise HTTPException(status_code=400, detail="filters must be a JSON object")
    if not isinstance(filters, dict):
        raise HTTPException(status_code=400, detail="filters must be a JSON object")
    return filters


import re as _re
_SUBDOMAIN_LABEL = _re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

MAX_DELEGATED_TOKEN_TTL = int(os.environ.get("MAX_DELEGATED_TOKEN_TTL", "86400"))


async def _require_admin(user_info: UserInfo = Depends(get_current_user)):
    """Vector collections have no per-collection ACL yet (they are not artifacts), so only
    operators may use them. They are disabled entirely when sharing a hypha DB."""
    if "admin" not in (user_info.roles or []):
        raise HTTPException(status_code=403, detail="Vector endpoints are operator-only")


UPLOAD_QUEUE_TIMEOUT = 30.0


def create_router(controller: ArtifactController, vector_engine: PgVectorSearchEngine = None, *, config: dict = None) -> APIRouter:
    router = APIRouter()
    upload_slots = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_UPLOADS", "4")))
    router.upload_slots = upload_slots  # shared with the hypha-compatible router

    # ── Auth endpoints ────────────────────────────────────────────────────

    @router.post("/auth/token")
    async def create_token(
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Generate a scoped token. Admin can create tokens for any workspace/user.

        Body params:
          - workspace: target workspace
          - user_id: target user (admin only)
          - permission: shorthand permission level ('r', 'rw', 'a')
          - permissions: dict of workspace → permission
          - expires_in: seconds (default 3600)
          - extra_scopes: list of extra scope strings (e.g. ["rooms:lab", "agents:atlas"])
        """
        body = await request.json()
        workspace = body.get("workspace")
        user_id = body.get("user_id", user_info.id)
        expires_in = body.get("expires_in", 3600)
        permissions = body.get("permissions", {})
        extra_scopes = body.get("extra_scopes", [])

        if "admin" not in user_info.roles and user_info.delegated:
            # A delegated token must not mint more tokens: it would let a short-lived or
            # scoped key renew/re-scope itself forever (outliving revocation on the mesh).
            raise HTTPException(status_code=403, detail="Delegated tokens cannot create tokens")

        if "admin" not in user_info.roles:
            # Non-admin can only create tokens for their own workspace
            user_id = user_info.id
            workspace = workspace or user_info.get_workspace()
            if not user_info.check_permission(workspace, UserPermission.read):
                raise HTTPException(status_code=403, detail="No permission for this workspace")
            # Non-admin cannot set extra_scopes — only admin (remix server) can
            # Non-admin cannot choose scopes, and must not ESCAPE its own: inherit them.
            extra_scopes = list(user_info.scope.extra_scopes or []) if user_info.scope else []

        is_admin = "admin" in user_info.roles

        def _parse_perm(p: str) -> UserPermission:
            return {"a": UserPermission.admin, "r": UserPermission.read}.get(p, UserPermission.read_write)

        ws_perms = {}
        if workspace:
            ws_perms[workspace] = _parse_perm(body.get("permission", "rw"))
        for ws, perm in permissions.items():
            ws_perms[ws] = UserPermission(perm)

        if not is_admin:
            # Delegated tokens are verified locally, so they outlive a revocation on the
            # identity provider — keep them short.
            expires_in = max(1, min(int(expires_in), MAX_DELEGATED_TOKEN_TTL))
            # never outlive the credential that minted it
            if user_info.expires_at:
                import time as _time
                remaining = int(float(user_info.expires_at) - _time.time())
                if remaining <= 0:
                    raise HTTPException(status_code=401, detail="Token expired")
                expires_in = min(expires_in, remaining)
            # A non-admin may only delegate rights it already holds — never more, never "*".
            rank = {UserPermission.read: 1, UserPermission.read_write: 2, UserPermission.admin: 3}
            for ws, requested in list(ws_perms.items()):
                held = user_info.get_permission(ws) if ws != "*" else None
                if held is None:
                    raise HTTPException(status_code=403, detail=f"No permission for workspace '{ws}'")
                if rank[requested] > rank[held]:
                    if ws == workspace and "permission" not in body:
                        ws_perms[ws] = held  # default request: cap silently to what is held
                    else:
                        raise HTTPException(
                            status_code=403,
                            detail=f"Cannot grant '{requested.value}' on '{ws}' (you hold '{held.value}')",
                        )

        scope = create_scope(
            workspaces=ws_perms,
            current_workspace=workspace,
            extra_scopes=extra_scopes or None,
        )
        target_user = UserInfo(
            id=user_id,
            is_anonymous=False,
            # Only the admin minting for ITSELF stays admin; a token the operator mints for
            # another user carries that user's workspace grants, not the operator's role.
            roles=["admin"] if is_admin and user_id == user_info.id else [],
            scope=scope,
            parent=user_info.id if user_id != user_info.id else None,
            # Delegated tokens keep the caller's org/alias principals (non-admin only: an
            # admin minting for another user must not leak its own identity).
            orgs=[] if is_admin else list(user_info.orgs),
            aliases=[] if is_admin else list(user_info.aliases),
        )
        exact = "admin" not in target_user.roles
        key_id = None
        if exact:
            # every delegated key is registered so it can be listed and revoked individually
            from hypha_artifacts.keys import get_key_registry
            import uuid as _uuid
            import time as _time
            reg = get_key_registry()
            if reg is not None:
                key_id = _uuid.uuid4().hex
                await reg.register(
                    target_user.id, key_id,
                    name=str(body.get("name") or "agent key"),
                    workspaces={w: p.value for w, p in ws_perms.items()},
                    expires_at=_time.time() + int(expires_in),
                    scopes=list(extra_scopes or []),
                )
        token = generate_token(target_user, expires_in=expires_in, exact=exact, jti=key_id)
        return {"token": token, "key_id": key_id, "workspace": workspace, "user_id": user_id,
                "expires_in": expires_in}

    def _key_owner(user_info: UserInfo) -> str:
        if user_info.delegated:
            raise HTTPException(status_code=403, detail="Agent keys cannot manage keys")
        return user_info.id

    def _registry():
        from hypha_artifacts.keys import get_key_registry
        reg = get_key_registry()
        if reg is None:
            raise HTTPException(status_code=404, detail="Key registry not enabled")
        return reg

    @router.get("/auth/keys")
    async def list_keys(user_info: UserInfo = Depends(get_current_user)):
        """List your active agent keys (id, name, workspaces, created/expiry; never the secret)."""
        return await _registry().list(_key_owner(user_info))

    @router.delete("/auth/keys/{key_id}")
    async def revoke_key(key_id: str, user_info: UserInfo = Depends(get_current_user)):
        """Revoke one of your agent keys (effective on every server within ~30 s)."""
        if not await _registry().revoke(_key_owner(user_info), key_id):
            raise HTTPException(status_code=404, detail="No such key")
        return {"revoked": key_id}

    @router.post("/auth/keys/revoke-all")
    async def revoke_all_keys(user_info: UserInfo = Depends(get_current_user)):
        """Revoke ALL of your agent keys."""
        return {"revoked": await _registry().revoke_all(_key_owner(user_info))}

    @router.get("/auth/whoami")
    async def whoami(user_info: UserInfo = Depends(get_current_user)):
        """Show the identity and workspace rights your token resolves to."""
        ws = (user_info.scope.workspaces if user_info.scope else {}) or {}
        return {
            "user_id": user_info.id,
            "orgs": list(user_info.orgs or []),
            "personal_workspace": user_info.get_workspace(),
            "workspaces": {w: p.value for w, p in ws.items()},
            "roles": list(user_info.roles or []),
            "expires_at": user_info.expires_at,
        }

    # ── Workspace artifacts ───────────────────────────────────────────────

    @router.get("/artifacts/{workspace}")
    async def list_artifacts(
        workspace: str,
        parent_id: Optional[str] = None,
        keywords: Optional[str] = None,
        filters: Optional[str] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: Optional[str] = None,
        stage: Optional[str] = None,
        scope: Optional[str] = None,
        pagination: bool = False,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """List artifacts in a workspace. stage: false (default, committed) / true / all;
        order_by: field with optional < (asc) or > (desc); pagination=true → {items,total,…}."""
        kw_list = _parse_keywords(keywords)
        filters_dict = _parse_filters(filters)
        return await controller.list(
            user_info, workspace,
            parent_id=parent_id, keywords=kw_list, filters=filters_dict,
            offset=offset, limit=limit, order_by=order_by, stage=stage,
            scope=scope, pagination=pagination,
        )


    @router.post("/artifacts/{workspace}")
    async def create_artifact(
        workspace: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Create a new artifact."""
        body = await request.json()
        try:
            return await controller.create(
                user_info, workspace,
                alias=body.get("alias"),
                parent_id=body.get("parent_id"),
                manifest=body.get("manifest"),
                type=body.get("type", "generic"),
                config=body.get("config"),
                secrets=body.get("secrets"),
                version=body.get("version"),
                stage=body.get("stage", False),
                overwrite=body.get("overwrite", False),
            )
        except FileExistsError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.get("/artifacts/{workspace}/{alias}")
    async def read_artifact(
        workspace: str,
        alias: str,
        version: Optional[str] = None,
        stage: bool = False,
        silent: bool = False,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Read an artifact's metadata."""
        # Anonymous callers read only what grants "*" (permission-checked in the controller),
        # consistent with list/search/files and with hypha.
        user_info = user_info or anonymous_user()
        try:
            return await controller.read(
                user_info, f"{workspace}/{alias}", workspace,
                version=version, stage=stage, silent=silent,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.put("/artifacts/{workspace}/{alias}")
    async def edit_artifact(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Edit an artifact."""
        body = await request.json()
        try:
            return await controller.edit(
                user_info, f"{workspace}/{alias}", workspace,
                manifest=body.get("manifest"),
                config=body.get("config"),
                secrets=body.get("secrets"),
                type=body.get("type"),
                stage=body.get("stage", False),
                version=body.get("version"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/commit")
    async def commit_artifact(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Commit staged changes."""
        body = await request.json() if await request.body() else {}
        try:
            return await controller.commit(
                user_info, f"{workspace}/{alias}", workspace,
                version=body.get("version"),
                comment=body.get("comment"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.delete("/artifacts/{workspace}/{alias}")
    async def delete_artifact(
        workspace: str,
        alias: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Delete an artifact."""
        try:
            await controller.delete(user_info, f"{workspace}/{alias}", workspace)
            return {"status": "ok"}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/duplicate")
    async def duplicate_artifact(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Duplicate an artifact with all files and metadata."""
        body = await request.json() if await request.body() else {}
        try:
            return await controller.duplicate(
                user_info, f"{workspace}/{alias}", workspace,
                target_alias=body.get("target_alias"),
                target_workspace=body.get("target_workspace"),
                target_parent_id=body.get("target_parent_id"),
                overwrite=body.get("overwrite", False),
                stage=body.get("stage", False),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except (ValueError, FileExistsError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.put("/artifacts/{workspace}/{alias}/parent")
    async def set_parent(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Set or clear the parent of an artifact."""
        body = await request.json()
        try:
            return await controller.set_parent(
                user_info, f"{workspace}/{alias}", workspace,
                new_parent_id=body.get("parent_id"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/reset-stats")
    async def reset_stats(
        workspace: str,
        alias: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Reset download/view counters (owner/admin only)."""
        await controller.reset_stats(user_info, f"{workspace}/{alias}", workspace)
        return {"status": "ok"}

    @router.post("/artifacts/{workspace}/{alias}/discard")
    async def discard_changes(
        workspace: str,
        alias: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Discard staged changes."""
        try:
            return await controller.discard_changes(
                user_info, f"{workspace}/{alias}", workspace,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.get("/artifacts/{workspace}/{alias}/secrets")
    async def get_secrets(
        workspace: str,
        alias: str,
        keys: Optional[str] = None,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get artifact secrets (admin/owner only)."""
        key_list = keys.split(",") if keys else None
        try:
            return await controller.get_secret(
                user_info, f"{workspace}/{alias}", workspace, keys=key_list,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.put("/artifacts/{workspace}/{alias}/secrets")
    async def set_secrets(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Set artifact secrets."""
        body = await request.json()
        try:
            return await controller.set_secret(
                user_info, f"{workspace}/{alias}", workspace, body,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── File endpoints ────────────────────────────────────────────────────

    _MAX_UPLOAD_SIZE = 200 * 1024 * 1024  # 200 MB per file

    @router.put("/files/{workspace}/{alias}/{file_path:path}")
    async def upload_file(
        workspace: str,
        alias: str,
        file_path: str,
        request: Request,
        stage: bool = False,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Upload a file to an artifact (max 200 MB; use multipart for larger files)."""
        # Proxied uploads buffer the body in RAM: at most N run at once per process (a burst
        # QUEUES briefly; only a sustained overload gets 503) so it can never OOM the pod.
        try:
            await asyncio.wait_for(upload_slots.acquire(), timeout=UPLOAD_QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=503, detail="Too many concurrent uploads through the API; "
                                "retry shortly or use presigned/multipart upload", headers={"Retry-After": "5"})
        try:
            return await _upload_file_inner(workspace, alias, file_path, request, stage, user_info)
        finally:
            upload_slots.release()

    async def _upload_file_inner(workspace, alias, file_path, request, stage, user_info):
        cl = request.headers.get("content-length")
        if cl and int(cl) > _MAX_UPLOAD_SIZE:
            raise HTTPException(status_code=413, detail="File too large (max 200 MB)")
        content_type = request.headers.get("content-type", "")
        if "multipart/form-data" in content_type:
            # Client sent multipart form — parse it and extract the file
            form = await request.form()
            upload = form.get("file")
            if upload is None:
                # Try first field if "file" key not found
                for v in form.values():
                    if hasattr(v, "read"):
                        upload = v
                        break
            if upload is not None and hasattr(upload, "read"):
                data = await upload.read()
            else:
                raise HTTPException(status_code=400, detail="multipart/form-data request must include a file field")
        else:
            # Stream with a running cap: a chunked body without Content-Length must not be
            # buffered past the limit.
            # one growing buffer (a chunk list + join needed 2x the body in RAM)
            buf = bytearray()
            async for chunk in request.stream():
                if len(buf) + len(chunk) > _MAX_UPLOAD_SIZE:
                    raise HTTPException(status_code=413, detail="File too large (max 200 MB); use multipart upload")
                buf += chunk
            data = buf
        if len(data) > _MAX_UPLOAD_SIZE:
            raise HTTPException(status_code=413, detail="File too large (max 200 MB)")
        try:
            return await controller.put_file(
                user_info, f"{workspace}/{alias}", workspace,
                file_path, data, stage=stage,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.get("/files/{workspace}/{alias}/{file_path:path}")
    async def download_file(
        workspace: str,
        alias: str,
        file_path: str,
        version: Optional[str] = None,
        silent: bool = False,
        request: Request = None,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Download a file from an artifact.

        HTML files are served with Content-Disposition: attachment to prevent
        rendering in the browser. Use the /view/ endpoint to render HTML
        (with bridge script injection and content isolation).
        """
        try:
            response = await controller.get_file(
                user_info, f"{workspace}/{alias}", workspace,
                file_path, version=version, silent=silent,
                range_header=request.headers.get("range") if request else None,
            )
            _harden_download(response, file_path)
            return response
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.delete("/files/{workspace}/{alias}/{file_path:path}")
    async def delete_file(
        workspace: str,
        alias: str,
        file_path: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Delete a file from an artifact."""
        try:
            await controller.remove_file(
                user_info, f"{workspace}/{alias}", workspace, file_path,
            )
            return {"status": "ok"}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.get("/files/{workspace}/{alias}")
    async def list_artifact_files(
        workspace: str,
        alias: str,
        version: Optional[str] = None,
        stage: bool = False,
        prefix: str = "",
        include_pending: bool = False,
        offset: int = 0,
        limit: int = 1000,
        delimiter: Optional[str] = None,
        cursor: Optional[str] = None,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """List files in an artifact (recursive; `delimiter=/` lists one directory level).

        Paging: pass `cursor=` (empty for the first page) to page by cursor instead of offset;
        the response header `X-Next-Cursor` carries the next page's cursor (absent on the last
        page). Cursor pages cost one storage request each, at any depth."""
        if delimiter not in (None, "", "/"):
            raise HTTPException(status_code=400, detail="delimiter must be '/'")
        offset, limit = max(0, offset), max(1, min(limit, 10000))
        try:
            if cursor is not None:
                entries, nxt = await controller.list_files(
                    user_info, f"{workspace}/{alias}", workspace,
                    version=version, stage=stage, prefix=prefix, limit=min(limit, 1000),
                    delimiter=delimiter or None, cursor=cursor,
                )
                return JSONResponse(entries, headers={"X-Next-Cursor": nxt} if nxt else {})
            return await controller.list_files(
                user_info, f"{workspace}/{alias}", workspace,
                version=version, stage=stage, prefix=prefix,
                include_pending=include_pending, offset=offset, limit=limit,
                delimiter=delimiter or None,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    # ── Static site view ─────────────────────────────────────────────────

    @router.get("/view/{workspace}/{alias}")
    @router.get("/view/{workspace}/{alias}/{file_path:path}")
    async def serve_view(
        request: Request,
        workspace: str,
        alias: str,
        file_path: Optional[str] = None,
        version: Optional[str] = None,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Serve files as a static website. Requires view_config to be enabled.

        Defaults to index.html. Serves files with correct MIME types.

        view_config supports:
          - root_directory: serve files from a subdirectory
          - inject_script: URL of a script to inject into HTML responses
          - content_base_url: expected origin for Host verification
            (enables per-artifact subdomain isolation)
        """
        # User HTML must never run on the API origin (it would share the origin of any web
        # client of the API). With a content domain configured, bounce to the artifact's own
        # subdomain {workspace}--{alias}<suffix>, which is its own browser origin.
        content_suffix = os.environ.get("CONTENT_DOMAIN_SUFFIX", "")
        if content_suffix and not getattr(request.state, "_subdomain_rewrite", False):
            from fastapi.responses import RedirectResponse
            label = f"{workspace}--{alias}"
            if "--" in workspace or "--" in alias or not _SUBDOMAIN_LABEL.match(label):
                # long or non-DNS names (e.g. ws-user-u-<32hex> workspaces): use the id host
                try:
                    _, _, internal_id = await controller.get_site_ref(f"{workspace}/{alias}", workspace)
                except KeyError:
                    raise HTTPException(status_code=404, detail="Artifact not found")
                label = "a-" + internal_id.replace("-", "")
                if not _SUBDOMAIN_LABEL.match(label):
                    raise HTTPException(status_code=404, detail="This artifact cannot be served as a site")
            target = f"https://{label}{content_suffix}/{file_path or ''}"
            if request.url.query:
                target += f"?{request.url.query}"
            return RedirectResponse(target, status_code=307)
        is_subdomain = getattr(request.state, "_subdomain_rewrite", False)
        if workspace == "_id":
            if not is_subdomain:
                raise HTTPException(status_code=404, detail="Not found")
            try:
                workspace, alias, _ = await controller.get_site_ref(alias, "_id")
            except KeyError:
                raise HTTPException(status_code=404, detail="Artifact not found")
        artifact_id = f"{workspace}/{alias}"
        if is_subdomain:
            if request.query_params.get("token"):
                # Never leave a bearer token in the page URL: the site's own JS could read
                # it. Exchange it for an HttpOnly cookie bound to THIS artifact, then strip it.
                if user_info is None:
                    raise HTTPException(status_code=401, detail="Invalid token")
                try:
                    await controller.check_access(user_info, artifact_id, workspace, "get_file")
                except KeyError as e:
                    raise HTTPException(status_code=404, detail=str(e))
                except PermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))
                from urllib.parse import urlencode
                from fastapi.responses import RedirectResponse
                rest = [(k, v) for k, v in request.query_params.multi_items() if k != "token"]
                target = f"/{file_path or ''}" + (f"?{urlencode(rest)}" if rest else "")
                resp = RedirectResponse(target, status_code=303)
                resp.set_cookie(
                    f"__Host-{VIEW_COOKIE}",  # not settable by sibling subdomains (cookie tossing)
                    generate_token(user_info, expires_in=3600, view=artifact_id, exact=True),
                    max_age=3600, httponly=True, secure=True, samesite="lax", path="/",
                )
                return resp
            view_cookie = request.cookies.get(f"__Host-{VIEW_COOKIE}")
            if user_info is None and view_cookie:
                try:
                    user_info = decode_token(view_cookie, view_artifact=artifact_id)
                except HTTPException:
                    user_info = None
        try:
            # Check view_config via a lightweight config read (no auth required)
            view_config = await controller.get_view_config(artifact_id, workspace)
            if view_config is None or view_config == "disabled":
                raise HTTPException(
                    status_code=404,
                    detail="View not enabled for this artifact. "
                    "Enable with: POST /artifacts/{workspace}/{alias}/enable-view",
                )

            # Default to index.html
            if not file_path or file_path == "/":
                file_path = "index.html"
            if file_path.startswith("/"):
                file_path = file_path[1:]

            # Resolve view_config options
            root_dir = "/"
            inject_head = None
            if isinstance(view_config, dict):
                root_dir = view_config.get("root_directory", "/")

                # Per-artifact script injection (e.g., cross-origin bridge script)
                # Supports two modes:
                #   - inject_code: raw JS inlined directly (most reliable, no network dependency)
                #   - inject_script: external URL loaded via <script src="...">
                inject_code = view_config.get("inject_code")
                inject_script = view_config.get("inject_script")
                if file_path.endswith(".html"):
                    if inject_code and isinstance(inject_code, str):
                        # Inline the code directly — no external request, no timing issues
                        inject_head = f'<script data-remix-bridge>{inject_code}</script>'
                    elif inject_script:
                        # Validate inject_script is a proper HTTPS URL to prevent XSS
                        from urllib.parse import urlparse
                        parsed = urlparse(inject_script)
                        if parsed.scheme in ("https", "http") and parsed.netloc and '"' not in inject_script and "'" not in inject_script and "<" not in inject_script:
                            from html import escape
                            inject_head = f'<script src="{escape(inject_script)}"></script>'

                # Host verification: if content_base_url is set, verify the
                # request Host matches. This enforces per-artifact origin isolation
                # when serving from unique subdomains.
                # Skip for subdomain-rewritten requests — the subdomain itself provides
                # origin isolation (each artifact gets its own browser origin).
                content_base_url = view_config.get("content_base_url")
                if content_base_url and not is_subdomain:
                    # Extract expected host from URL (e.g., "https://x.artifacts.amun.ai" → "x.artifacts.amun.ai")
                    expected_host = content_base_url.split("://", 1)[-1].rstrip("/")
                    actual_host = request.headers.get("host", "").split(":")[0]
                    if actual_host and expected_host and actual_host != expected_host:
                        raise HTTPException(
                            status_code=403,
                            detail=f"Host mismatch: expected {expected_host}",
                        )

            # Build actual file path
            if root_dir != "/":
                actual_path = f"{root_dir.strip('/')}/{file_path}"
            else:
                actual_path = file_path

            # Serve via controller.get_file — permission-checked exactly like hypha's /view
            # (view_config is rendering config, NOT a publish switch: a public site is an
            # artifact that grants "*" read; private sites need ?token=).
            return await controller.get_file(
                user_info, artifact_id, workspace,
                actual_path, version=version, silent=False,
                inject_head=inject_head,
            )
        except HTTPException:
            raise
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/enable-view")
    async def enable_view(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Quick API to enable static site hosting for an artifact.

        Optional body: {"root_directory": "/dist", "headers": {"Cache-Control": "max-age=3600"}}
        No body needed for simple enable — just POST to this endpoint.
        """
        try:
            body = {}
            try:
                body = await request.json()
            except Exception:
                pass  # Empty body is fine

            view_config = {
                "enabled": True,
            }
            if "root_directory" in body:
                view_config["root_directory"] = body["root_directory"]
            if "headers" in body:
                view_config["headers"] = body["headers"]
            if "inject_code" in body:
                view_config["inject_code"] = body["inject_code"]
            if "inject_script" in body:
                view_config["inject_script"] = body["inject_script"]
            if "content_base_url" in body:
                view_config["content_base_url"] = body["content_base_url"]

            # Edit artifact config to add view_config
            await controller.edit(
                user_info, f"{workspace}/{alias}", workspace,
                config={"view_config": view_config},
            )

            base_url = str(request.base_url).rstrip("/")
            view_url = f"{base_url}/view/{workspace}/{alias}/"

            return {
                "status": "enabled",
                "view_url": view_url,
                "view_config": view_config,
            }
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/disable-view")
    async def disable_view(
        workspace: str,
        alias: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Disable static site hosting for an artifact."""
        try:
            await controller.edit(
                user_info, f"{workspace}/{alias}", workspace,
                config={"view_config": "disabled"},
            )
            return {"status": "disabled"}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── Children endpoint ──────────────────────────────────────────────────

    @router.get("/artifacts/{workspace}/{alias}/children")
    async def list_children(
        workspace: str,
        alias: str,
        keywords: Optional[str] = None,
        filters: Optional[str] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: Optional[str] = None,
        stage: Optional[str] = None,
        pagination: bool = False,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """List child artifacts of a collection (same stage/order_by/pagination as listing)."""
        kw_list = _parse_keywords(keywords)
        filters_dict = _parse_filters(filters)
        try:
            return await controller.list_children(
                user_info, f"{workspace}/{alias}", workspace,
                keywords=kw_list, filters=filters_dict,
                offset=offset, limit=limit, order_by=order_by, stage=stage, pagination=pagination,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── ZIP download endpoint ─────────────────────────────────────────────

    @router.get("/artifacts/{workspace}/{alias}/zip")
    async def create_zip_file(
        workspace: str,
        alias: str,
        file: ListType[str] = Query(None),
        version: Optional[str] = None,
        silent: bool = False,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Download artifact files as a ZIP archive."""
        if file and len(file) > 1000:
            raise HTTPException(status_code=400, detail="At most 1000 `file` entries per zip request")
        try:
            stream, total_size, artifact_alias = await controller.create_zip_stream(
                user_info, f"{workspace}/{alias}", workspace,
                files=file, version=version, silent=silent,
            )
            return StreamingResponse(
                stream,
                media_type="application/zip",
                headers={
                    "Content-Disposition": f"attachment; filename={artifact_alias}.zip",
                    "Content-Length": str(total_size),
                },
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── Presigned URL endpoints ───────────────────────────────────────────

    @router.post("/artifacts/{workspace}/{alias}/presigned-url")
    async def get_presigned_url(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get a presigned URL for direct S3 access."""
        body = await request.json()
        try:
            url = await controller.get_presigned_url(
                user_info, f"{workspace}/{alias}", workspace,
                body["file_path"],
                method=body.get("method", "get_object"),
                expires_in=body.get("expires_in", 3600),
                version=body.get("version"),
            )
            return {"url": url}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── Multipart upload endpoints ────────────────────────────────────────

    def _need(body: dict, *keys):
        missing = [k for k in keys if body.get(k) in (None, "")]
        if missing:
            raise HTTPException(status_code=400, detail=f"Missing field(s): {', '.join(missing)}")
        return [body[k] for k in keys]

    @router.post("/artifacts/{workspace}/{alias}/multipart/start")
    async def start_multipart(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Start a multipart upload (for files > 200 MB; up to 10000 parts of ≤ 5 GiB).

        Body: file_path; optional size (bytes) → a recommended part_size/part_count; optional
        part_count → the first batch of presigned part URLs; optional expires_in (≤ 24 h)."""
        body = await request.json()
        (file_path,) = _need(body, "file_path")
        return await controller.start_multipart_upload(
            user_info, f"{workspace}/{alias}", workspace, file_path,
            size=body.get("size"), part_count=body.get("part_count"), expires_in=body.get("expires_in", 3600),
        )

    @router.post("/artifacts/{workspace}/{alias}/multipart/url")
    async def get_multipart_url(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get a presigned URL for uploading one part."""
        body = await request.json()
        file_path, upload_id, part_number = _need(body, "file_path", "upload_id", "part_number")
        url = await controller.get_multipart_upload_url(
            user_info, f"{workspace}/{alias}", workspace, file_path, upload_id, part_number,
            expires_in=body.get("expires_in", 3600),
        )
        return {"url": url}

    @router.post("/artifacts/{workspace}/{alias}/multipart/urls")
    async def get_multipart_urls(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get presigned URLs for many parts at once (≤ 1000 per call).

        Body: file_path, upload_id, part_numbers (list) and optional expires_in (≤ 24 h)."""
        body = await request.json()
        file_path, upload_id, part_numbers = _need(body, "file_path", "upload_id", "part_numbers")
        urls = await controller.get_multipart_upload_urls(
            user_info, f"{workspace}/{alias}", workspace, file_path, upload_id, part_numbers,
            body.get("expires_in", 3600),
        )
        return {"urls": urls}

    @router.post("/artifacts/{workspace}/{alias}/multipart/parts")
    async def list_multipart_parts(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """List the parts already uploaded (resume an interrupted upload). Body: file_path, upload_id."""
        body = await request.json()
        file_path, upload_id = _need(body, "file_path", "upload_id")
        return {"parts": await controller.list_multipart_parts(
            user_info, f"{workspace}/{alias}", workspace, file_path, upload_id)}

    @router.post("/artifacts/{workspace}/{alias}/multipart/abort")
    async def abort_multipart(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Abort a multipart upload and free its stored parts. Body: file_path, upload_id."""
        body = await request.json()
        file_path, upload_id = _need(body, "file_path", "upload_id")
        return await controller.abort_multipart_upload(
            user_info, f"{workspace}/{alias}", workspace, file_path, upload_id)

    @router.post("/artifacts/{workspace}/{alias}/multipart/complete")
    async def complete_multipart(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Complete a multipart upload. Body: file_path, upload_id, parts [{part_number, etag}]."""
        body = await request.json()
        file_path, upload_id, parts = _need(body, "file_path", "upload_id", "parts")
        return await controller.complete_multipart_upload(
            user_info, f"{workspace}/{alias}", workspace, file_path, upload_id, parts,
        )

    # ── Search ────────────────────────────────────────────────────────────

    @router.get("/search")
    async def search_artifacts(
        keywords: Optional[str] = None,
        type: Optional[str] = None,
        workspace: Optional[str] = None,
        scope: Optional[str] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: Optional[str] = None,
        pagination: bool = False,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Search artifacts across workspaces. Scope auto-filtered by token.
        Admin tokens can use ?scope= to filter by scope."""
        kw_list = _parse_keywords(keywords)
        filters = {}
        if type:
            filters["type"] = type
        if workspace:
            filters["workspace"] = workspace
        if scope:
            filters["scope"] = scope
        return await controller.search(
            user_info, keywords=kw_list, filters=filters or None,
            offset=offset, limit=limit, order_by=order_by, pagination=pagination,
        )

    @router.post("/search")
    async def search_artifacts_post(
        request: Request,
        user_info: Optional[UserInfo] = Depends(get_optional_user),
    ):
        """Search artifacts with advanced filters (POST body)."""
        body = await request.json()
        kw_list = _parse_keywords(body.get("keywords"))
        return await controller.search(
            user_info,
            keywords=kw_list,
            filters=_parse_filters(body.get("filters")),
            offset=body.get("offset", 0),
            limit=body.get("limit", 100),
            order_by=body.get("order_by"),
            pagination=bool(body.get("pagination", False)),
        )

    # ── Vector endpoints ─────────────────────────────────────────────────

    if vector_engine is not None:

        @router.post("/vectors/collections", dependencies=[Depends(_require_admin)])
        async def create_vector_collection(
            request: Request,
            user_info: UserInfo = Depends(get_current_user),
        ):
            """Create a vector collection."""
            body = await request.json()
            try:
                await vector_engine.create_collection(
                    collection_name=body["collection_name"],
                    dimension=body.get("dimension", 384),
                    distance_metric=body.get("distance_metric", "cosine"),
                    overwrite=body.get("overwrite", False),
                    embedding_model=body.get("embedding_model"),
                )
                return {"status": "ok", "collection_name": body["collection_name"]}
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

        @router.delete("/vectors/collections/{collection_name}", dependencies=[Depends(_require_admin)])
        async def delete_vector_collection(
            collection_name: str,
            user_info: UserInfo = Depends(get_current_user),
        ):
            """Delete a vector collection."""
            await vector_engine.delete_collection(collection_name)
            return {"status": "ok"}

        @router.get("/vectors/collections", dependencies=[Depends(_require_admin)])
        async def list_vector_collections(
            user_info: Optional[UserInfo] = Depends(get_optional_user),
        ):
            """List all vector collections."""
            return await vector_engine.list_collections()

        @router.get("/vectors/collections/{collection_name}/count", dependencies=[Depends(_require_admin)])
        async def count_vectors(
            collection_name: str,
            user_info: Optional[UserInfo] = Depends(get_optional_user),
        ):
            """Count vectors in a collection."""
            count = await vector_engine.count(collection_name)
            return {"count": count}

        @router.post("/vectors/collections/{collection_name}/vectors", dependencies=[Depends(_require_admin)])
        async def add_vectors(
            collection_name: str,
            request: Request,
            user_info: UserInfo = Depends(get_current_user),
        ):
            """Add vectors to a collection."""
            body = await request.json()
            try:
                ids = await vector_engine.add_vectors(
                    collection_name,
                    vectors=body["vectors"],
                    update=body.get("update", False),
                )
                return {"ids": ids}
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

        @router.delete("/vectors/collections/{collection_name}/vectors", dependencies=[Depends(_require_admin)])
        async def remove_vectors(
            collection_name: str,
            request: Request,
            user_info: UserInfo = Depends(get_current_user),
        ):
            """Remove vectors from a collection."""
            body = await request.json()
            await vector_engine.remove_vectors(collection_name, body["ids"])
            return {"status": "ok"}

        @router.get("/vectors/collections/{collection_name}/vectors/{vector_id}", dependencies=[Depends(_require_admin)])
        async def get_vector(
            collection_name: str,
            vector_id: str,
            user_info: Optional[UserInfo] = Depends(get_optional_user),
        ):
            """Get a single vector by ID."""
            try:
                return await vector_engine.get_vector(collection_name, vector_id)
            except ValueError as e:
                raise HTTPException(status_code=404, detail=str(e))

        @router.get("/vectors/collections/{collection_name}/vectors", dependencies=[Depends(_require_admin)])
        async def list_vectors(
            collection_name: str,
            offset: int = 0,
            limit: int = 10,
            include_vectors: bool = False,
            pagination: bool = False,
            user_info: Optional[UserInfo] = Depends(get_optional_user),
        ):
            """List vectors in a collection."""
            try:
                return await vector_engine.list_vectors(
                    collection_name,
                    offset=offset,
                    limit=limit,
                    include_vectors=include_vectors,
                    pagination=pagination,
                )
            except ValueError as e:
                raise HTTPException(status_code=404, detail=str(e))

        @router.post("/vectors/collections/{collection_name}/search", dependencies=[Depends(_require_admin)])
        async def search_vectors(
            collection_name: str,
            request: Request,
            user_info: Optional[UserInfo] = Depends(get_optional_user),
        ):
            """Search vectors in a collection."""
            body = await request.json()
            try:
                return await vector_engine.search_vectors(
                    collection_name,
                    query_vector=body.get("query_vector"),
                    filters=_parse_filters(body.get("filters")),
                    limit=body.get("limit", 5),
                    offset=body.get("offset", 0),
                    include_vectors=body.get("include_vectors", False),
                    order_by=body.get("order_by"),
                    pagination=body.get("pagination", False),
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

    # ── Git storage endpoints ────────────────────────────────────────────

    @router.get("/artifacts/{workspace}/{alias}/git/files/{file_path:path}")
    async def get_git_file(
        workspace: str,
        alias: str,
        file_path: str,
        version: Optional[str] = None,
        silent: bool = False,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get a file from a git-storage artifact (an empty path lists the root directory)."""
        if not file_path or file_path.endswith("/"):
            # `/git/files/` and `/git/files/dir/` are directory listings; this path-route is
            # registered first and used to swallow them as a request for file "".
            return await controller.list_git_files(
                user_info, alias, workspace, path=file_path.rstrip("/"), version=version,
            )
        try:
            content = await controller.get_git_file(
                user_info, alias, workspace,
                file_path=file_path, version=version, silent=silent,
            )
            # Determine content type
            import mimetypes
            ct, _ = mimetypes.guess_type(file_path)
            return StreamingResponse(
                iter([content]),
                media_type=ct or "application/octet-stream",
                headers={"Content-Length": str(len(content))},
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.get("/artifacts/{workspace}/{alias}/git/files")
    @router.get("/artifacts/{workspace}/{alias}/git/files/")
    async def list_git_files(
        workspace: str,
        alias: str,
        path: str = "",
        version: Optional[str] = None,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """List files in a git-storage artifact directory."""
        try:
            return await controller.list_git_files(
                user_info, alias, workspace, path=path, version=version,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.put("/artifacts/{workspace}/{alias}/git/files/{file_path:path}")
    async def put_git_file(
        workspace: str,
        alias: str,
        file_path: str,
        request: Request,
        branch: Optional[str] = None,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Upload a file to git staging area. Accepts raw body or multipart."""
        try:
            content_type = request.headers.get("content-type", "")
            if "multipart/form-data" in content_type:
                form = await request.form()
                upload = form.get("file")
                if upload is None:
                    raise ValueError("No file provided in multipart upload")
                content = await upload.read()
            else:
                content = await request.body()
            return await controller.put_git_file(
                user_info, alias, workspace,
                file_path=file_path, content=content, branch=branch,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/commit")
    async def commit_git(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Commit staged files to git repository."""
        try:
            body = await request.json()
            return await controller.commit_git(
                user_info, alias, workspace,
                message=body.get("message"),
                version=body.get("version"),
                branch=body.get("branch"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── Branch endpoints ──────────────────────────────────────────────────

    @router.get("/artifacts/{workspace}/{alias}/git/branches")
    async def list_branches(
        workspace: str,
        alias: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """List all branches."""
        try:
            return await controller.list_branches(user_info, alias, workspace)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/branches")
    async def create_branch(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Create a new branch."""
        try:
            body = await request.json()
            return await controller.create_branch(
                user_info, alias, workspace,
                branch=body["branch"],
                source=body.get("source"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.delete("/artifacts/{workspace}/{alias}/git/branches/{branch}")
    async def delete_branch(
        workspace: str,
        alias: str,
        branch: str,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Delete a branch."""
        try:
            return await controller.delete_branch(
                user_info, alias, workspace, branch=branch,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # ── Pull Request endpoints ────────────────────────────────────────────

    @router.post("/artifacts/{workspace}/{alias}/git/prs")
    async def create_pr(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Create a pull request."""
        try:
            body = await request.json()
            return await controller.create_pr(
                user_info, alias, workspace,
                title=body["title"],
                source_branch=body["source_branch"],
                target_branch=body.get("target_branch"),
                description=body.get("description", ""),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.get("/artifacts/{workspace}/{alias}/git/prs")
    async def list_prs(
        workspace: str,
        alias: str,
        status: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """List pull requests."""
        try:
            return await controller.list_prs(
                user_info, alias, workspace,
                status=status, limit=limit, offset=offset,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.get("/artifacts/{workspace}/{alias}/git/prs/{pr_number}")
    async def get_pr(
        workspace: str,
        alias: str,
        pr_number: int,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get a pull request."""
        try:
            return await controller.get_pr(
                user_info, alias, workspace, pr_number=pr_number,
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.put("/artifacts/{workspace}/{alias}/git/prs/{pr_number}")
    async def update_pr(
        workspace: str,
        alias: str,
        pr_number: int,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Update a PR."""
        try:
            body = await request.json()
            return await controller.update_pr(
                user_info, alias, workspace,
                pr_number=pr_number,
                title=body.get("title"),
                description=body.get("description"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/prs/{pr_number}/close")
    async def close_pr(
        workspace: str,
        alias: str,
        pr_number: int,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Close a PR without merging."""
        try:
            body = await request.json()
            return await controller.close_pr(
                user_info, alias, workspace,
                pr_number=pr_number,
                comment=body.get("comment"),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/prs/{pr_number}/merge")
    async def merge_pr(
        workspace: str,
        alias: str,
        pr_number: int,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Merge a PR."""
        try:
            body = await request.json()
            return await controller.merge_pr(
                user_info, alias, workspace,
                pr_number=pr_number,
                merge_strategy=body.get("strategy", "auto"),
                comment=body.get("comment"),
                delete_branch=body.get("delete_branch", False),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/prs/{pr_number}/reviews")
    async def submit_review(
        workspace: str,
        alias: str,
        pr_number: int,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Submit a review on a PR."""
        try:
            body = await request.json()
            return await controller.submit_review(
                user_info, alias, workspace,
                pr_number=pr_number,
                verdict=body["verdict"],
                comment=body.get("comment", ""),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    @router.post("/artifacts/{workspace}/{alias}/git/diff")
    async def get_diff(
        workspace: str,
        alias: str,
        request: Request,
        user_info: UserInfo = Depends(get_current_user),
    ):
        """Get diff between two versions/branches."""
        try:
            body = await request.json()
            return await controller.get_diff(
                user_info, alias, workspace,
                base_version=body["base"],
                head_version=body["head"],
                include_content=body.get("include_content", False),
            )
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    return router
