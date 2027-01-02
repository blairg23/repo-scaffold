"""The credential helper `auth configure` installs, run by real git (#432)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from base64 import b64encode
from pathlib import Path

import pytest

from repo_scaffold.auth_ops import (
    HELPER,
    HELPER_KEY,
    _credential_files,
    configure_auth,
    git_credential,
)
from repo_scaffold.cli import main

TOKEN = "ghp_ExampleSecretValue0123456789abcd"
OLD = "ghp_OldLeakedValue99999999999999999"
ASK = "protocol=https\nhost=github.com\n\n"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses a POSIX rs launcher")


@pytest.fixture(autouse=True)
def _own_global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests write global helpers; the sandbox's global config is shared."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))


def _git(cwd: Path, *args: str, stdin: str = "", ok: bool = True) -> str:
    cp = subprocess.run(
        ["git", *args], cwd=cwd, input=stdin, capture_output=True, text=True
    )
    assert not ok or cp.returncode == 0, cp.stderr
    return cp.stdout if ok else cp.stdout + cp.stderr


def _commit(repo: Path) -> None:
    who = ("-c", "user.email=a@b", "-c", "user.name=a")
    _git(repo, *who, "commit", "-q", "--allow-empty", "-m", "init")


@pytest.fixture()
def rs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An `rs` on PATH that changes directory first, like the real launcher does."""
    home = tmp_path / "rs-home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    src = Path(__file__).resolve().parents[1] / "src"
    launcher = bindir / "rs"
    launcher.write_text(
        f'#!/bin/sh\ncd "{home}"\nPYTHONPATH="{src}" exec "{sys.executable}" -m repo_scaffold "$@"\n'
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    return launcher


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A checkout in a (fake) Dropbox folder, with the token in its .env."""
    root = tmp_path / "Dropbox"
    (root / ".dropbox").mkdir(parents=True)
    d = root / "checkout"
    d.mkdir()
    _git(d, "init", "-q", ".")
    (d / ".env").write_text(f"GH_TOKEN={TOKEN}\n", encoding="utf-8")
    return d


def _files_with(text: str, root: Path) -> list[Path]:
    return [
        p
        for p in root.rglob("*")
        if p.is_file() and p.name != ".env" and text.encode() in p.read_bytes()
    ]


def _old_setup(repo: Path) -> Path:
    """What `auth configure` used to leave behind, with the .lock copy of #432."""
    creds = repo / ".git" / ".git-credentials"
    creds.write_text(f"https://alice:{OLD}@github.com\n")
    creds.with_name(".git-credentials.lock").write_text(
        f"https://alice:{OLD}@github.com\n"
    )
    _git(repo, "config", "credential.helper", "")
    _git(repo, "config", "--add", "credential.helper", f'store --file "{creds}"')
    return creds


def test_git_gets_the_token_and_nothing_keeps_it(
    repo: Path, rs: Path, tmp_path: Path
) -> None:
    """A global `store` helper would save any token it's offered after a sign-in."""
    saved = tmp_path / "global-store"
    _git(repo, "config", "--global", "credential.helper", f"store --file {saved}")
    _git(
        repo,
        "config",
        "--global",
        "credential.https://github.com.helper",
        f"store --file {saved}",
    )
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))

    assert configure_auth(TOKEN, path=repo).returncode == 0
    filled = _git(repo, "credential", "fill", stdin=ASK)
    _git(repo, "credential", "approve", stdin=filled + "\n")
    # Before the reject: that would erase the very entry this looks for.
    assert not saved.exists() or saved.read_text() == ""
    _git(repo, "credential", "reject", stdin=filled + "\n")
    _commit(repo)
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "fetch", "-q", "origin")

    assert f"password={TOKEN}\n" in filled
    assert _files_with(TOKEN, repo) == []
    assert _credential_files(repo / ".git") == []


def test_other_hosts_keep_their_own_helper(
    repo: Path, rs: Path, tmp_path: Path
) -> None:
    saved = tmp_path / "global-store"
    saved.write_text("https://bob:other-pass@example.com\n")
    _git(repo, "config", "--global", "credential.helper", f"store --file {saved}")
    _old_setup(repo)

    configure_auth(TOKEN, path=repo)

    ask = "protocol=https\nhost=example.com\n\n"
    assert "password=other-pass" in _git(repo, "credential", "fill", stdin=ask)


