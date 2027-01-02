"""Tests for detecting credentials persisted into local git configuration."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from repo_scaffold import cli
from repo_scaffold.credentials_ops import (
    ConfigReadError,
    CredentialsCheckSummary,
    check_repository_credentials,
    scan_git_config,
    redact,
    strip_url_secret,
    url_has_secret,
)

SECRET = "ghp_ExampleSecretValue0123456789abcd"


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "checkout"
    d.mkdir()
    _git("init", "-q", ".", cwd=d)
    return d


def test_tokenless_remote_is_clean(repo: Path) -> None:
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert summary.clean
    assert summary.findings == []


def test_credentialed_remote_is_flagged(repo: Path) -> None:
    _git(
        "remote",
        "add",
        "origin",
        f"https://alice:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert not summary.clean
    assert [f.key for f in summary.findings] == ["remote.origin.url"]


def test_username_form_that_the_bare_clone_fix_missed_is_flagged(repo: Path) -> None:
    """b8a9f12 stripped the `x-token:` form; the real incident used a real login."""
    _git(
        "remote",
        "add",
        "origin",
        f"https://blairg23:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert [f.key for f in summary.findings] == ["remote.origin.url"]


def test_x_token_form_is_flagged(repo: Path) -> None:
    _git(
        "remote",
        "add",
        "origin",
        f"https://x-token:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert [f.key for f in summary.findings] == ["remote.origin.url"]


def test_ssh_style_userinfo_without_secret_is_not_flagged(repo: Path) -> None:
    """`git@host` has userinfo but no secret, and is the normal SSH remote shape."""
    _git("remote", "add", "origin", "ssh://git@github.com/o/r.git", cwd=repo)

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert summary.clean


def test_persisted_extraheader_is_flagged(repo: Path) -> None:
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
    _git(
        "config",
        "http.https://github.com/.extraheader",
        "AUTHORIZATION: basic eC1hY2Nlc3MtdG9rZW46Zm9v",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert [f.key for f in summary.findings] == ["http.https://github.com/.extraheader"]


def test_repo_without_persisted_extraheader_is_clean(repo: Path) -> None:
    """The supported form is an in-memory `-c` flag, which never lands in config."""
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert summary.clean


def test_bare_clone_config_under_repos_is_scanned(repo: Path) -> None:
    bare = repo / "repos" / "owner" / "name" / ".bare"
    bare.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "--bare", "."], cwd=bare, check=True, capture_output=True
    )
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            f"https://x-token:{SECRET}@github.com/o/r.git",
        ],
        cwd=bare,
        check=True,
        capture_output=True,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert not summary.clean
    assert any(".bare" in str(f.config_path) for f in summary.findings)


def test_secret_never_appears_in_output(repo: Path) -> None:
    _git(
        "remote",
        "add",
        "origin",
        f"https://alice:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )
    _git(
        "config",
        "http.https://github.com/.extraheader",
        f"AUTHORIZATION: basic {SECRET}",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    rendered = " ".join(f"{f.key} {f.detail} {f.config_path}" for f in summary.findings)
    assert SECRET not in rendered
    assert "<REDACTED>" in rendered


def test_missing_checkout_is_skipped_not_failed(tmp_path: Path) -> None:
    """--all across the registry routinely hits repos never cloned on this machine."""
    summary = check_repository_credentials(repo_dir=tmp_path / "absent", repo="o/r")

    assert summary.skipped is not None
    assert summary.findings == []


def test_non_git_directory_is_skipped(tmp_path: Path) -> None:
    summary = check_repository_credentials(repo_dir=tmp_path, repo="o/r")

    assert summary.skipped is not None


def test_fix_rewrites_origin_to_tokenless_url(repo: Path) -> None:
    _git(
        "remote",
        "add",
        "origin",
        f"https://alice:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    check_repository_credentials(
        repo_dir=repo, repo="o/r", fix=True, out=lambda _: None
    )

    after = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert after.stdout.strip() == "https://github.com/o/r.git"
    assert check_repository_credentials(repo_dir=repo, repo="o/r").clean


def test_fix_unsets_persisted_extraheader(repo: Path) -> None:
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
    _git(
        "config",
        "http.https://github.com/.extraheader",
        "AUTHORIZATION: basic eC1hY2Nlc3MtdG9rZW46Zm9v",
        cwd=repo,
    )

    check_repository_credentials(
        repo_dir=repo, repo="o/r", fix=True, out=lambda _: None
    )

    assert check_repository_credentials(repo_dir=repo, repo="o/r").clean


def test_fix_preserves_host_and_path_for_non_origin_remotes(repo: Path) -> None:
    _git(
        "remote",
        "add",
        "upstream",
        f"https://bob:{SECRET}@example.com/a/b.git",
        cwd=repo,
    )

    check_repository_credentials(
        repo_dir=repo, repo="o/r", fix=True, out=lambda _: None
    )

    after = subprocess.run(
        ["git", "remote", "get-url", "upstream"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert after.stdout.strip() == "https://example.com/a/b.git"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/o/r.git", False),
        (f"https://alice:{SECRET}@github.com/o/r.git", True),
        ("ssh://git@github.com/o/r.git", False),
        ("git@github.com:o/r.git", False),
    ],
)
def test_url_has_secret(url: str, expected: bool) -> None:
    assert url_has_secret(url) is expected


def test_strip_url_secret_is_a_noop_on_clean_urls() -> None:
    assert (
        strip_url_secret("https://github.com/o/r.git") == "https://github.com/o/r.git"
    )


def test_redact_masks_an_unparseable_value_entirely() -> None:
    """A bare token does not parse as a URL, so mask all of it rather than guess."""
    assert SECRET not in redact(SECRET)


def test_credentialed_pushurl_is_flagged(repo: Path) -> None:
    """`remote set-url --push` is a common push-only credential configuration."""
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
    _git(
        "remote",
        "set-url",
        "--add",
        "--push",
        "origin",
        f"https://alice:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert [f.key for f in summary.findings] == ["remote.origin.pushurl"]


def test_fix_strips_credentials_from_pushurl(repo: Path) -> None:
    _git("remote", "add", "origin", "https://github.com/o/r.git", cwd=repo)
    _git(
        "remote",
        "set-url",
        "--add",
        "--push",
        "origin",
        f"https://alice:{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    check_repository_credentials(
        repo_dir=repo, repo="o/r", fix=True, out=lambda _: None
    )

    assert check_repository_credentials(repo_dir=repo, repo="o/r").clean


def _write_included_config(path, secret):
    """Write a config file whose remote carries a credential.

    Built with explicit newline joins rather than an escaped literal so the
    fixture stays readable and does not depend on escaping surviving edits.
    """
    lines = [
        '[remote "sneaky"]',
        "\turl = https://alice:" + secret + "@github.com/o/r.git",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def test_credential_pulled_in_by_include_is_flagged(repo: Path, tmp_path: Path) -> None:
    """`--file` ignores includes by default, but git still honours them."""
    included = tmp_path / "extra.cfg"
    _write_included_config(included, SECRET)
    _git("config", "include.path", str(included), cwd=repo)

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert [f.key for f in summary.findings] == ["remote.sneaky.url"]


def test_finding_points_at_the_included_file_not_the_includer(
    repo: Path, tmp_path: Path
) -> None:
    """A finding has to name the file that actually needs editing."""
    included = tmp_path / "extra.cfg"
    _write_included_config(included, SECRET)
    _git("config", "include.path", str(included), cwd=repo)

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert summary.findings[0].config_path == included


def test_unreadable_config_is_an_error_not_a_pass(repo: Path) -> None:
    """A config git cannot parse means the repo was never actually checked."""
    (repo / ".git" / "config").write_text('[remote "o"\n  url = x\n', encoding="utf-8")

    summary = check_repository_credentials(repo_dir=repo, repo="o/r")

    assert summary.errors
    assert not summary.clean


def test_scan_git_config_raises_on_unreadable_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.cfg"
    bad.write_text("[section\n", encoding="utf-8")

    with pytest.raises(ConfigReadError):
        scan_git_config(bad)


# --- Rook's review of 2026-10-29, and what turned up while fixing it ---

CLEAN = "https://github.com/o/r.git"


def _values(path: Path, key: str) -> list[str]:
    cp = subprocess.run(
        ["git", "config", "--file", str(path), "--get-all", key],
        capture_output=True,
        text=True,
    )
    return cp.stdout.splitlines()


def _check(repo_dir: Path, fix: bool = False) -> CredentialsCheckSummary:
    return check_repository_credentials(
        repo_dir=repo_dir, repo="o/r", fix=fix, out=lambda _: None
    )


@pytest.mark.parametrize(
    "userinfo",
    [
        SECRET,
        f"{SECRET}:",
        f"{SECRET}:x-oauth-basic",
        "github_pat_ExampleSecretValue0123456789",
        "0123456789abcdef0123456789abcdef01234567",
        SECRET.replace("_", "%5F"),
        ":only-a-password",
        "alice:half@other",
    ],
)
def test_every_sign_in_form_is_found_masked_and_stripped(userinfo: str) -> None:
    url = f"https://{userinfo}@github.com/o/r.git"

    assert url_has_secret(url)
    assert redact(url) == "https://<REDACTED>@github.com/o/r.git"
    assert strip_url_secret(url) == CLEAN


def test_plain_username_is_not_a_secret() -> None:
    assert not url_has_secret("https://alice@github.com/o/r.git")


def test_ssh_url_keeps_its_username() -> None:
    assert strip_url_secret("ssh://git:pw@host/o/r.git") == "ssh://git@host/o/r.git"


@pytest.mark.parametrize("key", ["remote.origin.url", "remote.origin.pushurl"])
@pytest.mark.parametrize("included", [False, True])
def test_token_as_username_is_found_and_fixed(
    repo: Path, tmp_path: Path, key: str, included: bool
) -> None:
    path = repo / ".git" / "config"
    if included:
        path = tmp_path / "extra.cfg"
        _git("config", "include.path", str(path), cwd=repo)
    _git(
        "config",
        "--file",
        str(path),
        key,
        f"https://{SECRET}@github.com/o/r.git",
        cwd=repo,
    )

    assert [(f.config_path, f.key) for f in _check(repo).findings] == [(path, key)]
    assert [f.key for f in _check(repo, fix=True).fixed] == [key]
    assert _values(path, key) == [CLEAN]
    assert SECRET not in path.read_text()


def test_fix_keeps_every_value_of_a_multi_valued_key(repo: Path) -> None:
    path = repo / ".git" / "config"
    for url in (f"https://a:{SECRET}@one.test/r", "https://two.test/r", "git@x:r"):
        _git("config", "--add", "remote.origin.pushurl", url, cwd=repo)

    summary = _check(repo, fix=True)

    assert not summary.remaining
    assert _values(path, "remote.origin.pushurl") == [
        "https://one.test/r",
        "https://two.test/r",
        "git@x:r",
    ]


def test_fix_finds_a_remote_with_capitals_in_its_name(repo: Path) -> None:
    _git("remote", "add", "MyFork", f"https://a:{SECRET}@github.com/me/r", cwd=repo)

    assert not _check(repo, fix=True).remaining
    path = repo / ".git" / "config"
    assert _values(path, "remote.MyFork.url") == ["https://github.com/me/r"]


@pytest.mark.parametrize(
    "where", ["github.com/o/fork", "gitlab.test/o/r", "github.com/old/r.git"]
)
def test_fix_never_points_origin_at_another_repo(repo: Path, where: str) -> None:
    _git("remote", "add", "origin", f"https://a:{SECRET}@{where}", cwd=repo)

    _check(repo, fix=True)

    path = repo / ".git" / "config"
    assert _values(path, "remote.origin.url") == [f"https://{where}"]


def test_fix_keeps_headers_that_hold_no_sign_in(repo: Path) -> None:
    key = "http.https://github.com/.extraheader"
    for value in ("X-Trace: 1", f"AUTHORIZATION: bearer {SECRET}"):
        _git("config", "--add", key, value, cwd=repo)

    assert not _check(repo, fix=True).remaining
    assert _values(repo / ".git" / "config", key) == ["X-Trace: 1"]


@pytest.mark.parametrize(
    "value",
    [
        f"authorization: {SECRET}",
        f"Authorization:{SECRET}",
        f"AUTHORIZATION: basic {SECRET} more",
        f"X-Url: https://a:{SECRET}@h/ authorization: {SECRET}",
        f"https://a:b@h/?authorization:{SECRET}",
        f"https://a:b@h/{SECRET}?token=other-secret",
    ],
)
def test_redact_never_shows_part_of_a_secret(value: str) -> None:
    shown = redact(value)
    assert SECRET not in shown and "other-secret" not in shown


def test_secret_in_the_name_of_a_setting(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`url.<base>.insteadOf` holds the URL in the key. --fix leaves it alone."""
    key = f"url.https://a:{SECRET}@github.com/.insteadof"
    _git("config", key, "https://github.com/", cwd=repo)
    monkeypatch.chdir(repo)

    assert cli.main(["check", "credentials", "--repo", "o/r", "--fix"]) == 1

    text = "".join(capsys.readouterr()) + repr(_check(repo))
    assert SECRET not in text
    assert "FAILED o/r: url.https://***@github.com/.insteadof" in text
    assert "FIXED" not in text


