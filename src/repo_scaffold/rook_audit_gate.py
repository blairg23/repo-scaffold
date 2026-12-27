"""Rook audit gate: `rs pr merge` refuses unless rook-check-audit says clean (#446).

Lyra, 2026-12-27: any `rook-approved` check Rook didn't post blocks every merge
until Rook clears it, checked before the merge (enkithoth/agents#191). This runs
the agents script `rook-check-audit.py --gate` right before the merge call.

Where rs looks for the script (always an absolute path):
  1. $RS_ROOK_AUDIT_SCRIPT, if set
  2. $AGENTS_ROOT/shared/scripts/rook-check-audit.py
  3. DEFAULT_AGENTS_ROOT/shared/scripts/rook-check-audit.py

The merger names their OWN bot's Discord token variable in
$RS_ROOK_AUDIT_DISCORD_VAR. rs never picks one: unset means refuse.
rs always passes the PR being merged (--pr owner/repo#N): every rs merge depends on
rook-approved (#417), so that PR's head is audited however old it is.

Fail closed: anything but exit 0 refuses (1 = flagged, 2 = could not check,
timeout, missing script, unset variable, OS error). Like the merge hold, this is
a tripwire, not a lock: every bot runs as the same Unix user (enkithoth/agents#186).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .merge_hold import DEFAULT_AGENTS_ROOT, ROOT_ENV

SCRIPT_ENV = "RS_ROOK_AUDIT_SCRIPT"
DISCORD_VAR_ENV = "RS_ROOK_AUDIT_DISCORD_VAR"
ROOK_DISCORD_USER = "1562871315109773412"  # Rowan Rook's Discord account (ledger author)
SCRIPT_RELPATH = Path("shared") / "scripts" / "rook-check-audit.py"
TIMEOUT_S = 300
MAX_LINE = 1500
_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


@dataclass(frozen=True)
class AuditGate:
    ok: bool
    detail: str

    def line(self) -> str:
        return f"rook audit: {self.detail}" if self.ok else f"merge refused: rook audit: {self.detail}"


def script_path(env: Mapping[str, str]) -> tuple[Path | None, str | None]:
    explicit = (env.get(SCRIPT_ENV) or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            return None, f"${SCRIPT_ENV} is not an absolute path: {explicit!r}"
    else:
        root = Path((env.get(ROOT_ENV) or "").strip() or DEFAULT_AGENTS_ROOT).expanduser()
        if not root.is_absolute():
            return None, f"agents root is not an absolute path: {str(root)!r}"
        path = root / SCRIPT_RELPATH
    if not path.is_file():
        return None, f"audit script not found at {path} (set ${SCRIPT_ENV} or ${ROOT_ENV})"
    return path, None


def run_audit_gate(
    repo: str,
    pr_number: int,
    env: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> AuditGate:
    env = os.environ if env is None else env
    path, problem = script_path(env)
    if path is None:
        return AuditGate(False, problem or "audit script not found")
    var = (env.get(DISCORD_VAR_ENV) or "").strip()
    if not var:
        return AuditGate(False, (
            f"${DISCORD_VAR_ENV} is not set: name YOUR bot's Discord token variable "
            "(e.g. WARD_DISCORD_BOT_TOKEN); rs never picks one"))
    if not _VAR_RE.match(var):
        return AuditGate(False, f"${DISCORD_VAR_ENV} is not an env var name: {var!r}")
    # Every rs merge needs rook-approved (#417; no repo can opt out), so the PR being
    # merged is always audited at its head, however old (Rook's review on #448).
    # The ledger author is fixed: no override (Rook's review on #448).
    cmd = [sys.executable, "-I", str(path), "--rook-user", ROOK_DISCORD_USER, "--gate",
           "--discord-token-var", var, "--pr", f"{repo}#{int(pr_number)}"]
    try:
        cp = run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S, env=dict(env))
    except subprocess.TimeoutExpired:
        return AuditGate(False, f"timed out after {TIMEOUT_S} s (could not check)")
    except OSError as e:
        return AuditGate(False, f"could not run {path}: {e.strerror or e}")
    lines = (cp.stdout or "").strip().splitlines() or (cp.stderr or "").strip().splitlines()
    text = (lines[-1] if lines else "no output")[:MAX_LINE]
    if cp.returncode == 0:
        return AuditGate(True, text)
    return AuditGate(False, f"exit {cp.returncode}: {text}")
