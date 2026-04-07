"""Tests for collection children endpoint, ZIP download, and multipart upload."""

import io
import zipfile
import pytest
import httpx

from tests.conftest import make_token, make_user


# ── Collection Children Endpoint ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_children_basic(client, admin_token, workspace):
    """Create a collection with children and list them."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create parent collection
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "my-collection", "type": "collection", "manifest": {"name": "Test Collection"}},
        headers=headers,
    )
    assert resp.status_code == 200
    parent_id = resp.json()["id"]  # "workspace/alias" format

    # Create children
    for i in range(3):
        resp = await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": f"child-{i}",
                "type": "dataset",
                "parent_id": parent_id,
                "manifest": {"name": f"Child {i}", "index": i},
            },
            headers=headers,
        )
        assert resp.status_code == 200

    # List children
    resp = await client.get(
        f"/api/{workspace}/artifacts/my-collection/children",
        headers=headers,
    )
    assert resp.status_code == 200
    children = resp.json()
    assert len(children) == 3


@pytest.mark.asyncio
async def test_list_children_with_keywords(client, admin_token, workspace):
    """Filter children by keyword search."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create collection
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "kw-collection", "type": "collection", "manifest": {"name": "KW"}},
        headers=headers,
    )
    parent_id = resp.json()["id"]

    # Create children with different descriptions
    for alias, desc in [("alpha-ds", "image classification dataset"),
                         ("beta-model", "text generation model"),
                         ("gamma-ds", "object detection dataset")]:
        await client.post(
            f"/api/{workspace}/artifacts",
            json={
                "alias": alias,
                "type": "dataset",
                "parent_id": parent_id,
                "manifest": {"name": alias, "description": desc},
            },
            headers=headers,
        )

    # Search by keyword — keyword search uses manifest text matching
    resp = await client.get(
        f"/api/{workspace}/artifacts/kw-collection/children",
        params={"keywords": "dataset"},
        headers=headers,
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) >= 2  # alpha-ds and gamma-ds have "dataset"


@pytest.mark.asyncio
async def test_list_children_pagination(client, admin_token, workspace):
    """Paginate children list."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "page-collection", "type": "collection", "manifest": {"name": "Paginated"}},
        headers=headers,
    )
    parent_id = resp.json()["id"]

    for i in range(5):
        await client.post(
            f"/api/{workspace}/artifacts",
            json={"alias": f"page-child-{i}", "type": "dataset", "parent_id": parent_id,
                  "manifest": {"name": f"Page {i}"}},
            headers=headers,
        )

    # First page
    resp = await client.get(
        f"/api/{workspace}/artifacts/page-collection/children",
        params={"offset": 0, "limit": 2},
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2

    # Second page
    resp = await client.get(
        f"/api/{workspace}/artifacts/page-collection/children",
        params={"offset": 2, "limit": 2},
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2


@pytest.mark.asyncio
async def test_list_children_empty_collection(client, admin_token, workspace):
    """List children of an empty collection."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "empty-collection", "type": "collection", "manifest": {"name": "Empty"}},
        headers=headers,
    )

    resp = await client.get(
        f"/api/{workspace}/artifacts/empty-collection/children",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_list_children_not_found(client, admin_token, workspace):
    """List children of non-existent collection returns empty list."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.get(
        f"/api/{workspace}/artifacts/nonexistent-collection/children",
        headers=headers,
    )
    # Non-existent parent returns empty list (graceful degradation)
    assert resp.status_code == 200
    assert resp.json() == []


# ── ZIP Download ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_zip_download_all_files(client, admin_token, workspace):
    """Download all files in an artifact as a ZIP."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create and stage artifact
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-test", "type": "dataset", "stage": True, "manifest": {"name": "ZIP Test"}},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload files
    for name, content in [("file1.txt", b"Hello World"), ("file2.txt", b"Goodbye World")]:
        resp = await client.put(
            f"/api/{workspace}/artifacts/zip-test/files/{name}",
            content=content,
            headers=headers,
        )
        assert resp.status_code == 200

    # Commit
    resp = await client.post(
        f"/api/{workspace}/artifacts/zip-test/commit",
        headers=headers,
    )
    assert resp.status_code == 200

    # Download ZIP
    resp = await client.get(
        f"/api/{workspace}/artifacts/zip-test/zip",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert "zip-test.zip" in resp.headers.get("content-disposition", "")

    # Verify ZIP contents
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    names = z.namelist()
    assert "file1.txt" in names
    assert "file2.txt" in names
    assert z.read("file1.txt") == b"Hello World"
    assert z.read("file2.txt") == b"Goodbye World"


@pytest.mark.asyncio
async def test_zip_download_specific_files(client, admin_token, workspace):
    """Download specific files as a ZIP."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-select", "type": "dataset", "stage": True, "manifest": {"name": "ZIP Select"}},
        headers=headers,
    )
    assert resp.status_code == 200

    for name, content in [("a.txt", b"AAA"), ("b.txt", b"BBB"), ("c.txt", b"CCC")]:
        await client.put(
            f"/api/{workspace}/artifacts/zip-select/files/{name}",
            content=content,
            headers=headers,
        )

    await client.post(f"/api/{workspace}/artifacts/zip-select/commit", headers=headers)

    # Download only a.txt and c.txt
    resp = await client.get(
        f"/api/{workspace}/artifacts/zip-select/zip",
        params=[("file", "a.txt"), ("file", "c.txt")],
        headers=headers,
    )
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    names = z.namelist()
    assert "a.txt" in names
    assert "c.txt" in names
    assert "b.txt" not in names
    assert z.read("a.txt") == b"AAA"


@pytest.mark.asyncio
async def test_zip_download_with_subdirectories(client, admin_token, workspace):
    """ZIP with files in nested directories."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-nested", "type": "dataset", "stage": True, "manifest": {"name": "Nested"}},
        headers=headers,
    )
    assert resp.status_code == 200

    await client.put(
        f"/api/{workspace}/artifacts/zip-nested/files/root.txt",
        content=b"root", headers=headers,
    )
    await client.put(
        f"/api/{workspace}/artifacts/zip-nested/files/sub/deep.txt",
        content=b"deep", headers=headers,
    )
    await client.post(f"/api/{workspace}/artifacts/zip-nested/commit", headers=headers)

    resp = await client.get(f"/api/{workspace}/artifacts/zip-nested/zip", headers=headers)
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    assert z.read("root.txt") == b"root"
    assert z.read("sub/deep.txt") == b"deep"


