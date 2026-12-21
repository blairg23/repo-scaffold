from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Mapping

import pytest

import repo_scaffold.backlog_ops as backlog_ops
from repo_scaffold.cli import main
from repo_scaffold.project_access import (
    HttpResponse,
    ProjectAccessResult,
    check_project_access,
    is_valid_owner,
)

API = "https://api.github.com"


class FakeHttp:
    """Route (method, url) to canned responses; record every call."""

    def __init__(self, routes: dict[tuple[str, str], HttpResponse]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, method: str, url: str, token: str, data: object) -> HttpResponse:
        self.calls.append((method, url, data))
        key = (method, url)
        if key not in self.routes:
            raise AssertionError(f"unexpected request: {method} {url}")
        return self.routes[key]


def _user(headers: Mapping[str, str] | None = None) -> HttpResponse:
    return 200, dict(headers or {}), json.dumps({"login": "blairg23"})


def _owner(kind: str) -> HttpResponse:
    return 200, {}, json.dumps({"login": "enkithoth", "type": kind})


def _gql_project(root: str, can_update: bool) -> HttpResponse:
    return (
        200,
        {},
        json.dumps(
            {
                "data": {
                    root: {
                        "projectV2": {"title": "Roadmap", "viewerCanUpdate": can_update}
                    }
                }
            }
        ),
    )


def _assert_read_only(http: FakeHttp) -> None:
    for method, url, data in http.calls:
        if method == "GET":
            continue
        assert method == "POST" and url == f"{API}/graphql"
        assert isinstance(data, dict)
        assert "mutation" not in str(data["query"])


# ---- classic tokens -------------------------------------------------------


def test_classic_with_project_scope_passes() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user({"x-oauth-scopes": "repo, project"}),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
        }
    )
    res = check_project_access("ghp_x", "enkithoth", http=http)
    assert res.ok and res.write_verified
    assert res.token_kind == "classic"
    assert "`project` scope" in res.message
    _assert_read_only(http)


@pytest.mark.parametrize("scopes", ["repo, read:project", "repo", ""])
def test_classic_without_project_scope_fails(scopes: str) -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user({"x-oauth-scopes": scopes}),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
        }
    )
    res = check_project_access("ghp_x", "enkithoth", http=http)
    assert not res.ok
    assert "'blairg23' (classic)" in res.message
    assert "organization 'enkithoth'" in res.message
    assert "classic token scope `project`" in res.message
    assert "gh auth" not in res.message
    assert "GH_TOKEN/GITHUB_TOKEN" in res.message
    assert "https://github.com/settings/tokens" in res.message
    assert "Nothing was created." in res.message
    _assert_read_only(http)


def test_classic_project_number_viewer_cannot_update_fails() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user({"x-oauth-scopes": "project"}),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
            ("POST", f"{API}/graphql"): _gql_project("organization", False),
        }
    )
    res = check_project_access("ghp_x", "enkithoth", project_number=3, http=http)
    assert not res.ok
    assert "viewerCanUpdate=false" in res.message
    assert "Write (or Admin) role on project #3" in res.message
    _assert_read_only(http)


# ---- fine-grained tokens --------------------------------------------------


def test_fine_grained_org_read_ok_passes_but_write_unverified() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user(),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
            ("GET", f"{API}/orgs/enkithoth/projectsV2?per_page=1"): (200, {}, "[]"),
        }
    )
    res = check_project_access("github_pat_x", "enkithoth", http=http)
    assert res.ok
    assert not res.write_verified
    assert res.token_kind == "fine-grained PAT"
    assert "write is unverified" in res.message
    _assert_read_only(http)


def test_fine_grained_org_existing_project_can_update_verifies_write() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user(),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
            ("GET", f"{API}/orgs/enkithoth/projectsV2?per_page=1"): (200, {}, "[]"),
            ("POST", f"{API}/graphql"): _gql_project("organization", True),
        }
    )
    res = check_project_access("github_pat_x", "enkithoth", project_number=1, http=http)
    assert res.ok and res.write_verified
    assert "viewerCanUpdate=true" in res.message
    _assert_read_only(http)


