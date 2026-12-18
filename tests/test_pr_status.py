"""rs pr status: post a commit status (#381 gate pilot). All API calls mocked."""

from __future__ import annotations

import json
import subprocess
import urllib.error
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import repo_scaffold.github_api as github_api
from repo_scaffold.cli import main

SHA = "49a397ef40627e9b952ed6376be07f9201bfcceb"
REPO = "acme/gate-pilot"


def _cp(stdout: object = "", rc: int = 0, stderr: str = "") -> Any:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return subprocess.CompletedProcess(
        args=[], returncode=rc, stdout=text, stderr=stderr
    )


class FakeRest:
    def __init__(self, responses: dict[tuple[str, str], Any] | None = None) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.responses = responses or {}

    def __call__(
        self, method: str, endpoint: str, token: str, data: object = None
    ) -> Any:
        self.calls.append((method, endpoint, data))
        return self.responses.get(
            (method, endpoint),
            _cp({"id": 11, "state": "success", "creator": {"login": "blairg23"}}),
        )


@pytest.fixture()
def fake_rest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeRest:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_scaffold.cli.token_from_repo", lambda _p, **_kw: "tok")
    fake = FakeRest()
    monkeypatch.setattr(github_api, "rest", fake)
    return fake


def _run(*extra: str) -> int:
    return main(
        [
            "pr",
            "status",
            "--repo",
            REPO,
            "--context",
            "rook-approved",
            "--allow-gate-context",
            *extra,
        ]
    )


# --- helpers ----------------------------------------------------------------


def test_payload_minimal_and_full() -> None:
    assert github_api.commit_status_payload("success", "rook-approved") == {
        "state": "success",
        "context": "rook-approved",
    }
    assert github_api.commit_status_payload(
        "failure", "c", description="d", target_url="https://x"
    ) == {
        "state": "failure",
        "context": "c",
        "description": "d",
        "target_url": "https://x",
    }


def test_payload_rejects_bad_state_and_empty_context() -> None:
    with pytest.raises(ValueError, match="state must be one of"):
        github_api.commit_status_payload("approved", "c")
    with pytest.raises(ValueError, match="context must not be empty"):
        github_api.commit_status_payload("success", "  ")


def test_states_are_exactly_the_four() -> None:
    assert github_api.COMMIT_STATUS_STATES == (
        "success",
        "failure",
        "pending",
        "error",
    )


@pytest.mark.parametrize(
    ("value", "full", "short"),
    [
        (SHA, True, False),
        (SHA.upper(), True, False),
        (SHA[:7], False, True),
        (SHA[:39], False, True),
        (SHA + "0", False, False),
        ("abc", False, False),
        ("main", False, False),
        ("g" * 40, False, False),
        ("", False, False),
    ],
)
def test_sha_shapes(value: str, full: bool, short: bool) -> None:
    assert github_api.is_full_sha(value) is full
    assert github_api.is_short_sha(value) is short


def test_commit_status_create_posts_to_statuses_endpoint() -> None:
    resp = MagicMock()
    resp.read.return_value = b'{"id": 1}'
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=resp) as mock_open:
        cp = github_api.commit_status_create(
            REPO, SHA, "tok", {"state": "success", "context": "rook-approved"}
        )
    assert cp.returncode == 0
    req = mock_open.call_args[0][0]
    assert req.get_method() == "POST"
    assert req.full_url == f"https://api.github.com/repos/{REPO}/statuses/{SHA}"
    assert json.loads(req.data) == {"state": "success", "context": "rook-approved"}


def test_http_error_reason_from_real_http_error() -> None:
    err = urllib.error.HTTPError(
        url="u",
        code=422,
        msg="Unprocessable",
        hdrs=None,  # type: ignore[arg-type]
        fp=BytesIO(
            b'{"message":"Validation Failed","errors":'
            b'[{"resource":"Status","code":"custom","message":"No commit found for SHA: x"}]}'
        ),
    )
    with patch("urllib.request.urlopen", side_effect=err):
        cp = github_api.commit_status_create(REPO, SHA, "tok", {"state": "success"})
    assert github_api.http_error_reason(cp, "fb") == (
        "HTTP 422: Validation Failed (No commit found for SHA: x)"
    )


