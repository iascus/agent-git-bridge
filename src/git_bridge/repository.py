"""Per-repository Git operations: clone cache, fetch/status, the guarded
validate/push pipeline (isolated temporary worktree), and refresh of the
integration snapshot + working-branch overlay."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from . import pathglob
from .artifact import OBJECT_ID_RE, PushArtifact, PushRequest
from .config import RepositoryConfig, Settings, ValidationCommand
from .errors import (
    BridgeError,
    ConfigError,
    GitError,
    NotAllowed,
    PatchDoesNotApply,
    PatchPolicyViolation,
    PushRace,
    PushRejected,
    RebaseFailed,
    RemoteChanged,
    SnapshotError,
    SnapshotNotConfigured,
    UnknownRepository,
    ValidationFailed,
)
from .events import EventLog
from .github import GitHubApi, GitHubClient, PullRequestError
from .gitcmd import Git, github_auth_env, minimal_env, tail
from .results import (
    AdditionalBranchRefresh,
    AdditionalBranchStatus,
    BranchHead,
    ChangedFile,
    CheckResult,
    ErrorInfo,
    PullRequestInfo,
    PushOutcome,
    RebaseInfo,
    RefreshOutcome,
    RepositoryStatus,
    SnapshotInfo,
    ValidationReport,
    WorkingDiffInfo,
)
from .snapshot import Generation, build_generation, export_generation
from .store import SnapshotStore

StoreFactory = Callable[["Repository", "str | None"], SnapshotStore]

REGULAR_FILE_MODES = frozenset({"100644", "100755", "000000"})
_PUSH_RACE_REASONS = ("non-fast-forward", "fetch first", "stale info", "already exists")
# Git's own wording (verified across versions) when a fetch refspec names a
# branch the remote does not have; distinct from any network/auth failure,
# which must never be mistaken for "the branch does not exist yet".
_MISSING_REF_MARKER = "couldn't find remote ref"
VALIDATION_OUTPUT_TAIL = 4000


def _error_info(exc: BridgeError) -> ErrorInfo:
    return ErrorInfo(code=exc.code, message=exc.message, http_status=exc.http_status, details=exc.details)


@dataclass
class _PreparedBranch:
    """The git-level half of one additional working branch's refresh,
    computed while the repository lock is held. ``export()`` (the Drive/local
    upload) runs afterwards, outside that lock, under ``export_lock`` only."""

    branch: str
    store: SnapshotStore | None = None
    generation: Generation | None = None
    rebase: RebaseInfo | None = None
    skipped: bool = False
    error: ErrorInfo | None = None
    working_commit: str | None = None


def normalise_commit_message(message: str) -> str:
    lines = [line.rstrip() for line in message.strip().splitlines()]
    return "\n".join(lines) + "\n"


class Repository:
    def __init__(
        self,
        key: str,
        config: RepositoryConfig,
        settings: Settings,
        *,
        events: EventLog | None = None,
        store_factory: StoreFactory | None = None,
        github: GitHubApi | None = None,
    ) -> None:
        self.key = key
        self.config = config
        self.settings = settings
        self.events = events or EventLog()
        self.store_factory = store_factory
        self.github = github
        self.git = Git(
            config.local_path, timeout=settings.git_timeout_seconds, extra_config=settings.git_extra_config
        )
        # Git operations on this repository's clone are serialised...
        self.lock = threading.Lock()
        # ...and so are snapshot exports, separately, so a slow Drive upload
        # never blocks a push.
        self.export_lock = threading.Lock()

    # ------------------------------------------------------------------ setup

    def _network_env(self) -> dict[str, str]:
        if self.settings.github_token_file is None or not self.config.effective_remote_url.startswith(
            "https://github.com/"
        ):
            return {}
        return github_auth_env(self.github_token())

    def github_token(self) -> str:
        token_file = self.settings.github_token_file
        if token_file is None:
            raise ConfigError("github_token_file is not configured")
        try:
            token = token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError("cannot read GitHub token file") from exc
        if not token:
            raise ConfigError("GitHub token file is empty")
        return token

    def ensure_clone(self) -> None:
        """Create the persistent bare clone, or verify an existing one."""
        path = self.config.local_path
        url = self.config.effective_remote_url
        remote = self.config.remote
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            self.git.at(path.parent).run(["init", "--bare", "--quiet", str(path)])
            self.git.run(["remote", "add", remote, url])
            self.events.emit("clone_initialised", repo=self.key)
            return
        try:
            is_bare = self.git.text(["rev-parse", "--is-bare-repository"])
            actual_url = self.git.text(["remote", "get-url", remote])
        except GitError as exc:
            raise ConfigError(f"local clone for {self.key!r} is not a usable repository") from exc
        if is_bare != "true":
            raise ConfigError(f"local clone for {self.key!r} must be a bare repository")
        if actual_url in self.config.former_remote_urls:
            # Declared GitHub rename: follow it rather than relying on redirects.
            self.git.run(["remote", "set-url", remote, url])
            self.events.emit("clone_remote_renamed", repo=self.key, old=actual_url, new=url)
        elif actual_url != url:
            raise ConfigError(
                f"local clone for {self.key!r} points at a different remote URL; "
                "fix the configuration or delete the clone (it is a disposable cache)"
            )

    def tracking_ref(self, branch: str) -> str:
        return f"refs/remotes/{self.config.remote}/{branch}"

    def _resolve(self, branch: str) -> str:
        return self.git.text(["rev-parse", "--verify", "--end-of-options", self.tracking_ref(branch) + "^{commit}"])

    def fetch(self, *branches: str) -> dict[str, str]:
        """Fetch the given branches (any role this repository knows about) in
        one operation; return their heads. Every named branch must exist on
        the remote; use fetch_optional() for one that may not."""
        for branch in branches:
            if branch not in self.config.known_branches:
                raise NotAllowed("branch is not configured for this repository")
        refspecs = [f"+refs/heads/{b}:{self.tracking_ref(b)}" for b in branches]
        self.git.run(
            ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", self.config.remote, *refspecs],
            env=self._network_env(),
        )
        return {b: self._resolve(b) for b in branches}

    def fetch_optional(self, branch: str) -> str | None:
        """Fetch one additional working branch; None if it does not exist on
        the remote. Any other failure (network, auth, ...) propagates, so it
        is never mistaken for 'the branch does not exist'."""
        if branch not in self.config.additional_working_branches:
            raise NotAllowed("branch is not an additional working branch")
        refspec = f"+refs/heads/{branch}:{self.tracking_ref(branch)}"
        result = self.git.run(
            ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", self.config.remote, refspec],
            env=self._network_env(),
            check=False,
        )
        if result.returncode == 0:
            return self._resolve(branch)
        if _MISSING_REF_MARKER in result.stderr.lower():
            return None
        raise GitError("git fetch failed", returncode=result.returncode, stderr=tail(result.stderr))

    def fetch_heads(self) -> tuple[str, str]:
        """(integration head M, working head D), resolved together. Both
        must exist: this is the required default pair."""
        heads = self.fetch(*self.config.branches)
        return heads[self.config.integration_branch], heads[self.config.working_branch]

    def _relationship(self, integration: str, working: str) -> tuple[str | None, int | None, int | None]:
        from .snapshot import _branch_relationship

        return _branch_relationship(self.git, integration, working)

    def status(self) -> RepositoryStatus:
        cfg = self.config
        integration = BranchHead(branch=cfg.integration_branch)
        working = BranchHead(branch=cfg.working_branch)
        status = RepositoryStatus(repository=cfg.github_repo, key=self.key, integration=integration, working=working)
        with self.lock:
            self.ensure_clone()
            for head in (integration, working):
                try:
                    head.commit = self.fetch(head.branch)[head.branch]
                except GitError as exc:
                    head.error = exc.message
            if integration.commit and working.commit:
                status.merge_base_commit, status.working_ahead_by, status.working_behind_by = self._relationship(
                    integration.commit, working.commit
                )
                status.rebase = self._rebase_check(integration.commit, working.commit, cfg.working_branch)
            for branch in cfg.additional_working_branches:
                status.additional_branches[branch] = self._status_for_additional_branch(branch)
        if cfg.export is not None and self.store_factory is not None:
            try:
                store = self._store()
                snap = store.get_artifact_info("snapshot") or {}
                diff = store.get_artifact_info("working_diff") or {}
                files = snap.get("files", "")
                status.snapshot = SnapshotInfo(
                    generation_id=snap.get("generation_id"),
                    generated_at=snap.get("generated_at"),
                    integration_commit=snap.get("integration_commit"),
                    working_commit=snap.get("working_commit"),
                    snapshot_name=snap.get("name"),
                    working_diff_name=diff.get("name"),
                    file_count=int(files) if files.isdigit() else None,
                    consistent=bool(snap) and snap.get("generation_id") == diff.get("generation_id"),
                )
            except Exception as exc:  # status must still report Git state
                status.snapshot = SnapshotInfo(error=f"{type(exc).__name__}: {str(exc)[:300]}")
        return status

    def _status_for_additional_branch(self, branch: str) -> AdditionalBranchStatus:
        """Caller holds self.lock. Never raises: a problem with one
        additional branch must not break /status for the rest of the repo."""
        try:
            commit = self.fetch_optional(branch)
        except BridgeError as exc:
            return AdditionalBranchStatus(branch=branch, state="failed", error=exc.message)
        if commit is None:
            return AdditionalBranchStatus(branch=branch, state="skipped_missing")
        result = AdditionalBranchStatus(branch=branch, state="ok", commit=commit)
        if self.config.export is not None and self.store_factory is not None:
            try:
                store = self._store(branch)
                snap = store.get_artifact_info("snapshot") or {}
                diff = store.get_artifact_info("working_diff") or {}
                result.generation_id = snap.get("generation_id")
                result.snapshot_name = snap.get("name")
                result.working_diff_name = diff.get("name")
            except Exception:
                pass  # informational only
        return result

    # --------------------------------------------------------------- snapshot

    @property
    def snapshot_name(self) -> str:
        export = self.config.export
        return export.snapshot_name if export and export.snapshot_name else f"{self.key}-snapshot.zip"

    @property
    def working_diff_name(self) -> str:
        export = self.config.export
        return export.working_diff_name if export and export.working_diff_name else f"{self.key}-working.diff"

    def _additional_snapshot_name(self, branch: str) -> str:
        return f"{self.key}-{branch}-snapshot.zip"

    def _additional_working_diff_name(self, branch: str) -> str:
        return f"{self.key}-{branch}-working.diff"

    def _store(self, branch: str | None = None) -> SnapshotStore:
        """``branch=None`` is the repository's default pair (unchanged
        artifact identity); any other value is an additional working
        branch's own, independently identified pair."""
        if self.config.export is None:
            raise SnapshotNotConfigured("repository has no export configuration")
        if self.store_factory is None:
            raise SnapshotNotConfigured("no snapshot transport is configured")
        try:
            return self.store_factory(self, branch)
        except BridgeError:
            raise
        except Exception as exc:
            raise SnapshotError(f"cannot open snapshot store: {type(exc).__name__}: {str(exc)[:300]}") from exc

    def refresh(self, *, allow_rebase: bool = True) -> RefreshOutcome:
        """Resolve the default pair's branch heads together and export one
        generation: the integration snapshot and the integration -> working
        overlay. Then, best-effort and independently of each other and of
        the default pair, do the same for every configured additional
        working branch that exists on the remote (one not found is reported
        as skipped, never an error; one that fails some other way is
        reported as failed, which must never be confused with "skipped").

        With ``rebase_onto_integration`` and ``allow_rebase``, a working
        branch is first unconditionally rebased onto the integration
        branch's current head when it is ahead; a conflict or any other
        failure raises RebaseFailed, aborting the whole refresh (no
        snapshot exported for any branch) rather than being reported
        per-branch. Otherwise, with ``rebase_after_squash_merge`` and
        ``allow_rebase``, a working branch that still contains a
        squash-merged PR is first rebased onto the integration branch
        (reported per-branch, never aborting). A push refreshes with
        ``allow_rebase=False``: it only reports whether a rebase is
        needed."""
        cfg = self.config
        outcome = RefreshOutcome(
            repository=cfg.github_repo,
            key=self.key,
            integration_branch=cfg.integration_branch,
            working_branch=cfg.working_branch,
        )
        started = time.monotonic()
        try:
            store = self._store()
            with self.lock:
                self.ensure_clone()
                integration, working = self.fetch_heads()
                if allow_rebase and cfg.rebase_onto_integration:
                    self._remove_stale_worktrees()
                    outcome.rebase = self._rebase_onto_integration(integration, working, cfg.working_branch)
                    if outcome.rebase.state == "rebased":
                        working = outcome.rebase.new_commit
                else:
                    outcome.rebase = self._rebase_check(integration, working, cfg.working_branch)
                    if (
                        allow_rebase
                        and cfg.rebase_after_squash_merge
                        and outcome.rebase is not None
                        and outcome.rebase.state == "needed"
                    ):
                        self._remove_stale_worktrees()
                        outcome.rebase = self._rebase_after_merge(integration, working, outcome.rebase, cfg.working_branch)
                        if outcome.rebase.state == "rebased":
                            working = outcome.rebase.new_commit
                gen = build_generation(
                    self.git,
                    integration_commit=integration,
                    working_commit=working,
                    repository=cfg.github_repo,
                    project_key=self.key,
                    integration_branch=cfg.integration_branch,
                    working_branch=cfg.working_branch,
                    export=cfg.export,
                    snapshot_name=self.snapshot_name,
                    diff_name=self.working_diff_name,
                    additional_working_branches=list(cfg.additional_working_branches),
                )
                # Git-level work only; exporting (potentially slow) happens
                # below, after self.lock is released.
                prepared = [
                    self._prepare_additional_branch(branch, integration, allow_rebase=allow_rebase)
                    for branch in cfg.additional_working_branches
                ]
            with self.export_lock:
                result = export_generation(store, gen)
            m = gen.manifest
            d = m["working_diff"]
            outcome.ok = True
            outcome.integration_commit = integration
            outcome.working_commit = working
            outcome.merge_base_commit = m["merge_base_commit"]
            outcome.working_ahead_by = m["working_ahead_by"]
            outcome.working_behind_by = m["working_behind_by"]
            outcome.generation_id = result.generation_id
            outcome.uploaded = result.uploaded
            outcome.snapshot_name = gen.snapshot_name
            outcome.snapshot_sha256 = result.snapshot_sha256
            outcome.snapshot_bytes = result.snapshot_bytes
            outcome.file_count = len(m["files"])
            outcome.not_exported = len(m["not_exported"])
            outcome.working_diff = WorkingDiffInfo(
                filename=d["filename"],
                sha256=d["sha256"] if result.uploaded else (store.get_artifact_info("working_diff") or {}).get("sha256", d["sha256"]),
                bytes=d["bytes"],
                empty=d["empty"],
                files_changed=d["files_changed"],
                insertions=d["insertions"],
                deletions=d["deletions"],
            )
            outcome.additional_branches = {p.branch: self._export_additional_branch(p) for p in prepared}
        except BridgeError as exc:
            outcome.error = _error_info(exc)
        self.events.emit(
            "refresh",
            repo=self.key,
            repository=cfg.github_repo,
            integration_commit=outcome.integration_commit,
            working_commit=outcome.working_commit,
            generation_id=outcome.generation_id,
            uploaded=outcome.uploaded,
            ok=outcome.ok,
            error=outcome.error.code if outcome.error else None,
            error_message=outcome.error.message if outcome.error else None,
            rebase=outcome.rebase.state if outcome.rebase else None,
            rebase_pr=outcome.rebase.pull_request if outcome.rebase else None,
            files=outcome.file_count,
            overlay_files=outcome.working_diff.files_changed if outcome.working_diff else None,
            additional_branches={b: r.state for b, r in outcome.additional_branches.items()},
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return outcome.summarise()

    def _prepare_additional_branch(self, branch: str, integration: str, *, allow_rebase: bool) -> _PreparedBranch:
        """Fetch, rebase-check (and rebase if due) and build one additional
        branch's generation. Caller holds self.lock. Any failure is caught
        here, never raised: one branch's trouble can never affect the
        default pair or another additional branch. The one exception is
        RebaseFailed (rebase_onto_integration): that one is deliberately
        re-raised, aborting the whole refresh rather than just this branch."""
        try:
            store = self._store(branch)
            branch_head = self.fetch_optional(branch)
            if branch_head is None:
                return _PreparedBranch(branch=branch, store=store, skipped=True)
            if allow_rebase and self.config.rebase_onto_integration:
                self._remove_stale_worktrees()
                rebase_info = self._rebase_onto_integration(integration, branch_head, branch)
                if rebase_info.state == "rebased":
                    branch_head = rebase_info.new_commit
            else:
                rebase_info = self._rebase_check(integration, branch_head, branch)
                if (
                    allow_rebase
                    and self.config.rebase_after_squash_merge
                    and rebase_info is not None
                    and rebase_info.state == "needed"
                ):
                    self._remove_stale_worktrees()
                    rebase_info = self._rebase_after_merge(integration, branch_head, rebase_info, branch)
                    if rebase_info.state == "rebased":
                        branch_head = rebase_info.new_commit
            gen = build_generation(
                self.git,
                integration_commit=integration,
                working_commit=branch_head,
                repository=self.config.github_repo,
                project_key=self.key,
                integration_branch=self.config.integration_branch,
                working_branch=branch,
                export=self.config.export,
                snapshot_name=self._additional_snapshot_name(branch),
                diff_name=self._additional_working_diff_name(branch),
                additional_working_branches=list(self.config.additional_working_branches),
            )
            return _PreparedBranch(branch=branch, store=store, generation=gen, rebase=rebase_info, working_commit=branch_head)
        except RebaseFailed:
            raise
        except BridgeError as exc:
            return _PreparedBranch(branch=branch, error=_error_info(exc))

    def _export_additional_branch(self, prepared: _PreparedBranch) -> AdditionalBranchRefresh:
        """Caller does not hold self.lock; only export_lock, briefly."""
        if prepared.error is not None:
            return AdditionalBranchRefresh(branch=prepared.branch, state="failed", error=prepared.error)
        if prepared.skipped:
            return AdditionalBranchRefresh(branch=prepared.branch, state="skipped_missing")
        gen, store = prepared.generation, prepared.store
        assert gen is not None and store is not None  # guaranteed by _prepare_additional_branch
        try:
            with self.export_lock:
                result = export_generation(store, gen)
        except BridgeError as exc:
            return AdditionalBranchRefresh(
                branch=prepared.branch,
                state="failed",
                error=_error_info(exc),
                working_commit=prepared.working_commit,
                rebase=prepared.rebase,
            )
        d = gen.manifest["working_diff"]
        return AdditionalBranchRefresh(
            branch=prepared.branch,
            state="ok",
            working_commit=prepared.working_commit,
            generation_id=result.generation_id,
            uploaded=result.uploaded,
            snapshot_name=gen.snapshot_name,
            snapshot_sha256=result.snapshot_sha256,
            snapshot_bytes=result.snapshot_bytes,
            file_count=len(gen.manifest["files"]),
            not_exported=len(gen.manifest["not_exported"]),
            working_diff=WorkingDiffInfo(
                filename=d["filename"],
                sha256=d["sha256"] if result.uploaded else (store.get_artifact_info("working_diff") or {}).get("sha256", d["sha256"]),
                bytes=d["bytes"],
                empty=d["empty"],
                files_changed=d["files_changed"],
                insertions=d["insertions"],
                deletions=d["deletions"],
            ),
            rebase=prepared.rebase,
        )

    def push_and_refresh(self, artifact: PushArtifact) -> PushOutcome:
        """Push to the selected working branch, open a PR if configured, then
        refresh every pair (default and additional) from the branch heads as
        they now are. Failures after the push are reported but never turn a
        successful push into a failure."""
        outcome = self.push(artifact)
        if not outcome.ok or outcome.new_sha is None:
            return outcome
        outcome.pull_request = self._ensure_pull_request(outcome)
        outcome.rebase_base = self.config.integration_branch
        if self.config.export is None or self.store_factory is None:
            outcome.snapshot_refresh = "not_configured"
            try:
                outcome.rebase = self.rebase_status(outcome.branch)
            except BridgeError as exc:  # informational only; the push has succeeded
                outcome.rebase = RebaseInfo(state="failed", error=exc.message)
            return outcome.summarise()
        refreshed = self.refresh(allow_rebase=False)  # a push never rewrites history
        outcome.rebase = self._rebase_of_pushed_branch(refreshed, outcome.branch)
        if not refreshed.ok:
            outcome.snapshot_refresh = "failed"
            outcome.snapshot_error = refreshed.error.message if refreshed.error else "unknown error"
        elif outcome.branch == self.config.working_branch:
            outcome.snapshot_refresh = "success"
            outcome.snapshot_generation_id = refreshed.generation_id
        else:
            selected = refreshed.additional_branches.get(outcome.branch)
            if selected is not None and selected.state == "ok" and selected.generation_id:
                outcome.snapshot_refresh = "success"
                outcome.snapshot_generation_id = selected.generation_id
            else:
                outcome.snapshot_refresh = "failed"
                outcome.snapshot_error = (
                    selected.error.message
                    if selected is not None and selected.error is not None
                    else f"no fresh export for selected branch {outcome.branch}"
                )
        self.events.emit(
            "push_snapshot",
            repo=self.key,
            new_sha=outcome.new_sha,
            snapshot_refresh=outcome.snapshot_refresh,
            snapshot_error=outcome.snapshot_error,
        )
        return outcome.summarise()

    def _rebase_of_pushed_branch(self, refreshed: RefreshOutcome, branch: str) -> RebaseInfo | None:
        """Pick out, from a just-completed multi-branch refresh, the rebase
        status of whichever branch was actually pushed to (default or
        additional) — never always the default pair's."""
        if branch == self.config.working_branch:
            return refreshed.rebase
        extra = refreshed.additional_branches.get(branch)
        return extra.rebase if extra is not None else None

    # --------------------------------------------------------------- pipeline

    def validate_patch(self, artifact: PushArtifact) -> PushOutcome:
        return self._execute(artifact, push=False)

    def push(self, artifact: PushArtifact) -> PushOutcome:
        return self._execute(artifact, push=True)

    def _authorise(self, req: PushRequest) -> str:
        accepted = {name.casefold() for name in self.config.accepted_github_repos}
        if req.repository.casefold() not in accepted:
            raise NotAllowed("repository in request.json does not match this endpoint's repository")
        # An absent/null branch selects the default working branch.
        requested = req.branch if req.branch is not None else self.config.working_branch
        if requested not in self.config.all_working_branches:
            raise NotAllowed(
                f"pushes may only target an allowed working branch {list(self.config.all_working_branches)!r}",
                branch=req.branch,
            )
        return requested  # the configured string from here on

    def _execute(self, artifact: PushArtifact, *, push: bool) -> PushOutcome:
        req = artifact.request
        outcome = PushOutcome(
            operation="push" if push else "validate",
            repository=req.repository,
            branch=req.branch,  # raw request value (may be None); resolved below once authorised
            expected_base_sha=req.expected_base_sha,
            commit_message=req.commit_message,
        )
        started = time.monotonic()
        try:
            branch = self._authorise(req)
            outcome.branch = branch  # the resolved, never-None branch, from here on
            with self.lock:
                self.ensure_clone()
                self._remove_stale_worktrees()
                observed = self.fetch(branch)[branch]
                outcome.observed_sha = observed
                outcome.old_sha = observed
                if observed != req.expected_base_sha:
                    raise RemoteChanged(
                        "remote branch has moved; regenerate the patch against the current head",
                        expected=req.expected_base_sha,
                        observed=observed,
                    )
                with self._worktree(req.expected_base_sha) as wt:
                    wt_git = self.git.at(wt)
                    self._apply(wt_git, artifact.patch)
                    self._check_policy(wt_git, req.expected_base_sha)
                    self._collect_stats(wt_git, req.expected_base_sha, outcome)
                    # Capture the tree now: the commit is exactly the patch,
                    # whatever validation commands do to the worktree/index.
                    tree = wt_git.text(["write-tree"])
                    outcome.validation = self._validate(wt_git, wt, req.expected_base_sha)
                    if not outcome.validation.passed:
                        raise ValidationFailed("validation failed; nothing was committed")
                    if push:
                        new_sha = self._commit(tree, req.expected_base_sha, req.commit_message)
                        self._push(new_sha, branch)
                        outcome.new_sha = new_sha
                        outcome.git_push = "success"
                        self._refresh_tracking_ref(branch)
                outcome.ok = True
        except BridgeError as exc:
            outcome.ok = False
            if push:
                outcome.git_push = "failed"
            outcome.error = _error_info(exc)
        self.events.emit(
            outcome.operation,
            repo=self.key,
            repository=req.repository,
            branch=outcome.branch,
            requested_branch=req.branch,
            expected_sha=req.expected_base_sha,
            observed_sha=outcome.observed_sha,
            new_sha=outcome.new_sha,
            ok=outcome.ok,
            error=outcome.error.code if outcome.error else None,
            changed_paths=[f.path for f in outcome.changed_files],
            insertions=outcome.insertions,
            deletions=outcome.deletions,
            checks=[(c.name, c.exit_code) for c in outcome.validation.checks] if outcome.validation else None,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return outcome.summarise()

    # ----------------------------------------------------- rebase after merge

    def _is_ancestor(self, ancestor: str, commit: str) -> bool:
        # Exit 1: not an ancestor; 128: unknown object. Both mean "no".
        return self.git.run(["merge-base", "--is-ancestor", ancestor, commit], check=False).returncode == 0

    def rebase_status(self, branch: str | None = None) -> RebaseInfo | None:
        """Rebase status of ``branch`` (default: the repository's default
        working branch). Both ``branch`` and the integration branch must
        exist remotely; callers only ever pass a branch known to exist
        (the default, or one just pushed to)."""
        branch = branch or self.config.working_branch
        with self.lock:
            self.ensure_clone()
            heads = self.fetch(self.config.integration_branch, branch)
            return self._rebase_check(heads[self.config.integration_branch], heads[branch], branch)

    def _rebase_check(self, integration: str, working: str, branch: str) -> RebaseInfo | None:
        """Does ``branch`` still contain the latest PR from it that was
        squash-merged into the integration branch?

        None when the repository has no GitHub API client (nothing to check)."""
        if self.github is None:
            if self.config.rebase_after_squash_merge:
                return RebaseInfo(state="failed", error="no GitHub API client configured")
            return None
        cfg = self.config
        try:
            merged = self.github.latest_merged_pull_request(cfg.github_repo, branch, cfg.integration_branch)
        except PullRequestError as exc:
            return RebaseInfo(state="failed", error=exc.message)
        except Exception as exc:  # a status check must never break a push or refresh
            return RebaseInfo(state="failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        if not merged:
            return RebaseInfo(state="not_needed")
        head = str((merged.get("head") or {}).get("sha", ""))
        squash = str(merged.get("merge_commit_sha") or "")
        info = RebaseInfo(state="not_needed", pull_request=merged.get("number"), merged_head=head or None, old_commit=working)
        if not OBJECT_ID_RE.match(head) or not OBJECT_ID_RE.match(squash):
            return info
        if (
            self._is_ancestor(head, working)  # merged work is still in the working branch's history,
            and not self._is_ancestor(head, integration)  # but not in main's (so it was squashed),
            and self._is_ancestor(squash, integration)  # and the squash commit is in main
        ):
            info.state = "needed"
            info.replayed_commits = int(self.git.text(["rev-list", "--count", f"{head}..{working}"]))
        return info

    def _rebase_after_merge(self, integration: str, working: str, info: RebaseInfo, branch: str) -> RebaseInfo:
        """Replay only the commits made after the merged PR head onto the
        integration branch, verify, and update ``branch`` with a
        lease-guarded force push. Nothing changes unless every step succeeds.
        Caller holds self.lock."""
        return self._execute_rebase(integration, working, branch, base=info.merged_head, template=info)

    def _find_squash_base(self, integration: str, working: str, merge_base: str) -> str | None:
        """The most recent commit in ``working``'s own history (since
        ``merge_base``) whose *tree* already exists among the integration
        branch's commits unique since ``merge_base``. That tree equality is
        exactly what a GitHub squash merge (or rebase merge, or any other
        merge whose result matches ``working``'s state at some point)
        produces -- detected purely from the repository's content, with no
        GitHub API call and no assumption about which merge strategy was
        used. None if no such point is found (nothing of this branch's
        history has been incorporated into integration yet)."""
        integration_trees = set(self.git.text(["log", f"{merge_base}..{integration}", "--format=%T"]).splitlines())
        if not integration_trees:
            return None
        # Newest first: the first hit is the most recent (and so the only
        # relevant) already-merged point in working's history.
        for line in self.git.text(["log", f"{merge_base}..{working}", "--format=%H %T"]).splitlines():
            commit, tree = line.split()
            if tree in integration_trees:
                return commit
        return None

    def _rebase_onto_integration(self, integration: str, working: str, branch: str) -> RebaseInfo:
        """rebase_onto_integration: unconditionally rebase ``branch`` onto
        the integration branch's current head when it is ahead -- no GitHub
        lookup required, just "is the integration branch already contained
        in the working branch". Caller holds self.lock.

        If part of ``working``'s own history was already merged into
        ``integration`` (by any means -- squash, rebase, or a content-equal
        regular merge), _find_squash_base locates that point by tree
        equality and only the commits made after it are replayed, exactly
        like rebase_after_squash_merge's GitHub-driven rebase; otherwise the
        whole branch is replayed from the merge-base, same as before. Either
        way, _execute_rebase's merge-tree check still verifies the result,
        so a wrong guess can never land a lossy or reverting rebase -- at
        worst it surfaces as an (honest) conflict.

        Unlike _rebase_after_merge, a conflict or any other failure raises
        RebaseFailed rather than being returned in the RebaseInfo: the whole
        refresh aborts instead of exporting a stale or partial snapshot."""
        if self._is_ancestor(integration, working):
            return RebaseInfo(state="not_needed", old_commit=working)
        merge_base = self.git.text(["merge-base", integration, working])
        squash_base = self._find_squash_base(integration, working, merge_base)
        base = squash_base or merge_base
        result = self._execute_rebase(
            integration,
            working,
            branch,
            base=base,
            template=RebaseInfo(state="not_needed", old_commit=working, merged_head=squash_base),
        )
        if result.state in ("conflict", "failed"):
            detail = result.error or ", ".join(result.conflicts[:5])
            raise RebaseFailed(
                f"rebase of {branch} onto {integration} {result.state}: {detail}",
                branch=branch,
                state=result.state,
                conflicts=result.conflicts,
            )
        return result

    def _execute_rebase(self, integration: str, working: str, branch: str, *, base: str, template: RebaseInfo) -> RebaseInfo:
        """Replay the commits in ``working`` after ``base`` onto
        ``integration``, verify the result, and update ``branch`` with a
        lease-guarded force push. Nothing changes unless every step
        succeeds. Caller holds self.lock."""
        result = template.model_copy()
        # What a merge would produce: the rebased tree must be identical.
        merged = self.git.run(["merge-tree", "--write-tree", "--name-only", integration, working], check=False)
        if merged.returncode != 0:
            # Output: tree OID, conflicted paths, a blank line, then messages.
            lines = merged.text.splitlines()[1:]
            paths = lines[: lines.index("")] if "" in lines else lines
            result.state = "conflict" if merged.returncode == 1 else "failed"
            result.conflicts = sorted(set(paths))
            result.error = None if merged.returncode == 1 else tail(merged.stderr)
            return result
        expected_tree = merged.text.splitlines()[0]
        identity = self.settings.git_identity
        env = {
            "GIT_COMMITTER_NAME": identity.name,
            "GIT_COMMITTER_EMAIL": identity.email,
            "GIT_EDITOR": "true",
            "GIT_SEQUENCE_EDITOR": "true",
        }
        try:
            with self._worktree(working) as wt:
                wt_git = self.git.at(wt)
                rebased = wt_git.run(
                    ["rebase", "--no-autosquash", "--no-update-refs", "--empty=drop", "--onto", integration, base],
                    env=env,
                    check=False,
                )
                if rebased.returncode != 0:
                    conflicts = wt_git.text(["diff", "--name-only", "--diff-filter=U"]).splitlines()
                    wt_git.run(["rebase", "--abort"], check=False)
                    result.state = "conflict" if conflicts else "failed"
                    result.conflicts = conflicts
                    result.error = None if conflicts else tail(rebased.stderr)
                    return result
                new_commit = wt_git.text(["rev-parse", "HEAD"])
            if self.git.text(["rev-parse", f"{new_commit}^{{tree}}"]) != expected_tree:
                result.state = "failed"
                result.error = "rebased tree differs from the merge result; not pushed"
                return result
            self._push(new_commit, branch, lease=working)
            self._refresh_tracking_ref(branch)
        except BridgeError as exc:
            result.state = "failed"
            result.error = exc.message
            return result
        result.state = "rebased"
        result.new_commit = new_commit
        result.replayed_commits = int(self.git.text(["rev-list", "--count", f"{integration}..{new_commit}"]))
        self.events.emit(
            "rebase",
            repo=self.key,
            branch=branch,
            pull_request=result.pull_request,
            old_commit=working,
            new_commit=new_commit,
            onto=integration,
            replayed=result.replayed_commits,
        )
        return result

    def _ensure_pull_request(self, outcome: PushOutcome) -> PullRequestInfo | None:
        """Open a PR from the branch just pushed to (default or additional)
        into the integration branch unless one is open. Failures are
        reported; they never undo or fail the push."""
        cfg = self.config.pull_request
        if cfg is None:
            return None
        assert outcome.branch is not None  # set by _execute on every successful push
        head, base = outcome.branch, self.config.integration_branch
        if self.github is None:
            return PullRequestInfo(state="failed", base=base, error="no GitHub API client configured")
        repo = self.config.github_repo
        try:
            existing = self.github.find_open_pull_request(repo, head, base)
            if existing is not None:
                info = PullRequestInfo(state="existing", number=existing.get("number"), url=existing.get("html_url"), base=base)
            else:
                title = normalise_commit_message(outcome.commit_message or "").splitlines()[0][:200] or f"{head} → {base}"
                body = (
                    f"Opened automatically by Git Bridge after pushing `{(outcome.new_sha or '')[:12]}` "
                    f"to `{head}`.\n\nLater pushes to `{head}` are added to this pull request. "
                    "Git Bridge never merges pull requests."
                )
                created = self.github.create_pull_request(repo, head, base, title, body, cfg.draft)
                info = PullRequestInfo(state="created", number=created.get("number"), url=created.get("html_url"), base=base)
        except BridgeError as exc:
            info = PullRequestInfo(state="failed", base=base, error=exc.message)
        self.events.emit(
            "pull_request", repo=self.key, head=head, base=base, state=info.state, number=info.number, error=info.error
        )
        return info

    def _remove_stale_worktrees(self) -> None:
        """Remove worktrees left by a killed process ("<key>.<random>"; keys
        cannot contain "."). Caller holds self.lock,
        so no live worktree of this repository can exist."""
        work_dir = self.settings.work_dir
        if work_dir.is_dir():
            for leftover in work_dir.glob(f"{self.key}.*"):
                if leftover.is_dir():
                    shutil.rmtree(leftover, ignore_errors=True)
                    self.events.emit("stale_worktree_removed", repo=self.key, name=leftover.name)
        self.git.run(["worktree", "prune"], check=False)

    @contextmanager
    def _worktree(self, sha: str) -> Iterator[Path]:
        work_dir = self.settings.work_dir
        work_dir.mkdir(parents=True, exist_ok=True)
        parent = Path(tempfile.mkdtemp(prefix=f"{self.key}.", dir=work_dir))
        path = parent / "wt"
        try:
            self.git.run(["worktree", "add", "--quiet", "--detach", str(path), sha])
            head = self.git.at(path).text(["rev-parse", "HEAD"])
            if head != sha:
                raise GitError("temporary worktree is not at the expected commit")
            yield path
        finally:
            self.git.run(["worktree", "remove", "--force", str(path)], check=False)
            shutil.rmtree(parent, ignore_errors=True)
            self.git.run(["worktree", "prune"], check=False)

    def _apply(self, git: Git, patch: bytes) -> None:
        check = git.run(["apply", "--check", "--index"], input=patch, check=False)
        if check.returncode != 0:
            raise PatchDoesNotApply("git apply --check rejected the patch", stderr=tail(check.stderr))
        applied = git.run(["apply", "--index"], input=patch, check=False)
        if applied.returncode != 0:
            raise PatchDoesNotApply("git apply failed", stderr=tail(applied.stderr))

    def _check_policy(self, git: Git, base: str) -> None:
        raw = git.run(["diff", "--cached", "--raw", "-z", "--no-renames", base]).stdout
        fields = raw.split(b"\0")
        entries: list[tuple[str, str]] = []
        i = 0
        while i < len(fields) - 1:
            meta = fields[i].decode("ascii")
            path_bytes = fields[i + 1]
            i += 2
            try:
                path = path_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise PatchPolicyViolation("patch touches a path that is not valid UTF-8") from None
            new_mode = meta.lstrip(":").split()[1]
            entries.append((new_mode, path))

        if not entries:
            raise PatchPolicyViolation("patch produces no changes")
        for new_mode, path in entries:
            if new_mode not in REGULAR_FILE_MODES:
                kind = {"120000": "symlink", "160000": "submodule"}.get(new_mode, f"mode {new_mode}")
                raise PatchPolicyViolation(f"patch would create a {kind}", path=path)
            if pathglob.match_any(path, self.config.denied_paths):
                raise PatchPolicyViolation("patch touches a denied path", path=path)

    def _collect_stats(self, git: Git, base: str, outcome: PushOutcome) -> None:
        # --numstat reports "-" "-" for binary files; git itself (not our
        # policy) decides binary vs text, based on content, not file name.
        raw = git.run(["diff", "--cached", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", base])
        changed = []
        for record in raw.stdout.split(b"\0"):
            if not record:
                continue
            added, deleted, path = record.decode("utf-8").split("\t", 2)
            binary = added == "-" or deleted == "-"
            changed.append(
                ChangedFile(path=path, insertions=0 if binary else int(added), deletions=0 if binary else int(deleted), binary=binary)
            )
        outcome.changed_files = changed
        outcome.files_changed = len(changed)
        outcome.insertions = sum(c.insertions for c in changed)
        outcome.deletions = sum(c.deletions for c in changed)

    def _validate(self, git: Git, worktree: Path, base: str) -> ValidationReport:
        checks: list[CheckResult] = []
        started = time.monotonic()
        diff_check = git.run(["diff", "--cached", "--check", "--no-ext-diff", base], check=False)
        checks.append(
            CheckResult(
                name="git diff --check",
                passed=diff_check.returncode == 0,
                exit_code=diff_check.returncode,
                duration_ms=int((time.monotonic() - started) * 1000),
                output_tail=tail(diff_check.stdout.decode("utf-8", "replace") + diff_check.stderr, VALIDATION_OUTPUT_TAIL),
            )
        )
        if checks[-1].passed:
            for command in self.config.validation:
                checks.append(self._run_validation_command(command, worktree))
                if not checks[-1].passed:
                    break
        return ValidationReport(passed=all(c.passed for c in checks), checks=checks)

    def _run_validation_command(self, command: ValidationCommand, worktree: Path) -> CheckResult:
        started = time.monotonic()
        # Scrubbed environment: no GitHub token, no Google credentials.
        env = minimal_env({"HOME": str(worktree.parent)})
        try:
            proc = subprocess.run(
                command.command,
                cwd=worktree,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=command.timeout_seconds,
                shell=False,
                check=False,
            )
            exit_code: int | None = proc.returncode
            output = proc.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            exit_code, output = None, f"timed out after {command.timeout_seconds}s"
        except OSError as exc:
            exit_code, output = None, f"could not start command: {exc.strerror}"
        return CheckResult(
            name=command.display_name,
            passed=exit_code == 0,
            exit_code=exit_code,
            duration_ms=int((time.monotonic() - started) * 1000),
            output_tail=tail(output, VALIDATION_OUTPUT_TAIL),
        )

    def _commit(self, tree: str, parent: str, message: str) -> str:
        identity = self.settings.git_identity
        env = {
            "GIT_AUTHOR_NAME": identity.name,
            "GIT_AUTHOR_EMAIL": identity.email,
            "GIT_COMMITTER_NAME": identity.name,
            "GIT_COMMITTER_EMAIL": identity.email,
        }
        body = normalise_commit_message(message).encode("utf-8")
        return self.git.text(["commit-tree", tree, "-p", parent, "-F", "-"], input=body, env=env)

    def _push(self, sha: str, branch: str, *, lease: str | None = None) -> None:
        # Normal pushes: plain refspec, no '+', no --force. A non-fast-forward
        # is rejected by Git and reported, never retried.
        # Only the post-merge rebase passes ``lease``: a working branch
        # (default or additional) is replaced only if it still points at
        # exactly that commit. The integration branch may never be rewritten.
        target = f"refs/heads/{branch}"
        if lease is not None and branch not in self.config.all_working_branches:
            raise NotAllowed("only a working branch may be rewritten")
        options = [f"--force-with-lease={target}:{lease}"] if lease is not None else []
        result = self.git.run(
            ["push", "--porcelain", *options, self.config.remote, f"{sha}:{target}"],
            env=self._network_env(),
            check=False,
        )
        status_line = None
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[1].endswith(":" + target):
                status_line = parts
                break
        allowed_flags = (" ", "*", "+") if lease is not None else (" ", "*")
        if result.returncode == 0 and status_line and status_line[0] in allowed_flags:
            return
        if status_line and status_line[0] == "!":
            summary = status_line[2]
            if any(reason in summary for reason in _PUSH_RACE_REASONS):
                raise PushRace("remote branch changed before push; nothing was overwritten", summary=summary)
            raise PushRejected("remote rejected the push", summary=summary, stderr=tail(result.stderr))
        raise GitError("git push failed", returncode=result.returncode, stderr=tail(result.stderr))

    def _refresh_tracking_ref(self, branch: str) -> None:
        try:
            self.fetch(branch)
        except BridgeError as exc:
            self.events.emit("post_push_fetch_failed", repo=self.key, branch=branch, error=exc.code)


class Bridge:
    """Registry of configured repositories. Unknown keys are rejected."""

    def __init__(
        self,
        settings: Settings,
        *,
        events: EventLog | None = None,
        store_factory: StoreFactory | None = None,
        github: GitHubApi | None = None,
    ) -> None:
        self.settings = settings
        self.events = events or EventLog(settings.audit_log)
        self._repositories = {}
        for key, cfg in settings.repositories.items():
            repo = Repository(key, cfg, settings, events=self.events, store_factory=store_factory)
            # Pull requests only for real GitHub remotes, with the bridge's own token.
            if github is not None:
                repo.github = github
            elif (
                (cfg.pull_request is not None or cfg.rebase_after_squash_merge)
                and cfg.remote_url is None
                and settings.github_token_file is not None
            ):
                repo.github = GitHubClient(repo.github_token)
            self._repositories[key] = repo

    @property
    def keys(self) -> list[str]:
        return list(self._repositories)

    def repository(self, key: str) -> Repository:
        try:
            return self._repositories[key]
        except KeyError:
            raise UnknownRepository("unknown repository") from None


def default_store_factory(settings: Settings) -> StoreFactory | None:
    """Store factory for the configured snapshot transport."""
    transport = settings.snapshot.transport
    if transport == "none":
        return None
    if transport == "local":
        from .store import LocalDirectorySnapshotStore

        root = settings.snapshot.local_root

        def local(repo: Repository, branch: str | None = None) -> SnapshotStore:
            return LocalDirectorySnapshotStore(root.joinpath(*repo.config.export.drive_root.split("/")), branch=branch)

        return local

    from .drive import GoogleDriveSnapshotStore, build_drive_api

    token_file = settings.google.token_file

    def google(repo: Repository, branch: str | None = None) -> SnapshotStore:
        return GoogleDriveSnapshotStore(
            build_drive_api(token_file), repo_key=repo.key, drive_root=repo.config.export.drive_root, branch=branch
        )

    return google
