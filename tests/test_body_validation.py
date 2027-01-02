"""Client-side body/template validation for rs issue/pr create/update (#359)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import repo_scaffold.body_validation as bv
from repo_scaffold.cli import main

BUNDLED = Path(bv.__file__).resolve().parent / "templates" / "github"
TICKET = (BUNDLED / "ISSUE_TEMPLATE" / "ticket.md").read_text("utf-8")
EPIC = (BUNDLED / "ISSUE_TEMPLATE" / "epic.md").read_text("utf-8")
PR_TEMPLATE = (BUNDLED / "pull_request_template.md").read_text("utf-8")
ISSUE_WF = (BUNDLED / "workflows" / "validate-issue.yml").read_text("utf-8")
PR_WF = (BUNDLED / "workflows" / "validate-pr.yml").read_text("utf-8")

GOOD_TICKET = """## 🧾 Title
Do X

## 🧠 Summary
Why.

## 📦 Scope
- a

## 🚫 Out of Scope
- b

## ✅ Acceptance Criteria
- [ ] it works

## 🧪 Testing / Validation
- [ ] pytest

## 🧰 Implementation Notes

## 🧰 Notes / Links

## ✅ Addendum: Bugs Found/Fixed

## ⏳ Addendum: Pending
"""

GOOD_PR = """## 🧾 Title
Add X

## 🧠 Description
Does X.

## 🧩 Changes Included
- [x] Implemented new feature or enhancement

## 🎯 Purpose
Because.

## 🔗 Related Issues / Epics
- Closes #1

## 🧪 Testing
1. pytest

