"""Managed git worktree workspace under repos/."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import clone_ops
from .auth_ops import _has_token, configure_auth

# Relocated to auth_ops (see #316). Bound here so the deprecated workspace
# CLI path keeps working until the group is removed.
workspace_configure_auth = configure_auth


def _run(
    args: list[str], cwd: Path | None = None, bare: bool = False
) -> subprocess.CompletedProcess[str]:
    git_args = args
    if bare and args and args[0] == "git":
        git_args = ["git", "-c", "safe.bareRepository=all"] + args[1:]
    return subprocess.run(
        git_args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _err(stderr: str, returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=stderr
    )


def _slug(name: str) -> str:
    """Convert a repo name or branch name to a filesystem-safe slug."""
    return re.sub(r"[^a-zA-Z0-9._-]", "-", name).strip("-")


def _workspace_root(base: Path | None = None) -> Path:
    """Return the repos/ directory relative to a base or the caller's cwd."""
    return (base or Path.cwd()) / "repos"


def _repo_dir(workspace: Path, repo: str) -> Path:
    """repos/{owner}/{name} -- owner-scoped so alice/api and bob/api don't collide."""
    owner, name = repo.split("/", 1)
    return workspace / _slug(owner) / _slug(name)


def _bare_path(workspace: Path, repo: str) -> Path:
    return _repo_dir(workspace, repo) / ".bare"


def _worktree_path(workspace: Path, repo: str, branch: str) -> Path:
    return _repo_dir(workspace, repo) / _slug(branch)


_CONFIG_KEYWORDS = ("env", "config", "secret", "credential", "token", "key", "auth")


def _is_config_filename(name: str) -> bool:
    """Return True if a filename looks like a config/secrets file.

    Covers dotfiles (.env, .env.local, .npmrc) and files whose name contains
    a config-oriented keyword (config.yml, secrets.json, prod.env, etc.).
    """
    lower = name.lower()
    if lower.startswith("."):
        return True
    return any(kw in lower for kw in _CONFIG_KEYWORDS)


# A byte order mark (UTF-8 or UTF-16, read as latin-1) can come before the first line.
_TOKEN_LINE = re.compile(
    r"(?:\xef\xbb\xbf|\xff\xfe|\xfe\xff)?\s*(?:export\s+)?(?:GH|GITHUB)_TOKEN(?:_\w+)?\s*=\s*[^\s#]",
    re.IGNORECASE,
)


def _is_env_filename(name: str) -> bool:
    lower = name.lower()
    return lower == ".env" or lower.startswith(".env.") or lower.endswith(".env")


def _copy_without_tokens(source: Path, dest: Path) -> str:
    """Copy one file, never a GitHub token in it (#366).

    An env file is copied without its token lines. Any other file with a token
    in it isn't copied at all, and neither is a UTF-16 env file with one. Returns
    "copied", "trimmed" or "skipped".

    A token without a known prefix is only found in an env file, as the value of
    GH_TOKEN or GITHUB_TOKEN, with or without an owner behind it.
    """
    # latin-1 maps every byte to one character, so the other lines stay as they are.
    text = source.read_bytes().decode("latin-1")
    lines = text.splitlines(keepends=True)
    is_env = _is_env_filename(source.name)
    if "\0" in text:
        # UTF-16, which Windows PowerShell 5 writes: a zero byte next to each letter.
        plain = text.replace("\0", "")
        if _has_token(plain) or (
            is_env and any(map(_TOKEN_LINE.match, plain.splitlines()))
        ):
            return "skipped"
    if not is_env:
        if _has_token(text):
            return "skipped"
        kept = lines
    else:
        kept = [x for x in lines if not (_TOKEN_LINE.match(x) or _has_token(x))]
    if kept == lines:
        shutil.copy2(str(source), str(dest))
        return "copied"
    dest.write_bytes("".join(kept).encode("latin-1"))
    shutil.copystat(str(source), str(dest))
    return "trimmed"


