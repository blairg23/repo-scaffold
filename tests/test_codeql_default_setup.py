"""CodeQL default setup must not shrink or downgrade what exists (#406)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

import repo_scaffold.create_ops as create_ops

_REAL_PLAN = create_ops._plan_code_scanning_default_setup
_REPO = "acme/repo"
_DEFAULT_SETUP = f"/repos/{_REPO}/code-scanning/default-setup"
_WORKFLOWS = f"/repos/{_REPO}/contents/.github/workflows"

_ADVANCED_WORKFLOW = """\
name: CodeQL
on: [push]
jobs:
  analyze:
    runs-on: ubuntu-latest
    steps:
      - uses: github/codeql-action/init@v4
      - uses: github/codeql-action/analyze@v4  # advanced setup
"""

_PLAIN_WORKFLOW = """\
name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      # - uses: github/codeql-action/analyze@v4  (commented out)
      - uses: actions/checkout@v6
"""


@pytest.fixture(autouse=True)
def _real_plan(
    _stub_codeql_default_setup_plan: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(create_ops, "_plan_code_scanning_default_setup", _REAL_PLAN)


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> object:
    return subprocess.CompletedProcess(
        args=["api"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _file(text: str) -> str:
    return json.dumps({"content": base64.b64encode(text.encode()).decode()})


class _FakeApi:
    """Route GETs by endpoint; record every call."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, str | None]] = []

    def __call__(self, **kwargs: object) -> object:
        method = str(kwargs["method"])
        endpoint = str(kwargs["endpoint"])
        body = kwargs.get("stdin_text")
        self.calls.append((method, endpoint, body if isinstance(body, str) else None))
        if method == "PATCH":
            return _cp(0)
        return self.routes.get(endpoint, _cp(404, stderr='{"message":"Not Found"}'))

    @property
    def patches(self) -> list[dict[str, object]]:
        return [json.loads(b or "{}") for m, _, b in self.calls if m == "PATCH"]


def _configured(languages: list[str], suite: str = "default") -> object:
    return _cp(
        0,
        json.dumps(
            {
                "state": "configured",
                "languages": languages,
                "query_suite": suite,
                "schedule": "weekly",
            }
        ),
    )


def _run(
    monkeypatch: pytest.MonkeyPatch,
    routes: dict[str, object],
    languages: list[str] | None,
) -> tuple[_FakeApi, list[str], list[str]]:
    api = _FakeApi(routes)
    monkeypatch.setattr(create_ops, "_api", api)
    out: list[str] = []
    warn: list[str] = []
    create_ops._enable_code_scanning_default_setup(
        repo_dir=Path("/tmp/repo"),
        env={},
        repo=_REPO,
        out=out.append,
        warn=warn.append,
        languages=languages,
    )
    return api, out, warn


def _dry_run(
    monkeypatch: pytest.MonkeyPatch,
    routes: dict[str, object],
    languages: list[str] | None,
) -> tuple[_FakeApi, list[str]]:
    api = _FakeApi(routes)
    monkeypatch.setattr(create_ops, "_api", api)
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("/tmp/repo"),
        env={},
        repo=_REPO,
        dry_run=True,
        out=lines.append,
        warn=lines.append,
        languages=languages,
    )
    return api, [line for line in lines if "code scanning default setup" in line]


def test_not_configured_sends_todays_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {_DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))}
    api, out, warn = _run(monkeypatch, routes, ["python", "gin"])
    assert api.patches == [
        {
            "state": "configured",
            "languages": ["go", "python"],
            "query_suite": "extended",
        }
    ]
    assert out == ["Enabled code scanning default setup."]
    assert warn == []


def test_configured_superset_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """repo-scaffold today: actions + python, default suite, python detected."""
    routes = {_DEFAULT_SETUP: _configured(["actions", "python"])}
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert out == [
        "SKIP  code scanning default setup: already configured "
        "(languages actions, python, suite default)"
    ]
    assert warn == []


def test_configured_with_no_detected_languages_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {_DEFAULT_SETUP: _configured(["python"], suite="extended")}
    api, out, _ = _run(monkeypatch, routes, None)
    assert api.patches == []
    assert out[0].startswith("SKIP  code scanning default setup: already configured")


