"""Test fixtures — Docker MinIO + PostgreSQL, FastAPI test client."""

import asyncio
import os
import subprocess
import time
import socket
import uuid

import pytest
import pytest_asyncio
import httpx
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlmodel import SQLModel

# Set JWT_SECRET before importing app modules
JWT_SECRET = str(uuid.uuid4())
os.environ["JWT_SECRET"] = JWT_SECRET
os.environ["ADMIN_TOKEN"] = "test-admin-token"

from hypha_artifacts.auth import generate_token, create_scope, JWT_SECRET as _auth_secret
from hypha_artifacts.models import UserInfo, UserPermission, ScopeInfo
from hypha_artifacts.database import Database
from hypha_artifacts.s3 import S3Config, S3Controller
from hypha_artifacts.artifact import ArtifactController
from hypha_artifacts.pgvector import PgVectorSearchEngine
from hypha_artifacts.main import create_app

# Reinitialize auth module's JWT_SECRET since it may have been set before env var
import hypha_artifacts.auth as auth_mod
auth_mod.JWT_SECRET = JWT_SECRET
auth_mod.ADMIN_TOKEN = "test-admin-token"


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


MINIO_PORT = _find_free_port()
MINIO_CONSOLE_PORT = _find_free_port()
POSTGRES_PORT = _find_free_port()

MINIO_ROOT_USER = "minioadmin"
MINIO_ROOT_PASSWORD = "minioadmin"
MINIO_ENDPOINT = f"http://127.0.0.1:{MINIO_PORT}"

POSTGRES_USER = "postgres"
POSTGRES_PASSWORD = "postgres"
POSTGRES_DB = "test_artifacts"
POSTGRES_URI = f"postgresql+asyncpg://{POSTGRES_USER}:{POSTGRES_PASSWORD}@127.0.0.1:{POSTGRES_PORT}/{POSTGRES_DB}"


def _wait_for_port(port, host="127.0.0.1", timeout=30):
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(f"Port {port} not available after {timeout}s")


def _minio_image_args():
    """MinIO image + command. minio/minio is no longer pullable from Docker Hub;
    set MINIO_IMAGE (e.g. bitnamilegacy/minio:latest, which starts the server itself)."""
    image = os.environ.get("MINIO_IMAGE", "minio/minio:latest")
    if "bitnami" in image:
        return [image]
    return [image, "server", "/data", "--console-address", ":9001"]


@pytest.fixture(scope="session")
def minio_server():
    """Start a MinIO container for tests."""
    container_name = f"test-minio-{uuid.uuid4().hex[:8]}"
    cmd = [
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-p", f"{MINIO_PORT}:9000",
        "-p", f"{MINIO_CONSOLE_PORT}:9001",
        "-e", f"MINIO_ROOT_USER={MINIO_ROOT_USER}",
        "-e", f"MINIO_ROOT_PASSWORD={MINIO_ROOT_PASSWORD}",
        *_minio_image_args(),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip(f"Docker not available or MinIO container failed: {proc.stderr}")

    try:
        _wait_for_port(MINIO_PORT)
        yield MINIO_ENDPOINT
    finally:
        subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest.fixture(scope="session")
def postgres_server():
    """Start a PostgreSQL container for tests."""
    container_name = f"test-postgres-{uuid.uuid4().hex[:8]}"
    cmd = [
        "docker", "run", "--rm", "-d",
        "--name", container_name,
        "-p", f"{POSTGRES_PORT}:5432",
        "-e", f"POSTGRES_USER={POSTGRES_USER}",
        "-e", f"POSTGRES_PASSWORD={POSTGRES_PASSWORD}",
        "-e", f"POSTGRES_DB={POSTGRES_DB}",
        "pgvector/pgvector:pg16",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip(f"Docker not available or PostgreSQL container failed: {proc.stderr}")

    try:
        _wait_for_port(POSTGRES_PORT)
        # Wait for PostgreSQL to be ready
        for _ in range(30):
            check = subprocess.run(
                ["docker", "exec", container_name, "pg_isready", "-U", POSTGRES_USER],
                capture_output=True,
            )
            if check.returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.skip("PostgreSQL not ready")
        yield POSTGRES_URI
    finally:
        subprocess.run(["docker", "stop", container_name], capture_output=True)


@pytest_asyncio.fixture
async def database(postgres_server):
    """Create a fresh database for each test."""
    db = Database(postgres_server)
    await db.init()
    yield db
    # Clean up tables
    async with db.engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
    await db.close()


@pytest_asyncio.fixture
async def s3_controller(minio_server):
    """Create an S3 controller connected to test MinIO."""
    config = S3Config(
        endpoint_url=minio_server,
        access_key_id=MINIO_ROOT_USER,
        secret_access_key=MINIO_ROOT_PASSWORD,
        bucket=f"test-{uuid.uuid4().hex[:8]}",
        prefix="artifacts",
    )
    controller = S3Controller(config)
    await controller.ensure_bucket()
    return controller


@pytest_asyncio.fixture
async def controller(database, s3_controller):
    """Create an ArtifactController."""
    return ArtifactController(database.session_factory, s3_controller)


@pytest_asyncio.fixture
async def vector_engine(database):
    """Create a PgVectorSearchEngine."""
    engine = PgVectorSearchEngine(database.engine)
    return engine


@pytest_asyncio.fixture
async def app(database, s3_controller):
    """Create a FastAPI test app."""
    config = {
        "database_url": str(database.engine.url),
        "s3_endpoint": s3_controller.config.endpoint_url,
        "s3_access_key": s3_controller.config.access_key_id,
        "s3_secret_key": s3_controller.config.secret_access_key,
        "s3_region": s3_controller.config.region_name,
        "s3_bucket": s3_controller.config.bucket,
        "s3_prefix": s3_controller.config.prefix,
        "admin_token": "test-admin-token",
        "jwt_secret": JWT_SECRET,
    }
    application = create_app(database=database, s3_controller=s3_controller, config=config)
    return application


@pytest_asyncio.fixture
async def client(app):
    """Create an httpx AsyncClient for the test app."""
    from httpx import ASGITransport
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def make_user(user_id: str, workspace: str, role: str = "user") -> UserInfo:
    """Helper to create a UserInfo for testing."""
    roles = ["admin"] if role == "admin" else []
    ws_perm = UserPermission.admin if role == "admin" else UserPermission.read_write
    scope = create_scope(
        workspaces={workspace: ws_perm, f"ws-user-{user_id}": UserPermission.admin},
        current_workspace=workspace,
    )
    return UserInfo(
        id=user_id,
        is_anonymous=False,
        roles=roles,
        scope=scope,
    )


def make_token(user_id: str, workspace: str, role: str = "user", extra_scopes: list = None) -> str:
    """Helper to create a JWT token for testing."""
    user = make_user(user_id, workspace, role)
    if extra_scopes and user.scope:
        user.scope.extra_scopes = extra_scopes
    return generate_token(user, expires_in=3600)


@pytest.fixture
def admin_token():
    """Admin token for tests."""
    return "test-admin-token"


@pytest.fixture
def user_token():
    """Regular user token for a workspace."""
    return make_token("test-user", "test-workspace")


@pytest.fixture
def workspace():
    return "test-workspace"
