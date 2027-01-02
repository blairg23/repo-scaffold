# Pre-Implementation Requirements

Before writing any code, verify every item below. These are non-negotiable and apply to every change in every repo.

## Portability
- [ ] No OS-specific tools or CLIs (no `gh`, no `brew`, no `apt`, no bash-only commands)
- [ ] No assumptions about shell availability
- [ ] Works on Windows, Linux, and Mac equally
- [ ] Works in headless and agent environments

## Agnosticism
- [ ] No LLM-specific code, prompts, or dependencies
- [ ] No assumptions about which AI tool is running
- [ ] No shelling out to OS-installed binaries (no `subprocess` calls to `gh`, `brew`, `apt`, etc.)
- [ ] Python library imports (`import requests`, `import copier`, etc.) are fine and encouraged
- [ ] HTTP/REST preferred over SDK when SDK adds OS assumptions

## Execution Layer
- [ ] Agents decide WHAT to do, never HOW it executes
- [ ] All execution goes through CueQueue jobs
- [ ] CueQueue is the only layer that touches the OS
- [ ] Acceptable CueQueue job types: HTTP calls, file sync, local git, build tools, agent chains, any shell command routed through CueQueue

## Dependencies
- [ ] Runtime floor is Python 3.11 (`pyproject.toml`); do not use features newer than 3.11 without raising it
- [ ] Before building any feature, search PyPI for a well-maintained library that already does it
- [ ] Wrapping a good library (`copier`, `requests`, etc.) is always better than rebuilding it
- [ ] Every external dependency is explicitly justified
- [ ] No shelling out to OS-installed CLIs — use the Python library or HTTP API directly
- [ ] Each dependency's purpose is documented

## Standing Rules (non-negotiable)
- [ ] Never use `gh` CLI (subprocess) — use GitHub REST API directly or repo-scaffold commands
- [ ] Never assume a shell exists — queue a CueQueue job instead
- [ ] Never write LLM-specific code — stay model-agnostic
- [ ] Never write OS-specific code — Python libraries and HTTP work everywhere
- [ ] CueQueue is the universal executor for all shell operations
- [ ] Check PyPI first — do not rebuild what a well-maintained Python library already does well

---

# repo-scaffold

## Golden rule: use repo-scaffold for everything GitHub

