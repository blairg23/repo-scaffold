"""rs app show (#444): read-only, trimmed, token never printed."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from repo_scaffold import app_ops, github_api
from repo_scaffold.cli import main

TOKEN = "github_pat_ExampleSecretValue0123456789abcdef"

APP = {
    "id": 5973496,
    "slug": "rook-meowy-review",
    "node_id": "X",
    "client_id": "Iv1.secretish",
    "name": "rook-meowy-review",
    "owner": {"login": "enkithoth", "id": 1, "email": "hidden@example.com"},
    "html_url": "https://github.com/apps/rook-meowy-review",
    "permissions": {"metadata": "read", "checks": "write", "pull_requests": "read"},
    "events": ["pull_request", "check_run"],
    "installations_count": 1,
}


def _cp(stdout: str = "", stderr: str = "", rc: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    def fake_rest(method, endpoint, token, data=None):
        seen.append((method, endpoint))
        assert token == TOKEN
        return _cp(json.dumps(APP))

    monkeypatch.setattr(github_api, "rest", fake_rest)
    return seen


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if "TOKEN" in key.upper():
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def test_show_trims_and_sorts(calls) -> None:
    cp = app_ops.app_show("rook-meowy-review", TOKEN)
    assert cp.returncode == 0
    data = json.loads(cp.stdout)
    assert set(data) == set(app_ops.FIELDS)
    assert data["owner"] == "enkithoth"
    assert list(data["permissions"]) == ["checks", "metadata", "pull_requests"]
    assert data["events"] == ["check_run", "pull_request"]
    assert "client_id" not in cp.stdout and "hidden@example.com" not in cp.stdout
    assert calls == [("GET", "/apps/rook-meowy-review")]


def test_expect_id(calls) -> None:
    assert app_ops.app_show("rook-meowy-review", TOKEN, expect_id=5973496).returncode == 0
    cp = app_ops.app_show("rook-meowy-review", TOKEN, expect_id=1)
    assert cp.returncode == 1
    assert "expected 1" in cp.stderr


@pytest.mark.parametrize(
    "slug", ["", "Rook", "a/b", "../x", "-x", "x-", "a b", "a?b=1", "x" * 101]
)
def test_bad_slug_never_calls_github(calls, slug: str) -> None:
    cp = app_ops.app_show(slug, TOKEN)
    assert cp.returncode == 2
    assert calls == []


@pytest.mark.parametrize(
    ("status", "body", "want"),
    [
        (401, {"message": f"Bad credentials {TOKEN}"}, "HTTP 401: Bad credentials ***"),
        (403, {"message": "Resource not accessible"}, "HTTP 403"),
        (404, {"message": "Not Found"}, "cannot see"),
    ],
)
def test_http_errors_are_one_line_and_scrubbed(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict, want: str
) -> None:
    monkeypatch.setattr(
        github_api,
        "rest",
        lambda *a, **k: _cp(stderr=json.dumps(body, indent=2), rc=status),
    )
    cp = app_ops.app_show("some-app", TOKEN)
    assert cp.returncode == 1
    assert want in cp.stderr
    assert TOKEN not in cp.stderr and "\n" not in cp.stderr


def test_network_error_is_scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        github_api, "rest", lambda *a, **k: _cp(stderr=f"<urlopen error {TOKEN}>", rc=1)
    )
    cp = app_ops.app_show("some-app", TOKEN)
    assert cp.returncode == 1 and "request failed" in cp.stderr
    assert TOKEN not in cp.stderr


@pytest.mark.parametrize(
    "body", ["not json", "[]", json.dumps({"slug": "some-app"}), json.dumps({**APP, "slug": "other"})]
)
def test_bad_bodies_fail(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    monkeypatch.setattr(github_api, "rest", lambda *a, **k: _cp(body))
    slug = "some-app" if "other" not in body else "rook-meowy-review"
    assert app_ops.app_show(slug, TOKEN).returncode == 1


def test_cli_text_uses_the_owner_token(
    calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", TOKEN)
    rc = main(["app", "show", "--slug", "rook-meowy-review", "--token-owner", "enkithoth"])
    out = capsys.readouterr()
    assert rc == 0
    assert "rook-meowy-review (id 5973496, owner enkithoth)" in out.out
    assert "  checks: write" in out.out
    assert TOKEN not in out.out + out.err


def test_cli_json(calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", TOKEN)
    rc = main(
        ["app", "show", "--slug", "rook-meowy-review", "--token-owner", "enkithoth",
         "--json", "--expect-id", "5973496"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == 5973496


def test_cli_without_token_exits_two(
    calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    _isolate(monkeypatch, tmp_path)
    rc = main(["app", "show", "--slug", "x", "--token-owner", "enkithoth"])
    assert rc == 2
    assert "GITHUB_TOKEN_ENKITHOTH" in capsys.readouterr().err
    assert calls == []


def test_cli_403_exits_one_without_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN_ENKITHOTH", TOKEN)
    monkeypatch.setattr(
        github_api, "rest",
        lambda *a, **k: _cp(stderr=json.dumps({"message": f"nope {TOKEN}"}), rc=403),
    )
    rc = main(["app", "show", "--slug", "x", "--token-owner", "enkithoth"])
    out = capsys.readouterr()
    assert rc == 1
    assert "HTTP 403" in out.err
    assert TOKEN not in out.out + out.err
