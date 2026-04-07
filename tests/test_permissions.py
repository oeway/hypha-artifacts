"""Tests for permission system — artifact-level, parent inheritance, workspace scope."""

import pytest
import httpx

from tests.conftest import make_user, make_token

# ── Permission expansion tests ───────────────────────────────────────────────

def test_permission_expansion():
    """Test that permission codes expand correctly."""
    from hypha_artifacts.artifact import expand_permission

    assert "read" in expand_permission("r")
    assert "edit" not in expand_permission("r")
    assert "edit" in expand_permission("rw")
    assert "delete" not in expand_permission("rw")
    assert "delete" in expand_permission("*")
    assert expand_permission("n") == []
    assert "list" in expand_permission("l")
    assert "draft" in expand_permission("l+")


def test_composite_permission_expansion():
    """Composite permissions like 'draft+attach+commit' split on +."""
    from hypha_artifacts.artifact import expand_permission

    result = expand_permission("draft+attach+commit")
    assert "draft" in result
    assert "attach" in result
    assert "commit" in result


# ── Artifact-level permission tests ──────────────────────────────────────────

async def test_artifact_permission_overrides_workspace(controller):
    """Artifact-level permission grants access even without workspace permission."""
    owner = make_user("perm-owner", "perm-ws")
    reader = make_user("perm-reader", "other-ws")  # No perm in perm-ws

    # Create artifact with reader having "r" permission
    await controller.create(
        owner, "perm-ws",
        alias="shared-read",
        manifest={"name": "shared"},
        config={"permissions": {"perm-reader": "r"}},
    )

    # Reader can read even without workspace permission
    data = await controller.read(reader, "shared-read", "perm-ws")
    assert data["manifest"]["name"] == "shared"

    # Reader cannot edit (only has "r")
    with pytest.raises(PermissionError):
        await controller.edit(
            reader, "shared-read", "perm-ws",
            manifest={"name": "hacked"},
        )


async def test_wildcard_permission_grants_all(controller):
    """Artifact permission '*' grants all operations including delete."""
    owner = make_user("perm-owner2", "perm-ws")
    collaborator = make_user("perm-collab", "other-ws")

    await controller.create(
        owner, "perm-ws",
        alias="wildcard-perm",
        manifest={"name": "test"},
        config={"permissions": {"perm-collab": "*"}},
    )

    # Collaborator can edit
    await controller.edit(
        collaborator, "wildcard-perm", "perm-ws",
        manifest={"name": "edited"},
    )

    # Collaborator can delete
    await controller.delete(collaborator, "wildcard-perm", "perm-ws")


async def test_anonymous_user_global_permission(controller):
    """Global '*' permission in artifact config allows anonymous access."""
    owner = make_user("perm-owner3", "perm-ws")
    from hypha_artifacts.models import UserInfo, ScopeInfo
    anon = UserInfo(id="anonymous", is_anonymous=True, roles=[], scope=ScopeInfo(workspaces={}))

    await controller.create(
        owner, "perm-ws",
        alias="public-artifact",
        manifest={"name": "public"},
        config={"permissions": {"*": "r"}},
    )

    # Anonymous can read
    data = await controller.read(anon, "public-artifact", "perm-ws")
    assert data["manifest"]["name"] == "public"

    # Anonymous cannot edit
    with pytest.raises(PermissionError):
        await controller.edit(
            anon, "public-artifact", "perm-ws",
            manifest={"name": "hacked"},
        )


async def test_authenticated_user_at_permission(controller):
    """'@' permission grants access to any authenticated (non-anonymous) user."""
    owner = make_user("perm-owner4", "perm-ws")
    other = make_user("some-user", "other-ws")

    await controller.create(
        owner, "perm-ws",
        alias="auth-artifact",
        manifest={"name": "for-authenticated"},
        config={"permissions": {"@": "r"}},
    )

    # Authenticated user can read
    data = await controller.read(other, "auth-artifact", "perm-ws")
    assert data["manifest"]["name"] == "for-authenticated"


