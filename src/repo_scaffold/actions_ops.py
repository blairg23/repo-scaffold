"""Read-only GitHub Actions helpers (RS#433).

Two reads, both usable with a fine-grained token that has "Actions: read":

* ``workflow_runs``: the workflow's own record (path, state) plus its runs,
  filtered by branch / event / status.
* ``artifact_download``: one named artifact of one run, downloaded and
  extracted safely.
* ``pr_files``: the files a PR changes (``rs pr files``), with renames, checked
  against the PR's own ``changed_files`` count so a cut-off list is an error.

Every error string is scrubbed of the token before it leaves this module, and
the artifact zip is fetched in two hops so the Authorization header never goes
to the blob-storage host GitHub redirects to (the zip endpoint answers 302 with
a short-lived URL: https://docs.github.com/en/rest/actions/artifacts#download-an-artifact,
checked 2026-12-27).
"""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from .github_api import _GITHUB_API, _err, _headers, _ok, rest

# Artifact zips we accept. The rook-check-audit export is a few KB; this cap
# only stops a hostile or broken artifact from filling the disk.
MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024
MAX_MEMBERS = 1000

_RUN_FIELDS = (
    "id",
    "name",
    "path",
    "workflow_id",
    "event",
    "head_branch",
    "head_sha",
    "status",
    "conclusion",
    "run_attempt",
    "created_at",
    "updated_at",
    "run_started_at",
    "html_url",
)


def scrub(text: str | None, token: str | None) -> str:
    """Remove the token (and its Bearer form) from any text we print."""
    text = (text or "").strip()
    if token:
        text = text.replace(token, "***")
    return text


def _fail(msg: str, token: str | None, returncode: int = 1):
    return _err(scrub(msg, token), returncode=returncode)


def _get_json(endpoint: str, token: str) -> tuple[object | None, str | None, int]:
    cp = rest("GET", endpoint, token)
    if cp.returncode != 0:
        return None, scrub(cp.stderr or f"GET {endpoint} failed", token), cp.returncode
    try:
        return json.loads(cp.stdout or "null"), None, 0
    except json.JSONDecodeError:
        return None, f"GET {endpoint}: response was not JSON", 1


