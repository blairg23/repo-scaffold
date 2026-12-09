"""Push one branch to GitHub, never the default branch.

Agents had no repo-scaffold command for getting commits to GitHub, so they ran
raw `git push`, where nothing enforces the branch-and-PR rule (#367). This is
that command. It pushes exactly one local branch to the same name on `origin`:

- the default branch is refused. It is read live from the remote, and `main`
  and `master` are always treated as default, so stale local state cannot open
  a hole;
- there is no force push, and tags and submodules are never pushed along;
- the target is resolved by git itself and printed before anything is sent.

Auth is the same in-memory approach as `clone_ops`: nothing is written to disk
and nothing can prompt. With a token, GitHub SSH remotes are rewritten to HTTPS
for these calls only, so a host without an SSH key can still push. Without one,
the remote is used as configured (for example over SSH).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .clone_ops import GITHUB_HOST, _err, _ok, _scrub, git_env
from .registry_ops import load_registry

REFUSED = 2
_ALWAYS_DEFAULT = frozenset({"main", "master"})
_SSH_PREFIXES = (f"git@{GITHUB_HOST}:", f"ssh://git@{GITHUB_HOST}/")
_GITHUB_URL = re.compile(
    rf"(?:https://{re.escape(GITHUB_HOST)}/|git@{re.escape(GITHUB_HOST)}:"
    rf"|ssh://git@{re.escape(GITHUB_HOST)}/)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?"
)
# Inherited variables that make git use another repo than the one at --path.
# Git sets some of them for hooks, so a push started from a hook has them too.
_REPO_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)


@dataclass(frozen=True)
class RemoteState:
    default_branch: str | None
    heads: dict[str, str]


def parse_github_repo(url: str) -> str | None:
    """OWNER/REPO for a clean github.com URL, or None.

    A URL with embedded credentials does not match, so it is refused.
    """
    match = _GITHUB_URL.fullmatch(url.strip())
    return match.group(1) if match else None


def push_env(token: str | None) -> dict[str, str]:
    """`git_env` without inherited repo variables, plus the SSH-to-HTTPS rewrite.

    The rewrite of GitHub remotes only applies with a token.
    """
    env = git_env(token)
    for name in _REPO_ENV:
        env.pop(name, None)
    if token:
        start = int(env["GIT_CONFIG_COUNT"])
        for offset, prefix in enumerate(_SSH_PREFIXES):
            env[f"GIT_CONFIG_KEY_{start + offset}"] = (
                f"url.https://{GITHUB_HOST}/.insteadOf"
            )
            env[f"GIT_CONFIG_VALUE_{start + offset}"] = prefix
        env["GIT_CONFIG_COUNT"] = str(start + len(_SSH_PREFIXES))
    return env


def _run(
    args: list[str], cwd: Path, token: str | None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=push_env(token),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


def parse_ls_remote(output: str) -> RemoteState:
    """Parse `git ls-remote --symref <url> HEAD refs/heads/*`."""
    default: str | None = None
    heads: dict[str, str] = {}
    for line in output.splitlines():
        value, _, ref = line.partition("\t")
        if ref == "HEAD" and value.startswith("ref: refs/heads/"):
            default = value.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = value
    return RemoteState(default, heads)


def _default_push_allowed(repo: str) -> bool:
    for name, entry in load_registry(migrate=False).items():
        if name.lower() == repo.lower():
            return entry.allow_default_push
    return False


def _describe_commits(
    worktree: Path, branch: str, state: RemoteState, token: str | None
) -> str:
    """What a push would send, from local objects only (nothing is fetched)."""
    ref = f"refs/heads/{branch}"
    on_remote = state.heads.get(branch)
    if on_remote:
        base, label = on_remote, f"origin/{branch}"
    else:
        base = state.heads.get(state.default_branch or "", "")
        label = f"{state.default_branch} (new branch)"
    if not base:
        log_range = [ref]
        summary = "new branch on an empty remote"
    elif _run(["cat-file", "-e", f"{base}^{{commit}}"], worktree, token).returncode:
        if on_remote:
            return (
                f"commits: unknown, {label} is at {base[:7]} which is not in this "
                "checkout; pull first"
            )
        # The default branch moved since the last fetch. Compare with what this
        # checkout last saw on origin, which can only list too many commits.
        log_range = [ref, "--not", "--remotes=origin"]
        count = _run(["rev-list", "--count", *log_range], worktree, token)
        summary = (
            f"up to {count.stdout.strip()} new; {state.default_branch} has moved to "
            f"{base[:7]} since the last fetch"
        )
    else:
        counts = _run(
            ["rev-list", "--left-right", "--count", f"{base}...{ref}"], worktree, token
        )
        behind, ahead = counts.stdout.split()
        log_range = [f"{base}..{ref}"]
        summary = f"{ahead} ahead, {behind} behind {label}"
    log = _run(["log", "--format=  %h %s", *log_range, "--"], worktree, token)
    return f"commits: {summary}\n{log.stdout.rstrip()}".rstrip()


def push_branch(
    path: Path,
    token: str | None,
    *,
    branch: str | None = None,
    set_upstream: bool = False,
    allow_default: bool = False,
    dry_run: bool = False,
    out: Callable[[str], None] = print,
) -> subprocess.CompletedProcess[str]:
    """Push `branch` (default: the current one) to the same name on origin.

    Return code 2 means the push was refused by policy or bad input, 1 means
    git failed. `out` receives the resolved target before anything is sent.
    """
    worktree = path.resolve()
    # subprocess raises before git runs if cwd is missing or a file.
    if not worktree.is_dir():
        return _err(f"Not a git working tree: {worktree}", REFUSED)
    top = _run(["rev-parse", "--show-toplevel"], worktree, None)
    if top.returncode != 0 or not top.stdout.strip():
        return _err(f"Not a git working tree: {worktree}", REFUSED)
    # A plain folder inside another checkout would silently push that checkout.
    if Path(top.stdout.strip()).resolve() != worktree:
        return _err(
            f"{worktree} is inside the checkout {top.stdout.strip()}. Pass the "
            "checkout's top folder as --path.",
            REFUSED,
        )

    if branch is None:
        head = _run(["symbolic-ref", "--quiet", "--short", "HEAD"], worktree, None)
        branch = head.stdout.strip()
        if head.returncode != 0 or not branch:
            return _err("HEAD is detached; pass --branch NAME.", REFUSED)
    ref = f"refs/heads/{branch}"
    sha = _run(
        ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], worktree, None
    )
    if sha.returncode != 0:
        return _err(f"No local branch named {branch!r}.", REFUSED)

    # Ask git for the final push URL, after any pushurl or insteadOf rewriting.
    urls = _run(["remote", "get-url", "--push", "--all", "origin"], worktree, token)
    targets = urls.stdout.splitlines()
    if urls.returncode != 0 or len(targets) != 1:
        return _err("origin must exist and have exactly one push URL.", REFUSED)
    url = targets[0]
    repo = parse_github_repo(url)
    if repo is None:
        # The URL may hold a credential, so do not echo it.
        return _err(
            f"origin's push URL is not a plain {GITHUB_HOST} URL "
            "(embedded credentials are refused too).",
            REFUSED,
        )
    out(
        f"target repo={repo} branch={branch} HEAD={sha.stdout.strip()[:7]} "
        f"remote={url} cwd={worktree}"
    )

    if branch in _ALWAYS_DEFAULT and not allow_default:
        return _refuse_default(branch, repo)
    # Query the push URL itself: origin's fetch URL could be a different repo.
    listing = _run(
        ["ls-remote", "--symref", url, "HEAD", "refs/heads/*"], worktree, token
    )
    if listing.returncode != 0:
        return _err(f"could not read {repo}: {_scrub(listing.stderr, token)}")
    state = parse_ls_remote(listing.stdout)
    if state.heads and state.default_branch is None:
        return _err(f"could not determine the default branch of {repo}.")
    if branch in _ALWAYS_DEFAULT or branch == state.default_branch:
        if not allow_default:
            return _refuse_default(branch, repo)
        if not _default_push_allowed(repo):
            return _err(
                f"--allow-default also needs allow_default_push set to true for "
                f"{repo} in the local registry.",
                REFUSED,
            )

    if dry_run:
        out(_describe_commits(worktree, branch, state, token))
        return _ok("Dry run: nothing was pushed.")

    args = ["push", "--no-force", "--no-follow-tags", "--recurse-submodules=no"]
    if set_upstream:
        args.append("--set-upstream")
    cp = _run([*args, "origin", f"{ref}:{ref}"], worktree, token)
    if cp.returncode != 0:
        return _err(f"git push failed: {_scrub(cp.stderr, token)}")
    # Git reports warnings on stderr even on success, such as an ignored hook.
    done = _ok(f"Pushed {branch} to {repo}")
    done.stderr = _scrub(cp.stderr, token)
    return done


def _refuse_default(branch: str, repo: str) -> subprocess.CompletedProcess[str]:
    return _err(
        f"refusing to push {branch!r}, the default branch of {repo}. Create a "
        "branch with `repo-scaffold branch create`, push that, then open a PR "
        "with `repo-scaffold pr create`.",
        REFUSED,
    )
