"""Config file (.repo-scaffold.yml) for project setup defaults."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

CONFIG_FILENAME = ".repo-scaffold.yml"
# Top-level key: `code_quality: false` opts the repo out of the code_quality
# ruleset rule, so check does not count its absence as drift (#403).
CODE_QUALITY_KEY = "code_quality"
CODE_QUALITY_FLAG = "--no-code-quality"
# Top-level section for a repo's own merge-gate settings (#381):
#   gate:
#     required_checks:
#       - scripts            # pinned to GitHub Actions (15368)
#       - linked-ticket@15368
#     code_scanning: false   # repo runs no CodeQL; leave the rule out
GATE_KEY = "gate"
GATE_REQUIRED_CHECKS_KEY = "required_checks"
GATE_CODE_SCANNING_KEY = "code_scanning"
# gate.approval_app_ids: NARROW the App ids whose `rook-approved` check run
# counts for `rs pr verify-approval` / `rs pr merge` (#417). Only a subset of
# the built-in set (the Rook App) is allowed; any other id refuses, since this
# file lives in the checkout being gated. Absent = the Rook App only.
#   gate:
#     approval_app_ids:
#       - 5973496
GATE_APPROVAL_APP_IDS_KEY = "approval_app_ids"
_FALSE_VALUES = {"false", "no", "off"}

DEFAULT_STATUS_OPTIONS: list[dict[str, str]] = [
    {"name": "Todo", "color": "GRAY"},
    {"name": "In Progress", "color": "YELLOW"},
    {"name": "To Review", "color": "BLUE"},
    {"name": "Done", "color": "GREEN"},
    {"name": "Won't Do", "color": "GRAY"},
    {"name": "Duplicate", "color": "BLUE"},
    {"name": "Blocked", "color": "RED"},
]

DEFAULT_WORKFLOW_MAPPINGS: dict[str, str] = {
    "branch_created": "In Progress",
    "pr_opened": "To Review",
    "pr_merged": "Done",
    "issue_closed": "Done",
    "issue_reopened": "Todo",
}

WORKFLOW_LABELS: dict[str, str] = {
    "branch_created": "branch created",
    "pr_opened": "PR opened",
    "pr_merged": "PR merged",
    "issue_closed": "issue closed",
    "issue_reopened": "issue reopened",
}

VALID_COLORS = {"GRAY", "YELLOW", "BLUE", "GREEN", "RED", "PINK", "ORANGE"}


@dataclass
class StatusOption:
    name: str
    color: str


@dataclass
class ProjectConfig:
    statuses: list[StatusOption]
    workflows: dict[str, str]
    languages: list[str] = field(default_factory=list)
    # False = the repo opts out of the code_quality ruleset rule (#403).
    code_quality: bool = True
    # Raw ``gate.required_checks`` entries ("name" or "name@integration_id"),
    # None when the key is absent. Validated by repo_gate_settings() (#381).
    gate_required_checks: list[str] | None = None
    # False = the repo opts out of the code_scanning (CodeQL) rule (#381).
    gate_code_scanning: bool = True
    # Raw ``gate.approval_app_ids`` entries, None when the key is absent.
    # Validated by approval_app_ids() (#417).
    gate_approval_app_ids: list[str] | None = None


def default_config() -> ProjectConfig:
    return ProjectConfig(
        statuses=[StatusOption(s["name"], s["color"]) for s in DEFAULT_STATUS_OPTIONS],
        workflows=dict(DEFAULT_WORKFLOW_MAPPINGS),
        languages=[],
    )


def find_config_file(start_dir: Path) -> Path | None:
    """Walk up from start_dir looking for .repo-scaffold.yml."""
    current = start_dir.resolve()
    for _ in range(10):
        candidate = current / CONFIG_FILENAME
        if candidate.exists():
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def load_config(search_dir: Path) -> ProjectConfig:
    """Return config from .repo-scaffold.yml, falling back to built-in defaults."""
    config_file = find_config_file(search_dir)
    if config_file is None:
        return default_config()
    try:
        return _parse_yaml_config(config_file.read_text(encoding="utf-8"))
    except Exception:
        return default_config()


def save_config(config: ProjectConfig, path: Path) -> None:
    """Write ProjectConfig to a .repo-scaffold.yml file."""
    lines = ["project:", "  statuses:"]
    for s in config.statuses:
        name = s.name.replace('"', '\\"')
        lines.append(f'    - name: "{name}"')
        lines.append(f"      color: {s.color}")
    lines.append("  workflows:")
    for key, value in config.workflows.items():
        v = value.replace('"', '\\"')
        lines.append(f'    {key}: "{v}"')
    if config.languages:
        lines.append("  languages:")
        for lang in config.languages:
            lines.append(f"    - {lang}")
    if not config.code_quality:
        lines.append(f"{CODE_QUALITY_KEY}: false")
    if (
        config.gate_required_checks is not None
        or not config.gate_code_scanning
        or config.gate_approval_app_ids is not None
    ):
        lines.append(f"{GATE_KEY}:")
        if config.gate_required_checks is not None:
            lines.append(f"  {GATE_REQUIRED_CHECKS_KEY}:")
            for check in config.gate_required_checks:
                lines.append(f"    - {check}")
        if not config.gate_code_scanning:
            lines.append(f"  {GATE_CODE_SCANNING_KEY}: false")
        if config.gate_approval_app_ids is not None:
            lines.append(f"  {GATE_APPROVAL_APP_IDS_KEY}:")
            for app_id in config.gate_approval_app_ids:
                lines.append(f"    - {app_id}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].replace('\\"', '"')
    return value


def _parse_yaml_config(text: str) -> ProjectConfig:
    """Parse the specific subset of YAML that save_config writes."""
    statuses: list[StatusOption] = []
    workflows: dict[str, str] = {}
    languages: list[str] = []
    code_quality = True
    gate_required_checks: list[str] | None = None
    gate_code_scanning = True
    gate_approval_app_ids: list[str] | None = None
    section: str | None = None
    current: dict[str, str] = {}

    for raw_line in text.replace("\r\n", "\n").split("\n"):
        line = raw_line.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue

        stripped = line.lstrip()
        indent = len(line) - len(stripped)

        if indent == 0:
            key, sep, value = stripped.partition(":")
            if sep and key.strip() == CODE_QUALITY_KEY:
                code_quality = _parse_code_quality_value(value)
            section = GATE_KEY if sep and key.strip() == GATE_KEY else None
            continue

        if section in (GATE_KEY, GATE_REQUIRED_CHECKS_KEY, GATE_APPROVAL_APP_IDS_KEY):
            if indent == 2:
                key, _, value = stripped.partition(":")
                key = key.strip()
                if key == GATE_REQUIRED_CHECKS_KEY:
                    gate_required_checks = []
                    section = GATE_REQUIRED_CHECKS_KEY
                elif key == GATE_APPROVAL_APP_IDS_KEY:
                    gate_approval_app_ids = []
                    section = GATE_APPROVAL_APP_IDS_KEY
                    if value.split("#", 1)[0].strip():
                        # Inline value (e.g. `[5973496]`): not a format we
                        # parse. Keep it as one entry so validation refuses
                        # instead of silently falling back to the default.
                        gate_approval_app_ids.append(value.strip())
                else:
                    section = GATE_KEY
                    if key == GATE_CODE_SCANNING_KEY:
                        gate_code_scanning = _parse_code_quality_value(value)
            elif (
                section == GATE_REQUIRED_CHECKS_KEY
                and indent == 4
                and stripped.startswith("- ")
                and gate_required_checks is not None
            ):
                gate_required_checks.append(
                    _strip_quotes(stripped[2:].split(" #", 1)[0])
                )
            elif (
                section == GATE_APPROVAL_APP_IDS_KEY
                and indent == 4
                and stripped.startswith("- ")
                and gate_approval_app_ids is not None
            ):
                gate_approval_app_ids.append(
                    _strip_quotes(stripped[2:].split(" #", 1)[0])
                )
            continue

        if indent == 2:
            key = stripped.rstrip(":")
            if key in ("statuses", "workflows", "languages"):
                if current.get("name"):
                    statuses.append(
                        StatusOption(current["name"], current.get("color", "GRAY"))
                    )
                    current = {}
                section = key
            continue

        if section == "languages":
            if indent == 4 and stripped.startswith("- "):
                languages.append(stripped[2:].strip())
            continue

        if section == "statuses":
            if indent == 4 and stripped.startswith("- "):
                if current.get("name"):
                    statuses.append(
                        StatusOption(current["name"], current.get("color", "GRAY"))
                    )
                current = {}
                rest = stripped[2:]
                m = re.match(r"name:\s*(.*)", rest)
                if m:
                    current["name"] = _strip_quotes(m.group(1))
            elif indent in (4, 6) and ":" in stripped:
                k, _, v = stripped.partition(":")
                k = k.strip()
                if k in ("name", "color"):
                    current[k] = _strip_quotes(v)

        elif section == "workflows":
            if indent == 4 and ":" in stripped:
                k, _, v = stripped.partition(":")
                workflows[k.strip()] = _strip_quotes(v)

    if current.get("name"):
        statuses.append(StatusOption(current["name"], current.get("color", "GRAY")))

    defaults = default_config()
    return ProjectConfig(
        statuses=statuses if statuses else defaults.statuses,
        workflows=(
            {**defaults.workflows, **workflows} if workflows else defaults.workflows
        ),
        languages=languages if languages else defaults.languages,
        code_quality=code_quality,
        gate_required_checks=gate_required_checks,
        gate_code_scanning=gate_code_scanning,
        gate_approval_app_ids=gate_approval_app_ids,
    )


def _parse_code_quality_value(raw: str) -> bool:
    """Only an explicit false/no/off opts out. Anything else (including a typo
    or an empty value) keeps the strict default, so a bad edit never silently
    turns the check off."""
    value = raw.split("#", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    return value.strip().lower() not in _FALSE_VALUES


def resolve_languages(repo_dir: Path) -> list[str]:
    """Return the repo's declared languages from .repo-scaffold.yml, falling back
    to file-based detection when the field is absent or the repo has no config."""
    config = load_config(repo_dir)
    if config.languages:
        return config.languages

    from .generator import detect_languages_from_repo

    return list(detect_languages_from_repo(repo_dir))


def local_dir_matches_repo(repo_dir: Path, repo: str) -> bool:
    """Best-effort check that repo_dir is actually a local clone of owner/repo,
    by looking for `repo` in the directory's .git/config remote URLs."""
    git_config = _git_config_path(repo_dir)
    if git_config is None or not git_config.exists():
        return False
    try:
        text = git_config.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return repo.lower() in text.lower()