def test_configured_with_fewer_languages_unions_and_keeps_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {_DEFAULT_SETUP: _configured(["actions"])}
    api, out, warn = _run(monkeypatch, routes, ["python", "react"])
    assert api.patches == [
        {
            "state": "configured",
            "languages": ["actions", "javascript-typescript", "python"],
            "query_suite": "default",
        }
    ]
    assert out == ["Enabled code scanning default setup."]
    assert warn == []


def test_advanced_setup_workflow_skips_without_reading_default_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        _WORKFLOWS: _cp(
            0,
            json.dumps(
                [
                    {
                        "type": "file",
                        "name": "ci.yml",
                        "path": ".github/workflows/ci.yml",
                    },
                    {
                        "type": "file",
                        "name": "codeql.yml",
                        "path": ".github/workflows/codeql.yml",
                    },
                    {
                        "type": "file",
                        "name": "README.md",
                        "path": ".github/workflows/README.md",
                    },
                ]
            ),
        ),
        f"{_WORKFLOWS}/ci.yml": _cp(0, _file(_PLAIN_WORKFLOW)),
        f"{_WORKFLOWS}/codeql.yml": _cp(0, _file(_ADVANCED_WORKFLOW)),
        _DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"})),
    }
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert out == [
        "SKIP  code scanning default setup: advanced setup workflow present "
        "(.github/workflows/codeql.yml uses github/codeql-action/analyze); "
        "default setup would conflict"
    ]
    assert warn == []
    assert all(endpoint != _DEFAULT_SETUP for _, endpoint, _ in api.calls)
    assert all(not endpoint.endswith("README.md") for _, endpoint, _ in api.calls)


def test_commented_out_analyze_is_not_advanced_setup() -> None:
    assert create_ops._workflow_uses_codeql_analyze(_ADVANCED_WORKFLOW)
    assert not create_ops._workflow_uses_codeql_analyze(_PLAIN_WORKFLOW)


_SETUP_SKIP = "SKIP  code scanning default setup: current setup unreadable"
_WORKFLOWS_SKIP = "SKIP  code scanning default setup: CodeQL workflows unreadable"


def _setup_warn(reason: str) -> str:
    return (
        "WARN  code scanning default setup: could not read current setup "
        f"({reason}); not changing it"
    )


def _workflows_warn(reason: str) -> str:
    return (
        "WARN  code scanning default setup: could not read CodeQL workflows "
        f"({reason}); not changing it"
    )


@pytest.mark.parametrize(
    ("status", "message"),
    [(403, "Resource not accessible by integration"), (502, "Bad Gateway")],
)
def test_setup_read_failure_skips_without_patch(
    monkeypatch: pytest.MonkeyPatch, status: int, message: str
) -> None:
    """Rook's probe on #407: a 502 on the GET must not fall back to a PATCH."""
    routes = {
        **_CI_ONLY_WORKFLOWS,
        _DEFAULT_SETUP: _cp(status, stderr=json.dumps({"message": message})),
    }
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert all(method == "GET" for method, _, _ in api.calls)
    assert warn == [_setup_warn(f"HTTP {status}: {message}")]
    assert out == [_SETUP_SKIP]
    api, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        f"[dry-run] {_setup_warn(f'HTTP {status}: {message}')}",
        f"[dry-run] {_SETUP_SKIP}",
    ]
    assert all(method == "GET" for method, _, _ in api.calls)


def test_setup_read_network_exception_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _FakeApi({_DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))})

    def _flaky(**kwargs: object) -> object:
        if kwargs["endpoint"] == _DEFAULT_SETUP:
            api.calls.append(("GET", _DEFAULT_SETUP, None))
            raise TimeoutError("timed out")
        return api(**kwargs)

    monkeypatch.setattr(create_ops, "_api", _flaky)
    out: list[str] = []
    warn: list[str] = []
    create_ops._enable_code_scanning_default_setup(
        repo_dir=Path("/tmp/repo"),
        env={},
        repo=_REPO,
        out=out.append,
        warn=warn.append,
        languages=["python"],
    )
    assert api.patches == []
    assert warn == [_setup_warn("network error: timed out")]
    assert out == [_SETUP_SKIP]


