"""Local git credential configuration that stores no token.

Git Credential Manager is configured at the system level on Windows and pops a
GUI prompt on any authenticated operation, which hangs in non-interactive and
agent contexts. `auth configure` points a checkout at a credential helper that
asks `rs` for the token at the moment git needs it, so pushes and fetches resolve
without a prompt and without a copy of the token on disk.

It used to write the token to `.git/.git-credentials` for git-credential-store.
Checkouts often live in a synced folder, so the token synced too, and a failed
rename left a copy behind in `.git-credentials.lock` (#432). `configure_auth`
now also cleans up what that left: files, helper lines, auth headers and tokens
inside remote URLs. Output names files and settings, never their contents.

This lives outside workspace_ops deliberately. The `workspace` worktree model is
deprecated in favour of per-branch containers, but the need for non-interactive
local auth outlives it: when the sanctioned way to get working credentials goes
away, what fills the gap is embedding the token directly in `remote.origin.url`,
which is the exact leak `check credentials` exists to catch.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple, TextIO
from urllib.parse import SplitResult, unquote, urlsplit

HOST = "github.com"
HELPER_KEY = f"credential.https://{HOST}.helper"

# Git runs this with `sh` and appends the operation (get, store or erase). It calls
# the installed rs by name, never by path and never from the checkout: this config
# syncs to other PCs. `quit=1` makes git stop instead of falling back to a prompt.
# --path goes first because the rs launcher may change directory before Python runs.
HELPER = (
    '!f() { test "$1" = get || exit 0; '
    "for c in rs repo-scaffold; do "
    'if command -v "$c" >/dev/null 2>&1; then '
    '"$c" auth git-credential --path "$(pwd -P)" "$1" && exit 0; break; fi; done; '
    'echo "rs (repo-scaffold) is missing or failed on this PC, '
    f'so git cannot sign in to {HOST}." >&2; '
    "echo quit=1; }; f"
)

_TOKEN_RE = re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}")
_CONFIG_FILES = ("config", "config.worktree")
_REMOTE_URL_KEY = re.compile(r"^(remote\..+\.(url|pushurl)|submodule\..+\.url)$", re.S)
_OLD_STORE = re.compile(r"^store\s+--file[\s=].*\.git-credentials[\"']?\s*$", re.S)
# Variables that point git at some other repo or config than the one we were given.
_GIT_LOCAL_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)


class _Entry(NamedTuple):
    scope: str
    key: str
    value: str


class _GitConfigError(Exception):
    pass


def _git(
    args: list[str], cwd: Path, bare: bool = False
) -> subprocess.CompletedProcess[str]:
    opts = ["-c", "safe.bareRepository=all"] if bare else []
    return subprocess.run(
        ["git", *opts, *args],
        cwd=str(cwd),
        env={k: v for k, v in os.environ.items() if k not in _GIT_LOCAL_ENV},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _err(stderr: str, returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=stderr
    )


# ---------------------------------------------------------------------------
# Recognising tokens
# ---------------------------------------------------------------------------


def _split(url: str) -> SplitResult | None:
    try:
        parts = urlsplit(url.strip())
        parts.hostname, parts.port  # both can raise on a malformed URL
        return parts
    except ValueError:
        return None


def _has_token(text: str) -> bool:
    """A GitHub token in the text, also when it sits in a base64 `basic` header."""
    if _TOKEN_RE.search(text):
        return True
    # Every "basic", not only the first: that can be a comment. The lookahead leaves
    # the next word unread, so that "basic basic <value>" is found too.
    for m in re.finditer(r"basic\s+(?=([A-Za-z0-9+/=]+))", text, re.IGNORECASE):
        try:
            if _TOKEN_RE.search(base64.b64decode(m[1]).decode("latin-1")):
                return True
        except (binascii.Error, ValueError):
            continue
    return False


def _strip_url(url: str) -> str | None:
    """The github.com URL without its sign-in part, or None when it holds no secret."""
    parts = _split(url)
    if parts is None or parts.hostname != HOST or "@" not in parts.netloc:
        return None
    if not parts.password and not _TOKEN_RE.search(parts.username or ""):
        return None
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()


def _is_auth_header(value: str) -> bool:
    return value.strip().lower().startswith("authorization:")


def _subsection(key: str, section: str, name: str) -> str | None:
    """`http.<url>.extraheader` -> `<url>`; `http.extraheader` -> ""; else None."""
    if key == f"{section}.{name}":
        return ""
    if key.startswith(f"{section}.") and key.endswith(f".{name}"):
        return key[len(section) + 1 : -len(name) - 1]
    return None


def _safe_key(key: str) -> str:
    """A config key can hold a URL with a token (`url.<base>.insteadOf`)."""
    return re.sub(r"://[^/@]*@", "://***@", _TOKEN_RE.sub("***", key))


# ---------------------------------------------------------------------------
# Git config
# ---------------------------------------------------------------------------


def _config_entries(cwd: Path, bare: bool) -> list[_Entry]:
    """Every config entry git sees here, in the order git applies them."""
    cp = _git(["config", "--null", "--show-scope", "--list"], cwd, bare)
    if cp.returncode != 0:
        raise _GitConfigError(f"Could not read the git config of {cwd}.")
    fields = cp.stdout.split("\0")
    entries = []
    for scope, item in zip(fields[::2], fields[1::2]):
        key, _, value = item.partition("\n")
        entries.append(_Entry(scope, key, value))
    return entries


def _set_all(cwd: Path, bare: bool, scope: str, key: str, values: list[str]) -> None:
    """Replace every value of a key. Callers pass only values without a token, so a
    token never shows up in the process arguments either."""
    cp = _git(["config", f"--{scope}", "--unset-all", key], cwd, bare)
    ok = cp.returncode in (0, 5)  # 5: the key was not set
    for value in values:
        ok = (
            ok
            and _git(
                ["config", f"--{scope}", "--add", key, value], cwd, bare
            ).returncode
            == 0
        )
    if not ok:
        raise _GitConfigError(
            f"Could not change the git setting {_safe_key(key)} in {cwd}."
        )


def _may_match_github(pattern: str) -> bool:
    """Could git use `credential.<pattern>.*` for https://github.com?

    Git also takes a pattern without the scheme (`github.com`) or without the host
    (`https://`). A path or username in it is ignored here: saying yes too often only
    means that someone has to look at the setting.
    """
    scheme, sep, rest = pattern.rpartition("://")
    if sep and scheme and scheme.lower() != "https":
        return False
    host = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    host = unquote(host).lower().removesuffix(":443")
    return not host or fnmatchcase(HOST, host)


def _only_ours_for_github(entries: list[_Entry]) -> bool:
    """Is our helper the only one git would call for https://github.com?

    True when the last two settings that could count are our reset and our helper: the
    empty value drops every helper before it. Anything later, also an empty value that
    would drop ours, makes this False.
    """
    last = []
    for _, key, value in entries:
        pattern = _subsection(key, "credential", "helper")
        if pattern is not None and _may_match_github(pattern):
            last.append((key, value))
    return last[-2:] == [(HELPER_KEY, ""), (HELPER_KEY, HELPER)]


def _plan_config(
    entries: list[_Entry],
) -> tuple[dict[tuple[str, str], list[str]], list[str], list[str]]:
    """What to change in the repo's own config.

    Returns (new values per scope and key, settings that held a token, settings that
    hold a token we can't safely take out).
    """
    own: dict[tuple[str, str], list[str]] = {}
    for scope, key, value in entries:
        if scope in ("local", "worktree"):
            own.setdefault((scope, key), []).append(value)

    changes: dict[tuple[str, str], list[str]] = {}
    cleaned: list[str] = []
    blocked: list[str] = []
    for (scope, key), values in own.items():
        new = list(values)
        header_url = _subsection(key, "http", "extraheader")
        if _REMOTE_URL_KEY.match(key):
            new = [_strip_url(v) or v for v in values]
        elif header_url:
            parts = _split(header_url)
            if parts is not None and parts.hostname == HOST:
                new = [v for v in values if not _is_auth_header(v)]
        elif key == "credential.helper":
            new = []
            for v in values:
                if _OLD_STORE.match(v):
                    # The old setup wrote a reset right before its store line. Without
                    # that line the reset would only switch off other hosts' helpers.
                    if new and new[-1] == "":
                        new.pop()
                else:
                    new.append(v)
        if new != values:
            changes[(scope, key)] = new
            if key != "credential.helper":
                cleaned.append(_safe_key(key))
        sent_everywhere = header_url == "" and any(map(_is_auth_header, new))
        if sent_everywhere or _has_token(key) or any(map(_has_token, new)):
            blocked.append(_safe_key(key))
    return changes, cleaned, blocked


# ---------------------------------------------------------------------------
# Credential files from the old setup
# ---------------------------------------------------------------------------


def _credential_files(folder: Path) -> list[Path]:
    return sorted(folder.glob(".git-credentials*"))


def _linked_git_dirs(common: Path) -> list[Path]:
    linked = common / "worktrees"
    if not linked.is_dir() or linked.is_symlink():
        return []
    return sorted(d for d in linked.iterdir() if d.is_dir() and not d.is_symlink())


def _submodule_git_dirs(
    common: Path, onerror: Callable[[OSError], None] | None = None
) -> list[Path]:
    """Every folder under `modules/` that can hold a submodule's git dir. Submodules of
    a linked worktree sit in that worktree's own git dir. A folder that can't be read
    is left out, unless `onerror` does something about it."""
    found: list[Path] = []
    for base in [common, *_linked_git_dirs(common)]:
        for root, dirs, _ in os.walk(base / "modules", onerror=onerror):
            dirs[:] = [d for d in dirs if d not in {"objects", "refs", "logs", "hooks"}]
            found.append(Path(root))
    return found


def _tokens_in_other_configs(common: Path) -> list[str]:
    """Notes on config files that git doesn't read for this checkout, but that belong
    to the same repo and hold a token: other worktrees and submodules."""
    own = [(d, "worktree") for d in [common, *_linked_git_dirs(common)]]
    subs = [(d, "submodule") for d in _submodule_git_dirs(common)]
    notes: list[str] = []
    for folder, what in own + subs:
        names = ("config.worktree",) if what == "worktree" else _CONFIG_FILES
        for path in (folder / name for name in names):
            if not os.path.lexists(path):
                continue
            cp = _git(
                ["config", "--file", str(path), "--includes", "--null", "--list"],
                folder,
                bare=True,
            )
            if cp.returncode != 0:
                notes.append(f"{path}: it could not be read. Check it yourself.")
                continue
            entries = []
            for item in filter(None, cp.stdout.split("\0")):
                key, _, value = item.partition("\n")
                entries.append(_Entry("local", key, value))
            _, cleaned, blocked = _plan_config(entries)
            if cleaned or blocked:
                keys = ", ".join(dict.fromkeys(cleaned + blocked))
                notes.append(
                    f"{path}: a token is in {keys}. It belongs to a {what}. Run "
                    "`auth configure --path` there, or take the token out yourself."
                )
    return notes


def _why_keep(path: Path) -> str | None:
    """Why this file must not be deleted, or None when it only holds github.com."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return "it is not a regular file"
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return "it could not be read"
    for line in filter(None, map(str.strip, lines)):
        parts = _split(line)
        if parts is None or parts.hostname != HOST:
            return "it also has entries that are not for github.com"
    return None


def _remove_credential_files(
    git_dir: Path, common: Path, top: Path | None
) -> tuple[list[Path], list[str], bool]:
    """Returns (deleted files, notes on files left in place, whether one held data)."""
    folders = {git_dir, common, *_linked_git_dirs(common)}

    deleted: list[Path] = []
    kept: list[str] = []
    held_data = False
    for path in sorted(f for folder in folders for f in _credential_files(folder)):
        reason = _why_keep(path)
        if reason is None:
            try:
                size = path.lstat().st_size
                path.unlink()
            except OSError:
                reason = "it could not be deleted"
            else:
                deleted.append(path)
                held_data = held_data or size > 0
        if reason is not None:
            kept.append(f"{path}: {reason}. Check it and delete it yourself.")
    if top is not None and top not in folders:
        for path in _credential_files(top):
            kept.append(f"{path}: rs did not put it there. Check it yourself.")
    for folder in _submodule_git_dirs(common):
        for path in _credential_files(folder):
            kept.append(
                f"{path}: it belongs to a submodule. Run `auth configure --path` there."
            )
    return deleted, kept, held_data or bool(kept)


# ---------------------------------------------------------------------------
# auth configure
# ---------------------------------------------------------------------------


def _rs_on_path() -> bool:
    """rs as git will find it: not counting the virtualenv this process runs in."""
    own = {Path(sys.prefix) / "bin", Path(sys.prefix) / "Scripts"}
    search = os.pathsep.join(
        p
        for p in os.environ.get("PATH", "").split(os.pathsep)
        if p and Path(p) not in own
    )
    return any(shutil.which(name, path=search) for name in ("rs", "repo-scaffold"))


def configure_auth(
    token: str,
    path: Path | None = None,
    bare: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Let git sign in to github.com through rs, and clean up stored tokens.

    `token` only proves that there is one to hand out later: it is never written.
    Safe to run repeatedly. Nothing is deleted until the new helper is in place and
    is the only one git would call for github.com.

    Returns 1 when a token is left somewhere that rs must not touch by itself, even
    though the helper works by then.
    """
    worktree = (path or Path.cwd()).resolve()
    # A linked worktree and a submodule have .git as a *file* pointing at the real
    # git dir, so testing for a directory would reject exactly the checkouts this
    # command was built to serve. Ask git where its directories are instead.
    resolved = _git(["rev-parse", "--absolute-git-dir"], worktree, bare)
    shared = _git(["rev-parse", "--git-common-dir"], worktree, bare)
    if resolved.returncode != 0 or shared.returncode != 0:
        return _err(f"Not a git repository: {worktree}")
    git_dir = Path(resolved.stdout.strip()).resolve()
    common = (worktree / shared.stdout.strip()).resolve()

    if not token:
        return _err(
            "No token available. Set GH_TOKEN in .env or pass --path to a repo that has one."
        )
    shown = _git(["rev-parse", "--show-toplevel"], worktree, bare)
    top = Path(shown.stdout.strip()).resolve() if shown.returncode == 0 else None

    try:
        entries = _config_entries(worktree, bare)
        changes, cleaned, blocked = _plan_config(entries)
        if blocked:
            return _err(
                "Nothing changed. These git settings hold a token that rs can't take "
                f"out safely: {', '.join(blocked)}. Remove them, replace that token on "
                "GitHub, then run this again."
            )
        ours = [
            (s, v)
            for s, k, v in entries
            if k == HELPER_KEY and s in ("local", "worktree")
        ]
        if ours != [
            ("local", ""),
            ("local", HELPER),
        ] or not _only_ours_for_github(entries):
            if any(s == "worktree" for s, _ in ours):
                _set_all(worktree, bare, "worktree", HELPER_KEY, [])
            # The empty value first: it drops every helper configured before it (GCM, a
            # global `store`), which would otherwise be offered the token to save.
            _set_all(worktree, bare, "local", HELPER_KEY, ["", HELPER])
        for (scope, key), values in changes.items():
            _set_all(worktree, bare, scope, key, values)
        after = _config_entries(worktree, bare)
    except _GitConfigError as exc:
        return _err(f"{exc} No credential file was deleted.")
    if not _only_ours_for_github(after):
        return _err(
            "Another credential.helper setting comes after the one rs added, so git "
            f"would still use it for {HOST}. Remove it (see `git config --show-origin "
            "--get-regexp credential`) and run this again. No credential file was deleted."
        )
    _, still_there, still_blocked = _plan_config(after)
    if still_there or still_blocked:
        names = ", ".join(still_there + still_blocked)
        return _err(
            f"A token is still in these git settings: {names}. They probably come from "
            "an included config file. No credential file was deleted."
        )

    deleted, kept, held_data = _remove_credential_files(git_dir, common, top)
    others = _tokens_in_other_configs(common)
    kept += others
    held_data = held_data or bool(others)
    out = [f"Git asks rs for the {HOST} token when it needs one: {worktree}"]
    out += [f"Deleted: {p}" for p in deleted]
    out += [f"Removed a token from git setting: {k}" for k in cleaned]
    warn = [f"Left in place: {k}" for k in kept]
    if held_data or cleaned:
        warn.append(
            "A token was stored here in plain text. Replace it on GitHub "
            "(https://github.com/settings/tokens): synced folders keep deleted files "
            "and old versions, so cleaning up does not undo that."
        )
    if not _rs_on_path():
        warn.append(
            "rs is not on your PATH, so git can't sign in until it is installed."
        )
    return subprocess.CompletedProcess(
        args=[],
        returncode=1 if kept else 0,
        stdout="\n".join(out),
        stderr="\n".join(warn),
    )


# ---------------------------------------------------------------------------
# auth git-credential (what git calls)
# ---------------------------------------------------------------------------


def env_dirs(path: Path) -> list[Path]:
    """Where a checkout's `.env` can be: itself, then the main checkout of a linked
    worktree, then the repo around a submodule. Those two rarely have their own."""
    dirs = [path]
    cp = _git(["rev-parse", "--show-toplevel", "--git-common-dir"], path)
    lines = cp.stdout.splitlines() if cp.returncode == 0 else []
    if len(lines) == 2:
        dirs.append(Path(lines[0]))
        common = (path / lines[1]).resolve()
        if common.name == ".git":
            dirs.append(common.parent)
    cp = _git(["rev-parse", "--show-superproject-working-tree"], path)
    if cp.returncode == 0 and cp.stdout.strip():
        dirs.append(Path(cp.stdout.strip()))
    return list(dict.fromkeys(d.resolve() for d in dirs))


def _github_owner(path: Path) -> str | None:
    """The owner of the checkout's https github.com remotes, if they all have one and
    the same. Used to pick GITHUB_TOKEN_<OWNER>, so a mix means no pick."""
    cp = _git(
        ["config", "--null", "--get-regexp", r"^remote\..*\.(url|pushurl)$"], path
    )
    owners = set()
    for item in filter(None, cp.stdout.split("\0")):
        parts = _split(item.partition("\n")[2])
        if parts is not None and parts.hostname == HOST:
            owners.add(parts.path.strip("/").partition("/")[0].lower())
    return owners.pop() if len(owners) == 1 else None


def checkout_token(path: Path, real_env: Mapping[str, str]) -> tuple[str | None, str]:
    """The token git may use in this checkout, or (None, why there is none).

    It comes from the checkout's own .env files (see env_dirs) or else from what the
    caller really set. Never from the .env of the folder rs happens to run in: the
    launcher changes directory, so that would be some other repo's token.
    """
    from .auth_tokens import is_placeholder_token
    from .github_api import _load_env_file, resolve_token
    from .readonly_guard import app_token_keys

    try:
        envs = [_load_env_file(d / ".env") for d in env_dirs(path)]
    except (OSError, UnicodeDecodeError):
        return None, "a .env file could not be read, so there is no token for git."
    envs.append(dict(real_env))
    if any(map(app_token_keys, envs)):
        return None, (
            "Refused: a GitHub App installation token (ghs_) is configured. "
            "App tokens are read-only in rs."
        )
    owner = _github_owner(path)
    for env in envs:
        usable = {k: v for k, v in env.items() if not is_placeholder_token(v)}
        token = resolve_token(usable, owner=owner)
        if token and not (token.isascii() and token.isprintable()):
            return None, "the GitHub token has characters that can't be in a token."
        if token:
            return token, ""
    return None, f"no GitHub token for {path}. Set GH_TOKEN in its .env."


def git_credential(operation: str, path: Path, stdin: TextIO, stdout: TextIO) -> int:
    """Answer git's credential request (see gitcredentials(7)).

    Only `get` for exactly https and github.com gets an answer. Everything else is
    silence and exit 0, so git goes on to whatever handles that host.
    """
    if operation != "get":
        return 0
    asked: dict[str, str] = {}
    for line in stdin:
        line = line.rstrip("\r\n")
        if not line:
            break
        key, _, value = line.partition("=")
        asked[key] = value
    if asked.get("protocol") != "https" or asked.get("host") != HOST:
        return 0

    token, why = checkout_token(path, os.environ)
    if not token:
        print(f"rs: {why}", file=sys.stderr)
        stdout.write("quit=1\n")
        return 0
    stdout.write(f"username=x-access-token\npassword={token}\n")
    return 0
