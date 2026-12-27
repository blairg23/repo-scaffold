from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from .auth_tokens import is_placeholder_token, resolve_gh_token
from .project_config import CODE_QUALITY_KEY, CONFIG_FILENAME
from .generator import build_config_files, build_template_files
from .github_api import (
    branch_create as _github_branch_create,
    branch_get_sha as _github_branch_get_sha,
    pr_create as _github_pr_create,
    repo_create as _github_repo_create,
    rest as _github_rest,
    token_from_repo as _token_from_repo,
)


@dataclass(frozen=True)
class CreateSummary:
    repo: str
    repo_created: bool
    pushed: bool
    settings_applied: bool
    failures: int


@dataclass(frozen=True)
class SettingsCheckSummary:
    repo: str
    passed: int
    failed: int
    skipped: int
    drifts: tuple[str, ...]
    # Checks whose data could not be read (403/404/network/bad JSON). They are
    # neither PASS nor DRIFT: callers must treat them as "could not verify" (#382).
    unverified: tuple[str, ...] = ()


class CouldNotVerifyError(RuntimeError):
    """A read a check depends on failed, so the check result is unknown (#382)."""


# GitHub's answer when the plan has no rulesets/branch protection for a private repo
# (free user/org). That is not "could not verify": main provably has no merge gate (#434).
_PLAN_GATED_MARKERS = (
    "upgrade to github pro or make this repository public",
    "upgrade to github team",
)
UNPROTECTED_DETAIL = (
    "UNPROTECTED: GitHub's plan refuses rulesets and branch protection on this "
    "private repo, so nothing gates merges to the default branch "
    "(needs GitHub Pro/Team or a public repo)"
)


def is_plan_gated_error(message: str) -> bool:
    """True when a 403 says the plan lacks rulesets/branch protection (#434)."""
    text = " ".join(str(message).split()).casefold()
    return any(marker in text for marker in _PLAN_GATED_MARKERS)


@dataclass(frozen=True)
class TemplatesCheckSummary:
    repo: str
    drifted_files: tuple[str, ...]


@dataclass(frozen=True)
class TemplatesSyncResult:
    summary: TemplatesCheckSummary
    pr_url: str | None


@dataclass(frozen=True)
class ConfigsCheckSummary:
    repo: str
    drifted_files: tuple[str, ...]


@dataclass(frozen=True)
class ConfigsSyncResult:
    summary: ConfigsCheckSummary
    pr_url: str | None


# Rook's GitHub App `rook-meowy-review` (#381, #383). A required status check
# pinned to this integration_id is satisfied only by a check run that this App
# posts; the same context posted by any other identity does not count.
ROOK_APP_INTEGRATION_ID = 5973496
ROOK_APPROVED_CONTEXT = "rook-approved"

# The `github-actions` App (GET /apps/github-actions -> id 15368, checked
# 2026-12-17). Under a gate, the always-required SOP checks are pinned to it so
# a commit status posted with a personal token cannot satisfy them (#397).
GITHUB_ACTIONS_APP_INTEGRATION_ID = 15368

_ALWAYS_REQUIRED_CONTEXTS: list[str] = ["check-sop", "validate-pr"]

ACTIONS_PINNED_CHECKS: tuple[tuple[str, int], ...] = tuple(
    (context, GITHUB_ACTIONS_APP_INTEGRATION_ID)
    for context in _ALWAYS_REQUIRED_CONTEXTS
)


@dataclass(frozen=True)
class GateProfile:
    """Review and required-check settings for a bot merge gate (#381)."""

    name: str
    required_approving_review_count: int = 1
    dismiss_stale_reviews_on_push: bool = True
    require_last_push_approval: bool = True
    # GitHub defaults this to true when the key is omitted. An App reviewer can
    # never satisfy it, so the gate sends it explicitly (#384 T1b).
    require_extra_approval_for_unattributed_changes: bool = True
    # (context, integration_id) pairs: checks that only one App may satisfy.
    app_checks: tuple[tuple[str, int], ...] = ()
    # Extra unpinned contexts required on top of the baseline/language map.
    extra_contexts: tuple[str, ...] = ()
    # App every language CI required check (python (lint), go, ...) is pinned
    # to under this gate, or None to leave them unpinned (#400).
    language_checks_integration_id: int | None = None
    # False = app_checks is the full list of required checks: the built-in
    # check-sop/validate-pr and language CI contexts are not added. Set by
    # with_repo_gate_settings() from the repo's own .repo-scaffold.yml (#381).
    default_checks: bool = True
    # False = the repo runs no CodeQL, so the code_scanning rule is left out
    # (and code scanning default setup is not enabled) (#381).
    code_scanning: bool = True


GATE_PROFILES: dict[str, GateProfile] = {
    "rook": GateProfile(
        name="rook",
        app_checks=ACTIONS_PINNED_CHECKS
        + ((ROOK_APPROVED_CONTEXT, ROOK_APP_INTEGRATION_ID),),
        # Language CI runs in GitHub Actions too; pinned so a commit status
        # posted with a personal token cannot satisfy it (#400).
        language_checks_integration_id=GITHUB_ACTIONS_APP_INTEGRATION_ID,
    ),
}

# Contexts a gate profile pins to a reviewer App. `rs pr status` refuses to
# post these without --allow-gate-context: they are the merge gate itself. The
# Actions-pinned SOP checks are not in this set; they are ordinary CI checks.
GATE_STATUS_CONTEXTS: frozenset[str] = frozenset(
    context
    for profile in GATE_PROFILES.values()
    for context, integration_id in profile.app_checks
    if integration_id != GITHUB_ACTIONS_APP_INTEGRATION_ID
)


def resolve_gate_profile(
    name: str | None, *, approvals: int | None = None
) -> GateProfile | None:
    """Return the named gate profile, or None for the default profile."""
    if not name:
        if approvals is not None:
            raise RuntimeError("--approvals needs --gate.")
        return None
    profile = GATE_PROFILES.get(name)
    if profile is None:
        known = ", ".join(sorted(GATE_PROFILES))
        raise RuntimeError(f"Unknown gate profile {name!r} (known: {known}).")
    if approvals is not None:
        if approvals < 0 or approvals > 10:
            raise RuntimeError("--approvals must be between 0 and 10.")
        # With zero required approvals there is no approval for "last push" or
        # "unattributed changes" to attach to; leaving either on still blocks
        # the merge on a review nobody is asked for (#384 T1b). The pinned
        # app check is then the only thing that gates the merge.
        needs_review = approvals > 0
        profile = GateProfile(
            name=profile.name,
            required_approving_review_count=approvals,
            dismiss_stale_reviews_on_push=profile.dismiss_stale_reviews_on_push,
            require_last_push_approval=(
                profile.require_last_push_approval and needs_review
            ),
            require_extra_approval_for_unattributed_changes=(
                profile.require_extra_approval_for_unattributed_changes and needs_review
            ),
            app_checks=profile.app_checks,
            extra_contexts=profile.extra_contexts,
            language_checks_integration_id=profile.language_checks_integration_id,
        )
    return profile


def with_repo_gate_settings(
    gate: GateProfile,
    *,
    required_checks: tuple[tuple[str, int | None], ...] = (),
    code_scanning: bool = True,
) -> GateProfile:
    """``gate`` with a repo's own required checks and code_scanning opt-out.

    ``required_checks`` (from .repo-scaffold.yml ``gate.required_checks``)
    replaces the built-in Actions-pinned SOP checks and the language CI
    contexts; each is pinned to its own integration_id, or to GitHub Actions
    (15368) when none is given. The profile's reviewer App checks
    (rook-approved) always stay: a repo config cannot drop or re-pin them.
    Empty ``required_checks`` keeps the built-in checks (#381).
    """
    reviewer_checks = tuple(
        (context, integration_id)
        for context, integration_id in gate.app_checks
        if integration_id != GITHUB_ACTIONS_APP_INTEGRATION_ID
    )
    reviewer_contexts = {context for context, _ in reviewer_checks}
    if not required_checks:
        return replace(gate, code_scanning=code_scanning)
    repo_checks: list[tuple[str, int]] = []
    for context, integration_id in required_checks:
        if context in reviewer_contexts:
            raise RuntimeError(
                f"{context!r} is the {gate.name!r} gate's own check and is always "
                "required; remove it from gate.required_checks."
            )
        repo_checks.append(
            (
                context,
                (
                    integration_id
                    if integration_id is not None
                    else GITHUB_ACTIONS_APP_INTEGRATION_ID
                ),
            )
        )
    return replace(
        gate,
        app_checks=tuple(repo_checks) + reviewer_checks,
        extra_contexts=(),
        default_checks=False,
        code_scanning=code_scanning,
    )


_API_VERSION = "2026-03-10"
_SETTINGS_RULESET_NAME = "default-branch (managed by repo-scaffold)"
_LEGACY_RULESET_NAMES: frozenset[str] = frozenset(
    {
        "repo-scaffold baseline branch rules",
        "repo-scaffold default-branch ruleset",
    }
)

_BEST_EFFORT_SECURITY_FEATURES: tuple[tuple[str, str], ...] = (
    ("Dependabot alerts", "/repos/{repo}/vulnerability-alerts"),
    ("Dependabot security updates", "/repos/{repo}/automated-security-fixes"),
)

_DEPENDABOT_YML_PATH = ".github/dependabot.yml"

_LANG_ECOSYSTEM_MAP: dict[str, str] = {
    "python": "pip",
    "go": "gomod",
    "gin": "gomod",
    "react": "npm",
}

_LANG_CODEQL_MAP: dict[str, str] = {
    "python": "python",
    "go": "go",
    "gin": "go",
    "react": "javascript-typescript",
}


def _is_managed_ruleset_name(name: object) -> bool:
    return isinstance(name, str) and (
        name == _SETTINGS_RULESET_NAME or name in _LEGACY_RULESET_NAMES
    )


def _api_headers() -> list[str]:
    return []  # kept for any residual callers; not used by _api anymore


def _repo_patch_payload() -> str:
    return json.dumps(
        {
            "allow_squash_merge": True,
            "squash_merge_commit_title": "PR_TITLE",
            "squash_merge_commit_message": "PR_BODY",
            "allow_merge_commit": False,
            "allow_rebase_merge": False,
            "delete_branch_on_merge": True,
            "allow_auto_merge": False,
            "is_template": False,
        },
        indent=2,
    )


_LANGUAGE_CI_CONTEXT: dict[str, list[str]] = {
    "react": ["react"],
    # The python CI job runs as a lint/type/coverage matrix, so GitHub reports
    # three separate check-run names -- never a bare "python" -- for each
    # matrix leg. A bare "python" required context can never be satisfied.
    "python": ["python (lint)", "python (type)", "python (coverage)"],
    "go": ["go"],
    "gin": ["go"],
}

# Every context the language map can require, for pinning under a gate (#400).
_LANGUAGE_CI_CONTEXTS: frozenset[str] = frozenset(
    ctx for contexts in _LANGUAGE_CI_CONTEXT.values() for ctx in contexts
)


def _gate_pin_for(context: str, gate: GateProfile | None) -> int | None:
    """The integration_id ``gate`` pins ``context`` to, or None if unpinned.

    An explicit ``app_checks`` pin wins; otherwise a language CI context gets
    the profile's ``language_checks_integration_id`` (#400). No gate, no pin,
    so the payload without --gate is unchanged.
    """
    if gate is None:
        return None
    pinned = dict(gate.app_checks)
    if context in pinned:
        return pinned[context]
    if context in _LANGUAGE_CI_CONTEXTS:
        return gate.language_checks_integration_id
    return None


def _pull_request_rule_parameters(gate: GateProfile | None) -> dict[str, object]:
    params: dict[str, object] = {
        "allowed_merge_methods": ["squash"],
        "dismiss_stale_reviews_on_push": (
            gate.dismiss_stale_reviews_on_push if gate else False
        ),
        "require_code_owner_review": False,
        "require_last_push_approval": (
            gate.require_last_push_approval if gate else False
        ),
        "required_approving_review_count": (
            gate.required_approving_review_count if gate else 0
        ),
        "required_review_thread_resolution": True,
    }
    if gate:
        # Only gate rulesets send this; the default-branch payload is unchanged.
        params["require_extra_approval_for_unattributed_changes"] = (
            gate.require_extra_approval_for_unattributed_changes
        )
    return params


def _required_status_check_entries(
    contexts: list[str], gate: GateProfile | None
) -> list[dict[str, object]]:
    """Build required_status_checks entries; gate app checks carry integration_id."""
    entries: list[dict[str, object]] = []
    seen: set[str] = set()
    all_contexts = list(contexts)
    if gate:
        all_contexts += list(gate.extra_contexts) + [c for c, _ in gate.app_checks]
    for ctx in all_contexts:
        if ctx in seen:
            continue
        seen.add(ctx)
        entry: dict[str, object] = {"context": ctx}
        pin = _gate_pin_for(ctx, gate)
        if pin is not None:
            entry["integration_id"] = pin
        entries.append(entry)
    return entries


def _default_required_contexts(
    languages: list[str] | None, gate: GateProfile | None
) -> list[str]:
    """Built-in required contexts: SOP checks plus language CI contexts.

    Empty under a gate that carries a repo's own check list (#381): then the
    gate's app_checks are the whole list.
    """
    if gate is not None and not gate.default_checks:
        return []
    contexts = list(_ALWAYS_REQUIRED_CONTEXTS)
    if languages:
        for lang in dict.fromkeys(languages):
            for ctx in _LANGUAGE_CI_CONTEXT.get(lang, []):
                if ctx not in contexts:
                    contexts.append(ctx)
    return contexts


