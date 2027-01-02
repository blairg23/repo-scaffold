"""A repo's own gate checks and code_scanning opt-out in .repo-scaffold.yml (#381)."""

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
    with_repo_gate_settings,
)
from repo_scaffold.project_config import (
    CONFIG_FILENAME,
    RepoGateSettings,
    _parse_yaml_config,
    default_config,
    repo_gate_settings,
    save_config,
)

ROOK = GATE_PROFILES["rook"]
AGENTS_CONFIG = """\
gate:
  required_checks:
    - scripts
    - linked-ticket@15368  # pinned explicitly
  code_scanning: false
"""


def _write_git_config(repo_dir: Path, remote_url: str) -> None:
    git_dir = repo_dir / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "config").write_text(
        f'[remote "origin"]\n\turl = {remote_url}\n', encoding="utf-8"
    )


def _rules(payload: str | dict[str, object]) -> dict[str, dict[str, object]]:
    data = json.loads(payload) if isinstance(payload, str) else payload
    return {rule["type"]: rule for rule in data["rules"]}  # type: ignore[index,union-attr]


def _status_entries(payload: str | dict[str, object]) -> list[object]:
    params = _rules(payload)["required_status_checks"]["parameters"]
    return params["required_status_checks"]  # type: ignore[index,no-any-return]


AGENTS_GATE = with_repo_gate_settings(
    ROOK,
    required_checks=(("scripts", None), ("linked-ticket", 15368)),
    code_scanning=False,
)


# --- config parsing ---------------------------------------------------------


def test_parse_gate_section() -> None:
    config = _parse_yaml_config(AGENTS_CONFIG)
    assert config.gate_required_checks == ["scripts", "linked-ticket@15368"]
    assert config.gate_code_scanning is False
    # The rest of the config keeps its defaults.
    assert config.statuses == default_config().statuses
    assert config.code_quality is True


def test_parse_without_gate_section_is_unchanged() -> None:
    config = _parse_yaml_config("project:\n  languages:\n    - python\n")
    assert config.gate_required_checks is None
    assert config.gate_code_scanning is True


def test_gate_section_does_not_swallow_project_section() -> None:
    text = AGENTS_CONFIG + "project:\n  languages:\n    - go\ncode_quality: false\n"
    config = _parse_yaml_config(text)
    assert config.languages == ["go"]
    assert config.code_quality is False
    assert config.gate_required_checks == ["scripts", "linked-ticket@15368"]


def test_save_config_round_trips_gate_section(tmp_path: Path) -> None:
    config = _parse_yaml_config(AGENTS_CONFIG)
    path = tmp_path / CONFIG_FILENAME
    save_config(config, path)
    again = _parse_yaml_config(path.read_text())
    assert again.gate_required_checks == ["scripts", "linked-ticket@15368"]
    assert again.gate_code_scanning is False
    save_config(default_config(), path)
    assert "gate:" not in path.read_text()


def test_repo_gate_settings_only_from_verified_clone(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(AGENTS_CONFIG)
    assert repo_gate_settings(tmp_path, "acme/agents") is None
    _write_git_config(tmp_path, "https://github.com/other/agents.git")
    assert repo_gate_settings(tmp_path, "acme/agents") is None
    _write_git_config(tmp_path, "https://github.com/acme/agents.git")
    assert repo_gate_settings(tmp_path, "acme/agents") == RepoGateSettings(
        required_checks=(("scripts", None), ("linked-ticket", 15368)),
        code_scanning=False,
    )


def test_repo_gate_settings_none_without_gate_section(tmp_path: Path) -> None:
    _write_git_config(tmp_path, "https://github.com/acme/agents.git")
    assert repo_gate_settings(tmp_path, "acme/agents") is None
    (tmp_path / CONFIG_FILENAME).write_text("code_quality: false\n")
    assert repo_gate_settings(tmp_path, "acme/agents") is None


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("gate:\n  required_checks:\n", "is empty"),
        ("gate:\n  required_checks:\n    - scripts@app\n", "numeric App"),
        ("gate:\n  required_checks:\n    - '@15368'\n", "empty check name"),
        ("gate:\n  required_checks:\n    - a\n    - a\n", "twice"),
    ],
)
def test_repo_gate_settings_rejects_bad_lists(
    tmp_path: Path, body: str, message: str
) -> None:
    _write_git_config(tmp_path, "https://github.com/acme/agents.git")
    (tmp_path / CONFIG_FILENAME).write_text(body)
    with pytest.raises(RuntimeError, match=message):
        repo_gate_settings(tmp_path, "acme/agents")


