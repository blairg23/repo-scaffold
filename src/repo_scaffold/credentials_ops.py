"""Detect credentials that have been persisted into local git configuration.

A token embedded in `remote.origin.url` never reaches GitHub -- `.git/config` is
not tracked -- but it sits in plaintext on disk, survives in any synced or backed
up copy of the checkout, and is printed verbatim by `git remote -v`, which makes
it easy to paste into an issue or a screenshot without noticing.

This has already happened twice in this project (see b8a9f12, which stripped the
`x-token:` form out of bare clone configs). The incentive is structural: an agent
blocked by a credential prompt can clear it with one `git remote set-url`, the
task proceeds, and the residue lands in a file nobody reads again. So the check
is automated rather than left to whoever is mid-task to remember.

Output names files and settings, never their secret values.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

from .auth_ops import (
    _GIT_LOCAL_ENV,
    _REMOTE_URL_KEY,
    _TOKEN_RE,
    _credential_files,
    _git,
    _has_token,
    _linked_git_dirs,
    _safe_key,
    _submodule_git_dirs,
)

_MASK = "<REDACTED>"

# Everything up to the last @ before the path is the sign-in part. The last one,
# because a password may itself hold an @, and half of it must not be printed.
_URL = re.compile(
    r"^(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<userinfo>[^/?#]*)@(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_WEB = ("http://", "https://")
# GitHub tokens from before April 2021 have no prefix: 40 hex digits.
_OLD_TOKEN = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)
_MAX_GITHUB_USERNAME = 39
_EXTRAHEADER_KEY = re.compile(r"^http\.(.*\.)?extraheader$", re.DOTALL)
_AUTHORIZATION = re.compile(r"authorization\s*:", re.IGNORECASE)


@dataclass
class CredentialFinding:
    """One offending entry. `key` and `detail` are always safe to print."""

    config_path: Path
    key: str
    detail: str
    # The key as git knows it. It can hold a secret itself, so it stays out of repr.
    raw_key: str = field(default="", repr=False)
    # Why --fix leaves this one alone; empty when it can be fixed.
    manual: str = ""


@dataclass
class CredentialsCheckSummary:
    repo: str
    findings: list[CredentialFinding] = field(default_factory=list)
    fixed: list[CredentialFinding] = field(default_factory=list)
    # Only filled by --fix: what a second scan still finds.
    remaining: list[CredentialFinding] = field(default_factory=list)
    scanned: list[Path] = field(default_factory=list)
    skipped: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """Clean means checked and nothing found. An unreadable config is not clean."""
        return not self.findings and not self.errors


# ---------------------------------------------------------------------------
# Recognising and masking secrets
# ---------------------------------------------------------------------------


def _is_token(text: str) -> bool:
    text = unquote(text)
    return bool(_TOKEN_RE.search(text) or _OLD_TOKEN.fullmatch(text))


def url_has_secret(url: str) -> bool:
    """True when the URL's sign-in part carries a password or token.

    A bare `user@host` is normal and is not a finding, unless the "user" is the
    token: GitHub accepts `https://<token>@github.com/...` too.
    """
    match = _URL.match(url.strip())
    if not match:
        return False
    user, _, secret = match["userinfo"].partition(":")
    web = match["scheme"].lower() in _WEB
    # Too long for a username, so it is a token, also one in a format we don't know.
    too_long = web and len(unquote(user)) > _MAX_GITHUB_USERNAME
    return bool(secret) or too_long or _is_token(user)


def strip_url_secret(url: str) -> str:
    """Return `url` without its secret, preserving scheme, host and path.

    The username goes too, except for ssh and the like, where it is part of the
    address (`ssh://git@host/...`).
    """
    url = url.strip()
    match = _URL.match(url)
    if not match:
        return url
    user = match["userinfo"].partition(":")[0]
    web = match["scheme"].lower() in _WEB
    keep = "" if web or not user or _is_token(user) else f"{user}@"
    return f"{match['scheme']}{keep}{match['rest']}"


def redact(value: str) -> str:
    """Mask any secret in `value` so findings can be printed safely.

    Of a URL only the scheme, host and path are kept: with
    `https://<token>:x-oauth-basic@...` the username is the secret. Of an auth
    header only its name is kept. Anything else may be a bare token.
    """
    value = value.strip()
    match = _URL.match(value)
    if match and not _AUTHORIZATION.search(value):
        rest = re.split(r"[?#]", match["rest"], maxsplit=1)[0]
        return f"{match['scheme']}{_MASK}@{_TOKEN_RE.sub(_MASK, rest)}"
    if _AUTHORIZATION.match(value):
        return f"authorization: {_MASK}"
    return _MASK


def _key_has_secret(key: str) -> bool:
    """`url.<base>.insteadOf` and `http.<url>.*` hold a URL in the key itself."""
    return url_has_secret(key.partition(".")[2]) or _has_token(key)


def _printable_key(key: str) -> str:
    return re.sub(r"://[^/]*@", "://***@", _safe_key(key))


# ---------------------------------------------------------------------------
# Reading git config
# ---------------------------------------------------------------------------


class ConfigReadError(RuntimeError):
    """git could not read a config file we were asked to scan.

    Raised rather than swallowed: an unreadable config means the repository was
    never actually checked, and reporting that as PASS would be worse than
    reporting nothing at all.
    """


def _git_config_entries(config_path: Path) -> list[tuple[Path, str, str]]:
    """Read a git config as (source_file, key, value).

    Uses git itself rather than an ad-hoc parser so quoting and
    section/subsection syntax behave exactly as git interprets them. git already
    lowercases the parts of a key where case doesn't count; a remote's name keeps
    its case, and --fix needs it.

    `--includes` matters for correctness: `--file` does not follow include
    directives by default, so a config that pulls a credentialed remote in via
    `include.path` would be live (and visible in `git remote -v`) while scanning
    clean. `--show-origin` then reports which file each entry actually came
    from, so a finding points at the file that needs editing rather than at the
    config that included it.
    """
    config_path = config_path.absolute()
    cp = _git(
        [
            "config",
            "--file",
            str(config_path),
            "--includes",
            "--show-origin",
            "--null",
            "--list",
        ],
        config_path.parent,
        bare=True,
    )
    if cp.returncode != 0:
        raise ConfigReadError(f"git could not read {config_path}")
    # Stream shape: origin NUL key LF value NUL origin NUL key LF value NUL ...
    tokens = cp.stdout.split("\0")
    entries: list[tuple[Path, str, str]] = []
    for origin, record in zip(tokens[::2], tokens[1::2]):
        key, _, value = record.partition("\n")
        # A relative origin would be relative to the folder git ran in.
        source = config_path.parent / origin.removeprefix("file:")
        entries.append((source, key, value))
    return entries


def _unreadable(error: OSError) -> None:
    """For os.walk. A folder that isn't there is fine, one we can't read is not."""
    if not isinstance(error, FileNotFoundError):
        raise error


def _git_dir(repo_dir: Path) -> Path | None:
    """The folder that holds the repo's config, or None when this isn't a repo."""
    dot_git = repo_dir / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.exists():
        # A linked worktree or a submodule: .git is a file that points elsewhere.
        cp = _git(["rev-parse", "--git-common-dir"], repo_dir)
        if cp.returncode != 0:
            raise ConfigReadError(f"git could not find the repository of {repo_dir}")
        return repo_dir / cp.stdout.strip()
    if (repo_dir / "HEAD").is_file() and (repo_dir / "config").is_file():
        return repo_dir
    return None


def _require_access(folders: Iterable[Path]) -> None:
    """Without this a config we may not see would look like one that isn't there."""
    for folder in folders:
        if not os.access(folder, os.R_OK | os.X_OK):
            raise ConfigReadError(f"no permission to read {folder}")