def _default_branch_ruleset_payload(
    languages: list[str] | None = None,
    *,
    include_code_quality: bool = True,
    gate: GateProfile | None = None,
) -> str:
    rules: list[dict[str, object]] = [
        {"type": "creation"},
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "required_linear_history"},
        {
            "type": "pull_request",
            "parameters": _pull_request_rule_parameters(gate),
        },
    ]
    if gate is None or gate.code_scanning:
        rules.append(
            {
                "type": "code_scanning",
                "parameters": {
                    "code_scanning_tools": [
                        {
                            "tool": "CodeQL",
                            "alerts_threshold": "errors_and_warnings",
                            "security_alerts_threshold": "high_or_higher",
                        }
                    ]
                },
            }
        )
    if include_code_quality:
        rules.append(
            {
                "type": "code_quality",
                "parameters": {
                    "code_quality_tools": [
                        {
                            "tool": "CodeQL",
                            "severity": "notes",
                        }
                    ]
                },
            }
        )
    rules.append(
        {
            "type": "copilot_code_review",
            "parameters": {
                "review_draft_pull_requests": True,
                "review_on_push": True,
            },
        }
    )

    contexts = _default_required_contexts(languages, gate)
    rules.append(
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": _required_status_check_entries(
                    contexts, gate
                ),
                "strict_required_status_checks_policy": False,
            },
        }
    )
    payload: dict[str, object] = {
        "name": _SETTINGS_RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "conditions": {
            "ref_name": {
                "include": ["~DEFAULT_BRANCH"],
                "exclude": [],
            }
        },
        "rules": rules,
    }
    if gate is not None:
        # A merge gate has no bypass list. Sent explicitly so a PUT clears any
        # actors already on the ruleset instead of leaving them in place.
        payload["bypass_actors"] = []
    return json.dumps(payload, indent=2)


def _security_and_analysis_payload(feature: str) -> str:
    return json.dumps(
        {"security_and_analysis": {feature: {"status": "enabled"}}},
        indent=2,
    )


def _load_env_file(path: Path) -> dict[str, str]:
    loaded: dict[str, str] = {}
    if not path.exists():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().rstrip("\r")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        loaded[key] = value
    return loaded


def _build_env(repo_dir: Path) -> dict[str, str]:
    env = dict(os.environ)

    for env_file in (Path.cwd() / ".env", repo_dir / ".env"):
        for key, value in _load_env_file(env_file).items():
            env.setdefault(key, value)

    resolved_token = resolve_gh_token(env)
    current_gh_token = env.get("GH_TOKEN")
    if resolved_token and (
        not current_gh_token or is_placeholder_token(current_gh_token)
    ):
        env["GH_TOKEN"] = resolved_token

    if not env.get("GITHUB_ORG") and env.get("github_org"):
        env["GITHUB_ORG"] = env["github_org"]
    if not env.get("GITHUB_REPO") and env.get("github_repo"):
        env["GITHUB_REPO"] = env["github_repo"]
    if not env.get("GH_REPO"):
        if env.get("GITHUB_REPOSITORY"):
            env["GH_REPO"] = env["GITHUB_REPOSITORY"]
        elif env.get("github_full_repo"):
            env["GH_REPO"] = env["github_full_repo"]

    return env


def _run(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        text=True,
        input=stdin_text,
        capture_output=True,
        check=False,
    )


def _api(
    *,
    repo_dir: Path,
    env: dict[str, str],
    method: str,
    endpoint: str,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )
    data = json.loads(stdin_text) if stdin_text else None
    return _github_rest(method, endpoint, token, data)


def _read_failure_reason(cp: subprocess.CompletedProcess[str], *, fallback: str) -> str:
    """Turn a failed API read into a short, human-readable reason.

    GitHub error bodies are JSON with a ``message`` field (for example "Upgrade to
    GitHub Pro or make this repository public to enable this feature."); surface
    that instead of the raw body, prefixed with the HTTP status when known.
    """
    raw = (cp.stderr or cp.stdout or "").strip()
    message = raw
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        api_message = payload.get("message")
        if isinstance(api_message, str) and api_message.strip():
            message = api_message.strip()
    message = message or fallback
    if cp.returncode >= 100:
        return f"HTTP {cp.returncode}: {message}"
    return message


def _load_json(text: str, *, error_message: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(error_message) from exc


def _get_repo_info(
    *, repo_dir: Path, env: dict[str, str], repo: str
) -> dict[str, object]:
    cp = _api(repo_dir=repo_dir, env=env, method="GET", endpoint=f"/repos/{repo}")
    if cp.returncode != 0:
        raise RuntimeError(cp.stderr.strip() or f"Failed loading repository: {repo}")
    payload = _load_json(
        cp.stdout,
        error_message=f"Unexpected repository metadata response for {repo}.",
    )
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected repository metadata response for {repo}.")
    return payload


def _list_repo_rulesets(
    *, repo_dir: Path, env: dict[str, str], repo: str
) -> list[dict[str, object]]:
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="GET",
        endpoint=f"/repos/{repo}/rulesets?includes_parents=false&targets=branch",
    )
    if cp.returncode != 0:
        raise CouldNotVerifyError(
            "rulesets read failed: "
            + _read_failure_reason(cp, fallback=f"Failed listing rulesets for {repo}.")
        )
    try:
        payload = _load_json(
            cp.stdout,
            error_message=f"Unexpected rulesets response for {repo}.",
        )
    except RuntimeError as exc:
        raise CouldNotVerifyError(str(exc)) from exc
    if not isinstance(payload, list):
        raise CouldNotVerifyError(f"Unexpected rulesets response for {repo}.")
    return [item for item in payload if isinstance(item, dict)]


def _get_repo_ruleset(
    *, repo_dir: Path, env: dict[str, str], repo: str, ruleset_id: int
) -> dict[str, object]:
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="GET",
        endpoint=f"/repos/{repo}/rulesets/{ruleset_id}",
    )
    if cp.returncode != 0:
        raise CouldNotVerifyError(
            f"ruleset {ruleset_id} read failed: "
            + _read_failure_reason(
                cp, fallback=f"Failed loading ruleset {ruleset_id} for {repo}."
            )
        )
    try:
        payload = _load_json(
            cp.stdout,
            error_message=f"Unexpected ruleset response for {repo}#{ruleset_id}.",
        )
    except RuntimeError as exc:
        raise CouldNotVerifyError(str(exc)) from exc
    if not isinstance(payload, dict):
        raise CouldNotVerifyError(
            f"Unexpected ruleset response for {repo}#{ruleset_id}."
        )
    return payload


def _branch_protection_endpoint(*, repo: str, branch: str) -> str:
    return f"/repos/{repo}/branches/{quote(branch, safe='')}/protection"


def _clear_legacy_branch_protection(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    out: Callable[[str], None],
) -> None:
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="DELETE",
        endpoint=_branch_protection_endpoint(repo=repo, branch=default_branch),
    )
    if cp.returncode == 0:
        out(f"Removed legacy branch protection from {default_branch}.")
        return

    message = (cp.stderr or cp.stdout or "").strip().lower()
    # Only GitHub's specific 404 messages mean "no protection". A bare
    # "Not Found" can also be a token that cannot see the endpoint, so it
    # goes to could-not-verify instead of PASS (Rook, #386).
    not_found_markers = (
        "branch not protected",
        "branch not found",
    )
    if any(marker in message for marker in not_found_markers):
        return

    raise RuntimeError(
        cp.stderr.strip()
        or f"Failed removing legacy branch protection from {default_branch}."
    )


_CODE_QUALITY_REJECTED_WARNING = (
    "Warning: code_quality rule not supported on this repo; applying ruleset "
    f"without it. Add '{CODE_QUALITY_KEY}: false' to {CONFIG_FILENAME} so check "
    "does not report the missing rule as drift (#403)."
)


_CODE_SCANNING_SKIP_LINE = (
    f"SKIP  code_scanning: disabled by {CONFIG_FILENAME} "
    "(no CodeQL rule, default setup not enabled)"
)


def _code_quality_skip_line(source: str) -> str:
    """The SKIP line printed when the code_quality rule is opted out."""
    return f"SKIP  code_quality: disabled by {source}"


def _sync_default_branch_ruleset(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    out: Callable[[str], None],
    warn: Callable[[str], None] | None = None,
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    code_quality_opt_out: str | None = None,
) -> None:
    """Create or update the managed default-branch ruleset.

    ``code_quality_opt_out`` (``.repo-scaffold.yml`` or ``--no-code-quality``,
    see ``code_quality_opt_out()``) sends the payload without the
    code_quality rule straight away. Otherwise the full payload is tried first
    and, when GitHub rejects code_quality, the fallback is sent with a warning
    pointing at the config key (#403).
    """
    emit_warn = warn if warn is not None else out
    managed_rulesets = [
        item
        for item in _list_repo_rulesets(repo_dir=repo_dir, env=env, repo=repo)
        if _is_managed_ruleset_name(item.get("name"))
    ]

    def _apply_payload(payload: str, method: str, endpoint: str) -> bool:
        cp = _api(
            repo_dir=repo_dir,
            env=env,
            method=method,
            endpoint=endpoint,
            stdin_text=payload,
        )
        if cp.returncode == 0:
            return True
        err = cp.stderr.strip() or cp.stdout.strip() or ""
        if "code_quality" in err.lower() or "invalid property /rules/" in err.lower():
            return False
        raise RuntimeError(err or f"Failed applying managed ruleset ({method}).")

    payload = _default_branch_ruleset_payload(languages=languages, gate=gate)
    fallback_payload = _default_branch_ruleset_payload(
        languages=languages, include_code_quality=False, gate=gate
    )
    if code_quality_opt_out is not None:
        out(_code_quality_skip_line(code_quality_opt_out))
        payload = fallback_payload

    if managed_rulesets:
        ruleset_id = managed_rulesets[0].get("id")
        if not isinstance(ruleset_id, int):
            raise RuntimeError("Managed ruleset exists but is missing a numeric id.")
        endpoint = f"/repos/{repo}/rulesets/{ruleset_id}"
        if not _apply_payload(payload, "PUT", endpoint):
            emit_warn(_CODE_QUALITY_REJECTED_WARNING)
            cp2 = _api(
                repo_dir=repo_dir,
                env=env,
                method="PUT",
                endpoint=endpoint,
                stdin_text=fallback_payload,
            )
            if cp2.returncode != 0:
                raise RuntimeError(
                    cp2.stderr.strip() or "Failed updating managed ruleset."
                )
        out(f"Updated ruleset '{_SETTINGS_RULESET_NAME}'.")
        return

    endpoint = f"/repos/{repo}/rulesets"
    if not _apply_payload(payload, "POST", endpoint):
        emit_warn(_CODE_QUALITY_REJECTED_WARNING)
        cp2 = _api(
            repo_dir=repo_dir,
            env=env,
            method="POST",
            endpoint=endpoint,
            stdin_text=fallback_payload,
        )
        if cp2.returncode != 0:
            raise RuntimeError(cp2.stderr.strip() or "Failed creating managed ruleset.")
    out(f"Created ruleset '{_SETTINGS_RULESET_NAME}'.")


_GATE_RULESET_NAME_TEMPLATE = "merge-gate {branch} (managed by repo-scaffold)"
_PLAN_ERROR_MARKER = "upgrade to github pro or make this repository public"


def _gate_ruleset_name(branch: str) -> str:
    return _GATE_RULESET_NAME_TEMPLATE.format(branch=branch)


def _rulesets_api_error(err: str, fallback: str) -> RuntimeError:
    """Turn a rulesets API failure into a one-line reason."""
    if _PLAN_ERROR_MARKER in err.lower():
        return RuntimeError("rulesets unavailable: private repo on Free plan")
    return RuntimeError(err.strip() or fallback)


# Ruleset ref_name patterns use fnmatch (* ? [ ]) and the ~DEFAULT_BRANCH /
# ~ALL tokens; git branch names may not contain these or ^ : \ or spaces, so
# rejecting them keeps the gate ruleset on exactly one literal branch.
_NON_PLAIN_BRANCH_CHARS = frozenset("*?[]~^:\\ \t")


def _is_plain_branch_name(branch: str) -> bool:
    if not branch or branch.startswith(("refs/", "-", "/")) or branch.endswith("/"):
        return False
    if ".." in branch or "//" in branch or "@{" in branch:
        return False
    return not any(ch in _NON_PLAIN_BRANCH_CHARS for ch in branch)


def _refuse_default_branch(
    *, repo_dir: Path, env: dict[str, str], repo: str, branch: str
) -> None:
    """apply gate never targets the default branch; that is apply rules --gate."""
    info = _get_repo_info(repo_dir=repo_dir, env=env, repo=repo)
    default_branch = info.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise RuntimeError(f"Cannot read the default branch of {repo}.")
    if branch == default_branch:
        raise RuntimeError(
            f"--branch {branch!r} is the default branch of {repo}; apply gate only "
            "targets a non-default branch (use apply rules --gate for the default)."
        )


def _gate_ruleset_payload(*, branch: str, gate: GateProfile) -> dict[str, object]:
    """Ruleset that gates merges into one branch: reviews + pinned checks only.

    Targets ``refs/heads/<branch>`` so a pilot branch can be gated without
    touching the default-branch ruleset.
    """
    if not _is_plain_branch_name(branch):
        raise RuntimeError(f"--branch must be a plain branch name, got {branch!r}.")
    return {
        "name": _gate_ruleset_name(branch),
        "target": "branch",
        "enforcement": "active",
        # Empty on purpose: nobody may bypass the gate. Sent on POST and PUT so
        # an update also clears actors someone added by hand.
        "bypass_actors": [],
        "conditions": {
            "ref_name": {
                "include": [f"refs/heads/{branch}"],
                "exclude": [],
            }
        },
        "rules": [
            {
                "type": "pull_request",
                "parameters": _pull_request_rule_parameters(gate),
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": _required_status_check_entries([], gate),
                    "strict_required_status_checks_policy": False,
                },
            },
        ],
    }


def _status_check_key(item: object) -> tuple[object, object] | None:
    if not isinstance(item, dict):
        return None
    return (item.get("context"), item.get("integration_id"))


def _status_check_label(key: tuple[object, object]) -> str:
    context, integration_id = key
    if integration_id is None:
        return repr(context)
    return f"{context!r}@{integration_id}"


_UNKNOWN_PREFIX = "UNKNOWN "


def _bypass_actors_drift(actual: dict[str, object]) -> list[str]:
    """A gate ruleset must have an empty bypass list.

    GitHub only returns ``bypass_actors`` to callers who can manage the
    ruleset, so a missing key means we cannot tell: report UNKNOWN, never
    "in sync".
    """
    if "bypass_actors" not in actual:
        return [
            f"{_UNKNOWN_PREFIX}bypass_actors not returned by the API "
            "(token may lack admin access); cannot confirm the list is empty"
        ]
    actors = actual.get("bypass_actors")
    if not isinstance(actors, list):
        return [f"bypass_actors expected [] got {actors!r}"]
    if actors:
        return [f"bypass_actors expected [] got {actors!r}"]
    return []


def _is_unknown_detail(detail: str) -> bool:
    return detail.startswith(_UNKNOWN_PREFIX)


