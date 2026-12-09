"""Tests for `push` (#367). Every push goes to a local bare repo."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

from repo_scaffold import push_ops
from repo_scaffold.cli import main
from repo_scaffold.push_ops import parse_github_repo, parse_ls_remote, push_branch
from repo_scaffold.registry_ops import load_registry, register_repo

TOKEN = "ghp_ExampleSecretValue0123456789abcd"


def _git(*args: str, cwd: Path) -> str:
    identity = ["-c", "user.email=a@b", "-c", "user.name=a"]
    cp = subprocess.run(
        ["git", *identity, *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return cp.stdout.strip()


def _commit(work: Path, text: str) -> None:
    (work / "file.txt").write_text(text, encoding="utf-8")
    _git("add", ".", cwd=work)
    _git("commit", "-q", "-m", text, cwd=work)


@pytest.fixture()
def bare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bare repo standing in for github.com/o/r, default branch `trunk`."""
    path = tmp_path / "remote.git"
    _git("init", "-q", "--bare", "-b", "trunk", str(path), cwd=tmp_path)
    real = push_ops.parse_github_repo
    monkeypatch.setattr(
        push_ops,
        "parse_github_repo",
        lambda url: "o/r" if url == str(path) else real(url),
    )
    monkeypatch.setenv("REPO_SCAFFOLD_REGISTRY_PATH", str(tmp_path / "registry.json"))
    return path


@pytest.fixture()
def work(tmp_path: Path, bare: Path) -> Path:
    """A checkout on `feat/x`, one commit ahead of the pushed `trunk`."""
    path = tmp_path / "work"
    path.mkdir()
    _git("init", "-q", "-b", "trunk", cwd=path)
    _git("config", "core.hooksPath", str(tmp_path / "no-hooks"), cwd=path)
    _git("remote", "add", "origin", str(bare), cwd=path)
    _commit(path, "base")
    _git("push", "-q", "origin", "trunk", cwd=path)
    _git("switch", "-q", "-c", "feat/x", cwd=path)
    _commit(path, "feature work")
    return path


def _heads(bare: Path) -> dict[str, str]:
    out = _git("for-each-ref", "--format=%(refname:short) %(objectname)", cwd=bare)
    return dict(line.split(" ", 1) for line in out.splitlines())


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r.git",
        "https://github.com/o/r",
        "git@github.com:o/r.git",
        "ssh://git@github.com/o/r.git",
    ],
)
def test_parse_accepts_plain_github_urls(url: str) -> None:
    assert parse_github_repo(url) == "o/r"


@pytest.mark.parametrize(
    "url",
    [
        f"https://x:{TOKEN}@github.com/o/r.git",
        "https://github.com.evil.example/o/r.git",
        "https://evil.example/github.com/o/r.git",
        "http://github.com/o/r.git",
        "/srv/r.git",
    ],
)
def test_parse_rejects_everything_else(url: str) -> None:
    assert parse_github_repo(url) is None


def test_parse_ls_remote() -> None:
    state = parse_ls_remote("ref: refs/heads/dev\tHEAD\nabc\tHEAD\nabc\trefs/heads/dev")
    assert (state.default_branch, state.heads) == ("dev", {"dev": "abc"})


def test_ssh_remote_resolves_to_https_with_token_only(tmp_path: Path) -> None:
    _git("init", "-q", cwd=tmp_path)
    for ssh in ("git@github.com:o/r.git", "ssh://git@github.com/o/r.git"):
        _git("config", "remote.origin.url", ssh, cwd=tmp_path)
        args = ["remote", "get-url", "--push", "origin"]
        with_token = push_ops._run(args, tmp_path, TOKEN).stdout.strip()
        without = push_ops._run(args, tmp_path, None).stdout.strip()
        assert (with_token, without) == ("https://github.com/o/r.git", ssh)
    assert TOKEN not in (tmp_path / ".git" / "config").read_text(encoding="utf-8")


def test_pushes_current_branch_and_prints_target(work: Path, bare: Path) -> None:
    lines: list[str] = []
    cp = push_branch(work, TOKEN, out=lines.append)

    assert cp.returncode == 0, cp.stderr
    head = _git("rev-parse", "HEAD", cwd=work)
    assert _heads(bare)["feat/x"] == head
    assert lines == [
        f"target repo=o/r branch=feat/x HEAD={head[:7]} remote={bare} cwd={work}"
    ]
    assert TOKEN not in (work / ".git" / "config").read_text(encoding="utf-8")