# --- gate profile -------------------------------------------------------------


def test_with_repo_gate_settings_replaces_builtin_checks_keeps_rook() -> None:
    assert AGENTS_GATE.app_checks == (
        ("scripts", GITHUB_ACTIONS_APP_INTEGRATION_ID),
        ("linked-ticket", 15368),
        ("rook-approved", ROOK_APP_INTEGRATION_ID),
    )
    assert AGENTS_GATE.default_checks is False
    assert AGENTS_GATE.code_scanning is False
    # Review settings are untouched.
    assert AGENTS_GATE.required_approving_review_count == 1
    assert ROOK.default_checks is True and ROOK.code_scanning is True


def test_with_repo_gate_settings_custom_pin() -> None:
    gate = with_repo_gate_settings(ROOK, required_checks=(("deploy", 42),))
    assert gate.app_checks[0] == ("deploy", 42)
    assert gate.code_scanning is True


def test_with_repo_gate_settings_refuses_to_list_reviewer_check() -> None:
    with pytest.raises(RuntimeError, match="always required"):
        with_repo_gate_settings(ROOK, required_checks=(("rook-approved", 15368),))


def test_with_repo_gate_settings_code_scanning_only_keeps_builtin_checks() -> None:
    gate = with_repo_gate_settings(ROOK, code_scanning=False)
    assert gate.app_checks == ROOK.app_checks
    assert gate.default_checks is True
    assert gate.code_scanning is False


# --- payload ------------------------------------------------------------------


def test_payload_with_repo_checks_requires_only_those_plus_rook() -> None:
    payload = create_ops._default_branch_ruleset_payload(
        languages=["python"], gate=AGENTS_GATE
    )
    assert _status_entries(payload) == [
        {"context": "scripts", "integration_id": 15368},
        {"context": "linked-ticket", "integration_id": 15368},
        {"context": "rook-approved", "integration_id": ROOK_APP_INTEGRATION_ID},
    ]
    assert "code_scanning" not in _rules(payload)
    assert "code_quality" in _rules(payload)


def test_payload_without_repo_settings_is_unchanged() -> None:
    for gate in (None, ROOK):
        payload = create_ops._default_branch_ruleset_payload(
            languages=["python"], gate=gate
        )
        assert "code_scanning" in _rules(payload)
        contexts = [e["context"] for e in _status_entries(payload)]  # type: ignore[index]
        assert contexts[:2] == ["check-sop", "validate-pr"]
        assert "python (lint)" in contexts


def test_branch_gate_payload_uses_repo_checks() -> None:
    payload = create_ops._gate_ruleset_payload(branch="pilot", gate=AGENTS_GATE)
    assert [e["context"] for e in _status_entries(payload)] == [  # type: ignore[index]
        "scripts",
        "linked-ticket",
        "rook-approved",
    ]


# --- drift check --------------------------------------------------------------


def test_compare_baseline_passes_on_repo_gate_ruleset() -> None:
    ruleset = json.loads(
        create_ops._default_branch_ruleset_payload(languages=["go"], gate=AGENTS_GATE)
    )
    assert (
        create_ops._compare_ruleset_against_baseline(
            [ruleset], default_branch="main", languages=["go"], gate=AGENTS_GATE
        )
        == []
    )


def test_compare_baseline_flags_missing_repo_check_and_wrong_pin() -> None:
    ruleset = json.loads(create_ops._default_branch_ruleset_payload(gate=AGENTS_GATE))
    entries = _status_entries(ruleset)
    entries[0] = {"context": "scripts"}
    del entries[1]
    drifts = create_ops._compare_ruleset_against_baseline(
        [ruleset], default_branch="main", gate=AGENTS_GATE
    )
    assert (
        "required_status_checks 'scripts' expected integration_id 15368 got None"
        in drifts
    )
    assert (
        "required_status_checks missing 'linked-ticket' pinned to integration_id 15368"
        in drifts
    )


def test_compare_baseline_code_scanning_still_required_by_default() -> None:
    ruleset = json.loads(create_ops._default_branch_ruleset_payload(gate=AGENTS_GATE))
    assert (
        "missing rule: code_scanning"
        in create_ops._compare_ruleset_against_baseline(
            [ruleset], default_branch="main", gate=ROOK
        )
    )


# --- apply settings -----------------------------------------------------------


