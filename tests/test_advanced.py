"""Advanced tests — versioning, discard, secrets, filters, permissions, edge cases.

Ported from hypha test_artifact.py scenarios to HTTP endpoint tests.
"""

import json
import pytest
import httpx

from tests.conftest import make_token, make_user

pytestmark = pytest.mark.asyncio


def auth(token: str):
    return {"Authorization": f"Bearer {token}"}


# ─── Versioning tests ─────────────────────────────────────────────────────────


async def test_versioning_create_and_commit(client, user_token, workspace):
    """Create staged artifact, commit multiple versions."""
    # Create staged
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "versioned", "manifest": {"name": "V1"}, "type": "dataset", "stage": True},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["staging"] is not None
    assert data["versions"] == []

    # Commit v0
    resp = await client.post(
        f"/api/{workspace}/artifacts/versioned/commit",
        json={"comment": "Initial version"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["versions"]) == 1
    assert data["versions"][0]["version"] == "v0"
    assert data["versions"][0]["comment"] == "Initial version"
    assert data["staging"] is None

    # Edit with stage=True creates edit_version intent (updates last version)
    resp = await client.put(
        f"/api/{workspace}/artifacts/versioned",
        json={"manifest": {"name": "V1 update"}, "stage": True},
        headers=auth(user_token),
    )
    assert resp.status_code == 200

    # Commit with edit_version intent — updates v0, doesn't create v1
    resp = await client.post(
        f"/api/{workspace}/artifacts/versioned/commit",
        json={"comment": "Updated version"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["versions"]) == 1  # Still v0, just updated
    assert data["versions"][0]["comment"] == "Updated version"
    assert data["manifest"]["name"] == "V1 update"


async def test_commit_custom_version_name(client, user_token, workspace):
    """Commit with a custom version name."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "custom-ver", "manifest": {"name": "Test"}, "stage": True},
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts/custom-ver/commit",
        json={"version": "release-1.0", "comment": "Release"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["versions"][0]["version"] == "release-1.0"


async def test_commit_without_staging_fails(client, user_token, workspace):
    """Committing without staged changes should fail."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "no-staging", "manifest": {"name": "NoStage"}, "type": "generic"},
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts/no-staging/commit",
        json={},
        headers=auth(user_token),
    )
    assert resp.status_code == 400


async def test_edit_version_intent(client, user_token, workspace):
    """Edit with stage=True should set edit_version intent (updates last version)."""
    # Create with initial version
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "edit-ver", "manifest": {"name": "Initial"}, "type": "generic"},
        headers=auth(user_token),
    )
    # Edit staged
    resp = await client.put(
        f"/api/{workspace}/artifacts/edit-ver",
        json={"manifest": {"name": "Edited"}, "stage": True},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["staging"] is not None

    # Commit should update last version (edit_version intent), not create new
    resp = await client.post(
        f"/api/{workspace}/artifacts/edit-ver/commit",
        json={"comment": "Updated existing"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["versions"]) == 1  # Still 1 version, just updated
    assert data["versions"][0]["comment"] == "Updated existing"


# ─── Discard tests ─────────────────────────────────────────────────────────────


async def test_discard_staged_changes(client, user_token, workspace):
    """Discard staged changes reverts to committed state."""
    # Create staged
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "discard-me", "manifest": {"name": "Original"}, "stage": True},
        headers=auth(user_token),
    )

    # Upload a staged file
    await client.put(
        f"/api/{workspace}/artifacts/discard-me/files/temp.txt?stage=true",
        content=b"temporary data",
        headers=auth(user_token),
    )

    # Discard
    resp = await client.post(
        f"/api/{workspace}/artifacts/discard-me/discard",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    # Verify staging is cleared
    resp = await client.get(
        f"/api/{workspace}/artifacts/discard-me",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["staging"] is None


async def test_discard_no_staging_fails(client, user_token, workspace):
    """Discard without staging should return error."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "no-discard", "manifest": {"name": "Clean"}, "type": "generic"},
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts/no-discard/discard",
        headers=auth(user_token),
    )
    assert resp.status_code == 400


async def test_discard_preserves_committed(client, user_token, workspace):
    """Discard should not affect committed data."""
    # Create and commit
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "discard-safe", "manifest": {"name": "Committed"}, "stage": True},
        headers=auth(user_token),
    )
    await client.put(
        f"/api/{workspace}/artifacts/discard-safe/files/keep.txt?stage=true",
        content=b"keep this",
        headers=auth(user_token),
    )
    await client.post(
        f"/api/{workspace}/artifacts/discard-safe/commit",
        json={"comment": "v0"},
        headers=auth(user_token),
    )

    # Stage new changes
    await client.put(
        f"/api/{workspace}/artifacts/discard-safe",
        json={"manifest": {"name": "Changed"}, "stage": True},
        headers=auth(user_token),
    )

    # Discard
    resp = await client.post(
        f"/api/{workspace}/artifacts/discard-safe/discard",
        headers=auth(user_token),
    )
    assert resp.status_code == 200

    # Committed manifest should be unchanged
    resp = await client.get(
        f"/api/{workspace}/artifacts/discard-safe",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["manifest"]["name"] == "Committed"
    assert len(data["versions"]) == 1


# ─── Secret management tests ──────────────────────────────────────────────────


async def test_secret_management(client, admin_token, user_token, workspace):
    """Set and get secrets on an artifact."""
    # Create artifact as admin (to have get_secret permission)
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "with-secrets", "manifest": {"name": "Secret"}, "type": "generic"},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200

    # Set secrets
    resp = await client.put(
        f"/api/{workspace}/artifacts/with-secrets/secrets",
        json={"api_key": "sk-12345", "password": "hunter2"},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200

    # Get all secrets
    resp = await client.get(
        f"/api/{workspace}/artifacts/with-secrets/secrets",
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    secrets = resp.json()
    assert secrets["api_key"] == "sk-12345"
    assert secrets["password"] == "hunter2"

    # Get specific key
    resp = await client.get(
        f"/api/{workspace}/artifacts/with-secrets/secrets?keys=api_key",
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    assert resp.json() == {"api_key": "sk-12345"}


async def test_secrets_not_in_read_response(client, admin_token, workspace):
    """Secrets should not appear in read() response."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "hidden-secrets",
            "manifest": {"name": "Secret"},
            "type": "generic",
            "secrets": {"key": "value"},
        },
        headers=auth(admin_token),
    )
    resp = await client.get(
        f"/api/{workspace}/artifacts/hidden-secrets",
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "secrets" not in data or data.get("secrets") is None


# ─── Advanced search / filter tests ───────────────────────────────────────────


async def test_search_in_manifest(client, user_token, workspace):
    """Search by manifest field values."""
    # Create artifacts with different tags
    for i, tags in enumerate([["ml", "vision"], ["ml", "nlp"], ["data", "tabular"]]):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": f"tagged-{i}",
                "manifest": {"name": f"Item {i}", "tags": tags, "category": "research"},
                "type": "dataset",
            },
            headers=auth(user_token),
        )

    # Search by keyword in manifest
    resp = await client.get(
        "/api/search",
        params={"keywords": "vision"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    results = resp.json()
    assert any("vision" in str(r.get("manifest", {})) for r in results)


async def test_search_with_manifest_filters(client, user_token, workspace):
    """Search with manifest-level filters ($like, exact match)."""
    for i, category in enumerate(["image-classification", "text-generation", "image-segmentation"]):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": f"model-{category}",
                "manifest": {"name": f"Model {i}", "category": category},
                "type": "model",
            },
            headers=auth(user_token),
        )

    # Search with manifest filter ($like wildcard)
    resp = await client.post(
        "/api/search",
        json={
            "filters": {
                "type": "model",
                "workspace": workspace,
                "manifest": {"category": {"$like": "image*"}},
            },
        },
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) == 2
    categories = [r["manifest"]["category"] for r in results]
    assert all(c.startswith("image") for c in categories)


