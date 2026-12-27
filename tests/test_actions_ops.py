"""rs actions runs / artifact-download (RS#433). All HTTP mocked."""

from __future__ import annotations

import io
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

import repo_scaffold.actions_ops as ops
from repo_scaffold.cli import main

TOKEN = "github_pat_FAKE0123456789abcdefTOKENVALUE"
REPO = "acme/widgets"


def _cp(stdout: object = "", rc: int = 0, stderr: str = "") -> Any:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return subprocess.CompletedProcess(
        args=[], returncode=rc, stdout=text, stderr=stderr
    )


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


WF = {
    "id": 7,
    "name": "audit",
    "path": ".github/workflows/audit.yml",
    "state": "active",
}
RUN = {
    "id": 101,
    "event": "schedule",
    "head_branch": "main",
    "head_sha": "a" * 40,
    "status": "completed",
    "conclusion": "success",
    "created_at": "2026-12-27T20:00:00Z",
    "output": {"summary": "free text must not leak"},
}


@pytest.fixture
def fake_rest(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []
    table: dict[str, Any] = {}

    def rest(method: str, endpoint: str, token: str, data: object = None):
        assert method == "GET"
        calls.append(endpoint)
        for prefix, resp in table.items():
            if endpoint.startswith(prefix):
                return resp
        return _cp(rc=404, stderr='{"message":"Not Found"}')

    monkeypatch.setattr(ops, "rest", rest)
    return table, calls


# ---------------------------------------------------------------- runs


def test_runs_returns_workflow_state_and_trimmed_runs(fake_rest) -> None:
    table, calls = fake_rest
    table[f"/repos/{REPO}/actions/workflows/audit.yml/runs"] = _cp(
        {"total_count": 1, "workflow_runs": [RUN]}
    )
    table[f"/repos/{REPO}/actions/workflows/audit.yml"] = _cp(WF)
    cp = ops.workflow_runs(REPO, "audit.yml", TOKEN, branch="main", event="schedule")
    assert cp.returncode == 0
    out = json.loads(cp.stdout)
    assert out["workflow"]["state"] == "active"
    assert out["runs"][0]["id"] == 101
    assert "output" not in out["runs"][0]
    assert "branch=main" in calls[-1] and "event=schedule" in calls[-1]


def test_runs_missing_workflow_is_an_error_not_empty(fake_rest) -> None:
    cp = ops.workflow_runs(REPO, "gone.yml", TOKEN)
    assert cp.returncode == 404
    assert "gone.yml" in cp.stderr


@pytest.mark.parametrize("rc", [401, 403])
def test_runs_auth_errors_never_show_token(fake_rest, rc: int) -> None:
    table, _ = fake_rest
    # Worst case: an upstream error body that echoes the token back.
    table[f"/repos/{REPO}/actions/workflows/"] = _cp(
        rc=rc, stderr=f'{{"message":"Bad credentials {TOKEN}"}}'
    )
    cp = ops.workflow_runs(REPO, "audit.yml", TOKEN)
    assert cp.returncode == rc
    assert TOKEN not in cp.stderr and TOKEN not in cp.stdout
    assert "***" in cp.stderr


def test_runs_limit_bounds() -> None:
    assert ops.workflow_runs(REPO, "a.yml", TOKEN, limit=0).returncode == 2
    assert ops.workflow_runs(REPO, "a.yml", TOKEN, limit=101).returncode == 2


# ---------------------------------------------------------------- download


def _artifacts(run_id: int = 101, name: str = "export", **extra: Any) -> dict:
    art = {
        "id": 555,
        "name": name,
        "expired": False,
        "size_in_bytes": 10,
        "workflow_run": {"id": run_id, "head_branch": "main", "head_sha": "a" * 40},
    }
    art.update(extra)
    return {"total_count": 1, "artifacts": [art]}


def test_download_extracts_and_reports_run(
    fake_rest, monkeypatch, tmp_path: Path
) -> None:
    table, _ = fake_rest
    table[f"/repos/{REPO}/actions/runs/101/artifacts"] = _cp(_artifacts())
    monkeypatch.setattr(
        ops, "_fetch_zip", lambda url, tok: (_zip({"checks.json": b"{}"}), None)
    )
    cp = ops.artifact_download(REPO, 101, "export", tmp_path / "out", TOKEN)
    assert cp.returncode == 0, cp.stderr
    out = json.loads(cp.stdout)
    assert out["files"] == ["checks.json"]
    assert out["workflow_run"]["id"] == 101
    assert (tmp_path / "out" / "checks.json").read_bytes() == b"{}"


def test_download_refuses_artifact_from_another_run(
    fake_rest, monkeypatch, tmp_path
) -> None:
    table, _ = fake_rest
    table[f"/repos/{REPO}/actions/runs/101/artifacts"] = _cp(_artifacts(run_id=999))
    monkeypatch.setattr(ops, "_fetch_zip", lambda *a: pytest.fail("must not download"))
    cp = ops.artifact_download(REPO, 101, "export", tmp_path, TOKEN)
    assert cp.returncode != 0 and "does not belong" in cp.stderr


@pytest.mark.parametrize(
    "payload",
    [
        {"total_count": 0, "artifacts": []},
        _artifacts(expired=True),
        {"total_count": 2, "artifacts": _artifacts()["artifacts"] * 2},
    ],
)
def test_download_needs_exactly_one_live_artifact(
    fake_rest, monkeypatch, tmp_path, payload
) -> None:
    table, _ = fake_rest
    table[f"/repos/{REPO}/actions/runs/101/artifacts"] = _cp(payload)
    monkeypatch.setattr(ops, "_fetch_zip", lambda *a: pytest.fail("must not download"))
    cp = ops.artifact_download(REPO, 101, "export", tmp_path, TOKEN)
    assert cp.returncode != 0 and "exactly 1" in cp.stderr


@pytest.mark.parametrize("rc", [401, 403])
def test_download_auth_errors_never_show_token(fake_rest, tmp_path, rc: int) -> None:
    table, _ = fake_rest
    table[f"/repos/{REPO}/actions/runs/101/artifacts"] = _cp(
        rc=rc, stderr=f"denied for {TOKEN}"
    )
    cp = ops.artifact_download(REPO, 101, "export", tmp_path, TOKEN)
    assert cp.returncode == rc
    assert TOKEN not in cp.stderr


@pytest.mark.parametrize(
    "name", ["../evil.txt", "/etc/evil", "a/../../evil", "C:/evil", "..\\evil"]
)
def test_safe_extract_refuses_unsafe_paths(tmp_path: Path, name: str) -> None:
    files, err = ops.safe_extract(_zip({"ok.txt": b"1", name: b"x"}), tmp_path / "d")
    assert files is None and err
    assert not (tmp_path / "d").exists() or not any((tmp_path / "d").iterdir())


def test_safe_extract_refuses_symlink(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "/etc/passwd")
    files, err = ops.safe_extract(buf.getvalue(), tmp_path)
    assert files is None and "symlink" in err


def test_fetch_zip_drops_auth_on_redirect(monkeypatch) -> None:
    """First hop carries the token; the signed blob URL must not."""
    import urllib.error
    import urllib.request

    seen: list[tuple[str, str | None]] = []

    class Opener:
        def open(self, req):
            seen.append((req.full_url, req.get_header("Authorization")))
            hdrs = {"Location": "https://blob.example/signed?sig=1"}
            raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, None)

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req):
        seen.append((req.full_url, req.get_header("Authorization")))
        return Resp(b"ZIPDATA")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: Opener())
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    data, err = ops._fetch_zip("https://api.github.com/x/zip", TOKEN)
    assert err is None and data == b"ZIPDATA"
    assert seen[0][1] == f"Bearer {TOKEN}"
    assert seen[1] == ("https://blob.example/signed?sig=1", None)