def _ruleset_drift(desired: dict[str, object], actual: dict[str, object]) -> list[str]:
    """List how ``actual`` differs from ``desired`` (empty list = in sync).

    Rule parameters are compared on the keys rs sets; extra keys GitHub adds
    are ignored. Required status checks compare as exact (context,
    integration_id) sets, so a lost or changed app pin is drift. When
    ``desired`` carries ``bypass_actors`` (always [] for a gate), any actor on
    ``actual`` is drift and a missing list is UNKNOWN.
    """
    drifts: list[str] = []
    if "bypass_actors" in desired:
        drifts.extend(_bypass_actors_drift(actual))
    for key in ("target", "enforcement"):
        if actual.get(key) != desired.get(key):
            drifts.append(
                f"{key} expected {desired.get(key)!r} got {actual.get(key)!r}"
            )

    want_ref = desired.get("conditions", {})
    have_cond = actual.get("conditions")
    have_ref = have_cond.get("ref_name") if isinstance(have_cond, dict) else None
    want_ref_name = want_ref.get("ref_name") if isinstance(want_ref, dict) else None
    if have_ref != want_ref_name:
        drifts.append(
            f"conditions.ref_name expected {want_ref_name!r} got {have_ref!r}"
        )
    if isinstance(have_cond, dict) and isinstance(want_ref, dict):
        for extra_key in sorted(set(have_cond) - set(want_ref)):
            drifts.append(f"conditions.{extra_key} unexpected {have_cond[extra_key]!r}")

    def _rule_map(raw: object) -> dict[str, dict[str, object]]:
        found: dict[str, dict[str, object]] = {}
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and isinstance(item.get("type"), str):
                    found[str(item["type"])] = item
        return found

    want_rules = _rule_map(desired.get("rules"))
    have_rules = _rule_map(actual.get("rules"))
    for rule_type in want_rules:
        if rule_type not in have_rules:
            drifts.append(f"missing rule: {rule_type}")
    for rule_type in have_rules:
        if rule_type not in want_rules:
            drifts.append(f"unexpected rule: {rule_type}")

    for rule_type, want_rule in want_rules.items():
        have_rule = have_rules.get(rule_type)
        if have_rule is None:
            continue
        want_params = want_rule.get("parameters")
        have_params = have_rule.get("parameters")
        if not isinstance(want_params, dict):
            continue
        if not isinstance(have_params, dict):
            drifts.append(f"{rule_type} parameters missing or invalid")
            continue
        for key, want in want_params.items():
            have = have_params.get(key)
            if key == "required_status_checks":
                want_set = {_status_check_key(i) for i in want or []} - {None}
                have_set = (
                    {_status_check_key(i) for i in have} - {None}
                    if isinstance(have, list)
                    else set()
                )
                for missing in sorted(want_set - have_set, key=repr):
                    assert missing is not None
                    drifts.append(
                        "required_status_checks missing "
                        f"{_status_check_label(missing)}"
                    )
                for extra in sorted(have_set - want_set, key=repr):
                    assert extra is not None
                    drifts.append(
                        "required_status_checks unexpected "
                        f"{_status_check_label(extra)}"
                    )
                continue
            if key == "allowed_merge_methods" and isinstance(have, list):
                have = sorted(have)
                want = sorted(want) if isinstance(want, list) else want
            if have != want:
                drifts.append(f"{rule_type}.{key} expected {want!r} got {have!r}")
    return drifts


@dataclass(frozen=True)
class GateRulesetResult:
    repo: str
    branch: str
    ruleset_name: str
    action: str  # "create", "update", "unchanged" (prefixed "planned " on preview)
    drifts: tuple[str, ...]


def _find_ruleset_by_name(
    *, repo_dir: Path, env: dict[str, str], repo: str, name: str
) -> dict[str, object] | None:
    try:
        listed = _list_repo_rulesets(repo_dir=repo_dir, env=env, repo=repo)
    except RuntimeError as exc:
        raise _rulesets_api_error(str(exc), f"Failed listing rulesets for {repo}.")
    matches = [item for item in listed if item.get("name") == name]
    if not matches:
        return None
    ruleset_id = matches[0].get("id")
    if not isinstance(ruleset_id, int):
        raise RuntimeError(f"Ruleset {name!r} exists but is missing a numeric id.")
    return _get_repo_ruleset(
        repo_dir=repo_dir, env=env, repo=repo, ruleset_id=ruleset_id
    )


def _sync_gate_ruleset(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    branch: str,
    gate: GateProfile,
    dry_run: bool,
    out: Callable[[str], None],
) -> GateRulesetResult:
    """Create or update the per-branch merge-gate ruleset; idempotent."""
    desired = _gate_ruleset_payload(branch=branch, gate=gate)
    name = str(desired["name"])
    prefix = "[dry-run] " if dry_run else ""
    try:
        _refuse_default_branch(repo_dir=repo_dir, env=env, repo=repo, branch=branch)
    except RuntimeError as exc:
        raise _rulesets_api_error(str(exc), f"Failed loading repository: {repo}")

    existing = _find_ruleset_by_name(repo_dir=repo_dir, env=env, repo=repo, name=name)
    if existing is None:
        action = "create"
        drifts: list[str] = ["ruleset missing"]
    else:
        drifts = _ruleset_drift(desired, existing)
        action = "update" if drifts else "unchanged"

    out(f"{prefix}merge-gate ruleset {name!r} on {repo}: {action}")
    for detail in drifts:
        if _is_unknown_detail(detail):
            out(f"{prefix}  {detail}")
        else:
            out(f"{prefix}  DRIFT {detail}")
    if dry_run:
        out(f"{prefix}payload:")
        for line in json.dumps(desired, indent=2).splitlines():
            out(f"{prefix}  {line}")
        return GateRulesetResult(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            action=f"planned {action}",
            drifts=tuple(drifts),
        )

    if action == "unchanged":
        return GateRulesetResult(
            repo=repo, branch=branch, ruleset_name=name, action=action, drifts=()
        )

    if existing is None:
        method, endpoint = "POST", f"/repos/{repo}/rulesets"
    else:
        method, endpoint = "PUT", f"/repos/{repo}/rulesets/{existing['id']}"
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method=method,
        endpoint=endpoint,
        stdin_text=json.dumps(desired),
    )
    if cp.returncode != 0:
        raise _rulesets_api_error(
            cp.stderr or cp.stdout or "",
            f"Failed to {action} merge-gate ruleset {name!r}.",
        )
    out(f"{'Created' if existing is None else 'Updated'} ruleset {name!r}.")
    return GateRulesetResult(
        repo=repo, branch=branch, ruleset_name=name, action=action, drifts=tuple(drifts)
    )


def apply_gate_ruleset(
    *,
    repo_dir: Path,
    repo: str,
    branch: str,
    gate: GateProfile,
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> GateRulesetResult:
    """Preview (dry_run) or create/update the merge-gate ruleset on one branch."""
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    return _sync_gate_ruleset(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        branch=branch,
        gate=gate,
        dry_run=dry_run,
        out=out,
    )


def _gate_ruleset_target_problem(ruleset: dict[str, object], branch: str) -> str | None:
    """Why ``ruleset`` is not exactly our gate on ``branch`` (None = it is).

    Strict on purpose: remove only deletes a ruleset whose single target is
    ``refs/heads/<branch>``, so a same-named ruleset aimed anywhere else is
    never touched.
    """
    if ruleset.get("target") != "branch":
        return f"target is {ruleset.get('target')!r}, not 'branch'"
    conditions = ruleset.get("conditions")
    if not isinstance(conditions, dict) or set(conditions) != {"ref_name"}:
        return f"conditions are {conditions!r}, expected only ref_name"
    ref_name = conditions.get("ref_name")
    if not isinstance(ref_name, dict):
        return f"conditions.ref_name is {ref_name!r}"
    include = ref_name.get("include")
    want = [f"refs/heads/{branch}"]
    if include != want:
        return f"ref_name.include is {include!r}, expected {want!r}"
    if ref_name.get("exclude") not in ([], None):
        return f"ref_name.exclude is {ref_name.get('exclude')!r}, expected []"
    return None


def _remove_gate_ruleset(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    branch: str,
    dry_run: bool,
    out: Callable[[str], None],
) -> GateRulesetResult:
    """Delete the merge-gate ruleset ``apply gate`` made for ``branch``.

    Matches by our exact ruleset name AND a single ``refs/heads/<branch>``
    target. No match is a no-op; a name match with any other target is
    refused without writing anything.
    """
    if not _is_plain_branch_name(branch):
        raise RuntimeError(f"--branch must be a plain branch name, got {branch!r}.")
    name = _gate_ruleset_name(branch)
    prefix = "[dry-run] " if dry_run else ""
    try:
        listed = _list_repo_rulesets(repo_dir=repo_dir, env=env, repo=repo)
    except RuntimeError as exc:
        raise _rulesets_api_error(str(exc), f"Failed listing rulesets for {repo}.")
    matches = [item for item in listed if item.get("name") == name]
    if not matches:
        out(f"{prefix}merge-gate ruleset {name!r} on {repo}: nothing to remove")
        return GateRulesetResult(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            action="nothing to remove",
            drifts=(),
        )
    if len(matches) > 1:
        raise RuntimeError(
            f"Refusing to remove: {len(matches)} rulesets on {repo} are named "
            f"{name!r}; nothing changed."
        )
    ruleset_id = matches[0].get("id")
    if not isinstance(ruleset_id, int):
        raise RuntimeError(f"Ruleset {name!r} exists but is missing a numeric id.")
    try:
        detail = _get_repo_ruleset(
            repo_dir=repo_dir, env=env, repo=repo, ruleset_id=ruleset_id
        )
    except RuntimeError as exc:
        raise _rulesets_api_error(str(exc), f"Failed loading ruleset {ruleset_id}.")
    problem = _gate_ruleset_target_problem(detail, branch)
    if problem is not None:
        raise RuntimeError(
            f"Refusing to remove ruleset {ruleset_id} {name!r} on {repo}: {problem}; "
            "nothing changed."
        )
    if dry_run:
        out(
            f"{prefix}would delete merge-gate ruleset {ruleset_id} {name!r} on "
            f"{repo} (targets refs/heads/{branch})"
        )
        return GateRulesetResult(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            action=f"planned remove {ruleset_id}",
            drifts=(),
        )
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="DELETE",
        endpoint=f"/repos/{repo}/rulesets/{ruleset_id}",
    )
    if cp.returncode != 0:
        raise _rulesets_api_error(
            cp.stderr or cp.stdout or "",
            f"Failed to delete merge-gate ruleset {ruleset_id} {name!r}.",
        )
    out(f"Deleted ruleset {ruleset_id} {name!r}.")
    return GateRulesetResult(
        repo=repo,
        branch=branch,
        ruleset_name=name,
        action=f"removed {ruleset_id}",
        drifts=(),
    )


def remove_gate_ruleset(
    *,
    repo_dir: Path,
    repo: str,
    branch: str,
    dry_run: bool,
    out: Callable[[str], None] = print,
) -> GateRulesetResult:
    """Preview (dry_run) or delete the merge-gate ruleset on one branch."""
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    return _remove_gate_ruleset(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        branch=branch,
        dry_run=dry_run,
        out=out,
    )


@dataclass(frozen=True)
class GateCheckSummary:
    repo: str
    branch: str
    ruleset_name: str
    ruleset_id: int | None
    found: bool
    drifts: tuple[str, ...]
    unknowns: tuple[str, ...]

    @property
    def exit_code(self) -> int:
        """3 = could not verify (wins), 1 = drift or no ruleset, 0 = clean."""
        if self.unknowns:
            return 3
        if self.drifts or not self.found:
            return 1
        return 0


def _pinned_contexts(desired: dict[str, object] | None, gate: GateProfile) -> list[str]:
    """Contexts the gate pins: app_checks first, then pinned language checks."""
    contexts = [context for context, _ in gate.app_checks]
    rules = desired.get("rules") if isinstance(desired, dict) else None
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
            continue
        params = rule.get("parameters")
        entries = (
            params.get("required_status_checks") if isinstance(params, dict) else None
        )
        for item in entries if isinstance(entries, list) else []:
            context = item.get("context") if isinstance(item, dict) else None
            if (
                isinstance(context, str)
                and "integration_id" in item
                and context not in contexts
            ):
                contexts.append(context)
    return contexts


def _gate_check_fields(
    ruleset: dict[str, object],
    gate: GateProfile,
    desired: dict[str, object] | None = None,
) -> list[tuple[str, str]]:
    """The fields a human checks on a gate ruleset, as (label, value) lines.

    Each pinned required check gets a line: the profile's app_checks, plus the
    pinned language CI checks in ``desired`` (#400).
    """
    fields: list[tuple[str, str]] = [
        ("enforcement", repr(ruleset.get("enforcement"))),
        ("target", repr(ruleset.get("target"))),
    ]
    conditions = ruleset.get("conditions")
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    if isinstance(ref_name, dict):
        fields.append(("target refs include", repr(ref_name.get("include"))))
        fields.append(("target refs exclude", repr(ref_name.get("exclude"))))
    else:
        fields.append(("target refs", repr(ref_name)))
    fields.append(
        (
            "bypass_actors",
            (
                repr(ruleset.get("bypass_actors"))
                if "bypass_actors" in ruleset
                else "(not returned by the API)"
            ),
        )
    )
    rules: dict[str, dict[str, object]] = {}
    raw_rules = ruleset.get("rules")
    if isinstance(raw_rules, list):
        for item in raw_rules:
            if isinstance(item, dict) and isinstance(item.get("type"), str):
                rules[str(item["type"])] = item
    status_params = rules.get("required_status_checks", {}).get("parameters")
    entries = (
        status_params.get("required_status_checks")
        if isinstance(status_params, dict)
        else None
    )
    for context in _pinned_contexts(desired, gate):
        pins = [
            item.get("integration_id")
            for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, dict) and item.get("context") == context
        ]
        value = (
            "missing"
            if not pins
            else ", ".join(f"integration_id {pin!r}" for pin in pins)
        )
        fields.append((f"required check {context!r}", value))
    pr_params = rules.get("pull_request", {}).get("parameters")
    approvals = (
        pr_params.get("required_approving_review_count")
        if isinstance(pr_params, dict)
        else None
    )
    fields.append(("required approvals", repr(approvals)))
    for key in (
        "require_last_push_approval",
        "require_extra_approval_for_unattributed_changes",
    ):
        flag = pr_params.get(key) if isinstance(pr_params, dict) else None
        fields.append((key, repr(flag)))
    return fields


