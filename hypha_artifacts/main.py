"""Main entry point — FastAPI app factory and server startup."""

import logging
import re
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from botocore.exceptions import ClientError as _S3ClientError
from hypha_artifacts.database import Database
from hypha_artifacts.s3 import S3Config, S3Controller
from hypha_artifacts.artifact import ArtifactController
from hypha_artifacts.pgvector import PgVectorSearchEngine
from hypha_artifacts.routes import create_router
from hypha_artifacts.mesh_auth import MeshAccessConfig, MeshAuthenticator, set_mesh_authenticator

logger = logging.getLogger("hypha_artifacts")


_ID_LABEL = re.compile(r"^a-([0-9a-f]{32})$")


class SubdomainRewriteMiddleware(BaseHTTPMiddleware):
    """Rewrite subdomain requests to /view/ paths.

    When CONTENT_DOMAIN_SUFFIX is set (e.g., ".art.amun.ai"), requests to
    {workspace}--{alias}.art.amun.ai/{path} are rewritten to
    /view/{workspace}/{alias}/{path} internally.

    The first "--" splits workspace from alias. Workspace and alias must not
    contain "--" (enforced at creation time).
    """

    def __init__(self, app: ASGIApp, domain_suffix: str):
        super().__init__(app)
        self.domain_suffix = domain_suffix.lower()

    async def dispatch(self, request: Request, call_next):
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host.endswith(self.domain_suffix):
            subdomain = host[: -len(self.domain_suffix)]
            m = _ID_LABEL.match(subdomain or "")
            if m:
                # a-<32 hex> → artifact by id: always fits a DNS label, whatever the names
                h = m.group(1)
                uid = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
                rest = request.scope.get("path", "/").lstrip("/")
                new_path = f"/view/_id/{uid}/{rest}" if rest else f"/view/_id/{uid}"
                request.scope["path"] = new_path
                if "raw_path" in request.scope:
                    request.scope["raw_path"] = new_path.encode("utf-8")
                request.state._subdomain_rewrite = True
            elif subdomain and "--" in subdomain:
                # Split on first "--" only: workspace--alias
                workspace, alias = subdomain.split("--", 1)
                if workspace and alias:
                    # Rewrite the path: / → /view/{ws}/{alias}/
                    original_path = request.scope.get("path", "/")
                    if original_path == "/" or not original_path:
                        original_path = ""
                    else:
                        original_path = original_path.lstrip("/")
                    new_path = f"/view/{workspace}/{alias}/{original_path}" if original_path else f"/view/{workspace}/{alias}"
                    request.scope["path"] = new_path
                    # Also update raw_path for ASGI compliance
                    if "raw_path" in request.scope:
                        request.scope["raw_path"] = new_path.encode("utf-8")
                    # Mark as subdomain request — skip host verification in view handler
                    # (subdomain isolation is enforced by the browser's same-origin policy)
                    request.state._subdomain_rewrite = True
        return await call_next(request)


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def get_config():
    """Read configuration from environment variables."""
    return {
        "database_url": os.environ.get(
            "ARTIFACT_DB_URL",
            "postgresql+asyncpg://postgres:postgres@localhost:5432/artifacts",
        ),
        "s3_endpoint": os.environ.get("S3_ENDPOINT", "http://localhost:9000"),
        "s3_access_key": os.environ.get("S3_ACCESS_KEY", "minioadmin"),
        "s3_secret_key": os.environ.get("S3_SECRET_KEY", "minioadmin"),
        "s3_region": os.environ.get("S3_REGION", "us-east-1"),
        "s3_bucket": os.environ.get("S3_BUCKET", "hypha-artifacts"),
        "s3_prefix": os.environ.get("S3_PREFIX", "artifacts"),
        "admin_token": os.environ.get("ADMIN_TOKEN", ""),
        "jwt_secret": os.environ.get("JWT_SECRET", ""),
        "s3_public_endpoint": os.environ.get("S3_PUBLIC_ENDPOINT", "") or None,
        # false = shared with a hypha server: no DDL, no bucket creation
        "manage_schema": _env_bool("ARTIFACT_DB_MANAGE_SCHEMA", True),
        "enable_vectors": _env_bool("ENABLE_VECTORS", True),
        "custom_s3_hosts": [h for h in os.environ.get("CUSTOM_S3_ENDPOINT_ALLOWLIST", "").split(",") if h.strip()],
        "port": int(os.environ.get("PORT", "8000")),
        "host": os.environ.get("HOST", "0.0.0.0"),
    }


