# repo-scaffold

[![CI](https://github.com/blairg23/repo-scaffold/actions/workflows/ci.yml/badge.svg)](https://github.com/blairg23/repo-scaffold/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/blairg23/repo-scaffold/graph/badge.svg)](https://codecov.io/gh/blairg23/repo-scaffold)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

`repo-scaffold` is a repo operations toolkit with seven modes:

- `create`: create/push a GitHub repo from a local folder and apply baseline settings
- `init`: generate a new language-first repository scaffold
- `apply`: apply capabilities safely to an existing repository
- `import`: convert markdown backlog notes into repo-scaffold JSON
- `check`: verify GitHub settings drift against the repo-scaffold baseline
- `project`: manage GitHub Projects with explicit destructive-op guards
- `delete`: safely clean up GitHub test repositories by prefix or exact name

Supported languages: `go`, `python`, `react`.

Workflow model:

- run `init` to generate local repo content
- run `create` to create/push the remote repository + baseline settings
- run `import backlog` inside a target repo when you want to turn markdown tickets into `local/<owner>/<repo>/backlog.json`
- run `apply ...` from this toolkit repo to manage templates/CI/dependabot/backlog/rules for any target repo
- run `check ...` from this toolkit repo to verify current GitHub settings against the repo-scaffold baseline
- run `project ...` from this toolkit repo when you need to inspect or manage GitHub Projects directly
- run `delete` from this toolkit repo to clean up test repositories

Repo-local GitHub convention:

- each repo's canonical roadmap/project metadata lives in `.repo-scaffold/project.json`
- `apply backlog --with-project` writes or refreshes that file automatically
- older repos can create or refresh it with `project sync-metadata`
- generated repos include `AGENTS.md` so local agents know to use `GH_REPO` and `.repo-scaffold/project.json` as their GitHub context
- generated repos include `.claude/settings.local.json` for the local GitHub Projects v2 token workflow, and a README "First-time setup" section listing the `repo-scaffold` command for each setup step -- no generated scripts, no `gh` binary

## Install

```bash
poetry install
```

Requires Python 3.11+ (the `NotRequired` import from `typing` requires 3.11+).

## Docker dev environment

There are two distinct Docker mechanisms in this repo -- don't confuse them:

- **Per-branch containers** (`repo-scaffold docker shell`/`spin-up`/`build-base`,
  see [AGENTS.md](AGENTS.md#docker-dev-environment)) -- one isolated container per
  branch, for actual code changes. This is the default for branch work.
- **This Compose-based single dev container** -- one long-lived container for the
  whole repo root, useful when you want *all* tool execution to happen inside a
  clean Linux environment with zero local Python/poetry involvement. It originally
  existed to work around Windows/WSL venv collisions; `poetry.toml`
  (`virtualenvs.in-project = false`) now fixes that at the source, so plain
  `poetry run` on the host works fine for read-only/API commands too -- reach for
  Compose when you specifically want a fully clean environment, not by default.

Credentials are bind-mounted at runtime -- never baked into the image.

**One-time setup:**

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
docker compose build
```

`docker-compose.override.yml` is gitignored. Edit it to customise mounts if needed.

**Start / stop:**

```bash
docker compose up -d      # start in background
docker compose down       # stop and remove container (named volume persists)
```

**Run commands inside the container:**

```bash
docker exec -it repo-scaffold-dev bash                                   # interactive shell
docker exec -it repo-scaffold-dev poetry run repo-scaffold <command>     # one-off CLI call
docker exec -it repo-scaffold-dev poetry run tox -e precommit            # full gate
docker exec -it repo-scaffold-dev poetry run pytest -q                   # tests only
```

**How it works:**

- The project root is bind-mounted read-write at `/workspace` -- source edits on the host
  are visible inside the container immediately; no rebuild needed.
- `.env` is accessible (and writable) inside the container via the root bind-mount.
  `GH_TOKEN` and all other env vars load automatically via `_seed_env_from_dotenv`.
- Multiple agents can `docker exec` into the same running container concurrently -- all
  persistent state lives on the host bind-mount, not in the container layer.

**Windows note:** Docker Desktop for Windows must already be running for this
Compose-based flow (raw `docker compose`/`docker exec`, not run through `repo-scaffold`).
WSL integration must be enabled for your distro (Docker Desktop → Resources → WSL
Integration) to use `docker` commands from a WSL terminal.

The preferred per-repo container workflow (`repo-scaffold docker shell`/`spin-up`/
`build-base`, see [AGENTS.md](AGENTS.md#docker-dev-environment)) auto-starts Docker
Desktop on Windows/macOS if it isn't already running and waits for the daemon before
proceeding -- this manual-start requirement is specific to the Compose flow above.
On Linux there's no auto-start either way (Docker is normally a systemd service
there, not an app).

## Commands

**Output encoding.** When stdout/stderr is a pipe or a file, output is written as
UTF-8, so issue and PR bodies (which open with emoji headings) print intact on Windows
too, where Python would otherwise use the cp1252 code page and crash. On an interactive
terminal whose encoding is not UTF-8, or when `PYTHONIOENCODING` names an encoding, that
encoding is kept and characters it cannot represent print as `?`. `--json` output escapes
non-ASCII and is unaffected.

### `init`

Generate a new repository skeleton.

```bash
poetry run repo-scaffold init --name payments-api --languages go,python --owner acme
```

Defaults:

- `--name` defaults to `GITHUB_REPO` (if set), otherwise `repo-scaffold-e2e-<UTC timestamp>`
- `--languages` defaults to `go,python,react`
- output defaults to `./<name>` relative to CWD, or `$SCAFFOLD_OUTPUT_DIR/<name>` when that env var is set in `.env`
- scaffolds include `.pre-commit-config.yaml`
- Python scaffolds include `tox.ini`; generated CI runs `tox` (`lint`, `type`, `coverage`)
- scaffolds include `.env.example` and `.claude/settings.local.json` for local GitHub Projects v2 setup; the generated README's "First-time setup" section walks through it with `repo-scaffold` commands only

Fast path (no required flags):

```bash
poetry run repo-scaffold init
```

Legacy compatibility: running without an explicit mode maps to `init`.

Infra/config repos (machine setup, agent config, encrypted secrets):

```bash
poetry run repo-scaffold init --kind infra --name todd --owner EnkiThoth
```

- `--kind` is `app` (default, unchanged behavior) or `infra`; `infra` cannot be combined with `--languages`
- generates `.sops.yaml`, `secrets/README.md`, `scripts/check_sops_encrypted.py`, a CI workflow (gitleaks + SOPS check), pre-commit hooks, and an infra-flavored `README.md`/`AGENTS.md`
- no language files, LICENSE, SPEC.md, docs/, Makefile or `.env.example`
- workflow: add each machine's age public key to `.sops.yaml`, then `sops encrypt --in-place secrets/<file>`; the check fails CI and pre-commit if any value in `secrets/` is plaintext

### `create`

Create/push a remote repository from a local folder.

```bash
poetry run repo-scaffold create --path /tmp/payments-api --repo acme/payments-api
```

Defaults:

- if `--path` is omitted, defaults to `./<repo-name>` (or `$SCAFFOLD_OUTPUT_DIR/<repo-name>`) and auto-runs `init` when the folder is missing or empty
- `<repo-name>` defaults in this order: `--repo` name part, then `GITHUB_REPO` (or `GH_REPO`/`GITHUB_REPOSITORY`), then `repo-scaffold-e2e-<UTC timestamp>`
- `--repo` is the primary target selector (`owner/repo`)
- `--name` is a fallback name only when `--repo` is omitted
- if `--repo` is omitted, resolve from env (`GH_REPO` or `GITHUB_ORG` + `GITHUB_REPO`)
- visibility defaults to `public` (override with `--visibility private|internal`)
- applies merge settings, a managed default-branch ruleset, and security defaults unless `--skip-settings`
- pushes `HEAD` to remote `main` (`HEAD:main`) and does not rename/switch your local branch
- default branch policy uses a ruleset baseline: PR required, `0` approvals, conversation resolution, squash-only, linear history, no force-push, no delete, CodeQL merge protection, and automatic Copilot review on new pushes
- also attempts to enable secret scanning, push protection, Dependabot alerts, automated security updates, and public-repo private vulnerability reporting (best-effort; warnings only if plan/policy blocks them)
- supports `--dry-run`
- both `init --out` and `create --path` compare the target against the layout pattern the registry's existing `local_path` entries already follow, and print a suggested conventional-equivalent path to stderr on a mismatch -- advisory only, never blocking

Tip: avoid shell-expanding possibly-unset vars in `--repo` (for example `--repo "$GITHUB_ORG/$TEST_REPO"`).
If you keep repo metadata in `.env`, omit `--repo` and let `repo-scaffold` resolve it.

### `apply`

Apply capabilities to an existing repo safely and idempotently.

```bash
poetry run repo-scaffold apply <subcommand> ...
```

Subcommands:

- `templates`: apply `.github` PR/issue templates, issue config, and `CODEOWNERS`
- `ci --languages <list>`: apply `.github/workflows/ci.yml`
- `dependabot [--low-noise]`: apply `.github/dependabot.yml`
- `backlog --repo owner/repo [--file PATH] [--dry-run] [--auth-check] [--with-project] [--project-number N | --project-title T] [--project-owner O]`: bulk-create milestones/issues using `gh`; when `--file` is omitted, markdown tickets are auto-imported first if a ticket source directory exists
- `rules [--repo owner/repo] [--apply]`: preview or apply merge settings, the managed default-branch ruleset, and security defaults

### `import`

Convert markdown backlog notes into repo-scaffold backlog JSON.

```bash
poetry run repo-scaffold import backlog --path /path/to/repo --yes
```

Behavior:

- requires `--source <dir>` or `GITHUB_TICKETS_DIR` in `.env`; no default source directory is assumed
- with `--repo owner/repo`: output goes to `local/<owner>/<repo>/backlog.json` (CWD-relative, gitignored)
- without `--repo`: output goes to `<path>/local/backlog.json`
- explicit `--out <path>` overrides the output location
- accepts the same overwrite-policy flags as other file-writing commands: `--yes`, `--no`, `--force`, `--dry-run`, `--backup`
- scans `*.md` recursively under the source directory
- imports explicit epic markdown files and ticket markdown files
- creates synthetic epics when tickets do not map to an existing epic
- merges into an existing backlog JSON file when one is already present
- skips epics already present by key and tickets already present by exact title
- produces backlog JSON that can be consumed immediately by `apply backlog`

Typical flow:

```bash
poetry run repo-scaffold import backlog --path /path/to/repo --yes
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --dry-run
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --with-project
```

### `check`

Verify current GitHub settings against the repo-scaffold baseline.

```bash
poetry run repo-scaffold check rules --repo acme/payments-api
```

Behavior:

- checks current merge settings
- checks the managed default-branch ruleset
- checks CodeQL merge protection and automatic Copilot review inside that ruleset baseline
- checks that legacy branch protection has been cleared
- checks secret scanning and push protection
- checks Dependabot alerts and Dependabot security updates
- checks private vulnerability reporting for public repos
- reads the `enabled` field for Dependabot security updates and private vulnerability
  reporting: GitHub answers `200` for both whether the feature is on or off, so `true`
  passes, `false` is drift, and a missing or non-boolean field is `UNKNOWN … could not
  verify`. Dependabot alerts use the status code (`204` on, `404` off)
- returns non-zero when drift is found
- never prints `PASS` for a check whose data could not be read: a 403 (for example
  rulesets on a private personal repo without GitHub Pro), an unexpected 404, a network
  error or a bad response prints `UNKNOWN <check>: could not verify: <reason>` instead
- exit codes: `0` all checks pass, `1` drift found, `3` at least one check could not be
  verified (wins over `1`, so CI never treats a partly unread repo as clean). The same
  applies to the check half of `sync rules`

If `--repo` is omitted, resolves from `GH_REPO` or `GITHUB_ORG` + `GITHUB_REPO` from env/`.env`.

### Bot merge gate (`--gate`, `apply gate`)

The `rook` gate profile makes merges wait for Rook's GitHub App (`rook-meowy-review`, App ID 5973496):

- `required_approving_review_count: 1` (override with `--approvals N`), stale-review dismissal on, last-push approval on, unattributed-change approval on (sent explicitly; GitHub defaults it to true). With `--approvals 0` both last-push and unattributed-change approval are sent false, so only the pinned `rook-approved` check gates the merge
- required status check `rook-approved` pinned to `integration_id: 5973496`, so only a check run from that App satisfies it
- required status checks `check-sop` and `validate-pr` pinned to `integration_id: 15368` (the `github-actions` App), so a commit status posted with a personal token cannot satisfy them. This applies to every gate command (`apply rules --gate`, `apply gate`, `check rules --gate`, `check gate`); a missing pin or a pin to another App is drift. Without `--gate` they stay unpinned
- every language CI required check (`python (lint)`, `python (type)`, `python (coverage)`, `go`, `react`) pinned to `integration_id: 15368` too (#400), in the default-branch payload and in the merge-gate payload whenever it requires one (the `rook` merge gate requires none today). `check gate` and `check rules --gate` report an unpinned language check, or one pinned to another App, as drift. Without `--gate` the payload is byte-identical to before (`tests/fixtures/no_gate_ruleset_payloads.json`)
- `bypass_actors: []`: nobody can bypass the gate. It is sent on every create and update, so an update also removes actors added by hand
- a repo's own required checks (#381): a repo that does not run RepoScaffold's CI (no `check-sop`, `validate-pr` or language jobs) lists its own checks in a top-level `gate:` section of its `.repo-scaffold.yml`. Under `--gate`, that list replaces `check-sop`, `validate-pr` and the language CI checks in every gate command (`apply rules`, `apply gate`, `check rules`, `check gate`). Each check is pinned to GitHub Actions (15368), or to another App with `name@<integration_id>`. The profile's own `rook-approved@5973496` always stays and may not be listed. `code_scanning: false` leaves the CodeQL `code_scanning` rule out and skips code scanning default setup (printed as a `SKIP` line); a missing rule is then not drift. The section is read only from a clone whose remote is exactly `OWNER/REPO`, like `code_quality: false`. An empty list, a duplicate or a non-numeric pin is an error, never a silent fallback. Without `--gate`, `apply rules` and `check rules` refuse a repo with a `gate:` section (exit 1), because the built-in checks would block every merge there:

```yaml
gate:
  required_checks:
    - scripts
    - linked-ticket@15368
  code_scanning: false
```

```bash
# Preview the default-branch ruleset with the gate profile (no writes)
poetry run repo-scaffold apply rules --repo OWNER/REPO --gate rook --dry-run
# Report drift on every gate field
poetry run repo-scaffold check rules --repo OWNER/REPO --gate rook
# Gate one branch only (pilot); previews unless --apply, idempotent on re-run
poetry run repo-scaffold apply gate --repo OWNER/REPO --branch gate-pilot/base
poetry run repo-scaffold apply gate --repo OWNER/REPO --branch gate-pilot/base --apply
# Pilot cleanup: remove that branch's gate ruleset (previews unless --apply)
poetry run repo-scaffold apply gate --repo OWNER/REPO --branch gate-pilot/base --remove --apply
# Read-only check of that branch's gate ruleset (exit 0 clean, 1 drift/missing, 3 could not verify)
poetry run repo-scaffold check gate --repo OWNER/REPO --branch gate-pilot/base [--approvals N]
# Same check on the default branch: reads the managed default-branch ruleset
poetry run repo-scaffold check gate --repo OWNER/REPO --branch main [--languages go,python] [--approvals N]
```

`apply gate` manages a separate ruleset named `merge-gate <branch> (managed by repo-scaffold)` with only the pull-request and required-check rules. It targets exactly `refs/heads/<branch>`: it refuses the repo's default branch (use `apply rules --gate` there), patterns (`* ? [ ]`), `~DEFAULT_BRANCH`/`~ALL` and `refs/` prefixes, and never edits any other ruleset. It creates it if missing, updates it in place on drift, and does nothing when it already matches. Any bypass actor counts as drift, for `apply gate` and for `check rules --gate`. GitHub only returns `bypass_actors` to tokens that can manage rulesets; when it is missing the report says `UNKNOWN`, never unchanged (and `check rules` exits non-zero). Without `--gate`, `apply rules` and `check rules` behave exactly as before. `apply gate --remove` deletes only the ruleset with our exact name whose single target is `refs/heads/<branch>`. Without `--apply` it prints the ruleset id it would delete. No match exits 0 with `nothing to remove`. A ruleset with our name that targets anything else (other refs, extra includes or excludes, `~DEFAULT_BRANCH`, a non-branch target) is refused with exit 1, and nothing changes. `check gate` is read-only (GET requests only). It reads the repo's default branch first. On a non-default branch it finds the ruleset the same way as `--remove` and compares it with the same payload and drift logic as `apply gate`. When `--branch` is the default branch, it checks `default-branch (managed by repo-scaffold)` against the payload `apply rules --gate` sends, using the same drift logic and exit codes. The expected language CI checks come from `--languages`, or else from the repo's config and detection, like `check rules`. In both cases it prints enforcement, target refs, `bypass_actors`, the integration_id of each pinned check (`check-sop`, `validate-pr`, `rook-approved`, and each pinned language CI check) and the required approval count, `require_last_push_approval` and `require_extra_approval_for_unattributed_changes` (`--approvals N` sets the expected count; default is the profile's). On the default branch, a ruleset with no `code_quality` rule is drift (exit 1), for `check gate` and `check rules`, unless the repo opts out (#403). The lasting opt-out is a top-level `code_quality: false` in the repo's own `.repo-scaffold.yml`; it is read only when the working directory (or registered path) is a clone whose git remote is exactly that `owner/repo` (not a substring match), so the exception lives in the repo and goes through a PR. `--no-code-quality` on `check gate`, `check rules` and `apply rules` is a one-off override. With either, check prints `SKIP  code_quality: disabled by .repo-scaffold.yml` (or `by --no-code-quality`) and compares the rest of the ruleset with the payload without code_quality; `apply rules` sends that payload directly. A `code_quality` rule that is present but wrong is drift in all cases. Without an opt-out, `apply rules` still falls back when GitHub rejects code_quality, and its warning tells you to add `code_quality: false` to `.repo-scaffold.yml`. `--gate` is an alias for `--profile` on `check gate`. Exit 0 = no drift, 1 = drift (each field listed) or no ruleset, 3 = could not verify (a failed or unreadable read, or `bypass_actors` not returned); 3 wins over 1. Any condition other than `ref_name` (e.g. `repository_name`) is drift for both `check gate` and `apply gate`. A 403 "Upgrade to GitHub Pro" from the rulesets API reports `rulesets unavailable: private repo on Free plan`.

### `project`

Manage GitHub Projects directly.

```bash
poetry run repo-scaffold project list --project-owner acme
```

Subcommands:

- `list [--project-owner OWNER]`: list projects for an owner
- `view (--project-number N | --project-title T) [--project-owner OWNER]`: show project metadata
- `items (--project-number N | --project-title T) [--project-owner OWNER] [--limit N]`: list the contents of a project
- `sync-metadata (--project-number N | --project-title T) [--project-owner OWNER]`: write `.repo-scaffold/project.json` for the resolved project
- `create --project-title T [--project-owner OWNER] [--description TEXT] [--readme MD] [--visibility PUBLIC|PRIVATE] [--dry-run]`: create a project
- `edit (--project-number N | --project-title T) [--project-owner OWNER] [--title T] [--description TEXT] [--readme MD] [--visibility PUBLIC|PRIVATE] [--dry-run]`: update project metadata
- `delete (--project-number N | --project-title T) [--project-owner OWNER] --danger [--yes] [--dry-run] [--backup-dir PATH]`: delete a project with automatic backup + undo snapshot
- `item-add (--project-number N | --project-title T) [--project-owner OWNER] --repo OWNER/REPO --issue-number N`: add an existing issue to a project
- `item-delete (--project-number N | --project-title T) [--project-owner OWNER] (--item-id ID | --issue-number N) --danger [--yes] [--dry-run] [--backup-dir PATH]`: delete a project item with automatic backup + undo snapshot
- `link-repo (--project-number N | --project-title T) [--project-owner OWNER] --repo OWNER/REPO`: link a project to a repository so it appears in the repo's Projects tab
- `undo --backup-file PATH [--dry-run]`: restore a destructive backup snapshot

Behavior:

- owner resolution defaults in this order: `--project-owner`, then repo/env owner, then the authenticated GitHub login
- GitHub Projects operations require `project` scope on `GH_TOKEN` (set in `.env`)
- `list`, `view`, and `items` are read-only
- `create` and `edit` are standard write operations and support `--dry-run`
- destructive commands (`delete`, `item-delete`) require `--danger`
- destructive commands still prompt `y/N` unless `--yes` is passed
- destructive commands write a backup snapshot to `local/<owner>/backups/` (CWD-relative, gitignored) by default
- `sync-metadata`, `create`, `edit`, and project restores keep `<path>/.repo-scaffold/project.json` aligned with the resolved project
- the summary prints an exact `project undo --backup-file ...` command after a destructive write
- undo restores project membership and draft items, but does not recreate custom project fields or field values

Repo-local agent workflow:

- repo-local agents should treat `GH_REPO` (or `GITHUB_ORG` + `GITHUB_REPO`) as the canonical repo identity
- repo-local agents should read `.repo-scaffold/project.json` before doing project/ticket work
- repo-local agents should not mutate other repositories unless the user explicitly asks

Typical destructive flow:

```bash
poetry run repo-scaffold project items --project-owner acme --project-title "Roadmap"
poetry run repo-scaffold project item-delete --project-owner acme --project-title "Roadmap" --issue-number 42 --danger --yes
poetry run repo-scaffold project undo --backup-file local/<owner>/backups/project-item-delete-<timestamp>-<suffix>.json
```

### `issue`

Query and manage GitHub issues.

```bash
poetry run repo-scaffold issue list --repo OWNER/REPO [--state open|closed|all] [--label LABEL] [--json]
poetry run repo-scaffold issue view --repo OWNER/REPO --issue-number N [--json]
poetry run repo-scaffold issue create --repo OWNER/REPO --title "TITLE" [--body "TEXT" | --body-file F] [--template ticket|epic] [--label L] [--assignee U]
poetry run repo-scaffold issue template --repo OWNER/REPO [--kind ticket|epic]
poetry run repo-scaffold issue close --repo OWNER/REPO --issue-number N
poetry run repo-scaffold issue update --repo OWNER/REPO --issue-number N [--title "TITLE"] [--body "TEXT"]
poetry run repo-scaffold issue comment --repo OWNER/REPO --issue-number N --body "TEXT"
poetry run repo-scaffold issue label --repo OWNER/REPO --issue-number N [--add L] [--remove L]
poetry run repo-scaffold issue assign --repo OWNER/REPO --issue-number N [--add USER] [--remove USER]
```

**Body check (#359).** `issue create`, `issue update --body`, `pr create` and `pr update --body`
check the body against the target repo's issue/PR templates *before* any write to GitHub.
Every `## ` heading of the template must be present and in order (emoji/case ignored),
an Acceptance Criteria section needs at least one `- [ ]` item, and every literal heading
the repo's `validate-issue.yml` / `validate-pr.yml` Action requires must appear verbatim.
Text inside `<!-- ... -->` comments does not count, so a commented-out template does not pass.
On failure the command exits 2, lists the missing sections and sends nothing. A repo
without templates is checked against repo-scaffold's bundled templates. `issue template` /
`pr template` print the exact template to start from. Bypass only with
`--skip-template-check --reason "why"` (alias `--skip-body-check`); the reason is required
and is appended to the body so the bypass is visible on GitHub.

---

### `pr`

Query and manage GitHub pull requests.

```bash
poetry run repo-scaffold pr list --repo OWNER/REPO [--json]
poetry run repo-scaffold pr view --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr create --repo OWNER/REPO --title "TITLE" --head BRANCH [--base main] [--body "TEXT" | --body-file F] [--draft]
poetry run repo-scaffold pr template --repo OWNER/REPO
poetry run repo-scaffold pr update --repo OWNER/REPO --pr-number N [--title "TITLE"] [--body "TEXT"]
poetry run repo-scaffold pr comment --repo OWNER/REPO --pr-number N --body "TEXT" [--reply-to COMMENT_ID]
poetry run repo-scaffold pr resolve-thread --repo OWNER/REPO --thread-id THREAD_ID
poetry run repo-scaffold pr verify-approval --repo OWNER/REPO --pr-number N [--sha SHA]
poetry run repo-scaffold pr merge --repo OWNER/REPO --pr-number N [--method squash|merge|rebase]
poetry run repo-scaffold pr checks --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr status --repo OWNER/REPO --sha SHA --context CONTEXT --state success|failure|pending|error [--description TEXT] [--target-url URL] [--dry-run] [--allow-gate-context]
```

`pr status` posts a **commit status** (`POST /repos/OWNER/REPO/statuses/SHA`). `--sha` takes 40 hex characters, or a short SHA that it resolves and prints first; `--dry-run` prints the exact method, path and JSON and sends nothing (a short SHA stays unresolved in dry-run). HTTP errors print one line and exit 1. **A commit status is not a check run, so it can never satisfy a required check pinned to an App `integration_id`** (such as `rook-approved` under `--gate rook`), even with the same context name. That is what the gate pilot (#384) proves: a `rook-approved` status posted with a PAT leaves the merge blocked. Because `rook-approved` is the merge gate's own context, `pr status` refuses it (exit 2, nothing sent, dry-run included) unless you pass `--allow-gate-context`; a status posted with a personal token is only for that gate test, never a real approval. Other contexts need no flag.

`pr verify-approval` (#417) exits 0 only if the PR's **current head** has a successful `rook-approved` **check run** from an allowed GitHub App. Comments never count. It reads `GET /repos/OWNER/REPO/pulls/N` for the head SHA, then every page of `GET /repos/OWNER/REPO/commits/SHA/check-runs?check_name=rook-approved&filter=all`. It keeps only runs whose `app.id` (never the slug) is in the allowed set, takes the newest by `completed_at`, and passes only on `status: completed` + `conclusion: success`. A run that has not completed counts as the newest, so a re-review in progress refuses. A pass prints one stdout line, `approved: sha=SHA check_run=ID app=APP_ID`. Every refusal prints one stderr line, `refused: REASON: detail`, and exits 1:

- `missing`: there is no `rook-approved` run on the head
- `wrong app`: `rook-approved` runs exist, but only from Apps outside the allowed set
- `not success`: the newest allowed run concluded something else (a later failure overrides an earlier success)
- `in progress`: an allowed run is queued or in progress
- `head moved`: `--sha` is not exactly the current head (use it to pin what you reviewed or will install)
- `API error`: no token, an HTTP error, a malformed or short page, or more than 100 pages. A token without **Checks: Read** gets `API error: 403: token lacks Checks read`. On `enkithoth/*` check runs are read with `GITHUB_TOKEN_CHECKS_READ` (a read-only token from Rook's GitHub App, lasts 1 h, renewed every 30 min) and there is no fallback: missing gives `API error: GITHUB_TOKEN_CHECKS_READ is not set ...`, a 401/403 gives `... was rejected`/`was refused` (#440). `blairg23/gemmerclan` follows the same rule with `GITHUB_TOKEN_CHECKS_READ_BLAIRG23` (#450). See AGENTS.md "Check runs on enkithoth"
- `config error`: a bad `gate.approval_app_ids`

It fails closed and never prints the token. The token comes from `GH_TOKEN`, then `GITHUB_TOKEN_<OWNER>`, the same as every other `pr` command. **`rook-approved` is trusted only from the Rook App (`rook-meowy-review`, App ID 5973496).** That set is built into rs, never read from a file. A repo's `.repo-scaffold.yml` can only **narrow** it with `gate.approval_app_ids`. Any id outside the built-in set (for example 15368, `github-actions`, which a PR's own workflow could use to post a `rook-approved` run) refuses with `config error`, because that file lives in the checkout being gated. Like `gate.required_checks`, the key is read only from a clone whose remote is exactly `OWNER/REPO`. An empty list, a non-numeric id or an empty result is an error, never a fallback. To revoke an earlier pass, Rook posts a newer `rook-approved` run with `conclusion: failure`, and the newest run wins:

```yaml
gate:
  approval_app_ids:
    - 5973496
```

**Rook audit gate (#446).** Right before the merge call, `pr merge` also runs `rook-check-audit.py --gate --pr OWNER/REPO#N` from `$RS_ROOK_AUDIT_SCRIPT` (absolute path into a pinned enkithoth/agents worktree; no default) with the merger's own Discord token variable named in `$RS_ROOK_AUDIT_DISCORD_VAR`. Anything but exit 0, or either variable unset, refuses the merge (exit 1, nothing sent). Setup and a stand-alone check: AGENTS.md, "Rook audit gate".

`pr merge` runs the same check on the current head first and refuses (`merge refused: ...`, exit 1, nothing sent) unless it passes. It then sends `sha=<verified head>` in the merge request, so GitHub rejects the merge (409) if the head moves between the check and the merge.

---

### `branch`

Create, delete, and rename GitHub branches via the API.

```bash
poetry run repo-scaffold branch create --repo OWNER/REPO --name BRANCH [--from main]
poetry run repo-scaffold branch delete --repo OWNER/REPO --name BRANCH

# WARNING: an open PR against the branch may close instead of following the
# rename; check the PR after running this.
poetry run repo-scaffold branch rename --repo OWNER/REPO --name BRANCH --new-name NEW_BRANCH
```

---

### `repo clone` / `repo pull`

Clone a GitHub repo, or fast-forward an existing checkout, without any credential prompt.

```bash
poetry run repo-scaffold repo clone --repo OWNER/REPO --path DIR [--branch BRANCH]
poetry run repo-scaffold repo pull --path DIR
```

A plain `git clone`/`git pull` on Windows goes through Git Credential Manager, which opens
a GUI login popup and hangs headless and agent runs. These commands never prompt and never
store the token:

- every git call runs with `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never` and an empty
  `credential.helper`, so no configured helper (GCM included) is consulted
- `GIT_ASKPASS` and `SSH_ASKPASS` are blanked, so an askpass program inherited from an IDE
  or desktop git session (or set as `core.askPass`) never runs either
- the token travels as an `http.https://github.com/.extraheader` set through
  `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n` environment variables: not in
  the process arguments, not in `.git/config`, not in the remote URL, not in a credentials file
- the token is repo-scaffold's own (`GH_TOKEN` from `.env`); `pull` prefers the target
  checkout's own `.env` when it has one, like `auth configure`
- with no token they still run, unauthenticated (public repos only), and fail fast instead
  of prompting on a private one
- `clone` requires `--path` to be absent or an empty directory; `pull` is `--ff-only`, so a
  diverged branch fails loudly instead of creating a merge commit

---

### `auth configure`

Let plain `git fetch`, `git pull` and `git push` sign in to github.com without a prompt.

```bash
poetry run repo-scaffold auth configure [--path DIR]
```

It stores no token. It sets a credential helper, for github.com only, that asks the
installed `rs` for the token each time git needs it:

- the token comes from the checkout's `.env` (for a worktree or submodule also the `.env` of
  the checkout it belongs to), or else from the environment
- the `.env` of the folder `rs` runs in doesn't count: that can be another repo's token
- `GITHUB_TOKEN_<OWNER>` is used when all github.com remotes of the checkout have that owner
- an empty helper goes first, so no other helper (GCM, a global `store`) is offered the token
- helpers for other hosts keep working
- if `rs` is missing or there is no token, git stops with a reason instead of prompting

It also cleans up what older versions stored in `.git` (#432): `.git-credentials*` files, the
`store` helper line, github.com auth headers and tokens inside remote URLs. It names what it
removed, never the contents. If it found a token, replace that token on GitHub: synced folders
keep deleted files and old versions. It exits 1 when a token is left that it must not touch by
itself, such as a file that also has entries for another host, or a token in the
settings of another worktree or a submodule.

The `.env` itself still holds the token in plain text.

`rs` doesn't write a GitHub token to a file by itself (#366). `repo discover` uses a token you
type for that run only. `workspace create --env-source DIR` copies `.env` files without their
GitHub token lines, and doesn't copy any other file that has a GitHub token in it. Set `GH_TOKEN`
or `GITHUB_TOKEN_<OWNER>` in the environment instead.
The limit: a token without a known prefix (`ghp_` and the like) is only caught in `.env` files,
as the value of `GH_TOKEN` or `GITHUB_TOKEN`, with or without an owner behind it.

---

### `delete`

Delete matching GitHub repositories (safe default: preview only).

```bash
poetry run repo-scaffold delete --owner OWNER --dry-run
```

Behavior:

- default is dry-run preview (no deletions)
- `--apply` performs deletion
- `--yes` skips confirmation prompt when `--apply` is used
- if `--owner` is omitted, resolve from env/`.env` (`GITHUB_ORG` or `GH_REPO`)
- if `--exact` is provided, delete only those exact names
- if `--exact` is not provided, delete repositories matching `--prefix` (`NAME` and `NAME-*`)
- `--cleanup` also deletes matching local directories
- `--local-only` deletes matching local directories only (no remote deletion)
- `--local-root` controls local search roots (repeatable; defaults to `/tmp` and `./out`)

## Overwrite policy

For file-writing commands (`init`, `apply templates`, `apply ci`, `apply dependabot`):

- default: never overwrite silently
- prompt: `Overwrite <path>? [y/N]` (default No)

Global flags:

- `--yes`
- `--no`
- `--force`
- `--dry-run`
- `--backup`

Per-file output labels:

- `CREATE    <path>`
- `SKIP      <path> (exists)`
- `OVERWRITE <path> (prompted)`
- `OVERWRITE <path> (--force)`
- `SKIP      <path> (--no)`

## Backlog apply notes

`apply backlog` uses Python stdlib and repo-scaffold's GitHub API (no `gh` CLI, `jq`/`yq`/`node`/`pip` dependencies).

- idempotent by exact issue title and milestone title
- supports `.env` loading (`GH_TOKEN`, `GITHUB_ORG`, `GITHUB_REPO`, `GH_REPO`; legacy lowercase aliases still work)
- if `--repo` is omitted, resolves from `GH_REPO` or `GITHUB_ORG` + `GITHUB_REPO` from env/`.env`
- includes `.env.example` so you can run `cp .env.example .env` and fill credentials safely
- loads `GH_TOKEN` from `.env` for all GitHub API calls
- supports `--auth-check` to validate the token (GitHub `/user` API) before writing anything
- ticket bodies prepend an `Epic: #<number>` link to the created/found epic issue
- summary output splits epic issue counts and ticket issue counts (plus total issue counts)
- `--with-project` enables project integration with zero extra args
  if no project is specified, default project title is `<repo-name> Roadmap`
  optional env override: `GITHUB_PROJECT_TITLE` or `GITHUB_PROJECT_TITLE_TEMPLATE` (supports `{repo}`)
- optionally adds issues to GitHub Projects (`--project-number` or `--project-title`)
- with `--project-title`, creates the project if it does not exist
- attempts to link the project to the repository
- project operations require token access to GitHub Projects (`project` scope for classic PATs; Organization "Projects: Read and write" for fine-grained PATs, which cannot manage user-owned projects)
- with any project option, a read-only permission preflight runs first (also under `--auth-check`) and fails with the missing permission before anything is created; for a fine-grained PAT without `--project-number`, write access cannot be verified read-only and is reported as unverified (details: AGENTS.md, "Projects v2 permission preflight")

## Bulk GitHub Backlog Upload

Validate auth first:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --auth-check
```

Validate auth + project access preflight:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --project-title "Roadmap" --project-owner OWNER --auth-check
```

Preview writes:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --dry-run
```

Apply:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO
```

Use an existing project board:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --project-number 1 --project-owner OWNER
```

Use or create a project by title:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --project-title "Roadmap" --project-owner OWNER
```

Use default project title from repo name (or env override) with one flag:

```bash
poetry run repo-scaffold apply backlog --path /path/to/repo --repo OWNER/REPO --with-project
```

If `--file` is omitted and `GITHUB_TICKETS_DIR` is set, `apply backlog` auto-imports markdown into backlog JSON before applying. Set `GITHUB_TICKETS_DIR` in `.env` to point at your ticket directory:

```bash
poetry run repo-scaffold apply backlog --repo OWNER/REPO --with-project --dry-run
poetry run repo-scaffold apply backlog --repo OWNER/REPO --with-project
```

When the markdown tickets live in this repo but the target backlog belongs to another checkout, pass the target repo path and point `GITHUB_TICKETS_DIR` at your ticket directory. Use an absolute path because relative `GITHUB_TICKETS_DIR` values resolve from `--path`.

```bash
GITHUB_TICKETS_DIR="/absolute/path/to/tickets" \
  poetry run repo-scaffold apply backlog \
  --path /path/to/gallery-dl-wrapper \
  --repo OWNER/gallery-dl-wrapper \
  --dry-run

GITHUB_TICKETS_DIR="/absolute/path/to/tickets" \
  poetry run repo-scaffold apply backlog \
  --path /path/to/gallery-dl-wrapper \
  --repo OWNER/gallery-dl-wrapper
```

When `--with-project` resolves or creates a GitHub Project, repo-scaffold also writes `<repo-path>/.repo-scaffold/project.json`. That gives the target repo a stable local pointer to its roadmap project for repo-local agents and scripts.

SOP for an older repo that already has a GitHub Project:

```bash
poetry run repo-scaffold project sync-metadata \
  --path /path/to/repo \
  --project-owner OWNER \
  --project-title "REPO_NAME Roadmap"
```

## Backlog import + JSON format

`apply backlog` still consumes JSON. If your source material is markdown, use `import backlog` first:

```bash
poetry run repo-scaffold import backlog --path /path/to/repo --yes
```

Paths:

- markdown source: `--source <dir>` or `GITHUB_TICKETS_DIR` in `.env` (required; no default)
- JSON output with `--repo owner/repo`: `local/<owner>/<repo>/backlog.json` (CWD-relative, gitignored)
- JSON output without `--repo`: `<path>/local/backlog.json`
- explicit `--out <path>` overrides the output location

Source resolution order: `--source` > `GITHUB_TICKETS_DIR` > error.

Supported markdown import conventions:

- front matter keys like `name: Epic|Ticket`, `type: epic|ticket`, `key`, `epic`, `epic_key`, `milestone`, `labels`, `assignees`, `priority`
- `## Title` sections or first markdown heading for issue titles
- directory grouping for ticket-to-epic mapping
- `epic:<KEY>` labels for explicit ticket-to-epic association

If you already have JSON, or after import completes, `apply backlog` resolves `--file` in this order:
1. `local/<owner>/<repo>/backlog.json` (CWD-relative, when `--repo` is set)
2. `<repo-path>/local/backlog.json` (when `--repo` is omitted)

Completed sample file: `examples/backlog/issues.sample.json`.
Workspace-local private path: `local/<owner>/<repo>/backlog.json` (git-ignored under `local/`).

If you apply backlog to a different `--path` repo, pass an explicit `--file` path:

```bash
poetry run repo-scaffold apply backlog \
  --path /path/to/target/repo \
  --repo OWNER/REPO \
  --file "$(pwd)/local/OWNER/REPO/backlog.json"
```

```json
{
  "epics": [
    {
      "key": "A",
      "title": "Epic A - Example",
      "body": "## Summary\\nEpic issue body markdown (required).",
      "labels": ["platform"],
      "assignees": [],
      "tickets": [
        {
          "title": "A1: Example ticket",
          "body": "## Summary\\nTicket body markdown (required).",
          "labels": ["ticket", "epic:A"],
          "assignees": [],
          "priority": "P1"
        }
      ]
    }
  ]
}
```

Validation/behavior:

- Top-level `epics` is required and must be a list.
- Epic fields:
  - `key` required
  - `title` required
  - `body` required (full markdown body used to create the epic issue)
  - `labels` optional (additional labels; epic labels always include `epic` and `epic:<key>`)
  - `assignees` optional (default `[]`)
  - `tickets` required list
- Ticket fields:
  - `title` required
  - `body` required
  - `labels` optional (default `[]`)
  - `assignees` optional (default `[]`)
  - `priority` optional metadata (currently not used by GitHub API calls)
- Issue bodies are posted as-is (markdown).
- Ticket bodies are posted with a prepended epic link line: `Epic: #<epic_issue_number>`.
- Idempotency key is exact issue title and exact milestone title.

## GitHub token permissions

All GitHub access goes through `GH_TOKEN`/`GITHUB_TOKEN` and the REST/GraphQL APIs -- there is no `gh` CLI anywhere in repo-scaffold. The token must include permissions for the features you run.

### Owner-specific tokens (several GitHub owners)

A fine-grained PAT only covers one resource owner. When you work across several owners, give each one its own token, named after the owner: upper-case it and turn every character outside `A-Z0-9` into `_`.

- `GH_TOKEN_<OWNER>` or `GITHUB_TOKEN_<OWNER>`, e.g. `GITHUB_TOKEN_ENKITHOTH` for `enkithoth/*` and `GITHUB_TOKEN_BLAIRG23` for `blairg23/*`.

The `issue`, `pr`, `branch` and `label` commands pick the token from the owner in `--repo owner/name`, in this order:

1. `GH_TOKEN` set by the caller in the real environment (for example `GH_TOKEN=... rs pr view ...`). A `GH_TOKEN` loaded from a `.env` file does **not** count here.
2. The owner's token, `GH_TOKEN_<OWNER>`, then `GITHUB_TOKEN_<OWNER>`, from the environment.
3. Everything else: `GH_TOKEN` from `.env`, the owner token from `.env`, then `GITHUB_TOKEN` / `github_token`.

So an owner token in your shell beats a generic `GH_TOKEN` in `.env`. This is deliberate: the `.env` token is usually scoped to a different owner and would get a 401/403. If nothing resolves, rs names the variable to set (e.g. `GITHUB_TOKEN_ENKITHOTH`) and exits without calling GitHub. Token values are never printed.

Classic PAT scopes:

- `repo` (required): repo create/push, issue/milestone/label reads+writes, repository API updates
- `workflow` (required if pushing `.github/workflows/*`): GitHub rejects workflow file pushes without this
- `read:org` (recommended/required in many org setups): org repo access checks and org-scoped operations
- `delete_repo` (optional): only required for automated cleanup/delete flows (for example E2E repo teardown)
- `project` (required): needed for GitHub Projects v2 operations (project board items, backlog sync)

Fine-grained PAT guidance:

- grant access to each target repository (or org-approved repository set)
- `Contents`: Read and write
- `Issues`: Read and write
- `Administration`: Read and write (settings + rulesets + legacy branch-protection cleanup endpoints)
- `Workflows`: Read and write (workflow file pushes)

Note: if your org policy blocks some operations for fine-grained PATs (especially repo creation), use a classic PAT.

### GitHub App tokens (`ghs_`) are read-only

A GitHub App installation token (it starts with `ghs_`) is minted for a reviewer bot so it can read checks and reviews through rs. rs never writes with one. Two layers enforce this (`src/repo_scaffold/readonly_guard.py`):

1. **Command allowlist.** If any token variable rs reads (`GH_TOKEN`, `GITHUB_TOKEN`, `github_token`, `GH_TOKEN_<OWNER>`, `GITHUB_TOKEN_<OWNER>`) holds a `ghs_` value, rs runs only these commands and refuses everything else with exit code 2 before any network call:
   - `pr list`, `pr view`, `pr template`, `pr checks`, `pr annotations`, `pr review-threads`, `pr reviews`, `pr list-comments`, `pr check-sop`, `pr wait`, `pr verify-approval`
   - `issue view`, `issue list`, `issue template`
   - `label list`
   - `project list`, `project view`, `project items`
2. **HTTP layer.** With a `ghs_` token, only `GET`/`HEAD` REST calls and GraphQL documents that are plain queries go out. A GraphQL document is refused if its raw text contains the word `mutation` or `subscription` anywhere (also inside comments or in a second operation), so field names such as `viewerSubscription` still read but a hidden write cannot slip through.

**`.env` files count too.** For any command that is not on the allowlist, rs also opens the `.env` in the current directory and the `.env` of every `--path` checkout the command targets (`auth configure --path`, `workspace configure-auth --path`, `repo pull --path`, ...). If one of them holds a `ghs_` token, the command is refused before anything is written, including local writes such as git credential setup. A token resolved later (for example from a target checkout's `.env` during `repo pull`/`repo clone`) is checked again at the moment it is resolved.

Refusals name the variable and the file, never the token value. Use a PAT (classic or fine-grained) for every write.

## Custom markdown templates

Edit these source templates to customize generated `.github` markdown:

- `src/repo_scaffold/templates/github/pull_request_template.md`
- `src/repo_scaffold/templates/github/ISSUE_TEMPLATE/epic.md`
- `src/repo_scaffold/templates/github/ISSUE_TEMPLATE/ticket.md`

`init` does not create a backlog file by default. After running `import backlog --repo OWNER/REPO`, the compiled JSON lands at `local/<owner>/<repo>/backlog.json` and `apply backlog` picks it up automatically when `--file` is omitted.

## PR Creation Workflow

`repo-scaffold` applies and generates `.github/pull_request_template.md`, which is used by GitHub when opening PRs.

Use `repo-scaffold pr create` for all PR operations -- no `gh` CLI required:

```bash
poetry run repo-scaffold pr create \
  --repo OWNER/REPO \
  --title "type(scope): description (#NNN)" \
  --head <branch> \
  --base main \
  --body-file .github/pull_request_template.md
```

Fill in the template's sections (Description, Related Issues, Testing, etc.) before opening the PR -- `--body-file` preserves the required fields that `--body "..."` would otherwise drop.

See [AGENTS.md](AGENTS.md) for the full branch naming convention, PR title format, and review SOP.

## Generated structure (init)

```text
<out>/
  .pre-commit-config.yaml
  .github/
    pull_request_template.md
    CODEOWNERS
    ISSUE_TEMPLATE/
      epic.md
      ticket.md
      config.yml
    workflows/
      ci.yml
      codeql.yml
    dependabot.yml
  pyproject.toml   # when python selected
  tox.ini          # when python selected
  go.mod           # when go selected
  web/             # when react selected
  docs/
    requirements.md
    api-v1.md
  .env.example
```

## Test

```bash
poetry run pytest
```

Pre-commit setup (one-time per clone):

```bash
poetry run pre-commit install
```

This installs the git hook into `.git/hooks/pre-commit`. Once installed, it fires automatically before every `git commit` -- no manual invocation needed. To run it manually against all files:

```bash
poetry run pre-commit run --all-files  # optional sanity check
```

`pre-commit` runs a local tox gate via the `tox-suite` hook: auto-format first, then `lint`, `type`, and a fast branch-coverage gate.
If formatting or fixers changed tracked files, the hook exits non-zero so you can review, re-stage, and rerun the commit intentionally.

Tox workflow (lint, type, coverage):

```bash
poetry run tox
```

Generate coverage reports locally (`coverage.xml` + `htmlcov/`) and enforce the 70% threshold:

```bash
poetry run tox -e coverage
```

Fast tox gate used by pre-commit:

```bash
poetry run tox -e precommit
```

Auto-fix Python formatting/lint issues:

```bash
poetry run tox -e format
```

Optional local Codecov upload after generating `coverage.xml`:

If `CODECOV_TOKEN` is already in `.env`, this is enough:

```bash
poetry run tox -e codecov-upload
```

If you prefer an explicit shell export:

```bash
export CODECOV_TOKEN=your_codecov_token
poetry run tox -e codecov-upload
```

CI uploads `coverage.xml` as an artifact and attempts a Codecov upload when `CODECOV_TOKEN` is configured in GitHub Actions secrets.
The current minimum coverage gate is 70%.

If `tox` is not installed locally:

```bash
python -m pip install tox
```

Real GitHub E2E (creates a temporary remote repo and deletes it by default):

```bash
RUN_GITHUB_E2E=1 poetry run pytest -m e2e_github
```

You can also set `RUN_GITHUB_E2E=1` in `.env` and then run:

```bash
poetry run pytest -m e2e_github
```

Optional env toggles:

- `GITHUB_E2E_REPO_BASENAME` (default: `GITHUB_REPO` or `repo-scaffold-e2e`)
- `GITHUB_E2E_VISIBILITY` (`public` by default)
- `GITHUB_E2E_KEEP_REPO=1` to keep the remote repo after test
- `GITHUB_E2E_SKIP_SETTINGS_ASSERTS=1` to skip repository settings assertions

Note: automatic cleanup deletes the repo via the GitHub REST API, which needs `delete_repo` scope; without it, the test warns and leaves the repo.

## E2E Repo Cleanup

Use the CLI `delete` mode to clean up test repos matching the protected prefix (`repo-scaffold-e2e`).

Preview only:

```bash
poetry run repo-scaffold delete --owner OWNER --dry-run
```

Delete all matches (`repo-scaffold-e2e` and `repo-scaffold-e2e-*`):

```bash
poetry run repo-scaffold delete --owner OWNER --apply --yes
```

Delete remote + local in one command:

```bash
poetry run repo-scaffold delete --owner OWNER --cleanup --apply --yes
```

Delete local only (leave remote repos untouched):

```bash
poetry run repo-scaffold delete --local-only --local-root /tmp --apply --yes
```

Delete specific exact names:

```bash
poetry run repo-scaffold delete --owner OWNER \
  --exact repo-scaffold-e2e \
  --exact repo-scaffold-e2e-20260311001924 \
  --apply --yes
```
