"""Integration test — full artifact lifecycle with remix workspace mapping.

Tests the artifact manager as a standalone service, simulating how remix
would interact with it: user = workspace, scope via extra_scopes in tokens,
full CRUD + files + git + search pipeline.
"""

import pytest
import httpx

from tests.conftest import make_token


def auth(token: str):
    return {"Authorization": f"Bearer {token}"}


# ── Room-scoped workflow ─────────────────────────────────────────────────

async def test_room_workspace_lifecycle(client: httpx.AsyncClient, admin_token: str):
    """Simulate remix room files workflow: user-level workspace, room scope via token."""
    # Create a scoped token for room "project" under user "alice"
    room_token = make_token("alice", "alice", extra_scopes=["rooms:project"])
    room_headers = auth(room_token)

    # Create a dataset artifact — scope auto-set from token
    resp = await client.post("/alice/artifacts", json={
        "alias": "training-data",
        "type": "dataset",
        "manifest": {
            "name": "Training Dataset",
            "description": "ML training data for the project",
            "tags": ["ml", "training"],
        },
        "stage": True,
    }, headers=room_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["workspace"] == "alice"
    assert data["alias"] == "training-data"
    assert data["config"]["scope"] == "rooms:project"

    # Upload files
    resp = await client.put(
        "/alice/artifacts/training-data/files/data.csv",
        content=b"col1,col2\n1,2\n3,4",
        headers={**room_headers, "Content-Type": "application/octet-stream"},
    )
    assert resp.status_code == 200

    # Commit
    resp = await client.post(
        "/alice/artifacts/training-data/commit",
        json={"message": "Upload training data"},
        headers=room_headers,
    )
    assert resp.status_code == 200

    # Read artifact
    resp = await client.get(
        "/alice/artifacts/training-data",
        headers=room_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "Training Dataset"

    # List files
    resp = await client.get(
        "/alice/artifacts/training-data/files",
        headers=room_headers,
    )
    assert resp.status_code == 200
    files = resp.json()
    assert any(f["path"] == "data.csv" for f in files)

    # Download file
    resp = await client.get(
        "/alice/artifacts/training-data/files/data.csv",
        headers=room_headers,
        follow_redirects=True,
    )
    assert resp.status_code == 200

    # Search
    resp = await client.get(
        "/search",
        params={"keywords": "training", "workspace": "alice"},
        headers=room_headers,
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) >= 1
    assert any(a["alias"] == "training-data" for a in results)

    # Delete
    resp = await client.delete(
        "/alice/artifacts/training-data",
        headers=room_headers,
    )
    assert resp.status_code == 200


# ── Agent personal workspace ─────────────────────────────────────────────

async def test_agent_personal_workspace(client: httpx.AsyncClient, admin_token: str):
    """Simulate remix agent personal files: memory, configs, etc."""
    # Agent token with scope
    agent_token = make_token("bob", "bob", extra_scopes=["agents:assistant"])
    agent_headers = auth(agent_token)

    # Create a memory artifact
    resp = await client.post("/bob/artifacts", json={
        "alias": "memory",
        "type": "generic",
        "manifest": {"name": "Agent Memory", "description": "Persistent memory for assistant"},
    }, headers=agent_headers)
    assert resp.status_code == 200
    assert resp.json()["config"]["scope"] == "agents:assistant"

    # Upload a config file
    resp = await client.put(
        "/bob/artifacts/memory/files/config.json",
        content=b'{"model": "claude", "temperature": 0.7}',
        headers={**agent_headers, "Content-Type": "application/octet-stream"},
    )
    assert resp.status_code == 200

    # Read it back
    resp = await client.get(
        "/bob/artifacts/memory/files/config.json",
        headers=agent_headers,
        follow_redirects=True,
    )
    assert resp.status_code == 200

    # Clean up
    resp = await client.delete(
        "/bob/artifacts/memory",
        headers=agent_headers,
    )
    assert resp.status_code == 200


# ── Cross-workspace isolation ────────────────────────────────────────────

async def test_workspace_isolation(client: httpx.AsyncClient, admin_token: str):
    """Artifacts in one scope are not visible in another, even same workspace."""
    # Two tokens with different scopes under the same user
    token_a = make_token("room-user", "room-user", extra_scopes=["rooms:alpha"])
    token_b = make_token("room-user", "room-user", extra_scopes=["rooms:beta"])

    headers_a = auth(token_a)
    headers_b = auth(token_b)

    # Create artifact in scope alpha
    resp = await client.post("/room-user/artifacts", json={
        "alias": "secret-data",
        "manifest": {"name": "Secret"},
    }, headers=headers_a)
    assert resp.status_code == 200

    # user-b (scope beta) cannot see it
    resp = await client.get("/room-user/artifacts/secret-data", headers=headers_b)
    assert resp.status_code == 403

    # scope beta has no artifacts
    resp = await client.get("/room-user/artifacts", headers=headers_b)
    assert resp.status_code == 200
    assert resp.json() == []

    # Clean up
    await client.delete("/room-user/artifacts/secret-data", headers=headers_a)


# ── Git + S3 artifact full cycle ─────────────────────────────────────────

async def test_git_artifact_full_cycle(client: httpx.AsyncClient, admin_token: str):
    """Full git artifact lifecycle: create, upload, commit, branch, PR, merge."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create git artifact
    resp = await client.post("/integration-ws/artifacts", json={
        "alias": "code-repo",
        "manifest": {"name": "Code Repository"},
        "config": {"storage": "git"},
    }, headers=headers)
    assert resp.status_code == 200

    # Upload and commit initial files
    await client.put(
        "/integration-ws/artifacts/code-repo/git/files/README.md",
        files={"file": ("README.md", b"# Code Repo\nIntegration test", "text/plain")},
        headers=headers,
    )
    await client.put(
        "/integration-ws/artifacts/code-repo/git/files/src/app.py",
        files={"file": ("app.py", b"print('hello')", "text/plain")},
        headers=headers,
    )

    resp = await client.post(
        "/integration-ws/artifacts/code-repo/git/commit",
        json={"message": "Initial commit"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["branch"] == "main"

    # Create feature branch
    resp = await client.post(
        "/integration-ws/artifacts/code-repo/git/branches",
        json={"branch": "add-tests"},
        headers=headers,
    )
    assert resp.status_code == 200

    # Add file on feature branch
    await client.put(
        "/integration-ws/artifacts/code-repo/git/files/tests/test_app.py",
        files={"file": ("test_app.py", b"def test_hello(): pass", "text/plain")},
        params={"branch": "add-tests"},
        headers=headers,
    )
    resp = await client.post(
        "/integration-ws/artifacts/code-repo/git/commit",
        json={"message": "Add tests", "branch": "add-tests"},
        headers=headers,
    )
    assert resp.status_code == 200

    # Create PR
    resp = await client.post(
        "/integration-ws/artifacts/code-repo/git/prs",
        json={"title": "Add test suite", "source_branch": "add-tests"},
        headers=headers,
    )
    assert resp.status_code == 200
    pr_num = resp.json()["pr_number"]

    # Merge PR
    resp = await client.post(
        f"/integration-ws/artifacts/code-repo/git/prs/{pr_num}/merge",
        json={"strategy": "auto", "delete_branch": True},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "merged"

    # Verify merged files exist on main
    resp = await client.get(
        "/integration-ws/artifacts/code-repo/git/files",
        headers=headers,
    )
    assert resp.status_code == 200
    names = {e["name"] for e in resp.json()}
    assert "README.md" in names
    assert "src" in names
    assert "tests" in names

    # Clean up
    await client.delete("/integration-ws/artifacts/code-repo", headers=headers)


# ── Collection hierarchy ─────────────────────────────────────────────────

async def test_collection_with_children(client: httpx.AsyncClient, admin_token: str):
    """Test collection artifact with child artifacts — mirrors room organization."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create parent collection
    resp = await client.post("/coll-ws/artifacts", json={
        "alias": "models",
        "type": "collection",
        "manifest": {"name": "Model Registry"},
    }, headers=headers)
    assert resp.status_code == 200

    # Create child artifacts
    for name in ["bert-base", "gpt2-small"]:
        resp = await client.post("/coll-ws/artifacts", json={
            "alias": name,
            "type": "model",
            "manifest": {"name": name.replace("-", " ").title()},
            "parent_id": "models",
        }, headers=headers)
        assert resp.status_code == 200

    # List children
    resp = await client.get(
        "/coll-ws/artifacts/models/children",
        headers=headers,
    )
    assert resp.status_code == 200
    children = resp.json()
    assert len(children) == 2
    aliases = {c["alias"] for c in children}
    assert aliases == {"bert-base", "gpt2-small"}

    # Clean up (delete children first, then parent)
    for name in ["bert-base", "gpt2-small", "models"]:
        await client.delete(f"/coll-ws/artifacts/{name}", headers=headers)


# ── Presigned URL flow ───────────────────────────────────────────────────

async def test_presigned_url_upload_download(client: httpx.AsyncClient, admin_token: str):
    """Test presigned URL generation for direct S3 uploads."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post("/presign-ws/artifacts", json={
        "alias": "big-file",
        "manifest": {"name": "Large File Upload"},
        "stage": True,
    }, headers=headers)
    assert resp.status_code == 200

    # Get presigned upload URL
    resp = await client.post(
        "/presign-ws/artifacts/big-file/presigned-url",
        json={"file_path": "model.bin", "method": "put_object"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "url" in data

    # Clean up
    await client.post("/presign-ws/artifacts/big-file/discard", json={}, headers=headers)
    await client.delete("/presign-ws/artifacts/big-file", headers=headers)