@pytest.mark.parametrize(
    "setup",
    [
        _configured(["actions", "python"]),
        _cp(0, json.dumps({"state": "not-configured"})),
    ],
)
def test_workflow_listing_failure_skips_without_patch(
    monkeypatch: pytest.MonkeyPatch, setup: object
) -> None:
    """Rook's probe on #407: a 403 on the workflow listing can hide an
    advanced-setup CodeQL workflow, so default setup is left alone."""
    routes = {
        _WORKFLOWS: _cp(403, stderr='{"message":"Forbidden"}'),
        _DEFAULT_SETUP: setup,
    }
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert warn == [_workflows_warn("HTTP 403: Forbidden")]
    assert out == [_WORKFLOWS_SKIP]
    assert all(endpoint != _DEFAULT_SETUP for _, endpoint, _ in api.calls)
    api, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        f"[dry-run] {_workflows_warn('HTTP 403: Forbidden')}",
        f"[dry-run] {_WORKFLOWS_SKIP}",
    ]
    assert all(method == "GET" for method, _, _ in api.calls)


def test_patch_failure_still_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    routes: dict[str, object] = {
        _DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))
    }
    api = _FakeApi(routes)

    def _api(**kwargs: object) -> object:
        if kwargs["method"] == "PATCH":
            return _cp(1, stderr="not enabled")
        return api(**kwargs)

    monkeypatch.setattr(create_ops, "_api", _api)
    warn: list[str] = []
    create_ops._enable_code_scanning_default_setup(
        repo_dir=Path("/tmp/repo"),
        env={},
        repo=_REPO,
        out=lambda _line: None,
        warn=warn.append,
    )
    assert warn == [
        "Warning: could not enable code scanning default setup: not enabled"
    ]


# --- dry run ----------------------------------------------------------------


def test_dry_run_repo_scaffold_shape_prints_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {_DEFAULT_SETUP: _configured(["actions", "python"])}
    api, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        "[dry-run] SKIP  code scanning default setup: already configured "
        "(languages actions, python, suite default)"
    ]
    assert all(method == "GET" for method, _, _ in api.calls)


def test_dry_run_prints_exact_union_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {_DEFAULT_SETUP: _configured(["actions"])}
    api, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        "[dry-run] enable code scanning default setup: PATCH "
        f"{_DEFAULT_SETUP} "
        '{"languages": ["actions", "python"], "query_suite": "default", '
        '"state": "configured"}'
    ]
    assert all(method == "GET" for method, _, _ in api.calls)


def test_dry_run_read_failure_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {_DEFAULT_SETUP: _cp(403, stderr='{"message":"Forbidden"}')}
    api, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        f"[dry-run] {_setup_warn('HTTP 403: Forbidden')}",
        f"[dry-run] {_SETUP_SKIP}",
    ]
    assert all(method == "GET" for method, _, _ in api.calls)


# --- odd responses ----------------------------------------------------------


@pytest.mark.parametrize(
    ("routes", "expected_warning"),
    [
        (
            {_WORKFLOWS: _cp(0, "not json")},
            "unexpected workflow listing response",
        ),
        (
            {_WORKFLOWS: _cp(0, json.dumps({"message": "dir"}))},
            "unexpected workflow listing response",
        ),
        (
            {
                _WORKFLOWS: _cp(
                    0,
                    json.dumps(
                        [
                            "junk",
                            {"type": "dir", "name": "sub"},
                            {"type": "file", "name": "a.yaml"},
                        ]
                    ),
                ),
                f"{_WORKFLOWS}/a.yaml": _cp(500, stderr='{"message":"boom"}'),
            },
            ".github/workflows/a.yaml: HTTP 500: boom",
        ),
        (
            {
                _WORKFLOWS: _cp(0, json.dumps([{"type": "file", "name": "a.yml"}])),
                f"{_WORKFLOWS}/a.yml": _cp(0, "not json"),
            },
            ".github/workflows/a.yml: unexpected workflow content response",
        ),
    ],
)
def test_workflow_read_oddities_skip(
    monkeypatch: pytest.MonkeyPatch,
    routes: dict[str, object],
    expected_warning: str,
) -> None:
    # Any unreadable part of the workflow scan could be a CodeQL workflow.
    routes = {**routes, _DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))}
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert out == [_WORKFLOWS_SKIP]
    assert warn == [_workflows_warn(expected_warning)]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("not json", "unexpected response"),
        (json.dumps(["configured"]), "unexpected response"),
        (json.dumps({"languages": ["go"]}), "unexpected response"),
        (json.dumps({"state": "configured"}), "unexpected languages value"),
        (
            json.dumps({"state": "configured", "languages": "python"}),
            "unexpected languages value",
        ),
    ],
)
def test_unexpected_default_setup_response_skips(
    monkeypatch: pytest.MonkeyPatch, body: str, reason: str
) -> None:
    api, out, warn = _run(monkeypatch, {_DEFAULT_SETUP: _cp(0, body)}, ["go"])
    assert api.patches == []
    assert warn == [_setup_warn(reason)]
    assert out == [_SETUP_SKIP]


