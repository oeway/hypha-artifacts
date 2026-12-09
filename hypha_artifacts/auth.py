"""Authentication — JWT token generation/parsing. No Auth0 dependency."""

import datetime
import hmac
import logging
import os

from typing import Dict, List, Optional, Union

from fastapi import HTTPException, Request, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt

from hypha_artifacts.models import UserInfo, UserPermission, ScopeInfo

logger = logging.getLogger("hypha_artifacts.auth")

# JWT config
ISSUER = "hypha-artifacts"
AUDIENCE = "hypha-artifacts"


def _get_jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        import uuid as _uuid
        secret = _uuid.uuid4().hex
        os.environ["JWT_SECRET"] = secret
        logger.warning("JWT_SECRET not set, generated random secret (not suitable for production)")
    return secret


JWT_SECRET = _get_jwt_secret()
if len(JWT_SECRET) < 32:
    logger.warning("JWT_SECRET is shorter than 32 chars — consider using a stronger secret")

# Admin token from env
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


def parse_scope(scope_str: str) -> ScopeInfo:
    """Parse JWT scope string into ScopeInfo."""
    parsed = ScopeInfo(extra_scopes=[])
    for part in scope_str.split(" "):
        part = part.strip()
        if not part:
            continue
        if part.startswith("ws:"):
            parts = part[3:].split("#", 1)
            if len(parts) != 2:
                logger.warning(f"Invalid workspace scope format: {part}")
                continue
            name, mode = parts
            try:
                parsed.workspaces[name] = UserPermission(mode)
            except ValueError:
                logger.warning(f"Invalid permission mode in scope: {mode}")
                continue
        elif part.startswith("cid:"):
            parsed.client_id = part[4:]
        elif part.startswith("wid:"):
            parsed.current_workspace = part[4:]
        else:
            parsed.extra_scopes.append(part)
    return parsed


def generate_jwt_scope(scope: ScopeInfo) -> str:
    """Convert ScopeInfo to JWT scope string."""
    parts = [f"ws:{w}#{m.value}" for w, m in (scope.workspaces or {}).items()]
    if scope.client_id:
        parts.append(f"cid:{scope.client_id}")
    if scope.current_workspace:
        parts.append(f"wid:{scope.current_workspace}")
    if scope.extra_scopes:
        parts.extend(scope.extra_scopes)
    return " ".join(parts)


def create_scope(
    workspaces: Union[str, Dict[str, UserPermission]] = None,
    client_id: str = None,
    current_workspace: str = None,
    extra_scopes: List[str] = None,
) -> ScopeInfo:
    """Create a ScopeInfo from shorthand notation."""
    if isinstance(workspaces, str):
        ws_dict = {}
        for w in workspaces.split(","):
            parts = w.split("#", 1)
            if len(parts) != 2:
                continue
            name, mode = parts
            ws_dict[name] = UserPermission(mode)
        workspaces = ws_dict
    elif workspaces is None:
        workspaces = {}
    return ScopeInfo(
        current_workspace=current_workspace,
        workspaces=workspaces,
        client_id=client_id,
        extra_scopes=extra_scopes or [],
    )


def generate_token(user_info: UserInfo, expires_in: int = 3600, view: Optional[str] = None,
                   exact: bool = False, jti: Optional[str] = None) -> str:
    """Generate a JWT token for a user."""
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(seconds=expires_in)
    payload = {
        "iss": ISSUER,
        "sub": user_info.id,
        "aud": AUDIENCE,
        "iat": now,
        "exp": expires_at,
        "scope": generate_jwt_scope(user_info.scope) if user_info.scope else "",
        "roles": user_info.roles,
    }
    if user_info.email:
        payload["email"] = user_info.email
    if user_info.parent:
        payload["parent"] = user_info.parent
    if view:
        payload["view"] = view
    if exact:
        payload["exact"] = True
    if jti:
        payload["jti"] = jti
    if user_info.orgs:
        payload["orgs"] = list(user_info.orgs)
    if user_info.aliases:
        payload["aliases"] = list(user_info.aliases)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


VIEW_COOKIE = "hart_view"


