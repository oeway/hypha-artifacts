"""Hypha-Mesh / Mycolab authentication.

Hypha-mesh tokens are HS256 with a secret we must never hold, and the mesh publishes no
JWKS, so we cannot verify them locally. The authority is the mesh's
``POST {auth_url}/auth/token/service-access`` endpoint: called with the user's own bearer
token it validates signature/type/expiry/revocation and returns the holder's identity and
attested org memberships::

    200 {"ok": true, "user_id": "u-…", "orgs": ["aicell-lab"], "allowed": bool,
         "confined": bool, "workspace": "…", "workspace_orgs": [...]}
    401 {"ok": false, "error": "…"}

A response WITHOUT an ``orgs`` key comes from an older mesh server that does not attest
orgs, and is refused (fail closed).

Successful answers are cached per token hash for ``cache_ttl`` seconds (that is the
revocation window); definite rejections for 30s; outages (503) are never cached. The mesh rate-limits ``/auth/*`` per IP.

Access policy is a JSON document (env ``MESH_ACCESS_CONFIG`` = path, or
``MESH_ACCESS_CONFIG_JSON`` = inline)::

    {
      "auth_url": "https://hypha.run",
      "service_id": "hypha-artifacts",
      "allowed_orgs": ["aicell-lab"],          # members of these orgs are admitted
      "allowed_users": ["u-…"],                # collaborators admitted individually
      "require_service_scope": false,          # only accept tokens minted for service_id
      "cache_ttl": 60,
      "org_workspaces": {"aicell-lab": {"aicell-lab": "rw"}},   # org -> {workspace: r|rw|a}
      "user_workspaces": {"u-…": {"ws-user-github|478667": "a"}},
      "user_aliases": {"u-…": ["github|478667"]}  # legacy hypha ids matched in config.permissions
    }

Every admitted user also gets admin on their own personal workspace ``ws-user-<mesh id>``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import httpx
from fastapi import HTTPException

from hypha_artifacts.models import ScopeInfo, UserInfo, UserPermission

logger = logging.getLogger("hypha_artifacts.mesh_auth")

_PERM_RANK = {UserPermission.read: 1, UserPermission.read_write: 2, UserPermission.admin: 3}


def max_permission(a: Optional[UserPermission], b: Optional[UserPermission]) -> Optional[UserPermission]:
    if a is None:
        return b
    if b is None:
        return a
    return a if _PERM_RANK[a] >= _PERM_RANK[b] else b


@dataclass
class MeshAccessConfig:
    auth_url: str = "https://hypha.run"
    service_id: str = "hypha-artifacts"
    allowed_orgs: List[str] = field(default_factory=list)
    allowed_users: List[str] = field(default_factory=list)
    # Public deployments (e.g. a bioimage.io-style community): admit ANY signed-in mesh user.
    # They get no workspace grants beyond their own personal workspace; collections decide
    # access through their own config.permissions ("@": "r+", "*": "r", …).
    allow_any_user: bool = False
    require_service_scope: bool = False
    cache_ttl: float = 60.0
    timeout: float = 10.0
    org_workspaces: Dict[str, Dict[str, str]] = field(default_factory=dict)
    user_workspaces: Dict[str, Dict[str, str]] = field(default_factory=dict)
    user_aliases: Dict[str, List[str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "MeshAccessConfig":
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"Unknown mesh access config keys: {sorted(unknown)}")
        cfg = cls(**data)
        cfg.auth_url = cfg.auth_url.rstrip("/")
        # Validate every permission string up front so a typo fails at boot, not per request.
        for table in (cfg.org_workspaces, cfg.user_workspaces):
            for grants in table.values():
                for perm in grants.values():
                    UserPermission(perm)
        if not cfg.allowed_orgs and not cfg.allowed_users and not cfg.allow_any_user:
            raise ValueError("Mesh access config admits nobody: set allowed_orgs, allowed_users or allow_any_user")
        return cfg

    @classmethod
    def from_env(cls) -> Optional["MeshAccessConfig"]:
        inline = os.environ.get("MESH_ACCESS_CONFIG_JSON")
        path = os.environ.get("MESH_ACCESS_CONFIG")
        if inline:
            return cls.from_dict(json.loads(inline))
        if path:
            with open(path) as f:
                return cls.from_dict(json.load(f))
        return None


class MeshAuthenticator:
    """Verifies hypha-mesh agent tokens via the mesh and maps them to a UserInfo."""

    # The mesh rate-limits /auth/* per source IP (30 / 10 s) and every replica shares an egress
    # IP. Unknown tokens are verified at most this often per process; beyond it callers get a
    # local 503 instead of getting OUR IP throttled (which would lock out every real user).
    VERIFY_BUDGET = 10          # verifications …
    VERIFY_WINDOW = 10.0        # … per this many seconds, per process
    MAX_CONCURRENT_VERIFY = 8

    def __init__(self, config: MeshAccessConfig, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.config = config
        self._client = httpx.AsyncClient(timeout=config.timeout, transport=transport)
        self._cache: Dict[str, tuple] = {}  # token hash -> (expires_monotonic, UserInfo)
        self._inflight: Dict[str, asyncio.Future] = {}
        self._verify_times: list = []
        self._verify_sem = asyncio.Semaphore(self.MAX_CONCURRENT_VERIFY)

    def _take_verify_budget(self) -> bool:
        now = time.monotonic()
        self._verify_times = [t for t in self._verify_times if now - t < self.VERIFY_WINDOW]
        if len(self._verify_times) >= self.VERIFY_BUDGET:
            return False
        self._verify_times.append(now)
        return True

    async def aclose(self):
        await self._client.aclose()

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    NEGATIVE_TTL = 30.0

    @staticmethod
    def _looks_like_mesh_jwt(token: str) -> bool:
        """Cheap local pre-check so garbage never costs a mesh round trip (rate limit)."""
        import base64
        parts = token.split(".")
        if len(parts) != 3 or len(token) > 8192:
            return False
        try:
            header = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
        except Exception:
            return False
        return isinstance(header, dict) and header.get("alg") == "HS256"

    async def authenticate(self, token: str) -> UserInfo:
        if not self._looks_like_mesh_jwt(token):
            raise HTTPException(status_code=401, detail="Invalid token")
        key = self._key(token)
        hit = self._cache.get(key)
        now = time.monotonic()
        if hit and hit[0] > now:
            if isinstance(hit[1], HTTPException):
                raise HTTPException(status_code=hit[1].status_code, detail=hit[1].detail)
            return hit[1].model_copy(deep=True)
        # Coalesce concurrent misses for the same token into one mesh call (rate limit).
        fut = self._inflight.get(key)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            self._inflight[key] = fut
            try:
                if not self._take_verify_budget():
                    raise HTTPException(status_code=503, detail="Too many new sign-ins right now; retry in a few seconds")
                async with self._verify_sem:
                    user = await self._verify(token)
                self._cache[key] = (time.monotonic() + self.config.cache_ttl, user)
                if len(self._cache) > 10000:
                    self._evict()
                fut.set_result(user)
            except BaseException as e:  # noqa: BLE001 — propagate to waiters
                # Cache definite rejections (401/403) briefly; never cache outages (503).
                if isinstance(e, HTTPException) and e.status_code in (401, 403):
                    self._cache[key] = (time.monotonic() + self.NEGATIVE_TTL, e)
                fut.set_exception(e)
                fut.exception()  # mark retrieved
                raise
            finally:
                self._inflight.pop(key, None)
            return user.model_copy(deep=True)
        return (await asyncio.shield(fut)).model_copy(deep=True)

    def _evict(self):
        now = time.monotonic()
        for k in [k for k, (exp, _) in self._cache.items() if exp <= now]:
            self._cache.pop(k, None)

    async def _verify(self, token: str) -> UserInfo:
        cfg = self.config
        try:
            resp = await self._client.post(
                f"{cfg.auth_url}/auth/token/service-access",
                headers={"Authorization": f"Bearer {token}"},
                json={"service_id": cfg.service_id},
            )
        except httpx.HTTPError as e:
            logger.warning("mesh auth unreachable: %s", e)
            raise HTTPException(status_code=503, detail="Identity provider unreachable")
        if resp.status_code in (401, 403):
            raise HTTPException(status_code=401, detail="Invalid or revoked token")
        if resp.status_code == 429:
            # back off globally: burn the whole local budget for this window
            now = time.monotonic()
            self._verify_times = [now] * self.VERIFY_BUDGET
            raise HTTPException(status_code=503, detail="Identity provider rate-limited; retry shortly")
        if resp.status_code != 200:
            logger.warning("mesh auth unexpected status %s", resp.status_code)
            raise HTTPException(status_code=503, detail="Identity provider error")
        try:
            data = resp.json()
        except ValueError:
            raise HTTPException(status_code=503, detail="Identity provider returned non-JSON")
        if not data.get("ok") or not data.get("user_id"):
            raise HTTPException(status_code=401, detail="Invalid token")
        if "orgs" not in data or not isinstance(data["orgs"], list):
            # Older mesh server: org membership not attested -> fail closed.
            raise HTTPException(status_code=401, detail="Identity provider did not attest org membership")
        if cfg.require_service_scope and not (data.get("confined") and data.get("allowed")):
            raise HTTPException(
                status_code=403,
                detail=f"Token must be minted for service '{cfg.service_id}'",
            )
        return self.build_user(data["user_id"], [str(o) for o in data["orgs"]])

    def build_user(self, user_id: str, orgs: List[str]) -> UserInfo:
        cfg = self.config
        if user_id.startswith("guest:"):
            raise HTTPException(status_code=403, detail="Guest share-link tokens are not accepted")
        member_orgs = [o for o in orgs if o in cfg.allowed_orgs]
        if not member_orgs and user_id not in cfg.allowed_users and not cfg.allow_any_user:
            raise HTTPException(status_code=403, detail="Not a member of an authorized organization")

        grants: Dict[str, UserPermission] = {}

        def add(ws: str, perm: str):
            grants[ws] = max_permission(grants.get(ws), UserPermission(perm))

        for org in member_orgs:
            for ws, perm in cfg.org_workspaces.get(org, {}).items():
                add(ws, perm)
        for ws, perm in cfg.user_workspaces.get(user_id, {}).items():
            add(ws, perm)
        user = UserInfo(
            id=user_id,
            is_anonymous=False,
            roles=["mesh"],
            orgs=orgs,
            aliases=list(cfg.user_aliases.get(user_id, [])),
            scope=ScopeInfo(workspaces=grants, extra_scopes=[]),
        )
        user.scope.workspaces[user.get_workspace()] = UserPermission.admin
        return user


_authenticator: Optional[MeshAuthenticator] = None


def get_mesh_authenticator() -> Optional[MeshAuthenticator]:
    return _authenticator


def set_mesh_authenticator(auth: Optional[MeshAuthenticator]):
    global _authenticator
    _authenticator = auth
