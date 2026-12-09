"""Artifact controller — CRUD, staging, versioning, permissions."""

import asyncio
import logging
import math
import re
import time
import json
from typing import Any, Dict, List, Optional, Union

import uuid_utils as uuid
from botocore.exceptions import ClientError
from sqlalchemy import Column, Float, JSON, String, UniqueConstraint, Index, select, and_, or_, update, text, cast
from sqlalchemy.sql import func
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel, Field, Relationship

from hypha_artifacts.models import UserInfo, UserPermission, anonymous_user
from hypha_artifacts.s3 import S3Controller

logger = logging.getLogger("hypha_artifacts.artifact")


# ─── SQLModel ─────────────────────────────────────────────────────────────────

class ArtifactModel(SQLModel, table=True):
    __tablename__ = "artifacts"

    id: str = Field(default_factory=lambda: str(uuid.uuid7()), primary_key=True)
    type: Optional[str] = Field(default=None)
    workspace: str = Field(index=True)
    parent_id: Optional[str] = Field(default=None, foreign_key="artifacts.id")
    alias: Optional[str] = Field(default=None)
    manifest: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    staging: Optional[Union[dict, list]] = Field(default=None, sa_column=Column(JSON, nullable=True))
    download_count: float = Field(default=0.0)
    view_count: float = Field(default=0.0)
    file_count: int = Field(default=0)
    created_at: int = Field()
    created_by: Optional[str] = Field(default=None)
    last_modified: int = Field()
    versions: Optional[list] = Field(default=None, sa_column=Column(JSON, nullable=True))
    config: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    secrets: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))

    parent: Optional["ArtifactModel"] = Relationship(
        back_populates="children",
        sa_relationship_kwargs={"remote_side": "ArtifactModel.id"},
    )
    children: List["ArtifactModel"] = Relationship(back_populates="parent")

    # NOTE: The old UniqueConstraint("workspace", "alias") has been removed.
    # Scope-aware uniqueness is enforced via an expression-based unique index:
    #   CREATE UNIQUE INDEX idx_unique_ws_scope_alias
    #   ON artifacts (workspace, COALESCE(config->>'scope', ''), alias)
    # This is created in database.py init().


# config keys only an owner ("*" on the artifact/parent, or workspace admin) may change
PROTECTED_CONFIG_KEYS = {"permissions", "scope", "storage"}
MAX_ZIP_MEMBERS = 100000       # per zip download
MAX_PARENT_DEPTH = 64          # max collection nesting
MAX_DELETE_SUBTREE = 10000      # artifacts per delete call (bounded transaction)
MAX_PRESIGN_EXPIRES = 3600 * 24  # presigned URLs are bearer capabilities: keep them short
MAX_ARTIFACT_ALIAS_LENGTH = 64  # same bound as hypha (applies to NEW aliases only)
_ALIAS_RE = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_.\-]*$")


def _cap_org_grant(grant):
    """An org principal can never confer more than read-write (no admin/delete-all via org)."""
    allowed = set(PERMISSION_MAP["rw"])
    if isinstance(grant, (list, tuple)):
        return [op for op in grant if op in allowed]
    return "rw" if grant in ("*", "rw+") else grant


def model_to_dict(model):
    return {col.name: getattr(model, col.name) for col in model.__table__.columns}


