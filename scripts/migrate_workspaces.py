"""Migration script: Convert old per-room/agent workspaces to user-level workspaces with scope.

Old format:
  - workspace: "oeway__ai-agent-videos"  (room oeway/ai-agent-videos)
  - workspace: "oeway__atlas"            (agent oeway/atlas)
  - URL: /api/oeway__ai-agent-videos/artifacts/alias/files/path

New format:
  - workspace: "oeway"
  - config.scope: "rooms:ai-agent-videos" or "agents:atlas"
  - URL: /oeway/artifacts/alias/files/path

This script:
  1. Reads all artifacts from the database
  2. For artifacts with double-underscore workspaces, splits into user + scope
  3. Updates the database (workspace + config.scope)
  4. Copies S3 objects from old prefix to new prefix
  5. Does NOT delete old S3 objects (safe migration, old URLs still work via /api/ compat)

Usage:
  python scripts/migrate_workspaces.py --dry-run     # Preview changes
  python scripts/migrate_workspaces.py               # Execute migration
  python scripts/migrate_workspaces.py --s3-only      # Only migrate S3 keys
  python scripts/migrate_workspaces.py --db-only      # Only migrate DB

Environment variables:
  ARTIFACT_DB_URL   — PostgreSQL connection string
  S3_ENDPOINT       — S3 endpoint URL
  S3_ACCESS_KEY     — S3 access key
  S3_SECRET_KEY     — S3 secret key
  S3_BUCKET         — S3 bucket name
  S3_PREFIX         — S3 key prefix (default: "artifacts")
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys

import asyncpg

try:
    import aioboto3
except ImportError:
    aioboto3 = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("migrate")

# Double-underscore pattern: user__thing
WS_PATTERN = re.compile(r"^([^_]+(?:_[^_]+)*)__(.+)$")


def parse_old_workspace(workspace: str):
    """Parse an old workspace like 'oeway__ai-agent-videos' into (user, scope_type, scope_name).

    Returns (user, scope_type, scope_name) or None if not a legacy workspace.
    scope_type is inferred — we default to 'rooms' since most workspaces are rooms.
    """
    m = WS_PATTERN.match(workspace)
    if not m:
        return None
    user = m.group(1)
    name = m.group(2)
    # We can't distinguish rooms from agents just from the workspace name.
    # Default to 'rooms' — the remix DB can be used to verify if needed.
    return user, "rooms", name


async def migrate_db(db_url: str, dry_run: bool = False):
    """Migrate artifact database records."""
    conn = await asyncpg.connect(db_url.replace("+asyncpg", ""))
    try:
        rows = await conn.fetch(
            "SELECT id, workspace, alias, config FROM artifacts ORDER BY workspace, alias"
        )
        logger.info(f"Found {len(rows)} artifacts to check")

        migrated = 0
        skipped = 0
        for row in rows:
            parsed = parse_old_workspace(row["workspace"])
            if not parsed:
                skipped += 1
                continue

            user, scope_type, scope_name = parsed
            scope = f"{scope_type}:{scope_name}"
            config = json.loads(row["config"]) if row["config"] else {}

            # Skip if already migrated
            if config.get("scope") == scope and row["workspace"] == user:
                skipped += 1
                continue

            config["scope"] = scope
            new_workspace = user

            logger.info(
                f"{'[DRY RUN] ' if dry_run else ''}"
                f"Migrate: {row['workspace']}/{row['alias']} → {new_workspace}/{row['alias']} "
                f"(scope={scope})"
            )

            if not dry_run:
                await conn.execute(
                    "UPDATE artifacts SET workspace = $1, config = $2 WHERE id = $3",
                    new_workspace,
                    json.dumps(config),
                    row["id"],
                )
            migrated += 1

        logger.info(f"Migration complete: {migrated} migrated, {skipped} skipped")

        # Drop old unique constraint and create new one (if not already done)
        if not dry_run:
            try:
                await conn.execute(
                    "ALTER TABLE artifacts DROP CONSTRAINT IF EXISTS _workspace_alias_uc"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_artifacts_config_scope "
                    "ON artifacts ((config->>'scope'))"
                )
                await conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_ws_scope_alias "
                    "ON artifacts (workspace, COALESCE(config->>'scope', ''), alias)"
                )
                logger.info("Indexes updated")
            except Exception as e:
                logger.warning(f"Index migration: {e}")

    finally:
        await conn.close()


async def migrate_s3(
    endpoint: str,
    access_key: str,
    secret_key: str,
    bucket: str,
    prefix: str,
    dry_run: bool = False,
):
    """Copy S3 objects from old workspace prefixes to new user prefixes.

    Old: oeway__ai-agent-videos/artifacts/UUID/v0/file.txt
    New: oeway/artifacts/UUID/v0/file.txt

    Does NOT delete old objects — they remain accessible for backward compat.
    """
    if aioboto3 is None:
        logger.error("aioboto3 not installed. Run: pip install aioboto3")
        return
    session = aioboto3.Session()
    async with session.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    ) as s3:
        # List all objects
        paginator = s3.get_paginator("list_objects_v2") if hasattr(s3, "get_paginator") else None

        # Simple listing approach
        continuation_token = None
        total_copied = 0
        total_skipped = 0

        while True:
            kwargs = {"Bucket": bucket, "MaxKeys": 1000}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token

            response = await s3.list_objects_v2(**kwargs)
            contents = response.get("Contents", [])

            for obj in contents:
                key = obj["Key"]
                # Check if key has old workspace format
                parts = key.split("/", 1)
                if len(parts) < 2:
                    continue

                parsed = parse_old_workspace(parts[0])
                if not parsed:
                    total_skipped += 1
                    continue

                user, _, _ = parsed
                new_key = f"{user}/{parts[1]}"

                # Check if new key already exists
                try:
                    await s3.head_object(Bucket=bucket, Key=new_key)
                    total_skipped += 1
                    continue  # Already migrated
                except Exception:
                    pass

                logger.info(
                    f"{'[DRY RUN] ' if dry_run else ''}Copy: {key} → {new_key}"
                )

                if not dry_run:
                    await s3.copy_object(
                        Bucket=bucket,
                        CopySource={"Bucket": bucket, "Key": key},
                        Key=new_key,
                    )
                total_copied += 1

            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")

        logger.info(f"S3 migration complete: {total_copied} copied, {total_skipped} skipped")


async def migrate_remix_urls(remix_db_url: str, artifact_base_url: str, dry_run: bool = False):
    """Rewrite artifact URLs in remix message bodies and metadata.

    Old: https://artifacts.amun.ai/api/oeway__ai-agent-videos/artifacts/alias/files/path
    New: https://artifacts.amun.ai/oeway/artifacts/alias/files/path

    This rewrites both:
    - Direct URL references in message body text
    - URL references in message metadata JSONB
    """
    conn = await asyncpg.connect(remix_db_url)
    try:
        # Escape the base URL for regex
        base_escaped = re.escape(artifact_base_url.rstrip("/"))

        # Pattern: base_url/api/user__thing/artifacts/...
        # Replace with: base_url/user/artifacts/...
        url_pattern = f"{base_escaped}/api/([^/]+)__[^/]+/(artifacts/.*)"

        # Count affected messages
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM messages WHERE body LIKE $1",
            f"%{artifact_base_url}/api/%",
        )
        logger.info(f"Found {count} messages with old artifact URLs")

        if count > 0 and not dry_run:
            # PostgreSQL regexp_replace on body
            result = await conn.execute(
                """
                UPDATE messages
                SET body = regexp_replace(
                    body,
                    $1,
                    $2,
                    'g'
                )
                WHERE body LIKE $3
                """,
                f"{re.escape(artifact_base_url)}/api/([^/_]+)__[^/]+/(artifacts/)",
                f"{artifact_base_url}/\\1/\\2",
                f"%{artifact_base_url}/api/%",
            )
            logger.info(f"Updated message bodies: {result}")

        # Also update metadata JSONB (convert to text, replace, convert back)
        meta_count = await conn.fetchval(
            "SELECT COUNT(*) FROM messages WHERE metadata::text LIKE $1",
            f"%{artifact_base_url}/api/%",
        )
        logger.info(f"Found {meta_count} messages with old artifact URLs in metadata")

        if meta_count > 0 and not dry_run:
            result = await conn.execute(
                """
                UPDATE messages
                SET metadata = regexp_replace(
                    metadata::text,
                    $1,
                    $2,
                    'g'
                )::jsonb
                WHERE metadata::text LIKE $3
                """,
                f"{re.escape(artifact_base_url)}/api/([^/_]+)__[^/]+/(artifacts/)",
                f"{artifact_base_url}/\\1/\\2",
                f"%{artifact_base_url}/api/%",
            )
            logger.info(f"Updated message metadata: {result}")

    finally:
        await conn.close()


async def main():
    parser = argparse.ArgumentParser(description="Migrate artifact workspaces to user-level with scope")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without applying")
    parser.add_argument("--db-only", action="store_true", help="Only migrate artifact database")
    parser.add_argument("--s3-only", action="store_true", help="Only migrate S3 keys")
    parser.add_argument("--remix-only", action="store_true", help="Only migrate remix message URLs")
    parser.add_argument("--all", action="store_true", help="Run all migrations")
    args = parser.parse_args()

    db_url = os.environ.get("ARTIFACT_DB_URL")
    remix_db_url = os.environ.get("REMIX_DB_URL")
    artifact_base_url = os.environ.get("ARTIFACT_BASE_URL", "https://artifacts.amun.ai")
    s3_endpoint = os.environ.get("S3_ENDPOINT")
    s3_access_key = os.environ.get("S3_ACCESS_KEY")
    s3_secret_key = os.environ.get("S3_SECRET_KEY")
    s3_bucket = os.environ.get("S3_BUCKET", "hypha-artifacts")
    s3_prefix = os.environ.get("S3_PREFIX", "artifacts")

    run_all = args.all or (not args.db_only and not args.s3_only and not args.remix_only)

    if args.dry_run:
        logger.info("=== DRY RUN MODE — no changes will be made ===")

    # Step 1: Migrate artifact database
    if run_all or args.db_only:
        if not db_url:
            logger.error("ARTIFACT_DB_URL not set")
            sys.exit(1)
        logger.info(f"Migrating artifact database: {db_url.split('@')[-1]}")
        await migrate_db(db_url, dry_run=args.dry_run)

    # Step 2: Migrate S3 keys
    if run_all or args.s3_only:
        if not all([s3_endpoint, s3_access_key, s3_secret_key]):
            logger.error("S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY must be set")
            sys.exit(1)
        logger.info(f"Migrating S3: {s3_endpoint}/{s3_bucket}")
        await migrate_s3(
            s3_endpoint, s3_access_key, s3_secret_key, s3_bucket, s3_prefix,
            dry_run=args.dry_run,
        )

    # Step 3: Migrate remix message URLs
    if run_all or args.remix_only:
        if not remix_db_url:
            logger.warning("REMIX_DB_URL not set, skipping remix URL migration")
        else:
            logger.info(f"Migrating remix URLs: {remix_db_url.split('@')[-1]}")
            await migrate_remix_urls(remix_db_url, artifact_base_url, dry_run=args.dry_run)


if __name__ == "__main__":
    asyncio.run(main())