def _copy_ignored_files(source: Path, dest: Path) -> tuple[list[str], list[str]]:
    """Copy gitignored root-level config files from source into dest.

    A file is copied when it satisfies either condition:
    - It is matched by an exact-name ignore rule (no glob chars), or
    - Its filename looks like a config/secrets file (_is_config_filename).

    This means data globs like *.csv or *.log are skipped, but patterns like
    .env.* or *.env still pull in matching config files. Subdirectories are
    always skipped (reinstall node_modules, don't bulk-copy them).

    GitHub tokens stay behind, see _copy_without_tokens.

    Returns the copied filenames (empty if source has no git or no matches) and
    a note for each file that had a token.
    """
    ls_cp = _run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard"],
        cwd=source,
    )
    if ls_cp.returncode != 0:
        return [], []

    candidates = [
        name.strip()
        for name in ls_cp.stdout.splitlines()
        if name.strip()
        and "/" not in name.strip()
        and "\\" not in name.strip()
        and (source / name.strip()).is_file()
    ]
    if not candidates:
        return [], []

    # Use check-ignore -v to get the matching rule for each candidate
    check_cp = _run(
        ["git", "check-ignore", "-v", "--", *candidates],
        cwd=source,
    )
    # check-ignore exits non-zero when some candidates are not ignored -- use stdout only
    rule_by_file: dict[str, str] = {}
    for line in check_cp.stdout.splitlines():
        # Format: <source>:<linenum>:<pattern>\t<pathname>
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        pattern_token = parts[0].rsplit(":", 1)[-1]
        rule_by_file[parts[1].strip()] = pattern_token

    copied: list[str] = []
    held: list[str] = []
    for name in candidates:
        pattern = rule_by_file.get(name, "")
        is_exact_rule = pattern and not any(c in pattern for c in ("*", "?", "["))
        if is_exact_rule or _is_config_filename(name):
            how = _copy_without_tokens(source / name, dest / name)
            if how == "skipped":
                held.append(f"{name} (not copied)")
                continue
            copied.append(name)
            if how == "trimmed":
                held.append(f"{name} (copied without it)")
    return copied, held


def _setup_bare_auth(bare: Path, token: str) -> None:
    """Let the bare repo and its worktrees sign in through rs, storing no token."""
    cp = configure_auth(token, path=bare, bare=True)
    if cp.stderr.strip():
        print(cp.stderr.strip(), file=sys.stderr)


