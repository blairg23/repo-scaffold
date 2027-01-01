from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import repo_scaffold.backlog_ops as backlog_ops
import repo_scaffold.create_ops as create_ops
from repo_scaffold.project_access import ProjectAccessResult


@pytest.fixture(autouse=True)
def _stub_project_access_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests offline: the Projects v2 preflight (#388) makes real
    HTTP calls. Tests that exercise it override this with their own patch or
    call ``project_access.check_project_access`` with an injected ``http``."""

    def _ok(token: str, owner: str, **_: object) -> ProjectAccessResult:
        return ProjectAccessResult(
            ok=True,
            login="octocat",
            token_kind="classic",
            owner=owner,
            owner_type="Organization",
            message=f"organization '{owner}' as 'octocat' (classic): stubbed",
            write_verified=True,
        )

    monkeypatch.setattr(backlog_ops, "check_project_access", _ok)


@pytest.fixture(autouse=True)
def _stub_codeql_default_setup_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests offline: planning CodeQL default setup (#406) reads the
    live default-setup state and workflows. Return the standard payload (a
    scaffolded repo always has workflows, so actions is included) with
    no API calls; tests/test_codeql_default_setup.py restores the real one."""

    def _standard(
        *, languages: list[str] | None = None, **_: object
    ) -> create_ops.CodeScanningDefaultSetupPlan:
        return create_ops.CodeScanningDefaultSetupPlan(
            payload=create_ops._standard_default_setup_payload(
                create_ops._detected_codeql_languages(languages, has_workflows=True)
            )
        )

    monkeypatch.setattr(create_ops, "_plan_code_scanning_default_setup", _standard)


# ---------------------------------------------------------------------------
# Hermetic sandbox (#430). A dev box once had TMPDIR inside another git checkout:
# tmp_path landed inside that repo, and the configure_auth "not a repo" tests
# rewrote ITS credential.helper and .git/.git-credentials. So, before any test:
# tmp, HOME and git's global/system config all point into a sandbox that is not
# inside any git repo, git can't search above it, and pytest refuses to start
# if that can't be guaranteed.
# ---------------------------------------------------------------------------


_WATCHED_REPOS = pytest.StashKey[list[Path]]()
_CLEANUP_DIR = pytest.StashKey[Path]()
# Env var names present right after pytest_configure's scrub (tests may set
# GH_TOKEN etc. later, so the sandbox test checks this snapshot).
ENV_AFTER_SCRUB: frozenset[str] = frozenset()


def stray_credential_files(repos: list[Path]) -> list[Path]:
    """Every `.git-credentials*` file in these repos' .git dirs (or worktree roots)."""
    found: list[Path] = []
    for repo in repos:
        git = repo / ".git"
        for where in (git, repo):
            if where.is_dir():
                found.extend(sorted(where.glob(".git-credentials*")))
    return found


def enclosing_git_repo(path: Path) -> Path | None:
    """The first directory at or above `path` that holds a `.git`, else None."""
    p = path.resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def _safe_temp_root() -> Path | None:
    candidates = [os.environ.get("TMPDIR"), tempfile.gettempdir(), "/tmp"]
    for c in candidates:
        if c and Path(c).is_dir() and enclosing_git_repo(Path(c)) is None:
            return Path(c).resolve()
    return None


# Git env vars that point git at a specific repo (GIT_DIR, GIT_WORK_TREE,
# GIT_COMMON_DIR, ...). An inherited one makes `git rev-parse` inside a test
# resolve to the caller's repo instead of the sandbox (#430, Rook). Used if
# `git rev-parse --local-env-vars` can't run.
_GIT_LOCAL_ENV_FALLBACK = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


def git_local_env_vars() -> list[str]:
    """Names git treats as repo-local (`git rev-parse --local-env-vars`)."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        out = []
    return sorted(set(out) | set(_GIT_LOCAL_ENV_FALLBACK))


def scrubbed_env_names(env: dict[str, str] | os._Environ[str]) -> list[str]:
    """Every env var the sandbox removes: repo-pointing git vars and GitHub tokens."""
    git_vars = set(git_local_env_vars())
    return sorted(
        k
        for k in env
        if k in git_vars
        or k.startswith("GIT_CONFIG_KEY_")
        or k.startswith("GIT_CONFIG_VALUE_")
        or k in ("GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        or k.startswith("GITHUB_TOKEN")
    )


def real_git_dir(path: Path) -> Path | None:
    """The common git dir for `path` (`git rev-parse --git-common-dir`), else None."""
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out).resolve() if out else None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Repos the suite must never leave credentials in (checked again at the end):
    # the repo under test, and any repo around the caller's cwd/TMPDIR/HOME.
    watched = {config.rootpath}
    for raw in (os.getcwd(), os.environ.get("TMPDIR"), os.environ.get("HOME")):
        repo_of = enclosing_git_repo(Path(raw)) if raw else None
        if repo_of is not None:
            watched.add(repo_of)
    repos = {r for r in (enclosing_git_repo(w) for w in watched) if r is not None}
    # An inherited GIT_DIR / GIT_COMMON_DIR is watched as-is (it is the git
    # dir itself), then removed with the other repo-pointing vars below.
    for name in ("GIT_DIR", "GIT_COMMON_DIR"):
        raw = os.environ.get(name)
        if raw and Path(raw).is_dir():
            repos.add(Path(raw).resolve())
    for name in scrubbed_env_names(os.environ):
        del os.environ[name]
    # In a linked worktree `.git` is a file; credentials land in the real
    # (common) git dir, so watch that too (#430, Rook).
    repos |= {d for d in (real_git_dir(r) for r in list(repos)) if d is not None}
    config.stash[_WATCHED_REPOS] = sorted(repos)
    global ENV_AFTER_SCRUB
    ENV_AFTER_SCRUB = frozenset(os.environ)
    given = config.option.basetemp
    if given:
        repo = enclosing_git_repo(
            Path(given).parent if not Path(given).exists() else Path(given)
        )
        if repo is not None:
            pytest.exit(
                f"refusing to run: --basetemp {given} is inside git repo {repo} (#430)",
                returncode=4,
            )
        root = Path(given).resolve().parent
        cleanup = None
    else:
        safe = _safe_temp_root()
        if safe is None:
            pytest.exit(
                "refusing to run: no temp dir outside a git repo (set TMPDIR) (#430)",
                returncode=4,
            )
        root = Path(tempfile.mkdtemp(prefix="rs-pytest-", dir=safe))
        config.option.basetemp = str(root / "basetemp")
        cleanup = root
    sandbox = Path(tempfile.mkdtemp(prefix="sandbox-", dir=root))
    # Setting basetemp skips pytest's own numbered-dir retention, so remove
    # what this hook made at the end: the whole auto root, or just the
    # sandbox next to a caller's --basetemp. RS_KEEP_TEST_TMP=1 keeps it.
    config.stash[_CLEANUP_DIR] = cleanup if cleanup is not None else sandbox
    home = sandbox / "home"
    home.mkdir()
    gitconfig = home / ".gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = repo-scaffold tests\n\temail = tests@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    os.environ.update(
        {
            "TMPDIR": str(root),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(root),
        }
    )
    tempfile.tempdir = str(root)
    for checked in (root, gitconfig):
        repo = enclosing_git_repo(checked)
        if repo is not None:
            pytest.exit(
                f"refusing to run: {checked} is inside git repo {repo} (#430)",
                returncode=4,
            )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run if any watched repo holds a `.git-credentials*` file (#430, Rook)."""
    stray = stray_credential_files(session.config.stash.get(_WATCHED_REPOS, []))
    if stray:
        names = ", ".join(str(p) for p in stray)
        print(
            f"\nERROR: credential file(s) inside a real repo after the tests: {names} "
            "(#430). Move them out of the repo and rotate the token.",
            file=sys.stderr,
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove the sandbox this conftest created, unless RS_KEEP_TEST_TMP=1."""
    target = config.stash.get(_CLEANUP_DIR, None)
    if target is None or os.environ.get("RS_KEEP_TEST_TMP") == "1":
        return
    shutil.rmtree(target, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_merge_hold_from_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The host may have a live $AGENTS_ROOT/shared/MERGE-HOLD (or the default
    agents path may hold one); unit tests must not see it. Point AGENTS_ROOT at
    an empty temp dir. tests/test_merge_hold.py sets its own."""
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path_factory.mktemp("agents-root")))
    monkeypatch.delenv("RS_MERGE_HOLD_FILE", raising=False)


