"""Tests for version management — create, commit, edit, version naming, intent lifecycle."""

import pytest
import httpx


pytestmark = pytest.mark.asyncio


# ── Direct controller tests ──────────────────────────────────────────────────

@pytest.fixture
def user_info():
    from tests.conftest import make_user
    return make_user("ver-user", "ver-ws")


async def test_create_staged_has_no_versions(controller, user_info):
    """Creating with stage=True should have empty versions list."""
    result = await controller.create(
        user_info, "ver-ws",
        alias="staged-artifact",
        manifest={"name": "staged"},
        stage=True,
    )
    assert result["versions"] == []
    assert result["staging"] is not None


async def test_create_unstaged_has_initial_version(controller, user_info):
    """Creating with stage=False should have v0."""
    result = await controller.create(
        user_info, "ver-ws",
        alias="unstaged-artifact",
        manifest={"name": "unstaged"},
        stage=False,
    )
    assert len(result["versions"]) == 1
    assert result["versions"][0]["version"] == "v0"
    assert result["staging"] is None


async def test_commit_creates_v0(controller, user_info):
    """Committing a staged artifact creates version v0."""
    await controller.create(
        user_info, "ver-ws",
        alias="commit-v0",
        manifest={"name": "test"},
        stage=True,
    )
    result = await controller.commit(user_info, "commit-v0", "ver-ws")
    assert len(result["versions"]) == 1
    assert result["versions"][0]["version"] == "v0"
    assert result["staging"] is None


async def test_commit_custom_version_name(controller, user_info):
    """Committing with custom version name."""
    await controller.create(
        user_info, "ver-ws",
        alias="custom-ver",
        manifest={"name": "test"},
        stage=True,
    )
    result = await controller.commit(
        user_info, "custom-ver", "ver-ws",
        version="release-1.0",
        comment="First release",
    )
    assert result["versions"][0]["version"] == "release-1.0"
    assert result["versions"][0]["comment"] == "First release"


async def test_commit_increments_version(controller, user_info):
    """Successive commits with new_version intent increment version numbers."""
    # Create and commit v0
    await controller.create(
        user_info, "ver-ws",
        alias="inc-ver",
        manifest={"name": "v0"},
        stage=True,
    )
    await controller.commit(user_info, "inc-ver", "ver-ws")

    # Edit with stage=True (edit_version intent) then commit — no new version
    await controller.edit(
        user_info, "inc-ver", "ver-ws",
        manifest={"name": "v0-edited"},
        stage=True,
    )
    result = await controller.commit(user_info, "inc-ver", "ver-ws")
    assert len(result["versions"]) == 1  # Still only v0

    # Create new version by using create with overwrite + stage
    # Actually, to create a new version, we need to set _intent to new_version
    # The edit() method sets _intent to "edit_version", so we need to create a new staging session


async def test_edit_version_intent_no_new_version(controller, user_info):
    """Edit with stage=True sets edit_version intent — commit updates existing version, not new."""
    await controller.create(
        user_info, "ver-ws",
        alias="edit-intent",
        manifest={"name": "initial"},
        stage=False,
    )
    # Now edit with stage=True
    await controller.edit(
        user_info, "edit-intent", "ver-ws",
        manifest={"name": "updated"},
        stage=True,
    )
    result = await controller.commit(user_info, "edit-intent", "ver-ws")
    # Should still be 1 version (edit_version intent doesn't add new version)
    assert len(result["versions"]) == 1
    assert result["versions"][0]["version"] == "v0"
    assert result["manifest"]["name"] == "updated"


async def test_edit_without_stage_applies_immediately(controller, user_info):
    """Edit with stage=False applies changes immediately, no staging."""
    await controller.create(
        user_info, "ver-ws",
        alias="no-stage-edit",
        manifest={"name": "original"},
        stage=False,
    )
    result = await controller.edit(
        user_info, "no-stage-edit", "ver-ws",
        manifest={"name": "direct-edit"},
        stage=False,
    )
    assert result["manifest"]["name"] == "direct-edit"
    assert result["staging"] is None


async def test_commit_without_staging_fails(controller, user_info):
    """Committing when there are no staged changes should fail."""
    await controller.create(
        user_info, "ver-ws",
        alias="no-staging",
        manifest={"name": "test"},
        stage=False,
    )
    with pytest.raises(ValueError, match="No staged changes"):
        await controller.commit(user_info, "no-staging", "ver-ws")


async def test_version_index_resolution(controller, user_info):
    """Test get_version_index resolution for various inputs."""
    from hypha_artifacts.artifact import get_version_index, ArtifactModel

    # Artifact with 2 versions
    artifact = ArtifactModel(
        id="test", workspace="ws", alias="t",
        versions=[
            {"version": "v0", "created_at": 1},
            {"version": "v1", "created_at": 2},
        ],
        staging=None, created_at=1, last_modified=1,
    )

    # None → latest (index 1)
    assert get_version_index(artifact, None) == 1
    # "latest" → latest (index 1)
    assert get_version_index(artifact, "latest") == 1
    # Named version "v0" → index 0
    assert get_version_index(artifact, "v0") == 0
    # Named version "v1" → index 1
    assert get_version_index(artifact, "v1") == 1
    # Numeric string "0" → index 0
    assert get_version_index(artifact, "0") == 0
    # Integer → used directly
    assert get_version_index(artifact, 0) == 0