def _git_dirs(repo_dir: Path) -> list[Path]:
    """Every git dir of this checkout: its own, those of its linked worktrees and
    submodules, and the same for any bare clone repo-scaffold keeps under
    repos/<owner>/<name>/.bare, which is where the first instance was found."""
    _require_access([repo_dir])
    for pattern in ("repos", "repos/*", "repos/*/*"):  # glob skips what it can't read
        _require_access(d for d in repo_dir.glob(pattern) if d.is_dir())
    roots = [_git_dir(repo_dir), *sorted(repo_dir.glob("repos/*/*/.bare"))]
    found: list[Path] = []
    for root in filter(None, roots):
        _require_access([root])
        found += [
            root,
            *_linked_git_dirs(root),
            *_submodule_git_dirs(root, onerror=_unreadable),
        ]
    _require_access(found)
    return list(dict.fromkeys(found))


def _config_paths(git_dirs: list[Path]) -> list[Path]:
    return [
        path
        for folder in git_dirs
        for path in (folder / "config", folder / "config.worktree")
        if os.path.lexists(path)
    ]


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def _finding(source: Path, key: str, value: str) -> CredentialFinding | None:
    manual = ""
    if _key_has_secret(key):
        manual = "the secret is in the name of the setting"
    elif _REMOTE_URL_KEY.match(key) and (url_has_secret(value) or _has_token(value)):
        if _has_token(strip_url_secret(value)):
            manual = "the token is not in the sign-in part of the URL"
    elif _EXTRAHEADER_KEY.match(key) and _AUTHORIZATION.search(value):
        pass
    elif _has_token(value) or url_has_secret(value):
        # Such as branch.<name>.remote, where `git push -u <url>` stores the whole URL.
        manual = "rs does not know what this setting is for"
    else:
        return None
    return CredentialFinding(source, _printable_key(key), redact(value), key, manual)