def workspace_create(
    repo: str,
    branch: str,
    token: str,
    base: str = "main",
    workspace_base: Path | None = None,
    env_source: Path | None = None,
    _clone_url_override: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Clone repo as a bare clone (once) then add a worktree for branch.

    env_source: if provided, copy all gitignored root-level files from that
    directory into the new worktree (covers .env, .env.local, secrets.json, etc.),
    without any GitHub token in them.
    Missing or non-git source directories are skipped with a warning, not an error.
    """
    workspace = _workspace_root(workspace_base)
    bare = _bare_path(workspace, repo)
    worktree = _worktree_path(workspace, repo, branch)

    if worktree.exists():
        return _err(f"Worktree already exists at {worktree}")

    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        # The token goes to git through the environment: a URL with a token in it
        # would sit in .bare/config until it was rewritten (#366).
        if _clone_url_override:
            cp = _run(["git", "clone", "--bare", _clone_url_override, str(bare)])
        else:
            cp = clone_ops._git(
                ["clone", "--bare", "--", clone_ops.clone_url(repo), str(bare)],
                token=token,
            )
        if cp.returncode != 0:
            return _err(f"git clone failed: {clone_ops._scrub(cp.stderr, token)}")
        # Let later fetch and push sign in through the rs helper, without prompts.
        if not _clone_url_override:
            _setup_bare_auth(bare, token)
        _run(["git", "symbolic-ref", "HEAD", f"refs/heads/{base}"], cwd=bare, bare=True)
    else:
        if not _clone_url_override:
            _setup_bare_auth(bare, token)
        # Fetch to remote-tracking refs so we never touch branches checked out
        # in existing worktrees (git refuses to update those via local ref mapping).
        cp = _run(
            [
                "git",
                "fetch",
                "origin",
                "--prune",
                "+refs/heads/*:refs/remotes/origin/*",
            ],
            cwd=bare,
            bare=True,
        )
        if cp.returncode != 0:
            return _err(f"git fetch failed: {cp.stderr.strip()}")
        # Sync the base branch local ref so worktree add can use it by name.
        _run(
            ["git", "fetch", "origin", f"+refs/heads/{base}:refs/heads/{base}"],
            cwd=bare,
            bare=True,
        )
        # Also sync the requested branch's local ref, if it exists on origin, so an
        # existing remote branch is checked out at its current commit rather than
        # falling through to a stale local ref or a fresh branch off base below.
        _run(
            ["git", "fetch", "origin", f"+refs/heads/{branch}:refs/heads/{branch}"],
            cwd=bare,
            bare=True,
        )

    cp = _run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=bare,
        bare=True,
    )
    if cp.returncode == 0:
        cp = _run(
            ["git", "worktree", "add", str(worktree), branch], cwd=bare, bare=True
        )
    else:
        cp = _run(
            ["git", "worktree", "add", "-b", branch, str(worktree), base],
            cwd=bare,
            bare=True,
        )

    if cp.returncode != 0:
        return _err(f"git worktree add failed: {cp.stderr.strip()}")

    notes: list[str] = [f"Created worktree at {worktree}"]

    if env_source is not None:
        if not env_source.is_dir():
            notes.append(f"Warning: --env-source {env_source} not found, skipping.")
        else:
            copied, held = _copy_ignored_files(env_source, worktree)
            if copied:
                notes.append(f"Copied ignored files: {', '.join(copied)}")
            else:
                notes.append("No gitignored root files were copied from env-source.")
            if held:
                notes.append(
                    f"GitHub token left behind: {', '.join(held)}. Set GH_TOKEN or "
                    "GITHUB_TOKEN_<OWNER> in the environment instead."
                )

    return _ok("\n".join(notes))


def workspace_list(
    repo: str | None = None,
    workspace_base: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """List active worktrees under repos/."""
    workspace = _workspace_root(workspace_base)
    if not workspace.exists():
        return _ok("No worktrees found.")

    lines: list[str] = []

    if repo:
        candidates = [_repo_dir(workspace, repo)]
    else:
        # Walk two levels: repos/{owner}/{name}
        candidates = [
            name_dir
            for owner_dir in sorted(workspace.iterdir())
            if owner_dir.is_dir()
            for name_dir in sorted(owner_dir.iterdir())
            if name_dir.is_dir()
        ]

    for repo_dir in candidates:
        bare = repo_dir / ".bare"
        if not bare.exists():
            continue
        cp = _run(["git", "worktree", "list", "--porcelain"], cwd=bare, bare=True)
        if cp.returncode != 0:
            continue
        label = f"{repo_dir.parent.name}/{repo_dir.name}"
        for block in cp.stdout.strip().split("\n\n"):
            info: dict[str, str] = {}
            for line in block.strip().splitlines():
                parts = line.split(" ", 1)
                info[parts[0]] = parts[1] if len(parts) > 1 else ""
            wt_path = info.get("worktree", "")
            branch_ref = info.get("branch", "")
            branch = (
                branch_ref.replace("refs/heads/", "") if branch_ref else "(detached)"
            )
            if wt_path and not wt_path.endswith(".bare"):
                lines.append(f"{label}  {branch}  {wt_path}")

    return _ok("\n".join(lines) if lines else "No worktrees found.")


def workspace_delete(
    repo: str,
    branch: str,
    workspace_base: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Remove a worktree for a branch."""
    workspace = _workspace_root(workspace_base)
    bare = _bare_path(workspace, repo)
    worktree = _worktree_path(workspace, repo, branch)

    if not worktree.exists():
        return _err(f"Worktree not found at {worktree}")

    if not bare.exists():
        return _err(f"Bare repo not found at {bare}")

    cp = _run(
        ["git", "worktree", "remove", "--force", str(worktree)], cwd=bare, bare=True
    )
    if cp.returncode != 0:
        return _err(f"git worktree remove failed: {cp.stderr.strip()}")

    _run(["git", "worktree", "prune"], cwd=bare, bare=True)
    return _ok(f"Deleted worktree at {worktree}")


def workspace_prune(
    repo: str,
    workspace_base: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Remove local worktrees for branches that no longer exist on origin."""
    workspace = _workspace_root(workspace_base)
    bare = _bare_path(workspace, repo)

    if not bare.exists():
        return _err(f"Bare repo not found at {bare}")

    remote_cp = _run(["git", "ls-remote", "--heads", "origin"], cwd=bare, bare=True)
    if remote_cp.returncode != 0:
        return _err(f"git ls-remote failed: {remote_cp.stderr.strip()}")

    remote_branches = {
        line.split("refs/heads/", 1)[1].strip()
        for line in remote_cp.stdout.splitlines()
        if "\trefs/heads/" in line
    }

    removed: list[str] = []
    repo_dir = bare.parent
    for entry in sorted(repo_dir.iterdir()):
        if entry.name == ".bare" or not entry.is_dir():
            continue
        branch_slug = entry.name
        matched = any(_slug(b) == branch_slug for b in remote_branches)
        if not matched:
            cp = _run(
                ["git", "worktree", "remove", "--force", str(entry)],
                cwd=bare,
                bare=True,
            )
            if cp.returncode == 0:
                removed.append(str(entry))

    _run(["git", "worktree", "prune"], cwd=bare, bare=True)

    if removed:
        return _ok("Pruned:\n" + "\n".join(removed))
    return _ok("Nothing to prune.")
