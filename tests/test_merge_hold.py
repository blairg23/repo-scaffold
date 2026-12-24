"""rs pr merge refuses while a merge hold file exists (#428). API mocked."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from repo_scaffold import merge_hold
from repo_scaffold.merge_hold import active_merge_hold, merge_hold_path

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


# --- path + detection ----------------------------------------------------------


def test_no_env_means_no_hold() -> None:
    assert merge_hold_path({}) is None
    assert active_merge_hold({}) is None


def test_agents_root_path(tmp_path: Path) -> None:
    assert merge_hold_path({"AGENTS_ROOT": str(tmp_path)}) == (
        tmp_path / "shared" / "MERGE-HOLD"
    )


def test_explicit_file_wins(tmp_path: Path) -> None:
    other = tmp_path / "hold.txt"
    env = {"AGENTS_ROOT": str(tmp_path / "x"), "RS_MERGE_HOLD_FILE": str(other)}
    assert merge_hold_path(env) == other


def test_absent_file_means_no_hold(tmp_path: Path) -> None:
    assert active_merge_hold({"AGENTS_ROOT": str(tmp_path)}) is None


def test_present_file_is_a_hold_with_its_text(tmp_path: Path) -> None:
    path = _hold_file(tmp_path)
    hold = active_merge_hold({"AGENTS_ROOT": str(tmp_path)})
    assert hold is not None and hold.path == path and hold.text == HOLD_TEXT


def test_empty_file_is_still_a_hold(tmp_path: Path) -> None:
    _hold_file(tmp_path, "")
    hold = active_merge_hold({"AGENTS_ROOT": str(tmp_path)})
    assert hold is not None and "empty" in hold.text


def test_directory_at_path_is_still_a_hold(tmp_path: Path) -> None:
    (tmp_path / "shared" / "MERGE-HOLD").mkdir(parents=True)
    hold = active_merge_hold({"AGENTS_ROOT": str(tmp_path)})
    assert hold is not None and "could not be read" in hold.text


def test_dangling_symlink_is_still_a_hold(tmp_path: Path) -> None:
    (tmp_path / "shared").mkdir()
    os.symlink(tmp_path / "nowhere", tmp_path / "shared" / "MERGE-HOLD")
    assert active_merge_hold({"AGENTS_ROOT": str(tmp_path)}) is not None


def test_long_text_is_capped(tmp_path: Path) -> None:
    _hold_file(tmp_path, "x" * 10_000)
    hold = active_merge_hold({"AGENTS_ROOT": str(tmp_path)})
    assert hold is not None and len(hold.text) == merge_hold.MAX_TEXT


# --- rs pr merge -----------------------------------------------------------------


@pytest.mark.usefixtures("cli_env")
def test_merge_refuses_while_hold_file_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _hold_file(tmp_path)
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path))
    fake = _fake(
        monkeypatch,
        [_page([_run(5)])],
        extra={("PUT", MERGE): _cp({"merged": True})},
    )
    assert _merge() == 1
    err = capsys.readouterr().err
    assert err.startswith(f"merge refused: merge hold is on ({path}).")
    assert HOLD_TEXT in err
    assert fake.calls == []  # no approval read, no merge PUT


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
