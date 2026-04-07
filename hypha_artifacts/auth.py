"""Authentication — JWT token generation/parsing. No Auth0 dependency."""

import datetime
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


def generate_token(user_info: UserInfo, expires_in: int = 3600) -> str:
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
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> UserInfo:
    """Decode and validate a JWT token, returning UserInfo."""
    try:
        payload = jwt.decode(
            token, JWT_SECRET, algorithms=["HS256"],
            audience=AUDIENCE, issuer=ISSUER,
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.JWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}")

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
    )
    # Ensure user has admin on their own workspace
    user_ws = user_info.get_workspace()
    user_info.scope.workspaces[user_ws] = UserPermission.admin
    return user_info


def parse_token(authorization: str) -> UserInfo:
    """Parse Bearer token or raw token string."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization required")

    token = authorization
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if not token:
        raise HTTPException(status_code=401, detail="Token not found")

    # Check admin token
    if ADMIN_TOKEN and token == ADMIN_TOKEN:
        return UserInfo(
            id="admin",
            is_anonymous=False,
            roles=["admin"],
            scope=create_scope(workspaces="*#a"),
        )

    return decode_token(token)


# FastAPI dependency
_security = HTTPBearer(auto_error=False)


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> UserInfo:
    """FastAPI dependency: extract UserInfo from request."""
    token = None
    if credentials:
        token = credentials.credentials
    else:
        # Check query param
        token = request.query_params.get("token")
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return parse_token(token)


async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> Optional[UserInfo]:
    """FastAPI dependency: extract UserInfo or None if not authenticated."""
    token = None
    if credentials:
        token = credentials.credentials
    else:
        token = request.query_params.get("token")
    if not token:
        return None
    try:
        return parse_token(token)
    except HTTPException:
        return None
