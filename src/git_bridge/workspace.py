"""Verify a downloaded generation and reconstruct its selected working tree.

No remote repository or credentials are needed. Reconstruction takes place in
a temporary repository; callers receive only verified paths and original bytes.
"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath

from .errors import SnapshotError
from .gitcmd import Git
from .store import check_relative_path, git_blob_sha1


def _workspace_path(path: str) -> None:
    check_relative_path(path)
    if PureWindowsPath(path).drive or any(part.lower() == ".git" for part in path.split("/")):
        raise SnapshotError(f"reserved workspace path {path!r}")


def reconstruct_workspace(
    snapshot: bytes,
    overlay: bytes,
    *,
    repository: str,
    working_branch: str,
    max_total_bytes: int = 200 * 1024 * 1024,
) -> tuple[dict, dict[str, bytes]]:
    """Return (snapshot.json, selected working files), failing on inconsistency.

    The explicit expected repository/branch prevents using the default pair for
    a GFX operation. Freshness against GitHub remains the Push importer's
    expected_base_sha check; an offline reader cannot establish remote freshness.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
            entries = archive.infolist()
            if len({e.filename for e in entries}) != len(entries):
                raise SnapshotError("duplicate snapshot ZIP member")
            if sum(e.file_size for e in entries) > max_total_bytes:
                raise SnapshotError("snapshot exceeds workspace size limit")
            manifest = json.loads(archive.read("snapshot.json"))
            files = {e.filename: archive.read(e) for e in entries if e.filename != "snapshot.json"}
    except (ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise SnapshotError(f"invalid snapshot ZIP: {exc}") from exc

    if manifest.get("format_version") not in (2, 3):
        raise SnapshotError("unsupported snapshot format")
    if manifest.get("repository") != repository or manifest.get("working_branch") != working_branch:
        raise SnapshotError("snapshot repository or working branch mismatch")
    wd = manifest["working_diff"]
    if wd["base_commit"] != manifest["integration_commit"] or wd["target_commit"] != manifest["working_commit"]:
        raise SnapshotError("snapshot commit metadata mismatch")
    if len(overlay) != wd["bytes"] or hashlib.sha256(overlay).hexdigest() != wd["sha256"]:
        raise SnapshotError("overlay SHA-256 or size mismatch")
    header = overlay.split(b"\n\n", 1)[0].splitlines()
    for expected in (
        f"# generation: {manifest['generation_id']}",
        f"# repository: {repository}",
        f"# base: {manifest['integration_branch']} {manifest['integration_commit']}",
        f"# target: {working_branch} {manifest['working_commit']}",
    ):
        if expected.encode() not in header:
            raise SnapshotError("overlay generation or branch metadata mismatch")
    if set(files) != set(manifest["files"]):
        raise SnapshotError("snapshot inventory mismatch")
    for path, data in files.items():
        _workspace_path(path)
        info = manifest["files"][path]
        if len(data) != info["size"] or git_blob_sha1(data) != info["blob_sha"]:
            raise SnapshotError(f"snapshot integrity mismatch: {path}")
        if "sha256" in info and hashlib.sha256(data).hexdigest() != info["sha256"]:
            raise SnapshotError(f"snapshot SHA-256 mismatch: {path}")
    for path in wd["working_files"]:
        _workspace_path(path)

    with tempfile.TemporaryDirectory(prefix="gb-workspace-") as temporary:
        root = Path(temporary)
        git = Git(root)
        git.run(["init", "--quiet"])
        for path, data in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        body = overlay.split(b"\n\n", 1)[1]
        if bool(body) == wd["empty"]:
            raise SnapshotError("overlay empty flag mismatch")
        if body:
            result = git.run(["apply", "--whitespace=nowarn", "-"], input=overlay, check=False)
            if result.returncode:
                raise SnapshotError(f"overlay does not apply: {result.stderr}")
        if any(p.is_symlink() for p in root.rglob("*")):
            raise SnapshotError("overlay produced a symlink")
        rebuilt = {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts
        }
    if {p: git_blob_sha1(data) for p, data in rebuilt.items()} != wd["working_files"]:
        raise SnapshotError("reconstructed working inventory or Git hash mismatch")
    if "working_sha256" in wd:
        if {p: hashlib.sha256(data).hexdigest() for p, data in rebuilt.items()} != wd["working_sha256"]:
            raise SnapshotError("reconstructed working SHA-256 mismatch")
    if sum(map(len, rebuilt.values())) > max_total_bytes:
        raise SnapshotError("reconstructed workspace exceeds size limit")
    return manifest, rebuilt