def _lacks_code_quality_rule(ruleset: dict[str, object]) -> bool:
    """True when the live ruleset has a rule list with no code_quality rule.

    A missing code_quality rule is drift unless the repo opts out with
    ``code_quality: false`` in .repo-scaffold.yml or ``--no-code-quality``
    (#403); then check prints a SKIP line instead. A present but wrong rule is
    drift either way. A non-list ``rules`` returns False: that is reported as
    invalid rules, never skipped.
    """
    rules = ruleset.get("rules")
    if not isinstance(rules, list):
        return False
    return not any(
        isinstance(rule, dict) and rule.get("type") == "code_quality" for rule in rules
    )


def _check_gate_ruleset(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    branch: str,
    gate: GateProfile,
    out: Callable[[str], None],
    languages: list[str] | Callable[[], list[str]] | None = None,
    code_quality_opt_out: str | None = None,
) -> GateCheckSummary:
    """Read-only: compare the branch's gate ruleset with what apply sends.

    On a non-default branch the gate is the ``merge-gate <branch>`` ruleset
    ``apply gate`` makes. On the default branch it is the managed
    default-branch ruleset ``apply rules --gate`` makes (#397). Either way the
    desired payload comes from the same builder apply uses and is compared with
    ``_ruleset_drift``, so check and apply cannot disagree. Only GET requests
    are made. A failed or unreadable read is UNKNOWN (exit 3), never PASS.

    ``languages`` (a list, or a callable resolved only when needed) sets the
    language CI contexts expected on the default-branch ruleset.

    On the default branch a missing code_quality rule is drift unless
    ``code_quality_opt_out`` names what opted out (``.repo-scaffold.yml`` or
    ``--no-code-quality``); then a SKIP line says which. A present
    code_quality rule is always compared, so a wrong one is drift (#403).
    """
    if not _is_plain_branch_name(branch):
        raise ValueError(f"--branch must be a plain branch name, got {branch!r}.")

    default_branch: object = None
    repo_error: str | None = None
    try:
        default_branch = _get_repo_info(repo_dir=repo_dir, env=env, repo=repo).get(
            "default_branch"
        )
    except RuntimeError as exc:
        repo_error = str(_rulesets_api_error(str(exc), "loading repository failed"))
    if repo_error is None and (
        not isinstance(default_branch, str) or not default_branch
    ):
        repo_error = f"cannot read the default branch of {repo}"

    is_default = repo_error is None and branch == default_branch
    label = "default-branch ruleset" if is_default else "merge-gate ruleset"
    langs: list[str] | None = None
    if is_default:
        langs = languages() if callable(languages) else languages
        desired: dict[str, object] = json.loads(
            _default_branch_ruleset_payload(languages=langs or None, gate=gate)
        )
    else:
        desired = _gate_ruleset_payload(branch=branch, gate=gate)
    name = str(desired["name"])
    out(f"check {label} {name!r} on {repo}")

    def _unknown(reason: str, ruleset_id: int | None = None) -> GateCheckSummary:
        line = f"UNKNOWN {label}: could not verify: {reason}"
        out(line)
        return GateCheckSummary(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            ruleset_id=ruleset_id,
            found=ruleset_id is not None,
            drifts=(),
            unknowns=(line,),
        )

    if repo_error is not None:
        return _unknown(repo_error)
    try:
        listed = _list_repo_rulesets(repo_dir=repo_dir, env=env, repo=repo)
    except RuntimeError as exc:
        if is_plan_gated_error(str(exc)):
            out(f"FAIL  {label}: {UNPROTECTED_DETAIL}")
            return GateCheckSummary(
                repo=repo,
                branch=branch,
                ruleset_name=name,
                ruleset_id=None,
                found=False,
                drifts=(UNPROTECTED_DETAIL,),
                unknowns=(),
            )
        return _unknown(str(_rulesets_api_error(str(exc), "listing rulesets failed")))
    matches = [item for item in listed if item.get("name") == name]
    if not matches:
        out(f"DRIFT {label}: no ruleset named {name!r}")
        return GateCheckSummary(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            ruleset_id=None,
            found=False,
            drifts=("ruleset missing",),
            unknowns=(),
        )
    if len(matches) > 1:
        detail = f"{len(matches)} rulesets named {name!r}"
        out(f"DRIFT {label}: {detail}")
        return GateCheckSummary(
            repo=repo,
            branch=branch,
            ruleset_name=name,
            ruleset_id=None,
            found=True,
            drifts=(detail,),
            unknowns=(),
        )
    ruleset_id = matches[0].get("id")
    if not isinstance(ruleset_id, int):
        return _unknown(f"ruleset {name!r} has no numeric id")
    try:
        actual = _get_repo_ruleset(
            repo_dir=repo_dir, env=env, repo=repo, ruleset_id=ruleset_id
        )
    except RuntimeError as exc:
        return _unknown(
            str(_rulesets_api_error(str(exc), f"loading ruleset {ruleset_id} failed")),
            ruleset_id,
        )

    if (
        is_default
        and code_quality_opt_out is not None
        and _lacks_code_quality_rule(actual)
    ):
        # Opted out: compare against the payload apply sends without it.
        desired = json.loads(
            _default_branch_ruleset_payload(
                languages=langs or None, include_code_quality=False, gate=gate
            )
        )
        out(_code_quality_skip_line(code_quality_opt_out))

    out(f"ruleset id: {ruleset_id}")
    for field_label, value in _gate_check_fields(actual, gate, desired):
        out(f"  {field_label}: {value}")
    drifts: list[str] = []
    unknowns: list[str] = []
    for detail in _ruleset_drift(desired, actual):
        if _is_unknown_detail(detail):
            line = f"UNKNOWN {label}: could not verify: {detail[len(_UNKNOWN_PREFIX):]}"
            unknowns.append(line)
            out(line)
        else:
            drifts.append(detail)
            out(f"DRIFT {label}: {detail}")
    if not drifts and not unknowns:
        out(f"PASS  {label}")
    return GateCheckSummary(
        repo=repo,
        branch=branch,
        ruleset_name=name,
        ruleset_id=ruleset_id,
        found=True,
        drifts=tuple(drifts),
        unknowns=tuple(unknowns),
    )


def check_gate_ruleset(
    *,
    repo_dir: Path,
    repo: str,
    branch: str,
    gate: GateProfile,
    out: Callable[[str], None] = print,
    languages: list[str] | Callable[[], list[str]] | None = None,
    code_quality_opt_out: str | None = None,
) -> GateCheckSummary:
    """Read-only check of the gate ruleset on one branch (default branch too)."""
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    return _check_gate_ruleset(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        branch=branch,
        gate=gate,
        out=out,
        languages=languages,
        code_quality_opt_out=code_quality_opt_out,
    )


def _minimal_dependabot_yml(languages: list[str] | None) -> str:
    ecosystems: dict[str, str] = {"github-actions": "/"}
    for lang in languages or []:
        eco = _LANG_ECOSYSTEM_MAP.get(lang)
        if eco and eco not in ecosystems:
            ecosystems[eco] = "/"
    entries = []
    for eco, directory in ecosystems.items():
        entries += [
            f'  - package-ecosystem: "{eco}"',
            f'    directory: "{directory}"',
            "    schedule:",
            '      interval: "weekly"',
        ]
    return "version: 2\nupdates:\n" + "\n".join(entries) + "\n"


_PR_REQUIRED_MARKERS = (
    "changes must be made through a pull request",
    "repository rule violations",
)


def _create_dependabot_yml_via_pr(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    content: str,
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> bool:
    """Fall back to a branch + PR when direct write to the default branch is
    blocked by branch protection. Returns True if a PR was opened."""
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )
    branch_name = "chore/add-dependabot-yml"

    branch_cp = _github_branch_create(repo, branch_name, token, base=default_branch)
    already_exists = "already exists" in (branch_cp.stderr or "").lower()
    if branch_cp.returncode not in (0, 201) and not already_exists:
        warn(
            f"Warning: could not create branch {branch_name}: "
            f"{branch_cp.stderr.strip()}"
        )
        return False

    if already_exists:
        # A leftover branch from a previous run (or an unrelated ref that happens
        # to share this name) could carry stale or foreign commits, and updating
        # an existing dependabot.yml on it would need a sha we don't have. Force
        # the ref back to the current default-branch tip so this run always
        # starts from a clean, known state instead of reusing whatever is there.
        base_sha = _github_branch_get_sha(repo, default_branch, token)
        if not base_sha:
            warn(
                f"Warning: could not resolve {default_branch} SHA to reset "
                f"stale branch {branch_name}."
            )
            return False
        reset_cp = _github_rest(
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{branch_name}",
            token,
            {"sha": base_sha, "force": True},
        )
        if reset_cp.returncode not in (0, 200):
            warn(
                f"Warning: could not reset stale branch {branch_name}: "
                f"{reset_cp.stderr.strip()}"
            )
            return False

    encoded = base64.b64encode(content.encode()).decode()
    file_cp = _github_rest(
        "PUT",
        f"/repos/{repo}/contents/{_DEPENDABOT_YML_PATH}",
        token,
        {
            "message": "chore: add dependabot version updates config",
            "content": encoded,
            "branch": branch_name,
        },
    )
    if file_cp.returncode not in (0, 201):
        warn(
            f"Warning: could not create {_DEPENDABOT_YML_PATH} on {branch_name}: "
            f"{file_cp.stderr.strip()}"
        )
        return False

    pr_body = (
        "## 🧾 Title\n"
        "Add Dependabot version updates config\n\n"
        "## 🧠 Description\n"
        "This branch is protected and requires a PR for changes to the default "
        "branch, so `repo-scaffold apply rules` opened this PR automatically "
        f"instead of committing directly to `{default_branch}`.\n\n"
        "## 🎯 Purpose\n"
        f"Adds `{_DEPENDABOT_YML_PATH}` so Dependabot checks for version updates "
        "on a schedule."
    )
    pr_cp = _github_pr_create(
        repo,
        "chore: add dependabot version updates config",
        pr_body,
        branch_name,
        default_branch,
        token,
    )
    if pr_cp.returncode not in (0, 201):
        warn(
            f"Warning: could not open PR for {_DEPENDABOT_YML_PATH}: {pr_cp.stderr.strip()}"
        )
        return False

    pr_url = ""
    try:
        pr_url = json.loads(pr_cp.stdout).get("html_url", "")
    except (json.JSONDecodeError, AttributeError):
        pass
    out(
        f"Branch protection requires a PR; opened one for {_DEPENDABOT_YML_PATH}"
        + (f": {pr_url}" if pr_url else ".")
    )
    return True


def _ensure_dependabot_version_updates(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    languages: list[str] | None,
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    check_cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="GET",
        endpoint=f"/repos/{repo}/contents/{_DEPENDABOT_YML_PATH}",
    )
    if check_cp.returncode == 0:
        out("Dependabot version updates already configured.")
        return
    content = _minimal_dependabot_yml(languages)
    encoded = base64.b64encode(content.encode()).decode()
    create_cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="PUT",
        endpoint=f"/repos/{repo}/contents/{_DEPENDABOT_YML_PATH}",
        stdin_text=json.dumps(
            {
                "message": "chore: add dependabot version updates config",
                "content": encoded,
            }
        ),
    )
    if create_cp.returncode == 0:
        out(f"Created {_DEPENDABOT_YML_PATH}.")
        return
    feature_err = (
        create_cp.stderr.strip() or create_cp.stdout.strip() or "unknown error"
    )
    if any(marker in feature_err.lower() for marker in _PR_REQUIRED_MARKERS):
        if _create_dependabot_yml_via_pr(
            repo_dir=repo_dir,
            env=env,
            repo=repo,
            default_branch=default_branch,
            content=content,
            out=out,
            warn=warn,
        ):
            return
    warn(f"Warning: could not create {_DEPENDABOT_YML_PATH}: {feature_err}")


_TEMPLATES_SYNC_BRANCH = "chore/sync-templates"
_CONFIGS_SYNC_BRANCH = "chore/sync-configs"


def _normalize_template_content(content: str) -> str:
    return content.rstrip("\n") + "\n"


def _fetch_remote_default_branch(
    *, repo_dir: Path, env: dict[str, str], repo: str
) -> str:
    repo_info = _get_repo_info(repo_dir=repo_dir, env=env, repo=repo)
    return str(repo_info.get("default_branch") or "main")


def _fetch_remote_template_content(
    *, repo: str, rel_path: str, ref: str, token: str
) -> str | None:
    """Fetch a file's content from the given ref via the contents API.
    Returns None if the file doesn't exist on that ref (or the response
    can't be decoded), which is treated as drift (would be a CREATE)."""
    get_cp = _github_rest("GET", f"/repos/{repo}/contents/{rel_path}?ref={ref}", token)
    if get_cp.returncode not in (0, 200):
        return None
    try:
        payload = json.loads(get_cp.stdout)
        encoded = str(payload.get("content", "")).replace("\n", "")
        return base64.b64decode(encoded).decode("utf-8")
    except (json.JSONDecodeError, AttributeError, UnicodeDecodeError, ValueError):
        return None


def _check_templates(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    out: Callable[[str], None],
) -> TemplatesCheckSummary:
    """Compare repo-scaffold's current canonical templates against the
    target repository's remote default branch -- not the local working
    tree, which may be stale, on another branch, or carry local edits."""
    owner, _, name = repo.partition("/")
    files = build_template_files(repo_dir, owner=owner or None, name=name or None)
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )

    statuses: dict[str, str] = {}
    for file in files:
        rel_path = file.path.relative_to(repo_dir).as_posix()
        desired = _normalize_template_content(file.content)
        remote = _fetch_remote_template_content(
            repo=repo, rel_path=rel_path, ref=default_branch, token=token
        )
        statuses[rel_path] = "PASS" if remote == desired else "DRIFT"

    for rel_path in sorted(statuses):
        out(f"{statuses[rel_path]:5} template: {rel_path}")

    drifted = tuple(
        rel_path for rel_path in sorted(statuses) if statuses[rel_path] == "DRIFT"
    )
    return TemplatesCheckSummary(repo=repo, drifted_files=drifted)


