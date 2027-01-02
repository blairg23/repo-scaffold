"""Bot merge-gate ruleset support (#381): app-pinned required checks + reviews."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from repo_scaffold import create_ops
from repo_scaffold.cli import main
from repo_scaffold.create_ops import (
    GATE_PROFILES,
    GITHUB_ACTIONS_APP_INTEGRATION_ID,
    ROOK_APP_INTEGRATION_ID,
    GateProfile,
    GateRulesetResult,
    resolve_gate_profile,
)

ROOK = GATE_PROFILES["rook"]
PINNED = {"context": "rook-approved", "integration_id": ROOK_APP_INTEGRATION_ID}
SOP_PINNED = [
    {"context": "check-sop", "integration_id": GITHUB_ACTIONS_APP_INTEGRATION_ID},
    {"context": "validate-pr", "integration_id": GITHUB_ACTIONS_APP_INTEGRATION_ID},
]
PYTHON_PINNED = [
    {"context": ctx, "integration_id": GITHUB_ACTIONS_APP_INTEGRATION_ID}
    for ctx in ("python (lint)", "python (type)", "python (coverage)")
]
GO_PINNED = {"context": "go", "integration_id": GITHUB_ACTIONS_APP_INTEGRATION_ID}


def _cp(
    stdout: object = "", rc: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return subprocess.CompletedProcess(
        args=[], returncode=rc, stdout=text, stderr=stderr
    )


def _rules(payload: str | dict[str, object]) -> dict[str, dict[str, object]]:
    data = json.loads(payload) if isinstance(payload, str) else payload
    return {rule["type"]: rule for rule in data["rules"]}  # type: ignore[index,union-attr]


# --- profile resolution -----------------------------------------------------


def test_rook_profile_pins_rook_approved_to_app_5973496() -> None:
    assert ROOK_APP_INTEGRATION_ID == 5973496
    assert ROOK.app_checks == (
        ("check-sop", 15368),
        ("validate-pr", 15368),
        ("rook-approved", 5973496),
    )
    assert ROOK.required_approving_review_count == 1
    assert ROOK.dismiss_stale_reviews_on_push is True
    assert ROOK.require_last_push_approval is True


def test_resolve_gate_profile_default_is_none() -> None:
    assert resolve_gate_profile(None) is None
    assert resolve_gate_profile("") is None


def test_resolve_gate_profile_rejects_unknown_and_bad_approvals() -> None:
    with pytest.raises(RuntimeError, match="Unknown gate profile 'nope'"):
        resolve_gate_profile("nope")
    with pytest.raises(RuntimeError, match="--approvals needs --gate"):
        resolve_gate_profile(None, approvals=1)
    with pytest.raises(RuntimeError, match="between 0 and 10"):
        resolve_gate_profile("rook", approvals=11)
    with pytest.raises(RuntimeError, match="between 0 and 10"):
        resolve_gate_profile("rook", approvals=-1)


def test_resolve_gate_profile_approvals_override_keeps_pin() -> None:
    profile = resolve_gate_profile("rook", approvals=0)
    assert profile is not None
    assert profile.required_approving_review_count == 0
    assert profile.app_checks == ROOK.app_checks
    assert profile.dismiss_stale_reviews_on_push is True


# --- default-branch payload -------------------------------------------------


def test_default_payload_without_gate_has_no_integration_id() -> None:
    payload = create_ops._default_branch_ruleset_payload(languages=["python"])
    assert "integration_id" not in payload
    params = _rules(payload)["pull_request"]["parameters"]
    assert params["required_approving_review_count"] == 0  # type: ignore[index]
    assert params["dismiss_stale_reviews_on_push"] is False  # type: ignore[index]
    assert params["require_last_push_approval"] is False  # type: ignore[index]


def test_default_payload_with_rook_gate_sets_reviews_and_pinned_check() -> None:
    payload = create_ops._default_branch_ruleset_payload(
        languages=["python"], gate=ROOK
    )
    rules = _rules(payload)
    params = rules["pull_request"]["parameters"]
    assert params["required_approving_review_count"] == 1  # type: ignore[index]
    assert params["dismiss_stale_reviews_on_push"] is True  # type: ignore[index]
    assert params["require_last_push_approval"] is True  # type: ignore[index]
    checks = rules["required_status_checks"]["parameters"][  # type: ignore[index]
        "required_status_checks"
    ]
    assert PINNED in checks
    # The SOP checks (#397) and language CI (#400) are pinned to GitHub
    # Actions.
    assert checks[:2] == SOP_PINNED
    assert {"context": "check-sop"} not in checks
    assert {"context": "python (lint)"} not in checks
    assert checks[2:5] == PYTHON_PINNED
    assert checks[-1] == PINNED


def test_required_check_entries_dedupe_and_extra_contexts() -> None:
    gate = GateProfile(
        name="t",
        app_checks=(("rook-approved", 7),),
        extra_contexts=("pr-gate", "check-sop", "rook-approved"),
    )
    entries = create_ops._required_status_check_entries(["check-sop"], gate)
    assert entries == [
        {"context": "check-sop"},
        {"context": "pr-gate"},
        {"context": "rook-approved", "integration_id": 7},
    ]


# --- per-branch gate payload ------------------------------------------------


def test_gate_ruleset_payload_targets_only_the_given_branch() -> None:
    payload = create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    assert payload["name"] == "merge-gate gate-pilot/base (managed by repo-scaffold)"
    assert payload["conditions"] == {
        "ref_name": {"include": ["refs/heads/gate-pilot/base"], "exclude": []}
    }
    rules = _rules(payload)
    assert set(rules) == {"pull_request", "required_status_checks"}
    assert rules["required_status_checks"]["parameters"] == {
        "required_status_checks": [*SOP_PINNED, PINNED],
        "strict_required_status_checks_policy": False,
    }
    assert not create_ops._is_managed_ruleset_name(payload["name"])


@pytest.mark.parametrize(
    "branch",
    [
        "",
        "refs/heads/main",
        "release/*",
        "release/**",
        "rel?ase",
        "[mb]ain",
        "~DEFAULT_BRANCH",
        "~ALL",
        "a..b",
        "-x",
        "/x",
        "x/",
        "has space",
        "a:b",
        "a^b",
        "a\\b",
        "a@{1}",
    ],
)
def test_gate_ruleset_payload_rejects_non_plain_branch(branch: str) -> None:
    with pytest.raises(RuntimeError, match="plain branch name"):
        create_ops._gate_ruleset_payload(branch=branch, gate=ROOK)


# --- drift ------------------------------------------------------------------


def _live_copy(desired: dict[str, object]) -> dict[str, object]:
    """What GitHub returns: same ruleset plus server-side extras."""
    live = json.loads(json.dumps(desired))
    live.update({"id": 42, "source_type": "Repository", "bypass_actors": []})
    for rule in live["rules"]:
        if rule["type"] == "pull_request":
            rule["parameters"]["allowed_merge_methods"] = ["squash"]
            rule["parameters"]["automatic_copilot_code_review_enabled"] = False
    return live


def test_ruleset_drift_none_when_in_sync_with_server_extras() -> None:
    desired = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    assert create_ops._ruleset_drift(desired, _live_copy(desired)) == []


def test_ruleset_drift_flags_lost_or_changed_pin() -> None:
    desired = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    live = _live_copy(desired)
    checks = _rules(live)["required_status_checks"]["parameters"]
    checks["required_status_checks"] = [{"context": "rook-approved"}]  # type: ignore[index]
    drifts = create_ops._ruleset_drift(desired, live)
    assert "required_status_checks missing 'rook-approved'@5973496" in drifts
    assert "required_status_checks unexpected 'rook-approved'" in drifts

    checks["required_status_checks"] = [  # type: ignore[index]
        {"context": "rook-approved", "integration_id": 1}
    ]
    drifts = create_ops._ruleset_drift(desired, live)
    assert "required_status_checks unexpected 'rook-approved'@1" in drifts


def test_ruleset_drift_flags_rules_params_and_conditions() -> None:
    desired = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    live = _live_copy(desired)
    live["enforcement"] = "evaluate"
    live["conditions"] = {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}
    live["rules"] = [
        {"type": "pull_request", "parameters": {"required_approving_review_count": 0}},
        {"type": "deletion"},
    ]
    drifts = create_ops._ruleset_drift(desired, live)
    assert "enforcement expected 'active' got 'evaluate'" in drifts
    assert any(d.startswith("conditions.ref_name expected") for d in drifts)
    assert "missing rule: required_status_checks" in drifts
    assert "unexpected rule: deletion" in drifts
    assert "pull_request.required_approving_review_count expected 1 got 0" in drifts
    assert "pull_request.dismiss_stale_reviews_on_push expected True got None" in drifts

    live["rules"] = [
        {"type": "pull_request"},
        {"type": "required_status_checks", "parameters": {}},
    ]
    live["conditions"] = None
    drifts = create_ops._ruleset_drift(desired, live)
    assert "pull_request parameters missing or invalid" in drifts
    assert "required_status_checks missing 'rook-approved'@5973496" in drifts
    assert "conditions.ref_name expected" in " ".join(drifts)


# --- sync (idempotent create/update, preview, 403) -------------------------


class FakeGitHub:
    def __init__(self, rulesets: list[dict[str, object]] | None = None) -> None:
        self.rulesets = rulesets or []
        self.writes: list[tuple[str, str, dict[str, object]]] = []
        self.fail_list: str | None = None
        self.fail_write: str | None = None
        self.default_branch = "main"
        self.reads: list[str] = []

    def __call__(
        self,
        *,
        repo_dir: Path,
        env: dict[str, str],
        method: str,
        endpoint: str,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if method == "GET":
            self.reads.append(endpoint)
        if method == "GET" and "/rulesets" not in endpoint:
            return _cp({"full_name": "acme/r", "default_branch": self.default_branch})
        if method == "GET" and "/rulesets?" in endpoint:
            if self.fail_list:
                return _cp(rc=1, stderr=self.fail_list)
            return _cp([{"id": r["id"], "name": r["name"]} for r in self.rulesets])
        if method == "GET":
            rid = int(endpoint.rsplit("/", 1)[1])
            return _cp(next(r for r in self.rulesets if r["id"] == rid))
        if self.fail_write:
            return _cp(rc=1, stderr=self.fail_write)
        self.writes.append((method, endpoint, json.loads(stdin_text or "{}")))
        return _cp({"id": 99})


def _sync(fake: FakeGitHub, *, dry_run: bool, lines: list[str]) -> GateRulesetResult:
    return create_ops._sync_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch="gate-pilot/base",
        gate=ROOK,
        dry_run=dry_run,
        out=lines.append,
    )


def test_sync_gate_ruleset_creates_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([{"id": 1, "name": "default-branch (managed by repo-scaffold)"}])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=False, lines=lines)
    assert result.action == "create"
    assert len(fake.writes) == 1
    method, endpoint, body = fake.writes[0]
    assert (method, endpoint) == ("POST", "/repos/acme/r/rulesets")
    assert body == create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    assert any(line.startswith("Created ruleset") for line in lines)


def test_sync_gate_ruleset_updates_drifted_ruleset_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desired = create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    live = _live_copy(desired)
    live["id"] = 7
    _rules(live)["pull_request"]["parameters"][  # type: ignore[index]
        "required_approving_review_count"
    ] = 0
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=False, lines=lines)
    assert result.action == "update"
    assert result.drifts == (
        "pull_request.required_approving_review_count expected 1 got 0",
    )
    assert [(m, e) for m, e, _ in fake.writes] == [("PUT", "/repos/acme/r/rulesets/7")]


def test_sync_gate_ruleset_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    desired = create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    fake = FakeGitHub([_live_copy(desired)])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=False, lines=lines)
    assert result.action == "unchanged"
    assert result.drifts == ()
    assert fake.writes == []


def test_sync_gate_ruleset_dry_run_never_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=True, lines=lines)
    assert result.action == "planned create"
    assert fake.writes == []
    text = "\n".join(lines)
    assert '"integration_id": 5973496' in text
    assert '"required_approving_review_count": 1' in text
    assert all(line.startswith("[dry-run]") for line in lines)


def test_sync_gate_ruleset_missing_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(**kwargs: object) -> subprocess.CompletedProcess[str]:
        if "/rulesets" not in str(kwargs["endpoint"]):
            return _cp({"default_branch": "main"})
        return _cp([{"name": "merge-gate gate-pilot/base (managed by repo-scaffold)"}])

    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="missing a numeric id"):
        _sync(FakeGitHub(), dry_run=True, lines=[])


_PLAN_403 = (
    '{"message":"Upgrade to GitHub Pro or make this repository public to enable '
    'this feature.","status":"403"}'
)


@pytest.mark.parametrize("where", ["list", "write"])
def test_sync_gate_ruleset_plan_403_is_one_line_reason(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    fake = FakeGitHub()
    if where == "list":
        fake.fail_list = _PLAN_403
    else:
        fake.fail_write = _PLAN_403
    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError) as excinfo:
        _sync(fake, dry_run=False, lines=[])
    assert str(excinfo.value) == "rulesets unavailable: private repo on Free plan"


def test_sync_gate_ruleset_other_write_error_passes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.fail_write = "HTTP 422: Validation Failed"
    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="HTTP 422: Validation Failed"):
        _sync(fake, dry_run=False, lines=[])
    fake.fail_write = " "
    with pytest.raises(RuntimeError, match="Failed to create merge-gate ruleset"):
        _sync(fake, dry_run=False, lines=[])


def test_apply_gate_ruleset_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    result = create_ops.apply_gate_ruleset(
        repo_dir=Path("."),
        repo="acme/r",
        branch="b",
        gate=ROOK,
        dry_run=True,
        out=lambda _l: None,
    )
    assert result.action == "planned create"
    assert fake.writes == []


# --- default-branch drift with the gate profile ----------------------------


def _managed_ruleset(gate: GateProfile | None) -> dict[str, object]:
    return json.loads(
        create_ops._default_branch_ruleset_payload(languages=["go"], gate=gate)
    )


def test_compare_baseline_with_gate_passes_on_gated_ruleset() -> None:
    drifts = create_ops._compare_ruleset_against_baseline(
        [_managed_ruleset(ROOK)], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == []


def test_compare_baseline_default_profile_still_passes_on_default_ruleset() -> None:
    drifts = create_ops._compare_ruleset_against_baseline(
        [_managed_ruleset(None)], default_branch="main", languages=["go"]
    )
    assert drifts == []


def test_compare_baseline_with_gate_flags_every_gate_field() -> None:
    drifts = create_ops._compare_ruleset_against_baseline(
        [_managed_ruleset(None)], default_branch="main", languages=["go"], gate=ROOK
    )
    assert "pull_request.required_approving_review_count expected 1 got 0" in drifts
    assert (
        "pull_request.dismiss_stale_reviews_on_push expected True got False" in drifts
    )
    assert "pull_request.require_last_push_approval expected True got False" in drifts
    assert not any("missing contexts" in d for d in drifts)
    assert (
        "required_status_checks missing 'rook-approved' "
        "pinned to integration_id 5973496" in drifts
    )


def test_compare_baseline_with_gate_flags_unpinned_or_wrong_pin() -> None:
    ruleset = _managed_ruleset(ROOK)
    checks = _rules(ruleset)["required_status_checks"]["parameters"]
    entries = checks["required_status_checks"]  # type: ignore[index]
    entries[-1] = {"context": "rook-approved"}
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == [
        "required_status_checks 'rook-approved' expected integration_id 5973496 got None"
    ]
    entries.append({"context": "rook-approved", "integration_id": 5973496})
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == [
        "required_status_checks 'rook-approved' expected integration_id 5973496 "
        "got [None, 5973496]"
    ]


def test_compare_baseline_with_gate_extra_contexts() -> None:
    gate = GateProfile(name="t", extra_contexts=("pr-gate",))
    drifts = create_ops._compare_ruleset_against_baseline(
        [_managed_ruleset(None)], default_branch="main", languages=["go"], gate=gate
    )
    assert "required_status_checks missing contexts: ['pr-gate']" in drifts


# --- apply settings dry-run -------------------------------------------------


def test_apply_settings_dry_run_with_gate_shows_pinned_payload() -> None:
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        dry_run=True,
        out=lines.append,
        warn=lines.append,
        gate=ROOK,
    )
    text = "\n".join(lines)
    assert (
        "gate profile 'rook' (1 approvals, dismiss stale reviews True, "
        "last push approval True, unattributed-change approval True, "
        "check-sop pinned to app 15368, validate-pr pinned to app 15368, "
        "rook-approved pinned to app 5973496, "
        "language CI checks pinned to app 15368)" in text
    )
    assert '"integration_id": 5973496' in text
    assert "0 approvals" not in text


def test_apply_settings_dry_run_default_unchanged() -> None:
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        dry_run=True,
        out=lines.append,
        warn=lines.append,
    )
    assert (
        "[dry-run] sync managed default-branch ruleset (pull request required, "
        "0 approvals, squash-only, no force-push, no delete, CodeQL merge "
        "protection, Copilot review on new pushes)"
    ) in lines
    assert "integration_id" not in "\n".join(lines)


def test_settings_wrappers_pass_gate_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        create_ops, "_apply_settings", lambda **kw: seen.update(apply=kw["gate"])
    )

    def _fake_check(**kw: object) -> create_ops.SettingsCheckSummary:
        seen["check"] = kw["gate"]
        return create_ops.SettingsCheckSummary("acme/r", 1, 0, 0, ())

    monkeypatch.setattr(create_ops, "_check_settings", _fake_check)
    create_ops.apply_repository_settings(
        repo_dir=Path("."), repo="acme/r", dry_run=False, gate=ROOK
    )
    create_ops.check_repository_settings(repo_dir=Path("."), repo="acme/r", gate=ROOK)
    assert seen == {"apply": ROOK, "check": ROOK}


def test_sync_default_ruleset_with_gate_sends_pinned_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    create_ops._sync_default_branch_ruleset(
        repo_dir=Path("."), env={}, repo="acme/r", out=lambda _l: None, gate=ROOK
    )
    method, _endpoint, body = fake.writes[0]
    assert method == "POST"
    checks = _rules(body)["required_status_checks"]["parameters"][  # type: ignore[index]
        "required_status_checks"
    ]
    assert PINNED in checks


# --- CLI ----------------------------------------------------------------------


def _capture_gate_apply(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    seen: dict[str, object] = {}

    def _fake(**kw: object) -> GateRulesetResult:
        seen.update(kw)
        return GateRulesetResult(
            repo=str(kw["repo"]),
            branch=str(kw["branch"]),
            ruleset_name="merge-gate x (managed by repo-scaffold)",
            action="planned create" if kw["dry_run"] else "create",
            drifts=("ruleset missing",),
        )

    monkeypatch.setattr("repo_scaffold.cli.apply_gate_ruleset", _fake)
    return seen


def test_cli_apply_gate_previews_by_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _capture_gate_apply(monkeypatch)
    rc = main(["apply", "gate", "--repo", "acme/r", "--branch", "gate-pilot/base"])
    assert rc == 0
    assert seen["dry_run"] is True
    assert seen["gate"] == ROOK
    out = capsys.readouterr().out
    assert "action: planned create" in out
    assert "mode: dry-run" in out


def test_cli_apply_gate_apply_flag_writes_and_dry_run_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_gate_apply(monkeypatch)
    assert main(["apply", "gate", "--repo", "a/r", "--branch", "b", "--apply"]) == 0
    assert seen["dry_run"] is False
    assert (
        main(
            ["apply", "gate", "--repo", "a/r", "--branch", "b", "--apply", "--dry-run"]
        )
        == 0
    )
    assert seen["dry_run"] is True


def test_cli_apply_gate_approvals_override_and_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _capture_gate_apply(monkeypatch)
    assert (
        main(["apply", "gate", "--repo", "a/r", "--branch", "b", "--approvals", "0"])
        == 0
    )
    gate = seen["gate"]
    assert isinstance(gate, GateProfile)
    assert gate.required_approving_review_count == 0
    assert gate.app_checks == ROOK.app_checks

    rc = main(["apply", "gate", "--repo", "a/r", "--branch", "b", "--approvals", "99"])
    assert rc == 1
    assert "between 0 and 10" in capsys.readouterr().err


def test_cli_apply_rules_gate_passes_profile_only_when_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "repo_scaffold.cli.apply_repository_settings", lambda **kw: calls.append(kw)
    )
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_languages_for_repo", lambda *_a, **_k: None
    )
    assert main(["apply", "rules", "--repo", "acme/r", "--gate", "rook"]) == 0
    assert calls[-1]["gate"] == ROOK
    assert calls[-1]["dry_run"] is True
    assert main(["apply", "rules", "--repo", "acme/r"]) == 0
    assert "gate" not in calls[-1]


def test_cli_apply_and_check_rules_reject_approvals_without_gate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["apply", "rules", "--repo", "acme/r", "--approvals", "1"]) == 2
    assert "--approvals needs --gate" in capsys.readouterr().err
    assert main(["check", "rules", "--repo", "acme/r", "--approvals", "1"]) == 2
    assert "--approvals needs --gate" in capsys.readouterr().err


def test_cli_check_rules_gate_passes_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def _fake(**kw: object) -> create_ops.SettingsCheckSummary:
        calls.append(kw)
        return create_ops.SettingsCheckSummary("acme/r", 1, 0, 0, ())

    monkeypatch.setattr("repo_scaffold.cli.check_repository_settings", _fake)
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_languages_for_repo", lambda *_a, **_k: None
    )
    assert main(["check", "rules", "--repo", "acme/r", "--gate", "rook"]) == 0
    assert calls[-1]["gate"] == ROOK
    assert main(["check", "rules", "--repo", "acme/r"]) == 0
    assert "gate" not in calls[-1]


# --- apply gate never touches the default branch ---------------------------


@pytest.mark.parametrize("dry_run", [True, False])
def test_sync_gate_ruleset_refuses_default_branch(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    fake = FakeGitHub()
    fake.default_branch = "gate-pilot/base"
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    with pytest.raises(RuntimeError, match="is the default branch of acme/r"):
        _sync(fake, dry_run=dry_run, lines=lines)
    assert fake.writes == []
    assert lines == []
    # refused before any ruleset was listed or read
    assert all("/rulesets" not in e for e in fake.reads)


def test_sync_gate_ruleset_never_writes_default_branch_ruleset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_rs = {
        "id": 1,
        "name": "default-branch (managed by repo-scaffold)",
        "target": "branch",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [],
    }
    fake = FakeGitHub([default_rs])
    monkeypatch.setattr(create_ops, "_api", fake)
    _sync(fake, dry_run=False, lines=[])
    assert [(m, e) for m, e, _ in fake.writes] == [("POST", "/repos/acme/r/rulesets")]
    body = fake.writes[0][2]
    assert body["conditions"] == {
        "ref_name": {"include": ["refs/heads/gate-pilot/base"], "exclude": []}
    }
    assert "/repos/acme/r/rulesets/1" not in fake.reads


def test_sync_gate_ruleset_repo_lookup_error_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(**kwargs: object) -> subprocess.CompletedProcess[str]:
        return _cp(rc=404, stderr='{"message":"Not Found","status":"404"}')

    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="Not Found"):
        _sync(FakeGitHub(), dry_run=True, lines=[])


def test_sync_gate_ruleset_missing_default_branch_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(**kwargs: object) -> subprocess.CompletedProcess[str]:
        return _cp({"full_name": "acme/r"})

    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="Cannot read the default branch"):
        _sync(FakeGitHub(), dry_run=True, lines=[])


def test_cli_apply_gate_default_branch_refusal_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    rc = main(["apply", "gate", "--repo", "acme/r", "--branch", "main", "--apply"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "'main' is the default branch of acme/r" in err
    assert fake.writes == []


# --- bypass actors (Rook review on #391) -----------------------------------

BYPASS_ACTOR = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}


def test_gate_ruleset_payload_sends_empty_bypass_actors() -> None:
    payload = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    assert payload["bypass_actors"] == []


def test_default_payload_sends_empty_bypass_actors_only_with_gate() -> None:
    assert (
        json.loads(
            create_ops._default_branch_ruleset_payload(languages=["go"], gate=ROOK)
        )["bypass_actors"]
        == []
    )
    assert "bypass_actors" not in json.loads(
        create_ops._default_branch_ruleset_payload(languages=["go"])
    )


def test_ruleset_drift_flags_any_bypass_actor() -> None:
    desired = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    live = _live_copy(desired)
    live["bypass_actors"] = [BYPASS_ACTOR]
    assert create_ops._ruleset_drift(desired, live) == [
        f"bypass_actors expected [] got {[BYPASS_ACTOR]!r}"
    ]
    live["bypass_actors"] = None
    assert create_ops._ruleset_drift(desired, live) == [
        "bypass_actors expected [] got None"
    ]


def test_ruleset_drift_missing_bypass_actors_is_unknown_not_unchanged() -> None:
    desired = create_ops._gate_ruleset_payload(branch="b", gate=ROOK)
    live = _live_copy(desired)
    del live["bypass_actors"]
    drifts = create_ops._ruleset_drift(desired, live)
    assert len(drifts) == 1
    assert drifts[0].startswith("UNKNOWN bypass_actors not returned")


def test_sync_gate_ruleset_put_clears_bypass_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desired = create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    live = _live_copy(desired)
    live["id"] = 7
    live["bypass_actors"] = [BYPASS_ACTOR]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=False, lines=lines)
    assert result.action == "update"
    assert result.drifts == (f"bypass_actors expected [] got {[BYPASS_ACTOR]!r}",)
    assert any(line.startswith("  DRIFT bypass_actors") for line in lines)
    method, endpoint, body = fake.writes[0]
    assert (method, endpoint) == ("PUT", "/repos/acme/r/rulesets/7")
    assert body["bypass_actors"] == []


def test_sync_gate_ruleset_post_sends_empty_bypass_actors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    _sync(fake, dry_run=False, lines=[])
    method, _endpoint, body = fake.writes[0]
    assert method == "POST"
    assert body["bypass_actors"] == []


def test_sync_gate_ruleset_unreadable_bypass_is_unknown_and_never_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desired = create_ops._gate_ruleset_payload(branch="gate-pilot/base", gate=ROOK)
    live = _live_copy(desired)
    del live["bypass_actors"]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _sync(fake, dry_run=True, lines=lines)
    assert result.action == "planned update"
    assert any(line.startswith("[dry-run]   UNKNOWN bypass_actors") for line in lines)
    assert not any("DRIFT bypass_actors" in line for line in lines)
    assert fake.writes == []


def test_sync_default_ruleset_with_gate_put_sends_empty_bypass_actors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _managed_ruleset(ROOK)
    live["id"] = 3
    live["bypass_actors"] = [BYPASS_ACTOR]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    create_ops._sync_default_branch_ruleset(
        repo_dir=Path("."), env={}, repo="acme/r", out=lambda _l: None, gate=ROOK
    )
    method, endpoint, body = fake.writes[0]
    assert (method, endpoint) == ("PUT", "/repos/acme/r/rulesets/3")
    assert body["bypass_actors"] == []


def test_compare_baseline_with_gate_flags_bypass_actor_and_unknown() -> None:
    ruleset = _managed_ruleset(ROOK)
    ruleset["bypass_actors"] = [BYPASS_ACTOR]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == [f"bypass_actors expected [] got {[BYPASS_ACTOR]!r}"]
    del ruleset["bypass_actors"]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert len(drifts) == 1 and drifts[0].startswith("UNKNOWN bypass_actors")


def test_compare_baseline_without_gate_ignores_bypass_actors() -> None:
    ruleset = _managed_ruleset(None)
    ruleset["bypass_actors"] = [BYPASS_ACTOR]
    assert (
        create_ops._compare_ruleset_against_baseline(
            [ruleset], default_branch="main", languages=["go"]
        )
        == []
    )


def _check_settings_with_gate(
    monkeypatch: pytest.MonkeyPatch, detailed: dict[str, object]
) -> tuple[create_ops.SettingsCheckSummary, list[str], list[int]]:
    monkeypatch.setattr(
        create_ops,
        "_get_repo_info",
        lambda **_: {
            **json.loads(create_ops._repo_patch_payload()),
            "default_branch": "main",
            "visibility": "public",
            "security_and_analysis": {
                "secret_scanning": {"status": "enabled"},
                "secret_scanning_push_protection": {"status": "enabled"},
            },
        },
    )
    # The list endpoint returns full rules but never bypass_actors.
    summary_item = {k: v for k, v in detailed.items() if k != "bypass_actors"}
    monkeypatch.setattr(create_ops, "_list_repo_rulesets", lambda **_: [summary_item])
    fetched: list[int] = []

    def _get(**kw: object) -> dict[str, object]:
        fetched.append(int(kw["ruleset_id"]))  # type: ignore[call-overload]
        return detailed

    monkeypatch.setattr(create_ops, "_get_repo_ruleset", _get)
    monkeypatch.setattr(
        create_ops, "_legacy_branch_protection_exists", lambda **_: False
    )
    monkeypatch.setattr(
        create_ops, "_optional_endpoint_feature_enabled", lambda **_: (True, "enabled")
    )
    lines: list[str] = []
    summary = create_ops._check_settings(
        repo_dir=Path("/tmp/repo"), env={}, repo="acme/r", out=lines.append, gate=ROOK
    )
    return summary, lines, fetched


def test_check_rules_gate_fetches_detail_and_flags_bypass_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detailed = json.loads(create_ops._default_branch_ruleset_payload(gate=ROOK))
    detailed["id"] = 123
    detailed["bypass_actors"] = [BYPASS_ACTOR]
    summary, lines, fetched = _check_settings_with_gate(monkeypatch, detailed)
    assert fetched == [123]
    assert summary.failed == 1
    assert any(
        line.startswith("DRIFT managed default-branch ruleset: bypass_actors")
        for line in lines
    )

    detailed["bypass_actors"] = []
    summary, lines, _ = _check_settings_with_gate(monkeypatch, detailed)
    assert summary.failed == 0
    assert "PASS  managed default-branch ruleset" in lines


def test_check_rules_gate_unreadable_bypass_is_unknown_and_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detailed = json.loads(create_ops._default_branch_ruleset_payload(gate=ROOK))
    detailed["id"] = 123
    del detailed["bypass_actors"]
    summary, lines, _ = _check_settings_with_gate(monkeypatch, detailed)
    assert summary.failed == 1
    assert any(
        line.startswith("UNKNOWN managed default-branch ruleset: bypass_actors")
        for line in lines
    )
    assert "PASS  managed default-branch ruleset" not in lines


@pytest.mark.parametrize("branch", ["rel?ase", "[mb]ain", "a[b", "a]b", "gate?"])
def test_gate_branch_refuses_fnmatch_metacharacters(branch: str) -> None:
    with pytest.raises(RuntimeError, match="plain branch name"):
        create_ops._gate_ruleset_payload(branch=branch, gate=ROOK)


def test_cli_apply_gate_refuses_fnmatch_branch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    rc = main(["apply", "gate", "--repo", "acme/r", "--branch", "rel?ase", "--apply"])
    assert rc == 1
    assert "plain branch name" in capsys.readouterr().err
    assert fake.writes == []


# --- apply gate --remove (pilot cleanup) -----------------------------------

PILOT = "gate-pilot/base"


def _our_gate(rid: int = 7, branch: str = PILOT) -> dict[str, object]:
    live = _live_copy(create_ops._gate_ruleset_payload(branch=branch, gate=ROOK))
    live["id"] = rid
    return live


def _remove(fake: FakeGitHub, *, dry_run: bool, lines: list[str]) -> GateRulesetResult:
    return create_ops._remove_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch=PILOT,
        dry_run=dry_run,
        out=lines.append,
    )


def test_remove_gate_deletes_only_the_matching_ruleset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _our_gate(rid=3, branch="other")
    default = {"id": 1, "name": "default-branch (managed by repo-scaffold)"}
    fake = FakeGitHub([default, other, _our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _remove(fake, dry_run=False, lines=lines)
    assert result.action == "removed 7"
    assert [(m, e) for m, e, _ in fake.writes] == [
        ("DELETE", "/repos/acme/r/rulesets/7")
    ]
    assert f"Deleted ruleset 7 {create_ops._gate_ruleset_name(PILOT)!r}." in lines


def test_remove_gate_no_match_is_nothing_to_remove(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=3, branch="other")])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _remove(fake, dry_run=False, lines=lines)
    assert result.action == "nothing to remove"
    assert lines[-1].endswith(": nothing to remove")
    assert fake.writes == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["conditions"]["ref_name"].update(include=["~DEFAULT_BRANCH"]),
        lambda r: r["conditions"]["ref_name"].update(
            include=["refs/heads/gate-pilot/base", "refs/heads/main"]
        ),
        lambda r: r["conditions"]["ref_name"].update(include=["refs/heads/main"]),
        lambda r: r["conditions"]["ref_name"].update(exclude=["refs/heads/x"]),
        lambda r: r["conditions"].update(repository_name={"include": ["~ALL"]}),
        lambda r: r.update(target="tag"),
        lambda r: r.update(conditions=None),
        lambda r: r["conditions"].update(ref_name="refs/heads/gate-pilot/base"),
    ],
)
def test_remove_gate_refuses_name_collision_with_other_target(
    monkeypatch: pytest.MonkeyPatch, mutate: object
) -> None:
    impostor = _our_gate(rid=9)
    mutate(impostor)  # type: ignore[operator]
    fake = FakeGitHub([impostor])
    monkeypatch.setattr(create_ops, "_api", fake)
    for dry_run in (False, True):
        with pytest.raises(RuntimeError, match="Refusing to remove ruleset 9"):
            _remove(fake, dry_run=dry_run, lines=[])
    assert fake.writes == []


def test_remove_gate_refuses_duplicate_names(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([_our_gate(rid=7), _our_gate(rid=8)])
    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="2 rulesets on acme/r are named"):
        _remove(fake, dry_run=False, lines=[])
    assert fake.writes == []


def test_remove_gate_dry_run_prints_id_and_never_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    result = _remove(fake, dry_run=True, lines=lines)
    assert result.action == "planned remove 7"
    assert lines == [
        f"[dry-run] would delete merge-gate ruleset 7 "
        f"{create_ops._gate_ruleset_name(PILOT)!r} on acme/r "
        f"(targets refs/heads/{PILOT})"
    ]
    assert fake.writes == []


def test_remove_gate_rejects_pattern_branch_and_bad_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(RuntimeError, match="plain branch name"):
        create_ops._remove_gate_ruleset(
            repo_dir=Path("."),
            env={},
            repo="acme/r",
            branch="gate-*",
            dry_run=True,
            out=lambda _l: None,
        )
    assert fake.reads == []
    fake.rulesets = [{"id": "x", "name": create_ops._gate_ruleset_name(PILOT)}]
    with pytest.raises(RuntimeError, match="missing a numeric id"):
        _remove(fake, dry_run=True, lines=[])


def test_remove_gate_api_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)
    fake.fail_list = "HTTP 403: Upgrade to GitHub Pro or make this repository public"
    with pytest.raises(RuntimeError, match="private repo on Free plan"):
        _remove(fake, dry_run=True, lines=[])
    fake.fail_list = None
    fake.fail_write = "HTTP 500: boom"
    with pytest.raises(RuntimeError, match="HTTP 500: boom"):
        _remove(fake, dry_run=False, lines=[])

    def _get_fails(**_kw: object) -> dict[str, object]:
        raise RuntimeError("HTTP 404: Not Found")

    monkeypatch.setattr(create_ops, "_get_repo_ruleset", _get_fails)
    with pytest.raises(RuntimeError, match="HTTP 404"):
        _remove(fake, dry_run=True, lines=[])


def test_remove_gate_ruleset_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    result = create_ops.remove_gate_ruleset(
        repo_dir=Path("."), repo="acme/r", branch=PILOT, dry_run=True, out=print
    )
    assert result.action == "nothing to remove"


def _cli_remove_setup(
    monkeypatch: pytest.MonkeyPatch, rulesets: list[dict[str, object]]
) -> FakeGitHub:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {"GH_TOKEN": "x"})
    monkeypatch.setattr(create_ops, "_ensure_gh_auth", lambda _d, _e: None)
    fake = FakeGitHub(rulesets)
    monkeypatch.setattr(create_ops, "_api", fake)
    return fake


def test_cli_apply_gate_remove_previews_then_deletes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _cli_remove_setup(monkeypatch, [_our_gate(rid=7)])
    argv = ["apply", "gate", "--repo", "acme/r", "--branch", PILOT, "--remove"]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "would delete merge-gate ruleset 7" in out
    assert "action: planned remove 7" in out
    assert "mode: dry-run" in out
    assert fake.writes == []

    assert main([*argv, "--apply"]) == 0
    out = capsys.readouterr().out
    assert "action: removed 7" in out
    assert "mode: dry-run" not in out
    assert [m for m, _e, _b in fake.writes] == ["DELETE"]


def test_cli_apply_gate_remove_nothing_and_refusal_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["apply", "gate", "--repo", "acme/r", "--branch", PILOT, "--remove"]
    _cli_remove_setup(monkeypatch, [])
    assert main([*argv, "--apply"]) == 0
    assert "nothing to remove" in capsys.readouterr().out

    impostor = _our_gate(rid=9)
    impostor["conditions"] = {
        "ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}
    }
    fake = _cli_remove_setup(monkeypatch, [impostor])
    assert main([*argv, "--apply"]) == 1
    assert "Refusing to remove ruleset 9" in capsys.readouterr().err
    assert fake.writes == []

    assert main([*argv, "--approvals", "1"]) == 2
    assert "--approvals cannot be used with --remove" in capsys.readouterr().err


# --- check gate (read-only, for the runbook) -------------------------------


def _check(
    fake: FakeGitHub, lines: list[str], gate: GateProfile = ROOK
) -> create_ops.GateCheckSummary:
    return create_ops._check_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch=PILOT,
        gate=gate,
        out=lines.append,
    )


def _only_gets(fake: FakeGitHub) -> None:
    assert fake.writes == []
    assert all(
        e == "/repos/acme/r" or e.startswith("/repos/acme/r/rulesets")
        for e in fake.reads
    )


def test_check_gate_clean_prints_fields_and_exits_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([{"id": 1, "name": "other"}, _our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 0
    assert (summary.ruleset_id, summary.found, summary.drifts) == (7, True, ())
    assert lines[1:] == [
        "ruleset id: 7",
        "  enforcement: 'active'",
        "  target: 'branch'",
        f"  target refs include: ['refs/heads/{PILOT}']",
        "  target refs exclude: []",
        "  bypass_actors: []",
        "  required check 'check-sop': integration_id 15368",
        "  required check 'validate-pr': integration_id 15368",
        "  required check 'rook-approved': integration_id 5973496",
        "  required approvals: 1",
        "  require_last_push_approval: True",
        "  require_extra_approval_for_unattributed_changes: True",
        "PASS  merge-gate ruleset",
    ]
    _only_gets(fake)


def _set_pr_param(live: dict[str, object], key: str, value: object) -> None:
    _rules(live)["pull_request"]["parameters"][key] = value  # type: ignore[index]


def _set_checks(live: dict[str, object], entries: list[dict[str, object]]) -> None:
    _rules(live)["required_status_checks"]["parameters"][  # type: ignore[index]
        "required_status_checks"
    ] = entries


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda r: r.update(enforcement="evaluate"),
            "enforcement expected 'active' got 'evaluate'",
        ),
        (
            lambda r: r.update(enforcement="disabled"),
            "enforcement expected 'active' got 'disabled'",
        ),
        (
            lambda r: r["conditions"]["ref_name"].update(include=["~DEFAULT_BRANCH"]),
            "conditions.ref_name expected",
        ),
        (
            lambda r: r["conditions"]["ref_name"].update(
                include=[f"refs/heads/{PILOT}", "refs/heads/main"]
            ),
            "conditions.ref_name expected",
        ),
        (
            lambda r: r["conditions"]["ref_name"].update(exclude=["refs/heads/x"]),
            "conditions.ref_name expected",
        ),
        (
            lambda r: r["conditions"].update(repository_name={"include": ["~ALL"]}),
            "conditions.repository_name unexpected",
        ),
        (
            lambda r: r.update(bypass_actors=[BYPASS_ACTOR]),
            "bypass_actors expected [] got",
        ),
        (
            lambda r: _set_checks(r, [{"context": "rook-approved"}]),
            "required_status_checks unexpected 'rook-approved'",
        ),
        (
            lambda r: _set_checks(
                r, [{"context": "rook-approved", "integration_id": 1}]
            ),
            "required_status_checks unexpected 'rook-approved'@1",
        ),
        (
            lambda r: _set_checks(r, []),
            "required_status_checks missing 'rook-approved'@5973496",
        ),
        (
            lambda r: _set_pr_param(r, "required_approving_review_count", 0),
            "pull_request.required_approving_review_count expected 1 got 0",
        ),
    ],
)
def test_check_gate_flags_each_drift_field(
    monkeypatch: pytest.MonkeyPatch, mutate: object, expected: str
) -> None:
    live = _our_gate(rid=7)
    mutate(live)  # type: ignore[operator]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 1
    assert any(d.startswith(expected) for d in summary.drifts), summary.drifts
    assert any(
        line.startswith(f"DRIFT merge-gate ruleset: {expected}") for line in lines
    )
    assert "PASS  merge-gate ruleset" not in lines
    _only_gets(fake)


def test_check_gate_approvals_override_is_the_expected_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])  # live ruleset has 1 approval
    monkeypatch.setattr(create_ops, "_api", fake)
    two = resolve_gate_profile("rook", approvals=2)
    assert two is not None
    summary = _check(fake, [], gate=two)
    assert summary.drifts == (
        "pull_request.required_approving_review_count expected 2 got 1",
    )
    live = _our_gate(rid=7)
    _set_pr_param(live, "required_approving_review_count", 2)
    fake.rulesets = [live]
    assert _check(fake, [], gate=two).exit_code == 0


def test_check_gate_shows_missing_and_wrong_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _our_gate(rid=7)
    _set_checks(live, [])
    live["rules"] = [r for r in live["rules"] if r["type"] != "pull_request"]  # type: ignore[attr-defined]
    live["conditions"] = None
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    assert _check(fake, lines).exit_code == 1
    assert "  target refs: None" in lines
    assert "  required check 'rook-approved': missing" in lines
    assert "  required approvals: None" in lines


def test_check_gate_missing_ruleset_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([_our_gate(rid=3, branch="other")])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert (summary.found, summary.exit_code) == (False, 1)
    assert lines[-1].startswith("DRIFT merge-gate ruleset: no ruleset named")
    _only_gets(fake)


def test_check_gate_duplicate_names_is_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([_our_gate(rid=7), _our_gate(rid=8)])
    monkeypatch.setattr(create_ops, "_api", fake)
    summary = _check(fake, [])
    assert summary.exit_code == 1
    assert summary.drifts == (
        f"2 rulesets named {create_ops._gate_ruleset_name(PILOT)!r}",
    )


def test_check_gate_plan_gated_is_unprotected_exit_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #434: the plan refusing rulesets means nothing gates merges: FAIL, exit 1.
    fake = FakeGitHub([_our_gate(rid=7)])
    fake.fail_list = "HTTP 403: Upgrade to GitHub Pro or make this repository public"
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 1
    assert summary.unknowns == ()
    assert summary.drifts == (create_ops.UNPROTECTED_DETAIL,)
    assert lines[-1] == f"FAIL  merge-gate ruleset: {create_ops.UNPROTECTED_DETAIL}"


def test_check_gate_list_error_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])
    fake.fail_list = "HTTP 403: Resource not accessible by personal access token"
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 3
    assert lines[-1] == (
        "UNKNOWN merge-gate ruleset: could not verify: rulesets read failed: "
        "HTTP 403: Resource not accessible by personal access token"
    )


def test_check_gate_detail_error_and_bad_json_exit_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)

    def _boom(**_kw: object) -> dict[str, object]:
        raise RuntimeError("HTTP 404: Not Found")

    monkeypatch.setattr(create_ops, "_get_repo_ruleset", _boom)
    summary = _check(fake, [])
    assert (summary.exit_code, summary.ruleset_id) == (3, 7)
    assert "HTTP 404: Not Found" in summary.unknowns[0]

    def _bad_json(**kw: object) -> subprocess.CompletedProcess[str]:
        return _cp("not json")

    monkeypatch.setattr(create_ops, "_api", _bad_json)
    assert _check(fake, []).exit_code == 3


def test_check_gate_unreadable_bypass_exits_3_and_wins_over_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _our_gate(rid=7)
    del live["bypass_actors"]
    live["enforcement"] = "evaluate"
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 3
    assert summary.drifts == ("enforcement expected 'active' got 'evaluate'",)
    assert "  bypass_actors: (not returned by the API)" in lines
    assert any(
        line.startswith("UNKNOWN merge-gate ruleset: could not verify: bypass_actors")
        for line in lines
    )


def test_check_gate_non_numeric_id_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([{"id": "x", "name": create_ops._gate_ruleset_name(PILOT)}])
    monkeypatch.setattr(create_ops, "_api", fake)
    assert _check(fake, []).exit_code == 3


def test_check_gate_rejects_pattern_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(create_ops, "_api", fake)
    with pytest.raises(ValueError, match="plain branch name"):
        create_ops._check_gate_ruleset(
            repo_dir=Path("."),
            env={},
            repo="acme/r",
            branch="g?",
            gate=ROOK,
            out=lambda _l: None,
        )
    assert fake.reads == []


def test_cli_check_gate_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["check", "gate", "--repo", "acme/r", "--branch", PILOT]
    fake = _cli_remove_setup(monkeypatch, [_our_gate(rid=7)])
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "PASS  merge-gate ruleset" in out and "found: True" in out

    assert main([*argv, "--approvals", "2"]) == 1
    assert "expected 2 got 1" in capsys.readouterr().out

    fake.rulesets = []
    assert main(argv) == 1
    assert "found: False" in capsys.readouterr().out

    fake.fail_list = "HTTP 502: Bad Gateway"
    assert main(argv) == 3
    out = capsys.readouterr().out
    assert "could not verify: rulesets read failed: HTTP 502: Bad Gateway" in out
    assert "checks unverified: 1" in out
    assert fake.writes == []

    assert main([*argv, "--approvals", "11"]) == 2
    assert main(["check", "gate", "--repo", "acme/r", "--branch", "x*"]) == 2


def test_cli_check_gate_auth_failure_exits_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(create_ops, "_ensure_tools", lambda: None)
    monkeypatch.setattr(create_ops, "_build_env", lambda _d: {})

    def _no_auth(_d: object, _e: object) -> None:
        raise RuntimeError("Authenticate first")

    monkeypatch.setattr(create_ops, "_ensure_gh_auth", _no_auth)
    assert main(["check", "gate", "--repo", "acme/r", "--branch", PILOT]) == 3
    assert "could not verify: Authenticate first" in capsys.readouterr().out


# --- approvals 0: review-only flags off (#384 T1b) -------------------------


def _pr_params(payload: dict[str, object]) -> dict[str, object]:
    rules = payload["rules"]
    assert isinstance(rules, list)
    (rule,) = [r for r in rules if r["type"] == "pull_request"]
    params = rule["parameters"]
    assert isinstance(params, dict)
    return params


def test_gate_payload_sends_unattributed_flag_explicitly() -> None:
    params = _pr_params(create_ops._gate_ruleset_payload(branch=PILOT, gate=ROOK))
    assert params["require_last_push_approval"] is True
    assert params["require_extra_approval_for_unattributed_changes"] is True


def test_approvals_zero_turns_off_review_only_flags() -> None:
    gate = resolve_gate_profile("rook", approvals=0)
    assert gate is not None
    assert gate.required_approving_review_count == 0
    assert gate.require_last_push_approval is False
    assert gate.require_extra_approval_for_unattributed_changes is False
    assert gate.app_checks == ROOK.app_checks
    params = _pr_params(create_ops._gate_ruleset_payload(branch=PILOT, gate=gate))
    assert params["required_approving_review_count"] == 0
    assert params["require_last_push_approval"] is False
    assert params["require_extra_approval_for_unattributed_changes"] is False


@pytest.mark.parametrize("approvals", [1, 2])
def test_approvals_above_zero_keeps_review_only_flags(approvals: int) -> None:
    gate = resolve_gate_profile("rook", approvals=approvals)
    assert gate is not None
    assert gate.require_last_push_approval is True
    assert gate.require_extra_approval_for_unattributed_changes is True


def test_default_payload_without_gate_omits_unattributed_flag() -> None:
    params = create_ops._pull_request_rule_parameters(None)
    assert "require_extra_approval_for_unattributed_changes" not in params


def test_ruleset_drift_flags_github_default_unattributed_on_approvals_zero() -> None:
    # The live #384 pilot ruleset: approvals 0 but GitHub's defaults left both
    # review-only flags on. Drift must show it so apply rewrites them.
    gate = resolve_gate_profile("rook", approvals=0)
    assert gate is not None
    desired = create_ops._gate_ruleset_payload(branch=PILOT, gate=gate)
    actual = _live_copy(create_ops._gate_ruleset_payload(branch=PILOT, gate=ROOK))
    _pr_params(actual)["required_approving_review_count"] = 0
    drifts = create_ops._ruleset_drift(desired, actual)
    assert any("require_last_push_approval" in d for d in drifts)
    assert any("require_extra_approval_for_unattributed_changes" in d for d in drifts)
    assert not any("required_approving_review_count" in d for d in drifts)


def test_check_gate_approvals_zero_passes_on_applied_value_and_prints_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = resolve_gate_profile("rook", approvals=0)
    assert gate is not None
    live = _live_copy(create_ops._gate_ruleset_payload(branch=PILOT, gate=gate))
    live["id"] = 7
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines, gate)
    assert summary.exit_code == 0
    assert "  require_last_push_approval: False" in lines
    assert "  require_extra_approval_for_unattributed_changes: False" in lines
    _only_gets(fake)

    stale = _our_gate(rid=7)  # approvals 1 defaults: both flags True
    _pr_params(stale)["required_approving_review_count"] = 0
    fake = FakeGitHub([stale])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines = []
    summary = _check(fake, lines, gate)
    assert summary.exit_code == 1
    assert any(
        "require_extra_approval_for_unattributed_changes" in d for d in summary.drifts
    )


# --- SOP checks pinned to GitHub Actions under a gate (#397) ---------------


def test_github_actions_app_id_is_15368() -> None:
    assert GITHUB_ACTIONS_APP_INTEGRATION_ID == 15368
    assert create_ops.ACTIONS_PINNED_CHECKS == (
        ("check-sop", 15368),
        ("validate-pr", 15368),
    )


def test_without_gate_sop_checks_stay_unpinned() -> None:
    entries = create_ops._required_status_check_entries(
        ["check-sop", "validate-pr"], None
    )
    assert entries == [{"context": "check-sop"}, {"context": "validate-pr"}]
    checks = _rules(create_ops._default_branch_ruleset_payload(languages=["go"]))[
        "required_status_checks"
    ]["parameters"][
        "required_status_checks"
    ]  # type: ignore[index]
    assert checks == [
        {"context": "check-sop"},
        {"context": "validate-pr"},
        {"context": "go"},
    ]


def test_approvals_override_keeps_sop_pins() -> None:
    for approvals in (0, 2):
        gate = resolve_gate_profile("rook", approvals=approvals)
        assert gate is not None
        assert gate.app_checks[:2] == create_ops.ACTIONS_PINNED_CHECKS


def test_default_payload_with_gate_pins_sop_checks_once() -> None:
    checks = _rules(
        create_ops._default_branch_ruleset_payload(languages=["go"], gate=ROOK)
    )["required_status_checks"]["parameters"][
        "required_status_checks"
    ]  # type: ignore[index]
    assert checks == [*SOP_PINNED, GO_PINNED, PINNED]


@pytest.mark.parametrize("context", ["check-sop", "validate-pr"])
def test_compare_baseline_with_gate_flags_unpinned_sop_check(context: str) -> None:
    ruleset = _managed_ruleset(ROOK)
    entries = _rules(ruleset)["required_status_checks"]["parameters"][
        "required_status_checks"
    ]  # type: ignore[index]
    for entry in entries:  # type: ignore[union-attr]
        if entry["context"] == context:
            del entry["integration_id"]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == [
        f"required_status_checks {context!r} expected integration_id 15368 got None"
    ]


def test_compare_baseline_with_gate_flags_sop_check_pinned_elsewhere() -> None:
    ruleset = _managed_ruleset(ROOK)
    entries = _rules(ruleset)["required_status_checks"]["parameters"][
        "required_status_checks"
    ]  # type: ignore[index]
    entries[0]["integration_id"] = 999  # type: ignore[index]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert drifts == [
        "required_status_checks 'check-sop' expected integration_id 15368 got 999"
    ]


def test_compare_baseline_with_gate_flags_old_unpinned_ruleset() -> None:
    # A ruleset applied with --gate before #397: rook-approved pinned only.
    ruleset = _managed_ruleset(ROOK)
    entries = _rules(ruleset)["required_status_checks"]["parameters"][
        "required_status_checks"
    ]  # type: ignore[index]
    for entry in entries:  # type: ignore[union-attr]
        if entry["context"] in ("check-sop", "validate-pr"):
            del entry["integration_id"]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["go"], gate=ROOK
    )
    assert len(drifts) == 2
    assert all("expected integration_id 15368 got None" in d for d in drifts)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (
            {"context": "check-sop"},
            "required_status_checks missing 'check-sop'@15368",
        ),
        (
            {"context": "validate-pr", "integration_id": 1},
            "required_status_checks missing 'validate-pr'@15368",
        ),
    ],
)
def test_ruleset_drift_flags_sop_pin_on_gate_ruleset(
    entry: dict[str, object], expected: str
) -> None:
    desired = create_ops._gate_ruleset_payload(branch=PILOT, gate=ROOK)
    live = _live_copy(desired)
    checks = [e for e in SOP_PINNED if e["context"] != entry["context"]] + [
        entry,
        PINNED,
    ]
    _set_checks(live, checks)
    drifts = create_ops._ruleset_drift(desired, live)
    assert expected in drifts
    assert any(d.startswith("required_status_checks unexpected") for d in drifts)


def test_check_gate_flags_unpinned_sop_check(monkeypatch: pytest.MonkeyPatch) -> None:
    live = _our_gate(rid=7)
    _set_checks(live, [{"context": "check-sop"}, SOP_PINNED[1], PINNED])
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check(fake, lines)
    assert summary.exit_code == 1
    assert "  required check 'check-sop': integration_id None" in lines
    assert (
        "DRIFT merge-gate ruleset: required_status_checks missing 'check-sop'@15368"
        in lines
    )
    _only_gets(fake)


def test_gate_status_contexts_exclude_actions_pins() -> None:
    assert create_ops.GATE_STATUS_CONTEXTS == frozenset({"rook-approved"})


# --- check gate on the default branch (#397) --------------------------------

DEFAULT_NAME = "default-branch (managed by repo-scaffold)"


def _live_default(
    rid: int = 11, gate: GateProfile = ROOK, languages: list[str] | None = None
) -> dict[str, object]:
    live = _live_copy(
        json.loads(
            create_ops._default_branch_ruleset_payload(
                languages=languages if languages is not None else ["go"], gate=gate
            )
        )
    )
    live["id"] = rid
    return live


def _check_default(
    fake: FakeGitHub,
    lines: list[str],
    *,
    gate: GateProfile = ROOK,
    languages: object = None,
) -> create_ops.GateCheckSummary:
    return create_ops._check_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch="main",
        gate=gate,
        out=lines.append,
        languages=["go"] if languages is None else languages,  # type: ignore[arg-type]
    )


def test_check_gate_default_branch_clean_exits_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7, branch="main"), _live_default()])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines)
    assert summary.exit_code == 0
    assert (summary.ruleset_name, summary.ruleset_id) == (DEFAULT_NAME, 11)
    assert lines == [
        f"check default-branch ruleset {DEFAULT_NAME!r} on acme/r",
        "ruleset id: 11",
        "  enforcement: 'active'",
        "  target: 'branch'",
        "  target refs include: ['~DEFAULT_BRANCH']",
        "  target refs exclude: []",
        "  bypass_actors: []",
        "  required check 'check-sop': integration_id 15368",
        "  required check 'validate-pr': integration_id 15368",
        "  required check 'rook-approved': integration_id 5973496",
        "  required check 'go': integration_id 15368",
        "  required approvals: 1",
        "  require_last_push_approval: True",
        "  require_extra_approval_for_unattributed_changes: True",
        "PASS  default-branch ruleset",
    ]
    assert fake.reads[0] == "/repos/acme/r"
    _only_gets(fake)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda r: _set_checks(
                r,
                [
                    {"context": "check-sop"},
                    SOP_PINNED[1],
                    {"context": "go"},
                    PINNED,
                ],
            ),
            "required_status_checks missing 'check-sop'@15368",
        ),
        (
            lambda r: _set_pr_param(r, "required_approving_review_count", 0),
            "pull_request.required_approving_review_count expected 1 got 0",
        ),
        (
            lambda r: r.update(bypass_actors=[BYPASS_ACTOR]),
            "bypass_actors expected [] got",
        ),
        (
            lambda r: r.update(
                rules=[x for x in r["rules"] if x["type"] != "code_scanning"]
            ),
            "missing rule: code_scanning",
        ),
    ],
)
def test_check_gate_default_branch_flags_drift(
    monkeypatch: pytest.MonkeyPatch, mutate: object, expected: str
) -> None:
    live = _live_default()
    mutate(live)  # type: ignore[operator]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines)
    assert summary.exit_code == 1
    assert any(d.startswith(expected) for d in summary.drifts), summary.drifts
    assert any(
        line.startswith(f"DRIFT default-branch ruleset: {expected}") for line in lines
    )
    _only_gets(fake)


def test_check_gate_default_branch_ungated_ruleset_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # apply rules without --gate: no pins, no reviews -> the gate is not on.
    live = _live_default()
    fresh = _live_copy(
        json.loads(create_ops._default_branch_ruleset_payload(languages=["go"]))
    )
    live["rules"] = fresh["rules"]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    summary = _check_default(fake, [])
    assert summary.exit_code == 1
    assert "required_status_checks missing 'validate-pr'@15368" in summary.drifts
    assert "required_status_checks missing 'rook-approved'@5973496" in summary.drifts


def test_check_gate_default_branch_language_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_live_default(languages=["python"])])
    monkeypatch.setattr(create_ops, "_api", fake)
    assert _check_default(fake, [], languages=["python"]).exit_code == 0
    summary = _check_default(fake, [], languages=["go"])
    assert summary.exit_code == 1
    assert "required_status_checks missing 'go'@15368" in summary.drifts
    assert "required_status_checks unexpected 'python (lint)'@15368" in summary.drifts


def test_check_gate_resolves_languages_only_for_default_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def _langs() -> list[str]:
        calls.append(1)
        return ["go"]

    fake = FakeGitHub([_our_gate(rid=7), _live_default()])
    monkeypatch.setattr(create_ops, "_api", fake)
    assert _check(fake, []).exit_code == 0
    assert calls == []
    assert _check_default(fake, [], languages=_langs).exit_code == 0
    assert calls == [1]


def test_check_gate_default_branch_missing_and_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7, branch="main")])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines)
    assert (summary.found, summary.exit_code) == (False, 1)
    assert (
        lines[-1] == f"DRIFT default-branch ruleset: no ruleset named {DEFAULT_NAME!r}"
    )

    fake.rulesets = [_live_default(rid=11), _live_default(rid=12)]
    summary = _check_default(fake, [])
    assert summary.exit_code == 1
    assert summary.drifts == (f"2 rulesets named {DEFAULT_NAME!r}",)
    _only_gets(fake)


def test_check_gate_repo_read_error_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    def _repo_fails(**kw: object) -> subprocess.CompletedProcess[str]:
        assert kw["method"] == "GET"
        return _cp(rc=1, stderr="HTTP 404: Not Found")

    monkeypatch.setattr(create_ops, "_api", _repo_fails)
    lines: list[str] = []
    summary = _check_default(fake=FakeGitHub(), lines=lines)
    assert summary.exit_code == 3
    assert lines == [
        f"check merge-gate ruleset {create_ops._gate_ruleset_name('main')!r} on acme/r",
        "UNKNOWN merge-gate ruleset: could not verify: HTTP 404: Not Found",
    ]

    fake = FakeGitHub([_live_default()])
    fake.default_branch = ""
    monkeypatch.setattr(create_ops, "_api", fake)
    summary = _check_default(fake, [])
    assert summary.exit_code == 3
    assert "cannot read the default branch of acme/r" in summary.unknowns[0]


def test_check_gate_default_branch_unreadable_bypass_exits_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _live_default()
    del live["bypass_actors"]
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    assert _check_default(fake, lines).exit_code == 3
    assert any(
        line.startswith("UNKNOWN default-branch ruleset: could not verify: bypass")
        for line in lines
    )


def test_check_gate_non_default_branch_named_like_default_is_merge_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7, branch="main"), _live_default()])
    fake.default_branch = "trunk"
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines)
    assert summary.exit_code == 0
    assert summary.ruleset_id == 7
    assert lines[-1] == "PASS  merge-gate ruleset"


def test_cli_check_gate_default_branch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    fake = _cli_remove_setup(monkeypatch, [_live_default()])
    assert main([*argv, "--languages", "go"]) == 0
    out = capsys.readouterr().out
    assert "PASS  default-branch ruleset" in out
    assert f"ruleset: {DEFAULT_NAME}" in out and "found: True" in out

    seen: list[tuple[Path, str]] = []

    def _resolve(repo_dir: Path, repo: str, **_kw: object) -> list[str]:
        seen.append((repo_dir, repo))
        return ["go"]

    monkeypatch.setattr("repo_scaffold.cli.resolve_languages_for_repo", _resolve)
    assert main(argv) == 0
    assert seen == [(Path.cwd(), "acme/r")]
    capsys.readouterr()

    assert main([*argv, "--languages", "python"]) == 1
    assert "required_status_checks missing 'python (lint)'" in capsys.readouterr().out

    assert main([*argv, "--languages", "go", "--approvals", "0"]) == 1
    assert "expected 0 got 1" in capsys.readouterr().out

    fake.rulesets = []
    assert main([*argv, "--languages", "go"]) == 1
    assert "found: False" in capsys.readouterr().out
    assert fake.writes == []


# --- code_quality: strict, with a repo-config / flag opt-out (#403) ---------


def _without_code_quality(live: dict[str, object]) -> dict[str, object]:
    rules = live["rules"]
    assert isinstance(rules, list)
    live["rules"] = [r for r in rules if r["type"] != "code_quality"]
    return live


def _wrong_code_quality(live: dict[str, object]) -> dict[str, object]:
    for rule in live["rules"]:  # type: ignore[union-attr]
        if rule["type"] == "code_quality":
            rule["parameters"] = {
                "code_quality_tools": [{"tool": "CodeQL", "severity": "errors"}]
            }
    return live


def _check_default_opt(
    fake: FakeGitHub, lines: list[str], opt_out: str | None
) -> create_ops.GateCheckSummary:
    return create_ops._check_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch="main",
        gate=ROOK,
        out=lines.append,
        languages=["go"],
        code_quality_opt_out=opt_out,
    )


def test_check_gate_default_branch_missing_code_quality_is_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_without_code_quality(_live_default())])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines)
    assert summary.exit_code == 1
    assert summary.drifts == ("missing rule: code_quality",)
    assert "DRIFT default-branch ruleset: missing rule: code_quality" in lines
    assert not any(line.startswith(("SKIP", "NOTE")) for line in lines)
    _only_gets(fake)


@pytest.mark.parametrize("source", [".repo-scaffold.yml", "--no-code-quality"])
def test_check_gate_default_branch_opted_out_missing_code_quality_is_skip(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    fake = FakeGitHub([_without_code_quality(_live_default())])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default_opt(fake, lines, source)
    assert summary.exit_code == 0, summary.drifts
    assert f"SKIP  code_quality: disabled by {source}" in lines
    assert "PASS  default-branch ruleset" in lines
    _only_gets(fake)


@pytest.mark.parametrize("source", [None, ".repo-scaffold.yml", "--no-code-quality"])
def test_check_gate_default_branch_wrong_code_quality_always_drifts(
    monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    fake = FakeGitHub([_wrong_code_quality(_live_default())])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default_opt(fake, lines, source)
    assert summary.exit_code == 1
    assert any(d.startswith("code_quality.code_quality_tools") for d in summary.drifts)
    assert not any(line.startswith("SKIP") for line in lines)
    _only_gets(fake)


def test_check_gate_default_branch_opted_out_still_checks_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _without_code_quality(_live_default())
    _set_pr_param(live, "required_approving_review_count", 0)
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    summary = _check_default_opt(fake, [], ".repo-scaffold.yml")
    assert summary.exit_code == 1
    assert any(
        d.startswith("pull_request.required_approving_review_count expected 1 got 0")
        for d in summary.drifts
    ), summary.drifts


def test_check_gate_opted_out_with_rule_present_passes_without_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_live_default()])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    assert _check_default_opt(fake, lines, "--no-code-quality").exit_code == 0
    assert not any(line.startswith("SKIP") for line in lines)


def test_check_gate_merge_gate_branch_never_prints_code_quality_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub([_our_gate(rid=7)])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = create_ops._check_gate_ruleset(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        branch=PILOT,
        gate=ROOK,
        out=lines.append,
        code_quality_opt_out="--no-code-quality",
    )
    assert summary.exit_code == 0
    assert not any(line.startswith(("SKIP", "NOTE")) for line in lines)


def test_lacks_code_quality_rule() -> None:
    assert create_ops._lacks_code_quality_rule({"rules": [{"type": "creation"}]})
    assert not create_ops._lacks_code_quality_rule(
        {"rules": [{"type": "code_quality"}]}
    )
    assert not create_ops._lacks_code_quality_rule({})


def _clone_with_config(tmp_path: Path, config: str | None) -> Path:
    repo_dir = tmp_path / "clone"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/acme/r.git\n'
    )
    if config is not None:
        (repo_dir / ".repo-scaffold.yml").write_text(config)
    return repo_dir


def test_cli_check_gate_missing_code_quality_is_drift_without_opt_out(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(_clone_with_config(tmp_path, None))
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    fake = _cli_remove_setup(monkeypatch, [_without_code_quality(_live_default())])
    assert main([*argv, "--languages", "go", "--gate", "rook"]) == 1
    out = capsys.readouterr().out
    assert "DRIFT default-branch ruleset: missing rule: code_quality" in out
    assert "SKIP" not in out
    assert fake.writes == []


def test_cli_check_gate_config_opt_out_names_config(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(_clone_with_config(tmp_path, "code_quality: false\n"))
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    fake = _cli_remove_setup(monkeypatch, [_without_code_quality(_live_default())])
    assert main([*argv, "--languages", "go", "--gate", "rook"]) == 0
    out = capsys.readouterr().out
    assert "SKIP  code_quality: disabled by .repo-scaffold.yml" in out
    assert "PASS  default-branch ruleset" in out
    assert fake.writes == []


def test_cli_check_gate_config_ignored_outside_a_verified_clone(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # A config in a directory that is not a clone of acme/r is not trusted.
    (tmp_path / ".repo-scaffold.yml").write_text("code_quality: false\n")
    monkeypatch.chdir(tmp_path)
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    _cli_remove_setup(monkeypatch, [_without_code_quality(_live_default())])
    assert main([*argv, "--languages", "go"]) == 1
    assert "missing rule: code_quality" in capsys.readouterr().out


def test_cli_check_gate_flag_opt_out_names_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # The flag wins over (and does not need) the config.
    monkeypatch.chdir(_clone_with_config(tmp_path, "code_quality: false\n"))
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    fake = _cli_remove_setup(monkeypatch, [_without_code_quality(_live_default())])
    assert main([*argv, "--languages", "go", "--no-code-quality"]) == 0
    out = capsys.readouterr().out
    assert "SKIP  code_quality: disabled by --no-code-quality" in out
    assert fake.writes == []


def test_cli_check_gate_wrong_code_quality_drifts_even_with_opt_out(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(_clone_with_config(tmp_path, "code_quality: false\n"))
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    fake = _cli_remove_setup(monkeypatch, [_wrong_code_quality(_live_default())])
    assert main([*argv, "--languages", "go", "--no-code-quality"]) == 1
    assert "code_quality.code_quality_tools" in capsys.readouterr().out
    assert fake.writes == []


def test_cli_check_gate_accepts_gate_alias(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["check", "gate", "--repo", "acme/r", "--branch", "main"]
    _cli_remove_setup(monkeypatch, [_live_default()])
    assert main([*argv, "--languages", "go", "--gate", "rook"]) == 0
    assert "PASS  default-branch ruleset" in capsys.readouterr().out


def test_cli_check_and_apply_rules_pass_code_quality_opt_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []

    def _capture(**kw: object) -> object:
        calls.append(kw)
        return create_ops.SettingsCheckSummary(
            repo="acme/r", passed=1, failed=0, skipped=0, drifts=(), unverified=()
        )

    monkeypatch.setattr("repo_scaffold.cli.apply_repository_settings", _capture)
    monkeypatch.setattr("repo_scaffold.cli.check_repository_settings", _capture)
    monkeypatch.chdir(_clone_with_config(tmp_path, "code_quality: false\n"))
    for cmd in ("apply", "check"):
        calls.clear()
        assert main([cmd, "rules", "--repo", "acme/r"]) == 0
        assert calls[-1]["code_quality_opt_out"] == ".repo-scaffold.yml"
        calls.clear()
        assert main([cmd, "rules", "--repo", "acme/r", "--no-code-quality"]) == 0
        assert calls[-1]["code_quality_opt_out"] == "--no-code-quality"
    monkeypatch.chdir(_clone_with_config(tmp_path / "strict", None))
    for cmd in ("apply", "check"):
        calls.clear()
        assert main([cmd, "rules", "--repo", "acme/r"]) == 0
        assert "code_quality_opt_out" not in calls[-1]


def test_apply_rules_with_opt_out_sends_fallback_payload_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for rulesets, method in (([], "POST"), ([_live_default()], "PUT")):
        fake = FakeGitHub(rulesets)
        monkeypatch.setattr(create_ops, "_api", fake)
        lines: list[str] = []
        warnings: list[str] = []
        create_ops._sync_default_branch_ruleset(
            repo_dir=Path("."),
            env={},
            repo="acme/r",
            out=lines.append,
            warn=warnings.append,
            languages=["go"],
            gate=ROOK,
            code_quality_opt_out=".repo-scaffold.yml",
        )
        assert len(fake.writes) == 1, fake.writes
        sent_method, _endpoint, body = fake.writes[0]
        assert sent_method == method
        assert body == json.loads(
            create_ops._default_branch_ruleset_payload(
                languages=["go"], include_code_quality=False, gate=ROOK
            )
        )
        assert "SKIP  code_quality: disabled by .repo-scaffold.yml" in lines
        assert warnings == []


def test_apply_rules_rejection_warning_points_at_config_key() -> None:
    warning = create_ops._CODE_QUALITY_REJECTED_WARNING
    assert "code_quality: false" in warning
    assert ".repo-scaffold.yml" in warning


def test_apply_settings_dry_run_with_opt_out_omits_code_quality() -> None:
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("."),
        env={},
        repo="acme/r",
        dry_run=True,
        out=lines.append,
        warn=lines.append,
        gate=ROOK,
        code_quality_opt_out="--no-code-quality",
    )
    text = "\n".join(lines)
    assert "[dry-run] SKIP  code_quality: disabled by --no-code-quality" in text
    assert '"code_quality"' not in text


# --- language CI checks pinned to GitHub Actions under --gate (#400) -------

_NO_GATE_GOLDEN = Path(__file__).parent / "fixtures" / "no_gate_ruleset_payloads.json"
_GOLDEN_LANGS: dict[str, list[str] | None] = {
    "none": None,
    "python": ["python"],
    "go": ["go"],
    "gin": ["gin"],
    "react": ["react"],
    "python,go,react": ["python", "go", "react"],
}


def _status_checks(payload: str | dict[str, object]) -> list[dict[str, object]]:
    return _rules(payload)["required_status_checks"]["parameters"][  # type: ignore[index,return-value]
        "required_status_checks"
    ]


def test_rook_profile_pins_language_checks_to_github_actions() -> None:
    assert ROOK.language_checks_integration_id == GITHUB_ACTIONS_APP_INTEGRATION_ID
    profile = resolve_gate_profile("rook", approvals=0)
    assert profile is not None
    assert profile.language_checks_integration_id == 15368


def test_no_gate_payload_is_byte_identical_to_before_400() -> None:
    # Golden strings were generated from main at efaf3b8, before #400.
    golden = json.loads(_NO_GATE_GOLDEN.read_text(encoding="utf-8"))
    assert len(golden) == 2 * len(_GOLDEN_LANGS)
    for key, langs in _GOLDEN_LANGS.items():
        for code_quality in (True, False):
            payload = create_ops._default_branch_ruleset_payload(
                languages=langs, include_code_quality=code_quality
            )
            assert payload == golden[f"{key}|code_quality={code_quality}"], key
            assert "integration_id" not in payload


@pytest.mark.parametrize(
    "langs",
    [["python"], ["go"], ["gin"], ["react"], ["python", "go", "react"]],
)
def test_rook_gate_pins_every_language_check_to_15368(langs: list[str]) -> None:
    gate = resolve_gate_profile("rook", approvals=0)
    checks = _status_checks(
        create_ops._default_branch_ruleset_payload(languages=langs, gate=gate)
    )
    language_contexts = [
        c["context"] for c in checks if c["context"] in create_ops._LANGUAGE_CI_CONTEXTS
    ]
    assert language_contexts
    for check in checks:
        if check["context"] == "rook-approved":
            assert check["integration_id"] == ROOK_APP_INTEGRATION_ID
        else:
            assert check["integration_id"] == 15368, check
    assert [c["context"] for c in checks] == [
        "check-sop",
        "validate-pr",
        *language_contexts,
        "rook-approved",
    ]


def test_rook_python_payload_pins_all_six_checks() -> None:
    checks = _status_checks(
        create_ops._default_branch_ruleset_payload(languages=["python"], gate=ROOK)
    )
    assert checks == [*SOP_PINNED, *PYTHON_PINNED, PINNED]


def test_app_checks_pin_wins_over_language_pin() -> None:
    gate = GateProfile(
        name="t",
        app_checks=(("go", 7),),
        language_checks_integration_id=15368,
    )
    entries = create_ops._required_status_check_entries(
        ["check-sop", "go", "python (lint)"], gate
    )
    assert entries == [
        {"context": "check-sop"},
        {"context": "go", "integration_id": 7},
        {"context": "python (lint)", "integration_id": 15368},
    ]


def test_profile_without_language_pin_leaves_language_checks_unpinned() -> None:
    gate = GateProfile(name="t")
    entries = create_ops._required_status_check_entries(["python (lint)"], gate)
    assert entries == [{"context": "python (lint)"}]


def test_merge_gate_payload_pins_language_checks() -> None:
    # The rook merge gate requires no language checks, so it is unchanged.
    assert _status_checks(
        create_ops._gate_ruleset_payload(branch=PILOT, gate=ROOK)
    ) == [*SOP_PINNED, PINNED]
    # A language check required on the merge gate is pinned like the default.
    gate = GateProfile(
        name="t",
        app_checks=ROOK.app_checks,
        extra_contexts=("go",),
        language_checks_integration_id=15368,
    )
    assert _status_checks(
        create_ops._gate_ruleset_payload(branch=PILOT, gate=gate)
    ) == [
        GO_PINNED,
        *SOP_PINNED,
        PINNED,
    ]


@pytest.mark.parametrize(
    ("live_pin", "expected"),
    [
        (None, "required_status_checks unexpected 'python (lint)'"),
        (99, "required_status_checks unexpected 'python (lint)'@99"),
    ],
)
def test_check_gate_default_branch_flags_unpinned_language_check(
    monkeypatch: pytest.MonkeyPatch, live_pin: int | None, expected: str
) -> None:
    live = _live_default(languages=["python"])
    entry: dict[str, object] = {"context": "python (lint)"}
    if live_pin is not None:
        entry["integration_id"] = live_pin
    _set_checks(
        live,
        [
            e if e.get("context") != "python (lint)" else entry
            for e in _status_checks(live)
        ],
    )
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    summary = _check_default(fake, lines, languages=["python"])
    assert summary.exit_code == 1
    assert summary.drifts == (
        "required_status_checks missing 'python (lint)'@15368",
        expected,
    )
    assert f"  required check 'python (lint)': integration_id {live_pin!r}" in lines
    assert "  required check 'python (type)': integration_id 15368" in lines
    _only_gets(fake)


def test_check_gate_merge_gate_flags_unpinned_language_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = GateProfile(
        name="t",
        app_checks=ROOK.app_checks,
        extra_contexts=("go",),
        language_checks_integration_id=15368,
    )
    live = _live_copy(create_ops._gate_ruleset_payload(branch=PILOT, gate=gate))
    live["id"] = 7
    fake = FakeGitHub([live])
    monkeypatch.setattr(create_ops, "_api", fake)
    lines: list[str] = []
    assert _check(fake, lines, gate=gate).exit_code == 0
    assert "  required check 'go': integration_id 15368" in lines
    _set_checks(live, [{"context": "go"}, *SOP_PINNED, PINNED])
    summary = _check(fake, [], gate=gate)
    assert summary.exit_code == 1
    assert summary.drifts == (
        "required_status_checks missing 'go'@15368",
        "required_status_checks unexpected 'go'",
    )
    _only_gets(fake)


def test_compare_baseline_with_gate_flags_unpinned_language_check() -> None:
    ruleset = json.loads(
        create_ops._default_branch_ruleset_payload(languages=["python"], gate=ROOK)
    )
    entries = _status_checks(ruleset)
    entries[2] = {"context": "python (lint)"}
    entries[3] = {"context": "python (type)", "integration_id": 99}
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", languages=["python"], gate=ROOK
    )
    assert drifts == [
        "required_status_checks 'python (lint)' expected integration_id 15368 "
        "got None",
        "required_status_checks 'python (type)' expected integration_id 15368 "
        "got 99",
    ]
