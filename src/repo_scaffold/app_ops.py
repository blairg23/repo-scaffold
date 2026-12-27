"""Read-only view of a GitHub App's permissions and events (#444).

`GET /apps/{app_slug}` works with a fine-grained PAT and needs no permission
(docs checked 2026-12-27):
https://docs.github.com/en/rest/apps/apps#get-an-app
https://docs.github.com/en/rest/authentication/endpoints-available-for-fine-grained-personal-access-tokens

It shows the App's own requested permissions, not what one installation
granted (that needs an App JWT or installation token, which we don't hold).
"""

from __future__ import annotations

import json
import re
import subprocess

from . import github_api

# GitHub App slugs are lowercase letters, digits and hyphens.
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?$")

FIELDS = ("id", "slug", "name", "owner", "html_url", "permissions", "events")


def _ok(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _err(stderr: str, returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=stderr
    )


def scrub(text: str, token: str | None) -> str:
    """One line, token removed, capped."""
    line = " ".join((text or "").split())
    if token:
        line = line.replace(token, "***")
    return line[:300]


def _reason(raw: str, status: int, token: str | None) -> str:
    message = ""
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            message = str(body.get("message") or "")
    except (json.JSONDecodeError, TypeError):
        message = raw
    hint = ""
    if status == 404:
        hint = " (no such App, or a private App this token cannot see)"
    return scrub(f"HTTP {status}: {message}{hint}", token)


def trim(app: dict[str, object]) -> dict[str, object]:
    """Only the fields we show; permissions and events sorted."""
    owner = app.get("owner")
    perms = app.get("permissions")
    events = app.get("events")
    return {
        "id": app.get("id"),
        "slug": app.get("slug"),
        "name": app.get("name"),
        "owner": owner.get("login") if isinstance(owner, dict) else None,
        "html_url": app.get("html_url"),
        "permissions": (
            {str(k): str(v) for k, v in sorted(perms.items())}
            if isinstance(perms, dict)
            else {}
        ),
        "events": sorted(str(e) for e in events) if isinstance(events, list) else [],
    }


def app_show(
    slug: str, token: str, expect_id: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Trimmed App JSON on stdout, or a one-line scrubbed reason on stderr.

    returncode: 0 ok, 2 bad slug, 1 anything else (API error, bad body, id
    mismatch).
    """
    if not SLUG_RE.match(slug or ""):
        return _err(f"invalid App slug: {slug!r} (expected [a-z0-9-])", returncode=2)
    cp = github_api.rest("GET", f"/apps/{slug}", token)
    if cp.returncode != 0:
        status = cp.returncode if cp.returncode >= 100 else 0
        if status:
            return _err(_reason(cp.stderr, status, token))
        return _err(scrub(f"request failed: {cp.stderr}", token))
    try:
        app = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _err("GitHub returned a non-JSON body for the App")
    if not isinstance(app, dict) or not isinstance(app.get("id"), int):
        return _err("GitHub returned an App without an integer id")
    if app.get("slug") != slug:
        return _err(
            scrub(f"slug mismatch: asked {slug}, got {app.get('slug')!r}", token)
        )
    if expect_id is not None and app["id"] != expect_id:
        return _err(f"App id mismatch: {slug} is {app['id']}, expected {expect_id}")
    return _ok(json.dumps(trim(app), indent=2))


def format_text(data: dict[str, object]) -> str:
    lines = [
        f"{data['slug']} (id {data['id']}, owner {data['owner']})",
        f"name: {data['name']}",
        f"url: {data['html_url']}",
        "permissions:",
    ]
    perms = data.get("permissions") or {}
    assert isinstance(perms, dict)
    lines += [f"  {k}: {v}" for k, v in perms.items()] or ["  (none)"]
    events = data.get("events") or []
    assert isinstance(events, list)
    lines.append("events: " + (", ".join(events) if events else "(none)"))
    return "\n".join(lines)