_REMOTE_URL_RE = re.compile(r"^\s*url\s*=\s*(\S+)\s*$", re.MULTILINE)


def _remote_repo_id(url: str) -> str | None:
    """``owner/repo`` (lowercase) from a GitHub-style remote URL, else None.

    Handles https://host/owner/repo(.git), ssh://git@host/owner/repo and
    git@host:owner/repo. Credentials in the URL are ignored.
    """
    url = url.strip().rstrip("/")
    if url.endswith(".git"):
        url = url[: -len(".git")]
    if "://" in url:
        path = url.split("://", 1)[1].partition("/")[2]
    elif ":" in url and "@" in url.split(":", 1)[0]:
        path = url.split(":", 1)[1]
    else:
        return None
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2:
        return None
    return f"{parts[0]}/{parts[1]}".lower()


def local_dir_is_clone_of(repo_dir: Path, repo: str) -> bool:
    """Strict check: some remote URL in repo_dir's git config is exactly
    `repo` (owner/repo, case-insensitive). Unlike local_dir_matches_repo, a
    clone of acme/widgets-tools is not a clone of acme/widgets."""
    git_config = _git_config_path(repo_dir)
    if git_config is None or not git_config.is_file():
        return False
    try:
        text = git_config.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    want = repo.strip().lower()
    return any(
        _remote_repo_id(m.group(1)) == want for m in _REMOTE_URL_RE.finditer(text)
    )


