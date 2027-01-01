from __future__ import annotations

import pytest

import repo_scaffold.backlog_ops as backlog_ops
import repo_scaffold.create_ops as create_ops
from repo_scaffold.project_access import ProjectAccessResult


@pytest.fixture(autouse=True)
def _stub_project_access_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests offline: the Projects v2 preflight (#388) makes real
    HTTP calls. Tests that exercise it override this with their own patch or
    call ``project_access.check_project_access`` with an injected ``http``."""

    def _ok(token: str, owner: str, **_: object) -> ProjectAccessResult:
        return ProjectAccessResult(
            ok=True,
            login="octocat",
            token_kind="classic",
            owner=owner,
            owner_type="Organization",
            message=f"organization '{owner}' as 'octocat' (classic): stubbed",
            write_verified=True,
        )

    monkeypatch.setattr(backlog_ops, "check_project_access", _ok)


@pytest.fixture(autouse=True)
def _stub_codeql_default_setup_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests offline: planning CodeQL default setup (#406) reads the
    live default-setup state and workflows. Return the standard payload (a
    scaffolded repo always has workflows, so actions is included) with
    no API calls; tests/test_codeql_default_setup.py restores the real one."""

    def _standard(
        *, languages: list[str] | None = None, **_: object
    ) -> create_ops.CodeScanningDefaultSetupPlan:
        return create_ops.CodeScanningDefaultSetupPlan(
            payload=create_ops._standard_default_setup_payload(
                create_ops._detected_codeql_languages(languages, has_workflows=True)
            )
        )

    monkeypatch.setattr(create_ops, "_plan_code_scanning_default_setup", _standard)


@pytest.fixture(autouse=True)
def _no_merge_hold_from_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The host may have a live $AGENTS_ROOT/shared/MERGE-HOLD (or the default
    agents path may hold one); unit tests must not see it. Point AGENTS_ROOT at
    an empty temp dir. tests/test_merge_hold.py sets its own."""
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path_factory.mktemp("agents-root")))
    monkeypatch.delenv("RS_MERGE_HOLD_FILE", raising=False)


@pytest.fixture(autouse=True)
def _no_checks_read_token_from_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host may export GITHUB_TOKEN_CHECKS_READ (#440); tests set their own."""
    monkeypatch.delenv("GITHUB_TOKEN_CHECKS_READ", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN_CHECKS_READ_BLAIRG23", raising=False)


@pytest.fixture(autouse=True)
def _green_merge_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rs pr merge` also checks CI and check-sop at the approved head (#434).
    Default both to green so merge tests about other gates stay offline;
    tests/test_merge_gate.py overrides them."""
    import json
    import subprocess

    import repo_scaffold.cli as cli

    def _ci(repo: str, sha: str, token: str) -> subprocess.CompletedProcess[str]:
        runs = [{"name": "ci", "status": "completed", "conclusion": "success"}]
        return subprocess.CompletedProcess([], 0, json.dumps(runs), "")

    def _sop(
        owner: str, repo: str, number: int, token: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "[]", "")

    monkeypatch.setattr(cli, "commit_checks", _ci)
    monkeypatch.setattr(cli, "pr_check_sop", _sop)


@pytest.fixture(autouse=True)
def _clean_rook_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rs pr merge` also runs the agents rook-check-audit gate (#446). Default it to
    clean so merge tests about other gates stay offline; tests/test_rook_audit_gate.py
    tests the real thing."""
    from repo_scaffold.rook_audit_gate import AuditGate

    monkeypatch.setattr(
        "repo_scaffold.cli.run_audit_gate",
        lambda repo, pr_number: AuditGate(True, "stub clean"),
    )