@pytest.mark.parametrize("status", [403, 404])
def test_fine_grained_org_without_projects_permission_fails(status: int) -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user(),
            ("GET", f"{API}/users/enkithoth"): _owner("Organization"),
            ("GET", f"{API}/orgs/enkithoth/projectsV2?per_page=1"): (
                status,
                {"x-accepted-github-permissions": "organization_projects=read"},
                '{"message":"Not Found"}',
            ),
        }
    )
    res = check_project_access("github_pat_x", "enkithoth", http=http)
    assert not res.ok
    msg = res.message
    assert "token for 'blairg23' (fine-grained PAT)" in msg
    assert "organization 'enkithoth'" in msg
    assert '"Projects: Read and write"' in msg
    assert f"HTTP {status}" in msg
    assert "organization_projects=read" in msg
    assert "FORBIDDEN" not in msg
    _assert_read_only(http)


def test_fine_grained_user_owner_fails_with_classic_hint() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user(),
            ("GET", f"{API}/users/enkithoth"): _owner("User"),
        }
    )
    res = check_project_access("github_pat_x", "enkithoth", http=http)
    assert not res.ok
    assert "user 'enkithoth'" in res.message
    assert "classic PAT with the `project` scope" in res.message
    assert "user-owned projects" in res.message


def test_app_token_kind_label() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user(),
            ("GET", f"{API}/users/enkithoth"): _owner("User"),
        }
    )
    assert check_project_access("ghs_x", "enkithoth", http=http).token_kind == (
        "GitHub App token"
    )


def test_project_not_visible_fails() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user({"x-oauth-scopes": "project"}),
            ("GET", f"{API}/users/enkithoth"): _owner("User"),
            ("POST", f"{API}/graphql"): (
                200,
                {},
                json.dumps(
                    {
                        "data": {"user": {"projectV2": None}},
                        "errors": [{"message": "Could not resolve to a ProjectV2"}],
                    }
                ),
            ),
        }
    )
    res = check_project_access("ghp_x", "enkithoth", project_number=9, http=http)
    assert not res.ok
    assert "Could not resolve to a ProjectV2" in res.message


def test_bad_token_fails() -> None:
    http = FakeHttp({("GET", f"{API}/user"): (401, {}, '{"message":"Bad"}')})
    res = check_project_access("ghp_x", "enkithoth", http=http)
    assert not res.ok
    assert "HTTP 401" in res.message


def test_unknown_owner_fails() -> None:
    http = FakeHttp(
        {
            ("GET", f"{API}/user"): _user({"x-oauth-scopes": "project"}),
            ("GET", f"{API}/users/nope"): (404, {}, "{}"),
        }
    )
    res = check_project_access("ghp_x", "nope", http=http)
    assert not res.ok
    assert "GET /users/nope returned HTTP 404" in res.message


@pytest.mark.parametrize(
    "owner",
    ["enkithoth", "a", "Blair-G23", "a1-b2-c3", "x" * 39],
)
def test_valid_owner_slugs(owner: str) -> None:
    assert is_valid_owner(owner)


@pytest.mark.parametrize(
    "owner",
    [
        "",
        "-lead",
        "trail-",
        "dou--ble",
        "x" * 40,
        "has space",
        "a/b",
        "../orgs",
        "acme?per_page=1",
        "under_score",
        "dot.ted",
        "ünï",
    ],
)
def test_invalid_owner_rejected_before_any_request(owner: str) -> None:
    http = FakeHttp({})
    res = check_project_access("ghp_x", owner, project_number=3, http=http)
    assert not res.ok
    assert "is not a valid GitHub owner" in res.message
    assert http.calls == []


def test_scope_hint_missing_scope_has_no_gh_cli() -> None:
    hint = backlog_ops._project_scope_hint("missing required token scopes: project")
    assert "gh auth" not in hint
    assert "GH_TOKEN/GITHUB_TOKEN" in hint


# ---- wiring: apply_backlog / CLI ------------------------------------------

_DENIED = ProjectAccessResult(
    ok=False,
    login="blairg23",
    token_kind="fine-grained PAT",
    owner="enkithoth",
    owner_type="Organization",
    message=(
        "GitHub Projects preflight failed: token for 'blairg23' (fine-grained PAT) "
        "cannot create/edit Projects v2 owned by organization 'enkithoth'.\n"
        'Missing: Organization permissions → "Projects: Read and write"'
    ),
)


