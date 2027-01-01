"""OS-agnostic GitHub API client — no gh CLI required.

All operations use urllib (stdlib) + GH_TOKEN. Works on Windows, macOS, and
Linux without the gh binary installed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_GITHUB_API = "https://api.github.com"
_GITHUB_GRAPHQL = "https://api.github.com/graphql"
_API_VERSION = "2022-11-28"


# ---------------------------------------------------------------------------
# Compatibility shim — callers expect subprocess.CompletedProcess[str]
# ---------------------------------------------------------------------------


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _err(stderr: str, returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=stderr
    )


# ---------------------------------------------------------------------------
# Check-runs read token (#440)
# ---------------------------------------------------------------------------

# Fine-grained PATs can't read check runs on private repos (only GitHub App
# tokens can). For these owners and repos, check-run reads use a short-lived,
# read-only App token from the named variable, and nothing else ever uses it.
# Every other call (PR head, contents, merge) stays on the normal token.
CHECKS_READ_TOKEN_ENV = "GITHUB_TOKEN_CHECKS_READ"
CHECKS_READ_TOKEN_OWNERS = frozenset({"enkithoth"})
# Single repos whose owner's other repos keep the normal token (#450).
CHECKS_READ_TOKEN_REPOS = {
    "blairg23/gemmerclan": "GITHUB_TOKEN_CHECKS_READ_BLAIRG23",
}


def checks_read_token_env(repo: str) -> str | None:
    """Variable holding the checks-read token for `repo`; None = normal token."""
    owner, _, name = (part.strip().casefold() for part in repo.partition("/"))
    if owner in CHECKS_READ_TOKEN_OWNERS:
        return CHECKS_READ_TOKEN_ENV
    return CHECKS_READ_TOKEN_REPOS.get(f"{owner}/{name}")


def uses_checks_read_token(repo: str) -> bool:
    return checks_read_token_env(repo) is not None


def _checks_token_for(repo: str, token: str) -> str:
    """Token for a follow-up checks read (e.g. annotations) after checks_rest ran."""
    env = checks_read_token_env(repo)
    if env is None:
        return token
    return os.environ.get(env, "").strip() or token


def checks_rest(
    repo: str, endpoint: str, token: str
) -> subprocess.CompletedProcess[str]:
    """GET a check-runs endpoint for `repo` with the right token.

    Where checks_read_token_env names a variable: a missing token is an error
    (no fallback to the normal token), and a 401/403 names the variable so the
    caller's refusal says what to fix. Other repos use `token` unchanged.
    """
    env = checks_read_token_env(repo)
    if env is None:
        return rest("GET", endpoint, token)
    checks_token = os.environ.get(env, "").strip()
    if not checks_token:
        return _err(
            f"{env} is not set; it is required to read check runs on "
            + (
                f"{repo.partition('/')[0]} repos"
                if env == CHECKS_READ_TOKEN_ENV
                else repo
            )
        )
    cp = rest("GET", endpoint, checks_token)
    if cp.returncode in (401, 403):
        why = {
            401: "rejected (expired or revoked?)",
            403: "refused (not installed on this repo?)",
        }[cp.returncode]
        return _err(
            f"{env} was {why}: "
            + http_error_reason(cp, "no detail").removeprefix(
                f"HTTP {cp.returncode}: "
            ),
            returncode=cp.returncode,
        )
    return cp


# ---------------------------------------------------------------------------
# Token resolution
# ---------------------------------------------------------------------------


# Keys that cli._seed_env_from_dotenv copied from a .env file into os.environ.
# A GH_TOKEN in this set came from .env, not from the caller, so it must not
# beat an owner-specific token from the real environment (RS#365).
DOTENV_SEEDED_KEYS: set[str] = set()


def owner_token_keys(owner: str | None) -> tuple[str, ...]:
    """Env names holding the fine-grained PAT for one resource owner (RS#365).

    Owner ``enkithoth`` -> ``GITHUB_TOKEN_ENKITHOTH`` / ``GH_TOKEN_ENKITHOTH``.
    """
    if not owner:
        return ()
    suffix = re.sub(r"[^A-Z0-9]", "_", owner.strip().upper())
    if not suffix:
        return ()
    return (f"GH_TOKEN_{suffix}", f"GITHUB_TOKEN_{suffix}")


def owner_of(repo: str | None) -> str | None:
    """``owner/name`` -> ``owner``; anything else -> None."""
    if not repo or "/" not in repo:
        return None
    owner = repo.split("/", 1)[0].strip()
    return owner or None


def resolve_token(
    env: dict[str, str] | None = None, owner: str | None = None
) -> str | None:
    """GH_TOKEN, then the owner's token, then GITHUB_TOKEN / github_token."""
    src = env if env is not None else dict(os.environ)
    for key in ("GH_TOKEN", *owner_token_keys(owner), "GITHUB_TOKEN", "github_token"):
        value = (src.get(key) or "").strip()
        if value:
            return value
    return None


# ---------------------------------------------------------------------------
# Low-level HTTP helpers
# ---------------------------------------------------------------------------


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": _API_VERSION,
        "Content-Type": "application/json",
    }


def _http(
    method: str,
    url: str,
    token: str,
    data: object = None,
) -> subprocess.CompletedProcess[str]:
    from .readonly_guard import http_refusal

    refused = http_refusal(method, url, token, data, _GITHUB_GRAPHQL)
    if refused:
        return _err(refused, returncode=2)
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=_headers(token), method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return _ok(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp else ""
        return _err(raw or str(exc), returncode=exc.code)
    except urllib.error.URLError as exc:
        return _err(str(exc))


def _parse_next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        segments = part.strip().split(";")
        if len(segments) < 2:
            continue
        url_part = segments[0].strip().strip("<>")
        if any('rel="next"' in seg for seg in segments[1:]):
            return url_part
    return None


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


def rest(
    method: str,
    endpoint: str,
    token: str,
    data: object = None,
) -> subprocess.CompletedProcess[str]:
    url = f"{_GITHUB_API}{endpoint}"
    return _http(method, url, token, data)


def rest_paginated(endpoint: str, token: str) -> subprocess.CompletedProcess[str]:
    """Fetch all pages and return concatenated JSON arrays."""
    all_items: list[object] = []
    url: str | None = f"{_GITHUB_API}{endpoint}"
    while url:
        req = urllib.request.Request(url, headers=_headers(token), method="GET")
        try:
            with urllib.request.urlopen(req) as resp:
                page = json.loads(resp.read().decode("utf-8"))
                if isinstance(page, list):
                    all_items.extend(page)
                link = resp.headers.get("Link", "")
                url = _parse_next_link(link)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") if exc.fp else ""
            return _err(raw or str(exc), returncode=exc.code)
        except urllib.error.URLError as exc:
            return _err(str(exc))
    return _ok(json.dumps(all_items))


# ---------------------------------------------------------------------------
# GraphQL API
# ---------------------------------------------------------------------------


def graphql(
    query: str,
    variables: dict[str, object],
    token: str,
) -> subprocess.CompletedProcess[str]:
    cp = _http("POST", _GITHUB_GRAPHQL, token, {"query": query, "variables": variables})
    if cp.returncode != 0:
        return cp
    try:
        payload = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _err("GraphQL response was not valid JSON.")
    if "errors" in payload and "data" not in payload:
        msgs = "; ".join(e.get("message", "") for e in payload["errors"])
        return _err(msgs)
    return _ok(json.dumps(payload.get("data", {})))


# ---------------------------------------------------------------------------
# Owner ID (needed for project creation)
# ---------------------------------------------------------------------------

_GQL_OWNER_ID = """
query($login: String!) {
  user(login: $login) { id }
}
"""

_GQL_ORG_ID = """
query($login: String!) {
  organization(login: $login) { id }
}
"""


def resolve_owner_node_id(owner: str, token: str) -> str | None:
    cp = graphql(_GQL_OWNER_ID, {"login": owner}, token)
    if cp.returncode == 0:
        try:
            node_id = json.loads(cp.stdout).get("user", {}).get("id")
            if node_id:
                return node_id
        except (json.JSONDecodeError, AttributeError):
            pass
    cp = graphql(_GQL_ORG_ID, {"login": owner}, token)
    if cp.returncode == 0:
        try:
            node_id = json.loads(cp.stdout).get("organization", {}).get("id")
            if node_id:
                return node_id
        except (json.JSONDecodeError, AttributeError):
            pass
    return None


# ---------------------------------------------------------------------------
# GitHub Projects v2 — GraphQL queries / mutations
# ---------------------------------------------------------------------------

_GQL_LIST_PROJECTS = """
query($login: String!, $first: Int!, $after: String) {
  user(login: $login) {
    projectsV2(
      first: $first
      after: $after
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number title closed url
        public shortDescription readme
      }
    }
  }
}
"""

_GQL_LIST_PROJECTS_ORG = """
query($login: String!, $first: Int!, $after: String) {
  organization(login: $login) {
    projectsV2(
      first: $first
      after: $after
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number title closed url
        public shortDescription readme
      }
    }
  }
}
"""

_GQL_VIEW_PROJECT = """
query($login: String!, $number: Int!) {
  user(login: $login) {
    projectV2(number: $number) {
      id number title closed url
      public shortDescription readme
    }
  }
}
"""

_GQL_VIEW_PROJECT_ORG = """
query($login: String!, $number: Int!) {
  organization(login: $login) {
    projectV2(number: $number) {
      id number title closed url
      public shortDescription readme
    }
  }
}
"""

_GQL_CREATE_PROJECT = """
mutation($ownerId: ID!, $title: String!) {
  createProjectV2(input: {ownerId: $ownerId, title: $title}) {
    projectV2 {
      id number title closed url public shortDescription readme
    }
  }
}
"""

_GQL_UPDATE_PROJECT = """
mutation(
  $projectId: ID!
  $title: String
  $description: String
  $readme: String
  $public: Boolean
) {
  updateProjectV2(input: {
    projectId: $projectId
    title: $title
    shortDescription: $description
    readme: $readme
    public: $public
  }) {
    projectV2 {
      id number title closed url public shortDescription readme
    }
  }
}
"""

_GQL_DELETE_PROJECT = """
mutation($projectId: ID!) {
  deleteProjectV2(input: {projectId: $projectId}) {
    projectV2 { id }
  }
}
"""

_GQL_LIST_ITEMS = """
query($projectId: ID!, $first: Int!, $after: String) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          content {
            __typename
            ... on Issue {
              number title state url
              labels(first: 10) { nodes { name } }
              assignees(first: 5) { nodes { login } }
            }
            ... on PullRequest { number title state url }
            ... on DraftIssue { title body }
          }
        }
      }
    }
  }
}
"""

_GQL_ADD_ITEM = """
mutation($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
    item { id }
  }
}
"""

_GQL_DELETE_ITEM = """
mutation($projectId: ID!, $itemId: ID!) {
  deleteProjectV2Item(input: {projectId: $projectId, itemId: $itemId}) {
    deletedItemId
  }
}
"""

_GQL_PROJECT_FIELDS = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      fields(first: 30) {
        nodes {
          ... on ProjectV2SingleSelectField {
            id
            name
            options { id name }
          }
        }
      }
    }
  }
}
"""

_GQL_UPDATE_ITEM_FIELD = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $projectId
    itemId: $itemId
    fieldId: $fieldId
    value: { singleSelectOptionId: $optionId }
  }) {
    projectV2Item { id }
  }
}
"""