def test_named_branch_and_set_upstream(work: Path, bare: Path) -> None:
    _git("switch", "-q", "trunk", cwd=work)
    assert push_branch(work, None, branch="feat/x", set_upstream=True).returncode == 0
    assert "feat/x" in _heads(bare)
    upstream = _git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=work)
    assert upstream == "origin/feat/x"


def test_tags_are_not_pushed(work: Path, bare: Path) -> None:
    _git("tag", "-a", "v1", "-m", "v1", cwd=work)
    _git("config", "push.followTags", "true", cwd=work)
    assert push_branch(work, None).returncode == 0
    assert _git("tag", cwd=bare) == ""


def test_refuses_live_default_branch(work: Path, bare: Path) -> None:
    before = _heads(bare)
    _git("switch", "-q", "trunk", cwd=work)
    _commit(work, "straight to trunk")
    # A stale local view of the default branch must not matter.
    _git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/x", cwd=work)

    for dry_run in (False, True):
        cp = push_branch(work, None, dry_run=dry_run)
        assert cp.returncode == 2
        assert "branch create" in cp.stderr and "pr create" in cp.stderr
    assert _heads(bare) == before


@pytest.mark.parametrize("name", ["main", "master"])
def test_main_and_master_always_refused(work: Path, bare: Path, name: str) -> None:
    _git("switch", "-q", "-c", name, cwd=work)
    assert push_branch(work, None).returncode == 2
    assert name not in _heads(bare)


def test_allow_default_needs_flag_and_registry(
    work: Path, bare: Path, tmp_path: Path
) -> None:
    _git("switch", "-q", "trunk", cwd=work)
    _commit(work, "permitted")
    register_repo("o/r", str(work))

    cp = push_branch(work, None, allow_default=True)
    assert cp.returncode == 2 and "allow_default_push" in cp.stderr

    registry = tmp_path / "registry.json"
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["o/r"]["allow_default_push"] = True
    registry.write_text(json.dumps(data), encoding="utf-8")

    assert push_branch(work, None).returncode == 2
    assert push_branch(work, None, allow_default=True).returncode == 0
    assert _heads(bare)["trunk"] == _git("rev-parse", "HEAD", cwd=work)

    register_repo("o/r", str(work), notes="again")
    assert load_registry()["o/r"].allow_default_push is True


def test_registry_permission_must_be_a_real_true(work: Path, tmp_path: Path) -> None:
    (tmp_path / "registry.json").write_text(
        json.dumps({"o/r": {"allow_default_push": "false"}}), encoding="utf-8"
    )
    assert load_registry()["o/r"].allow_default_push is False


def test_dry_run_lists_commits_and_pushes_nothing(work: Path, bare: Path) -> None:
    before = _heads(bare)
    lines: list[str] = []
    cp = push_branch(work, None, dry_run=True, out=lines.append)
    assert cp.returncode == 0 and "nothing was pushed" in cp.stdout
    assert "1 ahead, 0 behind trunk (new branch)" in lines[1]
    assert "feature work" in lines[1] and "base" not in lines[1]
    assert _heads(bare) == before

    assert push_branch(work, None).returncode == 0
    _commit(work, "second")
    push_branch(work, None, dry_run=True, out=lines.append)
    assert "1 ahead, 0 behind origin/feat/x" in lines[-1]


def test_dry_run_says_when_remote_is_unknown_locally(
    work: Path, bare: Path, tmp_path: Path
) -> None:
    push_branch(work, None)
    other = tmp_path / "other"
    _git("clone", "-q", "-b", "feat/x", str(bare), str(other), cwd=tmp_path)
    _commit(other, "from elsewhere")
    _git("push", "-q", "origin", "feat/x", cwd=other)
    lines: list[str] = []
    assert push_branch(work, None, dry_run=True, out=lines.append).returncode == 0
    assert "commits: unknown" in lines[1]