def test_apply_settings_dry_run_skips_code_scanning_setup() -> None:
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("."),
        env={},
        repo="acme/agents",
        dry_run=True,
        out=lines.append,
        warn=lines.append,
        gate=AGENTS_GATE,
    )
    text = "\n".join(lines)
    assert "scripts pinned to app 15368" in text
    assert "required checks from .repo-scaffold.yml" in text
    assert "language CI checks pinned" not in text
    assert "[dry-run] enable code scanning default setup" not in lines
    assert f"[dry-run] {create_ops._CODE_SCANNING_SKIP_LINE}" in lines
    assert '"code_scanning"' not in text


@pytest.mark.parametrize("gate", [AGENTS_GATE, ROOK])
def test_apply_settings_live_skips_default_setup_only_when_opted_out(
    monkeypatch: pytest.MonkeyPatch, gate: create_ops.GateProfile
) -> None:
    setups: list[object] = []
    monkeypatch.setattr(
        create_ops,
        "_get_repo_info",
        lambda **_: {"default_branch": "main", "visibility": "private"},
    )
    monkeypatch.setattr(
        create_ops,
        "_api",
        lambda **_: subprocess.CompletedProcess(args=[], returncode=0, stdout=""),
    )
    for name in (
        "_clear_legacy_branch_protection",
        "_sync_default_branch_ruleset",
        "_enable_security_and_analysis_feature",
        "_enable_optional_endpoint_feature",
        "_ensure_dependabot_version_updates",
    ):
        monkeypatch.setattr(create_ops, name, lambda **_: None)
    monkeypatch.setattr(
        create_ops,
        "_enable_code_scanning_default_setup",
        lambda **kw: setups.append(kw),
    )
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("."),
        env={},
        repo="acme/agents",
        dry_run=False,
        out=lines.append,
        warn=lines.append,
        gate=gate,
    )
    if gate.code_scanning:
        assert len(setups) == 1
        assert create_ops._CODE_SCANNING_SKIP_LINE not in lines
    else:
        assert setups == []
        assert create_ops._CODE_SCANNING_SKIP_LINE in lines


# --- CLI ----------------------------------------------------------------------


def _agents_clone(tmp_path: Path) -> Path:
    _write_git_config(tmp_path, "https://github.com/acme/agents.git")
    (tmp_path / CONFIG_FILENAME).write_text(AGENTS_CONFIG)
    return tmp_path


def test_cli_apply_rules_gate_loads_repo_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(_agents_clone(tmp_path))
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "repo_scaffold.cli.apply_repository_settings", lambda **kw: calls.append(kw)
    )
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_languages_for_repo", lambda *_a, **_k: None
    )
    assert main(["apply", "rules", "--repo", "acme/agents", "--gate", "rook"]) == 0
    assert calls[-1]["gate"] == AGENTS_GATE


def test_cli_rules_without_gate_refuses_repo_gate_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(_agents_clone(tmp_path))
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "repo_scaffold.cli.apply_repository_settings", lambda **kw: calls.append(kw)
    )
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_languages_for_repo", lambda *_a, **_k: None
    )
    assert main(["apply", "rules", "--repo", "acme/agents"]) == 1
    assert calls == []
    assert "only applies with --gate" in capsys.readouterr().err


def test_cli_check_rules_and_gate_load_repo_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(_agents_clone(tmp_path))
    calls: list[dict[str, object]] = []

    def _fake_rules(**kw: object) -> create_ops.SettingsCheckSummary:
        calls.append(kw)
        return create_ops.SettingsCheckSummary("acme/agents", 1, 0, 0, ())

    def _fake_gate(**kw: object) -> create_ops.GateCheckSummary:
        calls.append(kw)
        return create_ops.GateCheckSummary(
            repo="acme/agents",
            branch="main",
            ruleset_name="x",
            ruleset_id=1,
            found=True,
            drifts=(),
            unknowns=(),
        )

    monkeypatch.setattr("repo_scaffold.cli.check_repository_settings", _fake_rules)
    monkeypatch.setattr("repo_scaffold.cli.check_gate_ruleset", _fake_gate)
    monkeypatch.setattr(
        "repo_scaffold.cli.resolve_languages_for_repo", lambda *_a, **_k: None
    )
    assert main(["check", "rules", "--repo", "acme/agents", "--gate", "rook"]) == 0
    assert calls[-1]["gate"] == AGENTS_GATE
    rc = main(
        [
            "check",
            "gate",
            "--repo",
            "acme/agents",
            "--branch",
            "main",
            "--profile",
            "rook",
        ]
    )
    assert rc == 0
    assert calls[-1]["gate"] == AGENTS_GATE
