"""The suite's sandbox (#430): fails if tests/conftest.py's guard is removed."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from conftest import enclosing_git_repo, stray_credential_files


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