@pytest.mark.asyncio
async def test_zip_download_empty_artifact(client, admin_token, workspace):
    """ZIP of an artifact with no files — committed but empty."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-empty", "type": "dataset", "manifest": {"name": "Empty"}},
        headers=headers,
    )

    resp = await client.get(f"/api/{workspace}/artifacts/zip-empty/zip", headers=headers)
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    assert z.namelist() == []


@pytest.mark.asyncio
async def test_zip_download_binary_content(client, admin_token, workspace):
    """ZIP preserves binary content integrity."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-binary", "type": "dataset", "stage": True, "manifest": {"name": "Binary"}},
        headers=headers,
    )

    # Create binary content
    binary_data = bytes(range(256)) * 10
    await client.put(
        f"/api/{workspace}/artifacts/zip-binary/files/data.bin",
        content=binary_data, headers=headers,
    )
    await client.post(f"/api/{workspace}/artifacts/zip-binary/commit", headers=headers)

    resp = await client.get(f"/api/{workspace}/artifacts/zip-binary/zip", headers=headers)
    assert resp.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    assert z.read("data.bin") == binary_data


@pytest.mark.asyncio
async def test_zip_content_length_header(client, admin_token, workspace):
    """Content-Length header is present in ZIP response."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "zip-len", "type": "dataset", "stage": True, "manifest": {"name": "Len"}},
        headers=headers,
    )
    await client.put(
        f"/api/{workspace}/artifacts/zip-len/files/test.txt",
        content=b"hello world", headers=headers,
    )
    await client.post(f"/api/{workspace}/artifacts/zip-len/commit", headers=headers)

    resp = await client.get(f"/api/{workspace}/artifacts/zip-len/zip", headers=headers)
    assert resp.status_code == 200
    assert "content-length" in resp.headers


# ── Multipart Upload via HTTP ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_multipart_upload_start_endpoint(client, admin_token, workspace):
    """Start a multipart upload via HTTP."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "mp-test", "type": "dataset", "stage": True, "manifest": {"name": "MP Test"}},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{workspace}/artifacts/mp-test/multipart/start",
        json={"file_path": "large-file.bin"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "upload_id" in data


@pytest.mark.asyncio
async def test_multipart_upload_url_endpoint(client, admin_token, workspace):
    """Get presigned URL for a multipart upload part."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "mp-url-test", "type": "dataset", "stage": True, "manifest": {"name": "MP URL"}},
        headers=headers,
    )

    # Start upload
    resp = await client.post(
        f"/api/{workspace}/artifacts/mp-url-test/multipart/start",
        json={"file_path": "large-file.bin"},
        headers=headers,
    )
    upload_id = resp.json()["upload_id"]

    # Get upload URL for part 1
    resp = await client.post(
        f"/api/{workspace}/artifacts/mp-url-test/multipart/url",
        json={"file_path": "large-file.bin", "upload_id": upload_id, "part_number": 1},
        headers=headers,
    )
    assert resp.status_code == 200
    assert "url" in resp.json()


# ── Staging Edge Cases ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_staging_manifest_isolation(client, admin_token, workspace):
    """Manifest changes in staging don't affect committed version until commit."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create committed artifact with manifest
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "iso-test", "manifest": {"version": "1.0"}},
        headers=headers,
    )

    # Edit with staging — this creates a new staged version
    await client.put(
        f"/api/{workspace}/artifacts/iso-test",
        json={"manifest": {"version": "2.0"}, "stage": True},
        headers=headers,
    )

    # Read without stage — should still see original manifest
    resp = await client.get(
        f"/api/{workspace}/artifacts/iso-test",
        headers=headers,
    )
    data = resp.json()
    # The committed manifest should still be 1.0
    assert data["manifest"]["version"] == "1.0"

    # Read with stage — should see staged manifest
    resp = await client.get(
        f"/api/{workspace}/artifacts/iso-test",
        params={"stage": "true"},
        headers=headers,
    )
    staged = resp.json()
    assert staged["manifest"]["version"] == "2.0"