**Check runs on `enkithoth/*` need `GITHUB_TOKEN_CHECKS_READ` (#440).** `pr checks`, `pr wait`, `pr annotations` and `pr verify-approval` (so also `pr merge`) read check runs there with this read-only token from Rook's GitHub App (agents and o14y; lasts 1 h, renewed every 30 min; a bot sees a new value on its next turn). Missing or expired: `rs` refuses and names the variable, with no fallback. Other owners work as before (Actions fallback on 403). Details: AGENTS.md "Check runs on enkithoth". `blairg23/gemmerclan` works the same way with its own token, `GITHUB_TOKEN_CHECKS_READ_BLAIRG23` (#450); the other `blairg23` repos keep `GH_TOKEN`.

**Never call `gh` CLI directly.** Always use `poetry run repo-scaffold` commands. The CLI uses GH_TOKEN and the GitHub REST/GraphQL API directly — no `gh` binary, no shell assumptions, no OS dependencies. Commands can be queued as CueQueue HTTP or build-tool jobs on any platform.

## Available commands

```bash
# Issues
poetry run repo-scaffold issue view --repo OWNER/REPO --issue-number N [--json]
poetry run repo-scaffold issue list --repo OWNER/REPO [--state open|closed|all] [--label LABEL] [--json]
poetry run repo-scaffold issue create --repo OWNER/REPO --title "TITLE" [--body "TEXT" | --body-file F] [--template ticket|epic] [--label L] [--assignee U]
poetry run repo-scaffold issue template --repo OWNER/REPO [--kind ticket|epic]
poetry run repo-scaffold issue close --repo OWNER/REPO --issue-number N
poetry run repo-scaffold issue update --repo OWNER/REPO --issue-number N [--title "TITLE"] [--body "TEXT" | --body-file F]
poetry run repo-scaffold issue comment --repo OWNER/REPO --issue-number N --body "TEXT"
poetry run repo-scaffold issue label --repo OWNER/REPO --issue-number N [--add L] [--remove L]
poetry run repo-scaffold issue assign --repo OWNER/REPO --issue-number N [--add USER] [--remove USER]

# Pull requests
poetry run repo-scaffold pr list --repo OWNER/REPO [--json]
poetry run repo-scaffold pr view --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr comment --repo OWNER/REPO --pr-number N --body "TEXT" [--reply-to COMMENT_ID]
poetry run repo-scaffold pr resolve-thread --repo OWNER/REPO --thread-id THREAD_ID
poetry run repo-scaffold pr create --repo OWNER/REPO --title "TITLE" --head BRANCH [--base main] [--body "TEXT" | --body-file F] [--draft]
poetry run repo-scaffold pr template --repo OWNER/REPO
poetry run repo-scaffold pr update --repo OWNER/REPO --pr-number N [--title "TITLE"] [--body "TEXT" | --body-file F]
poetry run repo-scaffold pr verify-approval --repo OWNER/REPO --pr-number N [--sha SHA]  # exit 0 only if the PR head has a completed+success rook-approved CHECK RUN from App 5973496 (#417); one-line refusal: missing / wrong app / not success / in progress / head moved / API error / config error. Needs Checks: Read (a token without it gets `API error: 403: token lacks Checks read`); on `enkithoth/*` it reads checks with `GITHUB_TOKEN_CHECKS_READ` and refuses if that is missing or expired (#440); fails closed
poetry run repo-scaffold pr merge --repo OWNER/REPO --pr-number N [--method squash|merge|rebase]  # ⚠ human-only -- agents never merge. Refuses unless, at the current head: `pr verify-approval` passes (#417), CI is green (every latest check completed success/skipped/neutral; no CI or >1 page refuses) and `pr check-sop` is clean (#434), and the Rook audit gate exits 0 (#446: needs `RS_ROOK_AUDIT_SCRIPT` = pinned agents worktree's rook-check-audit.py, and `RS_ROOK_AUDIT_DISCORD_VAR` = your bot's token var name; no default, see AGENTS.md); then pins the merge to that SHA. Fails closed
poetry run repo-scaffold pr checks --repo OWNER/REPO --pr-number N [--json]  # also `pr wait`; on 403 (no Checks: Read) falls back to Actions runs only -- app checks like rook-approved are NOT covered, so still run `pr verify-approval` (#425). On `enkithoth/*` check runs are read with `GITHUB_TOKEN_CHECKS_READ` and there is no fallback: missing/expired refuses (#440)
poetry run repo-scaffold pr status --repo OWNER/REPO --sha SHA --context CONTEXT --state success|failure|pending|error [--description TEXT] [--target-url URL] [--dry-run] [--allow-gate-context]  # commit status; never satisfies an App-pinned check such as rook-approved; refuses --context rook-approved without --allow-gate-context (gate test only)
poetry run repo-scaffold pr annotations --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr rerun --repo OWNER/REPO --pr-number N [--failed-only]
poetry run repo-scaffold pr list-comments --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr review-threads --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr check-sop --repo OWNER/REPO --pr-number N [--json]

# Branches
poetry run repo-scaffold branch create --repo OWNER/REPO --name BRANCH [--from main]
poetry run repo-scaffold branch delete --repo OWNER/REPO --name BRANCH

# Rename -- WARNING: an open PR against the branch may close instead of
# following the rename; check the PR after running this.
poetry run repo-scaffold branch rename --repo OWNER/REPO --name BRANCH --new-name NEW_BRANCH

# Projects
poetry run repo-scaffold project list --project-owner OWNER
poetry run repo-scaffold project view --project-title "TITLE"
poetry run repo-scaffold project items --project-title "TITLE" --limit 40
poetry run repo-scaffold project create --project-owner OWNER --project-title "TITLE" [--description "TEXT"] [--repo OWNER/REPO]
poetry run repo-scaffold project edit --project-owner OWNER --project-title "TITLE" [--title "NEW"] [--description "TEXT"]
poetry run repo-scaffold project sync-metadata --project-owner OWNER --project-title "TITLE" --repo OWNER/REPO
poetry run repo-scaffold project item-add --project-title "TITLE" --repo OWNER/REPO --issue-number N
poetry run repo-scaffold project item-delete --project-title "TITLE" --issue-number N
poetry run repo-scaffold project link-repo --project-title "TITLE" --repo OWNER/REPO
poetry run repo-scaffold project setup-statuses --project-title "TITLE"
poetry run repo-scaffold project delete --project-owner OWNER --project-title "TITLE"  # dangerous — requires backup
poetry run repo-scaffold project undo --project-owner OWNER  # restore from last backup

# Backlog
poetry run repo-scaffold apply backlog --repo OWNER/REPO --path .
poetry run repo-scaffold import backlog --repo OWNER/REPO
# --with-project / --project-number / --project-title run a read-only Projects v2
# permission preflight first; see AGENTS.md "Projects v2 permission preflight".

# Scaffold generation
poetry run repo-scaffold init --name NAME --languages go,gin,python,react --owner OWNER --out /path --yes
poetry run repo-scaffold init --kind infra --name NAME --owner OWNER --out /path --yes   # infra/config repo
poetry run repo-scaffold apply ci --path . --languages go,gin,python,react
poetry run repo-scaffold apply templates --path . --name NAME --owner OWNER

# Repo management
# Both flows use the same command — create handles git init + initial commit internally:
# New project OR existing local code with no .git:
poetry run repo-scaffold create --repo OWNER/REPO --visibility public --path /path/to/code

# automated-security-fixes and private-vulnerability-reporting answer 200 either way:
# the "enabled" field decides (true = PASS, false = DRIFT, missing = UNKNOWN, exit 3).
poetry run repo-scaffold check rules --repo OWNER/REPO
# Outcomes for check rules / check settings and the check half of sync rules:
#   PASS <check>      verified OK
#   DRIFT <check>: <detail>   verified drift
#   FAIL <check>: UNPROTECTED: ...   GitHub's plan refuses rulesets/branch protection on this
#                     private repo ("Upgrade to GitHub Pro/Team" 403 on listing rulesets), so
#                     nothing gates merges. Counts as drift: exit 1, not 3 (#434). The legacy
#                     branch-protection read then prints SKIP instead of a second error.
#   UNKNOWN <check>: could not verify: <reason>   the data could not be read (any other 403,
#                     e.g. a token scope; an unexpected 404; a network error; a bad
#                     response; a ruleset detail read failing after a good list). Never PASS.
# Exit codes: 0 all checks pass, 1 drift or UNPROTECTED found, 3 at least one check could not be verified.
# 3 outranks 1: any UNKNOWN exits 3 even when drift was also found, so CI never treats a
# partly unread repo as clean. Treat exit 3 as "fix access or check by hand", not as drift.

# Apply/sync repo settings, ruleset, and security features. If .github/dependabot.yml
# can't be committed directly because the ruleset already requires PRs, this opens a
# branch + PR for it instead of just warning -- check for and merge that PR.
# CodeQL default setup gets the repo's own known languages (mapped to CodeQL's language
# identifiers) plus the extended query suite when languages are known, falling back to
# GitHub's bare auto-detected default otherwise. `actions` (workflow injection,
# pull_request_target mistakes) is added when the default branch has a
# .github/workflows/*.yml/*.yaml. Never shrinks or downgrades (#406):
# an advanced-setup workflow (github/codeql-action/analyze) -> SKIP; already configured ->
# union of languages, existing suite kept, SKIP if nothing new. Fails closed (#407): any
# unreadable workflow listing/file or current setup -> WARN + SKIP, no PATCH.
# --dry-run prints the exact PATCH payload or the same WARN/SKIP lines. `create` passes languages the same way:
# parsed from --languages when scaffolding, detected from disk for an existing directory.
poetry run repo-scaffold apply rules --repo OWNER/REPO --apply

# Bot merge gate: `rook` profile = 1 approval (override --approvals N), stale-review
# dismissal, last-push approval, required check `rook-approved` pinned to the
# rook-meowy-review App (integration_id 5973496), `check-sop` + `validate-pr` + every
# language CI check (`python (lint|type|coverage)`, `go`, `react`; #400) pinned to
# the github-actions App (integration_id 15368, so a PAT status can't fake them; a
# missing or different pin is drift), and an EMPTY bypass list
# (`bypass_actors: []` is sent on every POST/PUT, so an update clears hand-added actors).
# `require_extra_approval_for_unattributed_changes` is sent explicitly (GitHub defaults it
# to true). With --approvals 0, last-push and unattributed-change approval are both
# sent false, so only the pinned `rook-approved` check gates the merge.
# Without --gate, apply/check rules behave exactly as before (the payload is
# byte-identical; tests/fixtures/no_gate_ruleset_payloads.json pins it).
poetry run repo-scaffold apply rules --repo OWNER/REPO --gate rook --dry-run   # preview
poetry run repo-scaffold check rules --repo OWNER/REPO --gate rook             # drift on every gate field
# Gate ONE non-default branch (pilot) with its own ruleset
# `merge-gate <branch> (managed by repo-scaffold)`. Previews unless --apply; idempotent.
# --branch must be one literal branch: refuses the default branch, `* ? [ ]`,
# `~DEFAULT_BRANCH`/`~ALL` and `refs/`. Any bypass actor is DRIFT; if the API omits
# `bypass_actors` (token without admin) the result is UNKNOWN, never "unchanged".
poetry run repo-scaffold apply gate --repo OWNER/REPO --branch gate-pilot/base [--apply]
# Pilot cleanup: delete ONLY the ruleset apply gate made for --branch (exact name AND
# refs/heads/<branch> as its only target). Dry run prints the ruleset id; no match
# exits 0 "nothing to remove"; a same-named ruleset with any other target is refused.
poetry run repo-scaffold apply gate --repo OWNER/REPO --branch gate-pilot/base --remove [--apply]
# Read-only check of that branch's gate ruleset (only GETs; same name/target match and the
# same payload + drift compare as apply gate). Prints enforcement, target refs, bypass_actors,
# pinned checks' integration_ids (language CI checks too) and approval count. Exit 0 clean, 1 drift or no ruleset,
# 3 could not verify (failed/unreadable read, or bypass_actors not returned).
# --branch = the default branch checks `default-branch (managed by repo-scaffold)` against
# the apply rules --gate payload instead (same drift logic, fields and exit codes; language
# checks from --languages, else repo config/detection).
poetry run repo-scaffold check gate --repo OWNER/REPO --branch gate-pilot/base [--approvals N]
poetry run repo-scaffold check gate --repo OWNER/REPO --branch main [--languages go] [--approvals N]
# A missing code_quality rule is drift (check gate on the default branch, check rules) unless
# the repo opts out: `code_quality: false` in its own .repo-scaffold.yml (read only from a
# clone whose remote is exactly OWNER/REPO) or one-off --no-code-quality (check gate/rules, apply rules). Then it prints
# `SKIP  code_quality: disabled by .repo-scaffold.yml` (or `by --no-code-quality`); apply rules
# sends the ruleset without code_quality directly. A wrong code_quality rule is always drift (#403).
# --gate = --profile.
# A repo's OWN gate checks (#381): a `gate:` section in its .repo-scaffold.yml (read only
# from a clone whose remote is exactly OWNER/REPO, like code_quality) replaces check-sop,
# validate-pr and the language CI checks with the repo's list, each pinned to GitHub
# Actions (15368) or to `name@<integration_id>`. rook-approved@5973496 always stays and
# may not be listed. `code_scanning: false` drops the CodeQL rule and skips code scanning
# default setup (SKIP line). Needs --gate: without it, apply/check rules refuse (exit 1).
# Empty list, duplicate or non-numeric pin = error, never a silent fallback.
#   gate:
#     required_checks:
#       - scripts
#       - linked-ticket@15368
#     code_scanning: false
# gate.approval_app_ids (#417) may only NARROW the Apps trusted for rook-approved by
# `pr verify-approval` / `pr merge`. The built-in set is {5973496}; any other id (e.g. 15368)
# is a `config error` refusal, because this file lives in the checkout being gated.
#   gate:
#     approval_app_ids:
#       - 5973496

# Check issue/PR templates for drift against repo-scaffold's current templates
poetry run repo-scaffold check templates --repo OWNER/REPO [--repos a,b | --all]

# Open a branch + PR per drifted repo with updated templates -- never commits directly
# to the default branch. Ticket-less by design, like Dependabot (see AGENTS.md Execution SOP).
poetry run repo-scaffold sync templates --repo OWNER/REPO [--repos a,b | --all] [--yes]

# Check managed tool/environment config files (e.g. poetry.toml) for drift. Language-
# conditional -- pass --languages to override when checking a repo without a local
# checkout/registry entry to read the language stack from.
poetry run repo-scaffold check configs --repo OWNER/REPO [--repos a,b | --all] [--languages LANGS]

# Open a branch + PR per drifted repo with updated config files -- same never-commits/
# ticket-less behavior as sync templates.
poetry run repo-scaffold sync configs --repo OWNER/REPO [--repos a,b | --all] [--yes] [--languages LANGS]

# Let git sign in to github.com without a Windows Credential Manager prompt (which
# hangs headless/agent runs). Run once per checkout. Stores no token: git asks the
# installed `rs` for it each time, from the checkout's .env (for a worktree or
# submodule also the .env of the checkout it belongs to) or the environment. Also
# deletes old .git-credentials* files, store helper lines, auth headers and tokens in
# remote URLs, and names them. Exits 1 if a token is left that it must not touch.
# This is the supported alternative to embedding a token in a remote URL -- see
# `check credentials`.
poetry run repo-scaffold auth configure [--path PATH]

# Clone or fast-forward a checkout without any credential prompt (no GCM popup) and
# without writing the token anywhere: it is passed per git call as an in-memory
# github.com auth header, so .git/config, the remote URL and disk stay clean. Uses
# repo-scaffold's token (pull prefers the target checkout's own .env). Clone needs an
# absent or empty --path; pull is --ff-only and never creates a merge commit.
poetry run repo-scaffold repo clone --repo OWNER/REPO --path DIR [--branch BRANCH]
poetry run repo-scaffold repo pull --path DIR

# Check local git configs for credentials persisted to disk. A token embedded in a
# remote URL never reaches GitHub (.git/config is not tracked) but sits in plaintext,
# survives in synced or backed-up copies, and is printed verbatim by `git remote -v`.
# Also looks at linked worktrees, submodules, included config files and token files the
# old `auth configure` left behind. Secrets are never printed.
# Reports by default; --fix strips credentials from remote URLs and removes on-disk
# authorization headers, then scans again: whatever is left is FAILED, exit 1. It changes
# each entry in the file it came from, which can be an included file outside the repo.
# Afterwards git may need `auth configure` to sign in. With --all, repos with no local
# checkout are skipped, not failed.
# Limits: a nested repo with its own .git folder isn't scanned (repos/*/*/.bare is). A
# token with no known format is only found in the sign-in part of a URL or in an
# authorization header, so not in another header (PRIVATE-TOKEN:) or inside an alias.
poetry run repo-scaffold check credentials --repo OWNER/REPO [--repos a,b | --all] [--fix]

