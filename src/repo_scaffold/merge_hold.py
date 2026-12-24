"""Merge hold: `rs pr merge` refuses while a hold file exists (#428).

The hold is a plain file. A person (or Lyra) creates it to stop bot merges and
deletes it to lift the hold. Its text says why and until when; rs prints it.

Where rs looks (always an absolute path, never relative to the cwd):
  1. $RS_MERGE_HOLD_FILE, if set (explicit file; mainly for tests)
  2. $AGENTS_ROOT/shared/MERGE-HOLD, if $AGENTS_ROOT is set
  3. DEFAULT_AGENTS_ROOT/shared/MERGE-HOLD (the agents checkout on workpony)

Fail closed: a relative path, a missing agents root, or any error other than
"file not found" while checking or reading counts as a hold.

This catches mistakes by agents that merge through rs. It is not a security
wall: the GitHub UI or a raw API call with the same token still merges, and
anyone can delete the file.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

HOLD_ENV = "RS_MERGE_HOLD_FILE"
ROOT_ENV = "AGENTS_ROOT"
DEFAULT_AGENTS_ROOT = "/mnt/cloud_drives/Dropbox/Projects/Software/agents"
HOLD_RELPATH = Path("shared") / "MERGE-HOLD"
MAX_TEXT = 4000


@dataclass(frozen=True)
class MergeHold:
    path: Path | None
    text: str


def _resolve(env: Mapping[str, str]) -> tuple[Path | None, str | None]:
    """(hold file path, None) or (None, reason the path can't be resolved)."""
    explicit = (env.get(HOLD_ENV) or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            return None, f"${HOLD_ENV} is not an absolute path: {explicit!r}"
        return path, None
    root_raw = (env.get(ROOT_ENV) or "").strip() or DEFAULT_AGENTS_ROOT
    root = Path(root_raw).expanduser()
    if not root.is_absolute():
        return None, f"agents root is not an absolute path: {root_raw!r}"
    if not root.is_dir():
        return None, (
            f"agents root {root} is not a readable directory "
            f"(set ${ROOT_ENV} to the agents checkout)"
        )
    return root / HOLD_RELPATH, None


def merge_hold_path(env: Mapping[str, str] | None = None) -> Path | None:
    """The absolute hold-file path, or None if it can't be resolved."""
    return _resolve(os.environ if env is None else env)[0]


def active_merge_hold(env: Mapping[str, str] | None = None) -> MergeHold | None:
    """None only when the hold file is known to be absent; otherwise a hold."""
    path, problem = _resolve(os.environ if env is None else env)
    if path is None:
        return MergeHold(None, f"(cannot resolve the merge-hold file: {problem})")
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return MergeHold(path, f"(cannot check the hold file: {e.strerror or e})")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_TEXT)
        text = raw.decode("utf-8", errors="replace").strip()
    except OSError as e:
        text = f"(hold file exists but could not be read: {e.strerror or e})"
    return MergeHold(path=path, text=text or "(hold file is empty)")


def refusal_message(hold: MergeHold) -> str:
    where = str(hold.path) if hold.path is not None else "path unresolved"
    return (
        f"merge refused: merge hold is on ({where}). "
        "Only a human merges until the hold file is deleted.\n"
        f"{hold.text}"
    )