_GQL_UPDATE_STATUS_FIELD = """
mutation($fieldId: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
  updateProjectV2Field(input: {
    fieldId: $fieldId
    singleSelectOptions: $options
  }) {
    projectV2Field {
      ... on ProjectV2SingleSelectField {
        id name
        options { id name color description }
      }
    }
  }
}
"""

STANDARD_STATUS_OPTIONS: list[dict[str, str]] = [
    {"name": "Todo", "color": "GRAY", "description": "This item hasn't been started"},
    {
        "name": "In Progress",
        "color": "YELLOW",
        "description": "This is actively being worked on",
    },
    {"name": "To Review", "color": "BLUE", "description": "This is awaiting review"},
    {"name": "Done", "color": "GREEN", "description": "This has been completed"},
    {"name": "Won't Do", "color": "GRAY", "description": "This won't be done"},
    {"name": "Duplicate", "color": "BLUE", "description": "This is a duplicate"},
    {"name": "Blocked", "color": "RED", "description": "This is blocked"},
]


def _project_nodes_from_data(data: dict[str, object]) -> list[dict[str, object]]:
    for key in ("user", "organization"):
        owner_obj = data.get(key)
        if not isinstance(owner_obj, dict):
            continue
        projects = owner_obj.get("projectsV2")
        if not isinstance(projects, dict):
            continue
        nodes = projects.get("nodes")
        if isinstance(nodes, list):
            return [n for n in nodes if isinstance(n, dict)]
    return []


def _project_page_info(data: dict[str, object]) -> dict[str, object]:
    for key in ("user", "organization"):
        owner_obj = data.get(key)
        if not isinstance(owner_obj, dict):
            continue
        projects = owner_obj.get("projectsV2")
        if isinstance(projects, dict):
            pi = projects.get("pageInfo")
            if isinstance(pi, dict):
                return pi
    return {}


def project_list(
    owner: str,
    token: str,
    include_closed: bool = False,
) -> subprocess.CompletedProcess[str]:
    all_nodes: list[dict[str, object]] = []
    after: str | None = None

    for query in (_GQL_LIST_PROJECTS, _GQL_LIST_PROJECTS_ORG):
        after = None
        while True:
            cp = graphql(
                query,
                {"login": owner, "first": 100, "after": after},
                token,
            )
            if cp.returncode != 0:
                break
            try:
                data = json.loads(cp.stdout)
            except json.JSONDecodeError:
                break
            nodes = _project_nodes_from_data(data)
            all_nodes.extend(nodes)
            pi = _project_page_info(data)
            if pi.get("hasNextPage"):
                after = str(pi.get("endCursor", ""))
            else:
                break
        if all_nodes:
            break

    if not include_closed:
        all_nodes = [n for n in all_nodes if not n.get("closed", False)]

    payload = {"projects": all_nodes, "totalCount": len(all_nodes)}
    return _ok(json.dumps(payload))


def _project_from_graphql(data: dict[str, object]) -> dict[str, object] | None:
    for key in ("user", "organization"):
        owner_obj = data.get(key)
        if not isinstance(owner_obj, dict):
            continue
        proj = owner_obj.get("projectV2")
        if isinstance(proj, dict):
            return proj
    return None