@pytest.fixture(autouse=True)
def _no_checks_read_token_from_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host may export GITHUB_TOKEN_CHECKS_READ (#440); tests set their own."""
    monkeypatch.delenv("GITHUB_TOKEN_CHECKS_READ", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN_CHECKS_READ_BLAIRG23", raising=False)


@pytest.fixture(autouse=True)
def _green_merge_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rs pr merge` also checks CI and check-sop at the approved head (#434).
    Default both to green so merge tests about other gates stay offline;
    tests/test_merge_gate.py overrides them."""
    import json
    import subprocess

    import repo_scaffold.cli as cli

    def _ci(repo: str, sha: str, token: str) -> subprocess.CompletedProcess[str]:
        runs = [{"name": "ci", "status": "completed", "conclusion": "success"}]
        return subprocess.CompletedProcess([], 0, json.dumps(runs), "")

    def _sop(
        owner: str, repo: str, number: int, token: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "[]", "")

    monkeypatch.setattr(cli, "commit_checks", _ci)
    monkeypatch.setattr(cli, "pr_check_sop", _sop)


@pytest.fixture(autouse=True)
def _clean_rook_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rs pr merge` also runs the agents rook-check-audit gate (#446). Default it to
    clean so merge tests about other gates stay offline; tests/test_rook_audit_gate.py
    tests the real thing."""
    from repo_scaffold.rook_audit_gate import AuditGate

    monkeypatch.setattr(
        "repo_scaffold.cli.run_audit_gate",
        lambda repo, pr_number: AuditGate(True, "stub clean"),
    )
