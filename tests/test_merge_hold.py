"""rs pr merge refuses while a merge hold file exists (#428). API mocked."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from repo_scaffold import merge_hold
from repo_scaffold.merge_hold import (
    DEFAULT_AGENTS_ROOT,
    active_merge_hold,
    merge_hold_path,
)

from test_verify_approval import (  # noqa: F401  (cli_env is a fixture)
    MERGE,
    _cp,
    _fake,
    _merge,
    _page,
    _run,
    cli_env,
)

HOLD_TEXT = "Merge hold ON since 2026-12-24 09:47 (Lyra). Only Meowy merges."


def _hold_file(root: Path, text: str = HOLD_TEXT) -> Path:
    path = root / "shared" / "MERGE-HOLD"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    return path


def _env(root: Path) -> dict[str, str]:
    return {"AGENTS_ROOT": str(root)}


# --- path resolution -------------------------------------------------------------


def test_agents_root_path(tmp_path: Path) -> None:
    assert merge_hold_path(_env(tmp_path)) == tmp_path / "shared" / "MERGE-HOLD"


def test_falls_back_to_known_agents_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    assert merge_hold_path({}) == Path(DEFAULT_AGENTS_ROOT) / "shared" / "MERGE-HOLD"


def test_explicit_file_wins(tmp_path: Path) -> None:
    other = tmp_path / "hold.txt"
    env = {"AGENTS_ROOT": str(tmp_path / "x"), "RS_MERGE_HOLD_FILE": str(other)}
    assert merge_hold_path(env) == other


def test_path_never_relative_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A hold file reachable only via a relative path from the cwd is not used;
    # the relative setting itself refuses instead.
    _hold_file(tmp_path / "rel")
    monkeypatch.chdir(tmp_path)
    for env in (
        {"AGENTS_ROOT": "rel"},
        {"RS_MERGE_HOLD_FILE": "rel/shared/MERGE-HOLD"},
    ):
        assert merge_hold_path(env) is None
        hold = active_merge_hold(env)
        assert hold is not None and hold.path is None
        assert "not an absolute path" in hold.text


# --- detection -------------------------------------------------------------------


def test_absent_file_means_no_hold(tmp_path: Path) -> None:
    assert active_merge_hold(_env(tmp_path)) is None


def test_present_file_is_a_hold_with_its_text(tmp_path: Path) -> None:
    path = _hold_file(tmp_path)
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and hold.path == path and hold.text == HOLD_TEXT


def test_empty_file_is_still_a_hold(tmp_path: Path) -> None:
    _hold_file(tmp_path, "")
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and "empty" in hold.text


def test_long_text_is_capped(tmp_path: Path) -> None:
    _hold_file(tmp_path, "x" * 10_000)
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and len(hold.text) == merge_hold.MAX_TEXT


# --- fail closed -------------------------------------------------------------------


def test_missing_agents_root_refuses(tmp_path: Path) -> None:
    hold = active_merge_hold(_env(tmp_path / "gone"))
    assert hold is not None and hold.path is None
    assert "not a readable directory" in hold.text


def test_missing_default_root_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "is_dir", lambda self: False)
    hold = active_merge_hold({})
    assert hold is not None and hold.path is None


def test_unreadable_hold_file_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _hold_file(tmp_path)
    real_open = open

    def _deny(file: object, *a: object, **k: object) -> object:
        if Path(str(file)) == path:
            raise PermissionError(13, "Permission denied")
        return real_open(file, *a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr("builtins.open", _deny)
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and "could not be read" in hold.text


def test_uncheckable_path_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _lstat(_p: object) -> os.stat_result:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(merge_hold.os, "lstat", _lstat)
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and "cannot check" in hold.text


def test_directory_at_path_refuses(tmp_path: Path) -> None:
    (tmp_path / "shared" / "MERGE-HOLD").mkdir(parents=True)
    hold = active_merge_hold(_env(tmp_path))
    assert hold is not None and "could not be read" in hold.text


def test_dangling_symlink_refuses(tmp_path: Path) -> None:
    (tmp_path / "shared").mkdir()
    os.symlink(tmp_path / "nowhere", tmp_path / "shared" / "MERGE-HOLD")
    assert active_merge_hold(_env(tmp_path)) is not None


# --- rs pr merge -------------------------------------------------------------------


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize("method", [None, "squash", "merge", "rebase"])
def test_merge_refuses_while_hold_file_exists_for_every_method(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    method: str | None,
) -> None:
    path = _hold_file(tmp_path)
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path))
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True})},
    )
    args = () if method is None else ("--method", method)
    assert _merge(*args) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"merge refused: merge hold is on ({path}).")
    assert HOLD_TEXT in err
    assert fake.calls == []  # no approval read, no merge PUT


@pytest.mark.usefixtures("cli_env")
def test_merge_refuses_when_hold_path_unresolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path / "gone"))
    fake = _fake(monkeypatch, [_page([_run(5)])])
    assert _merge() == 1
    assert "path unresolved" in capsys.readouterr().err
    assert fake.calls == []


@pytest.mark.usefixtures("cli_env")
def test_merge_ignores_cwd_hold_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # cli_env chdirs into tmp_path; a hold file there (relative to the cwd)
    # is irrelevant: only the absolute AGENTS_ROOT path counts.
    _hold_file(tmp_path)
    root = tmp_path / "agents"
    root.mkdir()
    monkeypatch.setenv("AGENTS_ROOT", str(root))
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True})},
    )
    assert _merge() == 0
    assert [c[0] for c in fake.calls].count("PUT") == 1


@pytest.mark.usefixtures("cli_env")
def test_merge_proceeds_after_hold_file_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _hold_file(tmp_path)
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path))
    path.unlink()
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True})},
    )
    assert _merge() == 0
    assert [c[0] for c in fake.calls].count("PUT") == 1