def _git_config_path(repo_dir: Path) -> Path | None:
    """Path of the git config for repo_dir: .git/config in a normal clone, or
    the shared config a linked worktree's ``.git`` file points at."""
    dot_git = repo_dir / ".git"
    if dot_git.is_dir():
        return dot_git / "config"
    if not dot_git.is_file():
        return None
    try:
        first = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    if not first or not first[0].startswith("gitdir:"):
        return None
    gitdir = Path(first[0][len("gitdir:") :].strip())
    if not gitdir.is_absolute():
        gitdir = repo_dir / gitdir
    common = gitdir
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        common = Path(rel) if Path(rel).is_absolute() else gitdir / rel
    return common / "config"


def code_quality_opt_out(
    repo_dir: Path,
    repo: str,
    *,
    flag: bool = False,
) -> str | None:
    """Return what opts `repo` out of the code_quality rule, or None (strict).

    ``--no-code-quality`` (``flag``) wins. Otherwise the opt-out is the
    top-level ``code_quality: false`` in ``.repo-scaffold.yml`` at the root of
    repo_dir, read only when a remote of repo_dir is exactly `repo`
    (``local_dir_is_clone_of``), so a config in an unrelated or similarly
    named clone can never switch the check off for another repo.
    """
    if flag:
        return CODE_QUALITY_FLAG
    if not local_dir_is_clone_of(repo_dir, repo):
        return None
    config_file = repo_dir / CONFIG_FILENAME
    if not config_file.is_file():
        return None
    try:
        text = config_file.read_text(encoding="utf-8")
    except OSError:
        return None
    if _parse_yaml_config(text).code_quality:
        return None
    return CONFIG_FILENAME


