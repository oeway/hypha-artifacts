"""Tests for git storage mode — branches, commits, PRs, file operations."""

import io
import pytest
import httpx


# ── Git artifact creation ────────────────────────────────────────────────

async def test_create_git_artifact(client: httpx.AsyncClient, admin_token: str):
    """Create a git-storage artifact."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post("/api/test-ws/artifacts", json={
        "alias": "git-repo",
        "type": "dataset",
        "manifest": {"name": "Git Test Repo", "description": "A test git repo"},
        "config": {"storage": "git"},
    }, headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["alias"] == "git-repo"
    assert data["config"]["storage"] == "git"


async def test_git_upload_and_commit(client: httpx.AsyncClient, admin_token: str):
    """Upload files to git staging and commit them."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create git artifact
    resp = await client.post("/api/test-ws/artifacts", json={
        "alias": "git-commit-test",
        "manifest": {"name": "Commit Test"},
        "config": {"storage": "git"},
    }, headers=headers)
    assert resp.status_code == 200

    # Upload a file to staging
    resp = await client.put(
        "/api/test-ws/artifacts/git-commit-test/git/files/hello.txt",
        files={"file": ("hello.txt", b"Hello, World!", "text/plain")},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == "hello.txt"
    assert data["size"] == 13

    # Upload a second file
    resp = await client.put(
        "/api/test-ws/artifacts/git-commit-test/git/files/src/main.py",
        files={"file": ("main.py", b"print('hello')", "text/plain")},
        headers=headers,
    )
    assert resp.status_code == 200

    # Commit
    resp = await client.post(
        "/api/test-ws/artifacts/git-commit-test/git/commit",
        json={"message": "Initial commit"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "sha" in data
    assert data["branch"] == "main"
    assert set(data["files"]) == {"hello.txt", "src/main.py"}


async def test_git_read_committed_file(client: httpx.AsyncClient, admin_token: str):
    """Read files after committing them."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create and commit
    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-read-test",
        "manifest": {"name": "Read Test"},
        "config": {"storage": "git"},
    }, headers=headers)

    await client.put(
        "/api/test-ws/artifacts/git-read-test/git/files/data.txt",
        files={"file": ("data.txt", b"test data content", "text/plain")},
        headers=headers,
    )

    await client.post(
        "/api/test-ws/artifacts/git-read-test/git/commit",
        json={"message": "Add data"},
        headers=headers,
    )

    # Read the file
    resp = await client.get(
        "/api/test-ws/artifacts/git-read-test/git/files/data.txt",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.content == b"test data content"


async def test_git_list_files(client: httpx.AsyncClient, admin_token: str):
    """List files in git repo."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create, upload, commit
    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-list-test",
        "manifest": {"name": "List Test"},
        "config": {"storage": "git"},
    }, headers=headers)

    for fname, content in [("a.txt", b"aaa"), ("b.txt", b"bbb"), ("dir/c.txt", b"ccc")]:
        await client.put(
            f"/api/test-ws/artifacts/git-list-test/git/files/{fname}",
            files={"file": (fname.split("/")[-1], content, "text/plain")},
            headers=headers,
        )

    commit_resp = await client.post(
        "/api/test-ws/artifacts/git-list-test/git/commit",
        json={"message": "Add files"},
        headers=headers,
    )
    assert commit_resp.status_code == 200, f"Commit failed: {commit_resp.text}"
    commit_data = commit_resp.json()
    assert "dir/c.txt" in commit_data["files"], f"dir/c.txt missing from commit: {commit_data}"

    # List root
    resp = await client.get(
        "/api/test-ws/artifacts/git-list-test/git/files",
        headers=headers,
    )
    assert resp.status_code == 200
    entries = resp.json()
    names = {e["name"] for e in entries}
    assert "a.txt" in names
    assert "b.txt" in names
    assert "dir" in names

    # List subdirectory
    resp = await client.get(
        "/api/test-ws/artifacts/git-list-test/git/files?path=dir",
        headers=headers,
    )
    assert resp.status_code == 200
    entries = resp.json()
    assert len(entries) == 1
    assert entries[0]["name"] == "c.txt"


# ── Branch management ────────────────────────────────────────────────────

async def test_git_branches(client: httpx.AsyncClient, admin_token: str):
    """Create, list, and delete branches."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Create git artifact with initial commit
    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-branch-test",
        "manifest": {"name": "Branch Test"},
        "config": {"storage": "git"},
    }, headers=headers)

    await client.put(
        "/api/test-ws/artifacts/git-branch-test/git/files/init.txt",
        files={"file": ("init.txt", b"initial", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-branch-test/git/commit",
        json={"message": "Init"},
        headers=headers,
    )

    # List branches — should have main
    resp = await client.get(
        "/api/test-ws/artifacts/git-branch-test/git/branches",
        headers=headers,
    )
    assert resp.status_code == 200
    branches = resp.json()
    assert any(b["name"] == "main" and b["default"] for b in branches)

    # Create feature branch
    resp = await client.post(
        "/api/test-ws/artifacts/git-branch-test/git/branches",
        json={"branch": "feature-x"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["branch"] == "feature-x"

    # List again — should have 2
    resp = await client.get(
        "/api/test-ws/artifacts/git-branch-test/git/branches",
        headers=headers,
    )
    assert len(resp.json()) == 2

    # Delete feature branch
    resp = await client.delete(
        "/api/test-ws/artifacts/git-branch-test/git/branches/feature-x",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "deleted"

    # Cannot delete default branch
    resp = await client.delete(
        "/api/test-ws/artifacts/git-branch-test/git/branches/main",
        headers=headers,
    )
    assert resp.status_code == 400


async def test_git_branch_duplicate_error(client: httpx.AsyncClient, admin_token: str):
    """Creating a branch that already exists should fail."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-dup-branch",
        "manifest": {"name": "Dup Branch"},
        "config": {"storage": "git"},
    }, headers=headers)
    await client.put(
        "/api/test-ws/artifacts/git-dup-branch/git/files/f.txt",
        files={"file": ("f.txt", b"x", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-dup-branch/git/commit",
        json={"message": "Init"},
        headers=headers,
    )

    await client.post(
        "/api/test-ws/artifacts/git-dup-branch/git/branches",
        json={"branch": "dev"},
        headers=headers,
    )
    resp = await client.post(
        "/api/test-ws/artifacts/git-dup-branch/git/branches",
        json={"branch": "dev"},
        headers=headers,
    )
    assert resp.status_code == 400


# ── Pull Requests ────────────────────────────────────────────────────────

async def _setup_pr_artifact(client, headers):
    """Helper: create git artifact with main + feature branch."""
    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-pr-test",
        "manifest": {"name": "PR Test"},
        "config": {"storage": "git"},
        "overwrite": True,
    }, headers=headers)

    # Initial commit on main
    await client.put(
        "/api/test-ws/artifacts/git-pr-test/git/files/readme.md",
        files={"file": ("readme.md", b"# PR Test", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/commit",
        json={"message": "Initial commit"},
        headers=headers,
    )

    # Create feature branch
    await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/branches",
        json={"branch": "feature"},
        headers=headers,
    )

    # Commit to feature branch
    await client.put(
        "/api/test-ws/artifacts/git-pr-test/git/files/new-feature.txt",
        files={"file": ("new-feature.txt", b"feature code", "text/plain")},
        params={"branch": "feature"},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/commit",
        json={"message": "Add feature", "branch": "feature"},
        headers=headers,
    )


async def test_git_pr_lifecycle(client: httpx.AsyncClient, admin_token: str):
    """Create, review, and merge a PR."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    await _setup_pr_artifact(client, headers)

    # Create PR
    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs",
        json={
            "title": "Add new feature",
            "source_branch": "feature",
            "description": "This adds a new feature",
        },
        headers=headers,
    )
    assert resp.status_code == 200
    pr = resp.json()
    assert pr["pr_number"] == 1
    assert pr["status"] == "open"
    assert pr["source_branch"] == "feature"
    assert pr["target_branch"] == "main"

    # Get PR
    resp = await client.get(
        "/api/test-ws/artifacts/git-pr-test/git/prs/1",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["title"] == "Add new feature"

    # List PRs
    resp = await client.get(
        "/api/test-ws/artifacts/git-pr-test/git/prs",
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    # Submit review
    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs/1/reviews",
        json={"verdict": "approve", "comment": "LGTM"},
        headers=headers,
    )
    assert resp.status_code == 200
    review = resp.json()
    assert review["verdict"] == "approve"

    # Merge PR
    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs/1/merge",
        json={"strategy": "auto", "delete_branch": True},
        headers=headers,
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["status"] == "merged"
    assert result["merge_sha"] is not None

    # Verify PR is merged
    resp = await client.get(
        "/api/test-ws/artifacts/git-pr-test/git/prs/1",
        headers=headers,
    )
    assert resp.json()["status"] == "merged"


async def test_git_pr_close(client: httpx.AsyncClient, admin_token: str):
    """Close a PR without merging."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Reuse setup with overwrite
    await _setup_pr_artifact(client, headers)

    # Create PR
    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs",
        json={"title": "WIP feature", "source_branch": "feature"},
        headers=headers,
    )
    pr_num = resp.json()["pr_number"]

    # Close it
    resp = await client.post(
        f"/api/test-ws/artifacts/git-pr-test/git/prs/{pr_num}/close",
        json={"comment": "Not needed anymore"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "closed"

    # Cannot close again
    resp = await client.post(
        f"/api/test-ws/artifacts/git-pr-test/git/prs/{pr_num}/close",
        json={},
        headers=headers,
    )
    assert resp.status_code == 400


async def test_git_pr_update(client: httpx.AsyncClient, admin_token: str):
    """Update PR title and description."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    await _setup_pr_artifact(client, headers)

    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs",
        json={"title": "Old title", "source_branch": "feature"},
        headers=headers,
    )
    pr_num = resp.json()["pr_number"]

    resp = await client.put(
        f"/api/test-ws/artifacts/git-pr-test/git/prs/{pr_num}",
        json={"title": "New title", "description": "Updated desc"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["title"] == "New title"
    assert resp.json()["description"] == "Updated desc"


async def test_git_pr_same_branch_error(client: httpx.AsyncClient, admin_token: str):
    """Cannot create PR with same source and target."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    await _setup_pr_artifact(client, headers)

    resp = await client.post(
        "/api/test-ws/artifacts/git-pr-test/git/prs",
        json={"title": "Bad PR", "source_branch": "main", "target_branch": "main"},
        headers=headers,
    )
    assert resp.status_code == 400


async def test_git_file_not_found(client: httpx.AsyncClient, admin_token: str):
    """Reading a non-existent git file returns 404."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-404-test",
        "manifest": {"name": "404 Test"},
        "config": {"storage": "git"},
    }, headers=headers)

    await client.put(
        "/api/test-ws/artifacts/git-404-test/git/files/exists.txt",
        files={"file": ("exists.txt", b"hi", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-404-test/git/commit",
        json={"message": "Init"},
        headers=headers,
    )

    resp = await client.get(
        "/api/test-ws/artifacts/git-404-test/git/files/nonexistent.txt",
        headers=headers,
    )
    assert resp.status_code == 404


async def test_git_multiple_commits(client: httpx.AsyncClient, admin_token: str):
    """Multiple commits update the file correctly."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-multi-commit",
        "manifest": {"name": "Multi Commit"},
        "config": {"storage": "git"},
    }, headers=headers)

    # First commit
    await client.put(
        "/api/test-ws/artifacts/git-multi-commit/git/files/file.txt",
        files={"file": ("file.txt", b"version 1", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-multi-commit/git/commit",
        json={"message": "v1"},
        headers=headers,
    )

    # Second commit — overwrite file
    await client.put(
        "/api/test-ws/artifacts/git-multi-commit/git/files/file.txt",
        files={"file": ("file.txt", b"version 2", "text/plain")},
        headers=headers,
    )
    await client.post(
        "/api/test-ws/artifacts/git-multi-commit/git/commit",
        json={"message": "v2"},
        headers=headers,
    )

    # Read should return latest
    resp = await client.get(
        "/api/test-ws/artifacts/git-multi-commit/git/files/file.txt",
        headers=headers,
    )
    assert resp.content == b"version 2"


async def test_git_commit_no_staging_error(client: httpx.AsyncClient, admin_token: str):
    """Committing without staged files should fail."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/test-ws/artifacts", json={
        "alias": "git-no-stage",
        "manifest": {"name": "No Stage"},
        "config": {"storage": "git"},
    }, headers=headers)

    resp = await client.post(
        "/api/test-ws/artifacts/git-no-stage/git/commit",
        json={"message": "Empty commit"},
        headers=headers,
    )
    assert resp.status_code == 400


async def test_non_git_artifact_git_endpoints_fail(client: httpx.AsyncClient, admin_token: str):
    """Git endpoints on non-git artifacts should return error."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/test-ws/artifacts", json={
        "alias": "not-git",
        "manifest": {"name": "Not Git"},
    }, headers=headers)

    resp = await client.get(
        "/api/test-ws/artifacts/not-git/git/files",
        headers=headers,
    )
    assert resp.status_code == 400

    resp = await client.get(
        "/api/test-ws/artifacts/not-git/git/branches",
        headers=headers,
    )
    assert resp.status_code == 400