# Archive a repo (read-only; reversible via the GitHub UI). Prompts for confirmation
# unless --yes is passed; refuses in a non-interactive shell without --yes.
poetry run repo-scaffold repo archive --repo OWNER/REPO [--yes]

# Delete matching repos (IRREVERSIBLE). Preview-only by default; --apply actually deletes.
# Remote deletion goes through the GitHub REST API and needs GH_TOKEN/GITHUB_TOKEN with
# the `delete_repo` scope -- there is no `gh` credential-store fallback (see GitHub auth).
poetry run repo-scaffold delete --owner OWNER --prefix PREFIX [--exact NAME] [--apply] [--yes]
poetry run repo-scaffold delete --local-only --local-root PATH   # no token needed
```

### Body check on issue/PR create and update (#359)

`issue create`, `issue update --body`, `pr create` and `pr update --body` refuse (exit 2,
nothing sent) a body that misses the target repo's template: every `## ` heading in order
(emoji/case ignored), at least one `- [ ]` item under Acceptance Criteria, and every literal
heading the repo's validate-issue/validate-pr Action requires. Text inside `<!-- ... -->`
comments does not count. Repos without templates are checked against the bundled ones.
Recovery: print the template with `issue template` / `pr template`, fill in every section,
and pass it with `--body-file`. Bypass only with `--skip-template-check --reason "why"`
(the reason is required and is appended to the body).