def test_dry_run_new_branch_when_default_moved(
    work: Path, bare: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    _git("clone", "-q", str(bare), str(other), cwd=tmp_path)
    _commit(other, "trunk moved")
    _git("push", "-q", "origin", "trunk", cwd=other)
    lines: list[str] = []
    assert push_branch(work, None, dry_run=True, out=lines.append).returncode == 0
    assert "up to 1 new; trunk has moved to" in lines[1]
    assert "feature work" in lines[1] and "base" not in lines[1]


def test_never_forces(work: Path, bare: Path) -> None:
    push_branch(work, None)
    before = _heads(bare)
    _git("commit", "-q", "--amend", "-m", "rewritten", cwd=work)
    _git("config", "remote.origin.push", "+refs/heads/*:refs/heads/*", cwd=work)

    cp = push_branch(work, None)
    assert cp.returncode == 1 and "git push failed" in cp.stderr
    assert _heads(bare) == before


def test_pre_push_hook_still_runs(work: Path, bare: Path, tmp_path: Path) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text("#!/bin/sh\necho blocked-by-hook >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _git("config", "core.hooksPath", str(hooks), cwd=work)

    cp = push_branch(work, None)
    assert cp.returncode == 1 and "blocked-by-hook" in cp.stderr
    assert "feat/x" not in _heads(bare)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_hook_output_never_shows_the_token(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text(f"#!/bin/sh\nenv >&2\nexit {exit_code}\n", encoding="utf-8")
    hook.chmod(0o755)
    _git("config", "core.hooksPath", str(hooks), cwd=work)
    monkeypatch.setenv("GH_TOKEN", TOKEN)

    cp = push_branch(work, TOKEN)
    assert cp.returncode == exit_code
    assert "AUTHORIZATION: basic ***" in cp.stderr and "GH_TOKEN=***" in cp.stderr
    assert TOKEN not in cp.stderr
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert encoded not in cp.stderr


def test_success_shows_git_warnings(
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (hooks / "pre-push").chmod(0o644)
    _git("config", "core.hooksPath", str(hooks), cwd=work)
    monkeypatch.setattr("repo_scaffold.cli._token_for_auth_path", lambda _p: "")

    assert main(["push", "--path", str(work)]) == 0
    captured = capsys.readouterr()
    assert "hook was ignored" in captured.err
    assert "Pushed feat/x" in captured.out


def test_inherited_repo_variables_are_ignored(
    work: Path, bare: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoy = tmp_path / "decoy"
    _git("clone", "-q", str(bare), str(decoy), cwd=tmp_path)
    _git("switch", "-q", "-c", "feat/decoy", cwd=decoy)
    head = _git("rev-parse", "HEAD", cwd=work)
    for name, value in {
        "GIT_DIR": decoy / ".git",
        "GIT_WORK_TREE": work,
        "GIT_COMMON_DIR": decoy / ".git",
        "GIT_OBJECT_DIRECTORY": decoy / ".git" / "objects",
        "GIT_INDEX_FILE": decoy / ".git" / "index",
    }.items():
        monkeypatch.setenv(name, str(value))
    cp = push_branch(work, None)
    for name in push_ops._REPO_ENV:
        monkeypatch.delenv(name, raising=False)

    assert cp.returncode == 0, cp.stderr
    assert _heads(bare)["feat/x"] == head
    assert "feat/decoy" not in _heads(bare)


def test_bad_input_is_refused(work: Path, tmp_path: Path) -> None:
    assert push_branch(tmp_path / "missing", None).returncode == 2
    assert push_branch(tmp_path, None).returncode == 2
    (work / "sub").mkdir()
    assert "top folder" in push_branch(work / "sub", None).stderr
    assert "No local branch" in push_branch(work, None, branch="nope").stderr
    _git("switch", "-q", "--detach", cwd=work)
    assert "detached" in push_branch(work, None).stderr


def test_unsafe_remotes_are_refused_without_echoing_them(work: Path) -> None:
    url = f"https://x:{TOKEN}@github.com/o/r.git"
    _git("remote", "set-url", "origin", url, cwd=work)
    lines: list[str] = []
    cp = push_branch(work, None, out=lines.append)
    assert cp.returncode == 2
    assert TOKEN not in cp.stderr and lines == []


def test_second_push_url_is_refused(work: Path, bare: Path) -> None:
    for url in (str(bare), "https://github.com/someone/else.git"):
        _git("remote", "set-url", "--push", "--add", "origin", url, cwd=work)
    assert "exactly one push URL" in push_branch(work, None).stderr


def test_unreadable_remote_fails_before_pushing(
    work: Path, bare: Path, tmp_path: Path
) -> None:
    bare.rename(tmp_path / "gone.git")
    cp = push_branch(work, None)
    assert cp.returncode == 1 and "could not read o/r" in cp.stderr


def test_cli(
    work: Path,
    bare: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("repo_scaffold.cli._token_for_auth_path", lambda _p: TOKEN)
    assert main(["push", "--path", str(work), "--dry-run"]) == 0
    assert "feature work" in capsys.readouterr().out
    assert main(["push", "--path", str(work)]) == 0
    assert "Pushed feat/x to o/r" in capsys.readouterr().out
    assert main(["push", "--path", str(work), "--branch", "trunk"]) == 2
    assert "refusing to push 'trunk'" in capsys.readouterr().err
