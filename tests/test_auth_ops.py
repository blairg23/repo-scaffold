"""Tests for local git credential configuration."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from repo_scaffold.auth_ops import HELPER, HELPER_KEY, configure_auth
from repo_scaffold.cli import _token_for_auth_path, build_parser, main

TOKEN = "ghp_ExampleSecretValue0123456789abcd"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "checkout"
    d.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=d, check=True, capture_output=True)
    return d


def _helpers(repo: Path) -> list[str]:
    cp = subprocess.run(
        ["git", "config", "--get-all", HELPER_KEY],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    # Keep empty entries: the empty string is the reset marker that overrides the
    # system-level GCM helper, so filtering blanks would hide the thing under test.
    return cp.stdout.splitlines()


def test_is_idempotent(repo: Path) -> None:
    """Re-running must not accumulate helper entries."""
    configure_auth(TOKEN, path=repo)
    before = (repo / ".git" / "config").read_bytes()
    assert _helpers(repo) == ["", HELPER]
    configure_auth(TOKEN, path=repo)

    assert (repo / ".git" / "config").read_bytes() == before


def test_errors_when_not_a_git_repository(tmp_path: Path) -> None:
    cp = configure_auth(TOKEN, path=tmp_path)

    assert cp.returncode != 0
    assert "Not a git repository" in cp.stderr


def test_errors_without_a_token(repo: Path) -> None:
    cp = configure_auth("", path=repo)

    assert cp.returncode != 0
    assert _helpers(repo) == []


def test_auth_configure_is_a_recognised_top_level_command() -> None:
    """Regression: _normalize_argv rewrites unknown first args to `init`."""
    ns = build_parser().parse_args(["auth", "configure", "--path", "/tmp/x"])

    assert ns.mode == "auth"
    assert ns.auth_command == "configure"


def test_auth_configure_survives_argv_normalisation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real entry point, not just the parser, must route `auth` correctly."""
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _path, **_kw: TOKEN)

    assert main(["auth", "configure", "--path", str(repo)]) == 0
    assert _helpers(repo) == ["", HELPER]


def test_deprecated_workspace_alias_still_configures(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _path, **_kw: TOKEN)

    assert main(["workspace", "configure-auth", "--path", str(repo)]) == 0
    assert _helpers(repo) == ["", HELPER]


def test_deprecated_workspace_alias_warns(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _path, **_kw: TOKEN)

    with pytest.warns(DeprecationWarning, match="auth configure"):
        main(["workspace", "configure-auth", "--path", str(repo)])


def test_workspace_ops_no_longer_owns_the_implementation() -> None:
    """auth_ops must not route through the deprecated module (see #316)."""
    from repo_scaffold import workspace_ops

    assert workspace_ops.workspace_configure_auth is configure_auth


def test_linked_worktree_is_accepted(tmp_path: Path) -> None:
    """`git worktree add` makes .git a file, and those are the checkouts this serves."""
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "."], cwd=main_repo, check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=a",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(linked), "-b", "feature"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    assert (linked / ".git").is_file()  # the condition that used to be rejected

    cp = configure_auth(TOKEN, path=linked)

    assert cp.returncode == 0


def test_target_env_token_beats_ambient_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--path at another repo must not install the current checkout's PAT.

    token_from_repo seeds from os.environ and applies .env only via setdefault,
    so without an independent read the ambient token silently wins.
    """
    target = tmp_path / "repo_b"
    target.mkdir()
    (target / ".env").write_text("GH_TOKEN=ghp_target_repo_token\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "ghp_ambient_repo_a_token")

    assert _token_for_auth_path(target) == "ghp_target_repo_token"


def test_ambient_token_is_used_when_target_has_no_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo_c"
    target.mkdir()
    monkeypatch.setenv("GH_TOKEN", "ghp_ambient_only")

    assert _token_for_auth_path(target) == "ghp_ambient_only"