## PR Conventions

### Title format (required on every PR)

```
type(scope): description (#issue-number)
```

- `type`: `feat`, `fix`, `chore`, `docs`, `refactor`, `test`
- `(#issue-number)` at the end is **required** -- always include the tracking issue number
- Example: `feat(ruleset): add DRY sync command (#208)`
- If you forgot the issue number: `poetry run repo-scaffold pr update --repo OWNER/REPO --pr-number N --title "type(scope): description (#N)"`

### PR body check (`validate-pr`)

`.github/workflows/validate-pr.yml` (the generator ships the same file) runs on
`pull_request` (opened, edited, synchronize, reopened), not `pull_request_target`:
GitHub blocks `pull_request_target` on public repositories by default, which left
the required `validate-pr` check uncreated (startup_failure, #395). It needs no
secrets and checks out no code. It looks for `## 🧾 Title` in the PR body; if it's
missing it adds the `needs-format` label and posts the template notice once.
On fork PRs the token is read-only, so the label and comment are best-effort
(a warning in the log, the check still completes). Under `pull_request` a PR's
own edits to this workflow run on that PR, so a passing `validate-pr` (or
`check-sop`) is not proof on its own: the bot merge gate is `rook-approved`.

### Review comment SOP (all three steps, in order, non-negotiable)

For every review thread on a PR you are working on, complete ALL of the following:

**Step 1 -- Push the fix.** Make the code change, commit, push. Note the commit hash.

**Step 2 -- Reply to the thread** with the commit hash and a one-sentence explanation:
```bash
poetry run repo-scaffold pr comment --repo OWNER/REPO --pr-number N \
  --body "Fixed in <hash>. <one sentence what changed>." \
  --reply-to COMMENT_ID
```

**Step 3 -- Resolve the thread:**
```bash
poetry run repo-scaffold pr resolve-thread --repo OWNER/REPO --thread-id THREAD_ID
```

**Step 4 -- React +1 to the original reviewer comment:**
```bash
poetry run repo-scaffold pr react --repo OWNER/REPO --comment-id COMMENT_ID --reaction "+1"
```

A thread is **NOT done** until all four steps are complete (fix, reply, resolve, react).

To get THREAD_ID and COMMENT_ID (databaseId of the first comment in each thread):
```bash
poetry run repo-scaffold pr review-threads --repo OWNER/REPO --pr-number N --json
```

To verify all threads are SOP-compliant before declaring work done:
```bash
poetry run repo-scaffold pr check-sop --repo OWNER/REPO --pr-number N
```

The `check-sop` status check doesn't always refresh itself: replying (step 2) is a
new review comment and re-triggers it automatically, but resolving (step 3) and
reacting (step 4) have no corresponding Actions trigger event. If it's still
failed/stale after all four steps, refresh it manually:
```bash
poetry run repo-scaffold pr rerun --repo OWNER/REPO --pr-number N --failed-only
```
Without `--failed-only` it re-runs the newest run of each workflow on the PR's head
commit. With `--failed-only` it re-runs the failed jobs of every check suite whose
newest attempt failed, including older suites of the same workflow: GitHub counts
each suite (one per pull_request/review/review-comment event) for required checks,
so an old failed suite blocks the merge even when a newer run passed (#413).
Skipped runs are counted in one summary line.

## Supported languages for init/apply ci
`go`, `gin`, `python`, `react`

- `gin` = Go web server with Gin framework (router, health handler, CI, CodeQL)
- `gin` and `go` are mutually exclusive (both use go.mod)

## Output encoding
Piped or redirected stdout/stderr is UTF-8 on every platform, set once at CLI entry
(`_make_stdio_unicode_safe` in `cli.py`), so issue and PR bodies with emoji never crash
a cp1252 Windows pipe. Decode captured repo-scaffold output as UTF-8. A non-UTF-8
interactive terminal, or an encoding named in `PYTHONIOENCODING`, is kept as is, and any
error handler that could still raise becomes `replace` (unrepresentable characters print
as `?`). `--json` output escapes non-ASCII and is unaffected. See README "Output encoding".

## GitHub auth
Token lives in `.env` as `GH_TOKEN`. Commands pick it up automatically via `_seed_env_from_dotenv`.

`rs` doesn't write a GitHub token to a file by itself (#366):

- `repo discover` uses a token typed at the prompt for that run only.
- `workspace create --env-source DIR` copies `.env` files without their GitHub token
  lines, and doesn't copy any other file that has a GitHub token in it. Set `GH_TOKEN` or
  `GITHUB_TOKEN_<OWNER>` in the environment for work in the new worktree.
  The limit: a token without a known prefix (`ghp_` and the like) is only caught in `.env`
  files, as the value of `GH_TOKEN` or `GITHUB_TOKEN`, with or without an owner behind it.

Owner-specific tokens (`GH_TOKEN_<OWNER>` / `GITHUB_TOKEN_<OWNER>`) and their precedence over a `.env` `GH_TOKEN` for `issue`/`pr`/`branch`/`label`: see AGENTS.md "Owner-specific tokens".

A GitHub App token (`ghs_`) makes rs read-only: only the read commands on the allowlist run, the HTTP layer sends only GET/HEAD and GraphQL queries (any document containing `mutation`/`subscription` is refused), and a `ghs_` token in the cwd `.env` or a `--path` checkout's `.env` blocks every non-read command, local writes included. Refusals name the variable, never the value. Full list: AGENTS.md "GitHub App tokens (`ghs_`) are read-only"; code: `readonly_guard.py`.

A token is now the *only* accepted credential, including for `delete`. `delete` used to
shell out to `gh repo delete` and so could ride on an authenticated `gh` credential store;
it now calls the REST API directly, so remote deletion requires `GH_TOKEN`/`GITHUB_TOKEN`
to be set and to carry the `delete_repo` scope (classic PAT) or `Administration: Read and
write` (fine-grained). There is no credential fallback: with no token, or a token the API
rejects, `delete` fails fast before deleting anything. `--local-only` needs no token.

## Coverage
All GitHub operations (repos, issues, PRs, projects, backlog) are implemented via GH_TOKEN + urllib. No `gh` CLI required.

## Local registry
`repo-scaffold repo` commands track known repos in `registry.json`, which defaults to
`{repo_root}/.repo-scaffold/registry.json` (gitignored, travels with the checkout) rather
than a home-directory file. Override with `REPO_SCAFFOLD_REGISTRY_PATH`. An existing
`~/.repo-scaffold/registry.json` is migrated automatically on first use.

`create --path` and `init --out` compare their target against the layout pattern the
registry's existing `local_path` entries already follow (e.g. `<wrapper>/src/<repo-name>/`).
With at least 3 registered repos where 70%+ share a nesting pattern the new target doesn't
match, a suggested conventional-equivalent path is printed to stderr -- advisory only, never
blocking, silent with too few entries to infer a pattern. Reads the registry without
triggering the legacy-registry migration (these are not registry commands).


# Branch Workflow

## What needs a container vs. what's safe locally

Only actual branch work -- editing files, running tests, committing, pushing on a
specific branch -- needs a container. The local checkout stays on `main`/`master`
always; never `git checkout -b` a feature branch directly on it.

Everything else is a pure GitHub API call or a Docker lifecycle command and is
safe to run directly against the local checkout: all `issue`/`pr`/`project`
commands, `branch create`/`delete`/`rename`, and `docker build-base`/`spin-up`/
`spin-down`/`list`. None of these touch which branch is checked out locally.

## How to work on branches

Each branch gets its own isolated Docker container, started from one generic
workspace image repo-scaffold owns and bundles itself (`src/repo_scaffold/docker_assets/Dockerfile`:
git + python/poetry + go + node/npm) -- not generated from, or dependent on,
anything in the target repo. The container clones the branch inside itself and
installs whatever deps that repo needs on startup, detected from the freshly-cloned
content (`pyproject.toml` -> `poetry install`, `go.mod` -> `go mod download`,
`web/package.json` -> `npm install`). A repo with unusual system-package needs can
drop a `.repo-scaffold/setup.sh` in its root -- it runs post-clone, before those
installs, so it can prep whatever the manifest-driven installs need. Your code is
at `/{repo-name}` inside the container. On Windows/macOS, Docker Desktop is
auto-started if it isn't already running -- no manual start step needed before
`docker shell`. On Linux, start `dockerd` yourself first (no auto-start there --
it's normally a sudo-gated systemd service, not an app).

```bash
# Get a shell in a branch container (builds image if needed, replaces any existing container)
poetry run repo-scaffold docker shell --repo OWNER/REPO --branch BRANCH

# Add --rebuild if repo-scaffold's own workspace image definition changed
poetry run repo-scaffold docker shell --repo OWNER/REPO --branch BRANCH --rebuild
```

`docker shell` execs into an interactive `-it` session -- it's built for a human at
a terminal and can't be driven turn-by-turn by a headless/scripted agent. If you
are a headless agent, use the lifecycle commands directly instead:

```bash
poetry run repo-scaffold docker spin-up --repo OWNER/REPO --branch BRANCH
docker exec CONTAINER_NAME bash -c "cd /{repo-name} && poetry run pytest -q"
docker cp local_file.py CONTAINER_NAME:/{repo-name}/path/to/file.py
docker exec CONTAINER_NAME bash -c "cd /{repo-name} && git add -A && git commit -m '...' && git push origin BRANCH"
poetry run repo-scaffold docker spin-down --repo OWNER/REPO --branch BRANCH
```

Git in the container signs in to github.com with `GH_TOKEN` from the environment. The token is
not in any file or remote URL, so a bare `git push` works and `git remote -v` shows nothing secret.

All editing, testing, committing, and pushing happens inside the container.
Do not use `workspace` commands -- they are obsolete.

## Agent rules

- **No approval requests.** Do the work, push a PR. The PR is the gate.
- **Only the repo owner merges PRs.** Never call `pr merge`.
  While the merge-hold file exists (`$RS_MERGE_HOLD_FILE`, else `$AGENTS_ROOT/shared/MERGE-HOLD`,
  else the default agents checkout's `shared/MERGE-HOLD`; #428), `pr merge` refuses for
  everyone. It fails closed if the file can't be checked. Delete the file to lift the hold. See AGENTS.md.
  After the hold, `pr merge` refuses unless rook-approved, green CI and a clean `pr check-sop`
  all hold at the same head SHA (#417, #434), and then the Rook audit gate must exit 0 (#446;
  needs `RS_ROOK_AUDIT_SCRIPT` and `RS_ROOK_AUDIT_DISCORD_VAR`, no default). See AGENTS.md.
- **Fix CI and review comments immediately.** Push the fix, don't ask.
- **Never run `docker` or `workspace` commands from inside a container.**
  You are already in the right place. Just work.

---

## Running tests
```bash
poetry run pytest                          # all tests
poetry run pytest tests/test_cli.py -q    # CLI only
poetry run tox -e precommit               # full gate (format + lint + type + coverage)
```

The suite is sealed off (#430): `tests/conftest.py` puts tmp, HOME and the global git config in a sandbox outside any git repo (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CEILING_DIRECTORIES`), and pytest exits 4 if it can't (e.g. `--basetemp` inside a repo). It also clears every repo-pointing git variable (`git rev-parse --local-env-vars`: `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR`, ...) and `GH_TOKEN`/`GITHUB_TOKEN*`, and removes the sandbox when the run ends (`RS_KEEP_TEST_TMP=1` keeps it). Don't rely on your real `~/.gitconfig` or env tokens in tests. The run also fails if any `.git-credentials*` file is left in the repo under test or a repo around cwd/TMPDIR/HOME.

## Pre-commit
Runs `tox -e precommit` on every commit. Must pass before commit lands.
Format with `poetry run black src tests` if it fails on formatting.