def workflow_runs(
    repo: str,
    workflow: str,
    token: str,
    *,
    branch: str | None = None,
    event: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> subprocess.CompletedProcess[str]:
    """Return ``{"workflow": {...}, "runs": [...]}`` as JSON on stdout.

    ``workflow`` is a workflow file name (``audit.yml``) or numeric id.
    A missing workflow is an error, never an empty list: the returned
    CompletedProcess carries the HTTP status (404) and the error text says
    "Not Found", so callers can tell "deleted" from "no runs yet". The CLI
    maps every non-usage failure (404, 403, network) to exit 1; read stderr
    for the reason.
    """
    if limit < 1 or limit > 100:
        return _fail("--limit must be between 1 and 100", token, 2)
    wf_ref = urllib.parse.quote(str(workflow), safe="")
    wf, err, rc = _get_json(f"/repos/{repo}/actions/workflows/{wf_ref}", token)
    if err:
        return _fail(f"workflow {workflow!r}: {err}", token, rc or 1)
    if not isinstance(wf, dict):
        return _fail(f"workflow {workflow!r}: unexpected response", token)

    params: dict[str, str] = {"per_page": str(limit)}
    if branch:
        params["branch"] = branch
    if event:
        params["event"] = event
    if status:
        params["status"] = status
    query = urllib.parse.urlencode(params)
    data, err, rc = _get_json(
        f"/repos/{repo}/actions/workflows/{wf_ref}/runs?{query}", token
    )
    if err:
        return _fail(f"runs for {workflow!r}: {err}", token, rc or 1)
    if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
        return _fail(f"runs for {workflow!r}: unexpected response", token)

    runs = [
        {k: run.get(k) for k in _RUN_FIELDS}
        for run in data["workflow_runs"]
        if isinstance(run, dict)
    ]
    out = {
        "workflow": {
            "id": wf.get("id"),
            "name": wf.get("name"),
            "path": wf.get("path"),
            "state": wf.get("state"),
        },
        "total_count": data.get("total_count"),
        "runs": runs,
    }
    return _ok(json.dumps(out))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stop at the first redirect so we can re-request without credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _fetch_zip(url: str, token: str) -> tuple[bytes | None, str | None]:
    """GET the artifact zip: authenticated hop to api.github.com, then an
    unauthenticated GET of the signed URL it redirects to."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers=_headers(token), method="GET")
    location: str | None = None
    try:
        with opener.open(req) as resp:  # no redirect: GitHub served it directly
            return _read_capped(resp)
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            location = exc.headers.get("Location")
        else:
            raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
            return None, f"HTTP {exc.code}: {raw or exc.reason}"
    except urllib.error.URLError as exc:
        return None, f"network error: {exc.reason}"
    if not location or not location.startswith("https://"):
        return None, "artifact download did not redirect to an https URL"
    # Second hop: signed URL, no Authorization header.
    try:
        with urllib.request.urlopen(urllib.request.Request(location)) as resp:
            return _read_capped(resp)
    except urllib.error.HTTPError as exc:
        return None, f"artifact blob HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, f"artifact blob network error: {exc.reason}"


def _read_capped(resp) -> tuple[bytes | None, str | None]:  # noqa: ANN001
    data = resp.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        return None, f"artifact zip larger than {MAX_ZIP_BYTES} bytes"
    return data, None


def safe_extract(data: bytes, dest: Path) -> tuple[list[str] | None, str | None]:
    """Extract a zip into ``dest``; refuse absolute paths, ``..``, symlinks,
    too many members and oversize content. Nothing is written on refusal."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None, "artifact is not a valid zip"
    infos = zf.infolist()
    if len(infos) > MAX_MEMBERS:
        return None, f"artifact has more than {MAX_MEMBERS} files"
    total = 0
    plan: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    for info in infos:
        name = info.filename.replace("\\", "/")
        p = PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
            return None, f"refusing unsafe path in artifact: {info.filename!r}"
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            return None, f"refusing symlink in artifact: {info.filename!r}"
        total += info.file_size
        if total > MAX_EXTRACTED_BYTES:
            return None, "artifact expands past the size limit"
        plan.append((info, p))
    # Resolve every target before writing anything, so a member that would
    # land outside dest (e.g. through a symlink already in dest) refuses the
    # whole artifact with nothing written. Callers should still pass a fresh,
    # empty dest: it is not cleared first.
    dest = dest.resolve()
    targets: list[tuple[zipfile.ZipInfo, PurePosixPath, Path]] = []
    for info, p in plan:
        target = (dest / Path(*p.parts)).resolve()
        if dest != target and dest not in target.parents:
            return None, f"refusing path outside destination: {info.filename!r}"
        targets.append((info, p, target))
    dest.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for info, p, target in targets:
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            out.write(src.read(info.file_size + 1)[: info.file_size])
        written.append(str(p))
    return written, None


def artifact_download(
    repo: str,
    run_id: int,
    name: str,
    dest: Path,
    token: str,
) -> subprocess.CompletedProcess[str]:
    """Download artifact ``name`` from run ``run_id`` and extract it to ``dest``.

    Fails unless exactly one unexpired artifact with that name belongs to that
    run. stdout is JSON describing the artifact and the run it came from.
    """
    query = urllib.parse.urlencode({"name": name, "per_page": "100"})
    data, err, rc = _get_json(
        f"/repos/{repo}/actions/runs/{int(run_id)}/artifacts?{query}", token
    )
    if err:
        return _fail(f"artifacts for run {run_id}: {err}", token, rc or 1)
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        return _fail(f"artifacts for run {run_id}: unexpected response", token)
    matches = [
        a
        for a in data["artifacts"]
        if isinstance(a, dict) and a.get("name") == name and not a.get("expired")
    ]
    if len(matches) != 1:
        return _fail(
            f"run {run_id}: expected exactly 1 unexpired artifact named {name!r}, "
            f"found {len(matches)}",
            token,
        )
    art = matches[0]
    wr = art.get("workflow_run") or {}
    if wr.get("id") != int(run_id):
        return _fail(f"artifact {art.get('id')} does not belong to run {run_id}", token)
    blob, err = _fetch_zip(
        f"{_GITHUB_API}/repos/{repo}/actions/artifacts/{int(art['id'])}/zip", token
    )
    if err or blob is None:
        return _fail(f"download artifact {art.get('id')}: {err}", token)
    files, err = safe_extract(blob, dest)
    if err or files is None:
        return _fail(err or "extract failed", token)
    out = {
        "artifact": {
            "id": art.get("id"),
            "name": art.get("name"),
            "size_in_bytes": art.get("size_in_bytes"),
            "created_at": art.get("created_at"),
            "expires_at": art.get("expires_at"),
        },
        "workflow_run": {
            "id": wr.get("id"),
            "head_branch": wr.get("head_branch"),
            "head_sha": wr.get("head_sha"),
        },
        "dest": str(dest.resolve()),
        "files": files,
    }
    return _ok(json.dumps(out))


_FILE_FIELDS = ("filename", "previous_filename", "status", "sha")
MAX_FILE_PAGES = 30  # GitHub lists at most 3000 files per PR


def pr_files(repo: str, number: int, token: str) -> subprocess.CompletedProcess[str]:
    """Files changed by one PR, trimmed to name / previous name / status / blob sha.

    Fails (never a partial list) if any page errors or if the total differs from
    the PR's ``changed_files``. A head push between the two reads shows up as a
    mismatch; callers retry later.
    """
    if number < 1:
        return _fail("--pr-number must be >= 1", token, 2)
    n = int(number)
    pr, err, rc = _get_json(f"/repos/{repo}/pulls/{n}", token)
    if err:
        return _fail(err, token, rc)
    if not isinstance(pr, dict) or not isinstance(pr.get("changed_files"), int):
        return _fail(f"PR #{n}: unexpected response", token)
    files: list[dict[str, object]] = []
    page = 1
    while True:
        if page > MAX_FILE_PAGES:
            return _fail(f"PR #{n}: more than {MAX_FILE_PAGES} pages of files", token)
        data, err, rc = _get_json(
            f"/repos/{repo}/pulls/{n}/files?per_page=100&page={page}", token
        )
        if err:
            return _fail(err, token, rc)
        if not isinstance(data, list):
            return _fail(f"PR #{n}: file list is not a list", token)
        for f in data:
            files.append({k: f.get(k) for k in _FILE_FIELDS if f.get(k) is not None})
        if len(data) < 100:
            break
        page += 1
    if len(files) != pr["changed_files"]:
        return _fail(
            f"PR #{n}: got {len(files)} files, GitHub says {pr['changed_files']}"
            " (list cut off or head moved; retry)",
            token,
        )
    head = pr.get("head") or {}
    return _ok(
        json.dumps(
            {
                "number": n,
                "state": pr.get("state"),
                "head_sha": head.get("sha"),
                "changed_files": pr["changed_files"],
                "files": files,
            }
        )
    )
