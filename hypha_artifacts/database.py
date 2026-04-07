"""Database setup — async SQLAlchemy + PostgreSQL."""

import logging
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

    def __init__(self, database_url: str):
        self.database_url = database_url
        self.engine = create_async_engine(
            database_url,
            echo=False,
            pool_pre_ping=True,
        )
        self.session_factory = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

    async def init(self):
        """Create all tables."""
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
