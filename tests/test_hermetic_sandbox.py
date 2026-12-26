"""The suite's sandbox (#430): fails if tests/conftest.py's guard is removed."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from conftest import (
    enclosing_git_repo,
    real_git_dir,
    scrubbed_env_names,
    stray_credential_files,
)


def test_tmp_path_is_outside_every_git_repo(tmp_path: Path) -> None:
    assert enclosing_git_repo(tmp_path) is None
    cp = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert cp.returncode != 0  # git finds no repo above tmp_path


def test_home_and_git_config_are_sandboxed(tmp_path: Path) -> None:
    home = Path(os.environ["HOME"]).resolve()
    gitconfig = Path(os.environ["GIT_CONFIG_GLOBAL"]).resolve()
    assert os.environ.get("GIT_CONFIG_NOSYSTEM") == "1"
    assert gitconfig.parent == home
    root = Path(os.environ["GIT_CEILING_DIRECTORIES"]).resolve()
    assert root in home.parents and root in tmp_path.resolve().parents
    cp = subprocess.run(
        ["git", "config", "--global", "--show-origin", "user.email"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert str(gitconfig) in cp.stdout and "tests@example.invalid" in cp.stdout


def test_enclosing_git_repo_detects_a_repo(tmp_path: Path) -> None:
    (tmp_path / "r" / ".git").mkdir(parents=True)
    (tmp_path / "r" / "a" / "b").mkdir(parents=True)
    assert enclosing_git_repo(tmp_path / "r" / "a" / "b") == (tmp_path / "r").resolve()
    assert enclosing_git_repo(tmp_path) is None


def test_stray_credential_files_finds_lock_and_store(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    (repo / ".git").mkdir(parents=True)
    assert stray_credential_files([repo]) == []
    (repo / ".git" / ".git-credentials.lock").write_text("x", encoding="utf-8")
    (repo / ".git-credentials").write_text("x", encoding="utf-8")
    found = {p.name for p in stray_credential_files([repo])}
    assert found == {".git-credentials.lock", ".git-credentials"}


def test_repo_pointing_git_vars_and_github_tokens_are_cleared() -> None:
    # pytest_configure removed these before any test ran (#430, Rook).
    # Checked on the snapshot: some tests set GH_TOKEN themselves later.
    import conftest

    assert conftest.ENV_AFTER_SCRUB, "pytest_configure did not run the scrub"
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    ):
        assert name not in conftest.ENV_AFTER_SCRUB, name


def test_scrubbed_env_names_covers_git_local_vars_and_tokens() -> None:
    env = {
        "GIT_DIR": "/x/.git",
        "GIT_COMMON_DIR": "/x/.git",
        "GIT_WORK_TREE": "/x",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "store",
        "GH_TOKEN": "t",
        "GITHUB_TOKEN_ENKITHOTH": "t",
        "PATH": "/bin",
        "GIT_CONFIG_GLOBAL": "/sandbox/.gitconfig",
    }
    got = scrubbed_env_names(env)
    assert "PATH" not in got and "GIT_CONFIG_GLOBAL" not in got
    for name in (
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GH_TOKEN",
        "GITHUB_TOKEN_ENKITHOTH",
    ):
        assert name in got, name


def test_real_git_dir_follows_a_linked_worktree(tmp_path: Path) -> None:
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        ["git", "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"], check=True
    )
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(wt)],
        check=True,
    )
    assert (wt / ".git").is_file()
    common = real_git_dir(wt)
    assert common == (main / ".git").resolve()
    (common / ".git-credentials").write_text("x")
    assert stray_credential_files([common]) == [common / ".git-credentials"]
