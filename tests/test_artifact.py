"""Test artifact CRUD, files, permissions, search via HTTP endpoints."""

import pytest
import httpx

from tests.conftest import make_token, make_user

pytestmark = pytest.mark.asyncio


# ─── Helpers ──────────────────────────────────────────────────────────────────

def auth(token: str):
    return {"Authorization": f"Bearer {token}"}


# ─── Auth endpoint tests ─────────────────────────────────────────────────────

async def test_create_token_with_admin(client, admin_token, workspace):
    """Admin can generate scoped tokens."""
    resp = await client.post(
        "/api/auth/token",
        json={"workspace": workspace, "user_id": "agent-1", "expires_in": 600},
        headers=auth(admin_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["workspace"] == workspace
    assert data["user_id"] == "agent-1"
    assert "token" in data


async def test_auth_required(client):
    """Endpoints that need auth should reject unauthenticated requests."""
    resp = await client.post(
        "/api/test-workspace/artifacts",
        json={"manifest": {"name": "test"}},
    )
    assert resp.status_code in [401, 403]


# ─── Artifact CRUD tests ─────────────────────────────────────────────────────

async def test_create_and_read_artifact(client, user_token, workspace):
    """Create an artifact and read it back."""
    # Create
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "my-dataset",
            "manifest": {"name": "My Dataset", "description": "Test dataset"},
            "type": "dataset",
        },
        headers=auth(user_token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["alias"] == "my-dataset"
    assert data["id"] == f"{workspace}/my-dataset"
    assert data["manifest"]["name"] == "My Dataset"
    assert data["type"] == "dataset"

    # Read
    resp = await client.get(
        f"/api/{workspace}/artifacts/my-dataset",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["manifest"]["name"] == "My Dataset"
    assert data["view_count"] >= 1


async def test_create_artifact_staged(client, user_token, workspace):
    """Create artifact in staging mode, then commit."""
    # Create staged
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "staged-artifact",
            "manifest": {"name": "Staged"},
            "type": "generic",
            "stage": True,
        },
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["staging"] is not None

    # Commit
    resp = await client.post(
        f"/api/{workspace}/artifacts/staged-artifact/commit",
        json={"comment": "First commit"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["staging"] is None
    assert len(data["versions"]) == 1
    assert data["versions"][0]["comment"] == "First commit"


async def test_edit_artifact(client, user_token, workspace):
    """Edit an artifact's manifest."""
    # Create
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "editable", "manifest": {"name": "Before"}, "type": "generic"},
        headers=auth(user_token),
    )
    # Edit
    resp = await client.put(
        f"/api/{workspace}/artifacts/editable",
        json={"manifest": {"name": "After", "description": "Updated"}},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "After"


async def test_delete_artifact(client, user_token, workspace):
    """Delete an artifact."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "to-delete", "manifest": {"name": "Delete me"}, "type": "generic"},
        headers=auth(user_token),
    )
    resp = await client.delete(
        f"/api/{workspace}/artifacts/to-delete",
        headers=auth(user_token),
    )
    assert resp.status_code == 200

    # Should be gone
    resp = await client.get(
        f"/api/{workspace}/artifacts/to-delete",
        headers=auth(user_token),
    )
    assert resp.status_code == 404


async def test_list_artifacts(client, user_token, workspace):
    """List artifacts in a workspace."""
    for i in range(3):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": f"list-item-{i}", "manifest": {"name": f"Item {i}"}, "type": "generic"},
            headers=auth(user_token),
        )
    resp = await client.get(
        f"/api/{workspace}/artifacts",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) >= 3


async def test_duplicate_alias_rejected(client, user_token, workspace):
    """Creating artifact with same alias without overwrite should fail."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "unique-name", "manifest": {"name": "First"}, "type": "generic"},
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "unique-name", "manifest": {"name": "Second"}, "type": "generic"},
        headers=auth(user_token),
    )
    assert resp.status_code == 409


async def test_overwrite_artifact(client, user_token, workspace):
    """Overwrite an existing artifact."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "overwrite-me", "manifest": {"name": "V1"}, "type": "generic"},
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "overwrite-me", "manifest": {"name": "V2"}, "type": "generic", "overwrite": True},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "V2"


# ─── Collection / parent-child tests ─────────────────────────────────────────

async def test_collection_with_children(client, user_token, workspace):
    """Create a collection and add children."""
    # Create collection
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "my-collection",
            "manifest": {"name": "Test Collection"},
            "type": "collection",
            "config": {"permissions": {"*": "r", "@": "rw+"}},
        },
        headers=auth(user_token),
    )
    assert resp.status_code == 200

    # Add children
    for i in range(3):
        resp = await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": f"child-{i}",
                "parent_id": f"{workspace}/my-collection",
                "manifest": {"name": f"Child {i}"},
                "type": "dataset",
            },
            headers=auth(user_token),
        )
        assert resp.status_code == 200, resp.text

    # List children
    resp = await client.get(
        f"/api/{workspace}/artifacts",
        params={"parent_id": f"{workspace}/my-collection"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    children = resp.json()
    assert len(children) == 3

    # Read collection should have child count
    resp = await client.get(
        f"/api/{workspace}/artifacts/my-collection",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["child_count"] == 3


# ─── File operation tests ────────────────────────────────────────────────────

async def test_upload_and_download_file(client, user_token, workspace):
    """Upload a file and download it back."""
    # Create artifact
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "with-files", "manifest": {"name": "File test"}, "type": "generic"},
        headers=auth(user_token),
    )

    # Upload file
    file_content = b"Hello, World! This is test file content."
    resp = await client.put(
        f"/api/{workspace}/artifacts/with-files/files/data/test.txt",
        content=file_content,
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.json()["path"] == "data/test.txt"
    assert resp.json()["size"] == len(file_content)

    # Download file
    resp = await client.get(
        f"/api/{workspace}/artifacts/with-files/files/data/test.txt",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert resp.content == file_content

    # List files
    resp = await client.get(
        f"/api/{workspace}/artifacts/with-files/files",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    files = resp.json()
    assert len(files) == 1
    assert files[0]["path"] == "data/test.txt"


async def test_upload_multiple_files(client, user_token, workspace):
    """Upload multiple files to an artifact."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "multi-files", "manifest": {"name": "Multi file"}, "type": "generic"},
        headers=auth(user_token),
    )

    for i in range(5):
        resp = await client.put(
            f"/api/{workspace}/artifacts/multi-files/files/file_{i}.txt",
            content=f"Content of file {i}".encode(),
            headers=auth(user_token),
        )
        assert resp.status_code == 200

    resp = await client.get(
        f"/api/{workspace}/artifacts/multi-files/files",
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 5


async def test_delete_file(client, user_token, workspace):
    """Delete a file from an artifact."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "del-file", "manifest": {"name": "Del"}, "type": "generic"},
        headers=auth(user_token),
    )
    await client.put(
        f"/api/{workspace}/artifacts/del-file/files/remove-me.txt",
        content=b"delete this",
        headers=auth(user_token),
    )
    resp = await client.delete(
        f"/api/{workspace}/artifacts/del-file/files/remove-me.txt",
        headers=auth(user_token),
    )
    assert resp.status_code == 200


# ─── Staging with files ──────────────────────────────────────────────────────

async def test_staged_artifact_with_files(client, user_token, workspace):
    """Create staged artifact, add files, then commit."""
    # Create staged
    await client.post(
        f"/api/{workspace}/artifacts",
        json={
            "alias": "staged-files",
            "manifest": {"name": "Staged with files"},
            "type": "dataset",
            "stage": True,
        },
        headers=auth(user_token),
    )

    # Upload file in staging mode
    resp = await client.put(
        f"/api/{workspace}/artifacts/staged-files/files/data.csv?stage=true",
        content=b"col1,col2\n1,2\n3,4",
        headers=auth(user_token),
    )
    assert resp.status_code == 200

    # Commit
    resp = await client.post(
        f"/api/{workspace}/artifacts/staged-files/commit",
        json={"comment": "Added CSV data"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["staging"] is None
    assert len(data["versions"]) == 1


# ─── Presigned URL tests ─────────────────────────────────────────────────────

async def test_presigned_url(client, user_token, workspace):
    """Get a presigned URL for download."""
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "presigned-test", "manifest": {"name": "Presigned"}, "type": "generic"},
        headers=auth(user_token),
    )
    await client.put(
        f"/api/{workspace}/artifacts/presigned-test/files/doc.txt",
        content=b"presigned content",
        headers=auth(user_token),
    )
    resp = await client.post(
        f"/api/{workspace}/artifacts/presigned-test/presigned-url",
        json={"file_path": "doc.txt"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    assert "url" in resp.json()
    assert "127.0.0.1" in resp.json()["url"] or "localhost" in resp.json()["url"]


# ─── Search tests ─────────────────────────────────────────────────────────────

async def test_search_artifacts(client, user_token, workspace):
    """Search across artifacts by keywords."""
    for name in ["Alpha Model", "Beta Dataset", "Gamma Tool"]:
        await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": name.lower().replace(" ", "-"), "manifest": {"name": name}, "type": "generic"},
            headers=auth(user_token),
        )

    resp = await client.get(
        "/api/search",
        params={"keywords": "model"},
        headers=auth(user_token),
    )
    assert resp.status_code == 200
    results = resp.json()
    assert any("Model" in r["manifest"]["name"] for r in results)


# ─── Permission tests ────────────────────────────────────────────────────────

async def test_permission_denied_other_workspace(client, workspace):
    """User without workspace access should be denied."""
    other_token = make_token("other-user", "other-workspace")
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "forbidden", "manifest": {"name": "No access"}, "type": "generic"},
        headers=auth(other_token),
    )
    assert resp.status_code == 403


# ─── Health check ─────────────────────────────────────────────────────────────

async def test_health(client):
    """Health endpoint should respond."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
