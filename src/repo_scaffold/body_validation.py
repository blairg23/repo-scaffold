"""Client-side issue/PR body validation against the target repo's templates (#359).

``rs issue create``, ``rs issue update``, ``rs pr create`` and ``rs pr update``
check the body BEFORE any write call to GitHub. A body that would fail the
repo's templates is refused with exit code 2 and the list of what is missing,
so a malformed ticket or PR never reaches GitHub. The validate-issue /
validate-pr Actions stay as the server-side backstop.

Rules, per template:

* every ``## `` heading in the template must appear in the body as a ``## ``
  heading (emoji and punctuation are ignored when comparing),
* the headings must appear in template order,
* when the template has an "Acceptance Criteria" section, the body's section
  must contain at least one non-empty checkbox item,
* every literal heading the repo's validate-issue.yml / validate-pr.yml
  Action checks (its ``const required = [...]`` list) must appear verbatim,
  so a body that passes here also passes the Action.

Template lookup reads the target repo via the contents API (read-only GETs).
If the repo has no markdown templates, or they cannot be read, RS's bundled
templates and workflows are used instead.

The only bypass is ``--skip-template-check --reason "..."``; the reason must be
non-empty and is appended to the body so the bypass is visible on GitHub.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from . import github_api

TEMPLATE_ROOT = Path(__file__).resolve().parent / "templates" / "github"

REFUSAL_EXIT_CODE = 2

_ISSUE_TEMPLATE_DIR = ".github/ISSUE_TEMPLATE"
_ISSUE_WORKFLOW = ".github/workflows/validate-issue.yml"
_PR_WORKFLOW = ".github/workflows/validate-pr.yml"
_PR_TEMPLATE_NAME = "pull_request_template.md"
# GitHub looks for the PR template in these directories (root, .github, docs),
# plus a PULL_REQUEST_TEMPLATE/ directory for multiple templates.
_PR_TEMPLATE_DIRS = (".github", "", "docs")

_HEADING_RE = re.compile(r"^##(?!#)[ \t]+(.*)$")
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)")


def _strip_comments(text: str) -> str:
    """Remove ``<!-- ... -->`` comments in linear time.

    An unclosed comment runs to the end of the text (as in HTML). A regex
    with ``.*?`` is quadratic on unclosed comments (Rook, #385).
    """
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(out)


# [ \t] not \s: \s crosses newlines and made blank-line runs quadratic (#385).
_CHECKBOX_RE = re.compile(r"^[ \t]*[-*+][ \t]+\[[ xX]\][ \t]+\S", re.MULTILINE)
# Start of `required = [`; the list body is scanned without regex (#385).
_REQUIRED_START_RE = re.compile(r"required\s*=\s*\[")


class TemplateFetchError(RuntimeError):
    """The repo's template files exist-or-not could not be determined."""


@dataclass
class Template:
    path: str
    text: str

    @property
    def name(self) -> str:
        return Path(self.path).stem.lower()


@dataclass
class TemplateSet:
    kind: str  # "issue" or "pr"
    repo: str
    source: str  # "repo" or "bundled"
    templates: list[Template]
    server_required: list[str] = field(default_factory=list)
    note: str | None = None


@dataclass
class BodyCheck:
    template: Template
    missing: list[str] = field(default_factory=list)
    misordered: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.misordered or self.problems)

    @property
    def score(self) -> int:
        return len(self.missing) + len(self.misordered) + len(self.problems)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def normalize_heading(text: str) -> str:
    """Lower-case heading text with emoji, symbols and variation selectors removed."""
    kept: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N")) or ch.isspace() or ch in "/&:-+.":
            kept.append(ch)
        # So/Sk/Mn/Cf (emoji, modifiers, VS16, ZWJ) and other punctuation drop out
    return " ".join("".join(kept).split()).strip(" :-").lower()


def _strip_front_matter(text: str) -> str:
    if text.startswith("---"):
        lines = text.splitlines()
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return "\n".join(lines[idx + 1 :])
    return text


def _heading_lines(text: str) -> list[tuple[int, str]]:
    """Return (line index, raw heading text) for each level-2 heading outside code fences."""
    out: list[tuple[int, str]] = []
    in_fence = False
    for idx, line in enumerate(text.splitlines()):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(line)
        if m:
            # Trim closing #s and spaces in Python, not in the regex
            # (the old lazy-group pattern was cubic, Rook #385).
            head = m.group(1).rstrip(" \t").rstrip("#").rstrip(" \t")
            if head:
                out.append((idx, head))
    return out


