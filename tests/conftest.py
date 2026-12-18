from __future__ import annotations

import pytest

import repo_scaffold.backlog_ops as backlog_ops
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