def decode_token(token: str, view_artifact: Optional[str] = None) -> UserInfo:
    """Decode and validate a JWT token, returning UserInfo.

    Tokens carrying a ``view`` claim are site-view cookies bound to ONE artifact: they are
    accepted only when ``view_artifact`` matches, never as a general bearer token.
    """
    try:
        payload = jwt.decode(
            token, JWT_SECRET, algorithms=["HS256"],
            audience=AUDIENCE, issuer=ISSUER,
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    if payload.get("view") != view_artifact:
        raise HTTPException(status_code=401, detail="Invalid token")

    scope = parse_scope(payload.get("scope", ""))
    roles = payload.get("roles", [])
    user_info = UserInfo(
        id=payload["sub"],
        is_anonymous="anonymous" in roles,
        email=payload.get("email"),
        parent=payload.get("parent"),
        roles=roles,
        scope=scope,
        expires_at=payload.get("exp"),
        current_workspace=scope.current_workspace,
        orgs=payload.get("orgs") or [],
        aliases=payload.get("aliases") or [],
        delegated=bool(payload.get("exact")),
        key_id=payload.get("jti"),
    )
    # Ensure user has admin on their own workspace — EXCEPT for delegated tokens, which must
    # carry exactly the rights they were minted with (a "read-only agent key" must not quietly
    # be admin of its owner's personal workspace).
    if not payload.get("exact"):
        user_ws = user_info.get_workspace()
        user_info.scope.workspaces[user_ws] = UserPermission.admin
    return user_info


def _strip_bearer(authorization: str) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization required")
    token = authorization
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Token not found")
    return token


def _admin_user() -> UserInfo:
    return UserInfo(
        id="admin",
        is_anonymous=False,
        roles=["admin"],
        scope=create_scope(workspaces="*#a"),
    )


def _is_local_token(token: str) -> bool:
    """True if the token claims to be one of ours (verified afterwards by decode_token)."""
    try:
        return jwt.get_unverified_claims(token).get("iss") == ISSUER
    except Exception:
        return False


def parse_token(authorization: str) -> UserInfo:
    """Parse an admin token or a hypha-artifacts JWT (sync, no hypha-mesh)."""
    token = _strip_bearer(authorization)
    if ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN):
        return _admin_user()
    return decode_token(token)


async def authenticate(authorization: str) -> UserInfo:
    """Resolve any accepted credential to a UserInfo.

    Order: admin token -> hypha-artifacts JWT (iss=hypha-artifacts) -> hypha-mesh token
    (verified by the mesh, see mesh_auth.py). Local JWTs keep working for service accounts.
    """
    from hypha_artifacts.mesh_auth import get_mesh_authenticator

    token = _strip_bearer(authorization)
    if ADMIN_TOKEN and hmac.compare_digest(token, ADMIN_TOKEN):
        return _admin_user()
    mesh = get_mesh_authenticator()
    if mesh is None or _is_local_token(token):
        user = decode_token(token)
        if user.delegated:
            await _check_key_registered(user)
        return user
    return await mesh.authenticate(token)


async def _check_key_registered(user: UserInfo):
    """Delegated keys are valid only while their registry record exists (= revocable)."""
    from hypha_artifacts.keys import get_key_registry
    reg = get_key_registry()
    if reg is None:
        return
    if not user.key_id:
        raise HTTPException(status_code=401, detail="This key predates revocable keys; generate a new one")
    if not await reg.is_active(user.id, user.key_id):
        raise HTTPException(status_code=401, detail="This key was revoked")


# FastAPI dependency
_security = HTTPBearer(auto_error=False)


def _request_token(request: Request, credentials: Optional[HTTPAuthorizationCredentials]) -> Optional[str]:
    if credentials:
        return credentials.credentials
    # ?token= only for plain downloads/links (GET/HEAD); writes must use the header.
    if request.method in ("GET", "HEAD"):
        return request.query_params.get("token")
    return None


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> UserInfo:
    """FastAPI dependency: extract UserInfo from request."""
    token = _request_token(request, credentials)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return await authenticate(token)


async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> Optional[UserInfo]:
    """FastAPI dependency: UserInfo, or None when NO credential was sent.

    A credential that is sent but invalid is a 401, not a silent downgrade to anonymous —
    otherwise an expired/revoked token would quietly see public data only and a client
    would never learn its token is bad. Identity-provider outages (503) also propagate.
    """
    token = _request_token(request, credentials)
    if not token:
        return None
    return await authenticate(token)