def test_token_in_an_unknown_setting_is_reported(repo: Path) -> None:
    _git("config", "credential.helper", f"!echo password={SECRET}", cwd=repo)

    (finding,) = _check(repo, fix=True).remaining

    assert (finding.key, finding.detail) == ("credential.helper", "<REDACTED>")


def test_failed_write_is_reported_as_failed(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("origin", "other"):
        _git("remote", "add", name, f"https://a:{SECRET}@github.com/o/r", cwd=repo)
    (repo / ".git" / "config.lock").touch()  # git refuses to write now
    monkeypatch.chdir(repo)

    assert cli.main(["check", "credentials", "--repo", "o/r", "--fix"]) == 1

    text = "".join(capsys.readouterr())
    assert SECRET not in text
    assert text.count("FAILED o/r") == 2 and "FIXED" not in text


def test_linked_worktree_submodule_and_old_token_file(
    repo: Path, tmp_path: Path
) -> None:
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
        cwd=repo,
    )
    linked = tmp_path / "linked"
    _git("worktree", "add", "-q", str(linked), cwd=repo)
    common = repo / ".git"
    url = f"https://{SECRET}@github.com/o/r.git"
    paths = [
        common / "config",
        common / "worktrees" / "linked" / "config.worktree",
        common / "modules" / "sub" / "config",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        _git("config", "--file", str(path), "remote.r.url", url, cwd=tmp_path)
    (common / ".git-credentials").write_text(url)
    (common / ".git-credentials.lock").touch()  # empty: nothing in it

    for start in (repo, linked):
        found = {f.config_path.resolve() for f in _check(start).findings}
        want = {p.resolve() for p in [*paths, common / ".git-credentials"]}
        assert found == want

    assert [f.key for f in _check(linked, fix=True).remaining] == [".git-credentials"]


def test_repo_asked_for_by_name_but_not_found_is_not_a_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "credentials", "--repo", "o/r"]) == 1
    assert "SKIP  o/r" in capsys.readouterr().out