def template_headings(template_text: str) -> list[str]:
    """Required ``## `` headings of a template, in order (raw text)."""
    text = _strip_comments(_strip_front_matter(template_text))
    return [h for _, h in _heading_lines(text)]


def _scan_quoted(text: str) -> list[str]:
    """Return the contents of "..." / '...' strings in ``text``, in linear time.

    Backslash escapes the next character. An unterminated string is dropped.
    Replaces a regex that went quadratic on long backslash runs (Rook, #385).
    """
    found: list[str] = []
    i, n = 0, len(text)
    while i < n:
        q = text[i]
        if q not in "\"'":
            i += 1
            continue
        j = i + 1
        buf: list[str] = []
        closed = False
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n:
                buf.append(text[j : j + 2])
                j += 2
                continue
            if ch == q:
                closed = True
                break
            buf.append(ch)
            j += 1
        if not closed:
            break
        found.append("".join(buf))
        i = j + 1
    return found


def parse_server_required(workflow_text: str) -> list[str]:
    """Extract the literal headings a validate-*.yml Action requires."""
    m = _REQUIRED_START_RE.search(workflow_text)
    if not m:
        return []
    end = workflow_text.find("]", m.end())
    if end == -1:
        return []
    return [v for v in _scan_quoted(workflow_text[m.end() : end]) if v]


def _section_text(body_lines: list[str], start: int, heading_idx: list[int]) -> str:
    later = [i for i in heading_idx if i > start]
    end = later[0] if later else len(body_lines)
    return "\n".join(body_lines[start + 1 : end])


def check_body(body: str, template: Template) -> BodyCheck:
    """Check ``body`` against ``template``.

    HTML comments are removed first, so a heading or checkbox that only
    exists inside ``<!-- ... -->`` does not count (Rook, #385).
    """
    return _check_visible(_strip_comments(body), template)


def _check_visible(body: str, template: Template) -> BodyCheck:
    """``check_body`` on a body whose HTML comments are already removed."""
    result = BodyCheck(template=template)
    required = template_headings(template.text)
    body_lines = body.splitlines()
    body_heads = _heading_lines(body)
    positions: dict[str, int] = {}
    for idx, raw in body_heads:
        positions.setdefault(normalize_heading(raw), idx)

    last_pos = -1
    last_name = ""
    for raw in required:
        key = normalize_heading(raw)
        pos = positions.get(key)
        if pos is None:
            result.missing.append(f"## {raw}")
            continue
        if pos < last_pos:
            result.misordered.append(f"## {raw} (must come after ## {last_name})")
        else:
            last_pos, last_name = pos, raw

        if "acceptance criteria" in key:
            section = _section_text(body_lines, pos, [i for i, _ in body_heads])
            if not _CHECKBOX_RE.search(section):
                result.problems.append(
                    f"## {raw} has no checkbox item (e.g. `- [ ] something`)"
                )
    return result


# ---------------------------------------------------------------------------
# Template lookup
# ---------------------------------------------------------------------------

RestFn = Callable[..., object]


def _rest_get(repo: str, path: str, token: str) -> object | None:
    """GET /repos/{repo}/contents/{path}. None on 404; raise on anything else."""
    endpoint = (
        f"/repos/{repo}/contents/{quote(path, safe='/')}"
        if path
        else (f"/repos/{repo}/contents")
    )
    cp = github_api.rest("GET", endpoint, token)
    if cp.returncode == 404:
        return None
    if cp.returncode not in (0, 200):
        raise TemplateFetchError(
            f"GET {path or '/'} failed: "
            f"{(cp.stderr or '').strip()[:200] or f'HTTP {cp.returncode}'}"
        )
    try:
        return json.loads(cp.stdout)
    except json.JSONDecodeError as exc:
        raise TemplateFetchError(f"GET {path or '/'}: bad JSON ({exc})") from exc


def _file_text(payload: object, path: str) -> str:
    if not isinstance(payload, dict) or "content" not in payload:
        raise TemplateFetchError(f"{path} is not a file")
    try:
        raw = str(payload.get("content", "")).replace("\n", "")
        return base64.b64decode(raw).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise TemplateFetchError(f"{path}: cannot decode ({exc})") from exc


