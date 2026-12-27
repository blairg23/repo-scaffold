"""Read-only mode for GitHub App installation tokens (``ghs_``).

An App installation token is minted for a reviewer bot (Rook) so it can read
check runs and reviews through ``rs``. It must never write. When any token
variable ``rs`` reads holds a ``ghs_`` value, ``rs`` refuses every command that
is not on a short read-only allowlist, and the HTTP layer refuses every
non-read request as a second line of defence.

Error messages name the variable, never the value.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping

from .auth_tokens import _TOKEN_KEYS

APP_TOKEN_PREFIX = "ghs_"

# (mode, subcommand) pairs that only read. Anything else is refused.
READ_ONLY_COMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("pr", "list"),
        ("pr", "view"),
        ("pr", "template"),
        ("pr", "checks"),
        ("pr", "annotations"),
        ("pr", "review-threads"),
        ("pr", "reviews"),
        ("pr", "list-comments"),
        ("pr", "check-sop"),
        ("pr", "wait"),
        ("pr", "verify-approval"),
        ("issue", "view"),
        ("issue", "list"),
        ("issue", "template"),
        ("label", "list"),
        ("project", "list"),
        ("project", "view"),
        ("project", "items"),
    }
)

_OWNER_KEY = re.compile(r"^(GH|GITHUB)_TOKEN_[A-Za-z0-9_]+$")


def is_app_token(value: str | None) -> bool:
    return bool(value) and str(value).strip().startswith(APP_TOKEN_PREFIX)


def app_token_keys(env: Mapping[str, str] | None = None) -> list[str]:
    """Names (never values) of token variables that hold a ``ghs_`` token."""
    env = os.environ if env is None else env
    hits = []
    for key, value in env.items():
        if (key in _TOKEN_KEYS or _OWNER_KEY.match(key)) and is_app_token(value):
            hits.append(key)
    return sorted(hits)


def command_of(ns: argparse.Namespace) -> tuple[str, str | None]:
    mode = getattr(ns, "mode", None) or ""
    sub = getattr(ns, f"{mode.replace('-', '_')}_command", None)
    return mode, sub


def refusal(ns: argparse.Namespace, env: Mapping[str, str] | None = None) -> str | None:
    """Return a refusal message if this command may not run, else None."""
    keys = app_token_keys(env)
    if not keys:
        return None
    mode, sub = command_of(ns)
    if (mode, sub) in READ_ONLY_COMMANDS:
        return None
    shown = f"{mode} {sub}" if sub else mode
    return (
        f"Refused: 'rs {shown}' can write, and {', '.join(keys)} holds a GitHub App "
        "installation token (ghs_). App tokens are read-only in rs."
    )


def enforce(ns: argparse.Namespace, env: Mapping[str, str] | None = None) -> int | None:
    """Print the refusal and return exit code 2, or None when allowed."""
    msg = refusal(ns, env)
    if msg is None:
        return None
    print(msg, file=sys.stderr)
    return 2


_GQL_COMMENT = re.compile(r"#[^\n]*")
_GQL_WRITE_WORD = re.compile(r"\b(mutation|subscription)\b", re.IGNORECASE)


def graphql_is_read(data: object) -> bool:
    """True only for a GraphQL document that holds nothing but queries.

    A document may hold several operations and ``operationName`` picks one,
    so a leading ``query`` proves nothing. Any ``mutation`` or
    ``subscription`` word anywhere in the RAW text (comments and strings
    included, so a ``#`` inside a string can't hide one) refuses the call.
    That can refuse a harmless read; it never lets a write through.
    """
    if not isinstance(data, Mapping):
        return False
    query = data.get("query")
    if not isinstance(query, str):
        return False
    if _GQL_WRITE_WORD.search(query):
        return False
    text = _GQL_COMMENT.sub("", query).lstrip()
    if text.startswith("{"):
        return True
    return re.match(r"query\b", text) is not None


def http_refusal(method: str, url: str, token: str, data: object, graphql_url: str) -> str | None:
    """Second line: refuse non-read HTTP calls made with a ``ghs_`` token."""
    if not is_app_token(token):
        return None
    m = method.upper()
    if m in ("GET", "HEAD"):
        return None
    if m == "POST" and url == graphql_url and graphql_is_read(data):
        return None
    return (
        f"Refused: {m} request with a GitHub App installation token (ghs_). "
        "App tokens are read-only in rs."
    )
