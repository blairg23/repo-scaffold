"""Check-run reads on enkithoth use GITHUB_TOKEN_CHECKS_READ, and nothing else does (#440)."""

from __future__ import annotations

import json
from typing import Any

import pytest

import repo_scaffold.github_api as github_api
from repo_scaffold.approval_ops import (
    API_ERROR,
    HEAD_MOVED,
    NOT_SUCCESS,
    WRONG_APP,
    verify_approval,
)
from test_verify_approval import (
    CHECKS_TOKEN,
    HEAD,
    OTHER_APP,
    PR,
    PULL,
    REPO,
    RUNS,
    STALE,
    TOKEN,
    _cp,
    _fake,
    _page,
    _run,
)

ENV = github_api.CHECKS_READ_TOKEN_ENV


def _secrets_absent(text: str) -> None:
    assert TOKEN not in text and CHECKS_TOKEN not in text


# --- token routing ------------------------------------------------------------------


def test_owner_match_is_case_insensitive() -> None:
    assert github_api.uses_checks_read_token("enkithoth/agents")
    assert github_api.uses_checks_read_token("EnkiThoth/o14y")
    assert not github_api.uses_checks_read_token("blairg23/repo-scaffold")
    assert not github_api.uses_checks_read_token("enkithoth-evil/agents")


def test_pr_head_uses_normal_token_and_checks_use_app_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FakeRest asserts the token per endpoint: TOKEN for /pulls, CHECKS_TOKEN for /check-runs.
    fake = _fake(monkeypatch, [_page([_run(7)])])
    assert verify_approval(REPO, PR, TOKEN).ok
    assert [c[1] for c in fake.calls] == [PULL, f"{RUNS}&page=1"]


def test_missing_checks_token_refuses_and_names_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake(monkeypatch, [_page([_run(7)])])
    monkeypatch.delenv(ENV)
    result = verify_approval(REPO, PR, TOKEN)
    assert not result.ok and result.reason == API_ERROR
    assert f"{ENV} is not set" in result.detail
    # No fallback: the PAT never reads check runs.
    assert [c[1] for c in fake.calls] == [PULL]


@pytest.mark.parametrize(
    ("rc", "needle"),
    [(401, "rejected (expired or revoked?)"), (403, "refused (not installed")],
)
def test_expired_or_refused_checks_token_refuses(
    monkeypatch: pytest.MonkeyPatch, rc: int, needle: str
) -> None:
    _fake(monkeypatch, [_cp('{"message": "Bad credentials"}', rc=rc)])
    result = verify_approval(REPO, PR, TOKEN)
    assert not result.ok and result.reason == API_ERROR
    assert f"{ENV} was {needle}" in result.detail
    _secrets_absent(result.line())


# --- the four approval rules still hold on the token path ----------------------------


def test_token_path_query_asks_rook_approved_with_filter_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake(monkeypatch, [_page([_run(7)])])
    verify_approval(REPO, PR, TOKEN)
    endpoint = fake.calls[1][1]
    assert f"/commits/{HEAD}/check-runs?" in endpoint
    assert "check_name=rook-approved" in endpoint and "filter=all" in endpoint


@pytest.mark.parametrize(
    ("runs", "sha", "reason"),
    [
        ([_run(7, app=OTHER_APP)], None, WRONG_APP),
        ([_run(7, conclusion="failure")], None, NOT_SUCCESS),
        ([_run(7)], STALE, HEAD_MOVED),
    ],
)
def test_token_path_keeps_app_success_and_head_rules(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[dict[str, object]],
    sha: str | None,
    reason: str,
) -> None:
    _fake(monkeypatch, [_page(runs)])
    result = verify_approval(REPO, PR, TOKEN, sha=sha)
    assert not result.ok and result.reason == reason


def test_other_owner_keeps_normal_token_even_when_checks_token_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def rest(method: str, endpoint: str, token: str, data: object = None) -> Any:
        seen.append((endpoint, token))
        return _cp({"total_count": 0, "check_runs": []})

    monkeypatch.setattr(github_api, "rest", rest)
    monkeypatch.setenv(ENV, CHECKS_TOKEN)
    github_api.checks_rest("blairg23/repo-scaffold", "/repos/x/check-runs", TOKEN)
    assert seen == [("/repos/x/check-runs", TOKEN)]


# --- rs pr checks -----------------------------------------------------------------

CHECKS = f"/repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"


def test_pr_checks_reads_real_checks_on_enkithoth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {"id": 1, "name": "lint", "status": "completed", "conclusion": "failure"},
        {"id": 2, "name": "lint", "status": "completed", "conclusion": "success"},
    ]
    _fake(
        monkeypatch,
        extra={("GET", CHECKS): _cp({"total_count": 2, "check_runs": runs})},
    )
    cp = github_api.pr_checks(REPO, PR, TOKEN)
    assert cp.returncode == 0 and json.loads(cp.stdout) == [runs[1]]


