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
            section = None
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