def test_configured_without_suite_keeps_suite_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        _DEFAULT_SETUP: _cp(0, json.dumps({"state": "configured", "languages": []}))
    }
    api, out, _ = _run(monkeypatch, routes, None)
    assert out == [
        "SKIP  code scanning default setup: already configured "
        "(languages none, suite unset)"
    ]
    api, _, _ = _run(monkeypatch, routes, ["python"])
    assert api.patches == [{"state": "configured", "languages": ["python"]}]


# --- actions language (Rook 12-18) ------------------------------------------

_CI_ONLY_WORKFLOWS = {
    _WORKFLOWS: _cp(
        0,
        json.dumps(
            [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}]
        ),
    ),
    f"{_WORKFLOWS}/ci.yml": _cp(0, _file(_PLAIN_WORKFLOW)),
}


def test_new_repo_with_workflows_includes_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        **_CI_ONLY_WORKFLOWS,
        _DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"})),
    }
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == [
        {
            "state": "configured",
            "languages": ["actions", "python"],
            "query_suite": "extended",
        }
    ]
    assert out == ["Enabled code scanning default setup."]
    assert warn == []


def test_new_repo_with_workflows_and_no_known_language_gets_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        **_CI_ONLY_WORKFLOWS,
        _DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"})),
    }
    api, _, _ = _run(monkeypatch, routes, None)
    assert api.patches == [
        {"state": "configured", "languages": ["actions"], "query_suite": "extended"}
    ]


def test_no_workflows_dir_means_no_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {_DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))}
    api, _, _ = _run(monkeypatch, routes, ["python"])
    assert api.patches == [
        {"state": "configured", "languages": ["python"], "query_suite": "extended"}
    ]


def test_repo_scaffold_shape_with_workflows_still_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """repo-scaffold today: [actions, python], default suite, has workflows."""
    routes = {**_CI_ONLY_WORKFLOWS, _DEFAULT_SETUP: _configured(["actions", "python"])}
    api, out, warn = _run(monkeypatch, routes, ["python"])
    assert api.patches == []
    assert out == [
        "SKIP  code scanning default setup: already configured "
        "(languages actions, python, suite default)"
    ]
    assert warn == []
    _, lines = _dry_run(monkeypatch, routes, ["python"])
    assert lines == [
        "[dry-run] SKIP  code scanning default setup: already configured "
        "(languages actions, python, suite default)"
    ]


def test_configured_without_actions_adds_it_and_keeps_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {**_CI_ONLY_WORKFLOWS, _DEFAULT_SETUP: _configured(["python"])}
    api, _, _ = _run(monkeypatch, routes, ["python"])
    assert api.patches == [
        {
            "state": "configured",
            "languages": ["actions", "python"],
            "query_suite": "default",
        }
    ]


def test_no_workflows_and_no_languages_keeps_bare_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {_DEFAULT_SETUP: _cp(0, json.dumps({"state": "not-configured"}))}
    api, _, _ = _run(monkeypatch, routes, None)
    assert api.patches == [{"state": "configured"}]


def test_code_scanning_opt_out_makes_no_codeql_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#412's code_scanning: false still wins over the #406 planner."""
    gate = create_ops.with_repo_gate_settings(
        create_ops.GATE_PROFILES["rook"], code_scanning=False
    )
    api = _FakeApi({})
    monkeypatch.setattr(create_ops, "_api", api)
    lines: list[str] = []
    create_ops._apply_settings(
        repo_dir=Path("/tmp/repo"),
        env={},
        repo=_REPO,
        dry_run=True,
        out=lines.append,
        warn=lines.append,
        languages=["python"],
        gate=gate,
    )
    codeql_lines = [
        line for line in lines if "code scanning" in line or "code_scanning" in line
    ]
    assert codeql_lines == [f"[dry-run] {create_ops._CODE_SCANNING_SKIP_LINE}"]
    assert all(
        endpoint not in (_DEFAULT_SETUP, _WORKFLOWS) for _, endpoint, _ in api.calls
    )
