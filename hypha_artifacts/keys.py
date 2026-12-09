"""Registry of delegated (agent) keys — what makes them individually revocable.

Every key minted by POST /auth/token for a non-admin carries a ``jti`` and a small record in
object storage:  ``.hypha-artifacts/keys/<sha256(user)[:32]>/<jti>.json``.
A delegated key is accepted only while its record exists, so deleting the record revokes it.

Why object storage: it is shared by every replica, needs no schema in the (possibly shared)
database, and the access pattern is tiny (one HEAD per key per cache window).

Each process caches "key exists / was revoked" for ``ttl`` seconds; that is the revocation
window. Lookups fail CLOSED: if storage cannot be reached, keys are refused (503), never
silently accepted.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Dict, List, Optional

from botocore.exceptions import ClientError
from fastapi import HTTPException

PREFIX = ".hypha-artifacts/keys/"


def _user_dir(user_id: str) -> str:
    return PREFIX + hashlib.sha256(user_id.encode()).hexdigest()[:32] + "/"


class KeyRegistry:
    def __init__(self, s3, ttl: float = 30.0):
        self.s3 = s3  # S3Controller of the default storage
        self.ttl = ttl
        self._cache: Dict[str, tuple] = {}  # jti -> (expires_monotonic, alive: bool)

    def _key(self, user_id: str, jti: str) -> str:
        if not jti or not all(c in "0123456789abcdef" for c in jti) or len(jti) != 32:
            raise HTTPException(status_code=400, detail="Invalid key id")
        return _user_dir(user_id) + jti + ".json"

    async def register(self, user_id: str, jti: str, *, name: str, workspaces: Dict[str, str],
                       expires_at: float, scopes: List[str]):
        record = {
            "id": jti, "user_id": user_id, "name": name[:120], "workspaces": workspaces,
            "scopes": scopes, "created_at": time.time(), "expires_at": expires_at,
        }
        async with self.s3._get_client() as c:
            await c.put_object(Bucket=self.s3.config.bucket, Key=self._key(user_id, jti),
                               Body=json.dumps(record).encode(), ContentType="application/json")
        self._cache[jti] = (time.monotonic() + self.ttl, True)

    async def is_active(self, user_id: str, jti: str) -> bool:
        hit = self._cache.get(jti)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        try:
            async with self.s3._get_client() as c:
                await c.head_object(Bucket=self.s3.config.bucket, Key=self._key(user_id, jti))
            alive = True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
                raise HTTPException(status_code=503, detail="Key registry unavailable; retry shortly")
            alive = False
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=503, detail="Key registry unavailable; retry shortly")
        self._cache[jti] = (time.monotonic() + self.ttl, alive)
        if len(self._cache) > 50000:
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return alive

    async def list(self, user_id: str) -> List[dict]:
        out = []
        now = time.time()
        async with self.s3._get_client() as c:
            paginator = c.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=self.s3.config.bucket, Prefix=_user_dir(user_id)):
                for obj in page.get("Contents", []):
                    body = await (await c.get_object(Bucket=self.s3.config.bucket, Key=obj["Key"]))["Body"].read()
                    try:
                        rec = json.loads(body)
                    except ValueError:
                        continue
                    if rec.get("expires_at", 0) < now:
                        # expired: garbage-collect the record
                        await c.delete_object(Bucket=self.s3.config.bucket, Key=obj["Key"])
                        continue
                    out.append(rec)
        return sorted(out, key=lambda r: r.get("created_at", 0), reverse=True)

    async def revoke(self, user_id: str, jti: str) -> bool:
        key = self._key(user_id, jti)
        async with self.s3._get_client() as c:
            try:
                await c.head_object(Bucket=self.s3.config.bucket, Key=key)
            except ClientError:
                return False
            await c.delete_object(Bucket=self.s3.config.bucket, Key=key)
        self._cache[jti] = (time.monotonic() + self.ttl, False)
        return True

    async def revoke_all(self, user_id: str) -> int:
        n = 0
        for rec in await self.list(user_id):
            if await self.revoke(user_id, rec["id"]):
                n += 1
        return n


_registry: Optional[KeyRegistry] = None


def get_key_registry() -> Optional[KeyRegistry]:
    return _registry


def set_key_registry(reg: Optional[KeyRegistry]):
    global _registry
    _registry = reg