@dataclass(frozen=True)
class RepoGateSettings:
    """A repo's own merge-gate settings from .repo-scaffold.yml (#381)."""

    # (context, integration_id or None for the default App) pairs. Empty when
    # the repo keeps the built-in required checks.
    required_checks: tuple[tuple[str, int | None], ...]
    code_scanning: bool


def _parse_gate_check(raw: str) -> tuple[str, int | None]:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1]
    name, sep, pin = raw.rpartition("@")
    if not sep:
        name, pin_id = raw.strip(), None
    else:
        name = name.strip()
        if not pin.strip().isdigit():
            raise RuntimeError(
                f"{CONFIG_FILENAME}: {GATE_KEY}.{GATE_REQUIRED_CHECKS_KEY} entry "
                f"{raw!r}: the part after '@' must be a numeric App integration_id."
            )
        pin_id = int(pin.strip())
    if not name:
        raise RuntimeError(
            f"{CONFIG_FILENAME}: {GATE_KEY}.{GATE_REQUIRED_CHECKS_KEY} has an "
            "empty check name."
        )
    return name, pin_id


def repo_gate_settings(repo_dir: Path, repo: str) -> RepoGateSettings | None:
    """The ``gate:`` section of `repo`'s own .repo-scaffold.yml, or None.

    Read only from the root of a verified clone of `repo`
    (``local_dir_is_clone_of``), like the code_quality opt-out, so another
    repo's config can never change this repo's gate. A ``required_checks``
    key with no entries, or a bad entry, is an error: it never silently
    falls back to the built-in checks.
    """
    if not local_dir_is_clone_of(repo_dir, repo):
        return None
    config_file = repo_dir / CONFIG_FILENAME
    if not config_file.is_file():
        return None
    try:
        text = config_file.read_text(encoding="utf-8")
    except OSError:
        return None
    config = _parse_yaml_config(text)
    if config.gate_required_checks is None and config.gate_code_scanning:
        return None
    checks: list[tuple[str, int | None]] = []
    if config.gate_required_checks is not None:
        if not config.gate_required_checks:
            raise RuntimeError(
                f"{CONFIG_FILENAME}: {GATE_KEY}.{GATE_REQUIRED_CHECKS_KEY} is "
                "empty. List the checks every PR must pass, or remove the key "
                "to keep the built-in ones."
            )
        seen: set[str] = set()
        for raw in config.gate_required_checks:
            name, pin = _parse_gate_check(raw)
            if name in seen:
                raise RuntimeError(
                    f"{CONFIG_FILENAME}: {GATE_KEY}.{GATE_REQUIRED_CHECKS_KEY} "
                    f"lists {name!r} twice."
                )
            seen.add(name)
            checks.append((name, pin))
    return RepoGateSettings(
        required_checks=tuple(checks), code_scanning=config.gate_code_scanning
    )