def test_pr_checks_on_enkithoth_never_falls_back_on_403(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _fake(
        monkeypatch, extra={("GET", CHECKS): _cp('{"message": "nope"}', rc=403)}
    )
    cp = github_api.pr_checks(REPO, PR, TOKEN)
    assert cp.returncode == 403 and f"{ENV} was refused" in cp.stderr
    assert not any("/actions/runs" in c[1] for c in fake.calls)
    _secrets_absent(cp.stderr + capsys.readouterr().err)


def test_pr_checks_missing_token_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch)
    monkeypatch.delenv(ENV)
    cp = github_api.pr_checks(REPO, PR, TOKEN)
    assert cp.returncode != 0 and f"{ENV} is not set" in cp.stderr
    assert [c[1] for c in fake.calls] == [PULL]


def test_pr_checks_refuses_more_than_one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [
        {"id": i, "name": f"c{i}", "status": "completed", "conclusion": "success"}
        for i in range(100)
    ]
    _fake(
        monkeypatch,
        extra={("GET", CHECKS): _cp({"total_count": 101, "check_runs": runs})},
    )
    cp = github_api.pr_checks(REPO, PR, TOKEN)
    assert cp.returncode != 0 and "more than one page" in cp.stderr


# --- one repo of an owner that otherwise uses the normal token (#450) ----------------

CLAN = "blairg23/gemmerclan"
CLAN_ENV = "GITHUB_TOKEN_CHECKS_READ_BLAIRG23"
CLAN_TOKEN = "ghs_FAKE_clan_checks"


def _clan_rest(
    monkeypatch: pytest.MonkeyPatch, check_rc: int = 0
) -> list[tuple[str, str]]:
    """Fake GitHub for CLAN; returns the (endpoint, token) calls."""
    seen: list[tuple[str, str]] = []

    def rest(method: str, endpoint: str, token: str, data: object = None) -> Any:
        seen.append((endpoint, token))
        if endpoint.endswith(f"/pulls/{PR}"):
            return _cp({"head": {"sha": HEAD}})
        if "/annotations" in endpoint:
            return _cp([{"annotation_level": "notice", "path": "a", "message": "m"}])
        if check_rc:
            return _cp('{"message": "nope"}', rc=check_rc)
        return _cp({"total_count": 1, "check_runs": [_run(7)]})

    monkeypatch.setattr(github_api, "rest", rest)
    monkeypatch.setattr(
        github_api, "rest_paginated", lambda url, token: rest("GET", url, token)
    )
    monkeypatch.setenv(ENV, CHECKS_TOKEN)  # enkithoth's token must never be used here
    monkeypatch.setenv(CLAN_ENV, CLAN_TOKEN)
    return seen


def _tokens(seen: list[tuple[str, str]]) -> set[tuple[bool, str]]:
    return {("/check-runs" in endpoint, token) for endpoint, token in seen}


def test_gemmerclan_is_matched_on_the_repo_not_the_owner() -> None:
    assert github_api.checks_read_token_env(CLAN) == CLAN_ENV
    assert github_api.checks_read_token_env("BlairG23/GemmerClan") == CLAN_ENV
    assert github_api.checks_read_token_env("enkithoth/gemmerclan") == ENV
    for other in (
        "blairg23/repo-scaffold",
        "blairg23/gemmerclan-two",
        "someone/gemmerclan",
        "blairg23",
        "",
    ):
        assert github_api.checks_read_token_env(other) is None


def test_gemmerclan_checks_approval_and_annotations_use_its_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for read in (
        lambda: verify_approval(CLAN, PR, TOKEN).ok,
        lambda: github_api.pr_checks(CLAN, PR, TOKEN).returncode == 0,
        lambda: len(json.loads(github_api.pr_annotations(CLAN, PR, TOKEN).stdout)) == 1,
    ):
        seen = _clan_rest(monkeypatch)
        assert read()
        assert _tokens(seen) == {(False, TOKEN), (True, CLAN_TOKEN)}


def test_gemmerclan_missing_token_refuses_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _clan_rest(monkeypatch)
    monkeypatch.delenv(CLAN_ENV)
    result = verify_approval(CLAN, PR, TOKEN)
    assert not result.ok and result.reason == API_ERROR
    assert f"{CLAN_ENV} is not set" in result.detail and CLAN in result.detail
    cp = github_api.pr_checks(CLAN, PR, TOKEN)
    assert cp.returncode != 0 and f"{CLAN_ENV} is not set" in cp.stderr
    assert _tokens(seen) == {(False, TOKEN)}


@pytest.mark.parametrize("rc", [401, 403])
def test_gemmerclan_refused_token_names_its_variable_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, rc: int
) -> None:
    seen = _clan_rest(monkeypatch, check_rc=rc)
    cp = github_api.pr_checks(CLAN, PR, TOKEN)
    assert cp.returncode == rc and f"{CLAN_ENV} was re" in cp.stderr
    assert not any("/actions/runs" in endpoint for endpoint, _ in seen)
    assert CLAN_TOKEN not in cp.stderr and TOKEN not in cp.stderr
