"""RS#365: resolve the GitHub token per resource owner; .env never beats the caller."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_scaffold import cli, github_api
from repo_scaffold.cli import main

_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "github_token",
    "GH_PROJECT_TOKEN",
    "GITHUB_PROJECT_TOKEN",
    "github_project_token",
    "GH_TOKEN_ENKITHOTH",
    "GITHUB_TOKEN_ENKITHOTH",
    "GH_TOKEN_BLAIRG23",
    "GITHUB_TOKEN_BLAIRG23",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in _KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(github_api, "DOTENV_SEEDED_KEYS", set())
    monkeypatch.chdir(tmp_path)


def test_owner_token_keys() -> None:
    assert github_api.owner_token_keys("enkithoth") == (
        "GH_TOKEN_ENKITHOTH",
        "GITHUB_TOKEN_ENKITHOTH",
    )
    assert github_api.owner_token_keys("my-org.x") == (
        "GH_TOKEN_MY_ORG_X",
        "GITHUB_TOKEN_MY_ORG_X",
    )
    assert github_api.owner_token_keys(None) == ()
    assert github_api.owner_of("enkithoth/agents") == "enkithoth"
    assert github_api.owner_of("nope") is None


def test_resolve_token_order() -> None:
    env = {"GITHUB_TOKEN_ENKITHOTH": "ek", "GITHUB_TOKEN": "generic"}
    assert github_api.resolve_token(env, owner="enkithoth") == "ek"
    assert github_api.resolve_token(env, owner="blairg23") == "generic"
    assert (
        github_api.resolve_token({**env, "GH_TOKEN": "explicit"}, owner="enkithoth")
        == "explicit"
    )
    assert github_api.resolve_token({"GH_TOKEN": "  "}, owner=None) is None


def test_owner_token_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "ek")
    monkeypatch.setenv("GITHUB_TOKEN_BLAIRG23", "bg")
    assert github_api.token_from_repo(tmp_path, owner="enkithoth") == "ek"
    assert github_api.token_from_repo(tmp_path, owner="blairg23") == "bg"


def test_env_gh_token_beats_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("GH_TOKEN=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "from-env")
    cli._seed_env_from_dotenv(tmp_path / ".env")
    assert github_api.token_from_repo(tmp_path, owner="enkithoth") == "from-env"


def test_owner_token_beats_dotenv_gh_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("GH_TOKEN=other-owner\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "ek")
    cli._seed_env_from_dotenv(tmp_path / ".env")
    assert github_api.token_from_repo(tmp_path, owner="enkithoth") == "ek"


def test_dotenv_still_used_when_nothing_else(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("GH_TOKEN=dot\n", encoding="utf-8")
    assert github_api.token_from_repo(tmp_path, owner="enkithoth") == "dot"


def test_issue_comment_uses_owner_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    seen: dict[str, str] = {}

    def fake_comment(repo: str, number: int, body: str, token: str) -> object:
        seen["token"] = token
        return subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"html_url": "https://x/1"}', stderr=""
        )

    monkeypatch.setattr("repo_scaffold.cli.issue_comment", fake_comment)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "ek")
    monkeypatch.setenv("GITHUB_TOKEN_BLAIRG23", "bg")
    rc = main(
        [
            "issue",
            "comment",
            "--repo",
            "enkithoth/agents",
            "--issue-number",
            "33",
            "--body",
            "PRIVATE-BODY-TEXT",
        ]
    )
    assert rc == 0
    assert seen["token"] == "ek"


def test_missing_owner_token_stops_with_fix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called = []
    monkeypatch.setattr(
        "repo_scaffold.cli.issue_comment", lambda *a, **k: called.append(a)
    )
    monkeypatch.setenv("GITHUB_TOKEN_BLAIRG23", "bg")
    rc = main(
        [
            "issue",
            "comment",
            "--repo",
            "enkithoth/agents",
            "--issue-number",
            "33",
            "--body",
            "hi",
        ]
    )
    assert rc == 2
    assert called == []
    err = capsys.readouterr().err
    assert "no GitHub token for owner enkithoth" in err
    assert 'GH_TOKEN="$GITHUB_TOKEN_ENKITHOTH" rs issue comment ...' in err
    assert "PRIVATE-BODY-TEXT" not in err
    assert "bg" not in err


# --- RS#365 follow-up: backlog_ops (issue view, backlog/project commands) ---

def test_backlog_ensure_auth_accepts_owner_token_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_scaffold import backlog_ops

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "ghp_fake_owner_token")
    backlog_ops._ensure_gh_auth(tmp_path)  # must not raise "Authenticate first"


def test_backlog_ensure_auth_still_refuses_without_any_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_scaffold import backlog_ops

    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="Authenticate first"):
        backlog_ops._ensure_gh_auth(tmp_path)


def test_backlog_run_gh_uses_the_repo_owners_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_scaffold import backlog_ops

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "tok-enk")
    monkeypatch.setenv("GITHUB_TOKEN_BLAIRG23", "tok-blair")
    seen: list[str] = []

    def fake_rest(method, path, token, *a, **kw):
        seen.append(token)
        return {"number": 88}

    monkeypatch.setattr(backlog_ops, "rest", fake_rest)
    monkeypatch.setattr(backlog_ops, "rest_paginated", lambda *a, **kw: [])
    backlog_ops._run_gh(tmp_path, ["api", "/repos/enkithoth/agents/issues/88"])
    backlog_ops._run_gh(tmp_path, ["api", "/repos/blairg23/repo-scaffold/issues/365"])
    assert seen == ["tok-enk", "tok-blair"]


def test_backlog_run_gh_names_missing_owner_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_scaffold import backlog_ops

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", "tok-enk")
    cp = backlog_ops._run_gh(tmp_path, ["api", "/repos/someoneelse/x/issues/1"])
    assert cp.returncode == 1
    assert "GITHUB_TOKEN_SOMEONEELSE" in cp.stderr


@pytest.mark.parametrize(
    "args,owner",
    [
        (["api", "/repos/enkithoth/agents/issues/1"], "enkithoth"),
        (["api", "--paginate", "repos/blairg23/repo-scaffold/labels?per_page=100"], "blairg23"),
        (["api", "/orgs/acme/projects"], "acme"),
        (["api", "/user"], None),
    ],
)
def test_owner_from_endpoint(args: list[str], owner: str | None) -> None:
    from repo_scaffold import backlog_ops

    assert backlog_ops._owner_from_endpoint(args) == owner