def test_all_skips_missing_checkouts_and_reads_git_env_from_no_one(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GIT_DIR in the environment must not point the check at another repo."""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nowhere"))
    targets = [("o/r", repo), ("o/gone", tmp_path / "gone")]
    monkeypatch.setattr(cli, "_resolve_repo_targets", lambda ns: (targets, None))

    assert cli.main(["check", "credentials", "--all"]) == 0


# --- Rook's review of 2027-01-02 ---

UNKNOWN = "xy-Z9." * 20  # a token in a format nobody knows


@pytest.mark.parametrize(
    "key", ["branch.main.remote", "remote.pushDefault", "lfs.url", "http.proxy"]
)
@pytest.mark.parametrize("userinfo", [f"x-access-token:{UNKNOWN}", UNKNOWN])
def test_sign_in_in_any_url_setting_is_found(
    repo: Path, key: str, userinfo: str
) -> None:
    _git("config", key, f"https://{userinfo}@github.com/o/r.git", cwd=repo)

    (finding,) = _check(repo, fix=True).remaining

    assert finding.key == key.lower()
    assert finding.detail == "https://<REDACTED>@github.com/o/r.git"


def test_username_length_decides_only_for_web_urls() -> None:
    assert not url_has_secret(f"https://{'z' * 39}@github.com/o/r.git")
    assert url_has_secret(f"https://{'z' * 40}@github.com/o/r.git")
    assert not url_has_secret(f"ssh://{'z' * 40}@host/o/r.git")


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="needs file permissions that count",
)
@pytest.mark.parametrize("mode", [0o000, 0o400])
@pytest.mark.parametrize(
    "folder",
    [".", ".git", ".git/modules", ".git/modules/a", "repos", "repos/o/r/.bare"],
)
def test_unreadable_folder_is_an_error_and_all_carries_on(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder: str,
    mode: int,
) -> None:
    for d in (".git/modules/a", "repos/o/r/.bare"):
        (repo / d).mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    _git("init", "-q", ".", cwd=other)
    targets = [("o/locked", repo), ("o/other", other)]
    monkeypatch.setattr(cli, "_resolve_repo_targets", lambda ns: (targets, None))

    (repo / folder).chmod(mode)
    try:
        assert cli.main(["check", "credentials", "--all"]) == 1
    finally:
        (repo / folder).chmod(0o755)

    shown = capsys.readouterr()
    assert "ERROR o/locked" in shown.err
    assert "PASS  o/other" in shown.out and "o/locked" not in shown.out
