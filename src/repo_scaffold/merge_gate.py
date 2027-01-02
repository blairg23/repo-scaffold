"""Tool-side merge gate for `rs pr merge` (#434).

Private repos on a free GitHub plan can't have rulesets or branch protection,
so the tool is the gate: refuse unless, at the exact head commit being merged,
CI is green and every review thread meets the SOP (replied, resolved, +1).
rook-approved at that head is checked separately by approval_ops.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass

GREEN_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
# Checked by approval_ops (App-pinned); a CI view can't judge it.
SEPARATELY_GATED = frozenset({"rook-approved"})


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reasons: tuple[str, ...] = ()

    def line(self, label: str) -> str:
        if self.ok:
            return f"{label}: ok"
        return f"refused: {label}: " + "; ".join(self.reasons)


def evaluate_ci(runs: Iterable[object], sha: str) -> GateResult:
    """Green only if at least one CI run exists at `sha` and every latest run passed."""
    reasons: list[str] = []
    seen = 0
    for run in runs:
        if not isinstance(run, dict):
            return GateResult(False, ("unexpected check-run data",))
        name = str(run.get("name") or "?")
        if name.strip().casefold() in SEPARATELY_GATED:
            continue
        seen += 1
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status != "completed":
            reasons.append(f"{name} is {status or 'not finished'}")
        elif conclusion not in GREEN_CONCLUSIONS:
            reasons.append(f"{name} concluded {conclusion}")
    if not seen:
        reasons.append(f"no CI ran at {sha[:12]}")
    return GateResult(not reasons, tuple(reasons))


def evaluate_sop(report: Iterable[object]) -> GateResult:
    """Every review thread must be replied, resolved and +1'd (rs pr check-sop)."""
    reasons: list[str] = []
    for item in report:
        if not isinstance(item, dict):
            return GateResult(False, ("unexpected check-sop data",))
        if not item.get("compliant"):
            missing = ", ".join(str(m) for m in item.get("missing") or []) or "?"
            reasons.append(f"thread {item.get('thread_id', '?')} missing {missing}")
    return GateResult(not reasons, tuple(reasons))


def parse_json_list(stdout: str) -> list[object] | None:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None