def test_http_error_reason_plain_text_and_fallback() -> None:
    assert github_api.http_error_reason(
        _cp(rc=1, stderr="<urlopen error x>\n"), "fb"
    ) == ("<urlopen error x>")
    assert github_api.http_error_reason(_cp(rc=500, stderr=""), "fb") == "HTTP 500: fb"


def test_commit_resolve_sha_ok_and_bad_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRest(
        {("GET", f"/repos/{REPO}/commits/49a397e"): _cp({"sha": SHA.upper()})}
    )
    monkeypatch.setattr(github_api, "rest", fake)
    cp = github_api.commit_resolve_sha(REPO, "49a397e", "tok")
    assert (cp.returncode, cp.stdout) == (0, SHA)
    fake.responses[("GET", f"/repos/{REPO}/commits/49a397e")] = _cp({"sha": "nope"})
    cp = github_api.commit_resolve_sha(REPO, "49a397e", "tok")
    assert cp.returncode == 1 and "Unexpected commit response" in cp.stderr


# --- CLI --------------------------------------------------------------------


def test_cli_dry_run_prints_exact_request_and_sends_nothing(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _run(
        "--sha",
        SHA,
        "--state",
        "success",
        "--description",
        "fake approval from a PAT",
        "--target-url",
        "https://example.invalid/x",
        "--dry-run",
    )
    assert rc == 0
    assert fake_rest.calls == []
    out = capsys.readouterr().out
    lines = [ln.removeprefix("[dry-run] ") for ln in out.splitlines()]
    assert lines[0] == f"POST /repos/{REPO}/statuses/{SHA}"
    body = json.loads("\n".join(lines[1:-2]))
    assert body == {
        "state": "success",
        "context": "rook-approved",
        "description": "fake approval from a PAT",
        "target_url": "https://example.invalid/x",
    }
    assert lines[-2] == "nothing sent"
    assert "not a check run" in lines[-1]


def test_cli_dry_run_short_sha_does_not_resolve(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _run("--sha", "49a397e", "--state", "pending", "--dry-run")
    assert rc == 0
    assert fake_rest.calls == []
    captured = capsys.readouterr()
    assert f"POST /repos/{REPO}/statuses/49a397e" in captured.out
    assert "not resolved" in captured.err


def test_cli_posts_status_with_full_sha(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _run("--sha", SHA.upper(), "--state", "success")
    assert rc == 0
    assert fake_rest.calls == [
        (
            "POST",
            f"/repos/{REPO}/statuses/{SHA}",
            {"state": "success", "context": "rook-approved"},
        )
    ]
    out = capsys.readouterr().out
    assert f"Status posted: rook-approved=success on {SHA} (id 11, by blairg23)" in out
    assert "not a check run" in out


def test_cli_resolves_short_sha_then_posts(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_rest.responses[("GET", f"/repos/{REPO}/commits/49a397e")] = _cp({"sha": SHA})
    rc = _run("--sha", "49a397e", "--state", "failure")
    assert rc == 0
    assert [(m, e) for m, e, _ in fake_rest.calls] == [
        ("GET", f"/repos/{REPO}/commits/49a397e"),
        ("POST", f"/repos/{REPO}/statuses/{SHA}"),
    ]
    assert f"Resolved 49a397e -> {SHA}" in capsys.readouterr().out


def test_cli_short_sha_resolve_failure_is_one_line(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_rest.responses[("GET", f"/repos/{REPO}/commits/deadbee")] = _cp(
        rc=422, stderr='{"message":"No commit found for SHA: deadbee"}'
    )
    rc = _run("--sha", "deadbee", "--state", "success")
    assert rc == 1
    assert len(fake_rest.calls) == 1
    err = capsys.readouterr().err.strip()
    assert err == (
        "error: resolving 'deadbee': HTTP 422: No commit found for SHA: deadbee"
    )


@pytest.mark.parametrize(
    ("rc_http", "body", "expected"),
    [
        (
            401,
            '{"message":"Bad credentials","status":"401"}',
            "HTTP 401: Bad credentials",
        ),
        (404, '{"message":"Not Found"}', "HTTP 404: Not Found"),
        (
            422,
            '{"message":"Validation Failed","errors":[{"code":"invalid"}]}',
            "HTTP 422: Validation Failed (invalid)",
        ),
        (1, "<urlopen error [Errno -2] Name or service not known>", "<urlopen error"),
    ],
)
def test_cli_http_errors_one_line_nonzero(
    fake_rest: FakeRest,
    capsys: pytest.CaptureFixture[str],
    rc_http: int,
    body: str,
    expected: str,
) -> None:
    fake_rest.responses[("POST", f"/repos/{REPO}/statuses/{SHA}")] = _cp(
        rc=rc_http, stderr=body
    )
    rc = _run("--sha", SHA, "--state", "success")
    assert rc == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err.startswith(f"error: POST /repos/{REPO}/statuses/{SHA}: {expected}")


@pytest.mark.parametrize("bad", ["xyz", "main", SHA + "a", "g" * 40, "abc"])
def test_cli_rejects_bad_sha(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    rc = _run("--sha", bad, "--state", "success")
    assert rc == 2
    assert fake_rest.calls == []
    assert "--sha must be 40 hex characters" in capsys.readouterr().err


def test_cli_rejects_bad_state(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run("--sha", SHA, "--state", "approved")
    assert excinfo.value.code == 2
    assert fake_rest.calls == []
    assert "invalid choice: 'approved'" in capsys.readouterr().err


def test_cli_rejects_empty_context(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(
        [
            "pr",
            "status",
            "--repo",
            REPO,
            "--sha",
            SHA,
            "--state",
            "success",
            "--context",
            " ",
        ]
    )
    assert rc == 2
    assert fake_rest.calls == []
    assert "context must not be empty" in capsys.readouterr().err


def test_cli_success_with_unexpected_body_still_exits_0(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_rest.responses[("POST", f"/repos/{REPO}/statuses/{SHA}")] = _cp("not json")
    assert _run("--sha", SHA, "--state", "error") == 0
    assert "(id ?, by ?)" in capsys.readouterr().out


# --- gate context guard (Rook re-review on #391) ---------------------------


def _run_ctx(context: str, *extra: str) -> int:
    return main(
        [
            "pr",
            "status",
            "--repo",
            REPO,
            "--sha",
            SHA,
            "--state",
            "success",
            "--context",
            context,
            *extra,
        ]
    )


@pytest.mark.parametrize(
    "context", ["rook-approved", "Rook-Approved", " rook-approved"]
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_refuses_gate_context_without_flag(
    fake_rest: FakeRest,
    capsys: pytest.CaptureFixture[str],
    context: str,
    dry_run: bool,
) -> None:
    rc = _run_ctx(context, *(["--dry-run"] if dry_run else []))
    assert rc == 2
    assert fake_rest.calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "is the merge gate's required check" in captured.err
    assert "personal token is only for the gate test" in captured.err
    assert "--allow-gate-context" in captured.err


def test_cli_allows_gate_context_with_flag(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _run_ctx("rook-approved", "--allow-gate-context")
    assert rc == 0
    assert fake_rest.calls == [
        (
            "POST",
            f"/repos/{REPO}/statuses/{SHA}",
            {"state": "success", "context": "rook-approved"},
        )
    ]
    assert "Status posted: rook-approved=success" in capsys.readouterr().out


@pytest.mark.parametrize("context", ["ci/build", "check-sop", "rook-approved-test"])
def test_cli_other_contexts_need_no_flag(
    fake_rest: FakeRest, capsys: pytest.CaptureFixture[str], context: str
) -> None:
    rc = _run_ctx(context)
    assert rc == 0
    assert [c[2] for c in fake_rest.calls] == [{"state": "success", "context": context}]
    assert "merge gate" not in capsys.readouterr().err


def test_gate_status_contexts_come_from_gate_profiles() -> None:
    from repo_scaffold.create_ops import GATE_STATUS_CONTEXTS

    assert GATE_STATUS_CONTEXTS == frozenset({"rook-approved"})
