"""Tests for file operations: remove_file staging, list_files features, download weights, version resolution."""

import pytest
import httpx


# ── remove_file staging tests ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_staged_file(client: httpx.AsyncClient, admin_token: str):
    """Removing a file that was added in the current staging session deletes it from S3."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    # Create staged artifact
    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "rm-staged", "manifest": {"name": "rm-staged"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload file to staging
    resp = await client.put(
        f"/files/{ws}/rm-staged/readme.txt",
        content=b"hello world",
        headers=headers,
        params={"stage": True},
    )
    assert resp.status_code == 200

    # Verify file exists
    resp = await client.get(
        f"/files/{ws}/rm-staged",
        headers=headers,
        params={"stage": True},
    )
    assert resp.status_code == 200
    files = resp.json()
    assert any(f["path"] == "readme.txt" for f in files)

    # Remove file
    resp = await client.delete(
        f"/files/{ws}/rm-staged/readme.txt",
        headers=headers,
    )
    assert resp.status_code == 200

    # Verify file is gone from staging listing
    resp = await client.get(
        f"/files/{ws}/rm-staged",
        headers=headers,
        params={"stage": True},
    )
    files = resp.json()
    assert not any(f["path"] == "readme.txt" for f in files)


@pytest.mark.asyncio
async def test_remove_committed_file_adds_marker(client: httpx.AsyncClient, admin_token: str):
    """Removing a committed file from a staged artifact adds a _remove marker."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    # Create, upload, commit
    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "rm-committed", "manifest": {"name": "rm-committed"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    await client.put(
        f"/files/{ws}/rm-committed/data.txt",
        content=b"committed data",
        headers=headers,
        params={"stage": True},
    )

    resp = await client.post(
        f"/artifacts/{ws}/rm-committed/commit",
        headers=headers,
    )
    assert resp.status_code == 200

    # Re-stage (edit)
    resp = await client.put(
        f"/artifacts/{ws}/rm-committed",
        json={"manifest": {"name": "rm-committed", "edited": True}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Remove committed file while in staging mode
    resp = await client.delete(
        f"/files/{ws}/rm-committed/data.txt",
        headers=headers,
    )
    assert resp.status_code == 200

    # Read artifact to check staging has _remove marker
    # Note: API returns staging as a list (legacy format) per _generate_artifact_data
    resp = await client.get(
        f"/artifacts/{ws}/rm-committed",
        headers=headers,
        params={"stage": True},
    )
    info = resp.json()
    staging = info.get("staging", [])
    # staging is a list of file entries (may include _intent entries)
    assert isinstance(staging, list)
    assert any(
        isinstance(f, dict) and f.get("path") == "data.txt" and f.get("_remove")
        for f in staging
    )


@pytest.mark.asyncio
async def test_remove_file_with_multiple_files(client: httpx.AsyncClient, admin_token: str):
    """Removing one file leaves other files intact."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "rm-multi", "manifest": {"name": "rm-multi"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload two files
    await client.put(
        f"/files/{ws}/rm-multi/file1.txt",
        content=b"file one",
        headers=headers,
        params={"stage": True},
    )
    await client.put(
        f"/files/{ws}/rm-multi/file2.txt",
        content=b"file two",
        headers=headers,
        params={"stage": True},
    )

    # Remove only file1
    await client.delete(
        f"/files/{ws}/rm-multi/file1.txt",
        headers=headers,
    )

    # file2 should still exist
    resp = await client.get(
        f"/files/{ws}/rm-multi",
        headers=headers,
        params={"stage": True},
    )
    files = resp.json()
    names = [f["path"] for f in files]
    assert "file2.txt" in names
    assert "file1.txt" not in names


@pytest.mark.asyncio
async def test_remove_file_complete_lifecycle(client: httpx.AsyncClient, admin_token: str):
    """Full lifecycle: stage, upload, remove, upload another, commit."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "rm-lifecycle", "manifest": {"name": "rm-lifecycle"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload, remove, upload different file
    await client.put(
        f"/files/{ws}/rm-lifecycle/temp.txt",
        content=b"temporary",
        headers=headers,
        params={"stage": True},
    )
    await client.delete(
        f"/files/{ws}/rm-lifecycle/temp.txt",
        headers=headers,
    )
    await client.put(
        f"/files/{ws}/rm-lifecycle/final.txt",
        content=b"final content",
        headers=headers,
        params={"stage": True},
    )

    # Commit
    resp = await client.post(
        f"/artifacts/{ws}/rm-lifecycle/commit",
        headers=headers,
    )
    assert resp.status_code == 200

    # Only final.txt should exist
    resp = await client.get(
        f"/files/{ws}/rm-lifecycle",
        headers=headers,
    )
    files = resp.json()
    names = [f["path"] for f in files]
    assert "final.txt" in names
    assert "temp.txt" not in names


# ── list_files features ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_files_include_pending(client: httpx.AsyncClient, admin_token: str):
    """list_files with include_pending shows files registered in staging but not yet uploaded."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ls-pending", "manifest": {"name": "ls-pending"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload one file
    await client.put(
        f"/files/{ws}/ls-pending/uploaded.txt",
        content=b"real file",
        headers=headers,
        params={"stage": True},
    )

    # List without include_pending — only uploaded file
    resp = await client.get(
        f"/files/{ws}/ls-pending",
        headers=headers,
        params={"stage": True},
    )
    files = resp.json()
    assert len(files) == 1
    assert files[0]["path"] == "uploaded.txt"

    # List with include_pending — should still show just the uploaded file
    # (no pending files that aren't uploaded)
    resp = await client.get(
        f"/files/{ws}/ls-pending",
        headers=headers,
        params={"stage": True, "include_pending": True},
    )
    files = resp.json()
    assert len(files) == 1


@pytest.mark.asyncio
async def test_list_files_remove_filtering(client: httpx.AsyncClient, admin_token: str):
    """list_files in stage mode filters out files with _remove markers."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    # Create, upload 2 files, commit
    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ls-remove", "manifest": {"name": "ls-remove"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    await client.put(
        f"/files/{ws}/ls-remove/keep.txt",
        content=b"keep me",
        headers=headers,
        params={"stage": True},
    )
    await client.put(
        f"/files/{ws}/ls-remove/remove-me.txt",
        content=b"remove me",
        headers=headers,
        params={"stage": True},
    )
    await client.post(
        f"/artifacts/{ws}/ls-remove/commit",
        headers=headers,
    )

    # Re-stage and remove one file
    await client.put(
        f"/artifacts/{ws}/ls-remove",
        json={"manifest": {"name": "ls-remove"}, "stage": True},
        headers=headers,
    )
    await client.delete(
        f"/files/{ws}/ls-remove/remove-me.txt",
        headers=headers,
    )

    # List in stage mode — removed file should be filtered out
    resp = await client.get(
        f"/files/{ws}/ls-remove",
        headers=headers,
        params={"stage": True},
    )
    files = resp.json()
    names = [f["path"] for f in files]
    assert "keep.txt" in names
    assert "remove-me.txt" not in names


@pytest.mark.asyncio
async def test_list_files_pagination(client: httpx.AsyncClient, admin_token: str):
    """list_files supports offset and limit for pagination."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ls-page", "manifest": {"name": "ls-page"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload 5 files
    for i in range(5):
        await client.put(
            f"/files/{ws}/ls-page/file_{i:02d}.txt",
            content=f"content {i}".encode(),
            headers=headers,
            params={"stage": True},
        )

    await client.post(f"/artifacts/{ws}/ls-page/commit", headers=headers)

    # Get all files
    resp = await client.get(
        f"/files/{ws}/ls-page",
        headers=headers,
    )
    all_files = resp.json()
    assert len(all_files) == 5

    # Get with limit=2
    resp = await client.get(
        f"/files/{ws}/ls-page",
        headers=headers,
        params={"limit": 2},
    )
    page1 = resp.json()
    assert len(page1) == 2

    # Get with offset=2, limit=2
    resp = await client.get(
        f"/files/{ws}/ls-page",
        headers=headers,
        params={"offset": 2, "limit": 2},
    )
    page2 = resp.json()
    assert len(page2) == 2
    assert page2[0]["path"] != page1[0]["path"]

    # Get with offset=4 — should get 1 file
    resp = await client.get(
        f"/files/{ws}/ls-page",
        headers=headers,
        params={"offset": 4, "limit": 10},
    )
    last_page = resp.json()
    assert len(last_page) == 1


@pytest.mark.asyncio
async def test_list_files_prefix_filter(client: httpx.AsyncClient, admin_token: str):
    """list_files filters by prefix."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ls-prefix", "manifest": {"name": "ls-prefix"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload files in different dirs
    await client.put(
        f"/files/{ws}/ls-prefix/docs/readme.md",
        content=b"readme",
        headers=headers,
        params={"stage": True},
    )
    await client.put(
        f"/files/{ws}/ls-prefix/src/main.py",
        content=b"main",
        headers=headers,
        params={"stage": True},
    )
    await client.put(
        f"/files/{ws}/ls-prefix/root.txt",
        content=b"root",
        headers=headers,
        params={"stage": True},
    )

    await client.post(f"/artifacts/{ws}/ls-prefix/commit", headers=headers)

    # Filter by docs/ prefix
    resp = await client.get(
        f"/files/{ws}/ls-prefix",
        headers=headers,
        params={"prefix": "docs/"},
    )
    files = resp.json()
    assert all(f["path"].startswith("docs/") for f in files)
    assert len(files) == 1


# ── download weight tests ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_download_weight_tracking(client: httpx.AsyncClient, admin_token: str):
    """get_file uses download_weights from config to increment download_count."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    # Create artifact with download_weights config
    resp = await client.post(
        f"/artifacts/{ws}",
        json={
            "alias": "dl-weight",
            "manifest": {"name": "dl-weight"},
            "config": {"download_weights": {"model.bin": 10, "readme.txt": 0}},
            "stage": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload files
    await client.put(
        f"/files/{ws}/dl-weight/model.bin",
        content=b"model data",
        headers=headers,
        params={"stage": True},
    )
    await client.put(
        f"/files/{ws}/dl-weight/readme.txt",
        content=b"readme",
        headers=headers,
        params={"stage": True},
    )
    await client.post(f"/artifacts/{ws}/dl-weight/commit", headers=headers)

    # Check initial download_count
    resp = await client.get(f"/artifacts/{ws}/dl-weight", headers=headers)
    initial_count = resp.json()["download_count"]

    # Download model.bin (weight=10) — should increment by 10
    resp = await client.get(
        f"/files/{ws}/dl-weight/model.bin",
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.get(f"/artifacts/{ws}/dl-weight", headers=headers)
    assert resp.json()["download_count"] == initial_count + 10

    # Download readme.txt (weight=0) — should NOT increment
    resp = await client.get(
        f"/files/{ws}/dl-weight/readme.txt",
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.get(f"/artifacts/{ws}/dl-weight", headers=headers)
    assert resp.json()["download_count"] == initial_count + 10


@pytest.mark.asyncio
async def test_download_silent_mode(client: httpx.AsyncClient, admin_token: str):
    """get_file with silent=True skips download count increment."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "dl-silent", "manifest": {"name": "dl-silent"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200
    await client.put(
        f"/files/{ws}/dl-silent/test.txt",
        content=b"test",
        headers=headers,
        params={"stage": True},
    )
    await client.post(f"/artifacts/{ws}/dl-silent/commit", headers=headers)

    resp = await client.get(f"/artifacts/{ws}/dl-silent", headers=headers)
    initial_count = resp.json()["download_count"]

    # Download with silent=True
    resp = await client.get(
        f"/files/{ws}/dl-silent/test.txt",
        headers=headers,
        params={"silent": True},
    )
    assert resp.status_code == 200

    resp = await client.get(f"/artifacts/{ws}/dl-silent", headers=headers)
    assert resp.json()["download_count"] == initial_count


# ── version resolution tests ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_version_resolution_named(client: httpx.AsyncClient, admin_token: str):
    """Versioned artifacts resolve correctly by name."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    # Create and commit v1 (create sets _intent=new_version)
    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ver-named", "manifest": {"name": "ver-named"}, "stage": True, "version": "v1"},
        headers=headers,
    )
    assert resp.status_code == 200

    await client.put(
        f"/files/{ws}/ver-named/data.txt",
        content=b"version 1 data",
        headers=headers,
        params={"stage": True},
    )
    resp = await client.post(
        f"/artifacts/{ws}/ver-named/commit",
        json={"version": "v1"},
        headers=headers,
    )
    assert resp.status_code == 200

    # Read artifact to verify versions
    resp = await client.get(f"/artifacts/{ws}/ver-named", headers=headers)
    info = resp.json()
    assert len(info.get("versions", [])) == 1
    assert info["versions"][0]["version"] == "v1"

    # Read v1 file by name
    resp = await client.get(
        f"/files/{ws}/ver-named/data.txt",
        headers=headers,
        params={"version": "v1", "silent": True},
    )
    assert resp.status_code == 200
    assert resp.content == b"version 1 data"

    # Edit version (edit_version intent updates existing version in-place)
    resp = await client.put(
        f"/artifacts/{ws}/ver-named",
        json={"manifest": {"name": "ver-named", "edited": True}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    await client.put(
        f"/files/{ws}/ver-named/data.txt",
        content=b"version 1 updated",
        headers=headers,
        params={"stage": True},
    )
    resp = await client.post(
        f"/artifacts/{ws}/ver-named/commit",
        headers=headers,
    )
    assert resp.status_code == 200

    # Latest file should have updated content
    resp = await client.get(
        f"/files/{ws}/ver-named/data.txt",
        headers=headers,
        params={"silent": True},
    )
    assert resp.status_code == 200
    assert resp.content == b"version 1 updated"


@pytest.mark.asyncio
async def test_version_resolution_invalid(client: httpx.AsyncClient, admin_token: str):
    """get_file with nonexistent version returns error."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "ver-invalid", "manifest": {"name": "ver-invalid"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200
    await client.put(
        f"/files/{ws}/ver-invalid/test.txt",
        content=b"test",
        headers=headers,
        params={"stage": True},
    )
    await client.post(f"/artifacts/{ws}/ver-invalid/commit", headers=headers)

    resp = await client.get(
        f"/files/{ws}/ver-invalid/test.txt",
        headers=headers,
        params={"version": "nonexistent"},
    )
    assert resp.status_code in (400, 404, 500)


# ── nested directory tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nested_directory_files(client: httpx.AsyncClient, admin_token: str):
    """Files in nested directories are handled correctly."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ws = "test-ws"

    resp = await client.post(
        f"/artifacts/{ws}",
        json={"alias": "nested-dirs", "manifest": {"name": "nested-dirs"}, "stage": True},
        headers=headers,
    )
    assert resp.status_code == 200

    # Upload files in nested paths
    files_data = {
        "a/b/c/deep.txt": b"deep file",
        "a/b/mid.txt": b"mid file",
        "a/top.txt": b"top file",
        "root.txt": b"root file",
    }
    for path, content in files_data.items():
        await client.put(
            f"/files/{ws}/nested-dirs/{path}",
            content=content,
            headers=headers,
            params={"stage": True},
        )

    await client.post(f"/artifacts/{ws}/nested-dirs/commit", headers=headers)

    # List all files
    resp = await client.get(
        f"/files/{ws}/nested-dirs",
        headers=headers,
    )
    files = resp.json()
    names = sorted(f["path"] for f in files)
    assert "a/b/c/deep.txt" in names
    assert "root.txt" in names
    assert len(names) == 4

    # List with prefix a/b/
    resp = await client.get(
        f"/files/{ws}/nested-dirs",
        headers=headers,
        params={"prefix": "a/b/"},
    )
    files = resp.json()
    names = [f["path"] for f in files]
    assert all(n.startswith("a/b/") for n in names)
    assert len(names) == 2  # mid.txt and c/deep.txt

    # Download nested file
    resp = await client.get(
        f"/files/{ws}/nested-dirs/a/b/c/deep.txt",
        headers=headers,
        params={"silent": True},
    )
    assert resp.content == b"deep file"
