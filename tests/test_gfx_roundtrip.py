"""The branch-scoped GFX workflow through real export, ZIP import and Git."""

import hashlib
import io
import json
import zipfile

import pytest

from conftest import BRANCH, INTEGRATION, artifact_zip, git, make_zip
from git_bridge.artifact import parse_artifact
from git_bridge.errors import ChecksumMismatch, SnapshotError
from git_bridge.workspace import reconstruct_workspace
from test_additional_branches import GFX, env, names
from test_snapshot import BASE_LISTED, MANIFEST_PATH, git_show, manifest_md, png, selected_tree


def read_pair(env, branch):
    snap, diff = names(branch)
    return (env.export_root / snap).read_bytes(), (env.export_root / diff).read_bytes()


def verify(env, pair, branch=GFX):
    return reconstruct_workspace(*pair, repository=env.github_repo, working_branch=branch)


@pytest.fixture
def gfx(env):
    base = env.commit_to(INTEGRATION, {
        MANIFEST_PATH: manifest_md(*BASE_LISTED),
        "assets/gfx/inherited.png": png(b"inherited"),
        "assets/gfx/inherited.svg": b'<svg id="inherited"/>\r\n',
        "assets/gfx/delete.png": png(b"delete"),
        "assets/gfx/rename.svg": b'<svg id="rename"/>\n',
        "assets/gfx/rename.png": png(b"rename binary"),
        "assets/gfx/sibling.png": png(b"untouched sibling"),
    })
    env.set_branch(BRANCH, base)
    env.set_branch(GFX, base)
    env.commit_to(GFX, {
        MANIFEST_PATH: manifest_md(*BASE_LISTED, roots=("assets/gfx/",)),
        "assets/gfx/working-only.png": png(b"working only"),
    })
    result = env.repo.refresh()
    assert result.ok and result.additional_branches[GFX].state == "ok"
    return env


def test_gfx_export_reconstruct_push_refresh_round_trip(gfx):
    design_before = read_pair(gfx, None)
    manifest, files = verify(gfx, read_pair(gfx, GFX))
    assert files == selected_tree(gfx, gfx.head(GFX))
    assert files["assets/gfx/inherited.png"] == png(b"inherited")
    assert files["assets/gfx/inherited.svg"] == b'<svg id="inherited"/>\r\n'
    assert files["assets/gfx/working-only.png"] == png(b"working only")
    assert manifest["artifact_roots"] == []
    assert manifest["working_diff"]["working_artifact_roots"] == ["assets/gfx/"]
    assert manifest["working_diff"]["working_sha256"] == {
        p: hashlib.sha256(b).hexdigest() for p, b in files.items()
    }
    # Build H and its binary patch using only the reconstructed transport.
    local = gfx.tmp / "reader"
    local.mkdir()
    git(local, "init", "--quiet")
    for path, data in files.items():
        target = local / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(local, "add", "-A")
    git(local, "commit", "--quiet", "-m", "D")
    edits = {
        "AGENTS.md": b"coherent documentation update\n",
        "assets/gfx/inherited.png": png(b"modified binary"),
        "assets/gfx/inherited.svg": b'<svg id="modified"/>\n',
        "assets/gfx/new.png": png(b"added binary"),
        "assets/gfx/new.svg": b'<svg id="added"/>\n',
    }
    for path, data in edits.items():
        (local / path).write_bytes(data)
    (local / "assets/gfx/delete.png").unlink()
    (local / "assets/gfx/rename.svg").rename(local / "assets/gfx/renamed.svg")
    (local / "assets/gfx/rename.png").rename(local / "assets/gfx/renamed.png")
    git(local, "add", "-A")
    # git() decodes text but this patch is ASCII/UTF-8, including binary hunks.
    patch = (git(local, "diff", "--cached", "--binary", "--full-index", "-M") + "\n").encode()
    assert b"GIT binary patch" in patch and b"rename from" in patch
    package = artifact_zip(patch, manifest["working_commit"], branch=GFX, repository=gfx.github_repo)
    artifact = parse_artifact(package, gfx.limits)
    result = gfx.repo.push_and_refresh(artifact)
    assert result.ok and result.snapshot_refresh == "success", result
    refreshed, rebuilt = verify(gfx, read_pair(gfx, GFX))
    assert result.snapshot_generation_id == refreshed["generation_id"]
    expected = {**files, **edits}
    del expected["assets/gfx/delete.png"]
    expected["assets/gfx/renamed.svg"] = expected.pop("assets/gfx/rename.svg")
    expected["assets/gfx/renamed.png"] = expected.pop("assets/gfx/rename.png")
    assert rebuilt == expected == selected_tree(gfx, result.new_sha)
    for path, data in expected.items():
        assert git_show(gfx, result.new_sha, path) == data
    assert rebuilt["assets/gfx/sibling.png"] == files["assets/gfx/sibling.png"]
    assert gfx.head(INTEGRATION) == manifest["integration_commit"]
    assert read_pair(gfx, None) == design_before
    design, source_only = verify(gfx, design_before, BRANCH)
    assert design["format_version"] == 2
    assert not any(p.startswith("assets/gfx/") for p in source_only)
    # Replaying the approved package is stale after its first successful Push.
    stale = gfx.repo.push(artifact)
    assert not stale.ok and stale.error.code == "remote_changed"


def test_gfx_rejects_mismatched_corrupt_and_wrong_branch_artifacts(gfx):
    pair = read_pair(gfx, GFX)
    with pytest.raises(SnapshotError, match="branch mismatch"):
        verify(gfx, pair, BRANCH)
    gfx.commit_to(GFX, {"assets/gfx/working-only.png": png(b"next")})
    assert gfx.repo.refresh().additional_branches[GFX].state == "ok"
    newer = read_pair(gfx, GFX)
    with pytest.raises(SnapshotError, match="SHA-256"):
        verify(gfx, (pair[0], newer[1]))
    with pytest.raises(SnapshotError, match="SHA-256"):
        verify(gfx, (pair[0], pair[1] + b"corruption"))
    with zipfile.ZipFile(io.BytesIO(pair[0])) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["AGENTS.md"] = b"corrupted snapshot\n"
    with pytest.raises(SnapshotError, match="integrity mismatch"):
        verify(gfx, (make_zip(members), pair[1]))
    metadata = json.loads(members["snapshot.json"])
    metadata["generation_id"] = "mismatched-generation"
    members["snapshot.json"] = json.dumps(metadata).encode()
    with pytest.raises(SnapshotError, match="generation"):
        verify(gfx, (make_zip(members), pair[1]))
    package = artifact_zip(b"patch\n", gfx.head(GFX), branch=GFX)
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        request = archive.read("request.json")
    with pytest.raises(ChecksumMismatch):
        parse_artifact(make_zip({"request.json": request, "changes.patch": b"corrupted\n"}), gfx.limits)