def approval_app_ids(
    repo_dir: Path, repo: str, default: tuple[int, ...]
) -> tuple[int, ...]:
    """App ids allowed to post `repo`'s ``rook-approved`` check run (#417).

    ``gate.approval_app_ids`` in `repo`'s own .repo-scaffold.yml, read only
    from the root of a verified clone of `repo` (``local_dir_is_clone_of``),
    so a config in some other checkout can never widen another repo's set.
    Absent -> `default`. An empty list or a non-numeric entry raises
    RuntimeError: a bad edit refuses, it never falls back to anything.
    """
    if not local_dir_is_clone_of(repo_dir, repo):
        return default
    config_file = repo_dir / CONFIG_FILENAME
    if not config_file.is_file():
        return default
    try:
        text = config_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"{CONFIG_FILENAME}: unreadable ({exc}).") from exc
    raw_ids = _parse_yaml_config(text).gate_approval_app_ids
    if raw_ids is None:
        return default
    where = f"{CONFIG_FILENAME}: {GATE_KEY}.{GATE_APPROVAL_APP_IDS_KEY}"
    if not raw_ids:
        raise RuntimeError(f"{where} is empty; list App ids or remove the key.")
    ids: list[int] = []
    for raw in raw_ids:
        value = raw.strip()
        if not re.fullmatch(r"[0-9]+", value) or int(value) <= 0:
            raise RuntimeError(f"{where} entry {raw!r} is not a numeric App id.")
        if int(value) not in ids:
            ids.append(int(value))
    return tuple(ids)


def resolve_languages_for_repo(
    repo_dir: Path,
    repo: str,
    *,
    warn: Callable[[str], None] | None = None,
) -> list[str]:
    """Like resolve_languages, but refuses file-based detection unless repo_dir
    is verifiably a clone of `repo` -- otherwise a bare `--repo` invocation with
    no matching local clone would silently detect languages from whatever
    unrelated directory the command happened to be run in."""
    config = load_config(repo_dir)
    if config.languages:
        return config.languages

    if not local_dir_matches_repo(repo_dir, repo):
        if warn is not None:
            warn(
                f"warning: {repo_dir} does not look like a local clone of {repo}; "
                "skipping local language detection (register the repo with "
                "'repo register', or pass --path/--languages explicitly)"
            )
        return []

    from .generator import detect_languages_from_repo

    return list(detect_languages_from_repo(repo_dir))


def prompt_config(
    current: ProjectConfig,
    prompt_fn: Callable[[str], str],
    out: Callable[[str], None] = print,
) -> ProjectConfig:
    """Interactive wizard: show current settings, let user override each one."""
    out("")
    out("Statuses (press Enter to keep default, or type name:COLOR to change):")
    out(f"  Colors: {', '.join(sorted(VALID_COLORS))}")
    out("")
    statuses: list[StatusOption] = []
    for s in current.statuses:
        raw = prompt_fn(f"  [{s.name} / {s.color}]: ").strip()
        if not raw:
            statuses.append(s)
        elif ":" in raw:
            parts = raw.split(":", 1)
            statuses.append(StatusOption(parts[0].strip(), parts[1].strip().upper()))
        else:
            statuses.append(StatusOption(raw, s.color))

    out("")
    out("Workflow mappings (press Enter to keep default):")
    out("")
    workflows: dict[str, str] = {}
    for key, default_status in current.workflows.items():
        label = WORKFLOW_LABELS.get(key, key)
        raw = prompt_fn(f"  When {label} -> [{default_status}]: ").strip()
        workflows[key] = raw if raw else default_status

    return ProjectConfig(
        statuses=statuses, workflows=workflows, code_quality=current.code_quality
    )