def test_old_files_and_settings_go_and_are_named_without_their_contents(
    repo: Path, rs: Path
) -> None:
    creds = _old_setup(repo)
    basic = b64encode(f"x-access-token:{OLD}".encode()).decode()
    header = "http.https://github.com/.extraheader"
    _git(repo, "config", header, f"AUTHORIZATION: basic {basic}")
    _git(repo, "remote", "add", "origin", f"https://x-token:{OLD}@github.com/o/r.git")
    _git(repo, "config", "remote.up.pushurl", f"https://{OLD}@github.com/o/r.git")

    cp = configure_auth(TOKEN, path=repo)

    said = cp.stdout + cp.stderr
    assert cp.returncode == 0, said
    for name in (creds, f"{creds}.lock", "remote.origin.url", "remote.up.pushurl"):
        assert str(name) in said
    assert header in said and "Replace it on GitHub" in said
    assert OLD not in said and basic not in said and TOKEN not in said
    assert _files_with(OLD, repo) == [] and _files_with(basic, repo) == []
    assert (
        _git(repo, "remote", "get-url", "origin").strip()
        == "https://github.com/o/r.git"
    )
    local = _git(repo, "config", "--local", "--list").splitlines()
    assert not any(line.startswith("credential.helper") for line in local)


def test_clean_repo_gets_no_replace_your_token_warning(repo: Path, rs: Path) -> None:
    _git(repo, "remote", "add", "origin", "https://alice@github.com/o/r.git")

    cp = configure_auth(TOKEN, path=repo)

    assert (cp.returncode, cp.stderr) == (0, "")
    assert "alice@github.com" in _git(repo, "remote", "get-url", "origin")


@pytest.mark.parametrize(
    "key,value",
    [
        (f"url.https://x:{OLD}@github.com/.insteadOf", "gh:"),
        ("http.extraheader", "Authorization: Bearer something"),
        ("alias.x", f"!curl -H {OLD}"),
    ],
)
def test_a_token_it_cannot_take_out_stops_everything(
    repo: Path, rs: Path, key: str, value: str
) -> None:
    creds = _old_setup(repo)
    _git(repo, "config", key, value)
    before = (repo / ".git" / "config").read_bytes()

    cp = configure_auth(TOKEN, path=repo)

    assert cp.returncode == 1 and "Nothing changed" in cp.stderr
    assert key.split(".")[0] in cp.stderr and OLD not in cp.stderr
    assert creds.exists() and (repo / ".git" / "config").read_bytes() == before


def test_a_helper_that_would_still_run_after_ours_stops_the_delete(
    repo: Path, rs: Path
) -> None:
    creds = _old_setup(repo)
    extra = repo / ".git" / "extra"
    extra.write_text("[credential]\n\thelper = cache\n")
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "include.path", str(extra))

    cp = configure_auth(TOKEN, path=repo)

    assert cp.returncode == 1 and "Another credential.helper" in cp.stderr
    assert creds.exists()


def test_files_it_should_not_delete_are_flagged(
    repo: Path, rs: Path, tmp_path: Path
) -> None:
    git = repo / ".git"
    mixed = git / ".git-credentials"
    mixed.write_text(f"https://a:{OLD}@github.com\nhttps://b:pw@example.com\n")
    outside = tmp_path / "outside"
    outside.write_text(f"https://a:{OLD}@github.com\n")
    (git / ".git-credentials.link").symlink_to(outside)
    (git / ".git-credentials.dir").mkdir()
    in_tree = repo / ".git-credentials"
    in_tree.write_text(f"https://a:{OLD}@github.com\n")

    cp = configure_auth(TOKEN, path=repo)

    assert cp.returncode == 1 and cp.stderr.count("Left in place") == 4
    assert mixed.exists() and outside.exists() and in_tree.exists()
    assert (git / ".git-credentials.link").is_symlink()
    assert OLD not in cp.stdout + cp.stderr
    assert TOKEN in _git(repo, "credential", "fill", stdin=ASK)  # set up all the same