def make_json_safe(data):
    if isinstance(data, dict):
        return {k: make_json_safe(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [make_json_safe(v) for v in data]
    elif data == float("inf"):
        return "Infinity"
    elif data == float("-inf"):
        return "-Infinity"
    elif isinstance(data, float) and math.isnan(data):
        return "NaN"
    return data


# ─── Permission expansion (ported from hypha) ────────────────────────────────

_R = ["read", "get_file", "list_files", "list", "search_vectors", "get_vector"]
_RW = _R + ["put_file", "list_vectors", "add_vectors", "remove_vectors", "edit", "commit", "remove_file",
            "set_secret", "set_download_weight", "discard_changes", "draft", "attach", "detach", "mutate",
            "get_status"]
# Same codes and meanings as hypha's artifact manager (plus our secret/download-weight ops), so
# permissions already stored in the shared database keep their meaning.
PERMISSION_MAP = {
    "n": [],
    "l": ["list"],
    "l+": ["list", "draft"],
    "lv": ["list", "list_vectors"],
    "lv+": ["list", "list_vectors", "draft", "attach", "add_vectors"],
    "lf": ["list", "list_files"],
    "lf+": ["list", "list_files", "draft", "attach", "put_file"],
    "r": list(_R),
    "r+": _R + ["put_file", "draft", "attach", "add_vectors"],
    "rw": list(_RW),
    # rd+: may edit/stage a draft but NOT commit (bioimage.io contributors)
    "rd+": [op for op in _RW if op not in ("commit", "attach", "detach", "mutate", "set_secret")],
    "rw+": list(_RW),
    "*": _RW + ["get_secret", "delete", "reset_stats", "publish", "create"],
}
KNOWN_OPERATIONS = frozenset(op for ops in PERMISSION_MAP.values() for op in ops)


def expand_permission(perm) -> List[str]:
    """Permission code or explicit operation list → allowed operations (hypha semantics).

    Unknown codes grant NOTHING (they used to grant an operation of the same name). Explicit
    lists and composites like "draft+attach" are honoured for known operation names only.
    """
    if isinstance(perm, str):
        if perm in PERMISSION_MAP:
            return PERMISSION_MAP[perm]
        if "+" in perm:
            return [op for op in perm.split("+") if op in KNOWN_OPERATIONS]
        return []
    if isinstance(perm, (list, tuple)):
        return [op for op in perm if isinstance(op, str) and op in KNOWN_OPERATIONS]
    return []


# ─── Operation → workspace permission mapping ────────────────────────────────

OPERATION_WS_MAP = {
    "list": UserPermission.read,
    "read": UserPermission.read,
    "get_vector": UserPermission.read,
    "get_file": UserPermission.read,
    "list_files": UserPermission.read,
    "list_vectors": UserPermission.read,
    "search_vectors": UserPermission.read,
    "create": UserPermission.read_write,
    "draft": UserPermission.read_write,
    "attach": UserPermission.read_write,
    "detach": UserPermission.read_write,
    "edit": UserPermission.read_write,
    "commit": UserPermission.read_write,
    "add_vectors": UserPermission.read_write,
    "put_file": UserPermission.read_write,
    "remove_vectors": UserPermission.read_write,
    "remove_file": UserPermission.read_write,
    "discard_changes": UserPermission.read_write,
    "set_secret": UserPermission.read_write,
    "delete": UserPermission.admin,
    "reset_stats": UserPermission.admin,
    "publish": UserPermission.admin,
    "get_secret": UserPermission.admin,
}


# ─── Staging helpers ──────────────────────────────────────────────────────────

def convert_legacy_staging(staging):
    if staging is None:
        return None
    if isinstance(staging, dict):
        return staging
    if isinstance(staging, list):
        new = {"files": []}
        for item in staging:
            if isinstance(item, dict) and "_intent" in item:
                new["_intent"] = item["_intent"]
            else:
                new["files"].append(item)
        return new
    return staging


_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


def validate_branch(name) -> str:
    """git check-ref-format rules (subset) — branch names flow into S3 keys and refs/heads/*."""
    if not isinstance(name, str) or not _GIT_REF_RE.match(name):
        raise ValueError(f"Invalid branch name: {name!r}")
    if (".." in name or "//" in name or name.endswith(("/", ".", ".lock")) or "/." in name
            or "@{" in name or name in ("HEAD", "stage", "latest")):
        raise ValueError(f"Invalid branch name: {name!r}")
    return name


def validate_git_path(path) -> str:
    from hypha_artifacts.s3 import S3Controller
    S3Controller._validate_file_path(path)
    if any(seg in (".git",) for seg in path.split("/")):
        raise ValueError("Invalid file path: '.git' is reserved")
    return path


def _check_weight(w) -> float:
    try:
        w = float(w)
    except (TypeError, ValueError):
        raise ValueError("download_weight must be a number")
    if not (0 <= w <= 1e6):
        raise ValueError("download_weight must be between 0 and 1e6")
    return w


_ORDER_FIELDS = {"created_at", "last_modified", "download_count", "view_count", "alias", "type"}


def _order_clause(order_by: Optional[str]):
    """hypha order_by: "<field>[<|>]" (">" or no suffix = descending, "<" = ascending).
    Always adds a unique tie-breaker so offset pages are stable (created_at is in seconds)."""
    field, desc = "created_at", True
    if order_by:
        ob = str(order_by).strip()
        if ob.endswith("<"):
            field, desc = ob[:-1], False
        elif ob.endswith(">"):
            field, desc = ob[:-1], True
        else:
            field = ob
        if field not in _ORDER_FIELDS:
            raise ValueError(f"order_by must be one of {sorted(_ORDER_FIELDS)} with optional < or >")
    col = getattr(ArtifactModel, field)
    return (col.desc() if desc else col.asc(), ArtifactModel.id.desc() if desc else ArtifactModel.id.asc())


def _norm_stage(stage) -> str:
    """hypha's stage argument → "committed" | "stage" | "all"."""
    if stage is None or stage is False or str(stage).lower() in ("false", "0", ""):
        return "committed"
    if stage is True or str(stage).lower() in ("true", "1", "stage"):
        return "stage"
    if str(stage).lower() == "all":
        return "all"
    raise ValueError("stage must be true, false or 'all'")


def _encode_cursor(start_after: str) -> str:
    import base64
    return base64.urlsafe_b64encode(start_after.encode("utf-8")).decode().rstrip("=")


def _decode_cursor(cursor: str) -> str:
    import base64
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        out = raw.decode("utf-8")
        if not out:
            raise ValueError
        return out
    except Exception:
        raise ValueError("Invalid cursor")


def _sha_str(sha) -> str:
    """Git object id as 40-char hex (dulwich ids are already-hex bytes; raw digests are 20 bytes)."""
    if isinstance(sha, bytes):
        return sha.hex() if len(sha) == 20 else sha.decode("ascii")
    return str(sha)


def _committed_index(i: int, versions: list) -> int:
    """Explicit indices address COMMITTED versions only — index len(versions) is the staged
    new-version folder, which must be requested as version="stage" (editor-only)."""
    if i < 0 or (i >= len(versions) and not (i == 0 and not versions)):
        raise ValueError(f"Artifact version index {i} does not exist.")
    return i


def get_version_index(artifact, version):
    """Get the version index based on the version string.

    Resolution rules:
    - None → latest committed version index
    - "latest" → latest committed version index
    - "stage" → depends on staging intent: new_version → next index, else current
    - named string → linear scan of versions list
    - numeric string → parsed as int
    - int → used directly
    """
    versions = artifact.versions or []
    if version is None or version == "latest":
        return max(0, len(versions) - 1)
    elif version == "stage":
        if artifact.staging is not None:
            staging = convert_legacy_staging(artifact.staging)
            if isinstance(staging, dict) and staging.get("_intent") == "new_version":
                return len(versions)
            else:
                return max(0, len(versions) - 1)
        else:
            return max(0, len(versions) - 1)
    elif isinstance(version, str):
        for i, v in enumerate(versions):
            if v.get("version") == version:
                return i
        if version.isdigit():
            return _committed_index(int(version), versions)
        raise ValueError(f"Artifact version '{version}' does not exist.")
    elif isinstance(version, int):
        return _committed_index(version, versions)
    else:
        raise ValueError("Version must be a string or an integer.")


# ─── Controller ───────────────────────────────────────────────────────────────

class ArtifactController:
    """CRUD operations for artifacts, backed by PostgreSQL + S3."""

    def __init__(
        self,
        session_factory: async_sessionmaker,
        s3: S3Controller,
        custom_s3_endpoint_allowlist: Optional[List[str]] = None,
    ):
        self.session_factory = session_factory
        self.s3 = s3
        # Hosts an artifact's own S3_* secrets may point at. Anything else is refused: the
        # secrets are writable by any rw user, so an open endpoint would be an SSRF primitive.
        self._custom_s3_hosts = {h.strip().lower() for h in (custom_s3_endpoint_allowlist or []) if h.strip()}
        self._custom_s3_cache: Dict[tuple, S3Controller] = {}

    # ── Visibility (list/search) ─────────────────────────────────────────

    MAX_LIST_LIMIT = 1000

    @staticmethod
    def _principals(user_info: UserInfo) -> List[str]:
        """config.permissions keys that apply to this caller (besides workspace grants)."""
        principals = ["*"]
        if not user_info.is_anonymous:
            principals += ["@"]
            if not user_info.delegated:
                principals += [user_info.id, *(user_info.aliases or [])]
                principals += [f"org:{o}" for o in (user_info.orgs or [])]
        return principals

    def _visibility_condition(self, user_info: UserInfo, workspace: Optional[str] = None,
                              include_parent: bool = True):
        """SQL predicate: rows the caller may LIST. None = no restriction (all visible).

        Visible if the caller can read the row's workspace, or the row (or its parent)
        grants one of the caller's principals anything but "n" — same principals as
        _check_permissions. Never-committed drafts additionally need write access, see
        _draft_condition.
        """
        from sqlalchemy import bindparam
        ws_perms = (user_info.scope.workspaces if user_info.scope else {}) or {}
        if "*" in ws_perms:
            return None
        readable = [w for w, p in ws_perms.items() if p is not None]
        if workspace is not None and workspace in readable:
            return None
        ors = []
        if readable:
            ors.append(ArtifactModel.workspace.in_(readable))
        for principal in self._principals(user_info):
            own = "COALESCE(artifacts.config->'permissions'->>:vp, 'n') <> 'n'"
            if include_parent:
                sql = (f"({own} OR COALESCE((SELECT pa.config->'permissions'->>:vp FROM artifacts pa "
                       "WHERE pa.id = artifacts.parent_id), 'n') <> 'n')")
            else:  # top-level rows have no parent: skip the per-row correlated subquery
                sql = f"({own})"
            ors.append(text(sql).bindparams(bindparam("vp", principal, unique=True)))
        return or_(*ors)

    def _draft_condition(self, user_info: UserInfo, workspace: Optional[str] = None):
        """Hide never-committed drafts unless the caller can write the workspace."""
        ws_perms = (user_info.scope.workspaces if user_info.scope else {}) or {}
        if "*" in ws_perms:
            return None
        writable = [w for w, p in ws_perms.items() if p in (UserPermission.read_write, UserPermission.admin)]
        if workspace is not None and workspace in writable:
            return None
        committed = text("COALESCE(json_array_length(artifacts.versions), 0) > 0")
        if writable:
            return or_(committed, ArtifactModel.workspace.in_(writable))
        return committed

    # ── Per-artifact storage (hypha-compatible) ──────────────────────────

    def _s3_for(self, artifact, parent=None) -> S3Controller:
        """Storage for an artifact — mirrors hypha ``_get_s3_config``.

        Parent secrets are merged with (and overridden by) the artifact's own. If both
        S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY are present the artifact lives on that
        S3 (keys under S3_PREFIX, default ''); otherwise the default workspace layout.
        """
        secrets: Dict[str, Any] = {}
        if parent is not None and parent.secrets:
            secrets.update(parent.secrets)
        if artifact is not None and artifact.secrets:
            secrets.update(artifact.secrets)
        key_id = secrets.get("S3_ACCESS_KEY_ID")
        secret = secrets.get("S3_SECRET_ACCESS_KEY")
        if not key_id or not secret:
            return self.s3
        endpoint = secrets.get("S3_ENDPOINT_URL") or self.s3.config.endpoint_url
        from urllib.parse import urlparse
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower()
        if endpoint != self.s3.config.endpoint_url and (
            parsed.scheme != "https" or host not in self._custom_s3_hosts
        ):
            raise PermissionError(
                f"Artifact storage endpoint '{host or endpoint}' is not in the allowed custom S3 hosts"
            )
        cfg = (endpoint, key_id, secret, secrets.get("S3_REGION_NAME") or "us-east-1",
               secrets.get("S3_BUCKET") or self.s3.config.bucket, secrets.get("S3_PREFIX") or "",
               secrets.get("S3_PUBLIC_ENDPOINT_URL"))
        ctl = self._custom_s3_cache.get(cfg)
        if ctl is None:
            from hypha_artifacts.s3 import S3Config
            ctl = S3Controller(S3Config(
                endpoint_url=cfg[0], access_key_id=cfg[1], secret_access_key=cfg[2],
                region_name=cfg[3], bucket=cfg[4], key_prefix=cfg[5], public_endpoint_url=cfg[6],
            ))
            self._custom_s3_cache[cfg] = ctl
        return ctl

    @staticmethod
    def _is_inplace_staging(artifact) -> bool:
        """Staged edit that writes onto the committed version (edit_version intent)."""
        staging = convert_legacy_staging(artifact.staging) if artifact.staging is not None else None
        return bool(artifact.versions) and isinstance(staging, dict) and staging.get("_intent") != "new_version"

    async def _staged_write_index(self, artifact, parent, file_path: str, record: bool = True,
                                  size: Optional[int] = None, backup: bool = True,
                                  download_weight: Optional[float] = None) -> int:
        """Version index for a write; for staged artifacts records the file in staging and,
        for in-place edits, backs up the committed bytes first (so discard can restore)."""
        if not artifact.staging:
            return get_version_index(artifact, None)
        if record:
            staging = convert_legacy_staging(artifact.staging) or {"files": [], "_intent": "new_version"}
            files = [f for f in staging.get("files", []) if f.get("path") != file_path]
            entry = {"path": file_path}
            if size is not None:
                entry["size"] = size
            if download_weight is not None:
                entry["download_weight"] = _check_weight(download_weight)
            files.append(entry)
            staging["files"] = files
            artifact.staging = staging
            flag_modified(artifact, "staging")
        index = get_version_index(artifact, "stage")
        if backup and self._is_inplace_staging(artifact):
            await self._s3_for(artifact, parent).backup_for_inplace_edit(
                artifact.workspace, artifact.id, index, file_path)
        return index

    @staticmethod
    def _guard_storage_secrets(user_info: UserInfo, secrets: Optional[Dict[str, Any]]):
        """S3_* secrets re-point an artifact's storage (and its children's, which inherit
        them with the parent's credentials). Only operators may set them — otherwise the
        owner of any child could set S3_PREFIX/S3_BUCKET and reach anywhere in that bucket."""
        if secrets and "admin" not in (user_info.roles or []):
            bad = sorted(k for k in secrets if str(k).upper().startswith("S3_"))
            if bad:
                raise PermissionError(f"Only operators may set storage secrets: {bad}")

    @staticmethod
    async def _count_download(session, artifact, file_path: str):
        """download_count += the file's download weight (1 when no weights are configured)."""
        weights = (artifact.config or {}).get("download_weights") or {}
        weight = weights.get(file_path, 0) or 0
        increment = weight if weight > 0 else (1 if not weights else 0)
        if increment > 0:
            await session.execute(
                update(ArtifactModel).where(ArtifactModel.id == artifact.id)
                .values(download_count=ArtifactModel.download_count + increment))

    async def _require_file(self, artifact, parent, version_index: int, file_path: str):
        """KeyError (-> 404) unless the file exists in that version."""
        try:
            await self._s3_for(artifact, parent).head_file(artifact.workspace, artifact.id, version_index, file_path)
        except ClientError:
            raise KeyError(f"File '{file_path}' not found in '{artifact.workspace}/{artifact.alias}'.")

    def _require_default_storage(self, artifact, parent=None):
        if self._s3_for(artifact, parent) is not self.s3:
            raise ValueError("This operation is not supported for artifacts on a custom S3 storage")

    # ── Token scope helpers ──────────────────────────────────────────────

    def _get_token_scope(self, user_info: UserInfo) -> Optional[str]:
        """Extract the artifact scope from token's extra_scopes.

        Scoped tokens contain specialized extra_scopes like 'rooms:lab' or
        'agents:atlas'.  These are opaque strings — the artifact manager does
        not interpret them beyond exact-match enforcement.

        Returns the first specialized scope (contains ':') or None.
        """
        if not user_info or not user_info.scope:
            return None
        scopes = user_info.scope.get_specialized_scopes()
        return scopes[0] if scopes else None

    def _enforce_scope(self, artifact, user_info: UserInfo) -> None:
        """Raise PermissionError if the token's scope doesn't match the artifact's scope.

        Rules:
        - Admin tokens (no specialized scope) can access any artifact.
        - Scoped tokens can only access artifacts whose config.scope matches.
        - Artifacts with no scope are accessible by any token in the workspace.
        """
        token_scope = self._get_token_scope(user_info)
        if not token_scope:
            return  # admin / unscoped token — full workspace access
        artifact_scope = (artifact.config or {}).get("scope")
        if artifact_scope and artifact_scope != token_scope:
            raise PermissionError(
                f"Token scope '{token_scope}' cannot access artifact with scope '{artifact_scope}'."
            )
        # If artifact has no scope, allow access (legacy / user-level artifacts)

    def _apply_scope_filter(self, conditions: list, user_info: Optional[UserInfo]) -> None:
        """Add a scope filter to query conditions based on token's scope.

        Scoped tokens only see artifacts matching their scope.
        Admin tokens see everything (no filter added).
        """
        if not user_info:
            return
        token_scope = self._get_token_scope(user_info)
        if token_scope:
            conditions.append(
                text("config->>'scope' = :scope_val").bindparams(scope_val=token_scope)
            )

    async def _get_session(self) -> AsyncSession:
        return self.session_factory()

    def _artifact_id_cond(self, artifact_id: str, scope: Optional[str] = None):
        """Build a condition to find an artifact by ID.

        If scope is provided, restrict lookup to artifacts with that scope.
        This is needed for scope-aware uniqueness (same alias, different scopes).
        """
        if "/" in artifact_id:
            parts = artifact_id.split("/")
            assert len(parts) == 2, "artifact_id must be workspace/alias"
            cond = and_(ArtifactModel.workspace == parts[0], ArtifactModel.alias == parts[1])
            if scope is not None:
                cond = and_(cond, text("config->>'scope' = :scope_val").bindparams(scope_val=scope))
            return cond
        return ArtifactModel.id == artifact_id

    async def _get_artifact(self, session: AsyncSession, artifact_id: str, scope: Optional[str] = None,
                            for_update: bool = False) -> ArtifactModel:
        q = (select(ArtifactModel).where(self._artifact_id_cond(artifact_id, scope))
             .order_by(ArtifactModel.last_modified.desc()).limit(1))
        if for_update:
            # serialize read-modify-write of the staging JSON / counters across requests
            q = q.with_for_update()
        result = await session.execute(q)
        artifact = result.scalar_one_or_none()
        if not artifact:
            raise KeyError(f"Artifact '{artifact_id}' not found.")
        return artifact

    async def _get_artifact_with_parent(self, session, artifact_id, for_update: bool = False):
        artifact = await self._get_artifact(session, artifact_id, for_update=for_update)
        parent = None
        if artifact.parent_id:
            result = await session.execute(
                select(ArtifactModel).where(ArtifactModel.id == artifact.parent_id)
            )
            parent = result.scalar_one_or_none()
        return artifact, parent

    def _check_permissions(self, artifact, user_info: UserInfo, operation: str) -> bool:
        """Check artifact-level permissions."""
        permissions = (artifact.config or {}).get("permissions", {})
        # User ID check (plus linked legacy ids, e.g. a mesh user's old hypha id). Delegated
        # tokens skip identity principals: a "read-only agent key" must not inherit the "*"
        # its owner holds on every artifact the owner created.
        identity = [] if user_info.delegated else [user_info.id, *(user_info.aliases or [])]
        for principal in identity:
            if principal in permissions:
                if operation in expand_permission(permissions[principal]):
                    return True
        # Org principals ``org:<slug>`` (hypha-mesh semantics: cross-workspace, capped at rw)
        if not user_info.is_anonymous and not user_info.delegated:
            for org in user_info.orgs or []:
                grant = permissions.get(f"org:{org}")
                if grant and operation in expand_permission(_cap_org_grant(grant)):
                    return True
        # Authenticated users
        if not user_info.is_anonymous and "@" in permissions:
            if operation in expand_permission(permissions["@"]):
                return True
        # Global
        if "*" in permissions:
            if operation in expand_permission(permissions["*"]):
                return True
        return False

    def _has_permission(self, artifact, parent, user_info, operation) -> bool:
        try:
            self._check_permission_or_raise(artifact, parent, user_info, operation)
            return True
        except PermissionError:
            return False

    def _check_permission_or_raise(self, artifact, parent, user_info, operation):
        """Check permission on artifact, parent, or workspace — raise if denied.

        Also enforces token scope: scoped tokens can only access artifacts
        whose config.scope matches the token's specialized scope.
        """
        # Scope enforcement first — even if artifact-level permissions allow it,
        # a scoped token must not escape its scope.
        self._enforce_scope(artifact, user_info)

        if self._check_permissions(artifact, user_info, operation):
            return
        if parent and self._check_permissions(parent, user_info, operation):
            return
        ws_perm = OPERATION_WS_MAP.get(operation, UserPermission.read_write)
        if user_info.check_permission(artifact.workspace, ws_perm):
            return
        raise PermissionError(f"No '{operation}' permission on '{artifact.workspace}/{artifact.alias}'.")

    def _generate_artifact_data(self, artifact, parent=None, viewer: Optional[UserInfo] = None):
        """Public representation. With ``viewer``, staging details (the unpublished file list
        and intent) are shown only if the viewer may edit the artifact."""
        data = model_to_dict(artifact)
        if viewer is not None and data.get("staging") and not self._has_permission(artifact, parent, viewer, "edit"):
            data["staging"] = None
        data["id"] = f"{artifact.workspace}/{artifact.alias}"
        data["_id"] = artifact.id
        data.pop("secrets", None)
        if parent:
            data["parent_id"] = f"{parent.workspace}/{parent.alias}"
        # Expand staging for API response
        if data.get("staging") and isinstance(data["staging"], dict):
            s = data["staging"]
            files = s.get("files", [])
            if s.get("_intent"):
                files = files + [{"_intent": s["_intent"]}]
            data["staging"] = files if files else None
        return data

    # ── Manifest filter helpers ──────────────────────────────────────────

    @staticmethod
    def _sanitize_key(key: str) -> str:
        """Sanitize manifest key to prevent SQL injection. Only allow alphanumeric + underscore + hyphen + dot."""
        import re as _re
        if not _re.match(r'^[a-zA-Z0-9_.\-]+$', key):
            raise ValueError(f"Invalid manifest filter key: {key}")
        return key

    def _build_manifest_condition(self, key, operator, value):
        """Build SQL condition for a manifest field using parameterized queries.

        Bind names are made unique per condition (``bindparam(..., unique=True)``) so that
        several filters in one query never collide on ``:key`` / ``:val``.
        """
        from sqlalchemy import bindparam

        key = self._sanitize_key(key)
        k = bindparam("key", key, unique=True)

        def cond(sql, **vals):
            params = [k] + [bindparam(n, v, unique=True) for n, v in vals.items()]
            return text(sql).bindparams(*params)

        if operator == "$like":
            pattern = value.replace('*', '%') if isinstance(value, str) else str(value)
            return cond("manifest->>:key ILIKE :val", val=pattern)
        elif operator == "$in":
            if not isinstance(value, list) or len(value) > 100:
                raise ValueError("$in filter must be a list with max 100 items")
            return cond("manifest->>:key = ANY(:vals)", vals=[str(v) for v in value])
        elif operator == "$all":
            if not isinstance(value, list) or len(value) > 100:
                raise ValueError("$all filter must be a list with max 100 items")
            return cond("CAST(manifest->:key AS jsonb) @> CAST(:val AS jsonb)", val=json.dumps(value))
        else:  # exact match
            if isinstance(value, str) and "*" in value:
                return cond("manifest->>:key ILIKE :val", val=value.replace('*', '%'))
            return cond("manifest->>:key = :val", val=str(value))

    def _process_manifest_filter(self, manifest_filter, _depth: int = 0):
        """Process manifest filter with logical operators ($and, $or, $like, $in, $all)."""
        if not isinstance(manifest_filter, dict):
            return None
        if _depth > 4 or len(manifest_filter) > 50:
            raise ValueError("Manifest filter too deep or too large")
        conditions = []
        for key, value in manifest_filter.items():
            if key in ("$and", "$or") and (not isinstance(value, list) or len(value) > 50):
                raise ValueError(f"{key} must be a list of at most 50 filters")
            if key == "$and":
                and_conditions = [self._process_manifest_filter(c, _depth + 1) for c in value]
                conditions.append(and_(*[c for c in and_conditions if c is not None]))
            elif key == "$or":
                or_conditions = [self._process_manifest_filter(c, _depth + 1) for c in value]
                conditions.append(or_(*[c for c in or_conditions if c is not None]))
            elif isinstance(value, dict):
                for op, op_value in value.items():
                    if op in ("$like", "$in", "$all"):
                        conditions.append(self._build_manifest_condition(key, op, op_value))
            else:
                if isinstance(value, list):
                    conditions.append(self._build_manifest_condition(key, "$all", value))
                elif isinstance(value, str) and "*" in value:
                    conditions.append(self._build_manifest_condition(key, "$like", value))
                else:
                    conditions.append(self._build_manifest_condition(key, "=", value))
        if len(conditions) == 1:
            return conditions[0]
        elif len(conditions) > 1:
            return and_(*conditions)
        return None

    def _apply_filters(self, conditions, filters):
        """Apply filter dict to query conditions."""
        if not filters:
            return
        for key, value in filters.items():
            if key in ("type", "workspace", "created_by", "scope") and not isinstance(value, str):
                raise ValueError(f"filter '{key}' must be a string")
            if key == "manifest":
                cond = self._process_manifest_filter(value)
                if cond is not None:
                    conditions.append(cond)
            elif key == "type":
                conditions.append(ArtifactModel.type == value)
            elif key == "workspace":
                conditions.append(ArtifactModel.workspace == value)
            elif key == "created_by":
                conditions.append(ArtifactModel.created_by == value)
            elif key == "scope":
                conditions.append(
                    text("config->>'scope' = :scope_filter").bindparams(scope_filter=value)
                )
            elif key in ("download_count", "view_count"):
                col = ArtifactModel.download_count if key == "download_count" else ArtifactModel.view_count

                def _num(v):
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        raise ValueError(f"{key} filter values must be numbers")
                    return v
                if isinstance(value, dict):
                    value = {k: _num(v) for k, v in value.items()}
                    if "$gt" in value:
                        conditions.append(col > value["$gt"])
                    if "$gte" in value:
                        conditions.append(col >= value["$gte"])
                    if "$lt" in value:
                        conditions.append(col < value["$lt"])
                    if "$lte" in value:
                        conditions.append(col <= value["$lte"])
                elif isinstance(value, list) and len(value) == 2:
                    conditions.append(col >= _num(value[0]))
                    conditions.append(col <= _num(value[1]))
                else:
                    conditions.append(col == _num(value))

    async def alias_of(self, internal_id: str) -> Optional[tuple]:
        """(workspace, alias) of an artifact by internal id, or None. Callers must still
        permission-check the artifact before revealing anything about it."""
        session = await self._get_session()
        try:
            async with session.begin():
                row = (await session.execute(
                    select(ArtifactModel.workspace, ArtifactModel.alias).where(ArtifactModel.id == internal_id)
                )).first()
        finally:
            await session.close()
        return (row[0], row[1]) if row else None

    def _resolve_artifact_id(self, artifact_id: str, workspace: str) -> str:
        if "/" in artifact_id:
            return artifact_id
        return f"{workspace}/{artifact_id}"

    # ── CREATE ────────────────────────────────────────────────────────────

    async def _unique_alias_from_template(self, session, workspace, pattern, id_parts, extra, rounds=10):
        import random
        names = re.findall(r"\{(\w+)\}", pattern)
        parts = {**id_parts, **extra}
        for _ in range(rounds):
            candidates = set()
            for _ in range(10):
                a = pattern
                for n in names:
                    v = parts.get(n)
                    # an unknown placeholder gets a short random token (a full uuid per
                    # placeholder would overflow the alias length limit)
                    v = random.choice(v) if isinstance(v, list) and v else (str(v) if v not in (None, [], "") else uuid.uuid4().hex[:8])
                    a = a.replace("{" + n + "}", v)
                candidates.add(a)
            taken = set((await session.execute(
                select(ArtifactModel.alias).where(and_(ArtifactModel.workspace == workspace,
                                                       ArtifactModel.alias.in_(list(candidates))))
            )).scalars().all())
            free = sorted(candidates - taken)
            if free:
                return random.choice(free)
        raise ValueError("Could not generate a unique alias from the pattern; add more id_parts")

    async def create(
        self,
        user_info: UserInfo,
        workspace: str,
        *,
        alias: Optional[str] = None,
        parent_id: Optional[str] = None,
        manifest: Optional[Dict[str, Any]] = None,
        type: str = "generic",
        config: Optional[Dict[str, Any]] = None,
        secrets: Optional[Dict[str, str]] = None,
        version: Optional[str] = None,
        stage: bool = False,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """Create a new artifact."""
        self._guard_storage_secrets(user_info, secrets)
        if not manifest:
            raise ValueError("Manifest must be provided.")
        manifest = make_json_safe(manifest)
        config = make_json_safe(config) if config else {}

        # Force-set scope from token — token scope takes priority over client input
        token_scope = self._get_token_scope(user_info)
        if token_scope:
            config["scope"] = token_scope

        session = await self._get_session()
        try:
            async with session.begin():
                parent_artifact = None
                if parent_id:
                    parent_id_full = self._resolve_artifact_id(parent_id, workspace)
                    parent_artifact, grandparent = await self._get_artifact_with_parent(session, parent_id_full)
                    # Adding a child to a collection needs "attach" (or "draft" for staged
                    # children) on that collection — r+/rw/* grant it, r does not.
                    self._check_permission_or_raise(
                        parent_artifact, grandparent, user_info, "draft" if stage else "attach"
                    )
                    parent_id_db = parent_artifact.id
                    workspace = parent_artifact.workspace
                else:
                    parent_id_db = None
                    if not user_info.check_permission(workspace, UserPermission.read_write):
                        raise PermissionError(f"No write permission in workspace '{workspace}'.")

                # Alias generation (hypha-compatible templates: "{animal_adjective}-{animal}",
                # "{uuid}", … filled from the parent's config.id_parts + uuid/timestamp/user_id)
                if alias is not None and "{" in alias and "}" in alias:
                    id_parts = dict((parent_artifact.config or {}).get("id_parts", {})) if parent_artifact else {}
                    alias = await self._unique_alias_from_template(
                        session, workspace, alias, id_parts,
                        {"uuid": str(uuid.uuid7()), "timestamp": str(int(time.time())), "user_id": user_info.id},
                    )
                if alias is None:
                    alias = f"artifact-{str(uuid.uuid7())[:8]}"
                elif alias in ("-", "~", "_"):
                    raise ValueError(f"Alias '{alias}' is reserved.")
                if len(alias) > MAX_ARTIFACT_ALIAS_LENGTH:
                    raise ValueError(
                        f"Alias is too long ({len(alias)} characters); the maximum is {MAX_ARTIFACT_ALIAS_LENGTH}."
                    )
                if not _ALIAS_RE.match(alias):
                    raise ValueError(
                        "Alias may only contain letters, digits, '-', '_' and '.', and must not start with '.'"
                    )

                # Prohibit "--" in alias/workspace — breaks subdomain routing
                # ({workspace}--{alias}.art.amun.ai uses first "--" as separator)
                if "--" in alias:
                    raise ValueError("Alias must not contain '--' (reserved for subdomain routing).")
                if "--" in workspace:
                    raise ValueError("Workspace must not contain '--' (reserved for subdomain routing).")

                # Check for existing (scope-aware: same alias in different scopes is OK)
                id = str(uuid.uuid7())
                try:
                    existing = await self._get_artifact(session, f"{workspace}/{alias}", scope=token_scope)
                    if not overwrite:
                        raise FileExistsError(f"Artifact '{workspace}/{alias}' already exists.")
                    # Overwriting replaces the artifact AND its permissions: owner-level only.
                    existing_parent = None
                    if existing.parent_id:
                        existing_parent = (await session.execute(
                            select(ArtifactModel).where(ArtifactModel.id == existing.parent_id)
                        )).scalar_one_or_none()
                    self._check_permission_or_raise(existing, existing_parent, user_info, "delete")
                    if parent_artifact is not None:
                        # overwrite keeps the id: re-parenting it under its own descendant
                        # would create a cycle.
                        anc, depth = parent_artifact, 0
                        while anc is not None and depth < MAX_PARENT_DEPTH:
                            if anc.id == existing.id:
                                raise ValueError("Cannot overwrite: the new parent is inside this artifact")
                            if not anc.parent_id:
                                break
                            anc = (await session.execute(
                                select(ArtifactModel).where(ArtifactModel.id == anc.parent_id)
                            )).scalar_one_or_none()
                            depth += 1
                    id = existing.id
                except KeyError:
                    overwrite = False

                # Permissions
                permissions = config.get("permissions", {})
                permissions[user_info.id] = "*"
                config["permissions"] = permissions

                if type == "collection":
                    config["is_collection"] = True
                if parent_artifact:
                    pc = parent_artifact.config or {}
                    if not pc.get("is_collection"):
                        pc["is_collection"] = True
                        parent_artifact.config = pc
                        flag_modified(parent_artifact, "config")
                        session.add(parent_artifact)

                now = int(time.time())
                versions = []
                if not stage:
                    v = version or "v0"
                    versions.append({"version": v, "comment": "Initial version", "created_at": now})

                if stage:
                    staging_dict = {
                        "manifest": manifest,
                        "config": config,
                        "secrets": secrets,
                        "type": type,
                        "files": [],
                        "_intent": "new_version",
                    }
                    new_artifact = ArtifactModel(
                        id=id, workspace=workspace, parent_id=parent_id_db,
                        alias=alias, staging=staging_dict, manifest=manifest,
                        created_by=user_info.id, created_at=now, last_modified=now,
                        config=config, secrets=secrets, versions=[], type=type,
                    )
                else:
                    new_artifact = ArtifactModel(
                        id=id, workspace=workspace, parent_id=parent_id_db,
                        alias=alias, staging=None, manifest=manifest,
                        created_by=user_info.id, created_at=now, last_modified=now,
                        config=config, secrets=secrets, versions=versions, type=type,
                    )

                if overwrite:
                    await session.merge(new_artifact)
                else:
                    session.add(new_artifact)

            # Initialize git repo if storage type is git
            if config.get("storage") == "git":
                # Git repos always live on the default storage; refuse under a custom-S3 parent.
                self._require_default_storage(new_artifact, parent_artifact)
                await self._init_git_repo(new_artifact, config)

            return self._generate_artifact_data(new_artifact, parent_artifact)
        finally:
            await session.close()

    # ── READ ──────────────────────────────────────────────────────────────

    async def read(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        *,
        version: Optional[str] = None,
        stage: bool = False,
        silent: bool = False,
    ) -> Dict[str, Any]:
        """Read an artifact's metadata."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
                if stage:
                    # Uncommitted drafts are for editors, not readers (same rule as list()).
                    self._check_permission_or_raise(artifact, parent, user_info, "edit")
                # Increment view count unless silent
                if not silent:
                    stmt = (
                        update(ArtifactModel)
                        .where(ArtifactModel.id == artifact.id)
                        .values(view_count=ArtifactModel.view_count + 1)
                    )
                    await session.execute(stmt)
                data = self._generate_artifact_data(artifact, parent, viewer=user_info)
                # If stage=True and staging has a manifest, overlay it
                if stage and artifact.staging:
                    staging = convert_legacy_staging(artifact.staging) or {}
                    if isinstance(staging, dict) and "manifest" in staging:
                        data["manifest"] = staging["manifest"]
                if artifact.type == "collection":
                    count_q = select(func.count()).where(ArtifactModel.parent_id == artifact.id)
                    result = await session.execute(count_q)
                    data["child_count"] = result.scalar() or 0
                return data
        finally:
            await session.close()

    async def check_access(self, user_info: UserInfo, artifact_id: str, workspace: str, operation: str):
        """Raise PermissionError/KeyError unless user_info may perform operation."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, operation)
        finally:
            await session.close()

    async def get_site_ref(self, artifact_id: str, workspace: str):
        """(workspace, alias, internal id) for site routing. `workspace == "_id"` means
        `artifact_id` is the internal id (used by the a-<id> site host). No auth: reveals
        only that a published-site path exists; serving it is permission-checked."""
        session = await self._get_session()
        try:
            async with session.begin():
                if workspace == "_id":
                    row = (await session.execute(
                        select(ArtifactModel).where(ArtifactModel.id == artifact_id.split("/")[-1])
                    )).scalar_one_or_none()
                    if row is None:
                        raise KeyError("Artifact not found.")
                else:
                    row = await self._get_artifact(session, self._resolve_artifact_id(artifact_id, workspace))
                return row.workspace, row.alias, row.id
        finally:
            await session.close()

    async def get_view_config(
        self,
        artifact_id: str,
        workspace: str,
    ):
        """Get the view_config for an artifact without auth check.

        Used by the /view/ route to quickly check if static hosting is enabled.
        Returns None if no view_config, "disabled", or the view_config dict.
        """
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, _ = await self._get_artifact_with_parent(session, artifact_id)
                config = artifact.config or {}
                return config.get("view_config")
        finally:
            await session.close()

    # ── EDIT ──────────────────────────────────────────────────────────────

    async def edit(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        *,
        manifest: Optional[Dict[str, Any]] = None,
        config: Optional[Dict[str, Any]] = None,
        secrets: Optional[Dict[str, str]] = None,
        type: Optional[str] = None,
        stage: bool = False,
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Edit an artifact's metadata.

        version="new" (hypha semantics): open a NEW-VERSION stage — files uploaded next go into
        a fresh version folder and commit appends a version. version="stage" == stage=True.
        """
        self._guard_storage_secrets(user_info, secrets)
        new_version = version == "new"
        if version in ("new", "stage"):
            stage = True
        elif version not in (None, "", "latest"):
            raise ValueError("edit() accepts version='new' or 'stage' only")
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
                if config and PROTECTED_CONFIG_KEYS & set(config):
                    # Who may access the artifact (and where/how it is stored) is an OWNER
                    # decision: rw may edit content/config but must not grant itself "*"
                    # (that would bypass the org cap and reach delete/secrets).
                    self._check_permission_or_raise(artifact, parent, user_info, "delete")

                # Prevent scoped tokens from changing the scope field
                token_scope = self._get_token_scope(user_info)
                if token_scope and config:
                    config = {k: v for k, v in config.items() if k != "scope"}

                if stage:
                    staging = convert_legacy_staging(artifact.staging) or {"files": []}
                    if manifest:
                        staging["manifest"] = make_json_safe(manifest)
                    if config:
                        staging["config"] = make_json_safe(config)
                    if secrets:
                        staging["secrets"] = make_json_safe(secrets)
                    if type:
                        staging["type"] = type
                    if new_version:
                        if staging.get("_intent") == "edit_version" and any(
                                not f.get("_remove") for f in staging.get("files", [])):
                            raise ValueError("An in-place edit with uploaded files is already staged; "
                                             "commit or discard it before starting a new version")
                        staging["_intent"] = "new_version"
                    elif "_intent" not in staging:
                        staging["_intent"] = "edit_version"
                    artifact.staging = staging
                    flag_modified(artifact, "staging")
                else:
                    if manifest:
                        artifact.manifest = make_json_safe(manifest)
                        flag_modified(artifact, "manifest")
                    if config:
                        # Merge config
                        current = artifact.config or {}
                        current.update(make_json_safe(config))
                        artifact.config = current
                        flag_modified(artifact, "config")
                    if secrets:
                        current = artifact.secrets or {}
                        current.update(make_json_safe(secrets))
                        artifact.secrets = current
                        flag_modified(artifact, "secrets")
                    if type:
                        artifact.type = type

                artifact.last_modified = int(time.time())
                session.add(artifact)

                return self._generate_artifact_data(artifact, parent)
        finally:
            await session.close()

    # ── COMMIT ────────────────────────────────────────────────────────────

    async def commit(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        *,
        version: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commit staged changes."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "commit")

                staging = convert_legacy_staging(artifact.staging)
                if not staging:
                    raise ValueError("No staged changes to commit.")

                # Apply staged changes
                if staging.get("manifest"):
                    artifact.manifest = staging["manifest"]
                    flag_modified(artifact, "manifest")
                if staging.get("config"):
                    current = artifact.config or {}
                    current.update(staging["config"])
                    artifact.config = current
                    flag_modified(artifact, "config")
                if staging.get("secrets"):
                    current = artifact.secrets or {}
                    current.update(staging["secrets"])
                    artifact.secrets = current
                    flag_modified(artifact, "secrets")
                if staging.get("type"):
                    artifact.type = staging["type"]

                # Version
                versions = artifact.versions or []
                intent = staging.get("_intent", "new_version")
                if intent == "new_version":
                    v = version or f"v{len(versions)}"
                    if v in ("stage", "latest") or v.isdigit():
                        raise ValueError(f"'{v}' is reserved and cannot be used as a version name.")
                    if any(x.get("version") == v for x in versions):
                        raise ValueError(f"Version '{v}' already exists; version names must be unique.")
                    versions.append({
                        "version": v,
                        "comment": comment or "Committed",
                        "created_at": int(time.time()),
                    })
                elif intent == "edit_version" and versions:
                    versions[-1]["comment"] = comment or versions[-1].get("comment", "Updated")
                    versions[-1]["created_at"] = int(time.time())

                # Apply staged removals ("_remove" markers recorded by remove_file on a stage).
                # Only an in-place edit can remove files of the committed version; a new version
                # simply never contains them.
                if intent != "new_version" and versions:
                    s3 = self._s3_for(artifact, parent)
                    idx = len(versions) - 1
                    for f in staging.get("files", []):
                        if isinstance(f, dict) and f.get("_remove") and f.get("path"):
                            await s3.remove_file(artifact.workspace, artifact.id, idx, f["path"])
                            artifact.file_count = max(0, (artifact.file_count or 0) - 1)

                # Download weights recorded on staged uploads become config.download_weights
                # (hypha semantics: only positive weights are kept).
                weights = {f["path"]: f["download_weight"] for f in staging.get("files", [])
                           if isinstance(f, dict) and not f.get("_remove") and f.get("path")
                           and (f.get("download_weight") or 0) > 0}
                if weights:
                    cfg = dict(artifact.config or {})
                    cfg["download_weights"] = {**(cfg.get("download_weights") or {}), **weights}
                    artifact.config = cfg
                    flag_modified(artifact, "config")

                artifact.versions = versions
                flag_modified(artifact, "versions")
                if intent != "new_version":
                    # In-place edit is now the committed state: drop the pristine backup.
                    await self._s3_for(artifact, parent).clear_stage_backup(artifact.workspace, artifact.id)
                artifact.staging = None
                artifact.last_modified = int(time.time())
                session.add(artifact)

                return self._generate_artifact_data(artifact, parent)
        finally:
            await session.close()

    # ── DELETE ────────────────────────────────────────────────────────────

    async def delete(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
    ) -> None:
        """Delete an artifact and its files."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "delete")

                # Whole subtree (children, grandchildren, …), breadth-first with a cycle
                # guard. Each node's files live in ITS storage (custom S3 inherits from its
                # immediate parent), so resolve storage per (node, parent).
                order = [(artifact, parent)]
                seen = {artifact.id}
                frontier = [artifact]
                while frontier:
                    ids = [a.id for a in frontier]
                    rows = (await session.execute(
                        select(ArtifactModel).where(ArtifactModel.parent_id.in_(ids))
                    )).scalars().all()
                    by_id = {a.id: a for a in frontier}
                    frontier = []
                    for child in rows:
                        if child.id in seen:
                            continue
                        seen.add(child.id)
                        order.append((child, by_id[child.parent_id]))
                        frontier.append(child)
                    if len(order) > MAX_DELETE_SUBTREE:
                        raise ValueError(
                            f"Refusing to delete more than {MAX_DELETE_SUBTREE} artifacts in one call; "
                            "delete sub-collections first."
                        )
                # resolve storage while the rows are still loaded (custom S3 is inherited)
                cleanup = [(self._s3_for(node, node_parent), node.workspace, node.id)
                           for node, node_parent in order]
                # deepest first so parent_id foreign keys stay valid until their children go
                for node, _ in reversed(order):
                    await session.delete(node)
                    await session.flush()
        finally:
            await session.close()
        # Files are removed only AFTER the rows are committed, outside the transaction:
        # deleting thousands of objects can take minutes and must not hold locks/connections,
        # and a rollback must never leave rows pointing at deleted files (the reverse — an
        # orphaned object after a crash — is harmless and only costs storage).
        for s3, ws, node_id in cleanup:
            try:
                await s3.remove_artifact_files(ws, node_id)
            except Exception as e:
                logger.error("artifact %s deleted but its files could not be removed: %s", node_id, e)

    # ── LIST ──────────────────────────────────────────────────────────────

    async def list(
        self,
        user_info: Optional[UserInfo],
        workspace: str,
        *,
        parent_id: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        filters: Optional[Dict[str, Any]] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: Optional[str] = None,
        stage: Optional[str] = None,
        scope: Optional[str] = None,
        pagination: bool = False,
    ):
        """List artifacts in a workspace (only those the caller may see).
        pagination=True returns {items, total, offset, limit} (hypha format)."""
        user_info = user_info or anonymous_user()
        limit = max(0, min(int(limit), self.MAX_LIST_LIMIT))
        offset = max(0, int(offset))
        session = await self._get_session()
        try:
            async with session.begin():
                conditions = [ArtifactModel.workspace == workspace]

                # Scope filtering: token scope takes priority, then explicit param
                self._apply_scope_filter(conditions, user_info)
                if scope and not self._get_token_scope(user_info):
                    # Admin tokens can filter by scope explicitly
                    conditions.append(
                        text("config->>'scope' = :scope_val").bindparams(scope_val=scope)
                    )

                if parent_id:
                    parent_id = self._resolve_artifact_id(parent_id, workspace)
                    parent, grandparent = await self._get_artifact_with_parent(session, parent_id)
                    # Listing a collection's children needs "list" on the collection; the
                    # children inherit it (as in hypha), so no per-row filter is applied.
                    self._check_permission_or_raise(parent, grandparent, user_info, "list")
                    conditions.append(ArtifactModel.parent_id == parent.id)
                    can_draft = self._has_permission(parent, grandparent, user_info, "edit")
                else:
                    conditions.append(ArtifactModel.parent_id.is_(None))
                    vis = self._visibility_condition(user_info, workspace, include_parent=False)
                    if vis is not None:
                        conditions.append(vis)
                    can_draft = False
                if not can_draft:
                    drafts = self._draft_condition(user_info, workspace)
                    if drafts is not None:
                        conditions.append(drafts)

                # hypha semantics: stage false/None = committed (published) artifacts only,
                # true/"stage" = artifacts with staged changes, "all" = both
                st = _norm_stage(stage)
                if st == "stage":
                    conditions.append(text("artifacts.staging IS NOT NULL AND artifacts.staging::text <> 'null'"))
                elif st == "committed":
                    conditions.append(text("COALESCE(json_array_length(artifacts.versions), 0) > 0"))

                if keywords:
                    for kw in keywords:
                        kw_lower = kw.lower()
                        conditions.append(
                            or_(
                                ArtifactModel.alias.ilike(f"%{kw_lower}%"),
                                cast(ArtifactModel.manifest, String).ilike(f"%{kw_lower}%"),
                            )
                        )

                self._apply_filters(conditions, filters)

                query = select(ArtifactModel).where(and_(*conditions)).order_by(*_order_clause(order_by))
                query = query.offset(offset).limit(limit)
                result = await session.execute(query)
                artifacts = result.scalars().all()
                items = [self._generate_artifact_data(a, viewer=user_info) for a in artifacts]
                if not pagination:
                    return items
                total = (await session.execute(
                    select(func.count()).select_from(ArtifactModel).where(and_(*conditions))
                )).scalar_one()
                return {"items": items, "total": total, "offset": offset, "limit": limit}
        finally:
            await session.close()

    # ── SEARCH ────────────────────────────────────────────────────────────

    async def search(
        self,
        user_info: Optional[UserInfo],
        *,
        keywords: Optional[List[str]] = None,
        filters: Optional[Dict[str, Any]] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: Optional[str] = None,
        pagination: bool = False,
    ):
        """Search artifacts across workspaces (only those the caller may see)."""
        user_info = user_info or anonymous_user()
        limit = max(0, min(int(limit), self.MAX_LIST_LIMIT))
        offset = max(0, int(offset))
        session = await self._get_session()
        try:
            async with session.begin():
                conditions = [ArtifactModel.manifest.isnot(None)]
                for cond in (self._visibility_condition(user_info), self._draft_condition(user_info)):
                    if cond is not None:
                        conditions.append(cond)

                # Scope filtering for search
                self._apply_scope_filter(conditions, user_info)

                if keywords:
                    for kw in keywords:
                        kw_lower = kw.lower()
                        conditions.append(
                            or_(
                                ArtifactModel.alias.ilike(f"%{kw_lower}%"),
                                cast(ArtifactModel.manifest, String).ilike(f"%{kw_lower}%"),
                            )
                        )

                self._apply_filters(conditions, filters)

                query = select(ArtifactModel).where(and_(*conditions)).order_by(*_order_clause(order_by))
                query = query.offset(offset).limit(limit)
                result = await session.execute(query)
                artifacts = result.scalars().all()
                items = [self._generate_artifact_data(a, viewer=user_info) for a in artifacts]
                if not pagination:
                    return items
                total = (await session.execute(
                    select(func.count()).select_from(ArtifactModel).where(and_(*conditions))
                )).scalar_one()
                return {"items": items, "total": total, "offset": offset, "limit": limit}
        finally:
            await session.close()

    # ── FILE OPERATIONS ───────────────────────────────────────────────────

    async def put_file(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
        data: bytes,
        *,
        stage: bool = False,
        download_weight: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Upload a file to an artifact.

        Three steps so no DB connection is held during the (up to 200 MB) S3 upload:
        1. short locked transaction: permission check + record the file in staging;
        2. S3 I/O (in-place backup if needed, then the upload) with no DB connection held;
        3. short locked transaction: file_count (+1 only for a genuinely new file).
        A failed upload un-records the staging entry it added.
        """
        S3Controller._validate_file_path(file_path)
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id, for_update=True)
                self._check_permission_or_raise(artifact, parent, user_info, "put_file")
                if stage and not artifact.staging:
                    artifact.staging = {"files": [], "_intent": "new_version"}
                was_staged = bool(artifact.staging) and any(
                    f.get("path") == file_path and not f.get("_remove")
                    for f in (convert_legacy_staging(artifact.staging) or {}).get("files", []))
                inplace = bool(artifact.staging) and self._is_inplace_staging(artifact)
                version_index = await self._staged_write_index(
                    artifact, parent, file_path, size=len(data), backup=False,
                    download_weight=download_weight)
                session.add(artifact)
        finally:
            await session.close()

        s3 = self._s3_for(artifact, parent)
        try:
            try:
                await s3.head_file(artifact.workspace, artifact.id, version_index, file_path)
                existed = True
            except ClientError:
                existed = False
            if inplace:
                await s3.backup_for_inplace_edit(artifact.workspace, artifact.id, version_index, file_path)
            result = await s3.put_file(artifact.workspace, artifact.id, version_index, file_path, data)
        except BaseException:
            if not was_staged:
                await self._unrecord_staged(artifact.id, file_path)
            raise

        session = await self._get_session()
        try:
            async with session.begin():
                row = (await session.execute(
                    select(ArtifactModel).where(ArtifactModel.id == artifact.id).with_for_update()
                )).scalar_one_or_none()
                if row is not None:
                    if not existed:
                        row.file_count = (row.file_count or 0) + 1
                    row.last_modified = int(time.time())
                    session.add(row)
        finally:
            await session.close()
        return result

    async def _unrecord_staged(self, internal_id: str, file_path: str):
        """Compensation for a failed upload: drop the staging entry it recorded."""
        session = await self._get_session()
        try:
            async with session.begin():
                row = (await session.execute(
                    select(ArtifactModel).where(ArtifactModel.id == internal_id).with_for_update()
                )).scalar_one_or_none()
                if row is not None and row.staging:
                    st = convert_legacy_staging(row.staging) or {}
                    st["files"] = [f for f in st.get("files", []) if f.get("path") != file_path or f.get("_remove")]
                    row.staging = st
                    flag_modified(row, "staging")
                    session.add(row)
        except Exception as e:  # best effort; never mask the original upload error
            logger.warning("could not un-record staged %s: %s", file_path, e)
        finally:
            await session.close()

    async def get_file(
        self,
        user_info: Optional[UserInfo],
        artifact_id: str,
        workspace: str,
        file_path: str,
        *,
        version: Optional[str] = None,
        silent: bool = False,
        inject_head: Optional[str] = None,
        range_header: Optional[str] = None,
    ):
        """Get a file from an artifact. Returns StreamingResponse (supports a single Range).

        Args:
            version: Version string (None=latest, named version, etc.)
            silent: If True, skip download count increment.
            inject_head: Optional HTML to inject before </head> in HTML files.
        """
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info or anonymous_user(), "get_file")
                if version == "stage":
                    # unpublished (staged) content is for editors only
                    self._check_permission_or_raise(artifact, parent, user_info or anonymous_user(), "edit")

                version_index = get_version_index(artifact, version)

                if not silent:
                    await self._count_download(session, artifact, file_path)

        finally:
            await session.close()
        # S3 I/O happens AFTER the DB transaction is released: holding a pooled connection
        # while talking to S3 starves the (shared) Postgres pool under load.
        return await self._s3_for(artifact, parent).get_file(
            artifact.workspace, artifact.id, version_index, file_path,
            inject_head=inject_head, range_header=range_header,
        )

    async def remove_file(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
    ):
        """Remove a file from an artifact.

        Staging-aware removal:
        - If the file was added in the current staging session (exists in staging["files"]),
          remove it from the list and delete from S3.
        - If the file exists in a committed version but artifact is staged,
          add a _remove marker to staging["files"]. Actual S3 deletion happens at commit.
        - If not staged, delete directly from S3 (current version).
        """
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "remove_file")

                if artifact.staging is not None:
                    staging = convert_legacy_staging(artifact.staging)
                    files = staging.get("files", [])
                    version_index = get_version_index(artifact, "stage")

                    # Check if file was added in this staging session
                    staged_entry = None
                    for f in files:
                        if f.get("path") == file_path and not f.get("_remove"):
                            staged_entry = f
                            break

                    if staged_entry:
                        # File was added in staging — remove from list and delete from S3
                        files = [f for f in files if f is not staged_entry]
                        staging["files"] = files
                        if self._is_inplace_staging(artifact):
                            await self._s3_for(artifact, parent).backup_for_inplace_edit(
                                artifact.workspace, artifact.id, version_index, file_path)
                        await self._s3_for(artifact, parent).remove_file(
                            artifact.workspace, artifact.id, version_index, file_path
                        )
                        decrement = True
                    else:
                        # File exists in the committed version — add a _remove marker; the
                        # S3 deletion (and the file_count change) happens at commit.
                        committed = get_version_index(artifact, None)
                        await self._require_file(artifact, parent, committed, file_path)
                        files = [f for f in files if not (f.get("path") == file_path and f.get("_remove"))]
                        files.append({"path": file_path, "_remove": True})
                        staging["files"] = files
                        decrement = False

                    artifact.staging = staging
                    flag_modified(artifact, "staging")
                else:
                    # Not staged — delete directly from current version
                    versions = artifact.versions or []
                    version_index = max(0, len(versions) - 1)
                    await self._require_file(artifact, parent, version_index, file_path)
                    await self._s3_for(artifact, parent).remove_file(
                        artifact.workspace, artifact.id, version_index, file_path
                    )
                    decrement = True

                if decrement:
                    artifact.file_count = max(0, (artifact.file_count or 0) - 1)
                artifact.last_modified = int(time.time())
                session.add(artifact)
        finally:
            await session.close()

    async def list_files(
        self,
        user_info: Optional[UserInfo],
        artifact_id: str,
        workspace: str,
        *,
        version: Optional[str] = None,
        stage: bool = False,
        prefix: str = "",
        include_pending: bool = False,
        offset: int = 0,
        limit: int = 1000,
        delimiter: Optional[str] = None,
        cursor: Optional[str] = None,
    ):
        """List files in an artifact.

        Args:
            version: Version string (None=latest, "stage"=staging, named version, etc.)
            stage: If True, sets version="stage".
            prefix: Filter files by path prefix.
            include_pending: If True and staging, include pending (not yet uploaded) files.
            delimiter: "/" lists one directory level (dirs as {"type": "directory"}) — use this
                for artifacts with many files; it pages through S3 only as far as needed.
            offset: Pagination offset.
            limit: Pagination limit (max 10000).
        """
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        if stage:
            version = "stage"
        limit = min(limit, 10000)

        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info or anonymous_user(), "list_files")
                if version == "stage":
                    # unpublished (staged) content is for editors only
                    self._check_permission_or_raise(artifact, parent, user_info or anonymous_user(), "edit")

                version_index = get_version_index(artifact, version)
        finally:
            await session.close()

        staged_view = version == "stage" and artifact.staging is not None
        if cursor is not None:
            # Cursor mode: one S3 request per page, constant cost at any depth. Returns
            # (entries, next_cursor); next_cursor is None on the last page.
            start_after = _decode_cursor(cursor) if cursor else None
            entries, nxt = await self._s3_for(artifact, parent).list_page(
                artifact.workspace, artifact.id, version_index, prefix,
                delimiter=delimiter, limit=limit, start_after=start_after)
            if staged_view:
                removed = {f["path"] for f in (convert_legacy_staging(artifact.staging) or {}).get("files", [])
                           if f.get("_remove")}
                entries = [e for e in entries if e["path"] not in removed]
            return entries, (_encode_cursor(nxt) if nxt else None)

        # S3 listing outside the DB transaction (can take seconds for huge artifacts)
        items = await self._s3_for(artifact, parent).list_files(
            artifact.workspace, artifact.id, version_index, prefix,
            delimiter=delimiter,
            # S3 returns keys sorted: stop once offset+limit entries are in hand (the staged
            # view must see everything to apply removals/pending entries)
            max_items=None if staged_view else offset + limit,
        )

        # Handle staging mode: filter _remove markers and merge pending
        if version == "stage" and artifact.staging is not None:
            staging = convert_legacy_staging(artifact.staging)
            staged_files = staging.get("files", [])

            # Collect paths marked for removal
            removed_paths = set()
            for f in staged_files:
                if f.get("_remove") and f.get("path", "").startswith(prefix):
                    removed_paths.add(f["path"])

            # Filter out removed files from S3 listing
            if removed_paths:
                items = [item for item in items if item.get("path") not in removed_paths]

            # Merge download weights from staging
            staging_weights = {}
            for f in staged_files:
                if not f.get("_remove") and "download_weight" in f:
                    staging_weights[f["path"]] = f["download_weight"]
            for item in items:
                fpath = item.get("path", "")
                if fpath in staging_weights:
                    item["download_weight"] = staging_weights[fpath]

            # Include pending files (registered in staging but not yet in S3)
            if include_pending:
                existing_paths = {item.get("path") for item in items}
                for f in staged_files:
                    if f.get("_remove"):
                        continue
                    fpath = f.get("path", "")
                    if fpath.startswith(prefix) and fpath not in existing_paths:
                        pending_item = {
                            "path": fpath,
                            "type": "file",
                            "size": f.get("size", 0),
                            "last_modified": None,
                            "pending": True,
                        }
                        if "download_weight" in f:
                            pending_item["download_weight"] = f["download_weight"]
                        items.append(pending_item)

        # Sort by path and apply pagination
        items.sort(key=lambda x: (x.get("type") != "directory", x.get("path", "")))
        return items[offset:offset + limit]

    # ── PRESIGNED URL ─────────────────────────────────────────────────────

    async def get_presigned_url(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
        *,
        method: str = "get_object",
        expires_in: int = 3600,
        version: Optional[str] = None,
        download_weight: Optional[float] = None,
        count_download: bool = False,
    ) -> str:
        """Generate a presigned URL for direct S3 access (GET may name a ``version``;
        "stage" needs edit rights).

        Only GET (download) and PUT (upload) are signed — never delete/ACL/other S3 verbs.
        PUT follows put_file: it targets the staged version and records the file in staging.
        """
        ops = {"get_object": "get_file", "put_object": "put_file"}
        if method not in ops:
            raise ValueError("method must be 'get_object' or 'put_object'")
        S3Controller._validate_file_path(file_path)
        expires_in = max(1, min(int(expires_in), MAX_PRESIGN_EXPIRES))
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, ops[method])

                if method == "put_object":
                    version_index = await self._staged_write_index(artifact, parent, file_path,
                                                                   download_weight=download_weight)
                    session.add(artifact)
                else:
                    if version == "stage":
                        self._check_permission_or_raise(artifact, parent, user_info, "edit")
                    version_index = get_version_index(artifact, version)
                    if count_download:
                        await self._count_download(session, artifact, file_path)

                return await self._s3_for(artifact, parent).generate_presigned_url(
                    artifact.workspace, artifact.id, version_index,
                    file_path, method, expires_in,
                )
        finally:
            await session.close()

    # ── MULTIPART UPLOAD ──────────────────────────────────────────────────

    # Multipart: S3 allows ≤ 10000 parts of 5 MiB–5 GiB (last part may be smaller).
    MAX_PARTS = 10000
    MAX_URLS_PER_CALL = 1000

    async def _multipart_ctx(self, user_info, artifact_id, workspace, file_path, *, start=False,
                             download_weight=None, lookup=False):
        """Short transaction: permission + (on start) record the staged file. S3 work happens
        after it is released. ``lookup`` = no file yet (finding an upload by id)."""
        S3Controller._validate_file_path(file_path, allow_empty=lookup)
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id, for_update=start)
                self._check_permission_or_raise(artifact, parent, user_info, "put_file")
                inplace = bool(artifact.staging) and self._is_inplace_staging(artifact)
                if start:
                    version_index = await self._staged_write_index(artifact, parent, file_path, backup=False,
                                                                   download_weight=download_weight)
                    session.add(artifact)
                else:
                    version_index = get_version_index(artifact, "stage" if artifact.staging else None)
        finally:
            await session.close()
        return artifact, parent, version_index, inplace

    @staticmethod
    def recommend_part_size(size: Optional[int]) -> int:
        mib = 1024 * 1024
        if not size:
            return 16 * mib
        need = -(-int(size) // 9000)                    # leave headroom under 10k parts
        return min(5 * 1024 * mib, max(8 * mib, -(-need // mib) * mib))

    async def start_multipart_upload(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
        *,
        size: Optional[int] = None,
        part_count: Optional[int] = None,
        expires_in: int = 3600,
        download_weight: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Start a multipart upload. Returns upload_id, a recommended part_size for ``size``
        and, if ``part_count`` is given, the first batch of presigned part URLs."""
        artifact, parent, idx, inplace = await self._multipart_ctx(user_info, artifact_id, workspace, file_path,
                                                                   start=True, download_weight=download_weight)
        s3 = self._s3_for(artifact, parent)
        if inplace:
            await s3.backup_for_inplace_edit(artifact.workspace, artifact.id, idx, file_path)
        upload_id = await s3.start_multipart_upload(artifact.workspace, artifact.id, idx, file_path)
        part_size = self.recommend_part_size(size)
        out = {"upload_id": upload_id, "file_path": file_path, "part_size": part_size}
        if size:
            out["part_count"] = max(1, -(-int(size) // part_size))
        if part_count:
            out["urls"] = await self._part_urls(s3, artifact, idx, file_path, upload_id,
                                                list(range(1, min(int(part_count), self.MAX_URLS_PER_CALL) + 1)),
                                                expires_in)
        return out

    async def _part_urls(self, s3, artifact, idx, file_path, upload_id, numbers, expires_in):
        expires_in = max(60, min(int(expires_in), MAX_PRESIGN_EXPIRES))
        bad = [n for n in numbers if not isinstance(n, int) or not 1 <= n <= self.MAX_PARTS]
        if bad:
            raise ValueError(f"part numbers must be integers in 1..{self.MAX_PARTS}")
        return {str(n): await s3.generate_presigned_upload_part(
            artifact.workspace, artifact.id, idx, file_path, upload_id, n, expires_in) for n in numbers}

    async def get_multipart_upload_url(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
        upload_id: str,
        part_number: int,
        expires_in: int = 3600,
    ) -> str:
        """Presigned URL for one part."""
        urls = await self.get_multipart_upload_urls(user_info, artifact_id, workspace, file_path, upload_id,
                                                    [part_number], expires_in)
        return urls[str(part_number)]

    async def get_multipart_upload_urls(
        self, user_info, artifact_id, workspace, file_path, upload_id, part_numbers, expires_in=3600,
    ) -> Dict[str, str]:
        """Presigned URLs for many parts in ONE call (≤ 1000)."""
        if not isinstance(part_numbers, list) or not part_numbers or len(part_numbers) > self.MAX_URLS_PER_CALL:
            raise ValueError(f"part_numbers must be a list of 1..{self.MAX_URLS_PER_CALL} part numbers")
        artifact, parent, idx, _ = await self._multipart_ctx(user_info, artifact_id, workspace, file_path)
        return await self._part_urls(self._s3_for(artifact, parent), artifact, idx, file_path, upload_id,
                                     part_numbers, expires_in)

    async def find_multipart_path(self, user_info, artifact_id, workspace, upload_id) -> str:
        """The file path of an in-progress multipart upload of this artifact (hypha's
        complete call names only the upload id). KeyError if there is no such upload."""
        if not isinstance(upload_id, str) or not upload_id or len(upload_id) > 1024:
            raise ValueError("upload_id is required")
        artifact, parent, idx, _ = await self._multipart_ctx(user_info, artifact_id, workspace, "", lookup=True)
        path = await self._s3_for(artifact, parent).find_multipart_path(
            artifact.workspace, artifact.id, idx, upload_id)
        if path is None:
            raise KeyError("No such multipart upload for this artifact")
        return path

    async def list_multipart_parts(self, user_info, artifact_id, workspace, file_path, upload_id) -> list:
        artifact, parent, idx, _ = await self._multipart_ctx(user_info, artifact_id, workspace, file_path)
        return await self._s3_for(artifact, parent).list_multipart_parts(
            artifact.workspace, artifact.id, idx, file_path, upload_id)

    async def abort_multipart_upload(self, user_info, artifact_id, workspace, file_path, upload_id):
        artifact, parent, idx, _ = await self._multipart_ctx(user_info, artifact_id, workspace, file_path)
        await self._s3_for(artifact, parent).abort_multipart_upload(
            artifact.workspace, artifact.id, idx, file_path, upload_id)
        return {"status": "aborted"}

    async def complete_multipart_upload(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        file_path: str,
        upload_id: str,
        parts: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Complete a multipart upload (parts are validated and sorted)."""
        if not isinstance(parts, list) or not parts or len(parts) > self.MAX_PARTS:
            raise ValueError(f"parts must be a list of 1..{self.MAX_PARTS} entries")
        try:
            norm = sorted(({"part_number": int(p["part_number"]), "etag": str(p["etag"])} for p in parts),
                          key=lambda p: p["part_number"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("each part needs an integer part_number and an etag")
        nums = [p["part_number"] for p in norm]
        if len(set(nums)) != len(nums) or nums[0] < 1 or nums[-1] > self.MAX_PARTS:
            raise ValueError("part numbers must be unique and in 1..10000")
        artifact, parent, idx, _ = await self._multipart_ctx(user_info, artifact_id, workspace, file_path)
        s3 = self._s3_for(artifact, parent)
        try:
            await s3.head_file(artifact.workspace, artifact.id, idx, file_path)
            existed = True
        except ClientError:
            existed = False
        try:
            result = await s3.complete_multipart_upload(artifact.workspace, artifact.id, idx, file_path,
                                                        upload_id, norm)
        except ClientError as e:
            raise ValueError(f"Could not complete upload: {e.response.get('Error', {}).get('Message', 'invalid parts')}")
        session = await self._get_session()
        try:
            async with session.begin():
                row = (await session.execute(
                    select(ArtifactModel).where(ArtifactModel.id == artifact.id).with_for_update()
                )).scalar_one_or_none()
                if row is not None:
                    if not existed:
                        row.file_count = (row.file_count or 0) + 1
                    row.last_modified = int(time.time())
                    session.add(row)
        finally:
            await session.close()
        return result

    # ── DISCARD ───────────────────────────────────────────────────────────

    async def discard_changes(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
    ) -> Dict[str, str]:
        """Discard all staged changes and revert to last committed state."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "discard_changes")

                if artifact.staging is None:
                    raise ValueError("No staged changes to discard.")

                staging = convert_legacy_staging(artifact.staging)
                s3 = self._s3_for(artifact, parent)
                if self._is_inplace_staging(artifact):
                    # In-place edit wrote onto the committed version: restore the pristine
                    # bytes, drop files that were newly added, then clear the backup (#1041).
                    version_index = max(0, len(artifact.versions) - 1)
                    restored = await s3.restore_stage_backup(artifact.workspace, artifact.id, version_index)
                    for file_info in (staging or {}).get("files", []):
                        if not isinstance(file_info, dict) or "path" not in file_info:
                            continue
                        if file_info.get("_remove") or file_info["path"] in restored:
                            continue
                        try:
                            await s3.remove_file(artifact.workspace, artifact.id, version_index, file_info["path"])
                        except Exception:
                            pass  # best effort
                    await s3.clear_stage_backup(artifact.workspace, artifact.id)
                elif staging and staging.get("files"):
                    # New-version staging: files live in their own v{len(versions)} folder.
                    version_index = len(artifact.versions or [])
                    for file_info in staging["files"]:
                        if isinstance(file_info, dict) and "path" in file_info and not file_info.get("_remove"):
                            try:
                                await s3.remove_file(artifact.workspace, artifact.id, version_index, file_info["path"])
                            except Exception:
                                pass  # best effort

                artifact.staging = None
                flag_modified(artifact, "staging")
                artifact.last_modified = int(time.time())
                session.add(artifact)

                return {"status": "ok", "message": "Staged changes discarded."}
        finally:
            await session.close()

    # ── SECRET MANAGEMENT ────────────────────────────────────────────────

    async def get_secret(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        keys: Optional[List[str]] = None,
    ) -> Dict[str, str]:
        """Get secrets from an artifact (admin only)."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "get_secret")
                secrets = artifact.secrets or {}
                if keys:
                    return {k: secrets.get(k) for k in keys if k in secrets}
                return secrets
        finally:
            await session.close()

    async def set_secret(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        secrets: Dict[str, str],
    ) -> Dict[str, str]:
        """Set secrets on an artifact."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "set_secret")
                self._guard_storage_secrets(user_info, secrets)
                current = artifact.secrets or {}
                current.update(secrets)
                artifact.secrets = current
                flag_modified(artifact, "secrets")
                artifact.last_modified = int(time.time())
                session.add(artifact)
                return {"status": "ok"}
        finally:
            await session.close()

    # ── RESET STATS ───────────────────────────────────────────────────────

    async def reset_stats(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
    ):
        """Reset download/view counts."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "reset_stats")
                stmt = (
                    update(ArtifactModel)
                    .where(ArtifactModel.id == artifact.id)
                    .values(download_count=0, view_count=0)
                )
                await session.execute(stmt)
        finally:
            await session.close()

    async def list_children(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        keywords: list = None,
        filters: dict = None,
        offset: int = 0,
        limit: int = 100,
        order_by: str = None,
        stage: str = None,
        pagination: bool = False,
    ):
        """List child artifacts of a collection."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        # Verify the parent exists; if not, return empty list
        session = await self._get_session()
        try:
            async with session.begin():
                await self._get_artifact(session, artifact_id)
        except KeyError:
            return {"items": [], "total": 0, "offset": offset, "limit": limit} if pagination else []
        finally:
            await session.close()
        return await self.list(
            user_info, workspace,
            parent_id=artifact_id,
            keywords=keywords,
            filters=filters,
            offset=offset,
            limit=limit,
            order_by=order_by,
            stage=stage,
            pagination=pagination,
        )

    async def create_zip_stream(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        files: list = None,
        version: str = None,
        silent: bool = False,
    ):
        """Create a ZIP stream of artifact files.

        Returns (async_generator, total_zip_size, alias) for StreamingResponse.
        """
        user_info = user_info or anonymous_user()
        import struct
        from datetime import datetime
        from stat import S_IFREG

        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "get_file")
                if version == "stage":
                    self._check_permission_or_raise(artifact, parent, user_info, "edit")
                zip_s3 = self._s3_for(artifact, parent)
                alias = artifact.alias or artifact.id
                config = artifact.config or {}
                version_index = get_version_index(artifact, version)

                # Get file list with sizes
                if files is None:
                    s3_files = await zip_s3.list_files(
                        artifact.workspace, artifact.id, version_index,
                    )
                    if len(s3_files) > MAX_ZIP_MEMBERS:
                        raise ValueError(
                            f"Artifact has {len(s3_files)} files; zip downloads are limited to "
                            f"{MAX_ZIP_MEMBERS}. Use ?file=… or download files directly."
                        )
                    file_info = [(f["path"], f["size"]) for f in s3_files]
                else:
                    sem = asyncio.Semaphore(32)

                    async def _size(fp):
                        async with sem:
                            try:
                                head = await zip_s3.head_file(artifact.workspace, artifact.id, version_index, fp)
                            except ClientError:
                                raise KeyError(f"File '{fp}' not found in '{artifact.workspace}/{artifact.alias}'.")
                            return fp, head["size"]
                    file_info = list(await asyncio.gather(*[_size(fp) for fp in dict.fromkeys(files)]))

                # Calculate download weight
                download_weights = config.get("download_weights", {})
                total_weight = 0
                special_zip_weight = download_weights.get("create-zip-file")
                if special_zip_weight is not None and not silent:
                    total_weight = special_zip_weight
                elif not silent:
                    for path, _ in file_info:
                        total_weight += download_weights.get(path, 0)

                # Calculate exact ZIP size
                total_zip_size = _calculate_zip_size(file_info)

                # Update download count
                if total_weight > 0 and not silent:
                    stmt = (
                        update(ArtifactModel)
                        .where(ArtifactModel.id == artifact.id)
                        .values(download_count=ArtifactModel.download_count + total_weight)
                    )
                    await session.execute(stmt)

                artifact_id_val = artifact.id
        finally:
            await session.close()

        # Build the streaming ZIP generator
        from stream_zip import async_stream_zip, NO_COMPRESSION_64

        async def member_files():
            modified_at = datetime.now()
            mode = S_IFREG | 0o600
            for path, _size in file_info:
                async def make_stream(p=path):
                    async for chunk in zip_s3.stream_file(
                        artifact.workspace, artifact_id_val, version_index, p,
                    ):
                        yield chunk
                yield (path, modified_at, mode, NO_COMPRESSION_64, make_stream())

        return async_stream_zip(member_files()), total_zip_size, alias


    async def duplicate(
        self,
        user_info: UserInfo,
        source_artifact_id: str,
        source_workspace: str,
        target_alias: Optional[str] = None,
        target_workspace: Optional[str] = None,
        target_parent_id: Optional[str] = None,
        overwrite: bool = False,
        stage: bool = False,
    ) -> Dict[str, Any]:
        """Duplicate an artifact with all its files and metadata.

        Copies manifest, config (without secrets), and all S3 files.
        """
        session = await self._get_session()
        try:
            async with session.begin():
                source, source_parent = await self._get_artifact_with_parent(session, source_artifact_id)
                self._check_permission_or_raise(source, source_parent, user_info, "read")
                # Server-side copy only works within one storage; custom-S3 sources are refused.
                self._require_default_storage(source, source_parent)
                if target_parent_id:
                    tp_id = self._resolve_artifact_id(target_parent_id, target_workspace or source.workspace)
                    tp, tpp = await self._get_artifact_with_parent(session, tp_id)
                    self._require_default_storage(tp, tpp)

                if not source.versions:
                    raise ValueError("Source artifact must be committed before it can be duplicated.")

                if target_workspace is None:
                    target_workspace = source.workspace

                # Determine source version index for file copying
                source_versions = source.versions or []
                source_version_index = len(source_versions) - 1 if source_versions else 0
        finally:
            await session.close()

        # Build config for new artifact (strip secrets, ensure current user has access)
        new_config = dict(source.config) if source.config else {}
        new_config.pop("zenodo", None)
        new_config.pop("id_parts", None)
        if "permissions" not in new_config:
            new_config["permissions"] = {}
        new_config["permissions"][user_info.id] = "*"

        new_manifest = dict(source.manifest)

        # Create the duplicate in staging mode so we can copy files
        new_artifact = await self.create(
            user_info, target_workspace,
            alias=target_alias,
            parent_id=target_parent_id,
            manifest=new_manifest,
            type=source.type,
            config=new_config,
            stage=True,
            overwrite=overwrite,
        )

        # Copy all files from source to new artifact
        new_id = new_artifact["_id"]
        file_count = await self.s3.copy_artifact_files(
            source.workspace, source.id, source_version_index,
            target_workspace, new_id, 0,
        )

        # Update file count in staging
        session = await self._get_session()
        try:
            async with session.begin():
                artifact = await self._get_artifact(session, new_id)
                staging = artifact.staging or {}
                if isinstance(staging, dict):
                    # Add files to staging list
                    source_files = await self.s3.list_files(
                        target_workspace, new_id, 0
                    )
                    staging["files"] = [{"path": f["path"]} for f in source_files]
                    artifact.staging = staging
                    flag_modified(artifact, "staging")
                artifact.file_count = file_count
                session.add(artifact)
        finally:
            await session.close()

        if not stage:
            # Auto-commit
            await self.commit(user_info, new_artifact["id"], target_workspace)

        # Re-read to return final state
        return await self.read(user_info, new_artifact["id"], target_workspace)

    async def set_parent(
        self,
        user_info: UserInfo,
        artifact_id: str,
        workspace: str,
        new_parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Set or clear the parent of an artifact.

        Validates permissions, prevents circular dependencies, ensures same workspace.
        """
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, old_parent = await self._get_artifact_with_parent(session, artifact_id)
                # Re-parenting changes which permissions an artifact inherits: it needs edit
                # on the artifact itself and attach on the destination collection.
                self._check_permission_or_raise(artifact, old_parent, user_info, "edit")

                if new_parent_id:
                    new_parent, new_grandparent = await self._get_artifact_with_parent(session, new_parent_id)
                    self._check_permission_or_raise(new_parent, new_grandparent, user_info, "attach")

                    # Must be same workspace
                    if new_parent.workspace != artifact.workspace:
                        raise ValueError(
                            f"Cannot move artifact to a different workspace. "
                            f"Artifact is in '{artifact.workspace}' but parent is in '{new_parent.workspace}'"
                        )

                    # Prevent self-parent
                    if new_parent.id == artifact.id:
                        raise ValueError("An artifact cannot be its own parent")

                    # Prevent circular dependencies — for EVERY artifact (type/is_collection are
                    # user-editable, so they cannot gate this), with a visited set and a depth
                    # cap so pre-existing bad data can never loop forever.
                    current, seen = new_parent, {new_parent.id}
                    for _ in range(MAX_PARENT_DEPTH):
                        if current.id == artifact.id or current.parent_id == artifact.id:
                            raise ValueError("Cannot set parent: this would create a circular dependency")
                        if not current.parent_id:
                            break
                        if current.parent_id in seen:
                            raise ValueError("Cannot set parent: the target's ancestry contains a cycle")
                        seen.add(current.parent_id)
                        current = (await session.execute(
                            select(ArtifactModel).where(ArtifactModel.id == current.parent_id)
                        )).scalar_one_or_none()
                        if current is None:
                            break
                    else:
                        raise ValueError(f"Cannot set parent: nesting deeper than {MAX_PARENT_DEPTH} levels")

                    # Mark new parent as collection if needed
                    new_parent_config = new_parent.config or {}
                    if not new_parent_config.get("is_collection"):
                        new_parent_config["is_collection"] = True
                        new_parent.config = new_parent_config
                        flag_modified(new_parent, "config")
                        session.add(new_parent)

                    artifact.parent_id = new_parent.id
                else:
                    # Clear parent — make orphan
                    if not user_info.check_permission(artifact.workspace, UserPermission.read_write):
                        raise PermissionError(
                            f"No permission to create orphan artifacts in workspace '{artifact.workspace}'"
                        )
                    artifact.parent_id = None

                artifact.last_modified = int(time.time())
                session.add(artifact)

            # Re-read outside the transaction
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                return self._generate_artifact_data(artifact, parent)
        finally:
            await session.close()

    # ── Git storage helpers ──────────────────────────────────────────────

    def _get_s3_config(self, workspace: Optional[str] = None):
        """Get S3 config dict for git operations."""
        return {
            "endpoint_url": self.s3.config.endpoint_url,
            "access_key_id": self.s3.config.access_key_id,
            "secret_access_key": self.s3.config.secret_access_key,
            "region_name": self.s3.config.region_name,
            "bucket": self.s3.config.bucket,
            # hypha layout: git repo at {ws}/artifacts/{id}/.git, staging at
            # {ws}/artifacts/{id}/staging/{branch}/… — MUST match hypha so both servers see the
            # same repos (it used to drop the workspace and miss every hypha git artifact).
            "prefix": f"{workspace}/{self.s3.config.prefix}" if workspace else self.s3.config.prefix,
        }

    def _s3_client_factory(self):
        """Create an S3 client factory for git operations using aiobotocore."""
        import aiobotocore.session
        s3_config = self._get_s3_config()
        session = aiobotocore.session.get_session()
        return session.create_client(
            "s3",
            endpoint_url=s3_config["endpoint_url"],
            aws_access_key_id=s3_config["access_key_id"],
            aws_secret_access_key=s3_config["secret_access_key"],
            region_name=s3_config["region_name"],
        )

    async def _init_git_repo(self, artifact, config):
        """Initialize a bare git repo in S3 for a git-storage artifact."""
        from hypha_artifacts.git.repo import S3GitRepo
        s3_config = self._get_s3_config(artifact.workspace)
        default_branch = validate_branch(config.get("git_default_branch", "main"))
        git_prefix = f"{s3_config['prefix']}/{artifact.id}/.git"
        await S3GitRepo.init_bare(
            lambda: self._s3_client_factory(),
            s3_config["bucket"],
            git_prefix,
            default_branch=default_branch.encode(),
            s3_config=s3_config,
        )
        logger.info(f"Initialized git repo for artifact {artifact.workspace}/{artifact.alias}")

    async def _get_git_repo(self, artifact):
        """Get an initialized S3GitRepo for a git-storage artifact."""
        self._require_default_storage(artifact)
        from hypha_artifacts.git.repo import S3GitRepo
        config = artifact.config or {}
        if config.get("storage") != "git":
            raise ValueError(f"Artifact '{artifact.workspace}/{artifact.alias}' does not use git storage.")
        s3_config = self._get_s3_config(artifact.workspace)
        prefix = f"{s3_config['prefix']}/{artifact.id}/.git"
        repo = S3GitRepo(
            lambda: self._s3_client_factory(),
            s3_config["bucket"],
            prefix,
            s3_config=s3_config,
        )
        await repo.initialize()
        return repo

    async def _resolve_git_version(self, repo, version, versions=None):
        """Resolve a version to a commit SHA: branch, tag, a recorded version name
        (artifact.versions[].version, as returned by commit), or a full 40-hex SHA."""
        if version is None or version == "latest":
            return await repo.head_async()
        if version == "stage":
            return None  # Staging area
        refs = await repo.get_refs_async()
        # Try as branch
        branch_ref = f"refs/heads/{version}".encode()
        if branch_ref in refs:
            val = refs[branch_ref]
            if val.startswith(b"ref: "):
                target = val[5:]
                if target in refs:
                    return refs[target]
            return val
        # Try as tag
        tag_ref = f"refs/tags/{version}".encode()
        if tag_ref in refs:
            val = refs[tag_ref]
            if val.startswith(b"ref: "):
                target = val[5:]
                if target in refs:
                    return refs[target]
            return val
        # Try as a recorded version name (e.g. "v1" returned by a git commit)
        for v in reversed(versions or []):
            if v.get("version") == version and v.get("sha") and re.fullmatch(r"[0-9a-f]{40}", str(v["sha"])):
                return str(v["sha"]).encode()
        # Try as a full SHA (dulwich asserts on anything else, which used to surface as a 500)
        if isinstance(version, str) and re.fullmatch(r"[0-9a-f]{40}", version):
            try:
                if await repo.has_object_async(version.encode()):
                    return version.encode()
            except Exception:
                pass
        raise ValueError(f"Cannot resolve git version '{version}' (use a branch, tag, version name or full SHA)")

    # ── Git file operations ──────────────────────────────────────────────

    async def get_git_file(
        self, user_info, artifact_id, workspace, *, file_path, version=None, silent=False,
    ):
        """Get a file from a git-storage artifact."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "get_file")
                if not silent:
                    stmt = update(ArtifactModel).where(ArtifactModel.id == artifact.id).values(
                        download_count=ArtifactModel.download_count + 1
                    )
                    await session.execute(stmt)
            repo = await self._get_git_repo(artifact)
            commit_sha = await self._resolve_git_version(repo, version, artifact.versions)
            if commit_sha is None:
                raise ValueError("No commits in repository")
            content = await repo.get_file_content_async(file_path, commit_sha)
            if content is None:
                raise FileNotFoundError(f"File '{file_path}' not found in git repo")
            return content
        finally:
            await session.close()

    async def list_git_files(
        self, user_info, artifact_id, workspace, *, path="", version=None,
    ):
        """List files in a git-storage artifact directory."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "list_files")
            repo = await self._get_git_repo(artifact)
            commit_sha = await self._resolve_git_version(repo, version, artifact.versions)
            if commit_sha is None:
                return []
            entries = await repo.list_tree_async(path, commit_sha)
            return entries
        finally:
            await session.close()

    async def put_git_file(
        self, user_info, artifact_id, workspace, *, file_path, content: bytes, branch=None,
    ):
        """Upload a file to git staging area (S3 staging prefix)."""
        validate_git_path(file_path)
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "put_file")
                config = artifact.config or {}
                default_branch = config.get("git_default_branch", "main")
                branch = validate_branch(branch or default_branch)
                # Store in S3 staging area
                s3_config = self._get_s3_config(artifact.workspace)
                staging_key = f"{s3_config['prefix']}/{artifact.id}/staging/{branch}/{file_path}"
                # Update staging metadata
                staging = convert_legacy_staging(artifact.staging) or {"files": [], "_intent": "new_version"}
                files = staging.get("files", [])
                # Remove existing entry for this path if any
                files = [f for f in files if not (isinstance(f, dict) and f.get("path") == file_path)]
                files.append({"path": file_path, "branch": branch})
                staging["files"] = files
                artifact.staging = staging
                flag_modified(artifact, "staging")
                artifact.last_modified = int(time.time())
                session.add(artifact)
            # Upload to S3 using aiohttp-based client (aiobotocore fails on GCS)
            await self.s3._async_client.put_object(
                bucket=self.s3.config.bucket,
                key=staging_key,
                body=content,
            )
            return {"path": file_path, "branch": branch, "size": len(content)}
        finally:
            await session.close()

    async def commit_git(
        self, user_info, artifact_id, workspace, *, message=None, version=None, branch=None,
    ):
        """Commit staged files to git repository."""
        from dulwich.objects import Blob, Tree, Commit as GitCommit
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "commit")
                config = artifact.config or {}
                default_branch = config.get("git_default_branch", "main")
                branch = validate_branch(branch or default_branch)
                staging = convert_legacy_staging(artifact.staging)
                if not staging or not staging.get("files"):
                    raise ValueError("No staged changes to commit.")
                staged_files = [f for f in staging.get("files", [])
                               if isinstance(f, dict) and f.get("branch", default_branch) == branch]
                if not staged_files:
                    raise ValueError(f"No staged changes for branch '{branch}'.")
                artifact_id_internal = artifact.id

            # Read staged file contents from S3
            s3_config = self._get_s3_config(artifact.workspace)

            file_contents = {}
            missing = []
            for f in staged_files:
                key = f"{s3_config['prefix']}/{artifact_id_internal}/staging/{branch}/{f['path']}"
                try:
                    data = await self.s3._async_client.get_object(
                        bucket=s3_config["bucket"], key=key,
                    )
                    file_contents[f["path"]] = data
                except Exception as e:
                    logger.warning(f"Could not read staged file {f['path']}: {e}")
                    missing.append(f["path"])

            # All-or-nothing: a commit silently missing some staged files would be a corrupt
            # partial commit that looks successful.
            if missing:
                raise ValueError(f"Staged file(s) missing from storage, nothing committed: {missing[:10]}")
            if not file_contents:
                raise ValueError("No staged file contents found.")

            # Build git objects
            repo = await self._get_git_repo(artifact)
            branch_ref = f"refs/heads/{branch}".encode()
            refs = await repo.get_refs_async()
            # Build on the TARGET branch's tip (a new branch forks from HEAD). Building on HEAD
            # and then CAS-updating the branch silently dropped every commit on a branch that
            # had diverged from the default one.
            head_sha = refs.get(branch_ref) or await repo.head_async()

            # Create blob objects
            objects_to_add = []
            blob_map = {}  # path -> blob
            for path, data in file_contents.items():
                blob = Blob.from_string(data)
                objects_to_add.append((blob, path))
                blob_map[path] = blob

            # Build tree from existing tree + new blobs
            existing_flat = {}
            if head_sha:
                from hypha_artifacts.git.merge import flatten_tree_async
                commit_obj = await repo.get_object_async(head_sha)
                existing_flat = await flatten_tree_async(repo, commit_obj.tree)

            # Overlay new files
            for path, blob in blob_map.items():
                existing_flat[path] = {"sha": blob.id, "mode": 0o100644}

            # Build tree hierarchy
            from hypha_artifacts.git.merge import build_tree_from_flat
            # First add blobs
            await repo._object_store.add_objects_async(objects_to_add)
            # Then build tree
            root_tree_sha = await build_tree_from_flat(repo, existing_flat)

            # Create commit
            now = int(time.time())
            author_name = user_info.id or "unknown"
            author_email = user_info.email or f"{author_name}@hypha-artifacts"
            author_line = f"{author_name} <{author_email}>".encode("utf-8")

            commit = GitCommit()
            commit.tree = root_tree_sha
            commit.parents = [head_sha] if head_sha else []
            commit.author = author_line
            commit.committer = author_line
            commit.author_time = now
            commit.author_timezone = 0
            commit.commit_time = now
            commit.commit_timezone = 0
            commit.encoding = b"UTF-8"
            commit.message = (message or f"Commit by {author_name}").encode("utf-8")

            await repo._object_store.add_objects_async([(commit, None)])

            # Update branch ref (compare-and-swap against the tip we built on)
            moved = await repo.set_ref_async(branch_ref, commit.id, refs.get(branch_ref))
            if moved is False:
                raise ValueError(f"Branch '{branch}' changed while committing; retry the commit.")

            # Clean up staging files from S3
            for f in staged_files:
                key = f"{s3_config['prefix']}/{artifact_id_internal}/staging/{branch}/{f['path']}"
                try:
                    await self.s3._async_client.delete_object(
                        bucket=s3_config["bucket"], key=key,
                    )
                except Exception:
                    pass

            # Update artifact: clear staging, update versions
            session2 = await self._get_session()
            try:
                async with session2.begin():
                    artifact = await self._get_artifact(session2, artifact_id)
                    staging = convert_legacy_staging(artifact.staging) or {"files": []}
                    # Remove committed files from staging
                    remaining = [f for f in staging.get("files", [])
                                if not (isinstance(f, dict) and f.get("branch", default_branch) == branch)]
                    if remaining:
                        staging["files"] = remaining
                    else:
                        artifact.staging = None
                    # Update versions
                    versions = artifact.versions or []
                    v_name = version or f"v{len(versions)}"
                    versions.append({
                        "version": v_name,
                        "comment": message or f"Commit by {author_name}",
                        "created_at": now,
                        "sha": _sha_str(commit.id),
                    })
                    artifact.versions = versions
                    artifact.file_count = len(existing_flat)
                    artifact.last_modified = now
                    flag_modified(artifact, "staging")
                    flag_modified(artifact, "versions")
                    session2.add(artifact)
            finally:
                await session2.close()

            commit_sha_str = _sha_str(commit.id)
            return {
                "sha": commit_sha_str,
                "branch": branch,
                "version": v_name,
                "files": list(file_contents.keys()),
            }
        finally:
            await session.close()

    # ── Branch management ────────────────────────────────────────────────

    async def create_branch(
        self, user_info, artifact_id, workspace, *, branch, source=None,
    ):
        """Create a new branch from source ref."""
        validate_branch(branch)
        if source is not None:
            validate_branch(source) if not re.fullmatch(r"[0-9a-f]{40}", str(source)) else None
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
            repo = await self._get_git_repo(artifact)
            if source:
                source_sha = await self._resolve_git_version(repo, source, artifact.versions)
            else:
                source_sha = await repo.head_async()
            if source_sha is None:
                raise ValueError("Cannot create branch: repository is empty")
            branch_ref = f"refs/heads/{branch}".encode()
            refs = await repo.get_refs_async()
            if branch_ref in refs:
                raise ValueError(f"Branch '{branch}' already exists")
            await repo.set_ref_async(branch_ref, source_sha)
            sha_str = source_sha.hex() if isinstance(source_sha, bytes) and len(source_sha) == 20 else source_sha.decode("ascii") if isinstance(source_sha, bytes) else str(source_sha)
            return {"branch": branch, "sha": sha_str}
        finally:
            await session.close()

    async def delete_branch(
        self, user_info, artifact_id, workspace, *, branch,
    ):
        """Delete a branch (cannot delete default branch)."""
        validate_branch(branch)
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
                config = artifact.config or {}
                default_branch = config.get("git_default_branch", "main")
            if branch == default_branch:
                raise ValueError(f"Cannot delete default branch '{default_branch}'")
            repo = await self._get_git_repo(artifact)
            branch_ref = f"refs/heads/{branch}".encode()
            refs = await repo.get_refs_async()
            if branch_ref not in refs:
                raise ValueError(f"Branch '{branch}' does not exist")
            await repo.delete_ref_async(branch_ref)
            return {"status": "deleted", "branch": branch}
        finally:
            await session.close()

    async def list_branches(
        self, user_info, artifact_id, workspace,
    ):
        """List all branches."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
                config = artifact.config or {}
                default_branch = config.get("git_default_branch", "main")
            repo = await self._get_git_repo(artifact)
            refs = await repo.get_refs_async()
            branches = []
            for ref_name, sha in refs.items():
                if ref_name.startswith(b"refs/heads/"):
                    name = ref_name[len(b"refs/heads/"):].decode("utf-8")
                    sha_str = sha.hex() if isinstance(sha, bytes) and len(sha) == 20 else sha.decode("ascii") if isinstance(sha, bytes) else str(sha)
                    branches.append({
                        "name": name,
                        "sha": sha_str,
                        "default": name == default_branch,
                    })
            return branches
        finally:
            await session.close()

    # ── Pull Request system ──────────────────────────────────────────────

    def _get_pr_store(self, artifact):
        """Get/initialize pull_requests dict in config."""
        config = artifact.config or {}
        if "pull_requests" not in config:
            config["pull_requests"] = {"next_pr_number": 1, "prs": {}}
            artifact.config = config
        return config["pull_requests"]

    async def create_pr(
        self, user_info, artifact_id, workspace, *,
        title, source_branch, target_branch=None, description="",
    ):
        """Create a pull request."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
                config = artifact.config or {}
                default_branch = config.get("git_default_branch", "main")
                target_branch = validate_branch(target_branch or default_branch)
                validate_branch(source_branch)

                if source_branch == target_branch:
                    raise ValueError("Source and target branches must differ")

                # Verify branches exist
                repo = await self._get_git_repo(artifact)
                refs = await repo.get_refs_async()
                src_ref = f"refs/heads/{source_branch}".encode()
                tgt_ref = f"refs/heads/{target_branch}".encode()
                if src_ref not in refs:
                    raise ValueError(f"Source branch '{source_branch}' does not exist")
                if tgt_ref not in refs:
                    raise ValueError(f"Target branch '{target_branch}' does not exist")

                pr_store = self._get_pr_store(artifact)
                pr_number = pr_store["next_pr_number"]
                pr_store["next_pr_number"] = pr_number + 1

                now = int(time.time())
                src_sha = refs[src_ref]
                tgt_sha = refs[tgt_ref]
                src_str = src_sha.hex() if isinstance(src_sha, bytes) and len(src_sha) == 20 else src_sha.decode("ascii") if isinstance(src_sha, bytes) else str(src_sha)
                tgt_str = tgt_sha.hex() if isinstance(tgt_sha, bytes) and len(tgt_sha) == 20 else tgt_sha.decode("ascii") if isinstance(tgt_sha, bytes) else str(tgt_sha)

                pr = {
                    "pr_number": pr_number,
                    "title": title,
                    "description": description,
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                    "source_sha": src_str,
                    "target_sha": tgt_str,
                    "status": "open",
                    "created_by": user_info.id,
                    "created_at": now,
                    "updated_at": now,
                    "merged_at": None,
                    "closed_at": None,
                    "merge_sha": None,
                    "merge_type": None,
                    "reviews": [],
                }
                pr_store["prs"][str(pr_number)] = pr
                flag_modified(artifact, "config")
                session.add(artifact)
            return pr
        finally:
            await session.close()

    async def get_pr(
        self, user_info, artifact_id, workspace, *, pr_number,
    ):
        """Get a pull request."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
                pr_store = self._get_pr_store(artifact)
                pr = pr_store["prs"].get(str(pr_number))
                if not pr:
                    raise KeyError(f"PR #{pr_number} not found")
                return pr
        finally:
            await session.close()

    async def list_prs(
        self, user_info, artifact_id, workspace, *, status=None, limit=20, offset=0,
    ):
        """List pull requests."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
                pr_store = self._get_pr_store(artifact)
                prs = list(pr_store["prs"].values())
                if status:
                    prs = [p for p in prs if p["status"] == status]
                prs.sort(key=lambda p: p["created_at"], reverse=True)
                return prs[offset:offset + limit]
        finally:
            await session.close()

    async def update_pr(
        self, user_info, artifact_id, workspace, *, pr_number, title=None, description=None,
    ):
        """Update PR title/description."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
                pr_store = self._get_pr_store(artifact)
                pr = pr_store["prs"].get(str(pr_number))
                if not pr:
                    raise KeyError(f"PR #{pr_number} not found")
                if pr["status"] != "open":
                    raise ValueError(f"PR #{pr_number} is not open")
                if title:
                    pr["title"] = title
                if description is not None:
                    pr["description"] = description
                pr["updated_at"] = int(time.time())
                flag_modified(artifact, "config")
                session.add(artifact)
            return pr
        finally:
            await session.close()

    async def close_pr(
        self, user_info, artifact_id, workspace, *, pr_number, comment=None,
    ):
        """Close a PR without merging."""
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "edit")
                pr_store = self._get_pr_store(artifact)
                pr = pr_store["prs"].get(str(pr_number))
                if not pr:
                    raise KeyError(f"PR #{pr_number} not found")
                if pr["status"] != "open":
                    raise ValueError(f"PR #{pr_number} is not open")
                now = int(time.time())
                pr["status"] = "closed"
                pr["closed_at"] = now
                pr["updated_at"] = now
                if comment:
                    pr["close_comment"] = comment
                flag_modified(artifact, "config")
                session.add(artifact)
            return pr
        finally:
            await session.close()

    async def merge_pr(
        self, user_info, artifact_id, workspace, *,
        pr_number, merge_strategy="auto", comment=None, delete_branch=False,
    ):
        """Merge a PR."""
        from hypha_artifacts.git.merge import perform_merge_async
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "commit")
                pr_store = self._get_pr_store(artifact)
                pr = pr_store["prs"].get(str(pr_number))
                if not pr:
                    raise KeyError(f"PR #{pr_number} not found")
                if pr["status"] != "open":
                    raise ValueError(f"PR #{pr_number} is not open")
                source_branch = pr["source_branch"]
                target_branch = pr["target_branch"]

            repo = await self._get_git_repo(artifact)
            await repo.ensure_packs_loaded()

            author_name = user_info.id or "unknown"
            author_email = user_info.email or f"{author_name}@hypha-artifacts"
            merge_msg = comment or f"Merge PR #{pr_number}: {pr['title']}"

            result = await perform_merge_async(
                repo, target_branch, source_branch,
                strategy=merge_strategy,
                author_name=author_name,
                author_email=author_email,
                message=merge_msg,
            )

            if result["status"] == "conflict":
                return {
                    "status": "conflict",
                    "conflicts": result["conflicts"],
                }

            # Update PR
            now = int(time.time())
            session2 = await self._get_session()
            try:
                async with session2.begin():
                    artifact = await self._get_artifact(session2, artifact_id)
                    pr_store = self._get_pr_store(artifact)
                    pr = pr_store["prs"][str(pr_number)]
                    pr["status"] = "merged"
                    pr["merged_at"] = now
                    pr["updated_at"] = now
                    pr["merge_sha"] = result["merge_sha"]
                    pr["merge_type"] = result["merge_type"]
                    flag_modified(artifact, "config")
                    session2.add(artifact)
            finally:
                await session2.close()

            # Delete source branch if requested
            branch_deleted = False
            if delete_branch:
                try:
                    branch_ref = f"refs/heads/{source_branch}".encode()
                    await repo.delete_ref_async(branch_ref)
                    branch_deleted = True
                except Exception:
                    pass

            return {
                "status": "merged",
                "merge_sha": result["merge_sha"],
                "merge_type": result["merge_type"],
                "source_branch_deleted": branch_deleted,
            }
        finally:
            await session.close()

    async def submit_review(
        self, user_info, artifact_id, workspace, *,
        pr_number, verdict, comment="",
    ):
        """Submit a review on a PR."""
        if verdict not in ("approve", "request_changes", "comment"):
            raise ValueError(f"Invalid verdict: {verdict}")
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
                pr_store = self._get_pr_store(artifact)
                pr = pr_store["prs"].get(str(pr_number))
                if not pr:
                    raise KeyError(f"PR #{pr_number} not found")
                if pr["status"] != "open":
                    raise ValueError(f"PR #{pr_number} is not open")
                review = {
                    "review_id": f"r_{str(uuid.uuid7())[:12]}",
                    "reviewer": user_info.id,
                    "verdict": verdict,
                    "comment": comment,
                    "created_at": int(time.time()),
                }
                pr["reviews"].append(review)
                pr["updated_at"] = int(time.time())
                flag_modified(artifact, "config")
                session.add(artifact)
            return review
        finally:
            await session.close()

    async def get_diff(
        self, user_info, artifact_id, workspace, *,
        base_version, head_version, include_content=False,
    ):
        """Get diff between two versions/branches."""
        from hypha_artifacts.git.merge import compute_diff_async
        artifact_id = self._resolve_artifact_id(artifact_id, workspace)
        session = await self._get_session()
        try:
            async with session.begin():
                artifact, parent = await self._get_artifact_with_parent(session, artifact_id)
                self._check_permission_or_raise(artifact, parent, user_info, "read")
            repo = await self._get_git_repo(artifact)
            await repo.ensure_packs_loaded()
            base_sha = await self._resolve_git_version(repo, base_version, artifact.versions)
            head_sha = await self._resolve_git_version(repo, head_version, artifact.versions)
            if not base_sha or not head_sha:
                raise ValueError("Cannot diff: one or both versions not found")
            return await compute_diff_async(repo, base_sha, head_sha, include_content=include_content)
        finally:
            await session.close()


def _zip_len(names) -> int:
    from datetime import datetime
    from stat import S_IFREG
    from stream_zip import stream_zip, NO_COMPRESSION_64
    now = datetime.now()
    return sum(len(c) for c in stream_zip([(n, now, S_IFREG | 0o600, NO_COMPRESSION_64, (b"",)) for n in names]))


_ZIP_OVERHEAD: dict = {}
_ZIP_BASE: dict = {}


def _zip_member_overhead(name: str) -> int:
    """Bytes one ZIP64 stored member adds besides its data (local header, data descriptor,
    central-directory entry). Depends only on the encoded name length — measured with
    stream-zip itself as the DIFFERENCE between archives with and without the member (ZIP64
    archives also carry a one-off end record + locator, which must not be counted per
    member), memoised per length."""
    raw = name.encode("utf-8")
    key = (len(raw), raw.isascii())
    v = _ZIP_OVERHEAD.get(key)
    if v is None:
        probe = ("a" * key[0]) if key[1] else name
        v = _ZIP_OVERHEAD[key] = _zip_len(["r", probe]) - _zip_len(["r"])
    return v


def _zip_base(nonempty: bool) -> int:
    """Archive-level bytes: end-of-central-directory (+ ZIP64 end record/locator if any member)."""
    if nonempty not in _ZIP_BASE:
        _ZIP_BASE[nonempty] = (_zip_len(["r"]) - _zip_member_overhead("s")) if nonempty else _zip_len([])
    return _ZIP_BASE[nonempty]


def _calculate_zip_size(file_info):
    """Exact ZIP size for Content-Length (ZIP64 stored members, exactly as streamed).

    ZIP64 (not zip32): members or archives over 4 GiB used to fail MID-STREAM, after a 200
    and a Content-Length had been sent — a corrupt download. Overheads are measured with
    stream-zip itself (never a hand-kept byte formula: that was once 2 bytes short per member
    and uvicorn aborted every zip)."""
    file_info = list(file_info)
    total = _zip_base(bool(file_info))
    for path, size in file_info:
        total += _zip_member_overhead(path) + int(size)
    return total