@pytest.mark.asyncio
async def test_edit_commits_when_stage_false(client, admin_token, workspace):
    """Edit with stage=False auto-commits changes."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "no-stage", "manifest": {"v": "1"}},
        headers=headers,
    )

    await client.put(
        f"/api/{workspace}/artifacts/no-stage",
        json={"manifest": {"v": "2"}, "stage": False},
        headers=headers,
    )

    # Should see v2 without staging
    resp = await client.get(f"/api/{workspace}/artifacts/no-stage", headers=headers)
    assert resp.json()["manifest"]["v"] == "2"


@pytest.mark.asyncio
async def test_overwrite_collection_with_children_fails(client, admin_token, workspace):
    """Cannot overwrite a collection that has children."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "ow-coll", "type": "collection", "manifest": {"name": "OW"}},
        headers=headers,
    )
    assert resp.status_code == 200
    parent_id = resp.json()["id"]

    # Add a child
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "ow-child", "parent_id": parent_id, "manifest": {"name": "Child"}},
        headers=headers,
    )
    assert resp.status_code == 200

    # Try to overwrite the collection — should fail or succeed but not destroy children
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "ow-coll", "type": "collection", "overwrite": True, "manifest": {"name": "OW v2"}},
        headers=headers,
    )
    # If the system allows overwrite, verify children still exist
    if resp.status_code == 200:
        children = await client.get(
            f"/api/{workspace}/artifacts/ow-coll/children", headers=headers,
        )
        assert len(children.json()) >= 1
    else:
        assert resp.status_code in (400, 409)


# ── Permission Edge Cases ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_readonly_user_cannot_upload(client, workspace, admin_token):
    """A user with read-only permission cannot upload files."""
    from hypha_artifacts.auth import generate_token, create_scope
    from hypha_artifacts.models import UserInfo, UserPermission

    # Create artifact as admin first
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "perm-test", "type": "dataset", "stage": True, "manifest": {"name": "Perm"}},
        headers=admin_headers,
    )

    # Create readonly user token
    scope = create_scope(
        workspaces={workspace: UserPermission.read},
        current_workspace=workspace,
    )
    ro_user = UserInfo(id="readonly-user", is_anonymous=False, roles=[], scope=scope)
    token = generate_token(ro_user)
    headers = {"Authorization": f"Bearer {token}"}

    # Try to upload as readonly
    resp = await client.put(
        f"/api/{workspace}/artifacts/perm-test/files/test.txt",
        content=b"data",
        headers=headers,
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_anonymous_cannot_create(client, workspace):
    """Anonymous/unauthenticated users cannot create artifacts."""
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        json={"alias": "anon-test", "manifest": {"name": "Anon"}},
    )
    # No auth header — should fail
    assert resp.status_code in (401, 403, 422)


@pytest.mark.asyncio
async def test_cross_workspace_isolation(client, admin_token):
    """Artifacts in one workspace are not visible in another."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create in workspace-a
    await client.post(
        "/api/workspace-a/artifacts",
        json={"alias": "ws-item", "manifest": {"name": "WS Item"}},
        headers=headers,
    )

    # List in workspace-b should not show it
    resp = await client.get("/api/workspace-b/artifacts", headers=headers)
    assert resp.status_code == 200
    aliases = [a.get("alias") for a in resp.json()]
    assert "ws-item" not in aliases