def _open_managed_files_sync_pr(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    branch_name: str,
    sync_label: str,
    commit_message: str,
    pr_title: str,
    pr_description: str,
    changes_included: str,
    files: list[tuple[str, str]],
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> str | None:
    """Open a branch + PR updating the given (relative_path, content) managed
    files -- shared by both the templates and configs categories, which only
    differ in branch name, messaging, and which files they manage. Never
    commits directly to the default branch -- mirrors how Dependabot itself
    always opens a PR rather than pushing to main. Returns the PR URL on
    success, None on failure."""
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )

    branch_cp = _github_branch_create(repo, branch_name, token, base=default_branch)
    already_exists = "already exists" in (branch_cp.stderr or "").lower()
    if branch_cp.returncode not in (0, 201) and not already_exists:
        warn(
            f"Warning: could not create branch {branch_name}: {branch_cp.stderr.strip()}"
        )
        return None

    if already_exists:
        # A leftover branch from a previous run could carry stale commits --
        # force it back to the current default-branch tip so this run always
        # starts from a clean, known state instead of reusing whatever is there.
        base_sha = _github_branch_get_sha(repo, default_branch, token)
        if not base_sha:
            warn(
                f"Warning: could not resolve {default_branch} SHA to reset "
                f"stale branch {branch_name}."
            )
            return None
        reset_cp = _github_rest(
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{branch_name}",
            token,
            {"sha": base_sha, "force": True},
        )
        if reset_cp.returncode not in (0, 200):
            warn(
                f"Warning: could not reset stale branch {branch_name}: {reset_cp.stderr.strip()}"
            )
            return None

    changed: list[str] = []
    for rel_path, content in files:
        sha = None
        get_cp = _github_rest(
            "GET", f"/repos/{repo}/contents/{rel_path}?ref={branch_name}", token
        )
        if get_cp.returncode in (0, 200):
            try:
                sha = json.loads(get_cp.stdout).get("sha")
            except (json.JSONDecodeError, AttributeError):
                sha = None

        payload: dict[str, object] = {
            "message": commit_message,
            "content": base64.b64encode(content.encode()).decode(),
            "branch": branch_name,
        }
        if sha:
            payload["sha"] = sha

        file_cp = _github_rest(
            "PUT", f"/repos/{repo}/contents/{rel_path}", token, payload
        )
        if file_cp.returncode not in (0, 201):
            warn(
                f"Warning: could not write {rel_path} on {branch_name}: {file_cp.stderr.strip()}"
            )
            return None
        changed.append(rel_path)

    file_list = "\n".join(f"- `{path}`" for path in changed)
    pr_body = (
        f"## \U0001f9fe Title\n{pr_title}\n\n"
        f"## \U0001f9e0 Description\n{pr_description}\n\n"
        f"## \U0001f9e9 Changes Included\n{changes_included}\n\n"
        "## \U0001f3af Purpose\n"
        f"Keep downstream {sync_label} current with repo-scaffold's own canonical "
        "versions, the same way Dependabot keeps dependencies current -- never "
        "committed directly to the default branch.\n\n"
        f"## \U0001f517 Files Changed\n{file_list}"
    )
    pr_cp = _github_pr_create(
        repo,
        commit_message,
        pr_body,
        branch_name,
        default_branch,
        token,
    )
    if pr_cp.returncode not in (0, 201):
        warn(
            f"Warning: could not open PR for {sync_label} sync: {pr_cp.stderr.strip()}"
        )
        return None

    pr_url = ""
    try:
        pr_url = json.loads(pr_cp.stdout).get("html_url", "")
    except (json.JSONDecodeError, AttributeError):
        pass
    out(f"Opened PR to sync {sync_label}" + (f": {pr_url}" if pr_url else "."))
    return pr_url or ""


