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

from hypha_artifacts.database import Database
from hypha_artifacts.s3 import S3Config, S3Controller
from hypha_artifacts.artifact import ArtifactController
from hypha_artifacts.pgvector import PgVectorSearchEngine
from hypha_artifacts.routes import create_router

logger = logging.getLogger("hypha_artifacts")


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
            if subdomain and "--" in subdomain:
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
        database = Database(config["database_url"])
    if s3_controller is None:
        s3_config = S3Config(
            endpoint_url=config["s3_endpoint"],
            access_key_id=config["s3_access_key"],
            secret_access_key=config["s3_secret_key"],
            region_name=config["s3_region"],
            bucket=config["s3_bucket"],
            prefix=config["s3_prefix"],
        )
        s3_controller = S3Controller(s3_config)

    controller = ArtifactController(database.session_factory, s3_controller)
    vector_engine = PgVectorSearchEngine(database.engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.init()
        await s3_controller.ensure_bucket()
        logger.info("Hypha Artifacts server started")
        yield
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
        "allow_headers": ["Content-Type", "Authorization"],
    }
    # Add wildcard regex for per-artifact subdomains (e.g., *.art.amun.ai)
    if content_domain_suffix:
        escaped = re.escape(content_domain_suffix)
        cors_kwargs["allow_origin_regex"] = rf"https://[a-z0-9][a-z0-9\-]*{escaped}"
    app.add_middleware(CORSMiddleware, **cors_kwargs)

    # ── Global exception handler ─────────────────────────────────────────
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
        return JSONResponse(status_code=500, content={"error": f"{type(exc).__name__}: {exc}"})

    # Store references for lifecycle
    app.state.database = database
    app.state.s3_controller = s3_controller
    app.state.controller = controller
    app.state.vector_engine = vector_engine

    # Mount routes at root (new URL format: /artifacts/{workspace}/...)
    router = create_router(controller, vector_engine)
    app.include_router(router)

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
