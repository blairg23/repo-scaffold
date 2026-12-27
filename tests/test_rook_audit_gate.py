"""rs pr merge runs rook-check-audit --gate right before merging; anything but exit 0 refuses (#446)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import repo_scaffold.cli as cli
from repo_scaffold import rook_audit_gate as g
from test_merge_gate import _merge_fake, _puts, _stub
from test_verify_approval import PR, REPO, _merge
from test_verify_approval import cli_env  # noqa: F401  (fixture, used via usefixtures)

REL = Path("shared") / "scripts" / "rook-check-audit.py"


def _root(
    tmp_path: Path, body: str | None = "print('rook-gate: OK, 0 checks')"
) -> Path:
    root = tmp_path / "agents"
    script = root / REL
    script.parent.mkdir(parents=True)
    if body is not None:
        script.write_text(body)
    return root


def _env(root: Path, **extra: str) -> dict[str, str]:
    return {
        "RS_ROOK_AUDIT_SCRIPT": str(root / REL),
        "RS_ROOK_AUDIT_DISCORD_VAR": "WARD_DISCORD_BOT_TOKEN",
        **extra,
    }


def test_exit_0_passes_and_command_is_exact(tmp_path: Path) -> None:
    root = _root(tmp_path)
    seen: list[list[str]] = []

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        assert kw["timeout"] == g.TIMEOUT_S
        return subprocess.CompletedProcess(cmd, 0, "rook-gate: OK, 3 checks\n", "")

    res = g.run_audit_gate("o/r", 7, _env(root), run=run)
    assert res.ok and res.detail == f"rook-gate: OK, 3 checks (script {root / REL})"
    assert seen == [
        [
            sys.executable,
            "-I",
            str(root / REL),
            "--rook-user",
            g.ROOK_DISCORD_USER,
            "--gate",
            "--discord-token-var",
            "WARD_DISCORD_BOT_TOKEN",
            "--pr",
            "o/r#7",
        ]
    ]


@pytest.mark.parametrize("code", [1, 2, 3, -9])
def test_any_nonzero_exit_refuses(tmp_path: Path, code: int) -> None:
    root = _root(tmp_path)
    res = g.run_audit_gate(
        "o/r",
        7,
        _env(root),
        run=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, code, "rook-gate: BLOCK, x\n", ""
        ),
    )
    assert not res.ok and f"exit {code}" in res.detail and "BLOCK" in res.detail


def test_timeout_refuses(tmp_path: Path) -> None:
    def run(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    res = g.run_audit_gate("o/r", 7, _env(_root(tmp_path)), run=run)
    assert not res.ok and "timed out" in res.detail


def test_oserror_refuses(tmp_path: Path) -> None:
    def run(cmd: list[str], **kw: Any) -> Any:
        raise PermissionError(13, "Permission denied")

    res = g.run_audit_gate("o/r", 7, _env(_root(tmp_path)), run=run)
    assert not res.ok and "could not run" in res.detail


def test_missing_script_refuses(tmp_path: Path) -> None:
    res = g.run_audit_gate(
        "o/r",
        7,
        _env(_root(tmp_path, body=None)),
        run=lambda *a, **k: pytest.fail("ran"),
    )
    assert not res.ok and "is not a file" in res.detail


def test_unset_script_refuses_no_default_location(tmp_path: Path) -> None:
    # The shared Dropbox tree is never a fallback: it lags main and every bot can edit it.
    root = _root(tmp_path)
    env = _env(root)
    del env["RS_ROOK_AUDIT_SCRIPT"]
    env["AGENTS_ROOT"] = str(root)
    res = g.run_audit_gate("o/r", 7, env, run=lambda *a, **k: pytest.fail("ran"))
    assert not res.ok and "RS_ROOK_AUDIT_SCRIPT is not set" in res.detail


@pytest.mark.parametrize("var", ["", "  ", "lower_case", "X; rm -rf /", "$TOKEN"])
def test_unset_or_bad_discord_var_refuses(tmp_path: Path, var: str) -> None:
    env = _env(_root(tmp_path), RS_ROOK_AUDIT_DISCORD_VAR=var)
    res = g.run_audit_gate("o/r", 7, env, run=lambda *a, **k: pytest.fail("ran"))
    assert not res.ok and "RS_ROOK_AUDIT_DISCORD_VAR" in res.detail


def test_relative_script_path_refuses(tmp_path: Path) -> None:
    env = _env(_root(tmp_path), RS_ROOK_AUDIT_SCRIPT="rook-check-audit.py")
    assert not g.run_audit_gate(
        "o/r", 7, env, run=lambda *a, **k: pytest.fail("ran")
    ).ok


def test_real_subprocess_exit_codes(tmp_path: Path) -> None:
    ok = _root(tmp_path / "a")
    assert g.run_audit_gate("o/r", 7, _env(ok)).ok
    bad = _root(
        tmp_path / "b",
        "import sys; print('rook-gate: BLOCK, could not check'); sys.exit(2)",
    )
    res = g.run_audit_gate("o/r", 7, _env(bad))
    assert (
        not res.ok
        and res.detail
        == f"exit 2: rook-gate: BLOCK, could not check (script {bad / REL})"
    )


# --- rs pr merge wiring -------------------------------------------------------------


@pytest.mark.usefixtures("cli_env")
def test_merge_refused_when_audit_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub(monkeypatch)
    fake = _merge_fake(monkeypatch)
    monkeypatch.setattr(
        cli,
        "run_audit_gate",
        lambda repo, n: g.AuditGate(False, "exit 1: rook-gate: BLOCK, fake"),
    )
    assert _merge() == 1
    assert _puts(fake) == 0
    assert "merge refused: rook audit: exit 1" in capsys.readouterr().err


@pytest.mark.usefixtures("cli_env")
def test_audit_runs_after_ci_and_sop_right_before_merge(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _stub(monkeypatch)
    fake = _merge_fake(monkeypatch)
    order: list[str] = []

    def audit(repo: str, n: int) -> g.AuditGate:
        order.append(
            f"audit {repo}#{n} ci={len(seen['ci'])} sop={len(seen['sop'])} puts={_puts(fake)}"
        )
        return g.AuditGate(True, "rook-gate: OK")

    monkeypatch.setattr(cli, "run_audit_gate", audit)
    assert _merge() == 0
    assert order == [f"audit {REPO}#{PR} ci=1 sop=1 puts=0"] and _puts(fake) == 1
    assert "rook audit: rook-gate: OK" in capsys.readouterr().out


def test_rook_user_override_is_gone(tmp_path: Path) -> None:
    seen: list[list[str]] = []
    env = _env(_root(tmp_path), RS_ROOK_DISCORD_USER="999")
    g.run_audit_gate(
        "o/r",
        7,
        env,
        run=lambda cmd, **kw: seen.append(cmd)
        or subprocess.CompletedProcess(cmd, 0, "ok", ""),
    )
    assert (
        seen[0][seen[0].index("--rook-user") + 1]
        == g.ROOK_DISCORD_USER
        == "1562871315109773412"
    )
    assert not hasattr(g, "ROOK_USER_ENV")


def test_real_script_receives_the_pr(tmp_path: Path) -> None:
    root = _root(
        tmp_path, "import sys; a=sys.argv; print('pr=' + a[a.index('--pr') + 1])"
    )
    res = g.run_audit_gate("enkithoth/agents", 185, _env(root))
    assert res.ok and res.detail.startswith("pr=enkithoth/agents#185 (script ")
