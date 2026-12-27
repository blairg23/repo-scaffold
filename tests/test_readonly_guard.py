"""ghs_ (GitHub App installation) tokens are read-only in rs.

Proves: every subcommand outside the read-only allowlist is refused before any
network or subprocess call, the HTTP layer refuses non-read requests, reads
still work, other tokens are unaffected, and the token value is never printed.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import pytest

from repo_scaffold import cli, github_api, readonly_guard
from repo_scaffold.readonly_guard import (
    READ_ONLY_COMMANDS,
    app_token_keys,
    graphql_is_read,
    refusal,
)

APP_TOKEN = "ghs_SECRETappTOKENdoNOTprint0123456789"
PAT = "ghp_SECRETpatTOKENdoNOTprint0123456789"
TOKEN_VARS = [
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "github_token",
    "GH_TOKEN_ENKITHOTH",
    "GITHUB_TOKEN_BLAIRG23",
]


def _all_commands() -> list[tuple[str, str | None]]:
    parser = cli.build_parser()
    out: list[tuple[str, str | None]] = []
    top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    for mode, sub_parser in top.choices.items():
        subs = [
            a for a in sub_parser._actions if isinstance(a, argparse._SubParsersAction)
        ]
        if not subs:
            out.append((mode, None))
            continue
        for name in subs[0].choices:
            out.append((mode, name))
    return out


ALL = _all_commands()
WRITES = [c for c in ALL if c not in READ_ONLY_COMMANDS]


def _ns(mode: str, sub: str | None) -> argparse.Namespace:
    ns = argparse.Namespace(mode=mode)
    if sub is not None:
        setattr(ns, f"{mode.replace('-', '_')}_command", sub)
    return ns


def test_allowlist_names_real_commands() -> None:
    missing = READ_ONLY_COMMANDS - set(ALL)
    assert not missing, f"allowlist names commands rs does not have: {missing}"


def test_known_writes_are_not_allowlisted() -> None:
    for cmd in [
        ("pr", "comment"),
        ("pr", "merge"),
        ("pr", "create"),
        ("pr", "react"),
        ("pr", "resolve-thread"),
        ("pr", "rerun"),
        ("issue", "create"),
        ("issue", "comment"),
        ("issue", "close"),
        ("auth", "configure"),
        ("apply", "rules"),
        ("sync", "rules"),
        ("label", "create"),
    ]:
        assert cmd in ALL
        assert cmd not in READ_ONLY_COMMANDS


@pytest.mark.parametrize("var", TOKEN_VARS)
@pytest.mark.parametrize("cmd", WRITES, ids=lambda c: " ".join(x for x in c if x))
def test_every_non_read_command_refused(cmd, var) -> None:
    msg = refusal(_ns(*cmd), {var: APP_TOKEN})
    assert msg is not None
    assert var in msg
    assert APP_TOKEN not in msg and "SECRET" not in msg


@pytest.mark.parametrize("cmd", sorted(READ_ONLY_COMMANDS))
def test_read_commands_allowed(cmd) -> None:
    assert refusal(_ns(*cmd), {"GH_TOKEN": APP_TOKEN}) is None


@pytest.mark.parametrize("cmd", WRITES[:10] + [("pr", "merge"), ("issue", "create")])
def test_non_app_tokens_unaffected(cmd) -> None:
    assert refusal(_ns(*cmd), {"GH_TOKEN": PAT, "GITHUB_TOKEN": "gho_x"}) is None


def test_app_token_detected_with_whitespace_and_owner_vars() -> None:
    env = {"GH_TOKEN": PAT, "GITHUB_TOKEN_ROOK": "  " + APP_TOKEN, "OTHER": APP_TOKEN}
    assert app_token_keys(env) == ["GITHUB_TOKEN_ROOK"]


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "comment", "--repo", "o/r", "--pr-number", "1", "--body", "hi"],
        ["pr", "merge", "--repo", "o/r", "--pr-number", "1"],
        ["issue", "create", "--repo", "o/r", "--title", "t", "--body", "b"],
        ["pr", "rerun", "--repo", "o/r", "--pr-number", "1"],
        ["auth", "configure"],
    ],
)
def test_main_refuses_before_any_io(argv, monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    for k in TOKEN_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GH_TOKEN", APP_TOKEN)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(urllib.request, "urlopen") as net, mock.patch.object(
        subprocess, "run"
    ) as run, mock.patch.object(subprocess, "Popen") as popen, redirect_stdout(
        out
    ), redirect_stderr(
        err
    ):
        try:
            code = cli.main(argv)
        except SystemExit as exc:  # argparse errors would also be a fail
            code = exc.code
    assert code == 2, err.getvalue()
    assert "Refused" in err.getvalue()
    net.assert_not_called()
    run.assert_not_called()
    popen.assert_not_called()
    assert APP_TOKEN not in out.getvalue() + err.getvalue()
    assert "SECRET" not in out.getvalue() + err.getvalue()


# --- HTTP layer ------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_http_refuses_rest_writes(method) -> None:
    with mock.patch.object(urllib.request, "urlopen") as net:
        cp = github_api._http(
            method, "https://api.github.com/repos/o/r/issues", APP_TOKEN, {"title": "x"}
        )
    assert cp.returncode == 2
    assert "Refused" in cp.stderr and APP_TOKEN not in cp.stderr
    net.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        'mutation { resolveReviewThread(input:{threadId:"x"}) { thread { id } } }',
        "  # leading comment\n mutation M { addComment(input:{}) { clientMutationId } }",
        "subscription { x }",
        "",
    ],
)
def test_http_refuses_graphql_mutations(query) -> None:
    with mock.patch.object(urllib.request, "urlopen") as net:
        cp = github_api._http(
            "POST", github_api._GITHUB_GRAPHQL, APP_TOKEN, {"query": query}
        )
    assert cp.returncode == 2
    net.assert_not_called()


def _fake_resp(payload: object):
    resp = mock.MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__.return_value = resp
    return resp


@pytest.mark.parametrize(
    "method,url,data",
    [
        ("GET", "https://api.github.com/repos/o/r/commits/abc/check-runs", None),
        (
            "POST",
            github_api._GITHUB_GRAPHQL,
            {"query": "query Q($n:Int!) { viewer { login } }"},
        ),
        ("POST", github_api._GITHUB_GRAPHQL, {"query": "# c\n{ viewer { login } }"}),
    ],
)
def test_http_allows_reads(method, url, data) -> None:
    with mock.patch.object(
        urllib.request, "urlopen", return_value=_fake_resp({"ok": 1})
    ) as net:
        cp = github_api._http(method, url, APP_TOKEN, data)
    assert cp.returncode == 0
    net.assert_called_once()


def test_http_pat_writes_unaffected() -> None:
    with mock.patch.object(
        urllib.request, "urlopen", return_value=_fake_resp({})
    ) as net:
        cp = github_api._http(
            "POST", "https://api.github.com/repos/o/r/issues", PAT, {"title": "x"}
        )
    assert cp.returncode == 0
    net.assert_called_once()


def test_graphql_is_read_rejects_non_mapping() -> None:
    assert not graphql_is_read(None)
    assert not graphql_is_read({"query": 1})
    assert not graphql_is_read({"query": "queryX { a }"})  # not the 'query' keyword


@pytest.mark.parametrize(
    "query",
    [
        # Rook's case: harmless first op, operationName picks the mutation.
        "query A { viewer { login } } mutation B { addComment(input: {}) { clientMutationId } }",
        "{ viewer { login } }\nmutation B { x }",
        "query A { a }\nsubscription S { s }",
        # a '#' inside a string must not hide a later mutation from the check
        'query A { f(x: "#") { a } } mutation B { x }',
        "query A { a } # mutation B { x }",  # fail closed: comments count too
        "query A { a } MUTATION B { x }",
    ],
)
def test_graphql_multi_operation_with_write_is_refused(query: str) -> None:
    data = {"query": query, "operationName": "B"}
    assert not graphql_is_read(data)
    with mock.patch.object(urllib.request, "urlopen") as net:
        cp = github_api._http("POST", github_api._GITHUB_GRAPHQL, APP_TOKEN, data)
    assert cp.returncode == 2
    net.assert_not_called()


def test_graphql_multi_query_document_still_reads() -> None:
    assert graphql_is_read(
        {"query": "query A { a } query B { b }", "operationName": "B"}
    )


# --- commit_id in pr reviews ----------------------------------------------


def test_pr_reviews_includes_commit_id() -> None:
    raw = [
        {
            "id": 1,
            "user": {"login": "rook-meowy-review[bot]"},
            "state": "APPROVED",
            "submitted_at": "t",
            "commit_id": "abc123",
            "body": "",
        }
    ]
    with mock.patch.object(
        github_api, "rest_paginated", return_value=github_api._ok(json.dumps(raw))
    ):
        cp = github_api.pr_reviews("o/r", 5, "tok")
    items = json.loads(cp.stdout)
    assert items[0]["commit_id"] == "abc123"
    assert items[0]["user"] == "rook-meowy-review[bot]"


# --- ghs_ token resolved late from a target checkout's .env (Codex P2) -------


@pytest.fixture(autouse=True)
def _reset_active_command():
    readonly_guard._ACTIVE = None
    yield
    readonly_guard._ACTIVE = None


def _target_with_app_env(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / ".env").write_text(f"GH_TOKEN={APP_TOKEN}\n")
    work = tmp_path / "work"
    work.mkdir()
    return target, work


@pytest.mark.parametrize(
    "argv_tail",
    [
        ["auth", "configure", "--path"],
        ["workspace", "configure-auth", "--path"],
        ["repo", "pull", "--path"],
    ],
)
def test_main_refuses_app_token_in_target_dotenv(
    argv_tail, monkeypatch, tmp_path
) -> None:
    target, work = _target_with_app_env(tmp_path)
    monkeypatch.chdir(work)
    for k in TOKEN_VARS:
        monkeypatch.delenv(k, raising=False)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(urllib.request, "urlopen") as net, mock.patch.object(
        subprocess, "run"
    ) as run, mock.patch.object(subprocess, "Popen") as popen, redirect_stdout(
        out
    ), redirect_stderr(
        err
    ):
        try:
            code = cli.main([*argv_tail, str(target)])
        except SystemExit as exc:
            code = exc.code
    assert code == 2, err.getvalue()
    assert "Refused" in err.getvalue() and "GH_TOKEN" in err.getvalue()
    net.assert_not_called()
    run.assert_not_called()
    popen.assert_not_called()
    assert APP_TOKEN not in out.getvalue() + err.getvalue()


def test_dotenv_refusal_allows_reads_and_pats(tmp_path, monkeypatch) -> None:
    target, work = _target_with_app_env(tmp_path)
    monkeypatch.chdir(work)
    ns = cli.build_parser().parse_args(
        ["pr", "view", "--repo", "o/r", "--pr-number", "1"]
    )
    ns.path = str(target)
    assert readonly_guard.dotenv_refusal(ns) is None  # reads are fine with ghs_
    (target / ".env").write_text(f"GH_TOKEN={PAT}\n")
    ns = cli.build_parser().parse_args(["auth", "configure", "--path", str(target)])
    assert readonly_guard.dotenv_refusal(ns) is None  # PATs are unaffected


def test_check_resolved_only_bites_inside_a_write_command() -> None:
    readonly_guard.check_resolved(APP_TOKEN)  # library use: no active command
    readonly_guard._ACTIVE = ("pr", "view")
    readonly_guard.check_resolved(APP_TOKEN)  # read command
    readonly_guard._ACTIVE = ("pr", "comment")
    readonly_guard.check_resolved(PAT)  # PAT
    with pytest.raises(SystemExit) as exc:
        readonly_guard.check_resolved(APP_TOKEN)
    assert exc.value.code == 2


def test_token_from_repo_refuses_late_app_token(tmp_path, monkeypatch) -> None:
    target, work = _target_with_app_env(tmp_path)
    monkeypatch.chdir(work)
    for k in TOKEN_VARS:
        monkeypatch.delenv(k, raising=False)
    assert github_api.token_from_repo(target) == APP_TOKEN  # library use unchanged
    readonly_guard._ACTIVE = ("issue", "create")
    err = io.StringIO()
    with redirect_stderr(err), pytest.raises(SystemExit):
        github_api.token_from_repo(target)
    assert APP_TOKEN not in err.getvalue()


def test_path_attrs_cover_every_path_option() -> None:
    """A new --path-like option must be added to _PATH_ATTRS or the .env check misses it."""
    found = set()

    def walk(parser: argparse.ArgumentParser) -> None:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    walk(sub)
            elif "--path" in action.option_strings:
                found.add(action.dest)

    walk(cli.build_parser())
    assert found and found <= set(readonly_guard._PATH_ATTRS), found