def project_view(
    owner: str,
    number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    for query in (_GQL_VIEW_PROJECT, _GQL_VIEW_PROJECT_ORG):
        cp = graphql(query, {"login": owner, "number": number}, token)
        if cp.returncode != 0:
            continue
        try:
            data = json.loads(cp.stdout)
        except json.JSONDecodeError:
            continue
        proj = _project_from_graphql(data)
        if proj:
            return _ok(json.dumps(proj))
    return _err(f"Project #{number} not found for owner {owner!r}.")


def project_create(
    owner: str,
    title: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    owner_id = resolve_owner_node_id(owner, token)
    if not owner_id:
        return _err(f"Could not resolve node ID for owner {owner!r}.")
    cp = graphql(_GQL_CREATE_PROJECT, {"ownerId": owner_id, "title": title}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        proj = data.get("createProjectV2", {}).get("projectV2")
        if isinstance(proj, dict):
            return _ok(json.dumps(proj))
    except (json.JSONDecodeError, AttributeError):
        pass
    return _err("Unexpected response creating project.")


def project_edit(
    project_id: str,
    token: str,
    title: str | None = None,
    description: str | None = None,
    readme: str | None = None,
    visibility: str | None = None,
) -> subprocess.CompletedProcess[str]:
    public: bool | None = None
    if visibility is not None:
        public = visibility.upper() == "PUBLIC"
    cp = graphql(
        _GQL_UPDATE_PROJECT,
        {
            "projectId": project_id,
            "title": title,
            "description": description,
            "readme": readme,
            "public": public,
        },
        token,
    )
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        proj = data.get("updateProjectV2", {}).get("projectV2")
        if isinstance(proj, dict):
            return _ok(json.dumps(proj))
    except (json.JSONDecodeError, AttributeError):
        pass
    return _err("Unexpected response updating project.")


def project_delete(project_id: str, token: str) -> subprocess.CompletedProcess[str]:
    return graphql(_GQL_DELETE_PROJECT, {"projectId": project_id}, token)


def project_item_list(
    project_id: str,
    token: str,
    limit: int = 100,
) -> subprocess.CompletedProcess[str]:
    all_items: list[dict[str, object]] = []
    after: str | None = None
    while len(all_items) < limit:
        fetch = min(100, limit - len(all_items))
        cp = graphql(
            _GQL_LIST_ITEMS,
            {"projectId": project_id, "first": fetch, "after": after},
            token,
        )
        if cp.returncode != 0:
            return cp
        try:
            data = json.loads(cp.stdout)
            node = data.get("node", {})
            if not isinstance(node, dict):
                break
            items_obj = node.get("items", {})
            nodes = items_obj.get("nodes", [])
            if isinstance(nodes, list):
                all_items.extend(n for n in nodes if isinstance(n, dict))
            pi = items_obj.get("pageInfo", {})
            if pi.get("hasNextPage"):
                after = str(pi.get("endCursor", ""))
            else:
                break
        except (json.JSONDecodeError, AttributeError):
            break
    payload = {"items": all_items, "totalCount": len(all_items)}
    return _ok(json.dumps(payload))


def project_fields(
    project_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return single-select fields with their options for a project."""
    cp = graphql(_GQL_PROJECT_FIELDS, {"projectId": project_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        nodes = data.get("node", {}).get("fields", {}).get("nodes", [])
        fields = [n for n in nodes if isinstance(n, dict) and "options" in n]
        return _ok(json.dumps({"fields": fields}))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response fetching project fields.")


def project_item_update_field(
    project_id: str,
    item_id: str,
    field_id: str,
    option_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    return graphql(
        _GQL_UPDATE_ITEM_FIELD,
        {
            "projectId": project_id,
            "itemId": item_id,
            "fieldId": field_id,
            "optionId": option_id,
        },
        token,
    )


def setup_project_status_field(
    project_id: str,
    token: str,
    options: list[dict[str, str]] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Replace the Status single-select field options with the standard set.

    Options that already exist on the field are matched by name and their IDs
    are forwarded to the mutation so GitHub can update them in place rather than
    recreating them, which would clear any item field values pointing at the old
    option IDs.
    """
    cp = project_fields(project_id, token)
    if cp.returncode != 0:
        return cp
    try:
        fields = json.loads(cp.stdout).get("fields", [])
    except (json.JSONDecodeError, AttributeError):
        return _err("Could not parse project fields.")

    status_field = next(
        (f for f in fields if isinstance(f, dict) and f.get("name") == "Status"),
        None,
    )
    if status_field is None:
        return _err("No Status field found on project.")

    field_id = status_field.get("id", "")
    if not field_id:
        return _err("Could not resolve Status field ID.")

    existing_ids: dict[str, str] = {
        o["name"]: o["id"]
        for o in status_field.get("options", [])
        if isinstance(o, dict) and "name" in o and "id" in o
    }

    chosen = options if options is not None else STANDARD_STATUS_OPTIONS
    merged: list[dict[str, str]] = []
    for opt in chosen:
        entry: dict[str, str] = {
            "name": opt["name"],
            "color": opt["color"],
            "description": opt.get("description", ""),
        }
        existing_id = existing_ids.get(opt["name"])
        if existing_id:
            entry["id"] = existing_id
        merged.append(entry)

    cp2 = graphql(
        _GQL_UPDATE_STATUS_FIELD,
        {"fieldId": field_id, "options": merged},
        token,
    )
    if cp2.returncode != 0:
        return cp2
    try:
        data = json.loads(cp2.stdout)
        field = data.get("updateProjectV2Field", {}).get("projectV2Field") or {}
        return _ok(json.dumps(field))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response setting status field options.")


_GQL_PROJECT_WORKFLOWS = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      workflows(first: 20) {
        nodes { id name enabled }
      }
    }
  }
}
"""

_GQL_ENABLE_WORKFLOW = """
mutation($workflowId: ID!, $enabled: Boolean!) {
  updateProjectV2WorkflowEnabled(input: {workflowId: $workflowId, enabled: $enabled}) {
    projectV2Workflow { id name enabled }
  }
}
"""

# Map our config keys to substrings that appear in GitHub's built-in workflow names.
# GitHub's names are things like "Item closed", "Item reopened", "Pull request merged".
WORKFLOW_NAME_HINTS: dict[str, list[str]] = {
    "issue_closed": ["item closed", "closed"],
    "issue_reopened": ["item reopened", "reopened"],
    "pr_merged": ["pull request merged", "pr merged"],
}


def project_workflows(
    project_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return the list of built-in automation workflows on a project."""
    cp = graphql(_GQL_PROJECT_WORKFLOWS, {"projectId": project_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        nodes = data.get("node", {}).get("workflows", {}).get("nodes", [])
        workflows = [n for n in nodes if isinstance(n, dict)]
        return _ok(json.dumps({"workflows": workflows}))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response fetching project workflows.")


def enable_project_workflow(
    workflow_id: str,
    token: str,
    enabled: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Enable or disable a single built-in project workflow by node ID."""
    cp = graphql(
        _GQL_ENABLE_WORKFLOW, {"workflowId": workflow_id, "enabled": enabled}, token
    )
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        result = data.get("updateProjectV2WorkflowEnabled", {}).get("projectV2Workflow")
        if not isinstance(result, dict):
            return _err("updateProjectV2WorkflowEnabled returned null.")
        return _ok(json.dumps(result))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response enabling project workflow.")


def project_item_add(
    project_id: str,
    content_node_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    cp = graphql(
        _GQL_ADD_ITEM,
        {"projectId": project_id, "contentId": content_node_id},
        token,
    )
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        item = data.get("addProjectV2ItemById", {}).get("item")
        if isinstance(item, dict):
            return _ok(json.dumps(item))
    except (json.JSONDecodeError, AttributeError):
        pass
    return _err("Unexpected response adding project item.")


def project_item_delete(
    project_id: str,
    item_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    return graphql(
        _GQL_DELETE_ITEM, {"projectId": project_id, "itemId": item_id}, token
    )


# ---------------------------------------------------------------------------
# Link project to repository
# ---------------------------------------------------------------------------

_GQL_LINK_PROJECT = """
mutation($projectId: ID!, $repositoryId: ID!) {
  linkProjectV2ToRepository(input: {projectId: $projectId, repositoryId: $repositoryId}) {
    repository { id }
  }
}
"""

_GQL_REPO_NODE_ID = """
query($owner: String!, $repo: String!) {
  repository(owner: $owner, name: $repo) { id }
}
"""


def repo_node_id(owner: str, repo: str, token: str) -> str | None:
    cp = graphql(_GQL_REPO_NODE_ID, {"owner": owner, "repo": repo}, token)
    if cp.returncode != 0:
        return None
    try:
        return json.loads(cp.stdout).get("repository", {}).get("id")
    except (json.JSONDecodeError, AttributeError):
        return None


def link_project_to_repository(
    project_id: str,
    owner: str,
    repo: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    repository_id = repo_node_id(owner, repo, token)
    if not repository_id:
        return _err(f"Could not resolve node ID for repository {owner}/{repo}.")
    return graphql(
        _GQL_LINK_PROJECT,
        {"projectId": project_id, "repositoryId": repository_id},
        token,
    )


# ---------------------------------------------------------------------------
# Issue node ID (needed for adding issues to projects)
# ---------------------------------------------------------------------------

_GQL_ISSUE_OR_PR_NODE_ID = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) { id }
    pullRequest(number: $number) { id }
  }
}
"""


def issue_node_id(owner: str, repo: str, number: int, token: str) -> str | None:
    cp = graphql(
        _GQL_ISSUE_OR_PR_NODE_ID,
        {"owner": owner, "repo": repo, "number": number},
        token,
    )
    if cp.returncode != 0:
        return None
    try:
        repo_data = json.loads(cp.stdout).get("repository", {})
        issue = repo_data.get("issue") or {}
        pr = repo_data.get("pullRequest") or {}
        return issue.get("id") or pr.get("id")
    except (json.JSONDecodeError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Repo creation
# ---------------------------------------------------------------------------


def repo_create(
    owner: str,
    name: str,
    token: str,
    visibility: str = "private",
    description: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Create a GitHub repo via REST API. Returns the created repo JSON."""
    is_org = _is_org(owner, token)
    if is_org:
        endpoint = f"/orgs/{owner}/repos"
    else:
        endpoint = "/user/repos"

    payload: dict[str, object] = {
        "name": name,
        "private": visibility.lower() != "public",
        "auto_init": False,
        **({"description": description} if description is not None else {}),
    }
    return rest("POST", endpoint, token, payload)


def repo_archive(repo: str, token: str) -> subprocess.CompletedProcess[str]:
    """Archive a GitHub repo via REST API, making it read-only."""
    return rest("PATCH", f"/repos/{repo}", token, {"archived": True})


def repo_list(owner: str, token: str) -> subprocess.CompletedProcess[str]:
    """List every repo owned by `owner` via REST API. Returns a JSON array."""
    if _is_org(owner, token):
        return rest_paginated(f"/orgs/{owner}/repos?per_page=100", token)

    login = get_authenticated_login(token)
    if login and login.lower() == owner.lower():
        # /user/repos includes the caller's private repos; /users/{owner}/repos
        # would only ever return the public ones.
        return rest_paginated("/user/repos?affiliation=owner&per_page=100", token)
    return rest_paginated(f"/users/{owner}/repos?per_page=100", token)


def repo_delete(repo: str, token: str) -> subprocess.CompletedProcess[str]:
    """Delete a GitHub repo via REST API. Needs the `delete_repo` token scope."""
    return rest("DELETE", f"/repos/{repo}", token)


def _is_org(owner: str, token: str) -> bool:
    cp = rest("GET", f"/users/{owner}", token)
    if cp.returncode != 0:
        return False
    try:
        data = json.loads(cp.stdout)
        return data.get("type", "").lower() == "organization"
    except (json.JSONDecodeError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# Auth validation (replaces gh auth status)
# ---------------------------------------------------------------------------


def validate_token(token: str) -> bool:
    """Return True if the token can reach the GitHub API."""
    cp = rest("GET", "/user", token)
    return cp.returncode == 0


def get_authenticated_login(token: str) -> str | None:
    cp = rest("GET", "/user", token)
    if cp.returncode != 0:
        return None
    try:
        return json.loads(cp.stdout).get("login")
    except (json.JSONDecodeError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Token resolution from repo .env files
# ---------------------------------------------------------------------------


def _load_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().rstrip("\r")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


def issue_create(
    repo: str,
    title: str,
    token: str,
    body: str = "",
    labels: list[str] | None = None,
    assignees: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    payload: dict[str, object] = {"title": title, "body": body}
    if labels:
        payload["labels"] = labels
    if assignees:
        payload["assignees"] = assignees
    return rest("POST", f"/repos/{repo}/issues", token, payload)


def issue_list(
    repo: str,
    token: str,
    state: str = "open",
    label: str | None = None,
) -> subprocess.CompletedProcess[str]:
    qs = f"state={state}&per_page=100"
    if label:
        qs += f"&labels={urllib.parse.quote(label, safe='')}"
    return rest_paginated(f"/repos/{repo}/issues?{qs}", token)


def issue_close(repo: str, number: int, token: str) -> subprocess.CompletedProcess[str]:
    return rest("PATCH", f"/repos/{repo}/issues/{number}", token, {"state": "closed"})


def issue_update(
    repo: str,
    number: int,
    token: str,
    title: str | None = None,
    body: str | None = None,
    state: str | None = None,
) -> subprocess.CompletedProcess[str]:
    payload: dict[str, object] = {}
    if title is not None:
        payload["title"] = title
    if body is not None:
        payload["body"] = body
    if state is not None:
        payload["state"] = state
    return rest("PATCH", f"/repos/{repo}/issues/{number}", token, payload)


def issue_comment(
    repo: str, number: int, body: str, token: str
) -> subprocess.CompletedProcess[str]:
    return rest(
        "POST", f"/repos/{repo}/issues/{number}/comments", token, {"body": body}
    )


_GQL_ADD_REACTION = """
mutation($subjectId: ID!, $content: ReactionContent!) {
  addReaction(input: {subjectId: $subjectId, content: $content}) {
    reaction { content }
  }
}
"""


def react_by_node_id(
    node_id: str, content: str, token: str
) -> subprocess.CompletedProcess[str]:
    """Add a reaction to any reactionable GitHub object by its GraphQL node ID."""
    return graphql(_GQL_ADD_REACTION, {"subjectId": node_id, "content": content}, token)


def react(
    repo: str,
    subject: str,
    subject_id: int,
    content: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Add a reaction via REST. subject: 'issue_comment' or 'pull_request_review_comment'."""
    if subject == "issue_comment":
        endpoint = f"/repos/{repo}/issues/comments/{subject_id}/reactions"
    elif subject == "pull_request_review_comment":
        endpoint = f"/repos/{repo}/pulls/comments/{subject_id}/reactions"
    else:
        return _err(f"Use react_by_node_id() for subject: {subject}")
    return rest("POST", endpoint, token, {"content": content})


def issue_label(
    repo: str,
    number: int,
    token: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    effective_remove = list(remove or [])
    if add and any(lbl.startswith("epic:") for lbl in add):
        if "needs-triage" not in effective_remove:
            effective_remove.append("needs-triage")
    if add:
        cp = rest("POST", f"/repos/{repo}/issues/{number}/labels", token, add)
        if cp.returncode not in (0, 200):
            return cp
    for label in effective_remove:
        encoded = urllib.parse.quote(label, safe="")
        cp = rest("DELETE", f"/repos/{repo}/issues/{number}/labels/{encoded}", token)
        if cp.returncode not in (0, 200, 204, 404):
            return cp
    return _ok("{}")


def issue_assign(
    repo: str,
    number: int,
    token: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    if add:
        cp = rest(
            "POST",
            f"/repos/{repo}/issues/{number}/assignees",
            token,
            {"assignees": add},
        )
        if cp.returncode not in (0, 200, 201):
            return cp
    if remove:
        cp = rest(
            "DELETE",
            f"/repos/{repo}/issues/{number}/assignees",
            token,
            {"assignees": remove},
        )
        if cp.returncode not in (0, 200, 204):
            return cp
    return _ok("{}")


_GQL_DELETE_ISSUE = """
mutation($issueId: ID!) {
  deleteIssue(input: {issueId: $issueId}) {
    repository { id }
  }
}
"""

_GQL_ADD_SUB_ISSUE = """
mutation($issueId: ID!, $subIssueId: ID!) {
  addSubIssue(input: {issueId: $issueId, subIssueId: $subIssueId}) {
    issue { id number }
    subIssue { id number }
  }
}
"""

_GQL_ISSUE_NODE_ID = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) { id }
  }
}
"""


def _resolve_issue_node_id(
    owner: str, repo: str, number: int, token: str
) -> str | None:
    cp = graphql(
        _GQL_ISSUE_NODE_ID, {"owner": owner, "repo": repo, "number": number}, token
    )
    if cp.returncode != 0:
        return None
    try:
        return json.loads(cp.stdout).get("repository", {}).get("issue", {}).get("id")
    except (json.JSONDecodeError, AttributeError):
        return None


def issue_delete(
    owner: str,
    repo: str,
    number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Delete an issue. Requires admin access to the repository."""
    node_id = _resolve_issue_node_id(owner, repo, number, token)
    if not node_id:
        return _err(f"Could not resolve node ID for {owner}/{repo}#{number}.")
    cp = graphql(_GQL_DELETE_ISSUE, {"issueId": node_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        if not data.get("deleteIssue"):
            return _err(
                f"deleteIssue returned null for #{number}; GitHub may have rejected the mutation."
            )
        return _ok(json.dumps({"deleted": True, "number": number}))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response from deleteIssue.")


def issue_add_sub_issue(
    owner: str,
    repo: str,
    parent_number: int,
    child_number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Link child_number as a sub-issue of parent_number."""
    parent_id = _resolve_issue_node_id(owner, repo, parent_number, token)
    if not parent_id:
        return _err(f"Could not resolve node ID for parent issue #{parent_number}.")
    child_id = _resolve_issue_node_id(owner, repo, child_number, token)
    if not child_id:
        return _err(f"Could not resolve node ID for child issue #{child_number}.")
    # Call _http directly so we can inspect both `data` and `errors` in the raw
    # response. GitHub returns {"data": {"addSubIssue": null}, "errors": [...]}
    # when the child already has a parent -- graphql() would swallow the error
    # message because `data` is present.
    cp = _http(
        "POST",
        _GITHUB_GRAPHQL,
        token,
        {
            "query": _GQL_ADD_SUB_ISSUE,
            "variables": {"issueId": parent_id, "subIssueId": child_id},
        },
    )
    if cp.returncode != 0:
        return cp
    try:
        raw = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _err("GraphQL response was not valid JSON.")
    errors = raw.get("errors", [])
    result = raw.get("data", {}).get("addSubIssue")
    if not isinstance(result, dict) or "issue" not in result:
        if errors:
            msg = "; ".join(e.get("message", "") for e in errors)
            return _err(msg)
        return _err(
            "addSubIssue returned null or unexpected data; GitHub may have rejected the mutation."
        )
    return _ok(json.dumps(result))


_GQL_ISSUE_PARENT = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) { parent { number } }
  }
}
"""


def issue_sync_hierarchy(
    repo: str,
    token: str,
    apply: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Backfill native parent/child sub-issue links from the epic label convention.

    Groups all issues (open and closed) by every `epic:<slug>` label. Within
    each group, the issue(s) that also carry the bare `epic` label are header
    candidates. Exactly one header resolves the group; zero or multiple are
    reported as ambiguous and skipped. Non-header members are linked under the
    header unless already linked (no-op) or already parented by a different
    issue (conflict, never overwritten automatically). Closed issues are
    included so headers/children that have since been closed are still
    correctly grouped and linked.
    """
    owner, name = repo.split("/", 1)
    cp = issue_list(repo, token, state="all")
    if cp.returncode != 0:
        return cp
    try:
        issues = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _err("issue_list response was not valid JSON.")

    groups: dict[str, list[dict[str, Any]]] = {}
    unaffiliated: list[int] = []
    for issue in issues:
        if issue.get("pull_request"):
            continue
        labels = [
            lbl["name"] if isinstance(lbl, dict) else lbl
            for lbl in issue.get("labels", [])
        ]
        slugs = [lbl.split(":", 1)[1] for lbl in labels if lbl.startswith("epic:")]
        if not slugs:
            unaffiliated.append(issue["number"])
            continue
        for slug in slugs:
            groups.setdefault(slug, []).append(
                {"number": issue["number"], "labels": labels}
            )

    report: dict[str, list[Any]] = {
        "linked": [],
        "already_linked": [],
        "would_link": [],
        "conflict": [],
        "ambiguous": [],
        "unaffiliated": list(unaffiliated),
        "errors": [],
    }

    for slug, members in groups.items():
        headers = [m for m in members if "epic" in m["labels"]]
        if len(headers) != 1:
            report["ambiguous"].append(
                {
                    "slug": slug,
                    "candidates": [m["number"] for m in headers]
                    or [m["number"] for m in members],
                }
            )
            continue
        header_number: int = headers[0]["number"]
        for member in members:
            child_number: int = member["number"]
            if child_number == header_number:
                continue
            parent_cp = graphql(
                _GQL_ISSUE_PARENT,
                {"owner": owner, "repo": name, "number": child_number},
                token,
            )
            if parent_cp.returncode != 0:
                report["errors"].append(
                    {"child": child_number, "message": parent_cp.stderr}
                )
                continue
            try:
                parent_data = (
                    json.loads(parent_cp.stdout)
                    .get("repository", {})
                    .get("issue", {})
                    .get("parent")
                )
            except (json.JSONDecodeError, AttributeError):
                parent_data = None
            if parent_data is None:
                if apply:
                    link_cp = issue_add_sub_issue(
                        owner, name, header_number, child_number, token
                    )
                    if link_cp.returncode != 0:
                        report["errors"].append(
                            {"child": child_number, "message": link_cp.stderr}
                        )
                        continue
                    report["linked"].append(
                        {"epic": header_number, "child": child_number}
                    )
                else:
                    report["would_link"].append(
                        {"epic": header_number, "child": child_number}
                    )
            elif parent_data.get("number") == header_number:
                report["already_linked"].append(
                    {"epic": header_number, "child": child_number}
                )
            else:
                report["conflict"].append(
                    {
                        "epic": header_number,
                        "child": child_number,
                        "current_parent": parent_data.get("number"),
                    }
                )

    return _ok(json.dumps(report))


_GQL_REMOVE_SUB_ISSUE = """
mutation($issueId: ID!, $subIssueId: ID!) {
  removeSubIssue(input: {issueId: $issueId, subIssueId: $subIssueId}) {
    issue { id number }
    subIssue { id number }
  }
}
"""


def issue_remove_sub_issue(
    owner: str,
    repo: str,
    parent_number: int,
    child_number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Remove child_number from its current parent parent_number."""
    parent_id = _resolve_issue_node_id(owner, repo, parent_number, token)
    if not parent_id:
        return _err(f"Could not resolve node ID for parent issue #{parent_number}.")
    child_id = _resolve_issue_node_id(owner, repo, child_number, token)
    if not child_id:
        return _err(f"Could not resolve node ID for child issue #{child_number}.")
    cp = graphql(
        _GQL_REMOVE_SUB_ISSUE,
        {"issueId": parent_id, "subIssueId": child_id},
        token,
    )
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        result = data.get("removeSubIssue")
        if not isinstance(result, dict) or "issue" not in result:
            return _err(
                "removeSubIssue returned null or unexpected data; GitHub may have rejected the mutation."
            )
        return _ok(json.dumps(result))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response from removeSubIssue.")


# ---------------------------------------------------------------------------
# GitHub Projects v2 — views
# ---------------------------------------------------------------------------

_GQL_ALL_PROJECT_FIELDS = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      fields(first: 50) {
        nodes {
          ... on ProjectV2Field { id name dataType }
          ... on ProjectV2SingleSelectField { id name dataType options { id name } }
          ... on ProjectV2IterationField { id name dataType }
        }
      }
    }
  }
}
"""

_GQL_PROJECT_VIEWS = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      views(first: 20) {
        nodes { id name layout }
      }
    }
  }
}
"""


def project_all_fields(
    project_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return all project fields including system fields (Labels, Parent issue, etc.)."""
    cp = graphql(_GQL_ALL_PROJECT_FIELDS, {"projectId": project_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        nodes = data.get("node", {}).get("fields", {}).get("nodes", [])
        fields = [n for n in nodes if isinstance(n, dict) and n.get("id")]
        return _ok(json.dumps({"fields": fields}))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response fetching all project fields.")


def project_views(
    project_id: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return the list of views on a project."""
    cp = graphql(_GQL_PROJECT_VIEWS, {"projectId": project_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        data = json.loads(cp.stdout)
        nodes = data.get("node", {}).get("views", {}).get("nodes", [])
        views = [n for n in nodes if isinstance(n, dict) and n.get("id")]
        return _ok(json.dumps({"views": views}))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response fetching project views.")


# ---------------------------------------------------------------------------
# Repo labels
# ---------------------------------------------------------------------------

STANDARD_LABELS: list[dict[str, str]] = [
    {
        "name": "needs-triage",
        "color": "e4e669",
        "description": "New issue awaiting review",
    },
    {
        "name": "good first issue",
        "color": "7057ff",
        "description": "Good for newcomers",
    },
    {"name": "help wanted", "color": "008672", "description": "Extra attention needed"},
    {
        "name": "breaking change",
        "color": "e98014",
        "description": "Breaking API or behavior change",
    },
    {"name": "documentation", "color": "0075ca", "description": "Documentation only"},
]


def label_list(repo: str, token: str) -> subprocess.CompletedProcess[str]:
    return rest("GET", f"/repos/{repo}/labels?per_page=100", token)


def label_create(
    repo: str,
    name: str,
    color: str,
    token: str,
    description: str = "",
) -> subprocess.CompletedProcess[str]:
    return rest(
        "POST",
        f"/repos/{repo}/labels",
        token,
        {"name": name, "color": color.lstrip("#"), "description": description},
    )


def label_delete(repo: str, name: str, token: str) -> subprocess.CompletedProcess[str]:
    encoded = urllib.parse.quote(name, safe="")
    return rest("DELETE", f"/repos/{repo}/labels/{encoded}", token)


def label_apply_preset(repo: str, token: str) -> subprocess.CompletedProcess[str]:
    cp = label_list(repo, token)
    if cp.returncode not in (0, 200):
        return cp
    try:
        existing = {lbl["name"] for lbl in json.loads(cp.stdout)}
    except (json.JSONDecodeError, KeyError):
        return _err("Failed to parse existing labels.")
    created = []
    for lbl in STANDARD_LABELS:
        if lbl["name"] in existing:
            continue
        cp2 = label_create(repo, lbl["name"], lbl["color"], token, lbl["description"])
        if cp2.returncode not in (0, 200, 201):
            return cp2
        created.append(lbl["name"])
    return _ok(
        json.dumps({"created": created, "skipped": len(STANDARD_LABELS) - len(created)})
    )


# ---------------------------------------------------------------------------
# Pull requests
# ---------------------------------------------------------------------------

_GQL_RESOLVE_THREAD = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""

_GQL_PR_REVIEW_THREADS = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 50, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          comments(first: 50) {
            pageInfo { hasNextPage endCursor }
            nodes {
              databaseId
              author { login }
              body
              reactionGroups {
                content
                reactors { totalCount }
              }
            }
          }
        }
      }
    }
  }
}
"""

_GQL_THREAD_COMMENTS = """
query($threadId: ID!, $after: String) {
  node(id: $threadId) {
    ... on PullRequestReviewThread {
      comments(first: 50, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          databaseId
          author { login }
          body
          reactionGroups {
            content
            reactors { totalCount }
          }
        }
      }
    }
  }
}
"""


def pr_list(repo: str, token: str) -> subprocess.CompletedProcess[str]:
    return rest_paginated(f"/repos/{repo}/pulls?state=open&per_page=100", token)


def pr_view(repo: str, number: int, token: str) -> subprocess.CompletedProcess[str]:
    return rest("GET", f"/repos/{repo}/pulls/{number}", token)


def pr_list_comments(
    repo: str, number: int, token: str
) -> subprocess.CompletedProcess[str]:
    """Return all PR comments: inline review comments and general conversation comments.

    Fetches both the pull request review comments endpoint and the issue comments
    endpoint, merges, and sorts by created_at.
    """
    review_cp = rest_paginated(
        f"/repos/{repo}/pulls/{number}/comments?per_page=100", token
    )
    if review_cp.returncode != 0:
        return review_cp
    issue_cp = rest_paginated(
        f"/repos/{repo}/issues/{number}/comments?per_page=100", token
    )
    if issue_cp.returncode != 0:
        return issue_cp
    all_comments = json.loads(review_cp.stdout) + json.loads(issue_cp.stdout)
    all_comments.sort(key=lambda c: c.get("created_at", ""))
    return _ok(json.dumps(all_comments))


def pr_comment(
    repo: str,
    number: int,
    body: str,
    token: str,
    reply_to: int | None = None,
) -> subprocess.CompletedProcess[str]:
    if reply_to is not None:
        # Reply to an existing inline review comment
        return rest(
            "POST",
            f"/repos/{repo}/pulls/{number}/comments/{reply_to}/replies",
            token,
            {"body": body},
        )
    # Regular PR timeline comment (visible in the conversation tab)
    return rest(
        "POST", f"/repos/{repo}/issues/{number}/comments", token, {"body": body}
    )


def pr_review_threads(
    owner: str, repo: str, number: int, token: str
) -> subprocess.CompletedProcess[str]:
    return graphql(
        _GQL_PR_REVIEW_THREADS,
        {"owner": owner, "repo": repo, "number": number},
        token,
    )


def pr_resolve_thread(thread_id: str, token: str) -> subprocess.CompletedProcess[str]:
    cp = graphql(_GQL_RESOLVE_THREAD, {"threadId": thread_id}, token)
    if cp.returncode != 0:
        return cp
    try:
        thread = json.loads(cp.stdout).get("resolveReviewThread", {}).get("thread", {})
        return _ok(json.dumps(thread))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response resolving thread.")


_SOP_REPLY_RE = re.compile(r"\bfixed in\s+[0-9a-f]{7,40}\b", re.IGNORECASE)


def _fetch_remaining_thread_comments(
    thread_id: str, after: str | None, token: str
) -> list[dict] | None:
    """Fetch any comment pages beyond the first 50 for one review thread.

    Returns None on a GraphQL or parsing error so the caller can propagate
    the failure instead of silently treating a partial fetch as complete.
    """
    comments: list[dict] = []
    while True:
        cp = graphql(
            _GQL_THREAD_COMMENTS, {"threadId": thread_id, "after": after}, token
        )
        if cp.returncode != 0:
            return None
        try:
            data = json.loads(cp.stdout)
            page = data["node"]["comments"]
            comments.extend(page.get("nodes", []))
            page_info = page.get("pageInfo", {})
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
    return comments


def pr_check_sop(
    owner: str, repo: str, number: int, token: str
) -> subprocess.CompletedProcess[str]:
    """Check each review thread on a PR for SOP compliance: replied, resolved, reacted +1."""
    all_threads: list[Any] = []
    cursor: str | None = None

    while True:
        variables: dict[str, object] = {
            "owner": owner,
            "repo": repo,
            "number": number,
            "after": cursor,
        }
        cp = graphql(_GQL_PR_REVIEW_THREADS, variables, token)
        if cp.returncode != 0:
            return cp
        try:
            data = json.loads(cp.stdout)
            review_threads = (
                data.get("repository", {})
                .get("pullRequest", {})
                .get("reviewThreads", {})
            )
            all_threads.extend(review_threads.get("nodes", []))
            page_info = review_threads.get("pageInfo", {})
        except (json.JSONDecodeError, AttributeError):
            return _err("Unexpected response from GitHub.")

        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    report = []
    for thread in all_threads:
        thread_id = thread.get("id", "")
        is_resolved = bool(thread.get("isResolved", False))
        comments_conn = thread.get("comments", {})
        comments = comments_conn.get("nodes", [])
        # A thread's own comments connection can in principle exceed one
        # page too, same as the outer reviewThreads connection -- fetch
        # whatever's left instead of silently missing a reply that lands
        # past the first 50 comments (see #263 follow-up review on #307).
        if comments_conn.get("pageInfo", {}).get("hasNextPage"):
            extra = _fetch_remaining_thread_comments(
                thread_id, comments_conn["pageInfo"].get("endCursor"), token
            )
            if extra is None:
                return _err(f"Failed to paginate comments for thread {thread_id}.")
            comments = comments + extra
        first_comment = comments[0] if comments else {}
        first_comment_id = first_comment.get("databaseId")
        # reactionGroups gives an aggregate count per reaction type in one
        # shot -- no pagination needed, unlike the raw `reactions` connection
        # this replaced (see #303).
        reaction_groups = first_comment.get("reactionGroups", [])
        has_plus_one = any(
            g.get("content") == "THUMBS_UP"
            and g.get("reactors", {}).get("totalCount", 0) > 0
            for g in reaction_groups
        )

        # A reply only satisfies the SOP if it matches the prescribed reply
        # form, "Fixed in <hash>. <sentence>." (AGENTS.md Review thread SOP
        # step 2). Matches validate-pr-sop.yml's enforcement exactly.
        # Author-based discrimination was already proven wrong (a repo owner
        # reviewing and then fixing their own PR shares a login with the
        # thread opener), "any second comment" wrongly counted a reviewer
        # follow-up or bot comment as a completed reply (#263), and a bare
        # unanchored hash pattern false-positives on ordinary hex-letter
        # words like "defaced" (follow-up review on #307).
        has_reply = any(_SOP_REPLY_RE.search(c.get("body") or "") for c in comments[1:])

        missing = []
        if not has_reply:
            missing.append("reply")
        if not is_resolved:
            missing.append("resolved")
        if not has_plus_one:
            missing.append("reaction(+1)")

        report.append(
            {
                "thread_id": thread_id,
                "first_comment_id": first_comment_id,
                "is_resolved": is_resolved,
                "has_reply": has_reply,
                "has_plus_one": has_plus_one,
                "compliant": not missing,
                "missing": missing,
            }
        )

    return _ok(json.dumps(report))


def pr_create(
    repo: str,
    title: str,
    body: str,
    head: str,
    base: str,
    token: str,
    draft: bool = False,
) -> subprocess.CompletedProcess[str]:
    payload: dict[str, object] = {
        "title": title,
        "body": body,
        "head": head,
        "base": base,
        "draft": draft,
    }
    return rest("POST", f"/repos/{repo}/pulls", token, payload)


def pr_update(
    repo: str,
    pr_number: int,
    token: str,
    title: str | None = None,
    body: str | None = None,
    state: str | None = None,
) -> subprocess.CompletedProcess[str]:
    payload: dict[str, object] = {}
    if title is not None:
        payload["title"] = title
    if body is not None:
        payload["body"] = body
    if state is not None:
        payload["state"] = state
    return rest("PATCH", f"/repos/{repo}/pulls/{pr_number}", token, payload)


def branch_get_sha(repo: str, branch: str, token: str) -> str | None:
    """Return the HEAD SHA of a branch, or None if not found."""
    encoded = urllib.parse.quote(branch, safe="/")
    cp = rest("GET", f"/repos/{repo}/git/refs/heads/{encoded}", token)
    if cp.returncode != 0:
        return None
    try:
        data = json.loads(cp.stdout)
        # API returns a list when using prefix match; exact name is first entry
        entry = data[0] if isinstance(data, list) else data
        return entry.get("object", {}).get("sha")
    except (json.JSONDecodeError, IndexError, AttributeError):
        return None


def branch_create(
    repo: str,
    name: str,
    token: str,
    base: str = "main",
) -> subprocess.CompletedProcess[str]:
    sha = branch_get_sha(repo, base, token)
    if not sha:
        return _err(f"Could not resolve SHA for base branch '{base}'.")
    return rest(
        "POST",
        f"/repos/{repo}/git/refs",
        token,
        {"ref": f"refs/heads/{name}", "sha": sha},
    )


def branch_delete(
    repo: str,
    name: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    encoded = urllib.parse.quote(name, safe="/")
    return rest("DELETE", f"/repos/{repo}/git/refs/heads/{encoded}", token)


def branch_rename(
    repo: str,
    name: str,
    new_name: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Rename a branch via GitHub's dedicated rename endpoint.

    WARNING: despite GitHub's docs describing this endpoint as PR-preserving,
    observed behavior against a real repo with an open PR was that renaming
    the PR's head branch closed the PR (unmerged) instead of updating its
    head ref. Verified on a branch with no PR attached before this was
    known, which is why the gap wasn't caught earlier -- see
    blairg23/toolshed#85/#89/#93 for what happened. Root cause (repo
    ruleset interaction vs. universal API behavior) not yet confirmed.

    Treat any branch passed here as being AT RISK of having its open PR
    closed. If continuity matters, close/reopen risk aside, prefer opening
    a fresh PR from the renamed branch and linking the old one, rather than
    assuming the existing PR survives.
    """
    encoded = urllib.parse.quote(name, safe="/")
    return rest(
        "POST",
        f"/repos/{repo}/branches/{encoded}/rename",
        token,
        {"new_name": new_name},
    )


def pr_merge(
    repo: str,
    pr_number: int,
    token: str,
    method: str = "squash",
    sha: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """PUT /pulls/N/merge. With `sha`, GitHub refuses (409) if the head moved."""
    body: dict[str, str] = {"merge_method": method}
    if sha:
        body["sha"] = sha
    return rest(
        "PUT",
        f"/repos/{repo}/pulls/{pr_number}/merge",
        token,
        body,
    )


def pr_checks(
    repo: str,
    pr_number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return check-run statuses for a PR's head commit."""
    cp = rest("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if cp.returncode != 0:
        return cp
    try:
        sha = json.loads(cp.stdout)["head"]["sha"]
    except (json.JSONDecodeError, KeyError):
        return _err("Could not extract head SHA from PR.")
    return commit_checks(repo, sha, token)


def commit_checks(
    repo: str,
    sha: str,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Latest check run per name at one commit (Actions runs on a Checks 403,
    except where checks_read_token_env names a token: that reads them and a 403
    refuses, #440). More than one page refuses."""
    cp2 = checks_rest(
        repo, f"/repos/{repo}/commits/{sha}/check-runs?per_page=100", token
    )
    if cp2.returncode == 403 and not uses_checks_read_token(repo):
        # Fine-grained tokens without Checks:read get 403 here but can still read
        # Actions runs (RS#425). App check runs (e.g. rook-approved) are not in that view.
        print(
            "note: check-runs returned 403 (token lacks Checks:read); "
            "showing GitHub Actions workflow runs for the head commit instead.",
            file=sys.stderr,
        )
        return _actions_runs_as_checks(repo, sha, token)
    if cp2.returncode != 0:
        return cp2
    try:
        payload = json.loads(cp2.stdout)
        items = payload.get("check_runs", []) if isinstance(payload, dict) else payload
        total = payload.get("total_count") if isinstance(payload, dict) else None
        if isinstance(total, int) and total > len(items):
            # One page only: refuse rather than judge a partial list (Rook, #439).
            return _err(
                f"{total} check runs at {sha[:12]}, more than one page of "
                f"{len(items)}; can't confirm every check's latest run."
            )
        # Deduplicate by name, keeping latest by id
        seen: dict[str, dict[str, object]] = {}
        for run in items:
            n = str(run.get("name", ""))
            run_id = run.get("id", 0)
            seen_id = seen[n].get("id", 0) if n in seen else 0
            if n not in seen or (
                isinstance(run_id, int)
                and isinstance(seen_id, int)
                and run_id > seen_id
            ):
                seen[n] = run
        return _ok(json.dumps(list(seen.values())))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response from check-runs API.")


def _actions_runs_as_checks(
    repo: str, sha: str, token: str
) -> subprocess.CompletedProcess[str]:
    """Actions workflow runs at `sha`, shaped like check runs (latest per workflow name).

    Reads every page (like ``pr_rerun``): after many re-runs of one workflow, another
    workflow's newest run can sit past page 1, and a truncated list could report
    "all passed". Fails closed if the runs don't fit in ``_MAX_RUN_PAGES`` pages.
    """
    items: list[object] = []
    complete = False
    for page in range(1, _MAX_RUN_PAGES + 1):
        cp = rest(
            "GET",
            f"/repos/{repo}/actions/runs?head_sha={sha}"
            f"&per_page={_RUNS_PER_PAGE}&page={page}",
            token,
        )
        if cp.returncode != 0:
            return cp
        try:
            payload = json.loads(cp.stdout)
        except json.JSONDecodeError:
            return _err("Unexpected response from actions/runs API.")
        batch = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            return _err("Unexpected response from actions/runs API.")
        items.extend(batch)
        total = payload.get("total_count")
        if len(batch) < _RUNS_PER_PAGE or (
            isinstance(total, int) and len(items) >= total
        ):
            complete = True
            break
    if not complete:
        return _err(
            f"More than {_MAX_RUN_PAGES * _RUNS_PER_PAGE} Actions runs at {sha[:12]}; "
            "can't confirm every workflow's latest run."
        )
    try:
        seen: dict[str, dict[str, object]] = {}
        for run in items:
            if not isinstance(run, dict) or run.get("head_sha") not in (None, sha):
                continue
            n = str(run.get("name", ""))
            run_id = run.get("id", 0)
            seen_id = seen[n].get("id", 0) if n in seen else 0
            if n not in seen or (
                isinstance(run_id, int)
                and isinstance(seen_id, int)
                and run_id > seen_id
            ):
                seen[n] = {
                    "id": run_id,
                    "name": n,
                    "status": run.get("status"),
                    "conclusion": run.get("conclusion"),
                    "html_url": run.get("html_url"),
                    "source": "actions",
                }
        return _ok(json.dumps(list(seen.values())))
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response from actions/runs API.")


def pr_wait(
    repo: str,
    pr_number: int,
    token: str,
    interval: int = 30,
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    """Poll PR checks until all pass or any fail.

    Returns:
        returncode 0  -- all checks green
        returncode 1  -- one or more checks failed
        returncode 2  -- timed out before a conclusion
    """
    import time

    elapsed = 0
    while elapsed < timeout:
        cp = pr_checks(repo, pr_number, token)
        if cp.returncode != 0:
            return cp

        try:
            runs = json.loads(cp.stdout)
        except (json.JSONDecodeError, ValueError):
            return _err("Unexpected response from check-runs API.")

        if not runs:
            print(f"  [{elapsed}s] No checks found yet, waiting...")
        else:
            statuses = {r.get("status") for r in runs}
            conclusions = {
                r.get("conclusion") for r in runs if r.get("status") == "completed"
            }

            failed = {
                c
                for c in conclusions
                if c not in (None, "success", "skipped", "neutral")
            }
            pending = statuses - {"completed"}

            names = ", ".join(r.get("name", "?") for r in runs)
            print(
                f"  [{elapsed}s] {len(runs)} check(s): pending={len(pending)} failed={len(failed)} -- {names}"
            )

            if failed:
                return subprocess.CompletedProcess(
                    args=[],
                    returncode=1,
                    stdout="",
                    stderr=f"Checks failed: {', '.join(str(f) for f in failed)}",
                )
            if not pending:
                return _ok("All checks passed.")

        time.sleep(interval)
        elapsed += interval

    return subprocess.CompletedProcess(
        args=[],
        returncode=2,
        stdout="",
        stderr=f"Timed out after {timeout}s waiting for checks to complete.",
    )


def pr_annotations(
    repo: str,
    pr_number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return check-run annotations for a PR, grouped by check run name."""
    cp = rest("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if cp.returncode != 0:
        return cp
    try:
        sha = json.loads(cp.stdout)["head"]["sha"]
    except (json.JSONDecodeError, KeyError):
        return _err("Could not extract head SHA from PR.")
    cp2 = checks_rest(
        repo, f"/repos/{repo}/commits/{sha}/check-runs?per_page=100", token
    )
    if cp2.returncode != 0:
        return cp2
    try:
        payload = json.loads(cp2.stdout)
        runs = payload.get("check_runs", []) if isinstance(payload, dict) else payload
    except (json.JSONDecodeError, AttributeError):
        return _err("Unexpected response from check-runs API.")
    # Deduplicate by name, keeping latest
    seen: dict[str, dict[str, object]] = {}
    for run in runs:
        n = str(run.get("name", ""))
        run_id = run.get("id", 0)
        seen_id = seen[n].get("id", 0) if n in seen else 0
        if n not in seen or (
            isinstance(run_id, int) and isinstance(seen_id, int) and run_id > seen_id
        ):
            seen[n] = run
    results: list[dict[str, object]] = []
    for run in seen.values():
        run_id = run.get("id")
        cp3 = rest_paginated(
            f"/repos/{repo}/check-runs/{run_id}/annotations?per_page=100",
            _checks_token_for(repo, token),
        )
        if cp3.returncode != 0:
            continue
        try:
            annotations = json.loads(cp3.stdout)
        except json.JSONDecodeError:
            continue
        for ann in annotations:
            results.append(
                {
                    "check_run": run.get("name"),
                    "annotation_level": ann.get("annotation_level"),
                    "path": ann.get("path"),
                    "start_line": ann.get("start_line"),
                    "message": ann.get("message"),
                }
            )
    return _ok(json.dumps(results))


# Paging for the workflow-runs list of one head SHA (10 pages = 1000 runs).
_RUNS_PER_PAGE = 100
_MAX_RUN_PAGES = 10

# Workflow-run conclusions that `rerun-failed-jobs` can act on.
_RERUNNABLE_FAILED_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "startup_failure"}
)


def _select_runs_to_rerun(
    runs: list[dict[str, Any]], failed_only: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pick which workflow runs on one commit to re-run.

    Every review reply, push or manual trigger starts another run of the same
    workflow on the same head SHA, each in its own check suite.

    With ``failed_only``, runs are grouped by check suite, because GitHub counts
    every check suite on the head commit for required status checks: an older
    failed suite still blocks the merge even when a newer run of the same
    workflow passed (#413). Each suite whose newest attempt failed is re-run.

    Without ``failed_only``, only the newest run per workflow is re-run (highest
    run_number, then id); older runs are skipped as superseded.

    A run that has not completed cannot be re-run yet. Returns
    ``(selected, skipped)``; each skipped run carries a ``reason``.
    """

    def rank(run: dict[str, Any]) -> tuple[int, int, int]:
        return (
            run.get("run_number") or 0,
            run.get("run_attempt") or 0,
            run.get("id") or 0,
        )

    def group_key(run: dict[str, Any]) -> object:
        if failed_only:
            return ("suite", run.get("check_suite_id") or run.get("id"))
        return ("workflow", run.get("workflow_id") or run.get("name") or run.get("id"))

    newest: dict[object, int] = {}
    for index, run in enumerate(runs):
        key = group_key(run)
        best = newest.get(key)
        if best is None or rank(run) > rank(runs[best]):
            newest[key] = index
    newest_indexes = set(newest.values())

    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for index, run in enumerate(runs):
        if index not in newest_indexes:
            reason = "superseded"
        elif run.get("status", "completed") != "completed":
            reason = "in progress"
        elif (
            failed_only and run.get("conclusion") not in _RERUNNABLE_FAILED_CONCLUSIONS
        ):
            reason = "not failed"
        else:
            selected.append(run)
            continue
        skipped.append({"id": run.get("id"), "name": run.get("name"), "reason": reason})
    return selected, skipped


def pr_rerun(
    repo: str,
    pr_number: int,
    token: str,
    failed_only: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Re-run workflow runs on a PR's head commit.

    Without ``failed_only``, the newest run of each workflow is re-run. With
    ``failed_only``, every check suite whose newest attempt failed is re-run
    (failed jobs only), since GitHub counts each suite for required checks.
    Still-running runs are never re-run.
    """
    cp = rest("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if cp.returncode != 0:
        return cp
    try:
        sha = json.loads(cp.stdout)["head"]["sha"]
    except (json.JSONDecodeError, KeyError):
        return _err("Could not extract head SHA from PR.")
    # The runs list is paginated and newest-first. Every page is needed: after many
    # check-sop re-runs, another workflow's newest run can sit past the first page.
    runs: list[dict[str, Any]] = []
    for page in range(1, _MAX_RUN_PAGES + 1):
        cp2 = rest(
            "GET",
            f"/repos/{repo}/actions/runs?head_sha={sha}"
            f"&per_page={_RUNS_PER_PAGE}&page={page}",
            token,
        )
        if cp2.returncode != 0:
            return cp2
        try:
            payload = json.loads(cp2.stdout)
            batch = payload.get("workflow_runs", [])
        except (json.JSONDecodeError, AttributeError):
            return _err("Unexpected response from actions/runs API.")
        runs.extend(batch)
        total = payload.get("total_count")
        if len(batch) < _RUNS_PER_PAGE or (
            isinstance(total, int) and len(runs) >= total
        ):
            break
    if not runs:
        return _err(f"No workflow runs found for PR #{pr_number}.")
    selected, skipped = _select_runs_to_rerun(runs, failed_only)
    suffix = "rerun-failed-jobs" if failed_only else "rerun"
    triggered: list[int] = []
    errors: list[str] = []
    for run in selected:
        run_id = run["id"]
        cp3 = rest("POST", f"/repos/{repo}/actions/runs/{run_id}/{suffix}", token, {})
        if cp3.returncode in (0, 201):
            triggered.append(run_id)
        else:
            errors.append(f"run {run_id}: {cp3.stderr.strip()}")
    return _ok(
        json.dumps({"triggered": triggered, "errors": errors, "skipped": skipped})
    )


def pr_reviews(
    repo: str,
    pr_number: int,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Return submitted reviews for a PR (reviewer login, state, submitted_at, commit_id, body)."""
    cp = rest_paginated(f"/repos/{repo}/pulls/{pr_number}/reviews?per_page=100", token)
    if cp.returncode != 0:
        return cp
    try:
        reviews = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _err("Unexpected response from reviews API.")
    items = [
        {
            "id": r.get("id"),
            "user": r.get("user", {}).get("login", ""),
            "state": r.get("state", ""),
            "submitted_at": r.get("submitted_at", ""),
            "commit_id": r.get("commit_id"),
            "body": r.get("body", ""),
        }
        for r in reviews
        if isinstance(r, dict)
    ]
    return _ok(json.dumps(items))


def pr_request_reviewer(
    repo: str,
    pr_number: int,
    token: str,
    reviewers: list[str],
) -> subprocess.CompletedProcess[str]:
    """Request one or more reviewers on an open pull request."""
    return rest(
        "POST",
        f"/repos/{repo}/pulls/{pr_number}/requested_reviewers",
        token,
        {"reviewers": reviewers},
    )


# ---------------------------------------------------------------------------
# Commit statuses (#381). A commit status is NOT a check run: a required check
# pinned to an App's integration_id ignores statuses, whoever posts them.
# ---------------------------------------------------------------------------

COMMIT_STATUS_STATES: tuple[str, ...] = ("success", "failure", "pending", "error")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,39}$")


def is_full_sha(value: str) -> bool:
    return bool(_FULL_SHA_RE.match(value))


def is_short_sha(value: str) -> bool:
    return bool(_SHORT_SHA_RE.match(value))


def commit_status_payload(
    state: str,
    context: str,
    description: str | None = None,
    target_url: str | None = None,
) -> dict[str, str]:
    """Build the JSON body for POST /repos/{repo}/statuses/{sha}."""
    if state not in COMMIT_STATUS_STATES:
        raise ValueError(
            f"state must be one of {', '.join(COMMIT_STATUS_STATES)}, got {state!r}"
        )
    if not context.strip():
        raise ValueError("context must not be empty")
    payload = {"state": state, "context": context}
    if description is not None:
        payload["description"] = description
    if target_url is not None:
        payload["target_url"] = target_url
    return payload


def commit_status_endpoint(repo: str, sha: str) -> str:
    return f"/repos/{repo}/statuses/{sha}"


def commit_resolve_sha(
    repo: str, ref: str, token: str
) -> subprocess.CompletedProcess[str]:
    """GET /repos/{repo}/commits/{ref}; stdout is the full 40-char SHA."""
    encoded = urllib.parse.quote(ref, safe="")
    cp = rest("GET", f"/repos/{repo}/commits/{encoded}", token)
    if cp.returncode != 0:
        return cp
    try:
        sha = json.loads(cp.stdout).get("sha")
    except (json.JSONDecodeError, AttributeError):
        sha = None
    if not isinstance(sha, str) or not is_full_sha(sha):
        return _err(f"Unexpected commit response for {ref!r} in {repo}.")
    return _ok(sha.lower())


def commit_status_create(
    repo: str, sha: str, token: str, payload: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """POST a commit status. Statuses never satisfy an App-pinned check."""
    return rest("POST", commit_status_endpoint(repo, sha), token, payload)


def http_error_reason(cp: subprocess.CompletedProcess[str], fallback: str) -> str:
    """One-line reason for a failed rest() call: 'HTTP 422: message'."""
    raw = (cp.stderr or cp.stdout or "").strip()
    message = raw
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
        message = parsed["message"]
        errors = parsed.get("errors")
        if isinstance(errors, list):
            details = [
                str(e.get("message") or e.get("code") or "")
                for e in errors
                if isinstance(e, dict)
            ]
            details = [d for d in details if d]
            if details:
                message = f"{message} ({'; '.join(details)})"
    message = " ".join(message.split()) or fallback
    if cp.returncode > 1:
        return f"HTTP {cp.returncode}: {message}"
    return message


def token_from_repo(repo_dir: Path, owner: str | None = None) -> str | None:
    """Resolve a GH token (RS#365 order).

    1. ``GH_TOKEN`` set by the caller (not one seeded from a .env file).
    2. The owner's own token: ``GH_TOKEN_<OWNER>`` / ``GITHUB_TOKEN_<OWNER>``.
    3. Anything else in the environment or the repo/cwd ``.env`` files.
    """
    real_env = {k: v for k, v in os.environ.items() if k not in DOTENV_SEEDED_KEYS}
    first = resolve_token(
        {
            k: real_env[k]
            for k in ("GH_TOKEN", *owner_token_keys(owner))
            if k in real_env
        },
        owner=owner,
    )
    from .readonly_guard import check_resolved

    if first:
        check_resolved(first)
        return first
    env = dict(os.environ)
    for env_file in (repo_dir / ".env", Path.cwd() / ".env"):
        for k, v in _load_env_file(env_file).items():
            env.setdefault(k, v)
    token = resolve_token(env, owner=owner)
    check_resolved(token)
    return token