def create_app(
    database: Database = None,
    s3_controller: S3Controller = None,
    config: dict = None,
) -> FastAPI:
    """Create the FastAPI application."""
    if config is None:
        config = get_config()

    # Create database and S3 if not provided (for testing, they can be injected)
    if database is None:
        database = Database(config["database_url"], manage_schema=config.get("manage_schema", True))
    if s3_controller is None:
        s3_config = S3Config(
            endpoint_url=config["s3_endpoint"],
            access_key_id=config["s3_access_key"],
            secret_access_key=config["s3_secret_key"],
            region_name=config["s3_region"],
            bucket=config["s3_bucket"],
            prefix=config["s3_prefix"],
            public_endpoint_url=config.get("s3_public_endpoint"),
        )
        s3_controller = S3Controller(s3_config)

    controller = ArtifactController(
        database.session_factory, s3_controller,
        custom_s3_endpoint_allowlist=config.get("custom_s3_hosts"),
    )
    # Vectors create their own schema/tables — off when sharing a hypha DB.
    # Hard-off when sharing a hypha DB: the engine uses hypha's own "vec" schema and its
    # filter/order_by SQL is not yet hardened (see SECURITY notes) — never expose that on prod.
    vectors_on = config.get("enable_vectors", True) and config.get("manage_schema", True)
    vector_engine = PgVectorSearchEngine(database.engine) if vectors_on else None

    from hypha_artifacts.keys import KeyRegistry, set_key_registry
    set_key_registry(KeyRegistry(s3_controller, ttl=float(os.environ.get("KEY_CACHE_TTL", "30"))))

    mesh_config = MeshAccessConfig.from_env()
    mesh = MeshAuthenticator(mesh_config) if mesh_config else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.init()
        if config.get("manage_schema", True):
            await s3_controller.ensure_bucket()
        set_mesh_authenticator(mesh)
        if mesh:
            logger.info("hypha-mesh auth enabled: %s orgs=%s users=%d",
                        mesh.config.auth_url, mesh.config.allowed_orgs, len(mesh.config.allowed_users))
        logger.info("Hypha Artifacts server started")
        yield
        set_mesh_authenticator(None)
        if mesh:
            await mesh.aclose()
        await s3_controller.close()
        for ctl in getattr(controller, "_custom_s3_cache", {}).values():
            await ctl.close()
        await database.close()

    app = FastAPI(
        title="Hypha Artifacts",
        description="Standalone artifact manager with S3 storage and PostgreSQL metadata",
        version="0.1.0",
        lifespan=lifespan,
    )

    # Subdomain rewrite: {workspace}--{alias}.art.amun.ai → /view/{ws}/{alias}/
    content_domain_suffix = os.environ.get("CONTENT_DOMAIN_SUFFIX", "")
    if content_domain_suffix:
        app.add_middleware(SubdomainRewriteMiddleware, domain_suffix=content_domain_suffix)

    # CORS: allow the remix server, content domain, and subdomain wildcards
    allowed_origins = os.environ.get("CORS_ORIGINS", "*").split(",")
    cors_kwargs: dict = {
        "allow_origins": [o.strip() for o in allowed_origins],
        "allow_credentials": False,
        "allow_methods": ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "Range"],
        "expose_headers": ["X-Next-Cursor", "Content-Range", "Content-Length", "ETag", "Accept-Ranges"],
    }
    # Add wildcard regex for per-artifact subdomains (e.g., *.art.amun.ai)
    if content_domain_suffix:
        escaped = re.escape(content_domain_suffix)
        cors_kwargs["allow_origin_regex"] = rf"https://[a-z0-9][a-z0-9\-]*{escaped}"
    app.add_middleware(CORSMiddleware, **cors_kwargs)

    # ── Exception handlers ───────────────────────────────────────────────
    # Typed handlers run inside ExceptionMiddleware (clean 4xx, nothing re-raised).
    @app.exception_handler(ValueError)
    async def _value_error(request: Request, exc: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(PermissionError)
    async def _permission_error(request: Request, exc: PermissionError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    from botocore.exceptions import ClientError as _S3Error

    @app.exception_handler(_S3Error)
    async def _storage_error(request: Request, exc: _S3Error):
        """Object-store errors -> meaningful statuses, without leaking bucket/key details."""
        err = exc.response.get("Error", {}) if hasattr(exc, "response") else {}
        code = str(err.get("Code", ""))
        if code in ("NoSuchKey", "NoSuchUpload", "404", "NotFound"):
            return JSONResponse(status_code=404, content={"detail": "Not found in storage"})
        if code in ("InvalidPart", "InvalidPartOrder", "EntityTooSmall", "EntityTooLarge", "InvalidRange"):
            return JSONResponse(status_code=400, content={"detail": f"Invalid request: {code}"})
        if code in ("SlowDown", "ServiceUnavailable", "RequestTimeout"):
            return JSONResponse(status_code=503, content={"detail": "Storage busy, retry shortly"},
                                headers={"Retry-After": "5"})
        logger.error("storage error on %s %s: %s", request.method, request.url.path, code)
        return JSONResponse(status_code=502, content={"detail": "Storage error"})

    @app.exception_handler(KeyError)
    async def _key_error(request: Request, exc: KeyError):
        return JSONResponse(status_code=404, content={"detail": str(exc).strip("'\"")})

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger = logging.getLogger("hypha_artifacts")
        logger.error("Unhandled error on %s %s: %s", request.method, request.url.path, exc, exc_info=True)
        if isinstance(exc, KeyError):
            return JSONResponse(status_code=404, content={"error": str(exc)})
        if isinstance(exc, PermissionError):
            return JSONResponse(status_code=403, content={"error": str(exc)})
        if isinstance(exc, ValueError):
            return JSONResponse(status_code=400, content={"error": str(exc)})
        # Never echo internal exception text (SQL, hosts, paths) to clients.
        import uuid as _uuid
        error_id = _uuid.uuid4().hex[:12]
        logger.error("error_id=%s", error_id)
        return JSONResponse(status_code=500, content={"error": "Internal server error", "error_id": error_id})

    # Store references for lifecycle
    app.state.database = database
    app.state.s3_controller = s3_controller
    app.state.controller = controller
    app.state.vector_engine = vector_engine

    # Mount routes at root (new URL format: /artifacts/{workspace}/...)
    router = create_router(controller, vector_engine)
    app.include_router(router)

    # hypha-compatible URL shapes + artifact-manager methods (for apps migrating from hypha)
    from hypha_artifacts.compat import create_compat_router
    from hypha_artifacts.routes import _harden_download
    app.include_router(create_compat_router(controller, harden=_harden_download,
                                            upload_slots=router.upload_slots))

    def _base_url(request: Request) -> str:
        configured = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        if configured:
            return configured
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        return f"{proto}://{request.headers.get('host', request.url.netloc)}"

    from fastapi.responses import PlainTextResponse
    from hypha_artifacts.skill import render_reference, render_skill

    def _skill_response(request: Request):
        return PlainTextResponse(
            render_skill(app, _base_url(request), mesh.config if mesh else None, content_domain_suffix),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/SKILL.md", include_in_schema=False)
    async def skill_md(request: Request):
        return _skill_response(request)

    # ── Web UI ──
    # Browsers (Accept: text/html) get the app at "/"; agents/curl get SKILL.md there.
    from pathlib import Path
    from fastapi.responses import HTMLResponse
    from starlette.staticfiles import StaticFiles
    from hypha_artifacts.web_login import create_login_router

    import mimetypes
    mimetypes.add_type("text/javascript", ".mjs")  # pdf.js module worker; slim images may lack it
    ui_dir = Path(os.environ.get("UI_DIST_DIR", Path(__file__).parent / "ui_dist"))
    app.include_router(create_login_router())

    # Strict policy for OUR origin: only our own scripts; user content is never rendered here
    # except as images/media (any https, e.g. presigned S3 URLs) or blob: URLs in a sandbox.
    _extra = os.environ.get("UI_CSP_EXTRA_SRC", "")  # local dev only (e.g. http://localhost:9000)
    UI_CSP = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob: https: {_extra}; media-src 'self' blob: https: {_extra}; "
        "frame-src blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )

    def _ui_index():
        index = ui_dir / "index.html"
        if not index.is_file():
            return None
        return HTMLResponse(index.read_text(), headers={
            "Content-Security-Policy": UI_CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-cache",
        })

    @app.get("/", include_in_schema=False)
    async def root(request: Request):
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            page = _ui_index()
            if page is not None:
                return page
        return _skill_response(request)

    @app.get("/ui", include_in_schema=False)
    @app.get("/ui/", include_in_schema=False)
    async def ui_index():
        page = _ui_index()
        if page is None:
            return JSONResponse(status_code=404, content={"detail": "UI not built"})
        return page

    if (ui_dir / "assets").is_dir():
        app.mount("/ui/assets", StaticFiles(directory=ui_dir / "assets"), name="ui-assets")
    if (ui_dir / "vendor").is_dir():
        app.mount("/ui/vendor", StaticFiles(directory=ui_dir / "vendor"), name="ui-vendor")

    @app.get("/REFERENCE.md", include_in_schema=False)
    async def reference_md(request: Request):
        return PlainTextResponse(render_reference(app, _base_url(request)),
                                 media_type="text/markdown; charset=utf-8")

    @app.get("/health/ready", include_in_schema=False)
    async def ready():
        """Readiness: can this pod reach its database and object store right now?
        (Liveness stays /health — a DB/S3 blip must take pods OUT of rotation, not restart them.)"""
        import asyncio as _asyncio
        from sqlalchemy import text as _text
        checks = {}
        try:
            async def _db():
                async with database.engine.connect() as conn:
                    await conn.execute(_text("SELECT 1"))
            await _asyncio.wait_for(_db(), timeout=3)
            checks["database"] = "ok"
        except Exception as e:
            checks["database"] = f"fail: {type(e).__name__}"
        try:
            async def _s3():
                async with s3_controller._get_client() as c:
                    try:
                        await c.head_bucket(Bucket=s3_controller.config.bucket)
                    except _S3ClientError as e:
                        # 403 = reachable but no ListBucket right (e.g. GCS): still serving
                        if e.response.get("Error", {}).get("Code") not in ("403", "Forbidden", "AccessDenied"):
                            raise
            await _asyncio.wait_for(_s3(), timeout=3)
            checks["storage"] = "ok"
        except Exception as e:
            checks["storage"] = f"fail: {type(e).__name__}"
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse(status_code=200 if ok else 503, content={"ready": ok, **checks})

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": "0.2.0"}

    return app


def main():
    """Run the server."""
    import uvicorn
    config = get_config()
    app = create_app(config=config)
    uvicorn.run(app, host=config["host"], port=config["port"])


if __name__ == "__main__":
    main()
