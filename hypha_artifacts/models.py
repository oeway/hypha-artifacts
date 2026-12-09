"""Core data models ported from hypha.core."""

from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, PrivateAttr


class UserPermission(str, Enum):
    """Workspace permission levels."""
    read = "r"
    read_write = "rw"
    admin = "a"


class ScopeInfo(BaseModel):
    """Token scope — workspaces, client ID, extra scopes."""
    model_config = ConfigDict(extra="allow")

    current_workspace: Optional[str] = None
    workspaces: Optional[Dict[str, UserPermission]] = {}
    client_id: Optional[str] = None
    extra_scopes: Optional[List[str]] = []

    def is_specialized(self) -> bool:
        return bool(self.get_specialized_scopes())

    def get_specialized_scopes(self) -> List[str]:
        if not self.extra_scopes:
            return []
        return [s for s in self.extra_scopes if ":" in s]

    def has_scope(self, required_scope: str) -> bool:
        return required_scope in (self.extra_scopes or [])

    def has_scope_prefix(self, prefix: str) -> bool:
        for scope in (self.extra_scopes or []):
            if scope.startswith(prefix):
                return True
        return False

    def get_scope_with_prefix(self, prefix: str) -> Optional[str]:
        for scope in (self.extra_scopes or []):
            if scope.startswith(prefix):
                return scope
        return None


class UserInfo(BaseModel):
    """User context extracted from JWT token."""
    id: str
    roles: List[str]
    is_anonymous: bool
    scope: Optional[ScopeInfo] = None
    email: Optional[str] = None
    parent: Optional[str] = None
    expires_at: Optional[float] = None
    current_workspace: Optional[str] = None
    # Hypha-mesh org slugs attested for this user (matched as ``org:<slug>`` principals).
    orgs: List[str] = []
    # Extra principal ids (e.g. legacy hypha ``github|123``) matched in config.permissions.
    aliases: List[str] = []
    # True for tokens minted via /auth/token by a non-admin: they carry EXACTLY their workspace
    # grants and are NOT matched by the owner's user-id/alias/org principals on artifacts.
    delegated: bool = False
    # id of a delegated key (its registry record); None for every other credential
    key_id: Optional[str] = None
    _metadata: Dict[str, Any] = PrivateAttr(default_factory=dict)

    def get_workspace(self) -> str:
        return f"ws-user-{self.id}"

    def get_effective_user_id(self) -> str:
        return self.parent if self.parent else self.id

    def get_metadata(self, key=None):
        if key:
            return self._metadata.get(key)
        return self._metadata

    def set_metadata(self, key, value):
        self._metadata[key] = value

    def get_permission(self, workspace: str) -> Optional[UserPermission]:
        if not self.scope:
            return None
        if self.scope.workspaces.get("*"):
            return self.scope.workspaces["*"]
        return self.scope.workspaces.get(workspace, None)

    def check_permission(self, workspace: str, minimal_permission: UserPermission) -> bool:
        permission = self.get_permission(workspace)
        if not permission:
            return False
        if minimal_permission == UserPermission.read:
            return permission in [UserPermission.read, UserPermission.read_write, UserPermission.admin]
        elif minimal_permission == UserPermission.read_write:
            return permission in [UserPermission.read_write, UserPermission.admin]
        elif minimal_permission == UserPermission.admin:
            return permission == UserPermission.admin
        return False

    def is_specialized_token(self) -> bool:
        return self.scope is not None and self.scope.is_specialized()

    def has_scope(self, required_scope: str) -> bool:
        return self.scope is not None and self.scope.has_scope(required_scope)


def anonymous_user() -> "UserInfo":
    """The identity used when a request carries no credential. Holds NO workspace rights:
    it can only reach artifacts whose config.permissions grant ``*``."""
    return UserInfo(id="anonymous", is_anonymous=True, roles=["anonymous"],
                    scope=ScopeInfo(workspaces={}, extra_scopes=[]))