@pytest.mark.parametrize(
    "command", [["auth", "configure"], ["workspace", "configure-auth"]]
)
def test_linked_worktree_uses_the_main_checkouts_env(
    repo: Path, rs: Path, tmp_path: Path, command: list[str]
) -> None:
    _commit(repo)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked), "-b", "feature")
    left = repo / ".git" / "worktrees" / "linked" / ".git-credentials"
    left.write_text(f"https://a:{OLD}@github.com\n")

    assert main([*command, "--path", str(linked)]) == 0

    assert not left.exists()
    assert TOKEN in _git(linked, "credential", "fill", stdin=ASK)
    assert TOKEN in _git(repo, "credential", "fill", stdin=ASK)


@pytest.mark.parametrize(
    "command", [["auth", "configure"], ["workspace", "configure-auth"]]
)
def test_submodule_uses_the_env_of_the_repo_around_it(
    repo: Path, rs: Path, tmp_path: Path, command: list[str]
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    _git(lib, "init", "-q", ".")
    _commit(lib)
    allow = ("-c", "protocol.file.allow=always")
    _git(repo, *allow, "submodule", "add", "-q", str(lib), "sub")
    left = repo / ".git" / "modules" / "sub" / ".git-credentials"
    left.write_text(f"https://a:{OLD}@github.com\n")

    outer = configure_auth(TOKEN, path=repo)
    assert outer.returncode == 1 and "belongs to a submodule" in outer.stderr

    assert main([*command, "--path", str(repo / "sub")]) == 0
    assert not left.exists()
    assert TOKEN in _git(repo / "sub", "credential", "fill", stdin=ASK)


def test_git_stops_with_a_reason_when_rs_is_missing(repo: Path, rs: Path) -> None:
    configure_auth(TOKEN, path=repo)
    rs.unlink()

    said = _git(repo, "credential", "fill", stdin=ASK, ok=False)

    assert "missing or failed" in said and "quit" in said


def test_configure_says_when_rs_is_not_installed(repo: Path, rs: Path) -> None:
    rs.unlink()
    assert "not on your PATH" in configure_auth(TOKEN, path=repo).stderr


def test_git_stops_when_there_is_no_token(repo: Path, rs: Path) -> None:
    configure_auth(TOKEN, path=repo)
    (repo / ".env").unlink()

    said = _git(repo, "credential", "fill", stdin=ASK, ok=False)

    assert "no GitHub token" in said and "quit" in said


def _answer(operation: str, asked: str, path: Path) -> str:
    out = io.StringIO()
    assert git_credential(operation, path, io.StringIO(asked), out) == 0
    return out.getvalue()


@pytest.mark.parametrize(
    "operation,asked",
    [
        ("store", ASK),
        ("erase", ASK),
        ("later-addition", ASK),
        ("get", "protocol=http\nhost=github.com\n\n"),
        ("get", "protocol=https\nhost=gist.github.com\n\n"),
        ("get", "protocol=https\nhost=github.com.example.com\n\n"),
        ("get", "protocol=https\nhost=github.com:8443\n\n"),
        ("get", "protocol=https\nhost=GitHub.com\n\n"),
        ("get", "\n"),
    ],
)
def test_helper_is_silent_for_anything_else(
    repo: Path, operation: str, asked: str
) -> None:
    assert _answer(operation, asked, repo) == ""
    assert TOKEN in _answer("get", ASK, repo)


def test_app_token_is_never_handed_to_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_appInstallationToken0123456789")
    assert _answer("get", ASK, repo) == "quit=1\n"
    monkeypatch.delenv("GITHUB_TOKEN")
    (repo / ".env").write_text("GH_TOKEN=ghs_appInstallationToken0123456789\n")
    assert _answer("get", ASK, repo) == "quit=1\n"
    assert "ghs_app" not in capsys.readouterr().err


def test_only_the_token_is_taken_from_env(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing in .env runs, and nothing else in it reaches the environment."""
    ran = repo / "ran"
    (repo / ".env").write_text(
        f"GH_TOKEN={TOKEN}\nSOME_OTHER_SETTING=1\nX=$(touch {ran})\n`touch {ran}`\n"
    )
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(ASK))

    assert main(["auth", "git-credential", "get"]) == 0

    assert f"password={TOKEN}" in capsys.readouterr().out
    assert "SOME_OTHER_SETTING" not in os.environ and not ran.exists()


def test_helper_line_calls_rs_by_name_only() -> None:
    assert HELPER_KEY == "credential.https://github.com.helper"
    assert "/" not in HELPER.replace("/dev/null", "")