def scan_git_config(config_path: Path) -> list[CredentialFinding]:
    """Findings for a git config, following includes.

    Raises ConfigReadError if git cannot read the file.
    """
    found = [_finding(*entry) for entry in _git_config_entries(config_path)]
    return [f for f in found if f is not None]


def _stored_credentials(git_dirs: list[Path]) -> list[CredentialFinding]:
    """Token files that the old `auth configure` left in a git dir (#432)."""
    return [
        CredentialFinding(
            path, path.name, _MASK, manual="`auth configure` cleans up these files"
        )
        for folder in git_dirs
        for path in _credential_files(folder)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 0
    ]


def _scan(
    git_dirs: list[Path], config_paths: list[Path]
) -> tuple[list[CredentialFinding], list[str]]:
    findings: list[CredentialFinding] = []
    errors: list[str] = []
    for path in config_paths:
        try:
            # Two configs can include the same file.
            findings += [f for f in scan_git_config(path) if f not in findings]
        except ConfigReadError as exc:
            errors.append(str(exc))
    try:
        findings += _stored_credentials(git_dirs)
    except OSError as exc:
        errors.append(f"could not read {exc.filename}")
    return findings, errors


def check_repository_credentials(
    *,
    repo_dir: Path,
    repo: str,
    fix: bool = False,
    out: Callable[[str], None] = print,
) -> CredentialsCheckSummary:
    """Scan `repo_dir` for persisted credentials, optionally rewriting them away.

    A repo with no local checkout, or a directory that is not a git repository,
    is reported as skipped rather than as an error. Under --all the registry
    routinely contains repos that were never cloned on this machine, and failing
    the whole run for those would make the check useless where it matters most.
    Skips are still surfaced so an unscanned repo is never mistaken for a clean
    one.
    """
    summary = CredentialsCheckSummary(repo=repo)
    repo_dir = repo_dir.absolute()
    if not repo_dir.is_dir():
        summary.skipped = f"no local checkout at {repo_dir}"
        return summary
    try:
        git_dirs = _git_dirs(repo_dir)
    except ConfigReadError as exc:
        summary.errors.append(str(exc))
        return summary
    except OSError as exc:
        summary.errors.append(f"could not read {exc.filename}")
        return summary
    summary.scanned = _config_paths(git_dirs)
    if not summary.scanned:
        summary.skipped = f"not a git repository: {repo_dir}"
        return summary

    summary.findings, summary.errors = _scan(git_dirs, summary.scanned)
    if fix and summary.findings:
        _apply_fixes(summary=summary, repo=repo, out=out)
        # Believe the files, not the exit codes: whatever a second scan still finds
        # was not fixed, and a config it can no longer read is an error.
        summary.remaining, summary.errors = _scan(git_dirs, summary.scanned)
        left = {(f.config_path, f.raw_key) for f in summary.remaining}
        if not summary.errors:
            summary.fixed = [
                f for f in summary.findings if (f.config_path, f.raw_key) not in left
            ]
    return summary