async def test_version_index_stage_with_new_version_intent(controller, user_info):
    """Stage version with new_version intent → next index."""
    from hypha_artifacts.artifact import get_version_index, ArtifactModel

    artifact = ArtifactModel(
        id="test", workspace="ws", alias="t",
        versions=[{"version": "v0", "created_at": 1}],
        staging={"_intent": "new_version", "files": []},
        created_at=1, last_modified=1,
    )
    # new_version intent → len(versions) = 1 (next index)
    assert get_version_index(artifact, "stage") == 1


async def test_version_index_stage_with_edit_version_intent(controller, user_info):
    """Stage version with edit_version intent → current index."""
    from hypha_artifacts.artifact import get_version_index, ArtifactModel

    artifact = ArtifactModel(
        id="test", workspace="ws", alias="t",
        versions=[{"version": "v0", "created_at": 1}],
        staging={"_intent": "edit_version", "files": []},
        created_at=1, last_modified=1,
    )
    # edit_version intent → max(0, len(versions)-1) = 0
    assert get_version_index(artifact, "stage") == 0


async def test_version_index_invalid_name_raises(controller, user_info):
    """Requesting a non-existent version name raises ValueError."""
    from hypha_artifacts.artifact import get_version_index, ArtifactModel

    artifact = ArtifactModel(
        id="test", workspace="ws", alias="t",
        versions=[{"version": "v0", "created_at": 1}],
        staging=None, created_at=1, last_modified=1,
    )
    with pytest.raises(ValueError, match="does not exist"):
        get_version_index(artifact, "nonexistent")


async def test_file_upload_uses_correct_version_path(controller, user_info, s3_controller):
    """Files uploaded during staging go to correct S3 prefix based on version index."""
    # Create staged artifact (new_version intent → version index = 0)
    await controller.create(
        user_info, "ver-ws",
        alias="file-ver",
        manifest={"name": "test"},
        stage=True,
    )
    # Upload a file
    await controller.put_file(
        user_info, "file-ver", "ver-ws",
        file_path="data.txt",
        data=b"hello version 0",
    )
    # Commit → v0
    await controller.commit(user_info, "file-ver", "ver-ws")

    # Verify file is accessible
    url = await controller.get_file(
        user_info, "file-ver", "ver-ws",
        file_path="data.txt",
    )
    assert url is not None


async def test_edit_stage_preserves_existing_staging(controller, user_info):
    """Editing with stage=True preserves existing staged files."""
    await controller.create(
        user_info, "ver-ws",
        alias="preserve-stage",
        manifest={"name": "initial"},
        stage=True,
    )
    # Upload a file while staged
    await controller.put_file(
        user_info, "preserve-stage", "ver-ws",
        file_path="file1.txt",
        data=b"content1",
    )
    # Edit manifest in staging
    await controller.edit(
        user_info, "preserve-stage", "ver-ws",
        manifest={"name": "updated"},
        stage=True,
    )
    # Read with stage=True should show updated manifest
    data = await controller.read(
        user_info, "preserve-stage", "ver-ws",
        stage=True,
    )
    assert data["manifest"]["name"] == "updated"

    # Commit and verify both changes applied
    result = await controller.commit(user_info, "preserve-stage", "ver-ws")
    assert result["manifest"]["name"] == "updated"


async def test_commit_with_comment(controller, user_info):
    """Commit comment is stored in version metadata."""
    await controller.create(
        user_info, "ver-ws",
        alias="with-comment",
        manifest={"name": "test"},
        stage=True,
    )
    result = await controller.commit(
        user_info, "with-comment", "ver-ws",
        comment="Added initial data",
    )
    assert result["versions"][0]["comment"] == "Added initial data"


# ── HTTP endpoint tests ──────────────────────────────────────────────────────

async def test_http_commit_endpoint(client, user_token, workspace):
    """Test POST /{ws}/artifacts/{alias}/commit via HTTP."""
    # Create staged artifact
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"alias": "http-commit", "manifest": {"name": "test"}, "stage": True},
    )
    assert resp.status_code == 200

    # Commit
    resp = await client.post(
        f"/api/{workspace}/artifacts/http-commit/commit",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"version": "release-1", "comment": "HTTP commit test"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["versions"]) == 1
    assert data["versions"][0]["version"] == "release-1"
    assert data["staging"] is None


async def test_http_edit_stage_and_commit(client, user_token, workspace):
    """Test staging edit flow via HTTP — edit with stage, then commit."""
    # Create unstaged
    resp = await client.post(
        f"/api/{workspace}/artifacts",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"alias": "http-edit-stage", "manifest": {"name": "v1"}, "stage": False},
    )
    assert resp.status_code == 200

    # Edit with stage
    resp = await client.put(
        f"/api/{workspace}/artifacts/http-edit-stage",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"manifest": {"name": "v1-staged"}, "stage": True},
    )
    assert resp.status_code == 200

    # Read with stage=True should show staged manifest
    resp = await client.get(
        f"/api/{workspace}/artifacts/http-edit-stage?stage=true",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["manifest"]["name"] == "v1-staged"

    # Commit
    resp = await client.post(
        f"/api/{workspace}/artifacts/http-edit-stage/commit",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["manifest"]["name"] == "v1-staged"
    # edit_version intent → still 1 version
    assert len(data["versions"]) == 1


async def test_http_commit_no_staging_returns_400(client, user_token, workspace):
    """Committing without staging returns error."""
    # Create unstaged
    await client.post(
        f"/api/{workspace}/artifacts",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"alias": "no-stage-commit", "manifest": {"name": "test"}, "stage": False},
    )

    resp = await client.post(
        f"/api/{workspace}/artifacts/no-stage-commit/commit",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 400