async def test_parent_permission_inheritance(controller):
    """Child artifact inherits permission from parent collection."""
    owner = make_user("perm-owner5", "perm-ws")
    reader = make_user("perm-child-reader", "other-ws")

    # Create parent collection with reader permission
    parent = await controller.create(
        owner, "perm-ws",
        alias="perm-collection",
        manifest={"name": "Collection"},
        type="collection",
        config={"permissions": {"perm-child-reader": "r"}},
    )

    # Create child without explicit permission for reader
    await controller.create(
        owner, "perm-ws",
        alias="perm-child",
        manifest={"name": "Child"},
        parent_id="perm-collection",
    )

    # Reader can access child through parent permission
    data = await controller.read(reader, "perm-child", "perm-ws")
    assert data["manifest"]["name"] == "Child"


async def test_workspace_permission_fallback(controller):
    """When no artifact-level or parent permission, workspace permission is checked."""
    ws_user = make_user("ws-user", "perm-ws")
    outside_user = make_user("outside-user", "other-ws")

    await controller.create(
        ws_user, "perm-ws",
        alias="ws-perm-test",
        manifest={"name": "workspace-scoped"},
    )

    # ws-user can read (has workspace permission)
    data = await controller.read(ws_user, "ws-perm-test", "perm-ws")
    assert data["manifest"]["name"] == "workspace-scoped"

    # outside-user cannot read (no workspace permission, no artifact permission)
    with pytest.raises(PermissionError):
        await controller.read(outside_user, "ws-perm-test", "perm-ws")


async def test_permission_isolation_between_artifacts(controller):
    """Permission on one artifact does not grant access to another."""
    owner = make_user("iso-owner", "perm-ws")
    reader = make_user("iso-reader", "other-ws")

    await controller.create(
        owner, "perm-ws",
        alias="artifact-a",
        manifest={"name": "A"},
        config={"permissions": {"iso-reader": "r"}},
    )
    await controller.create(
        owner, "perm-ws",
        alias="artifact-b",
        manifest={"name": "B"},
        # No permission for iso-reader
    )

    # Can read A
    await controller.read(reader, "artifact-a", "perm-ws")

    # Cannot read B
    with pytest.raises(PermissionError):
        await controller.read(reader, "artifact-b", "perm-ws")


async def test_create_requires_workspace_permission(controller):
    """Creating an artifact requires write permission on the workspace."""
    no_perm_user = make_user("no-perm", "other-ws")

    with pytest.raises(PermissionError):
        await controller.create(
            no_perm_user, "perm-ws",
            alias="unauthorized",
            manifest={"name": "test"},
        )


async def test_delete_requires_admin_or_star(controller):
    """Delete requires '*' artifact permission or admin workspace permission."""
    owner = make_user("del-owner", "perm-ws")
    rw_user = make_user("del-rw", "other-ws")

    await controller.create(
        owner, "perm-ws",
        alias="del-test",
        manifest={"name": "to-delete"},
        config={"permissions": {"del-rw": "rw"}},
    )

    # rw permission doesn't include delete
    with pytest.raises(PermissionError):
        await controller.delete(rw_user, "del-test", "perm-ws")


# ── HTTP permission tests ────────────────────────────────────────────────────

async def test_http_unauthorized_returns_401(client):
    """Requests without auth token return 401 on artifact read."""
    # List may not require auth, but reading a specific artifact does
    token = make_token("auth-test-user", "auth-test-ws")
    await client.post(
        "/api/auth-test-ws/artifacts",
        headers={"Authorization": f"Bearer {token}"},
        json={"alias": "auth-check", "manifest": {"name": "test"}},
    )
    # Try to read without token
    resp = await client.get("/api/auth-test-ws/artifacts/auth-check")
    assert resp.status_code in (401, 403)


async def test_http_cross_workspace_denied(client, workspace):
    """User with token for one workspace cannot access another's artifacts."""
    token = make_token("restricted-user", "restricted-ws")

    # Create artifact in restricted workspace
    resp = await client.post(
        "/api/restricted-ws/artifacts",
        headers={"Authorization": f"Bearer {token}"},
        json={"alias": "private", "manifest": {"name": "private"}},
    )
    assert resp.status_code == 200

    # Try to access with different workspace token
    other_token = make_token("other-user", "other-ws")
    resp = await client.get(
        "/api/restricted-ws/artifacts/private",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert resp.status_code == 403


async def test_http_admin_token_full_access(client, admin_token, workspace):
    """Admin token should have full access to any workspace."""
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"alias": "admin-created", "manifest": {"name": "by-admin"}},
    )
    assert resp.status_code == 200

    resp = await client.get(
        f"/api/{workspace}/artifacts/admin-created",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "by-admin"