async def test_search_with_array_filters(client, user_token, workspace):
    """Search with $in and $all array operators in manifest."""
    for i, tags in enumerate([["a", "b", "c"], ["b", "c", "d"], ["x", "y"]]):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": f"arr-filter-{i}",
                "manifest": {"name": f"AF {i}", "tags": tags},
                "type": "generic",
            },
            headers=auth(user_token),
        )

    # $all — must contain all specified tags
    resp = await client.post(
        "/api/search",
        json={
            "filters": {
                "workspace": workspace,
                "manifest": {"tags": {"$all": ["b", "c"]}},
            },
        },
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) == 2  # First two have both b and c


async def test_list_with_order_by(client, user_token, workspace):
    """List artifacts with different ordering."""
    for i in range(3):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": f"ordered-{i}", "manifest": {"name": f"O{i}"}, "type": "generic"},
            headers=auth(user_token),
        )

    # Default order (created_at desc)
    resp = await client.get(
        f"/api/{workspace}/artifacts",
        params={"order_by": "last_modified"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) >= 3


async def test_list_with_pagination(client, user_token, workspace):
    """List artifacts with offset and limit."""
    for i in range(5):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": f"paginated-{i}", "manifest": {"name": f"P{i}"}, "type": "generic"},
            headers=auth(user_token),
        )

    # Get first 2
    resp = await client.get(
        f"/api/{workspace}/artifacts",
        params={"limit": 2, "offset": 0},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    page1 = resp.json()
    assert len(page1) == 2

    # Get next 2
    resp = await client.get(
        f"/api/{workspace}/artifacts",
        params={"limit": 2, "offset": 2},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    page2 = resp.json()
    assert len(page2) == 2

    # Should be different items
    assert page1[0]["alias"] != page2[0]["alias"]


# ─── Permission tests ─────────────────────────────────────────────────────────


async def test_collection_permission_inheritance(client, user_token, workspace):
    """Child artifacts inherit permissions from parent collection."""
    # Create collection with public read
    await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "public-collection",
            "manifest": {"name": "Public"},
            "type": "collection",
            "config": {"permissions": {"*": "r"}},
        },
        headers=auth(user_token),
    )

    # Add child
    await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "public-child",
            "parent_id": f"{workspace}/public-collection",
            "manifest": {"name": "Child"},
            "type": "dataset",
        },
        headers=auth(user_token),
    )

    # Another user (with only read on workspace) should be able to read child
    reader_token = make_token("reader", workspace, "user")
    resp = await client.get(
        f"/api/{workspace}/artifacts/public-child",
        headers=auth(reader_token),
    )
    assert resp.status_code == 200


