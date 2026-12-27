"""`rs pr verify-approval`: is the PR head approved by the Rook App? (#417)

Gates trust only the ``rook-approved`` check run at the exact head SHA, posted
by an allowed GitHub App (compared by ``app.id``, never by slug or name).
Comment text never counts: every comment shows as the same account, so it
cannot prove who gave a verdict or for which SHA (agents#33, agents#81).

Everything fails closed: an API error, a short or broken page, an unparsable
timestamp or a bad config refuses. Nothing here reads or prints a token.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import github_api
from .create_ops import ROOK_APP_INTEGRATION_ID, ROOK_APPROVED_CONTEXT
from .project_config import approval_app_ids

DEFAULT_APPROVAL_APP_IDS: tuple[int, ...] = (ROOK_APP_INTEGRATION_ID,)
APPROVAL_CHECK_NAME = ROOK_APPROVED_CONTEXT

# Refusal reasons: the first word(s) of the one stderr line.
MISSING = "missing"
WRONG_APP = "wrong app"
NOT_SUCCESS = "not success"
IN_PROGRESS = "in progress"
HEAD_MOVED = "head moved"
API_ERROR = "API error"
CONFIG_ERROR = "config error"

_PER_PAGE = 100
# 100 pages x 100 runs: far beyond any real PR. Hitting it refuses.
_MAX_PAGES = 100


@dataclass(frozen=True)
class ApprovalResult:
    ok: bool
    reason: str  # "approved" on a pass, else one of the refusal reasons
    detail: str
    sha: str | None = None
    check_run_id: int | None = None
    app_id: int | None = None

    def line(self) -> str:
        """The one line to print: stdout on a pass, stderr on a refusal."""
        if self.ok:
            return (
                f"approved: sha={self.sha} check_run={self.check_run_id} "
                f"app={self.app_id}"
            )
        return f"refused: {self.reason}: {self.detail}"


def _refuse(reason: str, detail: str, sha: str | None = None) -> ApprovalResult:
    # Keep it to one line whatever the API sent back.
    flat = " ".join(str(detail).split())
    return ApprovalResult(ok=False, reason=reason, detail=flat, sha=sha)


def resolve_allowed_app_ids(repo: str, repo_dir: Path | None = None) -> tuple[int, ...]:
    """Allowed App ids for `repo`: the built-in set, optionally NARROWED.

    The trust root is the built-in ``DEFAULT_APPROVAL_APP_IDS``, never a file.
    ``gate.approval_app_ids`` in the repo's .repo-scaffold.yml can only pick a
    subset of it: that file sits in the checkout being gated, so a PR could
    otherwise add e.g. github-actions (15368) plus a workflow posting
    ``rook-approved`` and approve itself (Rook, #418 review).

    Raises RuntimeError on a bad entry or on any id outside the built-in set;
    the caller turns that into a ``config error`` refusal.
    """
    configured = approval_app_ids(
        repo_dir if repo_dir is not None else Path.cwd(),
        repo,
        DEFAULT_APPROVAL_APP_IDS,
    )
    extra = [i for i in configured if i not in DEFAULT_APPROVAL_APP_IDS]
    if extra:
        raise RuntimeError(
            "gate.approval_app_ids may only narrow the built-in set "
            f"({', '.join(str(i) for i in DEFAULT_APPROVAL_APP_IDS)}); "
            f"not allowed: {', '.join(str(i) for i in extra)}."
        )
    effective = tuple(i for i in configured if i in DEFAULT_APPROVAL_APP_IDS)
    if not effective:
        raise RuntimeError("gate.approval_app_ids leaves no allowed App id.")
    return effective


def pr_head_sha(repo: str, pr_number: int, token: str) -> tuple[str | None, str]:
    """(head sha, "") or (None, one-line reason)."""
    cp = github_api.rest("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if cp.returncode != 0:
        return None, github_api.http_error_reason(cp, f"cannot read PR #{pr_number}")
    try:
        payload = json.loads(cp.stdout)
        sha = payload["head"]["sha"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, f"unexpected response for PR #{pr_number}"
    if not isinstance(sha, str) or not github_api.is_full_sha(sha):
        return None, f"PR #{pr_number} has no valid head SHA"
    return sha.lower(), ""


def check_runs_by_name(
    repo: str, sha: str, name: str, token: str
) -> tuple[list[dict[str, object]] | None, str]:
    """Every check run named `name` on `sha`, across all pages.

    ``filter=all`` so an earlier run is never hidden behind GitHub's default
    ``latest`` view: we pick the newest ourselves. Returns (runs, "") or
    (None, reason); any page that is short, malformed or failed is (None, ...).
    """
    query = urllib.parse.urlencode(
        {"check_name": name, "filter": "all", "per_page": _PER_PAGE}
    )
    base = f"/repos/{repo}/commits/{sha}/check-runs?{query}"
    runs: dict[int, dict[str, object]] = {}
    total: int | None = None
    for page in range(1, _MAX_PAGES + 1):
        # enkithoth: the read-only App token (#440); refuses if missing.
        cp = github_api.checks_rest(repo, f"{base}&page={page}", token)
        if cp.returncode != 0:
            reason = github_api.http_error_reason(cp, f"check-runs page {page} failed")
            if cp.returncode == 403 and not github_api.uses_checks_read_token(repo):
                # Fine-grained PATs need "Checks: Read" for this endpoint.
                reason = f"403: token lacks Checks read ({reason})"
            return None, reason
        try:
            payload = json.loads(cp.stdout)
        except json.JSONDecodeError:
            return None, f"check-runs page {page} was not JSON"
        if not isinstance(payload, dict):
            return None, f"check-runs page {page} was not an object"
        page_total = payload.get("total_count")
        items = payload.get("check_runs")
        if not isinstance(page_total, int) or isinstance(page_total, bool):
            return None, f"check-runs page {page} has no total_count"
        if not isinstance(items, list):
            return None, f"check-runs page {page} has no check_runs list"
        total = page_total if total is None else max(total, page_total)
        for run in items:
            if not isinstance(run, dict):
                return None, f"check-runs page {page} has a malformed run"
            run_id = run.get("id")
            if not isinstance(run_id, int) or isinstance(run_id, bool):
                return None, f"check-runs page {page} has a run without an id"
            runs[run_id] = run
        if len(runs) >= total:
            return list(runs.values()), ""
        if not items:
            return None, (
                f"pagination ended at page {page} with {len(runs)} of "
                f"{total} check runs"
            )
    return None, f"more than {_MAX_PAGES} pages of check runs"


def _app_id(run: dict[str, object]) -> int | None:
    app = run.get("app")
    if not isinstance(app, dict):
        return None
    value = app.get("id")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _completed_at(run: dict[str, object]) -> datetime | None:
    raw = run.get("completed_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def verify_approval(
    repo: str,
    pr_number: int,
    token: str | None,
    *,
    sha: str | None = None,
    allowed_app_ids: tuple[int, ...] = DEFAULT_APPROVAL_APP_IDS,
) -> ApprovalResult:
    """Pass only if the PR head has a successful ``rook-approved`` check run
    from an allowed App, and (if given) `sha` is that head."""
    if not token:
        return _refuse(API_ERROR, f"no GitHub token for {repo}")
    if not allowed_app_ids:
        return _refuse(CONFIG_ERROR, "no allowed App ids")

    head, why = pr_head_sha(repo, pr_number, token)
    if head is None:
        return _refuse(API_ERROR, why)
    if sha is not None and sha.strip().lower() != head:
        return _refuse(
            HEAD_MOVED,
            f"--sha {sha.strip()} is not the head of {repo}#{pr_number} ({head})",
            sha=head,
        )

    runs, why = check_runs_by_name(repo, head, APPROVAL_CHECK_NAME, token)
    if runs is None:
        return _refuse(API_ERROR, why, sha=head)

    # Defensive: the endpoint filters by name and SHA already.
    named = [
        r
        for r in runs
        if r.get("name") == APPROVAL_CHECK_NAME
        and str(r.get("head_sha", head)).lower() == head
    ]
    allowed = [r for r in named if _app_id(r) in allowed_app_ids]
    where = f"{repo}#{pr_number} at {head}"
    if not allowed:
        if named:
            others = sorted({str(_app_id(r)) for r in named})
            return _refuse(
                WRONG_APP,
                f"{APPROVAL_CHECK_NAME} on {where} comes only from app id(s) "
                f"{', '.join(others)}; allowed: "
                f"{', '.join(str(i) for i in allowed_app_ids)}",
                sha=head,
            )
        return _refuse(MISSING, f"no {APPROVAL_CHECK_NAME} check run on {where}", head)

    # A run that has not completed is newer than any that has: refuse.
    pending = [
        r for r in allowed if r.get("status") != "completed" or _completed_at(r) is None
    ]
    if pending:
        newest_pending = max(pending, key=lambda r: int(str(r.get("id"))))
        if newest_pending.get("status") == "completed":
            return _refuse(
                API_ERROR,
                f"check run {newest_pending.get('id')} is completed but has no "
                "valid completed_at",
                sha=head,
            )
        return _refuse(
            IN_PROGRESS,
            f"{APPROVAL_CHECK_NAME} check run {newest_pending.get('id')} on {where} "
            f"is {newest_pending.get('status')}",
            sha=head,
        )

    newest = max(
        allowed,
        key=lambda r: (_completed_at(r), int(str(r.get("id")))),
    )
    conclusion = newest.get("conclusion")
    run_id = newest.get("id")
    if conclusion != "success":
        return _refuse(
            NOT_SUCCESS,
            f"newest {APPROVAL_CHECK_NAME} check run {run_id} on {where} "
            f"concluded {conclusion}",
            sha=head,
        )
    return ApprovalResult(
        ok=True,
        reason="approved",
        detail="",
        sha=head,
        check_run_id=int(str(run_id)),
        app_id=_app_id(newest),
    )