# ---------------------------------------------------------------------------
# --fix
# ---------------------------------------------------------------------------


def _clean_values(key: str, values: list[str]) -> list[str]:
    if _EXTRAHEADER_KEY.match(key):
        return [v for v in values if not _AUTHORIZATION.search(v)]
    return [strip_url_secret(v) if url_has_secret(v) else v for v in values]


def _is_canonical_origin(path: Path, key: str, values: list[str], repo: str) -> bool:
    """Is this the `origin` of a normal checkout of `repo` itself?

    Only then may _ensure_origin_remote set it: for a fork, a renamed repo or
    another host that would silently point `origin` somewhere else.
    """
    if key != "remote.origin.url" or len(values) != 1:
        return False
    url = strip_url_secret(values[0]).rstrip("/").removesuffix(".git").lower()
    return (path.parent.name, path.name) == (".git", "config") and (
        url == f"https://github.com/{repo}".lower()
    )


def _apply_fixes(
    *,
    summary: CredentialsCheckSummary,
    repo: str,
    out: Callable[[str], None],
) -> None:
    """Rewrite offending entries in the file each one came from.

    `origin` goes through create_ops._ensure_origin_remote so the canonical URL
    shape stays defined in exactly one place; other remotes keep their existing
    host and path, since repo-scaffold has no opinion about where they point. A
    persisted auth header is removed outright -- the supported form is the
    in-memory `-c http.extraheader=...` used by create_ops._push_main, which
    never touches disk.

    The caller scans again afterwards, so a failed write needs no handling here.
    """
    from .create_ops import _ensure_origin_remote

    targets = dict.fromkeys(
        (f.config_path, f.raw_key) for f in summary.findings if not f.manual
    )
    for path, key in targets:
        edit = ["config", "--file", str(path)]
        cp = _git([*edit, "--null", "--get-all", key], path.parent, bare=True)
        if cp.returncode != 0:
            continue
        values = cp.stdout.split("\0")[:-1]
        new = _clean_values(key, values)
        if any(map(_has_token, new)):
            continue  # It would put the token on git's command line.
        if _is_canonical_origin(path, key, values, repo):
            env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCAL_ENV}
            try:
                _ensure_origin_remote(
                    repo_dir=path.parent.parent,
                    env=env,
                    repo=repo,
                    dry_run=False,
                    out=out,
                )
            except RuntimeError:
                pass  # Its text is git's own, which can quote the URL.
            continue
        if not new:
            _git([*edit, "--unset-all", key], path.parent, bare=True)
            continue
        # The first write replaces every old value at once, so the setting is never
        # missing, also when a later one fails.
        for option, value in zip(["--replace-all"] + ["--add"] * len(new), new):
            cp = _git([*edit, option, key, value], path.parent, bare=True)
            if cp.returncode != 0:
                break