async def test_workspace_specific_permissions(client, workspace):
    """Different users have different permissions in workspace."""
    # Owner (admin) creates artifact
    owner_token = make_token("owner", workspace, "admin")
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "perm-test", "manifest": {"name": "Perms"}, "type": "generic"},
        headers=auth(owner_token),
    )

    # User with read-only should not be able to edit
    readonly_token = make_token("readonly", "other-ws")
    resp = await client.put(
        f"/api/{workspace}/artifacts/perm-test",
        json={"manifest": {"name": "Hacked"}},
        headers=auth(readonly_token),
    )
    assert resp.status_code == 403


# ─── File operation edge cases ─────────────────────────────────────────────────


async def test_upload_nested_directory_files(client, user_token, workspace):
    """Upload files in nested directories."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "nested-files", "manifest": {"name": "Nested"}, "type": "generic"},
        headers=auth(user_token),
    )

    paths = ["a/b/c.txt", "a/b/d.txt", "a/e.txt", "root.txt"]
    for path in paths:
        resp = await client.put(
            f"/api/{workspace}/artifacts/nested-files/files/{path}",
            content=f"content of {path}".encode(),
            headers=auth(user_token),
        )
        assert resp.status_code == 200

    # List all files
    resp = await client.get(
        f"/api/{workspace}/artifacts/nested-files/files",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    files = resp.json()
    assert len(files) == 4


async def test_overwrite_existing_file(client, user_token, workspace):
    """Overwriting an existing file should update content."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "overwrite-file", "manifest": {"name": "Overwrite"}, "type": "generic"},
        headers=auth(user_token),
    )

    # Upload v1
    await client.put(
        f"/api/{workspace}/artifacts/overwrite-file/files/data.txt",
        content=b"version 1",
        headers=auth(user_token),
    )

    # Upload v2 (overwrite)
    await client.put(
        f"/api/{workspace}/artifacts/overwrite-file/files/data.txt",
        content=b"version 2",
        headers=auth(user_token),
    )

    # Download should return v2
    resp = await client.get(
        f"/api/{workspace}/artifacts/overwrite-file/files/data.txt",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.content == b"version 2"


async def test_list_files_with_prefix(client, user_token, workspace):
    """List files with a prefix filter."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "prefix-files", "manifest": {"name": "Prefix"}, "type": "generic"},
        headers=auth(user_token),
    )
    for name in ["data/train.csv", "data/test.csv", "models/model.bin", "README.md"]:
        await client.put(
            f"/api/{workspace}/artifacts/prefix-files/files/{name}",
            content=f"content of {name}".encode(),
            headers=auth(user_token),
        )

    # List only data/ files
    resp = await client.get(
        f"/api/{workspace}/artifacts/prefix-files/files",
        params={"prefix": "data/"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    files = resp.json()
    assert len(files) == 2
    assert all(f["path"].startswith("data/") for f in files)


# ─── Edge cases ───────────────────────────────────────────────────────────────


async def test_artifact_not_found(client, user_token, workspace):
    """Reading nonexistent artifact returns 404."""
    resp = await client.get(
        f"/api/{workspace}/artifacts/does-not-exist",
        headers=auth(user_token),
    )
    assert resp.status_code == 404


async def test_reserved_alias_rejected(client, user_token, workspace):
    """Reserved aliases should be rejected."""
    for alias in ["-", "~", "_"]:
        resp = await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": alias, "manifest": {"name": "Bad"}, "type": "generic"},
            headers=auth(user_token),
        )
        assert resp.status_code == 400, f"Alias '{alias}' should be rejected"


async def test_create_without_manifest_fails(client, user_token, workspace):
    """Creating artifact without manifest should fail."""
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "no-manifest", "type": "generic"},
        headers=auth(user_token),
    )
    assert resp.status_code == 400


async def test_auto_generated_alias(client, user_token, workspace):
    """Alias should be auto-generated if not provided."""
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"manifest": {"name": "Auto alias"}, "type": "generic"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["alias"].startswith("artifact-")


async def test_view_count_increments(client, user_token, workspace):
    """Each read should increment view count."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "view-counter", "manifest": {"name": "Views"}, "type": "generic"},
        headers=auth(user_token),
    )

    # Read multiple times
    for _ in range(3):
        await client.get(
            f"/api/{workspace}/artifacts/view-counter",
            headers=auth(user_token),
        )

    resp = await client.get(
        f"/api/{workspace}/artifacts/view-counter",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["view_count"] >= 3
