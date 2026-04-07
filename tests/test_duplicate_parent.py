"""Tests for duplicate artifact and set_parent features."""

import pytest
import httpx


WS = "test-ws"


@pytest.fixture
def headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


async def test_duplicate_basic(client: httpx.AsyncClient, headers: dict):
    """Duplicate an artifact — manifest, config, and files should be copied."""
    # Create source with files
    resp = await client.post(
        f"/api/{WS}/artifacts",
        json={
            "alias": "dup-source",
            "manifest": {"name": "Source", "version": "1.0"},
            "type": "dataset",
            "config": {"custom_key": "custom_val"},
            "stage": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload files
    await client.put(
        f"/api/{WS}/artifacts/dup-source/files/data.txt",
        content=b"hello world",
        headers=headers,
    )
    await client.put(
        f"/api/{WS}/artifacts/dup-source/files/nested/deep.txt",
        content=b"nested content",
        headers=headers,
    )

    # Commit source
    resp = await client.post(
        f"/api/{WS}/artifacts/dup-source/commit",
        headers=headers,
    )
    assert resp.status_code == 200

    # Duplicate
    resp = await client.post(
        f"/api/{WS}/artifacts/dup-source/duplicate",
        json={"target_alias": "dup-copy"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["manifest"]["name"] == "Source"
    assert data["manifest"]["version"] == "1.0"

    # Verify files were copied
    resp = await client.get(
        f"/api/{WS}/artifacts/dup-copy/files",
        headers=headers,
    )
    assert resp.status_code == 200
    files = resp.json()
    paths = [f["path"] for f in files]
    assert "data.txt" in paths
    assert "nested/deep.txt" in paths

    # Verify file content
    resp = await client.get(
        f"/api/{WS}/artifacts/dup-copy/files/data.txt",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.content == b"hello world"


async def test_duplicate_no_secrets(client: httpx.AsyncClient, headers: dict):
    """Secrets should not be copied to the duplicate."""
    resp = await client.post(
        f"/api/{WS}/artifacts",
        json={
            "alias": "dup-secret-src",
            "manifest": {"name": "Secret Source"},
            "secrets": {"api_key": "s3cr3t"},
        },
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.post(
        f"/api/{WS}/artifacts/dup-secret-src/duplicate",
        json={"target_alias": "dup-secret-copy"},
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.get(
        f"/api/{WS}/artifacts/dup-secret-copy/secrets",
        headers=headers,
    )
    assert resp.status_code == 200
    secrets = resp.json()
    assert secrets is None or secrets == {} or "api_key" not in (secrets or {})


async def test_duplicate_to_parent_collection(client: httpx.AsyncClient, headers: dict):
    """Duplicate an artifact into a target collection."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-src2", "manifest": {"name": "Source2"}},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-target-coll", "manifest": {"name": "Target Coll"}, "type": "collection"},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{WS}/artifacts/dup-src2/duplicate",
        json={
            "target_alias": "dup-in-coll",
            "target_parent_id": f"{WS}/dup-target-coll",
        },
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["parent_id"] == f"{WS}/dup-target-coll"


async def test_duplicate_staged(client: httpx.AsyncClient, headers: dict):
    """Duplicate with stage=True leaves the copy in staging mode."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-stage-src", "manifest": {"name": "Stage Src"}},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{WS}/artifacts/dup-stage-src/duplicate",
        json={"target_alias": "dup-staged-copy", "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("staging") is not None


async def test_duplicate_uncommitted_fails(client: httpx.AsyncClient, headers: dict):
    """Cannot duplicate an artifact that has never been committed."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-uncommitted", "manifest": {"name": "Uncommitted"}, "stage": True},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{WS}/artifacts/dup-uncommitted/duplicate",
        json={"target_alias": "dup-uncommitted-copy"},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "committed" in resp.json()["detail"].lower()


async def test_duplicate_overwrite(client: httpx.AsyncClient, headers: dict):
    """Duplicate with overwrite=True replaces existing artifact."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-ow-src", "manifest": {"name": "OW Source", "v": "1"}},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "dup-ow-target", "manifest": {"name": "Old Target"}},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{WS}/artifacts/dup-ow-src/duplicate",
        json={"target_alias": "dup-ow-target", "overwrite": True},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "OW Source"


# ── set_parent tests ──────────────────────────────────────────────────


async def test_set_parent_move(client: httpx.AsyncClient, headers: dict):
    """Move an artifact from one collection to another."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-coll-a", "manifest": {"name": "Coll A"}, "type": "collection"},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-coll-b", "manifest": {"name": "Coll B"}, "type": "collection"},
        headers=headers,
    )

    resp = await client.post(
        f"/api/{WS}/artifacts",
        json={
            "alias": "sp-movable",
            "manifest": {"name": "Movable"},
            "parent_id": f"{WS}/sp-coll-a",
        },
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["parent_id"] == f"{WS}/sp-coll-a"

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-movable/parent",
        json={"parent_id": f"{WS}/sp-coll-b"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["parent_id"] == f"{WS}/sp-coll-b"

    resp = await client.get(
        f"/api/{WS}/artifacts/sp-movable",
        headers=headers,
    )
    assert resp.json()["parent_id"] == f"{WS}/sp-coll-b"


async def test_set_parent_clear(client: httpx.AsyncClient, headers: dict):
    """Clear parent to make an artifact orphan."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-clear-coll", "manifest": {"name": "Clear Coll"}, "type": "collection"},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={
            "alias": "sp-orphan-me",
            "manifest": {"name": "Orphan Me"},
            "parent_id": f"{WS}/sp-clear-coll",
        },
        headers=headers,
    )

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-orphan-me/parent",
        json={"parent_id": None},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["parent_id"] is None


async def test_set_parent_self_reference(client: httpx.AsyncClient, headers: dict):
    """Setting an artifact as its own parent should fail."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-self", "manifest": {"name": "Self Ref"}, "type": "collection"},
        headers=headers,
    )

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-self/parent",
        json={"parent_id": f"{WS}/sp-self"},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "own parent" in resp.json()["detail"].lower()


async def test_set_parent_circular(client: httpx.AsyncClient, headers: dict):
    """Prevent circular parent dependencies."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-circ-a", "manifest": {"name": "A"}, "type": "collection"},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={
            "alias": "sp-circ-b",
            "manifest": {"name": "B"},
            "type": "collection",
            "parent_id": f"{WS}/sp-circ-a",
        },
        headers=headers,
    )

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-circ-a/parent",
        json={"parent_id": f"{WS}/sp-circ-b"},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "circular" in resp.json()["detail"].lower()


async def test_set_parent_not_found(client: httpx.AsyncClient, headers: dict):
    """Setting parent to non-existent artifact should fail."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-nf-child", "manifest": {"name": "Child"}},
        headers=headers,
    )

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-nf-child/parent",
        json={"parent_id": f"{WS}/nonexistent"},
        headers=headers,
    )
    assert resp.status_code == 404


async def test_set_parent_marks_as_collection(client: httpx.AsyncClient, headers: dict):
    """Setting an artifact as parent should mark it as a collection."""
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-regular", "manifest": {"name": "Regular"}, "type": "dataset"},
        headers=headers,
    )
    await client.post(
        f"/api/{WS}/artifacts",
        json={"alias": "sp-child-for-reg", "manifest": {"name": "Child"}},
        headers=headers,
    )

    resp = await client.put(
        f"/api/{WS}/artifacts/sp-child-for-reg/parent",
        json={"parent_id": f"{WS}/sp-regular"},
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.get(
        f"/api/{WS}/artifacts/sp-regular",
        headers=headers,
    )
    assert resp.json()["config"].get("is_collection") is True
