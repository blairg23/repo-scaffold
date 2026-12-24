"""Merge hold: `rs pr merge` refuses while a hold file exists (#428).

The hold is a plain file. A person (or Lyra) creates it to stop bot merges and
deletes it to lift the hold. Its text says why and until when; rs prints it.

Where rs looks, first match wins:
  1. $RS_MERGE_HOLD_FILE (explicit path, mainly for tests and other setups)
  2. $AGENTS_ROOT/shared/MERGE-HOLD

If neither variable is set there is no hold to check. This catches mistakes
by agents that merge through rs; it is not a security wall (anyone can merge
in the GitHub UI or with a raw API call, and anyone can delete the file).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

HOLD_ENV = "RS_MERGE_HOLD_FILE"
ROOT_ENV = "AGENTS_ROOT"
HOLD_RELPATH = Path("shared") / "MERGE-HOLD"
MAX_TEXT = 4000


@dataclass(frozen=True)
class MergeHold:
    path: Path
    text: str


def merge_hold_path(env: dict[str, str] | None = None) -> Path | None:
    env = os.environ if env is None else env
    explicit = (env.get(HOLD_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    root = (env.get(ROOT_ENV) or "").strip()
    if root:
        return Path(root).expanduser() / HOLD_RELPATH
    return None


def active_merge_hold(env: dict[str, str] | None = None) -> MergeHold | None:
    """Return the hold if the file exists. Fail closed: an unreadable hold
    file (or a directory at that path) still counts as a hold."""
    path = merge_hold_path(env)
    if path is None or not os.path.lexists(path):
        return None
    try:
        raw = path.read_bytes()[:MAX_TEXT]
        text = raw.decode("utf-8", errors="replace").strip()
    except OSError as e:
        text = f"(hold file exists but could not be read: {e.strerror or e})"
    return MergeHold(path=path, text=text or "(hold file is empty)")


def refusal_message(hold: MergeHold) -> str:
    return (
        f"merge refused: merge hold is on ({hold.path}). "
        "Only a human merges until the hold file is deleted.\n"
        f"{hold.text}"
    )