## 🧰 Developer Notes
- none
"""

# The body of RS#356 as originally filed: no template at all.
BAD_356 = "rs pr create should support --reviewer.\n\nSee #355."


def _cp(
    code: int, payload: Any = None, err: str = ""
) -> subprocess.CompletedProcess[str]:
    out = json.dumps(payload) if payload is not None else ""
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


def _file(path: str, text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "content": base64.b64encode(text.encode()).decode(),
    }


class FakeRepo:
    """Serves GET /repos/{repo}/contents/... from an in-memory file map."""

    def __init__(self, files: dict[str, str] | None = None, fail: bool = False):
        self.files = files or {}
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, endpoint: str, token: str, data: Any = None):
        self.calls.append((method, endpoint))
        assert method == "GET", f"gate made a non-GET call: {method} {endpoint}"
        if self.fail:
            return _cp(500, err="boom")
        prefix = "/repos/acme/repo/contents"
        path = endpoint[len(prefix) :].lstrip("/")
        if path in self.files:
            return _cp(200, _file(path, self.files[path]))
        children = sorted(
            {
                p[len(path) + 1 if path else 0 :].split("/", 1)[0]
                for p in self.files
                if (p.startswith(path + "/") if path else True)
            }
        )
        if not children:
            return _cp(404, err="Not Found")
        listing = []
        for name in children:
            full = f"{path}/{name}" if path else name
            kind = "file" if full in self.files else "dir"
            listing.append({"type": kind, "name": name, "path": full})
        return _cp(200, listing)


RS_FILES = {
    ".github/ISSUE_TEMPLATE/ticket.md": TICKET,
    ".github/ISSUE_TEMPLATE/epic.md": EPIC,
    ".github/ISSUE_TEMPLATE/config.yml": "blank_issues_enabled: false\n",
    ".github/pull_request_template.md": PR_TEMPLATE,
    ".github/workflows/validate-issue.yml": ISSUE_WF,
    ".github/workflows/validate-pr.yml": PR_WF,
}


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bv.clear_cache()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _p, **_kw: "tok")

    def _no_network(*_a: Any, **_k: Any) -> None:
        raise AssertionError("unexpected network call")

    # Anything that slips past the fakes below fails the test instead of hitting GitHub.
    monkeypatch.setattr("urllib.request.urlopen", _no_network)


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Record every write the CLI would send to GitHub."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def _rec(name: str, number: int = 7, url: str = "issues/7"):
        code = 201 if name.endswith("create") else 0

        def _w(*args: Any, **kw: Any):
            sent.append((name, {"args": args, **kw}))
            return _cp(
                code,
                {
                    "number": number,
                    "title": "t",
                    "html_url": f"https://github.com/acme/repo/{url}",
                },
            )

        return _w

    monkeypatch.setattr("repo_scaffold.cli.issue_create", _rec("issue_create"))
    monkeypatch.setattr("repo_scaffold.cli.issue_update", _rec("issue_update"))
    monkeypatch.setattr("repo_scaffold.cli.pr_create", _rec("pr_create", 9, "pull/9"))
    monkeypatch.setattr("repo_scaffold.cli.pr_update", _rec("pr_update", 9, "pull/9"))
    return sent


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeRepo) -> FakeRepo:
    monkeypatch.setattr("repo_scaffold.github_api.rest", fake)
    return fake


def _body_file(tmp_path: Path, text: str) -> str:
    p = tmp_path / "body.md"
    p.write_text(text, encoding="utf-8")
    return str(p)


# --- unit: parsing ----------------------------------------------------------


def test_normalize_strips_emoji_and_case() -> None:
    assert bv.normalize_heading("🧾 Title") == "title"
    assert bv.normalize_heading("✅ Addendum: Bugs Found/Fixed") == (
        "addendum: bugs found/fixed"
    )
    assert bv.normalize_heading("🗂️ Milestones / Phases") == "milestones / phases"


def test_template_headings_skip_front_matter_and_comments() -> None:
    heads = bv.template_headings(TICKET)
    assert heads[0] == "🧾 Title"
    assert heads[-1] == "⏳ Addendum: Pending"
    assert len(heads) == 10


def test_server_required_parsed_from_workflows() -> None:
    assert bv.parse_server_required(ISSUE_WF) == ["## 🧾 Title", "## 🧠 Summary"]
    assert bv.parse_server_required(PR_WF) == ["## 🧾 Title"]
    assert bv.parse_server_required("name: x\n") == []


def test_check_body_reports_missing_order_and_checkbox() -> None:
    tpl = bv.Template(path="t.md", text=TICKET)
    assert bv.check_body(GOOD_TICKET, tpl).ok

    swapped = GOOD_TICKET.replace("## 🧠 Summary", "## TMP").replace(
        "## 🧾 Title", "## 🧠 Summary"
    )
    swapped = swapped.replace("## TMP", "## 🧾 Title")
    assert bv.check_body(swapped, tpl).misordered

    no_box = GOOD_TICKET.replace("- [ ] it works", "it works")
    res = bv.check_body(no_box, tpl)
    assert res.problems and "Acceptance Criteria" in res.problems[0]

    empty_box = GOOD_TICKET.replace("- [ ] it works", "- [ ]")
    assert bv.check_body(empty_box, tpl).problems

    res = bv.check_body(GOOD_TICKET.replace("## 🚫 Out of Scope\n", ""), tpl)
    assert res.missing == ["## 🚫 Out of Scope"]


def test_headings_inside_code_fences_do_not_count() -> None:
    tpl = bv.Template(path="t.md", text=TICKET)
    fenced = "```\n" + GOOD_TICKET + "```\n"
    assert len(bv.check_body(fenced, tpl).missing) == 10


def test_emoji_free_heading_matches_template_but_server_literal_still_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    plain = GOOD_TICKET.replace("## 🧠 Summary", "## Summary")
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, plain)]
    )  # fmt: skip
    assert rc == 2
    assert writes == []


# --- CLI: refuse before any write ----------------------------------------------


def test_issue_create_missing_sections_refused_without_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    writes: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, BAD_356)]
    )  # fmt: skip
    err = capsys.readouterr().err
    assert rc == 2
    assert writes == []
    assert all(m == "GET" for m, _ in fake.calls)
    assert "refusing to create issue" in err
    assert "Missing sections:" in err
    assert "## 🧾 Title" in err and "## 🧠 Summary" in err
    assert "Nothing was sent" in err


def test_issue_create_empty_body_refused(
    monkeypatch: pytest.MonkeyPatch, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    assert main(["issue", "create", "--repo", "acme/repo", "--title", "t"]) == 2
    assert writes == []


def test_issue_create_full_body_passes_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, GOOD_TICKET)]
    )  # fmt: skip
    assert rc == 0
    assert [w[0] for w in writes] == ["issue_create"]
    assert writes[0][1]["body"] == GOOD_TICKET


def test_epic_label_selects_epic_template(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t", "--label", "epic",
         "--body-file", _body_file(tmp_path, GOOD_TICKET)]
    )  # fmt: skip
    assert rc == 2  # a ticket body is not a valid epic
    assert writes == []


def test_unknown_template_name_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t", "--template", "nope",
         "--body-file", _body_file(tmp_path, GOOD_TICKET)]
    )  # fmt: skip
    assert rc == 2
    assert writes == []


def test_issue_update_bad_body_refused_title_only_skips_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    fake = _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["issue", "update", "--repo", "acme/repo", "--issue-number", "3",
         "--body", BAD_356]
    )  # fmt: skip
    assert rc == 2
    assert writes == []

    fake.calls.clear()
    rc = main(
        ["issue", "update", "--repo", "acme/repo", "--issue-number", "3",
         "--title", "renamed"]
    )  # fmt: skip
    assert rc == 0
    assert fake.calls == []  # no body -> nothing to validate
    assert [w[0] for w in writes] == ["issue_update"]


def test_pr_create_missing_sections_refused_full_body_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    writes: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    base = ["pr", "create", "--repo", "acme/repo", "--title", "t", "--head", "f"]
    rc = main(base + ["--body", "## 🧾 Title\nonly a title"])
    assert rc == 2
    assert writes == []
    assert "## 🧠 Description" in capsys.readouterr().err

    rc = main(base + ["--body-file", _body_file(tmp_path, GOOD_PR)])
    assert rc == 0
    assert [w[0] for w in writes] == ["pr_create"]
    assert writes[0][1]["body"] == GOOD_PR


def test_pr_update_bad_body_refused(
    monkeypatch: pytest.MonkeyPatch, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["pr", "update", "--repo", "acme/repo", "--pr-number", "9", "--body", "x"]
    )
    assert rc == 2
    assert writes == []


# --- fallback ---------------------------------------------------------------


def test_repo_without_templates_falls_back_to_bundled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    writes: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _use(monkeypatch, FakeRepo({"README.md": "hi"}))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, BAD_356)]
    )  # fmt: skip
    err = capsys.readouterr().err
    assert rc == 2
    assert writes == []
    assert "no issue templates" in err and "bundled" in err

    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, GOOD_TICKET)]
    )  # fmt: skip
    assert rc == 0
    assert [w[0] for w in writes] == ["issue_create"]


def test_pr_without_template_falls_back_to_bundled(
    monkeypatch: pytest.MonkeyPatch, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo({}))
    tset = bv.load_templates("acme/repo", "tok", "pr")
    assert tset.source == "bundled"
    assert tset.server_required == ["## 🧾 Title"]


def test_unreadable_templates_fall_back_with_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, FakeRepo(fail=True))
    tset = bv.load_templates("acme/repo", "tok", "issue")
    assert tset.source == "bundled"
    assert tset.note and tset.note.startswith("warning:")


def test_repo_templates_win_over_bundled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    custom = {
        ".github/ISSUE_TEMPLATE/bug.md": "---\nname: Bug\n---\n## Steps\n## Expected\n"
    }
    _use(monkeypatch, FakeRepo(custom))
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body", "## Steps\n1. run\n\n## Expected\nno crash\n"]
    )  # fmt: skip
    assert rc == 0
    assert [w[0] for w in writes] == ["issue_create"]


def test_pr_template_subdirectory_and_root_locations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, FakeRepo({"PULL_REQUEST_TEMPLATE.md": "## What\n## Why\n"}))
    tset = bv.load_templates("acme/repo", "tok", "pr")
    assert tset.source == "repo"
    assert tset.templates[0].path == "PULL_REQUEST_TEMPLATE.md"

    bv.clear_cache()
    _use(
        monkeypatch,
        FakeRepo({".github/PULL_REQUEST_TEMPLATE/feature.md": "## Feature\n"}),
    )
    tset = bv.load_templates("acme/repo", "tok", "pr")
    assert [t.name for t in tset.templates] == ["feature"]


def test_templates_cached_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _use(monkeypatch, FakeRepo(RS_FILES))
    bv.load_templates("acme/repo", "tok", "issue")
    n = len(fake.calls)
    bv.load_templates("acme/repo", "tok", "issue")
    assert len(fake.calls) == n


# --- escape hatch -------------------------------------------------------------


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_skip_without_reason_refused(
    monkeypatch: pytest.MonkeyPatch,
    writes: list[Any],
    capsys: pytest.CaptureFixture[str],
    reason: str | None,
) -> None:
    fake = _use(monkeypatch, FakeRepo(RS_FILES))
    args = ["issue", "create", "--repo", "acme/repo", "--title", "t",
            "--body", BAD_356, "--skip-template-check"]  # fmt: skip
    if reason is not None:
        args += ["--reason", reason]
    assert main(args) == 2
    assert writes == []
    assert fake.calls == []
    assert "requires a non-empty --reason" in capsys.readouterr().err


def test_skip_with_reason_sends_and_appends_reason(
    monkeypatch: pytest.MonkeyPatch,
    writes: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _use(monkeypatch, FakeRepo(RS_FILES))
    rc = main(
        ["pr", "create", "--repo", "acme/repo", "--title", "t", "--head", "f",
         "--body", "tiny", "--no-validate", "--reason", "automated sync PR"]
    )  # fmt: skip
    assert rc == 0
    assert fake.calls == []
    body = writes[0][1]["body"]
    assert body.startswith("tiny")
    assert bv.SKIP_MARKER in body and "automated sync PR" in body
    assert "automated sync PR" in capsys.readouterr().err


def test_skip_body_check_alias_needs_reason(
    monkeypatch: pytest.MonkeyPatch, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    base = ["issue", "update", "--repo", "acme/repo", "--issue-number", "7",
            "--body", "tiny", "--skip-body-check"]  # fmt: skip
    assert main(base) == 2
    assert writes == []
    assert main(base + ["--reason", "legacy import"]) == 0
    assert len(writes) == 1


# --- rs issue/pr template ------------------------------------------------------


def test_issue_template_prints_exact_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    assert main(["issue", "template", "--repo", "acme/repo"]) == 0
    assert capsys.readouterr().out == TICKET
    assert main(["issue", "template", "--repo", "acme/repo", "--kind", "epic"]) == 0
    assert capsys.readouterr().out == EPIC
    assert main(["issue", "template", "--repo", "acme/repo", "--kind", "x"]) == 2


def test_pr_template_prints_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    assert main(["pr", "template", "--repo", "acme/repo"]) == 0
    assert capsys.readouterr().out == PR_TEMPLATE


# --- Rook #385 review: no super-linear regex on attacker-shaped bodies ---

_WORST_BODIES = {
    "heading_spaces": "## a" + " " * 64_000 + "x",
    "heading_hashes": "## a " + "# " * 32_000 + "x",
    "unclosed_comment": "## Summary\n<!--" + "a" * 64_000,
    "many_comment_starts": "<!--" * 16_000,
    "blank_acceptance": "## Acceptance Criteria\n" + " \n" * 32_000,
    "many_headings": "## h\n" * 13_000,
}


@pytest.mark.parametrize("name", sorted(_WORST_BODIES))
def test_gate_body_64kb_worst_case_under_one_second(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    templates, required = bv._bundled("issue")
    tset = bv.TemplateSet(
        kind="issue",
        repo="o/r",
        source="bundled",
        templates=templates,
        server_required=required,
    )
    monkeypatch.setattr(bv, "load_templates", lambda *_a, **_k: tset)
    body = _WORST_BODIES[name]
    assert len(body) >= 64_000
    start = time.perf_counter()
    sent, code = bv.gate_body(
        repo="o/r",
        token="t",
        kind="issue",
        body=body,
        action="create issue",
        template=templates[0].path.rsplit("/", 1)[-1],
        err=lambda _m: None,
    )
    assert time.perf_counter() - start < 1.0
    assert sent is None and code == bv.REFUSAL_EXIT_CODE


def test_heading_trailing_hashes_and_spaces_trimmed() -> None:
    assert bv.template_headings("## Summary ##  \n## Steps\t#\n## \n") == [
        "Summary",
        "Steps",
    ]


def test_unclosed_comment_hides_rest_like_github() -> None:
    text = "## A\n<!-- open\n## B\n"
    assert bv.template_headings(text) == ["A"]
    assert bv.template_headings("## A\n<!-- x --> \n## B\n") == ["A", "B"]


# --- HTML comments never satisfy the gate (Rook + Codex, #385) ----------------


def test_headings_inside_comment_do_not_count() -> None:
    tpl = bv.Template(path="t.md", text="## Title\n## Summary\n")
    res = bv.check_body("<!--\n## Title\n## Summary\n-->", tpl)
    assert not res.ok
    assert res.missing == ["## Title", "## Summary"]

    pr_tpl = bv.Template(path="pr.md", text="## Description\n")
    assert bv.check_body("<!--\n## Description\n-->", pr_tpl).missing == [
        "## Description"
    ]
    # The same headings outside the comment still pass.
    assert bv.check_body("<!-- note -->\n## Title\n## Summary\n", tpl).ok


def test_full_template_inside_comment_refused() -> None:
    tpl = bv.Template(path="t.md", text=TICKET)
    res = bv.check_body("<!--\n" + GOOD_TICKET + "-->\n", tpl)
    assert len(res.missing) == 10


def test_checkbox_only_inside_comment_does_not_count() -> None:
    tpl = bv.Template(path="t.md", text=TICKET)
    hidden = GOOD_TICKET.replace("- [ ] it works", "<!--\n- [ ] it works\n-->")
    res = bv.check_body(hidden, tpl)
    assert res.problems and "Acceptance Criteria" in res.problems[0]
    assert not res.missing


def test_server_required_heading_only_in_comment_is_missing() -> None:
    tset = bv.TemplateSet(
        kind="issue",
        repo="acme/repo",
        source="repo",
        templates=[bv.Template(path="t.md", text=TICKET)],
        server_required=["## 🧾 Title", "## 🧠 Summary"],
    )
    # "## Summary" satisfies the template (emoji ignored); the literal the
    # Action needs exists only inside a comment, so it must count as missing.
    body = GOOD_TICKET.replace("## 🧠 Summary", "## Summary\n<!-- ## 🧠 Summary -->")
    best, server_missing = bv.validate(body, tset, tset.templates)
    assert best.ok
    assert server_missing == ["## 🧠 Summary"]

    best, server_missing = bv.validate(GOOD_TICKET, tset, tset.templates)
    assert best.ok and server_missing == []


def test_issue_create_commented_template_refused_without_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writes: list[Any]
) -> None:
    _use(monkeypatch, FakeRepo(RS_FILES))
    body = "<!--\n" + GOOD_TICKET + "-->\nJust do it.\n"
    rc = main(
        ["issue", "create", "--repo", "acme/repo", "--title", "t",
         "--body-file", _body_file(tmp_path, body)]
    )  # fmt: skip
    assert rc == 2
    assert writes == []


def test_server_required_parser_linear_and_same_results() -> None:
    import time

    wf = 'required = ["## A", \'## B\', "## \\"C\\"", ""]'
    assert bv.parse_server_required(wf) == ["## A", "## B", '## \\"C\\"']
    assert bv.parse_server_required('required = ["## A"') == []
    for bad in ('required = ["' + "\\" * 64_000, "required = [" + '"\\' * 32_000):
        start = time.perf_counter()
        bv.parse_server_required(bad)
        assert time.perf_counter() - start < 0.5