def _fetch_file(repo: str, path: str, token: str) -> str | None:
    payload = _rest_get(repo, path, token)
    if payload is None:
        return None
    return _file_text(payload, path)


def _md_files_in(listing: object) -> list[str]:
    if not isinstance(listing, list):
        return []
    return sorted(
        str(e.get("path"))
        for e in listing
        if isinstance(e, dict)
        and e.get("type") == "file"
        and str(e.get("name", "")).lower().endswith(".md")
    )


def _repo_issue_templates(repo: str, token: str) -> list[Template]:
    listing = _rest_get(repo, _ISSUE_TEMPLATE_DIR, token)
    out: list[Template] = []
    for path in _md_files_in(listing):
        text = _fetch_file(repo, path, token)
        if text is not None and template_headings(text):
            out.append(Template(path=path, text=text))
    return out


def _repo_pr_templates(repo: str, token: str) -> list[Template]:
    for directory in _PR_TEMPLATE_DIRS:
        listing = _rest_get(repo, directory, token)
        if not isinstance(listing, list):
            continue
        for entry in listing:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", ""))
            if entry.get("type") == "file" and name.lower() == _PR_TEMPLATE_NAME:
                path = str(entry.get("path"))
                text = _fetch_file(repo, path, token)
                if text is not None and template_headings(text):
                    return [Template(path=path, text=text)]
            if entry.get("type") == "dir" and name.upper() == "PULL_REQUEST_TEMPLATE":
                multi: list[Template] = []
                for path in _md_files_in(_rest_get(repo, str(entry["path"]), token)):
                    text = _fetch_file(repo, path, token)
                    if text is not None and template_headings(text):
                        multi.append(Template(path=path, text=text))
                if multi:
                    return multi
    return []


def _bundled(kind: str) -> tuple[list[Template], list[str]]:
    if kind == "issue":
        paths = sorted((TEMPLATE_ROOT / "ISSUE_TEMPLATE").glob("*.md"))
        templates = [
            Template(path=f"{_ISSUE_TEMPLATE_DIR}/{p.name}", text=p.read_text("utf-8"))
            for p in paths
        ]
        workflow = TEMPLATE_ROOT / "workflows" / "validate-issue.yml"
    else:
        p = TEMPLATE_ROOT / _PR_TEMPLATE_NAME
        templates = [Template(path=f".github/{p.name}", text=p.read_text("utf-8"))]
        workflow = TEMPLATE_ROOT / "workflows" / "validate-pr.yml"
    required = parse_server_required(workflow.read_text("utf-8"))
    return templates, required


_CACHE: dict[tuple[str, str], TemplateSet] = {}


def clear_cache() -> None:
    _CACHE.clear()


def load_templates(repo: str, token: str, kind: str) -> TemplateSet:
    """Templates + server-checked headings for ``kind`` ("issue" or "pr")."""
    key = (repo.lower(), kind)
    if key in _CACHE:
        return _CACHE[key]
    workflow_path = _ISSUE_WORKFLOW if kind == "issue" else _PR_WORKFLOW
    try:
        templates = (
            _repo_issue_templates(repo, token)
            if kind == "issue"
            else _repo_pr_templates(repo, token)
        )
        if templates:
            wf = _fetch_file(repo, workflow_path, token)
            tset = TemplateSet(
                kind=kind,
                repo=repo,
                source="repo",
                templates=templates,
                server_required=parse_server_required(wf) if wf else [],
            )
        else:
            b_templates, b_required = _bundled(kind)
            tset = TemplateSet(
                kind=kind,
                repo=repo,
                source="bundled",
                templates=b_templates,
                server_required=b_required,
                note=(
                    f"info: {repo} has no {kind} templates; "
                    "validating against repo-scaffold's bundled templates."
                ),
            )
    except TemplateFetchError as exc:
        b_templates, b_required = _bundled(kind)
        tset = TemplateSet(
            kind=kind,
            repo=repo,
            source="bundled",
            templates=b_templates,
            server_required=b_required,
            note=(
                f"warning: could not read {kind} templates from {repo} ({exc}); "
                "validating against repo-scaffold's bundled templates."
            ),
        )
    _CACHE[key] = tset
    return tset