def _open_templates_sync_pr(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    files: list[tuple[str, str]],
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> str | None:
    return _open_managed_files_sync_pr(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        branch_name=_TEMPLATES_SYNC_BRANCH,
        sync_label="templates",
        commit_message="chore: sync issue/PR templates from repo-scaffold",
        pr_title="Sync issue/PR templates from repo-scaffold",
        pr_description=(
            "This PR was opened automatically by `repo-scaffold sync templates` "
            "because one or more of this repo's issue/PR templates have drifted "
            "from the current canonical versions repo-scaffold generates."
        ),
        changes_included="- [x] Added/updated documentation",
        files=files,
        out=out,
        warn=warn,
    )


def _open_configs_sync_pr(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    files: list[tuple[str, str]],
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> str | None:
    return _open_managed_files_sync_pr(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        branch_name=_CONFIGS_SYNC_BRANCH,
        sync_label="configs",
        commit_message="chore: sync managed config files from repo-scaffold",
        pr_title="Sync managed config files from repo-scaffold",
        pr_description=(
            "This PR was opened automatically by `repo-scaffold sync configs` "
            "because one or more of this repo's managed config files have "
            "drifted from the current canonical versions repo-scaffold "
            "generates."
        ),
        changes_included="- [x] Updated environment configuration",
        files=files,
        out=out,
        warn=warn,
    )


def _sync_templates(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> TemplatesSyncResult:
    default_branch = _fetch_remote_default_branch(repo_dir=repo_dir, env=env, repo=repo)
    summary = _check_templates(
        repo_dir=repo_dir, env=env, repo=repo, default_branch=default_branch, out=out
    )
    if not summary.drifted_files:
        return TemplatesSyncResult(summary=summary, pr_url=None)

    owner, _, name = repo.partition("/")
    files = build_template_files(repo_dir, owner=owner or None, name=name or None)
    by_path = {f.path.relative_to(repo_dir).as_posix(): f for f in files}
    pairs = [
        (rel_path, by_path[rel_path].content)
        for rel_path in summary.drifted_files
        if rel_path in by_path
    ]

    pr_url = _open_templates_sync_pr(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        files=pairs,
        out=out,
        warn=warn,
    )
    return TemplatesSyncResult(summary=summary, pr_url=pr_url)


def check_repository_templates(
    *,
    repo_dir: Path,
    repo: str,
    out: Callable[[str], None] = print,
) -> TemplatesCheckSummary:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    resolved = repo_dir.resolve()
    default_branch = _fetch_remote_default_branch(repo_dir=resolved, env=env, repo=repo)
    return _check_templates(
        repo_dir=resolved, env=env, repo=repo, default_branch=default_branch, out=out
    )


def sync_repository_templates(
    *,
    repo_dir: Path,
    repo: str,
    out: Callable[[str], None] = print,
    warn: Callable[[str], None] | None = None,
) -> TemplatesSyncResult:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    emit_warn = warn if warn is not None else out
    return _sync_templates(
        repo_dir=repo_dir.resolve(), env=env, repo=repo, out=out, warn=emit_warn
    )


def _fetch_remote_file_content(
    *, repo: str, rel_path: str, ref: str, token: str
) -> str | None:
    """Fetch a file's content from the given ref via the contents API.
    Returns None only when the file is confirmed absent (404) at that ref --
    that's real drift (would be a CREATE). Any other failure (403, 5xx,
    network error, malformed response) raises instead of being treated as
    "missing", since silently reporting drift on an unreadable source would
    let sync attempt a mutation based on a state we never actually saw."""
    encoded_path = quote(rel_path, safe="/")
    encoded_ref = quote(ref, safe="/")
    cp = _github_rest(
        "GET", f"/repos/{repo}/contents/{encoded_path}?ref={encoded_ref}", token
    )
    if cp.returncode == 404:
        return None
    if cp.returncode not in (0, 200):
        raise RuntimeError(
            f"Could not fetch {rel_path}@{ref} for {repo}: "
            f"{(cp.stderr or '').strip() or f'HTTP {cp.returncode}'}"
        )
    try:
        payload = json.loads(cp.stdout)
        encoded = str(payload.get("content", "")).replace("\n", "")
        return base64.b64decode(encoded).decode("utf-8")
    except (
        json.JSONDecodeError,
        AttributeError,
        UnicodeDecodeError,
        ValueError,
    ) as exc:
        raise RuntimeError(
            f"Could not decode {rel_path}@{ref} for {repo}: {exc}"
        ) from exc


def _check_configs(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
    languages: tuple[str, ...],
    out: Callable[[str], None],
) -> ConfigsCheckSummary:
    """Compare repo-scaffold's current managed config files against the
    target repository's remote default branch -- not the local working
    tree, which may be stale, on another branch, or carry local edits."""
    owner, _, name = repo.partition("/")
    files = build_config_files(
        repo_dir, languages=languages, owner=owner or None, name=name or None
    )
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )

    statuses: dict[str, str] = {}
    for file in files:
        rel_path = file.path.relative_to(repo_dir).as_posix()
        remote = _fetch_remote_file_content(
            repo=repo, rel_path=rel_path, ref=default_branch, token=token
        )
        statuses[rel_path] = "PASS" if remote == file.content else "DRIFT"

    for rel_path in sorted(statuses):
        out(f"{statuses[rel_path]:5} config: {rel_path}")

    drifted = tuple(
        rel_path for rel_path in sorted(statuses) if statuses[rel_path] == "DRIFT"
    )
    return ConfigsCheckSummary(repo=repo, drifted_files=drifted)


def _sync_configs(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    languages: tuple[str, ...],
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> ConfigsSyncResult:
    default_branch = _fetch_remote_default_branch(repo_dir=repo_dir, env=env, repo=repo)
    summary = _check_configs(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        languages=languages,
        out=out,
    )
    if not summary.drifted_files:
        return ConfigsSyncResult(summary=summary, pr_url=None)

    owner, _, name = repo.partition("/")
    files = build_config_files(
        repo_dir, languages=languages, owner=owner or None, name=name or None
    )
    by_path = {f.path.relative_to(repo_dir).as_posix(): f for f in files}
    pairs = [
        (rel_path, by_path[rel_path].content)
        for rel_path in summary.drifted_files
        if rel_path in by_path
    ]

    pr_url = _open_configs_sync_pr(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        files=pairs,
        out=out,
        warn=warn,
    )
    return ConfigsSyncResult(summary=summary, pr_url=pr_url)


def check_repository_configs(
    *,
    repo_dir: Path,
    repo: str,
    languages: tuple[str, ...],
    out: Callable[[str], None] = print,
) -> ConfigsCheckSummary:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    resolved = repo_dir.resolve()
    default_branch = _fetch_remote_default_branch(repo_dir=resolved, env=env, repo=repo)
    return _check_configs(
        repo_dir=resolved,
        env=env,
        repo=repo,
        default_branch=default_branch,
        languages=languages,
        out=out,
    )


def sync_repository_configs(
    *,
    repo_dir: Path,
    repo: str,
    languages: tuple[str, ...],
    out: Callable[[str], None] = print,
    warn: Callable[[str], None] | None = None,
) -> ConfigsSyncResult:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    emit_warn = warn if warn is not None else out
    return _sync_configs(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        languages=languages,
        out=out,
        warn=emit_warn,
    )


def _enable_security_and_analysis_feature(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    feature_name: str,
    feature_key: str,
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="PATCH",
        endpoint=f"/repos/{repo}",
        stdin_text=_security_and_analysis_payload(feature_key),
    )
    if cp.returncode == 0:
        out(f"Enabled {feature_name.lower()}.")
        return
    feature_err = cp.stderr.strip() or cp.stdout.strip() or "unknown error"
    warn(f"Warning: could not enable {feature_name.lower()}: {feature_err}")


def _enable_optional_endpoint_feature(
    *,
    repo_dir: Path,
    env: dict[str, str],
    endpoint: str,
    feature_name: str,
    out: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    cp = _api(repo_dir=repo_dir, env=env, method="PUT", endpoint=endpoint)
    if cp.returncode == 0:
        out(f"Enabled {feature_name.lower()}.")
        return
    feature_err = cp.stderr.strip() or cp.stdout.strip() or "unknown error"
    warn(f"Warning: could not enable {feature_name.lower()}: {feature_err}")


_CODE_SCANNING_DEFAULT_SETUP = "code scanning default setup"
_CODEQL_ANALYZE_ACTION = "github/codeql-action/analyze"
_WORKFLOWS_DIR = ".github/workflows"


@dataclass(frozen=True)
class CodeScanningDefaultSetupPlan:
    """What applying CodeQL default setup would do (#406).

    ``payload`` is the PATCH body, or ``None`` when the step is skipped (see
    ``skip_reason``). ``warnings`` explains a read that failed; a failed read
    always means a skip, never a PATCH (fail closed, Rook on #407).
    """

    payload: dict[str, object] | None
    skip_reason: str | None = None
    warnings: tuple[str, ...] = ()


# CodeQL's `actions` language scans the workflows themselves (workflow
# injection, unsafe pull_request_target use). Added whenever the repo has a
# workflow file (Rook, 2026-12-18, #406).
_CODEQL_ACTIONS_LANGUAGE = "actions"


def _detected_codeql_languages(
    languages: list[str] | None, *, has_workflows: bool = False
) -> list[str]:
    detected = {
        _LANG_CODEQL_MAP[lang] for lang in (languages or []) if lang in _LANG_CODEQL_MAP
    }
    if has_workflows:
        detected.add(_CODEQL_ACTIONS_LANGUAGE)
    return sorted(detected)


def _standard_default_setup_payload(
    codeql_languages: list[str],
) -> dict[str, object]:
    payload: dict[str, object] = {"state": "configured"}
    if codeql_languages:
        payload["languages"] = codeql_languages
        payload["query_suite"] = "extended"
    return payload


def _workflow_uses_codeql_analyze(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        code = stripped.split(" #", 1)[0]
        if _CODEQL_ANALYZE_ACTION in code and "uses:" in code:
            return True
    return False


def _safe_read(
    *, repo_dir: Path, env: dict[str, str], endpoint: str
) -> subprocess.CompletedProcess[str]:
    """GET ``endpoint``; a network exception becomes a failed result."""
    try:
        return _api(repo_dir=repo_dir, env=env, method="GET", endpoint=endpoint)
    except (OSError, ValueError) as exc:
        return subprocess.CompletedProcess(
            args=["api"], returncode=1, stdout="", stderr=f"network error: {exc}"
        )


@dataclass(frozen=True)
class _WorkflowScan:
    """Result of reading ``.github/workflows`` on the default branch.

    ``error`` is set when any part of the scan could not be read; the scan
    then proves nothing and the caller must not change default setup.
    """

    codeql_workflows: list[str]
    has_workflows: bool
    error: str | None = None


def _find_codeql_workflows(
    *, repo_dir: Path, env: dict[str, str], repo: str
) -> _WorkflowScan:
    """Scan the default branch's workflows through the contents API.

    A missing ``.github/workflows`` directory (404) means no workflows. Any
    other failure (listing or a single file unreadable, bad JSON, network
    error) sets ``error``: an unread file could be a CodeQL workflow.
    """
    cp = _safe_read(
        repo_dir=repo_dir, env=env, endpoint=f"/repos/{repo}/contents/{_WORKFLOWS_DIR}"
    )
    if cp.returncode == 404:
        return _WorkflowScan([], has_workflows=False)
    if cp.returncode != 0:
        return _WorkflowScan(
            [],
            has_workflows=True,
            error=_read_failure_reason(cp, fallback="workflow listing failed"),
        )
    try:
        entries = json.loads(cp.stdout)
    except json.JSONDecodeError:
        entries = None
    if not isinstance(entries, list):
        return _WorkflowScan(
            [], has_workflows=True, error="unexpected workflow listing response"
        )

    found: list[str] = []
    has_workflows = False
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "file":
            continue
        name = str(entry.get("name") or "")
        if not name.endswith((".yml", ".yaml")):
            continue
        has_workflows = True
        path = str(entry.get("path") or f"{_WORKFLOWS_DIR}/{name}")
        file_cp = _safe_read(
            repo_dir=repo_dir, env=env, endpoint=f"/repos/{repo}/contents/{quote(path)}"
        )
        if file_cp.returncode != 0:
            return _WorkflowScan(
                found,
                has_workflows=True,
                error=f"{path}: "
                + _read_failure_reason(file_cp, fallback="workflow read failed"),
            )
        try:
            meta = json.loads(file_cp.stdout)
            raw = meta.get("content", "") if isinstance(meta, dict) else ""
            text = base64.b64decode(str(raw)).decode("utf-8", errors="replace")
        except (json.JSONDecodeError, ValueError):
            return _WorkflowScan(
                found,
                has_workflows=True,
                error=f"{path}: unexpected workflow content response",
            )
        if _workflow_uses_codeql_analyze(text):
            found.append(path)
    return _WorkflowScan(found, has_workflows=has_workflows)


def _unreadable_plan(what: str, reason: str, skip: str) -> CodeScanningDefaultSetupPlan:
    return CodeScanningDefaultSetupPlan(
        payload=None,
        skip_reason=skip,
        warnings=(
            f"{_CODE_SCANNING_DEFAULT_SETUP}: could not read {what} ({reason}); "
            "not changing it",
        ),
    )


def _plan_code_scanning_default_setup(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    languages: list[str] | None = None,
) -> CodeScanningDefaultSetupPlan:
    """Decide the default-setup PATCH without shrinking what is there (#406).

    Fails closed (Rook on #407): if the workflows or the current setup can't
    be read, nothing is changed (WARN + SKIP), because the unread part could
    hide a CodeQL workflow, a language or a query suite we would overwrite.

    - A repo with its own CodeQL workflow (advanced setup) is skipped.
    - ``actions`` joins the detected languages when the repo has a
      ``.github/workflows/*.yml``/``*.yaml``.
    - An already-configured setup keeps every language it has and its
      query suite; detected languages are added. Nothing new means skip.
    - Not configured: the standard payload.
    """
    scan = _find_codeql_workflows(repo_dir=repo_dir, env=env, repo=repo)
    if scan.error is not None:
        return _unreadable_plan(
            "CodeQL workflows", scan.error, "CodeQL workflows unreadable"
        )
    if scan.codeql_workflows:
        return CodeScanningDefaultSetupPlan(
            payload=None,
            skip_reason=(
                f"advanced setup workflow present "
                f"({', '.join(scan.codeql_workflows)} uses "
                f"{_CODEQL_ANALYZE_ACTION}); default setup would conflict"
            ),
        )
    detected = _detected_codeql_languages(languages, has_workflows=scan.has_workflows)

    unreadable = "current setup unreadable"
    cp = _safe_read(
        repo_dir=repo_dir,
        env=env,
        endpoint=f"/repos/{repo}/code-scanning/default-setup",
    )
    if cp.returncode != 0:
        reason = _read_failure_reason(cp, fallback="default setup read failed")
        return _unreadable_plan("current setup", reason, unreadable)
    try:
        current = json.loads(cp.stdout)
    except json.JSONDecodeError:
        current = None
    if not isinstance(current, dict) or not isinstance(current.get("state"), str):
        return _unreadable_plan("current setup", "unexpected response", unreadable)

    if current.get("state") != "configured":
        return CodeScanningDefaultSetupPlan(
            payload=_standard_default_setup_payload(detected)
        )

    raw_existing = current.get("languages")
    # A configured setup always lists its languages; without a readable list
    # we can't tell what a PATCH would drop.
    if not (
        isinstance(raw_existing, list)
        and all(isinstance(lang, str) for lang in raw_existing)
    ):
        return _unreadable_plan(
            "current setup", "unexpected languages value", unreadable
        )
    existing = sorted(set(raw_existing))
    suite = current.get("query_suite")
    suite_text = str(suite) if suite else "unset"
    missing = [lang for lang in detected if lang not in existing]
    if not missing:
        return CodeScanningDefaultSetupPlan(
            payload=None,
            skip_reason=(
                f"already configured (languages {', '.join(existing) or 'none'}, "
                f"suite {suite_text})"
            ),
        )
    payload: dict[str, object] = {
        "state": "configured",
        "languages": sorted(set(existing) | set(detected)),
    }
    if suite:
        payload["query_suite"] = suite
    return CodeScanningDefaultSetupPlan(payload=payload)


def _code_scanning_default_setup_lines(
    plan: CodeScanningDefaultSetupPlan, *, repo: str
) -> list[str]:
    """Human-readable lines for a plan (used by the dry run)."""
    lines = [f"WARN  {w}" for w in plan.warnings]
    if plan.payload is None:
        lines.append(f"SKIP  {_CODE_SCANNING_DEFAULT_SETUP}: {plan.skip_reason}")
        return lines
    lines.append(
        f"enable {_CODE_SCANNING_DEFAULT_SETUP}: PATCH "
        f"/repos/{repo}/code-scanning/default-setup "
        f"{json.dumps(plan.payload, sort_keys=True)}"
    )
    return lines


def _enable_code_scanning_default_setup(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    out: Callable[[str], None],
    warn: Callable[[str], None],
    languages: list[str] | None = None,
) -> None:
    plan = _plan_code_scanning_default_setup(
        repo_dir=repo_dir, env=env, repo=repo, languages=languages
    )
    for warning in plan.warnings:
        warn(f"WARN  {warning}")
    if plan.payload is None:
        out(f"SKIP  {_CODE_SCANNING_DEFAULT_SETUP}: {plan.skip_reason}")
        return

    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="PATCH",
        endpoint=f"/repos/{repo}/code-scanning/default-setup",
        stdin_text=json.dumps(plan.payload),
    )
    if cp.returncode == 0:
        out("Enabled code scanning default setup.")
        return
    feature_err = cp.stderr.strip() or cp.stdout.strip() or "unknown error"
    warn(f"Warning: could not enable code scanning default setup: {feature_err}")


def _legacy_branch_protection_exists(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    default_branch: str,
) -> bool:
    cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="GET",
        endpoint=_branch_protection_endpoint(repo=repo, branch=default_branch),
    )
    if cp.returncode == 0:
        return True

    message = (cp.stderr or cp.stdout or "").strip().lower()
    # Only GitHub's specific 404 messages mean "no protection". A bare
    # "Not Found" can also be a token that cannot see the endpoint, so it
    # goes to could-not-verify instead of PASS (Rook, #386).
    not_found_markers = (
        "branch not protected",
        "branch not found",
    )
    if any(marker in message for marker in not_found_markers):
        return False

    raise CouldNotVerifyError(
        "branch protection read failed: "
        + _read_failure_reason(
            cp,
            fallback=f"Failed checking legacy branch protection on {default_branch}.",
        )
    )


def _optional_endpoint_feature_enabled(
    *,
    repo_dir: Path,
    env: dict[str, str],
    endpoint: str,
    body_field: str | None = None,
) -> tuple[bool, str]:
    """Read an on/off security feature endpoint.

    With ``body_field`` unset, the status code is the answer (200/204 = on,
    404 = off). Some endpoints (automated-security-fixes,
    private-vulnerability-reporting) answer 200 either way and put the state in
    the body, e.g. ``{"enabled": false}``; pass ``body_field="enabled"`` for those
    so a 200 is never read as "on" by itself (#387).
    """
    cp = _api(repo_dir=repo_dir, env=env, method="GET", endpoint=endpoint)
    if cp.returncode == 0:
        if body_field is None:
            return True, "enabled"
        return _enabled_from_body(cp.stdout, endpoint=endpoint, field=body_field)
    message = cp.stderr.strip() or cp.stdout.strip() or "unknown error"
    if cp.returncode == 404:
        # These endpoints answer 404 when the feature is off (or the file is
        # absent), so a 404 is a real "not enabled" answer, not a failed read.
        return False, message
    # 403, 5xx, network errors: we do not know whether the feature is on (#382).
    raise CouldNotVerifyError(
        _read_failure_reason(cp, fallback=f"Failed reading {endpoint}.")
    )


def _enabled_from_body(text: str, *, endpoint: str, field: str) -> tuple[bool, str]:
    """Read a boolean ``field`` from a 200 body; anything else is unverifiable."""
    try:
        payload = json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        payload = None
    value = payload.get(field) if isinstance(payload, dict) else None
    if not isinstance(value, bool):
        raise CouldNotVerifyError(
            f"{endpoint} returned 200 without a boolean {field!r} field"
        )
    if value:
        return True, "enabled"
    return False, f"{field}: false"


def _security_feature_status(
    repo_info: dict[str, object], feature_key: str
) -> str | None:
    raw = repo_info.get("security_and_analysis")
    if not isinstance(raw, dict):
        return None
    feature = raw.get(feature_key)
    if not isinstance(feature, dict):
        return None
    status = feature.get("status")
    if isinstance(status, str):
        return status.strip().lower()
    return None


def _code_quality_drift(
    managed_rulesets: list[dict[str, object]], *, require: bool
) -> list[str]:
    """code_quality drift on every managed ruleset, not just the first.

    A missing rule is drift when ``require`` (no opt-out). A present rule is
    always checked, so a wrong one is drift even when opted out (#403). A
    ruleset without a rule list is left to the main comparison.
    """
    drifts: list[str] = []
    expected_tools = [{"tool": "CodeQL", "severity": "notes"}]
    many = len(managed_rulesets) > 1
    for ruleset in managed_rulesets:
        rules = ruleset.get("rules")
        if not isinstance(rules, list):
            continue
        ident = ruleset.get("id")
        if not isinstance(ident, int):
            ident = ruleset.get("name")
        prefix = f"ruleset {ident!r}: " if many else ""
        found = [
            rule
            for rule in rules
            if isinstance(rule, dict) and rule.get("type") == "code_quality"
        ]
        if not found:
            if require:
                drifts.append(f"{prefix}missing rule: code_quality")
            continue
        parameters = found[-1].get("parameters")
        if not isinstance(parameters, dict):
            drifts.append(f"{prefix}code_quality rule parameters missing or invalid")
            continue
        tools = parameters.get("code_quality_tools")
        if tools != expected_tools:
            drifts.append(
                f"{prefix}code_quality.code_quality_tools expected "
                f"{expected_tools!r} got {tools!r}"
            )
    return drifts


def _compare_ruleset_against_baseline(
    rulesets: list[dict[str, object]],
    *,
    default_branch: str,
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    require_code_quality: bool = True,
) -> list[str]:
    drifts: list[str] = []
    managed_rulesets = [
        item for item in rulesets if _is_managed_ruleset_name(item.get("name"))
    ]
    if not managed_rulesets:
        return ["managed default-branch ruleset missing"]

    if len(managed_rulesets) > 1:
        drifts.append("multiple managed default-branch rulesets found")
    drifts.extend(_code_quality_drift(managed_rulesets, require=require_code_quality))

    ruleset = managed_rulesets[0]
    if gate is not None:
        drifts.extend(_bypass_actors_drift(ruleset))
    if ruleset.get("target") != "branch":
        drifts.append(f"target expected 'branch' got {ruleset.get('target')!r}")
    if ruleset.get("enforcement") != "active":
        drifts.append(
            f"enforcement expected 'active' got {ruleset.get('enforcement')!r}"
        )

    conditions = ruleset.get("conditions")
    if not isinstance(conditions, dict):
        drifts.append("conditions missing or invalid")
        return drifts

    ref_name = conditions.get("ref_name")
    if not isinstance(ref_name, dict):
        drifts.append("conditions.ref_name missing or invalid")
        return drifts

    include = ref_name.get("include")
    exclude = ref_name.get("exclude")
    accepted_include_values = (
        ["~DEFAULT_BRANCH"],
        [default_branch],
        [f"refs/heads/{default_branch}"],
    )
    if include not in accepted_include_values:
        drifts.append(
            "conditions.ref_name.include expected one of "
            f"{accepted_include_values!r} got {include!r}"
        )
    if exclude != []:
        drifts.append(f"conditions.ref_name.exclude expected [] got {exclude!r}")

    raw_rules = ruleset.get("rules")
    if not isinstance(raw_rules, list):
        drifts.append("rules missing or invalid")
        return drifts

    rule_map: dict[str, dict[str, object]] = {}
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        rule_type = item.get("type")
        if isinstance(rule_type, str):
            rule_map[rule_type] = item

    for required_rule in (
        "creation",
        "deletion",
        "non_fast_forward",
        "required_linear_history",
        "pull_request",
        *(("code_scanning",) if gate is None or gate.code_scanning else ()),
        "copilot_code_review",
    ):
        # code_quality is checked on every managed ruleset by
        # _code_quality_drift above (#403).
        if required_rule not in rule_map:
            drifts.append(f"missing rule: {required_rule}")

    pull_request_rule = rule_map.get("pull_request")
    if not isinstance(pull_request_rule, dict):
        return drifts

    parameters = pull_request_rule.get("parameters")
    if not isinstance(parameters, dict):
        drifts.append("pull_request rule parameters missing or invalid")
        return drifts

    expected_params = _pull_request_rule_parameters(gate)
    expected_params.pop("allowed_merge_methods")
    for key, expected in expected_params.items():
        actual = parameters.get(key)
        if actual != expected:
            drifts.append(f"pull_request.{key} expected {expected!r} got {actual!r}")

    actual_methods = parameters.get("allowed_merge_methods")
    if not isinstance(actual_methods, list) or sorted(actual_methods) != ["squash"]:
        drifts.append(
            f"pull_request.allowed_merge_methods expected ['squash'] got {actual_methods!r}"
        )

    code_scanning_rule = rule_map.get("code_scanning")
    if isinstance(code_scanning_rule, dict):
        code_scanning_parameters = code_scanning_rule.get("parameters")
        if not isinstance(code_scanning_parameters, dict):
            drifts.append("code_scanning rule parameters missing or invalid")
        else:
            tools = code_scanning_parameters.get("code_scanning_tools")
            expected_tools = [
                {
                    "tool": "CodeQL",
                    "alerts_threshold": "errors_and_warnings",
                    "security_alerts_threshold": "high_or_higher",
                }
            ]
            if tools != expected_tools:
                drifts.append(
                    "code_scanning.code_scanning_tools expected "
                    f"{expected_tools!r} got {tools!r}"
                )

    copilot_code_review_rule = rule_map.get("copilot_code_review")
    if isinstance(copilot_code_review_rule, dict):
        copilot_parameters = copilot_code_review_rule.get("parameters")
        if not isinstance(copilot_parameters, dict):
            drifts.append("copilot_code_review rule parameters missing or invalid")
        else:
            expected_copilot_params = {
                "review_draft_pull_requests": True,
                "review_on_push": True,
            }
            for key, expected in expected_copilot_params.items():
                actual = copilot_parameters.get(key)
                if actual != expected:
                    drifts.append(
                        f"copilot_code_review.{key} expected {expected!r} got {actual!r}"
                    )

    expected_contexts = _default_required_contexts(languages, gate)

    status_checks_rule = rule_map.get("required_status_checks")
    if not isinstance(status_checks_rule, dict):
        drifts.append("missing rule: required_status_checks")
    else:
        status_parameters = status_checks_rule.get("parameters")
        actual_contexts = (
            [
                item.get("context")
                for item in status_parameters.get("required_status_checks", [])
                if isinstance(item, dict)
            ]
            if isinstance(status_parameters, dict)
            else []
        )
        if gate:
            for ctx in gate.extra_contexts:
                if ctx not in expected_contexts:
                    expected_contexts.append(ctx)
        missing = [c for c in expected_contexts if c not in actual_contexts]
        if missing:
            drifts.append("required_status_checks missing contexts: " f"{missing!r}")
        if gate:
            actual_entries = (
                [
                    item
                    for item in status_parameters.get("required_status_checks", [])
                    if isinstance(item, dict)
                ]
                if isinstance(status_parameters, dict)
                else []
            )
            expected_pins: list[tuple[str, int]] = list(gate.app_checks)
            for ctx in expected_contexts:
                language_pin = _gate_pin_for(ctx, gate)
                if language_pin is not None and ctx not in dict(expected_pins):
                    expected_pins.append((ctx, language_pin))
            for ctx, integration_id in expected_pins:
                pins = [
                    item.get("integration_id")
                    for item in actual_entries
                    if item.get("context") == ctx
                ]
                if not pins:
                    drifts.append(
                        f"required_status_checks missing {ctx!r} "
                        f"pinned to integration_id {integration_id}"
                    )
                elif any(pin != integration_id for pin in pins):
                    drifts.append(
                        f"required_status_checks {ctx!r} expected integration_id "
                        f"{integration_id} got {pins[0] if len(pins) == 1 else pins!r}"
                    )

    return drifts


def _ensure_tools() -> None:
    if shutil.which("git") is None:
        raise RuntimeError("git is required.")


def _ensure_gh_auth(repo_dir: Path, env: dict[str, str]) -> None:
    token = _token_from_repo(repo_dir) or env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
    if token and not is_placeholder_token(token):
        return
    raise RuntimeError(
        "Authenticate first: set GH_TOKEN/GITHUB_TOKEN or github_token in .env."
    )


def _resolve_repo(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str | None,
    owner: str | None,
    name: str | None,
) -> str:
    if repo:
        candidate = repo.strip()
        if "/" not in candidate:
            raise RuntimeError("--repo must be in owner/repo format.")
        repo_owner, repo_name = candidate.split("/", 1)
        if not repo_owner.strip() or not repo_name.strip():
            raise RuntimeError(
                "--repo must be in owner/repo format with non-empty owner and repo. "
                "If you used shell vars, ensure they are set; or omit --repo to resolve from .env."
            )
        return candidate

    full_repo = env.get("GH_REPO") or env.get("GITHUB_REPOSITORY")
    owner_value = owner or env.get("GITHUB_ORG")
    name_value = name or env.get("GITHUB_REPO")

    if full_repo:
        parts = [part.strip() for part in full_repo.split("/") if part.strip()]
        if len(parts) >= 2:
            full_owner = parts[-2]
            full_name = parts[-1]
            if not owner_value:
                owner_value = full_owner
            if not name_value:
                name_value = full_name

    if not owner_value or not name_value:
        if not name_value:
            name_value = repo_dir.name
    if not owner_value or not name_value:
        raise RuntimeError(
            "Could not resolve target repository. Pass --repo owner/repo or set GH_REPO (or GITHUB_ORG + GITHUB_REPO)."
        )
    return f"{owner_value}/{name_value}"


def _is_git_repo_root(*, repo_dir: Path, env: dict[str, str]) -> bool:
    cp = _run(["git", "rev-parse", "--show-toplevel"], cwd=repo_dir, env=env)
    if cp.returncode != 0:
        return False
    top_level_raw = (cp.stdout or "").strip()
    if not top_level_raw:
        return False
    return Path(top_level_raw).resolve() == repo_dir.resolve()


def _ensure_git_repo(
    *,
    repo_dir: Path,
    env: dict[str, str],
    dry_run: bool,
    out: Callable[[str], None],
    stage_files: bool = False,
) -> None:
    is_repo_root = _is_git_repo_root(repo_dir=repo_dir, env=env)
    if not is_repo_root:
        out(f"{'[dry-run] ' if dry_run else ''}init git repo: {repo_dir}")
        if not dry_run:
            cp = _run(["git", "init"], cwd=repo_dir, env=env)
            if cp.returncode != 0:
                raise RuntimeError(
                    cp.stderr.strip() or "Failed to initialize git repository."
                )
            is_repo_root = True

    has_commit = False
    if is_repo_root:
        has_commit = (
            _run(
                ["git", "rev-parse", "--verify", "HEAD"], cwd=repo_dir, env=env
            ).returncode
            == 0
        )
    if not has_commit:
        out(f"{'[dry-run] ' if dry_run else ''}create initial commit")
        if not dry_run:
            user_name = _run(["git", "config", "user.name"], cwd=repo_dir, env=env)
            user_email = _run(["git", "config", "user.email"], cwd=repo_dir, env=env)
            if user_name.returncode != 0 or user_email.returncode != 0:
                raise RuntimeError(
                    "Git user.name and user.email are required for the initial commit. "
                    "Set them with: git config --global user.name 'Your Name' and "
                    "git config --global user.email 'you@example.com'."
                )
            if stage_files:
                add_cp = _run(["git", "add", "-A"], cwd=repo_dir, env=env)
                if add_cp.returncode != 0:
                    raise RuntimeError(
                        add_cp.stderr.strip()
                        or "Failed staging files for initial commit."
                    )
            commit_args = ["git", "commit"]
            if not stage_files:
                commit_args.append("--allow-empty")
            commit_args += ["-m", "Initial scaffold"]
            commit_cp = _run(commit_args, cwd=repo_dir, env=env)
            if commit_cp.returncode != 0:
                raise RuntimeError(
                    commit_cp.stderr.strip() or "Failed creating initial commit."
                )

    out(f"{'[dry-run] ' if dry_run else ''}prepare remote main push")


def _repo_exists(*, repo_dir: Path, env: dict[str, str], repo: str) -> bool:
    token = (
        _token_from_repo(repo_dir)
        or env.get("GH_TOKEN")
        or env.get("GITHUB_TOKEN")
        or ""
    )
    cp = _github_rest("GET", f"/repos/{repo}", token)
    if cp.returncode == 200 or cp.returncode == 0:
        return True
    if cp.returncode == 404:
        return False
    stderr = (cp.stderr or "").lower()
    not_found_markers = ("not found", "404")
    if any(marker in stderr for marker in not_found_markers):
        return False
    raise RuntimeError(cp.stderr.strip() or f"Failed checking repository: {repo}")


def _ensure_origin_remote(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    dry_run: bool,
    out: Callable[[str], None],
) -> None:
    expected_https = f"https://github.com/{repo}.git"
    expected_ssh = f"git@github.com:{repo}.git"
    current = _run(["git", "remote", "get-url", "origin"], cwd=repo_dir, env=env)

    if current.returncode != 0:
        out(f"{'[dry-run] ' if dry_run else ''}add origin remote: {expected_https}")
        if not dry_run:
            cp = _run(
                ["git", "remote", "add", "origin", expected_https],
                cwd=repo_dir,
                env=env,
            )
            if cp.returncode != 0:
                raise RuntimeError(cp.stderr.strip() or "Failed adding origin remote.")
        return

    current_url = current.stdout.strip()
    if current_url in {expected_https, expected_ssh}:
        return

    out(f"{'[dry-run] ' if dry_run else ''}set origin remote: {expected_https}")
    if not dry_run:
        cp = _run(
            ["git", "remote", "set-url", "origin", expected_https],
            cwd=repo_dir,
            env=env,
        )
        if cp.returncode != 0:
            raise RuntimeError(cp.stderr.strip() or "Failed updating origin remote.")


def _resolve_push_token(*, repo_dir: Path, env: dict[str, str]) -> str | None:
    token = _token_from_repo(repo_dir) or env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
    return token or None


def _push_main(*, repo_dir: Path, env: dict[str, str]) -> tuple[bool, str | None]:
    push_env = dict(env)
    push_env["GIT_TERMINAL_PROMPT"] = "0"
    token = _resolve_push_token(repo_dir=repo_dir, env=env)

    if token:
        # Use an in-memory auth header so git push can run non-interactively.
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode(
            "ascii"
        )
        cp = _run(
            [
                "git",
                "-c",
                "credential.helper=",
                "-c",
                f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}",
                "push",
                "-u",
                "origin",
                "HEAD:main",
            ],
            cwd=repo_dir,
            env=push_env,
        )
    else:
        cp = _run(
            ["git", "push", "-u", "origin", "HEAD:main"], cwd=repo_dir, env=push_env
        )

    if cp.returncode == 0:
        return True, None

    stderr = (cp.stderr or "").strip()
    if not token and (
        "could not read username" in stderr.lower()
        or "authentication failed" in stderr.lower()
    ):
        return (
            False,
            (
                f"{stderr}\n"
                "Non-interactive auth failed. Set GH_TOKEN/GITHUB_TOKEN (or legacy github_token) in .env, "
                "or run `gh auth setup-git`."
            ),
        )
    return False, stderr or "Failed pushing main branch."


def _format_push_failure(raw: str) -> str:
    message = raw.strip() or "Failed pushing main branch."
    lowered = message.lower()
    if "workflow" in lowered and "scope" in lowered:
        return (
            f"{message}\n"
            "Token is missing workflow write permission. "
            "For classic PATs add `workflow`; for fine-grained PATs grant Workflows: Read and write. "
            "Then retry `repo-scaffold create`."
        )
    return message


def apply_repository_settings(
    *,
    repo_dir: Path,
    repo: str,
    dry_run: bool,
    out: Callable[[str], None] = print,
    warn: Callable[[str], None] | None = None,
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    code_quality_opt_out: str | None = None,
) -> None:
    _ensure_tools()
    env = _build_env(repo_dir)
    if not dry_run:
        _ensure_gh_auth(repo_dir, env)
    emit_warn = warn if warn is not None else out
    _apply_settings(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        dry_run=dry_run,
        out=out,
        warn=emit_warn,
        languages=languages,
        gate=gate,
        code_quality_opt_out=code_quality_opt_out,
    )


def check_repository_settings(
    *,
    repo_dir: Path,
    repo: str,
    out: Callable[[str], None] = print,
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    code_quality_opt_out: str | None = None,
) -> SettingsCheckSummary:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    return _check_settings(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        out=out,
        languages=languages,
        gate=gate,
        code_quality_opt_out=code_quality_opt_out,
    )


def sync_repository_ruleset(
    *,
    repo_dir: Path,
    repo: str,
    languages: list[str] | None = None,
    out: Callable[[str], None] = print,
    warn: Callable[[str], None] | None = None,
) -> None:
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)
    _sync_default_branch_ruleset(
        repo_dir=repo_dir.resolve(),
        env=env,
        repo=repo,
        languages=languages,
        out=out,
        warn=warn,
    )


def _create_or_push_repo(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    visibility: str,
    description: str | None,
    dry_run: bool,
    out: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    repo_dir = repo_dir.resolve()
    exists = _repo_exists(repo_dir=repo_dir, env=env, repo=repo)

    if exists:
        out(f"Repository already exists: {repo}")
        _ensure_origin_remote(
            repo_dir=repo_dir, env=env, repo=repo, dry_run=dry_run, out=out
        )
        out(f"{'[dry-run] ' if dry_run else ''}push main to origin")
        if not dry_run:
            pushed, push_error = _push_main(repo_dir=repo_dir, env=env)
            if not pushed:
                return False, False, _format_push_failure(push_error or "")
        return False, True, None

    out(f"{'[dry-run] ' if dry_run else ''}create repository: {repo} ({visibility})")
    if description:
        out(f"{'[dry-run] ' if dry_run else ''}  description: {description}")
    if not dry_run:
        token = (
            _token_from_repo(repo_dir)
            or env.get("GH_TOKEN")
            or env.get("GITHUB_TOKEN")
            or ""
        )
        owner, name = repo.split("/", 1)
        cp = _github_repo_create(
            owner, name, token, visibility=visibility, description=description
        )
        if cp.returncode not in (0, 201):
            return (
                False,
                False,
                cp.stderr.strip() or f"Failed creating repository: {repo}",
            )

        _ensure_origin_remote(
            repo_dir=repo_dir, env=env, repo=repo, dry_run=False, out=out
        )
        out("push main to origin")
        pushed, push_error = _push_main(repo_dir=repo_dir, env=env)
        if not pushed:
            return True, False, _format_push_failure(push_error or "")
    return True, True, None


def _apply_settings(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    dry_run: bool,
    out: Callable[[str], None],
    warn: Callable[[str], None],
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    code_quality_opt_out: str | None = None,
) -> None:
    out(f"{'[dry-run] ' if dry_run else ''}apply repository settings: {repo}")
    if dry_run:
        if code_quality_opt_out is not None:
            out(f"[dry-run] {_code_quality_skip_line(code_quality_opt_out)}")
        out("[dry-run] sync repository merge settings")
        out(f"[dry-run] create {_DEPENDABOT_YML_PATH} if not present")
        if gate is None:
            out(
                "[dry-run] sync managed default-branch ruleset "
                "(pull request required, 0 approvals, squash-only, no force-push, "
                "no delete, CodeQL merge protection, Copilot review on new pushes)"
            )
        else:
            pins = ", ".join(f"{c} pinned to app {i}" for c, i in gate.app_checks)
            if not gate.default_checks:
                pins += f"{', ' if pins else ''}required checks from {CONFIG_FILENAME}"
            elif gate.language_checks_integration_id is not None:
                pins += (
                    f"{', ' if pins else ''}language CI checks pinned to app "
                    f"{gate.language_checks_integration_id}"
                )
            out(
                f"[dry-run] sync managed default-branch ruleset with gate profile "
                f"{gate.name!r} ({gate.required_approving_review_count} approvals, "
                f"dismiss stale reviews {gate.dismiss_stale_reviews_on_push}, "
                f"last push approval {gate.require_last_push_approval}, "
                f"unattributed-change approval "
                f"{gate.require_extra_approval_for_unattributed_changes}"
                f"{', ' + pins if pins else ''})"
            )
            payload = _default_branch_ruleset_payload(
                languages=languages,
                include_code_quality=code_quality_opt_out is None,
                gate=gate,
            )
            for line in payload.splitlines():
                out(f"[dry-run]   {line}")
        out("[dry-run] remove legacy default-branch protection if present")
        out("[dry-run] enable secret scanning")
        out("[dry-run] enable secret scanning push protection")
        for feature_name, _ in _BEST_EFFORT_SECURITY_FEATURES:
            out(f"[dry-run] enable {feature_name.lower()}")
        if gate is not None and not gate.code_scanning:
            out(f"[dry-run] {_CODE_SCANNING_SKIP_LINE}")
        else:
            codeql_plan = _plan_code_scanning_default_setup(
                repo_dir=repo_dir, env=env, repo=repo, languages=languages
            )
            for line in _code_scanning_default_setup_lines(codeql_plan, repo=repo):
                out(f"[dry-run] {line}")
        out("[dry-run] enable private vulnerability reporting when supported")
        return

    repo_info = _get_repo_info(repo_dir=repo_dir, env=env, repo=repo)
    default_branch = str(repo_info.get("default_branch") or "main")
    visibility = str(repo_info.get("visibility") or "")

    patch_cp = _api(
        repo_dir=repo_dir,
        env=env,
        method="PATCH",
        endpoint=f"/repos/{repo}",
        stdin_text=_repo_patch_payload(),
    )
    if patch_cp.returncode != 0:
        raise RuntimeError(
            patch_cp.stderr.strip() or "Failed applying repository merge settings."
        )
    out("Applied repository merge settings.")

    _ensure_dependabot_version_updates(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        languages=languages,
        out=out,
        warn=warn,
    )

    _sync_default_branch_ruleset(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        out=out,
        warn=warn,
        languages=languages,
        gate=gate,
        code_quality_opt_out=code_quality_opt_out,
    )

    _clear_legacy_branch_protection(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        default_branch=default_branch,
        out=out,
    )

    _enable_security_and_analysis_feature(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        feature_name="Secret scanning",
        feature_key="secret_scanning",
        out=out,
        warn=warn,
    )
    _enable_security_and_analysis_feature(
        repo_dir=repo_dir,
        env=env,
        repo=repo,
        feature_name="Secret scanning push protection",
        feature_key="secret_scanning_push_protection",
        out=out,
        warn=warn,
    )

    for feature_name, endpoint_template in _BEST_EFFORT_SECURITY_FEATURES:
        endpoint = endpoint_template.format(repo=repo)
        _enable_optional_endpoint_feature(
            repo_dir=repo_dir,
            env=env,
            endpoint=endpoint,
            feature_name=feature_name,
            out=out,
            warn=warn,
        )

    if gate is not None and not gate.code_scanning:
        out(_CODE_SCANNING_SKIP_LINE)
    else:
        _enable_code_scanning_default_setup(
            repo_dir=repo_dir,
            env=env,
            repo=repo,
            out=out,
            warn=warn,
            languages=languages,
        )

    if visibility == "public":
        _enable_optional_endpoint_feature(
            repo_dir=repo_dir,
            env=env,
            endpoint=f"/repos/{repo}/private-vulnerability-reporting",
            feature_name="Private vulnerability reporting",
            out=out,
            warn=warn,
        )


def _check_settings(
    *,
    repo_dir: Path,
    env: dict[str, str],
    repo: str,
    out: Callable[[str], None],
    languages: list[str] | None = None,
    gate: GateProfile | None = None,
    code_quality_opt_out: str | None = None,
) -> SettingsCheckSummary:
    out(f"check repository settings: {repo}")
    try:
        repo_info = _get_repo_info(repo_dir=repo_dir, env=env, repo=repo)
    except RuntimeError as exc:
        # Every check below depends on the repository metadata: none can pass.
        raise CouldNotVerifyError(f"repository metadata read failed: {exc}") from exc
    default_branch = str(repo_info.get("default_branch") or "main")
    visibility = str(repo_info.get("visibility") or "")

    passed = 0
    failed = 0
    skipped = 0
    drifts: list[str] = []
    unverified: list[str] = []

    def _record_pass(label: str) -> None:
        nonlocal passed
        passed += 1
        out(f"PASS  {label}")

    def _record_unknown(label: str, reason: str) -> None:
        # Never PASS on data we could not read (#382).
        unverified.append(f"{label}: {reason}")
        out(f"UNKNOWN {label}: could not verify: {reason}")

    expected_repo_settings = json.loads(_repo_patch_payload())
    merge_drifts: list[str] = []
    for key, expected in expected_repo_settings.items():
        actual = repo_info.get(key)
        if actual != expected:
            merge_drifts.append(f"{key} expected {expected!r} got {actual!r}")
    if merge_drifts:
        failed += 1
        for detail in merge_drifts:
            drifts.append(f"merge settings: {detail}")
            out(f"DRIFT merge settings: {detail}")
    else:
        _record_pass("merge settings")

    ruleset_label = "managed default-branch ruleset"
    plan_gated = False
    listed = False
    try:
        rulesets = _list_repo_rulesets(repo_dir=repo_dir, env=env, repo=repo)
        listed = True
        detailed_rulesets: list[dict[str, object]] = []
        for ruleset in rulesets:
            # The list endpoint never includes bypass_actors, so a gate check
            # always loads the full ruleset.
            if _is_managed_ruleset_name(ruleset.get("name")) and (
                not isinstance(ruleset.get("conditions"), dict)
                or not isinstance(ruleset.get("rules"), list)
                or (gate is not None and "bypass_actors" not in ruleset)
            ):
                ruleset_id = ruleset.get("id")
                if isinstance(ruleset_id, int):
                    detailed_rulesets.append(
                        _get_repo_ruleset(
                            repo_dir=repo_dir,
                            env=env,
                            repo=repo,
                            ruleset_id=ruleset_id,
                        )
                    )
                    continue
            detailed_rulesets.append(ruleset)
    except RuntimeError as exc:
        # Only the list call proves the plan refuses rulesets; a detail read
        # failing after a good list is something else, so it stays UNKNOWN.
        if not listed and is_plan_gated_error(str(exc)):
            plan_gated = True
            failed += 1
            drifts.append(f"{ruleset_label}: {UNPROTECTED_DETAIL}")
            out(f"FAIL  {ruleset_label}: {UNPROTECTED_DETAIL}")
        else:
            _record_unknown(ruleset_label, str(exc))
    else:
        managed = [
            item
            for item in detailed_rulesets
            if _is_managed_ruleset_name(item.get("name"))
        ]
        # Every managed ruleset, not only the first (Rook's #402 nit).
        if code_quality_opt_out is not None and any(
            _lacks_code_quality_rule(item) for item in managed
        ):
            out(_code_quality_skip_line(code_quality_opt_out))
        ruleset_drifts = _compare_ruleset_against_baseline(
            detailed_rulesets,
            default_branch=default_branch,
            languages=languages,
            gate=gate,
            require_code_quality=code_quality_opt_out is None,
        )
        if ruleset_drifts:
            failed += 1
            for detail in ruleset_drifts:
                drifts.append(f"{ruleset_label}: {detail}")
                if _is_unknown_detail(detail):
                    out(f"UNKNOWN {ruleset_label}: {detail[len(_UNKNOWN_PREFIX):]}")
                else:
                    out(f"DRIFT {ruleset_label}: {detail}")
        else:
            _record_pass(ruleset_label)

    try:
        legacy_protection_exists = _legacy_branch_protection_exists(
            repo_dir=repo_dir,
            env=env,
            repo=repo,
            default_branch=default_branch,
        )
    except RuntimeError as exc:
        if plan_gated and is_plan_gated_error(str(exc)):
            skipped += 1
            out("SKIP  legacy branch protection (plan has none; see UNPROTECTED)")
        else:
            _record_unknown("legacy branch protection", str(exc))
    else:
        if legacy_protection_exists:
            failed += 1
            detail = f"legacy branch protection still present on {default_branch}"
            drifts.append(detail)
            out(f"DRIFT legacy branch protection: still present on {default_branch}")
        else:
            _record_pass("legacy branch protection cleared")

    for label, feature_key in (
        ("secret scanning", "secret_scanning"),
        ("secret scanning push protection", "secret_scanning_push_protection"),
    ):
        status = _security_feature_status(repo_info, feature_key)
        if status == "enabled":
            _record_pass(label)
        else:
            failed += 1
            detail = f"{label} expected 'enabled' got {status!r}"
            drifts.append(detail)
            out(f"DRIFT {label}: expected 'enabled' got {status!r}")

    # vulnerability-alerts answers 204/404 with no body; automated-security-fixes
    # answers 200 either way, with the state in "enabled" (#387).
    for label, endpoint, body_field in (
        ("dependabot alerts", "/repos/{repo}/vulnerability-alerts", None),
        (
            "dependabot security updates",
            "/repos/{repo}/automated-security-fixes",
            "enabled",
        ),
    ):
        try:
            enabled, detail = _optional_endpoint_feature_enabled(
                repo_dir=repo_dir,
                env=env,
                endpoint=endpoint.format(repo=repo),
                body_field=body_field,
            )
        except RuntimeError as exc:
            _record_unknown(label, str(exc))
            continue
        if enabled:
            _record_pass(label)
        else:
            failed += 1
            drift = f"{label} expected enabled got {detail}"
            drifts.append(drift)
            out(f"DRIFT {label}: {detail}")

    if visibility == "public":
        label = "private vulnerability reporting"
        try:
            enabled, detail = _optional_endpoint_feature_enabled(
                repo_dir=repo_dir,
                env=env,
                endpoint=f"/repos/{repo}/private-vulnerability-reporting",
                body_field="enabled",
            )
        except RuntimeError as exc:
            _record_unknown(label, str(exc))
        else:
            if enabled:
                _record_pass(label)
            else:
                failed += 1
                drift = f"{label} expected enabled got {detail}"
                drifts.append(drift)
                out(f"DRIFT {label}: {detail}")
    else:
        skipped += 1
        out("SKIP  private vulnerability reporting (repo is not public)")

    # Dependabot malware alerts have no separate REST endpoint -- they are bundled
    # with Dependabot alerts (checked above via /vulnerability-alerts).
    label = "dependabot version updates"
    try:
        enabled, _ = _optional_endpoint_feature_enabled(
            repo_dir=repo_dir,
            env=env,
            endpoint=f"/repos/{repo}/contents/{_DEPENDABOT_YML_PATH}",
        )
    except RuntimeError as exc:
        _record_unknown(label, str(exc))
    else:
        if enabled:
            _record_pass(label)
        else:
            failed += 1
            drift = f"{label}: {_DEPENDABOT_YML_PATH} not configured"
            drifts.append(drift)
            out(f"DRIFT {label}: {_DEPENDABOT_YML_PATH} not configured")

    return SettingsCheckSummary(
        repo=repo,
        passed=passed,
        failed=failed,
        skipped=skipped,
        drifts=tuple(drifts),
        unverified=tuple(unverified),
    )


def create_repository(
    *,
    repo_dir: Path,
    repo: str | None,
    owner: str | None,
    name: str | None,
    visibility: str,
    description: str | None = None,
    apply_settings: bool,
    dry_run: bool,
    stage_files: bool = False,
    languages: list[str] | None = None,
    out: Callable[[str], None] = print,
    err: Callable[[str], None] | None = None,
) -> CreateSummary:
    repo_dir = repo_dir.resolve()
    emit_err = err if err is not None else out
    _ensure_tools()
    env = _build_env(repo_dir)
    _ensure_gh_auth(repo_dir, env)

    if visibility not in {"private", "public", "internal"}:
        raise RuntimeError("Visibility must be one of: private, public, internal.")

    target_repo = _resolve_repo(
        repo_dir=repo_dir, env=env, repo=repo, owner=owner, name=name
    )

    repo_created = False
    pushed = False
    settings_applied = False
    failures = 0

    try:
        _ensure_git_repo(
            repo_dir=repo_dir,
            env=env,
            dry_run=dry_run,
            out=out,
            stage_files=stage_files,
        )
        repo_created, pushed, push_or_create_error = _create_or_push_repo(
            repo_dir=repo_dir,
            env=env,
            repo=target_repo,
            visibility=visibility,
            description=description,
            dry_run=dry_run,
            out=out,
        )
        if push_or_create_error:
            failures += 1
            emit_err(push_or_create_error)
        if apply_settings and pushed and failures == 0:
            _apply_settings(
                repo_dir=repo_dir,
                env=env,
                repo=target_repo,
                dry_run=dry_run,
                out=out,
                warn=emit_err,
                languages=languages,
            )
            settings_applied = True
        elif apply_settings and not pushed:
            out("Skipping settings apply until main branch is pushed.")
    except RuntimeError as exc:
        failures += 1
        emit_err(str(exc))

    return CreateSummary(
        repo=target_repo,
        repo_created=repo_created,
        pushed=pushed,
        settings_applied=settings_applied,
        failures=failures,
    )
