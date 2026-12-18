"""Read-only preflight: can this token manage GitHub Projects v2 for an owner?

Used by ``apply backlog --with-project`` and ``apply backlog --auth-check`` so a
missing permission fails before anything is created, with a message that names
the account, the token type and the exact permission to add, instead of the raw
GraphQL ``FORBIDDEN: Resource not accessible by personal access token``.

Only GET requests and one GraphQL *query* are made; nothing is mutated.

How access is decided (verified against GitHub docs on 2026-12-17):

* Classic PAT / OAuth token: GitHub sends ``X-OAuth-Scopes`` on every REST
  response. Projects v2 writes need the ``project`` scope; ``read:project`` is
  read-only. https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
* Fine-grained PAT (no ``X-OAuth-Scopes`` header): projects are covered only by
  the *organization* permission "Projects". ``GET /orgs/{org}/projectsV2`` needs
  ``organization_projects=read``; a token without it gets 403/404 (and an empty
  list from GraphQL, which is why the old auth check passed). There is no user
  "Projects" permission, so fine-grained PATs cannot manage user-owned
  projects. https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens
  https://docs.github.com/en/rest/projects/projects
* For an existing project number, ``ProjectV2.viewerCanUpdate`` must be true.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping

_GITHUB_API = "https://api.github.com"
_API_VERSION = "2022-11-28"
_FG_PAT_SETTINGS_URL = "https://github.com/settings/personal-access-tokens"
_CLASSIC_PAT_SETTINGS_URL = "https://github.com/settings/tokens"

# GitHub login rules (users and orgs): 1-39 chars, ASCII letters, digits and
# single hyphens, no leading or trailing hyphen. The owner is interpolated into
# REST paths (``/users/{owner}``, ``/orgs/{owner}/projectsV2``) and passed to
# GraphQL, so anything else is rejected before a request is made.
_OWNER_RE = re.compile(r"^(?!-)(?!.*--)[A-Za-z0-9-]{1,39}(?<!-)$")


def is_valid_owner(owner: str) -> bool:
    """True if ``owner`` is a syntactically valid GitHub user/org login."""
    return bool(_OWNER_RE.fullmatch(owner))


# (status, lower-cased headers, body)
HttpResponse = tuple[int, Mapping[str, str], str]
HttpFn = Callable[[str, str, str, object], HttpResponse]


@dataclass(frozen=True)
class ProjectAccessResult:
    ok: bool
    login: str
    token_kind: str
    owner: str
    owner_type: str
    message: str
    write_verified: bool = False


def _default_http(method: str, url: str, token: str, data: object) -> HttpResponse:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        raw = exc.read().decode("utf-8") if exc.fp else ""
        return exc.code, headers, raw
    except urllib.error.URLError as exc:
        return 0, {}, str(exc)


def _json(body: str) -> object:
    try:
        return json.loads(body or "null")
    except json.JSONDecodeError:
        return None


def _token_kind(token: str, headers: Mapping[str, str]) -> str:
    if "x-oauth-scopes" in headers:
        return "classic"
    if token.startswith("github_pat_"):
        return "fine-grained PAT"
    if token.startswith(("ghs_", "ghu_")):
        return "GitHub App token"
    return "fine-grained"


def _scopes(headers: Mapping[str, str]) -> list[str]:
    raw = headers.get("x-oauth-scopes", "")
    return [s.strip() for s in raw.split(",") if s.strip()]


_GQL_VIEWER_CAN_UPDATE = """
query($login: String!, $number: Int!) {
  %s(login: $login) { projectV2(number: $number) { title viewerCanUpdate } }
}
"""


def _viewer_can_update(
    http: HttpFn, token: str, owner: str, owner_type: str, number: int
) -> tuple[bool | None, str]:
    """Return (viewerCanUpdate, detail). None means the project was not visible."""
    root = "organization" if owner_type == "Organization" else "user"
    status, _h, body = http(
        "POST",
        f"{_GITHUB_API}/graphql",
        token,
        {
            "query": _GQL_VIEWER_CAN_UPDATE % root,
            "variables": {"login": owner, "number": number},
        },
    )
    payload = _json(body)
    if status != 200 or not isinstance(payload, dict):
        return None, f"GraphQL query returned HTTP {status}"
    data = payload.get("data")
    node = data.get(root) if isinstance(data, dict) else None
    project = node.get("projectV2") if isinstance(node, dict) else None
    if not isinstance(project, dict):
        errors = payload.get("errors")
        msg = ""
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            msg = str(errors[0].get("message") or "")
        return None, msg or "project not visible to this token"
    return bool(project.get("viewerCanUpdate")), str(project.get("title") or "")


def check_project_access(
    token: str,
    owner: str,
    *,
    project_number: int | None = None,
    http: HttpFn = _default_http,
) -> ProjectAccessResult:
    """Decide, without side effects, whether ``token`` can manage owner's Projects v2."""
    if not is_valid_owner(owner):
        return ProjectAccessResult(
            ok=False,
            login="?",
            token_kind="unknown",
            owner=owner,
            owner_type="unknown",
            message=(
                f"GitHub Projects preflight failed: {owner!r} is not a valid GitHub "
                "owner (1-39 letters, digits or single hyphens, no leading or "
                "trailing hyphen). Check --project-owner / the --repo owner. "
                "Nothing was requested or created."
            ),
        )
    status, headers, body = http("GET", f"{_GITHUB_API}/user", token, None)
    user = _json(body)
    if status != 200 or not isinstance(user, dict) or not user.get("login"):
        return ProjectAccessResult(
            ok=False,
            login="?",
            token_kind="unknown",
            owner=owner,
            owner_type="unknown",
            message=(
                f"GitHub Projects preflight failed: GET /user returned HTTP {status}. "
                "Check that GH_TOKEN/GITHUB_TOKEN is valid."
            ),
        )
    login = str(user["login"])
    kind = _token_kind(token, headers)
    who = f"token for '{login}' ({kind})"

    o_status, _oh, o_body = http("GET", f"{_GITHUB_API}/users/{owner}", token, None)
    owner_obj = _json(o_body)
    if o_status != 200 or not isinstance(owner_obj, dict):
        return ProjectAccessResult(
            ok=False,
            login=login,
            token_kind=kind,
            owner=owner,
            owner_type="unknown",
            message=(
                f"GitHub Projects preflight failed: {who} could not look up owner "
                f"'{owner}' (GET /users/{owner} returned HTTP {o_status})."
            ),
        )
    owner_type = str(owner_obj.get("type") or "User")
    owner_label = (
        f"organization '{owner}'" if owner_type == "Organization" else f"user '{owner}'"
    )

    def fail(missing: str, fix: str, why: str) -> ProjectAccessResult:
        why_part = f" {why}" if why else ""
        return ProjectAccessResult(
            ok=False,
            login=login,
            token_kind=kind,
            owner=owner,
            owner_type=owner_type,
            message=(
                f"GitHub Projects preflight failed: {who} cannot create/edit "
                f"Projects v2 owned by {owner_label}.{why_part}\n"
                f"Missing: {missing}\n"
                f"Fix: {fix}\n"
                "Nothing was created."
            ),
        )

    how: str
    if kind == "classic":
        scopes = _scopes(headers)
        if "project" not in scopes:
            have = ", ".join(scopes) or "none"
            return fail(
                "classic token scope `project` (`read:project` is read-only)",
                f"add the `project` scope to this token at {_CLASSIC_PAT_SETTINGS_URL} "
                "(editing a classic token's scopes keeps its value), or create a "
                "token that has it and replace the value of GH_TOKEN/GITHUB_TOKEN "
                "(environment or the repo's .env) with it.",
                f"Token scopes: {have}.",
            )
        how = "classic token has `project` scope"
        write_verified = True
    else:
        if owner_type != "Organization":
            return fail(
                "a classic PAT with the `project` scope (fine-grained PATs have no "
                'user-level "Projects" permission, so they cannot manage '
                "user-owned projects)",
                f"use a classic PAT with `project` ({_CLASSIC_PAT_SETTINGS_URL}), "
                "or put the project under an organization.",
                "",
            )
        p_status, p_headers, _p_body = http(
            "GET", f"{_GITHUB_API}/orgs/{owner}/projectsV2?per_page=1", token, None
        )
        if p_status != 200:
            accepted = p_headers.get("x-accepted-github-permissions", "")
            hint = f" (GitHub wants: {accepted})" if accepted else ""
            return fail(
                f'Organization permissions → "Projects: Read and write" on '
                f"'{owner}' (and the token's resource owner must be '{owner}')",
                f"edit the token at {_FG_PAT_SETTINGS_URL}, or use a classic PAT "
                "with the `project` scope.",
                f"GET /orgs/{owner}/projectsV2 returned HTTP {p_status}{hint}.",
            )
        how = (
            f"fine-grained token can read {owner}'s projects; GitHub offers no "
            'read-only check for "Projects: write", so write is unverified until '
            "the first change"
        )
        write_verified = False

    if project_number is not None:
        can_update, detail = _viewer_can_update(
            http, token, owner, owner_type, project_number
        )
        if can_update is None:
            return fail(
                f"access to project #{project_number}",
                f"check the project number and that '{login}' can see it.",
                f"Project #{project_number}: {detail}.",
            )
        if not can_update:
            return fail(
                f"Write (or Admin) role on project #{project_number} for '{login}'",
                "ask a project admin to grant Write in the project's settings.",
                f"Project #{project_number} ({detail}) reports viewerCanUpdate=false.",
            )
        how += f"; project #{project_number} viewerCanUpdate=true"
        write_verified = True

    return ProjectAccessResult(
        ok=True,
        login=login,
        token_kind=kind,
        owner=owner,
        owner_type=owner_type,
        message=f"{owner_label} as '{login}' ({kind}): {how}",
        write_verified=write_verified,
    )