def pick_templates(
    tset: TemplateSet, template: str | None, labels: list[str] | None
) -> list[Template]:
    """Candidate templates for this body. An explicit --template wins; an
    ``epic`` label selects the epic template; otherwise any template may match."""
    if template:
        wanted = template.lower().removesuffix(".md")
        chosen = [t for t in tset.templates if t.name == wanted]
        if not chosen:
            names = ", ".join(t.name for t in tset.templates)
            raise ValueError(
                f"no template named {template!r} in {tset.repo} "
                f"({tset.source}); available: {names}"
            )
        return chosen
    if labels and any(lb.lower() == "epic" for lb in labels):
        epic = [t for t in tset.templates if t.name == "epic"]
        if epic:
            return epic
    return list(tset.templates)


def validate(
    body: str, tset: TemplateSet, candidates: list[Template]
) -> tuple[BodyCheck, list[str]]:
    """Best template match and the server-required headings missing from the body.

    Both checks use the body with HTML comments removed: a required heading
    that only appears inside ``<!-- ... -->`` counts as missing.
    """
    visible = _strip_comments(body)
    checks = [_check_visible(visible, t) for t in candidates]
    best = min(checks, key=lambda c: c.score)
    for c in checks:
        if c.ok:
            best = c
            break
    server_missing = [h for h in tset.server_required if h not in visible]
    return best, server_missing


SKIP_MARKER = "repo-scaffold template check skipped"


def skip_note(reason: str) -> str:
    return (
        f"\n\n---\n> ⚠️ {SKIP_MARKER} (`--skip-template-check`). "
        f"Reason: {reason.strip()}\n"
    )


def gate_body(
    *,
    repo: str,
    token: str,
    kind: str,
    body: str,
    action: str,
    template: str | None = None,
    labels: list[str] | None = None,
    skip: bool = False,
    reason: str | None = None,
    err: Callable[[str], None] | None = None,
) -> tuple[str | None, int]:
    """Validate ``body`` before a write. Returns (body to send, 0) or (None, 2).

    Must be called before any write request; it only issues read-only GETs.
    """
    emit = err or (lambda msg: print(msg, file=sys.stderr))
    if skip:
        if not reason or not reason.strip():
            emit(
                "error: --skip-template-check requires a non-empty --reason "
                '"why this body may skip the template". Nothing was sent.'
            )
            return None, REFUSAL_EXIT_CODE
        emit(
            f"warning: template check skipped for {action} on {repo}. "
            f"Reason: {reason.strip()} (appended to the body)"
        )
        return body.rstrip() + skip_note(reason), 0

    tset = load_templates(repo, token, kind)
    if tset.note:
        emit(tset.note)
    try:
        candidates = pick_templates(tset, template, labels)
    except ValueError as exc:
        emit(f"error: {exc}. Nothing was sent.")
        return None, REFUSAL_EXIT_CODE
    best, server_missing = validate(body, tset, candidates)
    if best.ok and not server_missing:
        return body, 0

    where = "bundled" if tset.source == "bundled" else repo
    lines = [
        f"error: refusing to {action}: the body does not follow the template. "
        "Nothing was sent to GitHub.",
        f"Template: {best.template.path} ({where})",
    ]
    missing = list(best.missing)
    for h in server_missing:
        if h not in missing:
            missing.append(f"{h} (exact text required by the validate Action)")
    if missing:
        lines.append("Missing sections:")
        lines += [f"  - {h}" for h in missing]
    if best.misordered:
        lines.append("Out of order:")
        lines += [f"  - {h}" for h in best.misordered]
    if best.problems:
        lines.append("Other problems:")
        lines += [f"  - {p}" for p in best.problems]
    hint_cmd = (
        f"rs issue template --repo {repo} --kind {best.template.name}"
        if kind == "issue"
        else f"rs pr template --repo {repo}"
    )
    lines.append(
        f"Fix the body (`{hint_cmd}` prints the template), or bypass with "
        '--skip-template-check --reason "...".'
    )
    emit("\n".join(lines))
    return None, REFUSAL_EXIT_CODE


def template_text(
    repo: str, token: str, kind: str, name: str | None = None
) -> tuple[Template, TemplateSet]:
    tset = load_templates(repo, token, kind)
    if name is None and kind == "issue":
        if any(t.name == "ticket" for t in tset.templates):
            name = "ticket"
    chosen = pick_templates(tset, name, None)
    return chosen[0], tset