# ---------------------------------------------------------------- CLI


def test_cli_runs_json_and_error_exit(fake_rest, monkeypatch, capsys) -> None:
    table, _ = fake_rest
    monkeypatch.setattr("repo_scaffold.cli._token_for_target_repo", lambda r: TOKEN)
    table[f"/repos/{REPO}/actions/workflows/audit.yml/runs"] = _cp(
        {"total_count": 1, "workflow_runs": [RUN]}
    )
    table[f"/repos/{REPO}/actions/workflows/audit.yml"] = _cp(WF)
    rc = main(["actions", "runs", "--repo", REPO, "--workflow", "audit.yml", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["id"] == 101

    table.clear()
    table[f"/repos/{REPO}/actions/workflows/"] = _cp(rc=403, stderr=f"no {TOKEN}")
    rc = main(["actions", "runs", "--repo", REPO, "--workflow", "audit.yml"])
    err = capsys.readouterr()
    assert rc == 1
    assert TOKEN not in err.err and TOKEN not in err.out


# ---------------------------------------------------------------- pr files

PRV = f"/repos/{REPO}/pulls/7"
FILES = f"/repos/{REPO}/pulls/7/files?per_page=100&page="


def _pr(changed: int) -> dict:
    return {"number": 7, "state": "open", "changed_files": changed, "head": {"sha": "a" * 40}}


def _f(name: str, **extra: Any) -> dict:
    return {"filename": name, "status": "modified", "sha": "b" * 40, "patch": "@@ secret diff", **extra}


def test_pr_files_lists_renames_and_trims(fake_rest) -> None:
    table, _ = fake_rest
    table[FILES + "1"] = _cp(
        [_f("a.py"), _f(".github/workflows/x.yml", status="renamed", previous_filename=".github/workflows/rook-check-export.yml")]
    )
    table[PRV] = _cp(_pr(2))
    cp = ops.pr_files(REPO, 7, TOKEN)
    assert cp.returncode == 0, cp.stderr
    out = json.loads(cp.stdout)
    assert out["head_sha"] == "a" * 40 and out["changed_files"] == 2
    assert out["files"][1]["previous_filename"] == ".github/workflows/rook-check-export.yml"
    assert "patch" not in out["files"][0]


def test_pr_files_pages_through(fake_rest) -> None:
    table, calls = fake_rest
    table[FILES + "1"] = _cp([_f(f"f{i}") for i in range(100)])
    table[FILES + "2"] = _cp([_f("last")])
    table[PRV] = _cp(_pr(101))
    cp = ops.pr_files(REPO, 7, TOKEN)
    assert cp.returncode == 0, cp.stderr
    assert len(json.loads(cp.stdout)["files"]) == 101


def test_pr_files_count_mismatch_is_an_error(fake_rest) -> None:
    table, _ = fake_rest
    table[FILES + "1"] = _cp([_f("a.py")])
    table[PRV] = _cp(_pr(2))
    cp = ops.pr_files(REPO, 7, TOKEN)
    assert cp.returncode != 0 and "GitHub says 2" in cp.stderr and cp.stdout == ""


@pytest.mark.parametrize("code", [401, 403])
def test_pr_files_auth_errors_never_show_token(fake_rest, code) -> None:
    table, _ = fake_rest
    table[PRV] = _cp(rc=code, stderr=f'{{"message":"Bad credentials {TOKEN}"}}')
    cp = ops.pr_files(REPO, 7, TOKEN)
    assert cp.returncode == code
    assert TOKEN not in cp.stderr and TOKEN not in cp.stdout


def test_cli_pr_files_json_and_403(fake_rest, monkeypatch, capsys) -> None:
    table, _ = fake_rest
    monkeypatch.setattr("repo_scaffold.cli._token_for_target_repo", lambda r: TOKEN)
    table[FILES + "1"] = _cp([_f("a.py")])
    table[PRV] = _cp(_pr(1))
    rc = main(["pr", "files", "--repo", REPO, "--pr-number", "7", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["files"][0]["filename"] == "a.py"

    table.clear()
    table[PRV] = _cp(rc=403, stderr=f"denied {TOKEN}")
    rc = main(["pr", "files", "--repo", REPO, "--pr-number", "7"])
    err = capsys.readouterr()
    assert rc == 1
    assert TOKEN not in err.err and TOKEN not in err.out


def test_safe_extract_writes_nothing_when_a_later_member_escapes(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (dest / "link").symlink_to(outside, target_is_directory=True)
    data = _zip({"a_first.txt": b"1", "link/evil.txt": b"2"})
    files, err = ops.safe_extract(data, dest)
    assert files is None and "outside destination" in err
    assert not (dest / "a_first.txt").exists()
    assert not (outside / "evil.txt").exists()
