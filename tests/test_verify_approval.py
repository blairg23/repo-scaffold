"""rs pr verify-approval + the rs pr merge approval gate (#417). All API calls mocked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import repo_scaffold.github_api as github_api
from repo_scaffold import approval_ops
from repo_scaffold.approval_ops import (
    API_ERROR,
    CONFIG_ERROR,
    HEAD_MOVED,
    IN_PROGRESS,
    MISSING,
    NOT_SUCCESS,
    WRONG_APP,
    verify_approval,
)
from repo_scaffold.cli import main
from repo_scaffold.project_config import (
    ProjectConfig,
    _parse_yaml_config,
    approval_app_ids,
    default_config,
    save_config,
)

REPO = "enkithoth/agents"
PR = 81
HEAD = "e16d9f4e59ffa1ec406400481ca64ba5a31b9ae4"
STALE = "5f04a4691dcfeac56ed54ad2333132200bfa8fca"
ROOK = 5973496
OTHER_APP = 15368
TOKEN = "tok-SECRET-do-not-print"
# enkithoth check-run reads use the read-only App token (#440); nothing else may.
CHECKS_TOKEN = "ghs-CHECKS-READ-do-not-print"
PULL = f"/repos/{REPO}/pulls/{PR}"
RUNS = (
    f"/repos/{REPO}/commits/{HEAD}/check-runs"
    "?check_name=rook-approved&filter=all&per_page=100"
)
MERGE = f"/repos/{REPO}/pulls/{PR}/merge"


def _cp(stdout: object = "", rc: int = 0, stderr: str = "") -> Any:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return subprocess.CompletedProcess(
        args=[], returncode=rc, stdout=text, stderr=stderr
    )


def _run(
    run_id: int,
    *,
    app: int | None = ROOK,
    status: str = "completed",
    conclusion: str | None = "success",
    completed_at: str | None = "2026-12-20T10:00:00Z",
    name: str = "rook-approved",
    head_sha: str = HEAD,
) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "completed_at": completed_at,
        "app": None if app is None else {"id": app, "slug": f"app-{app}"},
    }


def _page(runs: list[dict[str, object]], total: int | None = None) -> Any:
    return _cp(
        {"total_count": len(runs) if total is None else total, "check_runs": runs}
    )


class FakeRest:
    """rest() stand-in: replies by (method, endpoint), records every call."""

    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, object]] = []

    def __call__(
        self, method: str, endpoint: str, token: str, data: object = None
    ) -> Any:
        is_checks = "/check-runs" in endpoint
        assert token == (CHECKS_TOKEN if is_checks else TOKEN), endpoint
        self.calls.append((method, endpoint, data))
        if (method, endpoint) not in self.responses:
            return _cp('{"message": "Not Found"}', rc=404)
        return self.responses[(method, endpoint)]


def _fake(
    monkeypatch: pytest.MonkeyPatch,
    pages: list[Any] | None = None,
    *,
    pull: Any = None,
    extra: dict[tuple[str, str], Any] | None = None,
) -> FakeRest:
    responses: dict[tuple[str, str], Any] = {
        ("GET", PULL): pull if pull is not None else _cp({"head": {"sha": HEAD}}),
    }
    for i, page in enumerate(pages or [], start=1):
        responses[("GET", f"{RUNS}&page={i}")] = page
    responses.update(extra or {})
    fake = FakeRest(responses)
    monkeypatch.setattr(github_api, "rest", fake)
    monkeypatch.setenv(github_api.CHECKS_READ_TOKEN_ENV, CHECKS_TOKEN)
    return fake


def _verify(**kw: Any) -> approval_ops.ApprovalResult:
    return verify_approval(REPO, PR, kw.pop("token", TOKEN), **kw)


# --- verify_approval ---------------------------------------------------------


def test_pass_on_rook_success_at_head(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(156555801343)])])
    result = _verify()
    assert result.ok
    assert (result.sha, result.check_run_id, result.app_id) == (
        HEAD,
        156555801343,
        ROOK,
    )
    assert result.line() == (f"approved: sha={HEAD} check_run=156555801343 app={ROOK}")


def test_pass_with_matching_sha_any_case(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1)])])
    assert _verify(sha=HEAD.upper()).ok


def test_missing_when_no_check_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([])])
    result = _verify()
    assert not result.ok and result.reason == MISSING


@pytest.mark.parametrize(
    "conclusion",
    ["failure", "neutral", "cancelled", "skipped", "timed_out", "action_required"],
)
def test_not_success(monkeypatch: pytest.MonkeyPatch, conclusion: str) -> None:
    _fake(monkeypatch, [_page([_run(1, conclusion=conclusion)])])
    result = _verify()
    assert not result.ok and result.reason == NOT_SUCCESS
    assert conclusion in result.detail


@pytest.mark.parametrize("status", ["in_progress", "queued", "pending"])
def test_in_progress(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    _fake(
        monkeypatch,
        [_page([_run(1, status=status, conclusion=None, completed_at=None)])],
    )
    result = _verify()
    assert not result.ok and result.reason == IN_PROGRESS


def test_in_progress_beats_earlier_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(
        monkeypatch,
        [
            _page(
                [
                    _run(1),
                    _run(2, status="in_progress", conclusion=None, completed_at=None),
                ]
            )
        ],
    )
    assert _verify().reason == IN_PROGRESS


def test_completed_without_timestamp_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1, completed_at="not-a-date")])])
    assert _verify().reason == API_ERROR


def test_wrong_app_with_rook_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1, app=OTHER_APP), _run(2, app=None)])])
    result = _verify()
    assert not result.ok and result.reason == WRONG_APP
    assert str(OTHER_APP) in result.detail


def test_other_app_success_cannot_rescue_rook_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(
        monkeypatch,
        [
            _page(
                [
                    _run(1, conclusion="failure"),
                    _run(2, app=OTHER_APP, completed_at="2026-12-21T00:00:00Z"),
                ]
            )
        ],
    )
    assert _verify().reason == NOT_SUCCESS


def test_app_compared_by_id_not_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    impostor = _run(1, app=OTHER_APP)
    impostor["app"] = {"id": OTHER_APP, "slug": "rook-meowy-review"}
    _fake(monkeypatch, [_page([impostor])])
    assert _verify().reason == WRONG_APP


def test_later_failure_overrides_earlier_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Listed newest-last and with a lower id, so only completed_at decides.
    _fake(
        monkeypatch,
        [
            _page(
                [
                    _run(9, completed_at="2026-12-20T09:00:00Z"),
                    _run(3, conclusion="failure", completed_at="2026-12-20T09:00:05Z"),
                ]
            )
        ],
    )
    result = _verify()
    assert result.reason == NOT_SUCCESS and "check run 3" in result.detail


def test_later_success_overrides_earlier_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(
        monkeypatch,
        [
            _page(
                [
                    _run(1, conclusion="failure", completed_at="2026-12-20T09:00:00Z"),
                    _run(2, completed_at="2026-12-20T09:00:05Z"),
                ]
            )
        ],
    )
    result = _verify()
    assert result.ok and result.check_run_id == 2


def test_match_only_on_page_two(monkeypatch: pytest.MonkeyPatch) -> None:
    page1 = [_run(1000 + i, app=OTHER_APP) for i in range(100)]
    fake = _fake(monkeypatch, [_page(page1, total=101), _page([_run(7)], total=101)])
    result = _verify()
    assert result.ok and result.check_run_id == 7
    assert [c[1] for c in fake.calls] == [PULL, f"{RUNS}&page=1", f"{RUNS}&page=2"]


def test_failure_on_page_two_overrides_page_one_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page1 = [_run(1, completed_at="2026-12-20T09:00:00Z")] + [
        _run(1000 + i, app=OTHER_APP) for i in range(99)
    ]
    page2 = [_run(2, conclusion="failure", completed_at="2026-12-20T09:30:00Z")]
    _fake(monkeypatch, [_page(page1, total=101), _page(page2, total=101)])
    assert _verify().reason == NOT_SUCCESS


def test_pagination_error_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    page1 = [_run(1)] + [_run(1000 + i, app=OTHER_APP) for i in range(99)]
    _fake(
        monkeypatch,
        [_page(page1, total=101), _cp('{"message": "Server Error"}', rc=502)],
    )
    result = _verify()
    assert result.reason == API_ERROR and "502" in result.detail


def test_short_pagination_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    # total_count promises 101 runs but page 2 is empty: never trust page 1.
    page1 = [_run(1)] + [_run(1000 + i, app=OTHER_APP) for i in range(99)]
    _fake(monkeypatch, [_page(page1, total=101), _page([], total=101)])
    result = _verify()
    assert result.reason == API_ERROR and "pagination" in result.detail


def test_page_cap_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approval_ops, "_MAX_PAGES", 2)
    _fake(
        monkeypatch,
        [_page([_run(1)], total=50), _page([_run(2)], total=50)],
    )
    assert _verify().reason == API_ERROR


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        '{"check_runs": []}',
        '{"total_count": 1, "check_runs": {}}',
        '{"total_count": 1, "check_runs": ["x"]}',
        '{"total_count": 1, "check_runs": [{"name": "rook-approved"}]}',
    ],
)
def test_malformed_page_refuses(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    _fake(monkeypatch, [_cp(body)])
    assert _verify().reason == API_ERROR


def test_check_runs_api_error_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(
        monkeypatch,
        [
            _cp(
                '{"message": "Resource not accessible by personal access token"}',
                rc=403,
            )
        ],
    )
    result = _verify()
    assert result.reason == API_ERROR and "403" in result.detail
    # enkithoth reads checks with the App token, so a 403 names that variable (#440).
    assert result.line().startswith(
        f"refused: API error: HTTP 403: {github_api.CHECKS_READ_TOKEN_ENV} was refused"
    )
    assert "\n" not in result.line()


def test_merge_refuses_on_checks_403(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _fake(
        monkeypatch,
        [
            _cp(
                '{"message": "Resource not accessible by personal access token"}',
                rc=403,
            )
        ],
    )
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith(
        f"merge refused: API error: HTTP 403: {github_api.CHECKS_READ_TOKEN_ENV} was refused"
    )
    assert TOKEN not in err and CHECKS_TOKEN not in err
    assert all(c[0] != "PUT" for c in fake.calls)


@pytest.mark.parametrize(
    "pull",
    [
        _cp('{"message": "Not Found"}', rc=404),
        _cp("not json"),
        _cp({"head": {}}),
        _cp({"head": {"sha": "abc"}}),
    ],
)
def test_pr_read_error_refuses(monkeypatch: pytest.MonkeyPatch, pull: Any) -> None:
    _fake(monkeypatch, [_page([_run(1)])], pull=pull)
    assert _verify().reason == API_ERROR


def test_missing_token_refuses_without_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, [_page([_run(1)])])
    assert _verify(token=None).reason == API_ERROR
    assert fake.calls == []


def test_empty_app_set_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1)])])
    assert _verify(allowed_app_ids=()).reason == CONFIG_ERROR


def test_head_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, [_page([_run(1)])])
    result = _verify(sha=STALE)
    assert not result.ok and result.reason == HEAD_MOVED
    assert STALE in result.detail and HEAD in result.detail
    # The stale SHA's check runs are never even looked at.
    assert [c[1] for c in fake.calls] == [PULL]


def test_short_sha_is_not_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1)])])
    assert _verify(sha=HEAD[:7]).reason == HEAD_MOVED


def test_run_for_other_sha_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1, head_sha=STALE)])])
    assert _verify().reason == MISSING


def test_custom_app_set(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_page([_run(1, app=OTHER_APP)])])
    result = _verify(allowed_app_ids=(OTHER_APP,))
    assert result.ok and result.app_id == OTHER_APP


def test_refusal_is_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, [_cp('{"message": "line one\\nline two"}', rc=500)])
    line = _verify().line()
    assert "\n" not in line and line.startswith("refused: API error: ")


# --- config: gate.approval_app_ids --------------------------------------------


def _clone(tmp_path: Path, config: str | None) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/enkithoth/agents.git\n',
        encoding="utf-8",
    )
    if config is not None:
        (tmp_path / ".repo-scaffold.yml").write_text(config, encoding="utf-8")
    return tmp_path


def test_config_default_when_absent(tmp_path: Path) -> None:
    assert approval_app_ids(_clone(tmp_path, None), REPO, (ROOK,)) == (ROOK,)
    assert approval_app_ids(tmp_path, REPO, (ROOK,)) == (ROOK,)


def test_config_parser_reads_ids(tmp_path: Path) -> None:
    # Raw parser only; resolve_allowed_app_ids() decides what is trusted.
    cfg = "gate:\n  approval_app_ids:\n    - 5973496\n    - 5973496  # dup\n"
    assert approval_app_ids(_clone(tmp_path, cfg), REPO, (ROOK,)) == (ROOK,)


def test_resolve_default_without_config(tmp_path: Path) -> None:
    assert approval_ops.resolve_allowed_app_ids(REPO, tmp_path) == (ROOK,)


def test_resolve_subset_allowed(tmp_path: Path) -> None:
    root = _clone(tmp_path, f"gate:\n  approval_app_ids:\n    - {ROOK}\n")
    assert approval_ops.resolve_allowed_app_ids(REPO, root) == (ROOK,)


@pytest.mark.parametrize(
    "ids",
    [[OTHER_APP], [ROOK, OTHER_APP], [OTHER_APP, ROOK], [42]],
)
def test_resolve_refuses_widening(tmp_path: Path, ids: list[int]) -> None:
    # Rook #418 MUST: a repo file must never add a trusted App (15368 =
    # github-actions could post its own rook-approved run).
    body = "".join(f"    - {i}\n" for i in ids)
    root = _clone(tmp_path, f"gate:\n  approval_app_ids:\n{body}")
    with pytest.raises(RuntimeError, match="may only narrow"):
        approval_ops.resolve_allowed_app_ids(REPO, root)


def test_config_ignored_in_other_repo_clone(tmp_path: Path) -> None:
    cfg = "gate:\n  approval_app_ids:\n    - 42\n"
    root = _clone(tmp_path, cfg)
    assert approval_app_ids(root, "someone/else", (ROOK,)) == (ROOK,)


@pytest.mark.parametrize(
    "cfg",
    [
        "gate:\n  approval_app_ids:\n",
        "gate:\n  approval_app_ids:\n    - rook-meowy-review\n",
        "gate:\n  approval_app_ids:\n    - 0\n",
        "gate:\n  approval_app_ids: [5973496]\n",
    ],
)
def test_config_bad_entry_raises(tmp_path: Path, cfg: str) -> None:
    with pytest.raises(RuntimeError):
        approval_app_ids(_clone(tmp_path, cfg), REPO, (ROOK,))


def test_config_round_trip(tmp_path: Path) -> None:
    cfg: ProjectConfig = default_config()
    cfg.gate_approval_app_ids = ["5973496", "42"]
    path = tmp_path / "c.yml"
    save_config(cfg, path)
    parsed = _parse_yaml_config(path.read_text(encoding="utf-8"))
    assert parsed.gate_approval_app_ids == ["5973496", "42"]
    assert parsed.gate_required_checks is None and parsed.gate_code_scanning


def test_config_with_other_gate_keys(tmp_path: Path) -> None:
    text = (
        "gate:\n  required_checks:\n    - scripts\n  approval_app_ids:\n"
        "    - 42\n  code_scanning: false\n"
    )
    parsed = _parse_yaml_config(text)
    assert parsed.gate_required_checks == ["scripts"]
    assert parsed.gate_approval_app_ids == ["42"]
    assert parsed.gate_code_scanning is False


# --- CLI ----------------------------------------------------------------------


@pytest.fixture()
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _p, **_kw: TOKEN)
    return tmp_path


def _cli(*extra: str) -> int:
    return main(
        ["pr", "verify-approval", "--repo", REPO, "--pr-number", str(PR), *extra]
    )


def test_cli_pass(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake(monkeypatch, [_page([_run(156555801343)])])
    assert _cli() == 0
    out, err = capsys.readouterr()
    assert out == f"approved: sha={HEAD} check_run=156555801343 app={ROOK}\n"
    assert err == ""


@pytest.mark.parametrize(
    ("pages", "extra", "reason"),
    [
        ([_page([])], (), MISSING),
        ([_page([_run(1, app=OTHER_APP)])], (), WRONG_APP),
        ([_page([_run(1, conclusion="failure")])], (), NOT_SUCCESS),
        (
            [
                _page(
                    [_run(1, status="in_progress", conclusion=None, completed_at=None)]
                )
            ],
            (),
            IN_PROGRESS,
        ),
        ([_page([_run(1)])], ("--sha", STALE), HEAD_MOVED),
        ([_cp('{"message": "Bad credentials"}', rc=401)], (), API_ERROR),
    ],
)
def test_cli_refusals_one_line_no_token(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pages: list[Any],
    extra: tuple[str, ...],
    reason: str,
) -> None:
    _fake(monkeypatch, pages)
    assert _cli(*extra) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("\n") == 1 and err.startswith(f"refused: {reason}: ")
    assert TOKEN not in out + err


def test_cli_missing_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _p, **_kw: None)
    assert _cli() == 1
    err = capsys.readouterr().err
    assert err == f"refused: {API_ERROR}: no GitHub token for {REPO}\n"


def test_cli_bad_config_refuses(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clone(cli_env, "gate:\n  approval_app_ids:\n    - nope\n")
    fake = _fake(monkeypatch, [_page([_run(1)])])
    assert _cli() == 1
    err = capsys.readouterr().err
    assert err.startswith(f"refused: {CONFIG_ERROR}: ") and err.count("\n") == 1
    assert fake.calls == []


@pytest.mark.parametrize("ids", [[OTHER_APP], [ROOK, OTHER_APP]])
def test_cli_config_cannot_widen(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ids: list[int],
) -> None:
    body = "".join(f"    - {i}\n" for i in ids)
    _clone(cli_env, f"gate:\n  approval_app_ids:\n{body}")
    # Even a successful rook-approved run from 15368 (or from Rook) must not pass.
    fake = _fake(monkeypatch, [_page([_run(1, app=OTHER_APP), _run(2)])])
    assert _cli() == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(f"refused: {CONFIG_ERROR}: ") and err.count("\n") == 1
    assert "may only narrow" in err and str(OTHER_APP) in err
    assert fake.calls == []


def test_merge_refuses_when_config_widens(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clone(cli_env, f"gate:\n  approval_app_ids:\n    - {OTHER_APP}\n")
    fake = _fake(monkeypatch, [_page([_run(1, app=OTHER_APP)])])
    assert _merge() == 1
    assert capsys.readouterr().err.startswith(f"merge refused: {CONFIG_ERROR}: ")
    assert all(c[0] != "PUT" for c in fake.calls)


def test_cli_config_subset_still_passes(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clone(cli_env, f"gate:\n  approval_app_ids:\n    - {ROOK}\n")
    _fake(monkeypatch, [_page([_run(1)])])
    assert _cli() == 0
    _fake(monkeypatch, [_page([_run(1, app=OTHER_APP)])])
    assert _cli() == 1  # 15368 never counts


# --- rs pr merge gate ---------------------------------------------------------


def _merge(*extra: str) -> int:
    return main(["pr", "merge", "--repo", REPO, "--pr-number", str(PR), *extra])


def test_merge_refuses_without_approval(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _fake(monkeypatch, [_page([])])
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith(f"merge refused: {MISSING}: ")
    assert TOKEN not in err
    assert all(c[0] != "PUT" for c in fake.calls)


@pytest.mark.parametrize(
    "runs",
    [
        [_run(1, conclusion="failure")],
        [_run(1, app=OTHER_APP)],
        [_run(1, status="in_progress", conclusion=None, completed_at=None)],
    ],
)
def test_merge_refuses_bad_approval(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, runs: list[dict[str, object]]
) -> None:
    fake = _fake(monkeypatch, [_page(runs)])
    assert _merge() == 1
    assert all(c[0] != "PUT" for c in fake.calls)


def test_merge_refuses_on_api_error(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch, [_cp('{"message": "boom"}', rc=500)])
    assert _merge() == 1
    assert all(c[0] != "PUT" for c in fake.calls)


def test_merge_sends_sha_guard(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True, "message": "Pull Request merged"})},
    )
    assert _merge("--method", "merge") == 0
    put = [c for c in fake.calls if c[0] == "PUT"]
    assert put == [("PUT", MERGE, {"merge_method": "merge", "sha": HEAD})]
    out = capsys.readouterr().out
    assert f"approved: sha={HEAD}" in out and "merged" in out


def test_merge_head_moved_after_check_is_refused_by_github(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={
            ("PUT", MERGE): _cp(
                '{"message": "Head branch was modified. Review and try the merge again."}',
                rc=409,
            )
        },
    )
    assert _merge() == 1
    assert "Head branch was modified" in capsys.readouterr().err


def test_pr_merge_api_without_sha_keeps_old_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake(monkeypatch, extra={("PUT", MERGE): _cp({"merged": True})})
    github_api.pr_merge(REPO, PR, TOKEN)
    assert fake.calls == [("PUT", MERGE, {"merge_method": "squash"})]
