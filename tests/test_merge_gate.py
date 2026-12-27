"""rs pr merge refuses unless CI is green and check-sop passes at the approved head (#434)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

import repo_scaffold.cli as cli
import repo_scaffold.github_api as github_api
from repo_scaffold.merge_gate import evaluate_ci, evaluate_sop, parse_json_list
from test_verify_approval import (  # noqa: F401  (cli_env is a fixture)
    HEAD,
    MERGE,
    PR,
    REPO,
    TOKEN,
    _cp,
    _fake,
    _merge,
    _page,
    _run,
    cli_env,
)


def _check(
    name: str, status: str = "completed", conclusion: str | None = "success"
) -> dict[str, object]:
    return {"name": name, "status": status, "conclusion": conclusion}


def _thread(tid: str, missing: list[str] | None = None) -> dict[str, object]:
    missing = missing or []
    return {"thread_id": tid, "compliant": not missing, "missing": missing}


# --- evaluate_ci ------------------------------------------------------------------


def test_ci_green_when_every_run_passed() -> None:
    runs = [
        _check("lint"),
        _check("docs", conclusion="skipped"),
        _check("x", conclusion="neutral"),
    ]
    result = evaluate_ci(runs, HEAD)
    assert result.ok and result.line("CI") == "CI: ok"


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (_check("lint", conclusion="failure"), "lint concluded failure"),
        (_check("lint", conclusion="cancelled"), "lint concluded cancelled"),
        (_check("lint", status="in_progress", conclusion=None), "lint is in_progress"),
        (_check("lint", status="queued", conclusion=None), "lint is queued"),
    ],
)
def test_ci_refuses_red_or_unfinished(run: dict[str, object], reason: str) -> None:
    result = evaluate_ci([_check("ok"), run], HEAD)
    assert not result.ok
    assert result.reasons == (reason,)
    assert result.line("CI").startswith("refused: CI: ")


def test_ci_refuses_when_nothing_ran() -> None:
    result = evaluate_ci([], HEAD)
    assert not result.ok and result.reasons == (f"no CI ran at {HEAD[:12]}",)


def test_ci_ignores_rook_approved_both_ways() -> None:
    # rook-approved is App-pinned in approval_ops; CI never counts it.
    assert not evaluate_ci([_check("rook-approved")], HEAD).ok  # alone: no CI
    assert evaluate_ci(
        [_check("Rook-Approved", conclusion="failure"), _check("ci")], HEAD
    ).ok


def test_ci_refuses_bad_shape() -> None:
    assert not evaluate_ci(["nope"], HEAD).ok


# --- evaluate_sop -----------------------------------------------------------------


def test_sop_ok_with_no_threads_or_all_compliant() -> None:
    assert evaluate_sop([]).ok
    assert evaluate_sop([_thread("T1"), _thread("T2")]).ok


def test_sop_refuses_any_open_thread() -> None:
    result = evaluate_sop([_thread("T1"), _thread("T2", ["reply", "resolved"])])
    assert not result.ok
    assert result.reasons == ("thread T2 missing reply, resolved",)


def test_sop_refuses_bad_shape() -> None:
    assert not evaluate_sop([1]).ok


def test_parse_json_list() -> None:
    assert parse_json_list("[1]") == [1]
    assert parse_json_list("{}") is None
    assert parse_json_list("<html>") is None


# --- rs pr merge wiring -------------------------------------------------------------


def _stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ci: Any = None,
    sop: Any = None,
) -> dict[str, list[tuple[object, ...]]]:
    seen: dict[str, list[tuple[object, ...]]] = {"ci": [], "sop": []}

    def _ci(repo: str, sha: str, token: str) -> subprocess.CompletedProcess[str]:
        seen["ci"].append((repo, sha))
        return ci if ci is not None else _cp([_check("ci")])

    def _sop(
        owner: str, repo: str, number: int, token: str
    ) -> subprocess.CompletedProcess[str]:
        seen["sop"].append((owner, repo, number))
        return sop if sop is not None else _cp([])

    monkeypatch.setattr(cli, "commit_checks", _ci)
    monkeypatch.setattr(cli, "pr_check_sop", _sop)
    return seen


def _merge_fake(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True, "message": "Pull Request merged"})},
    )


def _puts(fake: Any) -> int:
    return [c[0] for c in fake.calls].count("PUT")


@pytest.mark.usefixtures("cli_env")
def test_merge_checks_ci_and_sop_at_approved_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _stub(monkeypatch)
    fake = _merge_fake(monkeypatch)
    assert _merge() == 0
    owner, _, name = REPO.partition("/")
    assert seen == {"ci": [(REPO, HEAD)], "sop": [(owner, name, PR)]}
    assert _puts(fake) == 1
    out = capsys.readouterr().out
    assert f"CI at {HEAD[:12]}: ok" in out and "check-sop: ok" in out


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    ("runs", "needle"),
    [
        ([_check("lint", conclusion="failure")], "lint concluded failure"),
        (
            [_check("lint", status="in_progress", conclusion=None)],
            "lint is in_progress",
        ),
        ([], "no CI ran at"),
    ],
)
def test_merge_refuses_unless_ci_green(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runs: list[dict[str, object]],
    needle: str,
) -> None:
    seen = _stub(monkeypatch, ci=_cp(runs))
    fake = _merge_fake(monkeypatch)
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith(f"merge refused: CI at {HEAD[:12]}: ") and needle in err
    assert seen["sop"] == []
    assert _puts(fake) == 0


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize("cp", [_cp("", rc=1, stderr="HTTP 500: boom"), _cp("<html>")])
def test_merge_refuses_when_ci_unreadable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cp: Any
) -> None:
    _stub(monkeypatch, ci=cp)
    fake = _merge_fake(monkeypatch)
    assert _merge() == 1
    assert capsys.readouterr().err.startswith("merge refused: CI: ")
    assert _puts(fake) == 0


@pytest.mark.usefixtures("cli_env")
def test_merge_refuses_on_open_review_thread(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub(monkeypatch, sop=_cp([_thread("T1"), _thread("T9", ["reaction(+1)"])]))
    fake = _merge_fake(monkeypatch)
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith("merge refused: check-sop: ")
    assert "thread T9 missing reaction(+1)" in err
    assert TOKEN not in err
    assert _puts(fake) == 0


@pytest.mark.usefixtures("cli_env")
def test_merge_refuses_when_sop_unreadable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub(monkeypatch, sop=_cp("", rc=1, stderr="graphql down"))
    fake = _merge_fake(monkeypatch)
    assert _merge() == 1
    assert capsys.readouterr().err == "merge refused: check-sop: graphql down\n"
    assert _puts(fake) == 0


@pytest.mark.usefixtures("cli_env")
def test_merge_without_approval_never_reads_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _stub(monkeypatch)
    fake = _fake(monkeypatch, [_page([])])
    assert _merge() == 1
    assert seen == {"ci": [], "sop": []}
    assert _puts(fake) == 0


# --- commit_checks (real function, faked REST) -------------------------------------


def test_commit_checks_keeps_latest_run_per_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {"id": 1, "name": "lint", "status": "completed", "conclusion": "failure"},
        {"id": 2, "name": "lint", "status": "completed", "conclusion": "success"},
    ]
    endpoint = f"/repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"
    _fake(monkeypatch, extra={("GET", endpoint): _cp({"check_runs": runs})})
    cp = github_api.commit_checks(REPO, HEAD, TOKEN)
    assert cp.returncode == 0
    assert json.loads(cp.stdout) == [runs[1]]


@pytest.mark.usefixtures("cli_env")
def test_merge_gate_refuses_more_than_one_page_of_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The real commit_checks feeds the gate: 101 runs on a 100-run page must refuse,
    # not judge the first 100 (Codex on #439; guard from #440).
    runs = [
        {"id": i, "name": f"c{i}", "status": "completed", "conclusion": "success"}
        for i in range(100)
    ]
    endpoint = f"/repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={
            ("GET", endpoint): _cp({"total_count": 101, "check_runs": runs}),
            ("PUT", MERGE): _cp({"merged": True}),
        },
    )
    monkeypatch.setattr(cli, "commit_checks", github_api.commit_checks)
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith("merge refused: CI: ") and "more than one page" in err
    assert _puts(fake) == 0


@pytest.mark.usefixtures("cli_env")
def test_merge_gate_reads_real_ci_with_checks_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # End to end through commit_checks: green CI on the checks token merges.
    runs = [{"id": 1, "name": "lint", "status": "completed", "conclusion": "success"}]
    endpoint = f"/repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={
            ("GET", endpoint): _cp({"total_count": 1, "check_runs": runs}),
            ("PUT", MERGE): _cp({"merged": True}),
        },
    )
    monkeypatch.setattr(cli, "commit_checks", github_api.commit_checks)
    assert _merge() == 0
    assert _puts(fake) == 1