def test_apply_backlog_preflight_denied_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    backlog_file = repo_dir / "backlog.json"
    backlog_file.write_text(
        json.dumps({"epics": [{"key": "E", "title": "Epic", "tickets": []}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_TOKEN", "github_pat_test")
    monkeypatch.setattr(backlog_ops, "token_from_repo", lambda _d, *_a, **_k: "github_pat_test")
    monkeypatch.setattr(backlog_ops, "check_project_access", lambda *a, **k: _DENIED)
    calls: list[list[str]] = []

    def _fake_run_gh(_d: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args == ["api", "/user"]:
            return subprocess.CompletedProcess([], 0, '{"login":"blairg23"}', "")
        raise AssertionError(f"must not run before preflight: {args}")

    monkeypatch.setattr(backlog_ops, "_run_gh", _fake_run_gh)

    with pytest.raises(RuntimeError, match="Projects: Read and write"):
        backlog_ops.apply_backlog(
            repo_dir=repo_dir,
            repo="enkithoth/o14y",
            backlog_file=backlog_file,
            dry_run=False,
            project_title="o14y Roadmap",
            out=lambda _: None,
            err=lambda _: None,
        )
    assert calls == [["api", "/user"]]


def test_apply_backlog_without_project_skips_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    backlog_file = repo_dir / "backlog.json"
    backlog_file.write_text(json.dumps({"epics": []}), encoding="utf-8")
    monkeypatch.setattr(backlog_ops, "_ensure_gh_auth", lambda _d: None)

    def _boom(*_a: object, **_k: object) -> ProjectAccessResult:
        raise AssertionError("preflight must not run without a project")

    monkeypatch.setattr(backlog_ops, "check_project_access", _boom)

    def _fake_run_gh(_d: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args == ["api", "/user"]:
            return subprocess.CompletedProcess([], 0, '{"login":"octocat"}', "")
        return subprocess.CompletedProcess([], 0, "[]", "")

    monkeypatch.setattr(backlog_ops, "_run_gh", _fake_run_gh)
    summary = backlog_ops.apply_backlog(
        repo_dir=repo_dir,
        repo="acme/repo",
        backlog_file=backlog_file,
        dry_run=True,
        out=lambda _: None,
    )
    assert summary.failures == 0


def test_cli_auth_check_reports_preflight_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setenv("GH_TOKEN", "github_pat_test")
    monkeypatch.setattr(backlog_ops, "token_from_repo", lambda _d, *_a, **_k: "github_pat_test")
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_authenticated_login", lambda _: "blairg23"
    )
    monkeypatch.setattr(backlog_ops, "check_project_access", lambda *a, **k: _DENIED)

    def _target(**_: object) -> str:
        raise AssertionError("target lookup must not run after a failed preflight")

    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_project_target_for_auth_check", _target
    )

    rc = main(
        [
            "apply",
            "backlog",
            "enkithoth/o14y",
            "--path",
            str(repo_dir),
            "--with-project",
            "--auth-check",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "GitHub auth OK" not in captured.out
    assert "token for 'blairg23' (fine-grained PAT)" in captured.err
    assert "Projects: Read and write" in captured.err


def test_cli_auth_check_prints_permission_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setenv("GH_TOKEN", "ghp_test")
    monkeypatch.setattr(backlog_ops, "token_from_repo", lambda _d, *_a, **_k: "ghp_test")
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_authenticated_login", lambda _: "octocat"
    )
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_project_target_for_auth_check",
        lambda **_: "acme/repo Roadmap (will be created)",
    )
    rc = main(
        [
            "apply",
            "backlog",
            "acme/repo",
            "--path",
            str(repo_dir),
            "--with-project",
            "--auth-check",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "GitHub auth OK: octocat" in out
    assert "GitHub Projects permission OK: organization 'acme'" in out
    assert "GitHub project access OK: acme/repo Roadmap (will be created)" in out


def test_scope_hint_translates_raw_forbidden() -> None:
    raw = "FORBIDDEN: Resource not accessible by personal access token"
    hint = backlog_ops._project_scope_hint(raw)
    assert raw in hint
    assert '"Projects: Read and write"' in hint
    assert "`project` scope" in hint
