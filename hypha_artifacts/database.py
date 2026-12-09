"""Database setup — async SQLAlchemy + PostgreSQL."""

import logging
import os
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import SQLModel

logger = logging.getLogger("hypha_artifacts.database")


class Database:
    """Manages async database engine and sessions."""

    def __init__(self, database_url: str, manage_schema: bool = True):
        self.database_url = database_url
        # manage_schema=False = SHARED mode (the hypha server owns this DB): never run DDL,
        # only verify the artifacts table is compatible.
        self.manage_schema = manage_schema
        # The DB may be SHARED with a hypha server (max_connections=100 in prod): keep our
        # footprint explicit and bounded (2 replicas × (8+4) = 24 connections), fail fast when
        # saturated instead of queueing for 30 s, and cap every statement server-side so a
        # pathological query can never hold the shared database.
        engine_kwargs = dict(
            echo=False,
            pool_pre_ping=True,
            pool_size=int(os.environ.get("DB_POOL_SIZE", "8")),
            max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "4")),
            pool_timeout=float(os.environ.get("DB_POOL_TIMEOUT", "10")),
            pool_recycle=1800,
        )
        if database_url.startswith("postgresql+asyncpg"):
            engine_kwargs["connect_args"] = {"server_settings": {
                "statement_timeout": os.environ.get("DB_STATEMENT_TIMEOUT_MS", "15000"),
                "application_name": "hypha-artifacts",
            }}
        self.engine = create_async_engine(database_url, **engine_kwargs)
        self.session_factory = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

    async def verify_shared_schema(self):
        """Fail fast if the shared artifacts table is missing a column we use."""
        from sqlalchemy import text as _text
        from hypha_artifacts.artifact import ArtifactModel

        async with self.engine.connect() as conn:
            rows = await conn.execute(_text(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'artifacts'"
            ))
            present = {r[0] for r in rows}
        expected = {c.name for c in ArtifactModel.__table__.columns}
        missing = expected - present
        if missing:
            raise RuntimeError(f"Shared 'artifacts' table is missing columns: {sorted(missing)}")
        logger.info("Shared schema verified (%d columns, no DDL run)", len(expected))

    async def init(self):
        """Create all tables (or, in shared mode, only verify them)."""
        if not self.manage_schema:
            await self.verify_shared_schema()
            return
        # Try to enable pgvector extension in a separate transaction
        if "postgresql" in self.database_url:
            try:
                async with self.engine.begin() as conn:
                    await conn.execute(
                        __import__("sqlalchemy").text(
                            "CREATE EXTENSION IF NOT EXISTS vector"
                        )
                    )
            except Exception:
                logger.warning("pgvector extension not available")

        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

        # Migrate to scope-aware uniqueness
        if "postgresql" in self.database_url:
            try:
                async with self.engine.begin() as conn:
                    # Drop old (workspace, alias) unique constraint — replaced by scope-aware one
                    await conn.execute(
                        __import__("sqlalchemy").text(
                            "ALTER TABLE artifacts DROP CONSTRAINT IF EXISTS _workspace_alias_uc"
                        )
                    )
                    # Index on config->>'scope' for fast scope filtering
                    await conn.execute(
                        __import__("sqlalchemy").text(
                            "CREATE INDEX IF NOT EXISTS idx_artifacts_config_scope "
                            "ON artifacts ((config->>'scope'))"
                        )
                    )
                    # Unique index on (workspace, scope, alias) for scope-aware uniqueness
                    # COALESCE handles NULL scope (user-level artifacts)
                    await conn.execute(
                        __import__("sqlalchemy").text(
                            "CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_ws_scope_alias "
                            "ON artifacts (workspace, COALESCE(config->>'scope', ''), alias)"
                        )
                    )
            except Exception as e:
                logger.warning(f"Could not create scope indexes: {e}")

        logger.info("Database tables created")

    async def close(self):
        """Close engine."""
        await self.engine.dispose()

    async def get_session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield an async session."""
        async with self.session_factory() as session:
            yield session
