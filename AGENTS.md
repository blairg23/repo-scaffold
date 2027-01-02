# AGENTS.md -- repo-scaffold

Operational guide for agents working in this repo. Read this before touching anything.

---

## What this repo does

`repo-scaffold` is a CLI for creating, scaffolding, and managing GitHub repositories.
It generates project structure (CI, templates, CODEOWNERS, AGENTS.md, SPEC.md),
applies settings, manages issue backlogs, and interacts with GitHub Projects v2 --
all via the GitHub REST and GraphQL APIs. No `gh` CLI required.

Requires Python 3.11+ (`pyproject.toml` sets `python = ">=3.11,<4.0"`; the code uses
`typing.NotRequired`). The per-branch workspace image ships Python 3.12.

---

## Auth

`GH_TOKEN` lives in `.env`. Commands load it automatically via `_seed_env_from_dotenv`.
Copy `.env.example` to `.env` and fill in the token. It must be a classic PAT with
`repo`, `workflow`, and `project` scopes -- plus `delete_repo` if you run `delete`
(see below).

```bash
cp .env.example .env
# Edit .env and set GH_TOKEN=<your-token>
```

`rs` doesn't write a GitHub token to a file by itself (#366):

- `repo discover` uses a token typed at the prompt for that run only.
- `workspace create --env-source DIR` copies `.env` files without their GitHub token
  lines, and doesn't copy any other file that has a GitHub token in it. Set `GH_TOKEN` or
  `GITHUB_TOKEN_<OWNER>` in the environment for work in the new worktree.
  The limit: a token without a known prefix (`ghp_` and the like) is only caught in `.env`
  files, as the value of `GH_TOKEN` or `GITHUB_TOKEN`, with or without an owner behind it.

### Owner-specific tokens (several GitHub owners)

A fine-grained PAT only covers one resource owner. When you work across several owners, give each one its own token, named after the owner: upper-case it and turn every character outside `A-Z0-9` into `_`.

- `GH_TOKEN_<OWNER>` or `GITHUB_TOKEN_<OWNER>`, e.g. `GITHUB_TOKEN_ENKITHOTH` for `enkithoth/*` and `GITHUB_TOKEN_BLAIRG23` for `blairg23/*`.

The `issue`, `pr`, `branch` and `label` commands pick the token from the owner in `--repo owner/name`, in this order:

1. `GH_TOKEN` set by the caller in the real environment (for example `GH_TOKEN=... rs pr view ...`). A `GH_TOKEN` loaded from a `.env` file does **not** count here.
2. The owner's token, `GH_TOKEN_<OWNER>`, then `GITHUB_TOKEN_<OWNER>`, from the environment.
3. Everything else: `GH_TOKEN` from `.env`, the owner token from `.env`, then `GITHUB_TOKEN` / `github_token`.

So an owner token in your shell beats a generic `GH_TOKEN` in `.env`. This is deliberate: the `.env` token is usually scoped to a different owner and would get a 401/403. If nothing resolves, rs names the variable to set (e.g. `GITHUB_TOKEN_ENKITHOTH`) and exits without calling GitHub. Token values are never printed.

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

### A token is the only credential

Every GitHub operation authenticates with `GH_TOKEN`/`GITHUB_TOKEN` against the REST and
GraphQL APIs. There is no `gh` binary anywhere in repo-scaffold and no `gh` credential
store to fall back on, so an environment where `gh auth login` would have worked is not
sufficient on its own -- the token must be set.

This changed for `delete`, which previously shelled out to `gh repo delete` and so could
run on `gh`'s stored credentials. Remote deletion now requires:

- `GH_TOKEN`/`GITHUB_TOKEN` to be present, and
- the `delete_repo` scope on a classic PAT (or `Administration: Read and write` on a
  fine-grained PAT) -- `repo` alone is not enough.

`delete` resolves and validates the token up front and fails before deleting anything if
it is missing or rejected. `delete --local-only` touches no remote and needs no token.

### Check runs on enkithoth need `GITHUB_TOKEN_CHECKS_READ` (#440)

Fine-grained PATs can't read check runs on private repos; GitHub allows only GitHub App
tokens there. So for `enkithoth/*` repos, every check-runs read (`pr checks`, `pr wait`,
`pr annotations`, `pr verify-approval`, and through it `pr merge`) uses
`GITHUB_TOKEN_CHECKS_READ` instead of `GH_TOKEN`:

- It is a token from Rook's GitHub App that can only read checks, on `agents` and `o14y`.
  It lasts one hour and is renewed every 30 minutes. A bot gets a new value on its next turn.
- Nothing else uses it: the PR head, contents and the merge itself stay on `GH_TOKEN`.
- Missing, expired (401) or refused (403): `rs` refuses with a one-line error that names
  `GITHUB_TOKEN_CHECKS_READ`. There is no fallback to `GH_TOKEN` and no Actions-runs
  fallback, so a missing token never looks like "checks passed".
- `blairg23/gemmerclan` works the same way with its own token, `GITHUB_TOKEN_CHECKS_READ_BLAIRG23`
  (#450). It is matched on the repo, so the other `blairg23` repos keep the normal token.
- Other owners work as before: `GH_TOKEN` reads check runs, and `pr checks`/`pr wait` fall
  back to Actions runs on a 403 (#425).

---

## Local registry

`repo-scaffold repo` commands (`register`, `list`, `forget`, `discover`) track known repos
in a local `registry.json`. It defaults to `{repo_root}/.repo-scaffold/registry.json` --
gitignored, local state per working copy -- not a home-directory file, so it travels with
the checkout instead of being invisible to a fresh clone or container.

Override the location with `REPO_SCAFFOLD_REGISTRY_PATH` if needed. An existing
`~/.repo-scaffold/registry.json` from before this change is migrated automatically the
first time any registry command runs, with a one-time warning printed to stderr.

### Local layout convention warning

`create --path` and `init --out` compare their target directory against the layout
pattern the registry's existing `local_path` entries already follow (e.g. `<wrapper>/src/<repo-name>/`,
the pattern most repos on a given machine tend to use). If at least 3 registered repos have
a `local_path` and 70% or more of them share a parent-directory nesting pattern that the
new target doesn't match, a suggested conventional-equivalent path is printed to stderr.
This is advisory only -- it never blocks, never prompts, and never fails the command. It
stays silent with too few registry entries to infer a pattern confidently, so a repo-scaffold
user with no established convention yet never sees it. It reads the registry without
triggering the legacy-registry migration above (`create`/`init` are not registry commands).

---

## Docker dev environment

Each active branch gets its own container (`{repo-name}-{branch-slug}`). All containers
share one generic workspace image, owned by repo-scaffold itself (git + python/poetry +
go + node/npm), built once -- not generated from, or dependent on, anything in the target
repo. The container clones the branch *inside itself* at startup and installs whatever
deps that repo needs (detected from the freshly-cloned content: `pyproject.toml` ->
`poetry install`, `go.mod` -> `go mod download`, `web/package.json` -> `npm install`), so
no local checkout of the target repo is ever needed on the host, and the target repo
needs no Dockerfile of its own. A repo with unusual system-package needs can drop a
`.repo-scaffold/setup.sh` in its root -- it runs post-clone, post-install. Credentials are
passed as env vars at runtime -- never baked into the image.

**Windows/macOS:** `repo-scaffold docker shell`/`spin-up`/`build-base` auto-start Docker
Desktop if it isn't already running (launches it, then polls the daemon for up to 90s
before proceeding) and fail with a clear error if it can't come up in time. No manual
"start Docker Desktop first" step is needed for these commands. This does not apply to
the Compose-based flow in the [README](README.md#docker-dev-environment), which still
requires Docker Desktop to already be running.

**Linux:** no auto-start. Docker there normally runs as a systemd service, and starting
a stopped one needs sudo (`systemctl start docker`) -- a real privilege-escalation step,
not just launching a user-space app. Most Linux dev/CI environments already have
`dockerd` running as a service; if yours doesn't, start it yourself first.

### What needs a container (and what doesn't)

Only actual branch work -- editing files, running tests, committing, pushing on a
specific branch -- needs a container. The local checkout stays on `main`/`master`
at all times; it's never checked out to a feature branch directly.

Everything else is a pure GitHub API call or a Docker container-lifecycle command,
neither of which touches which branch is checked out locally, so it's safe to run
directly from the local checkout:

- All `issue`/`pr`/`project` commands (create, view, list, comment, label, etc.)
- `branch create`/`branch delete`/`branch rename` (these hit GitHub's API directly;
  they don't touch local git state at all)
- `docker build-base`/`docker spin-up`/`docker spin-down`/`docker list` (managing a
  container's lifecycle doesn't require being inside one, or having the target
  branch checked out locally)

Only reach for a container once you're actually changing code.

### Per-repo container workflow (preferred)

One command to get a shell inside an isolated container for any branch:

```bash
poetry run repo-scaffold docker shell --repo OWNER/REPO --branch feat/NNN-my-feature
```

This builds the base image if needed, tears down any existing container for the branch,
starts a fresh one (clones the branch, installs deps), and drops you straight into bash.
The repo is at `/{repo-name}` inside the container (e.g. `/repo-scaffold`).

Add `--rebuild` when repo-scaffold's own workspace image definition changes:

```bash
poetry run repo-scaffold docker shell --repo OWNER/REPO --branch feat/NNN-my-feature --rebuild
```

Other commands (rarely needed directly):

```bash
# Build or rebuild the shared workspace image without starting a container
poetry run repo-scaffold docker build-base

# Start a container without exec-ing in (for background agent use)
poetry run repo-scaffold docker spin-up --repo OWNER/REPO --branch BRANCH

# Tear down a container
poetry run repo-scaffold docker spin-down --repo OWNER/REPO --branch BRANCH

# List all agent containers
poetry run repo-scaffold docker list [--repo OWNER/REPO]

# Watch CI; exits 0 (green), 1 (red), or 2 (timeout)
poetry run repo-scaffold pr wait --repo OWNER/REPO --pr-number N
```

Container names are derived deterministically: `{repo-slug}-{branch-slug}`.
Example: `repo-scaffold-feat-238-docker-per-repo-containers`.

Multiple agents can run in parallel -- each gets an isolated container.

**If you are already inside a container: do not run any `docker` commands. The `workspace` command group is deprecated (use `docker spin-up` instead).**
Both are host-side tools. Inside your container, your branch is already checked out at
`/{repo-name}`. Just work there: edit files, run tests, commit, push. No worktrees,
no new containers.

### Headless / non-interactive agents

`docker shell` execs into an interactive `-it` session -- built for a human at a
terminal, not something a scripted/headless agent can drive turn-by-turn. For
headless agents, drive the container's lifecycle commands directly instead:

```bash
# Start the container (clones the branch, installs deps) without exec-ing in
poetry run repo-scaffold docker spin-up --repo OWNER/REPO --branch BRANCH

# Run commands non-interactively
docker exec CONTAINER_NAME bash -c "cd /{repo-name} && poetry run pytest -q"

# Move files in/out -- the container has no host bind-mount (it cloned its own
# copy), so file edits go through docker cp, not a shared filesystem path
docker cp local_file.py CONTAINER_NAME:/{repo-name}/path/to/file.py
docker cp CONTAINER_NAME:/{repo-name}/path/to/file.py local_file.py

# Commit and push from inside the container -- it has its own GH_TOKEN
# (git reads it from the environment; it is not in any file or remote URL)
docker exec CONTAINER_NAME bash -c "cd /{repo-name} && git add -A && git commit -m '...' && git push origin BRANCH"

# Tear down when done
poetry run repo-scaffold docker spin-down --repo OWNER/REPO --branch BRANCH
```

Container names follow `{repo-slug}-{branch-slug}` (see below).

**WSL note:** if native Docker runs inside WSL, a leftover Docker Desktop
`"credsStore": "desktop.exe"` entry in `~/.docker/config.json` breaks `docker build-base`
(it calls the missing `desktop.exe`). Remove that entry from `~/.docker/config.json`
before running `docker build-base` headless.


### Compose-based container (legacy)

This is a different mechanism solving a different problem than the per-branch
containers above. The Compose stack (`docker-compose.yml` + optional
`docker-compose.override.yml`) runs a single long-lived container for the repo
root, with the project bind-mounted so host edits are visible immediately -- it
exists for running *all* tool execution inside one clean Linux environment with
zero host-side poetry involvement at all. `poetry.toml` (`virtualenvs.in-project
= false`, see `pyproject.toml`'s neighbor) already solves the specific
Windows/WSL venv-collision problem this was originally built to work around, so
plain `poetry run` on the host is fine for the "safe to run locally" commands
above. Reach for Compose when you want a fully clean environment with no local
Python/poetry involvement at all, not as the default.

Prefer the per-repo container workflow above for actual branch work.

```bash
docker compose build       # build the image
docker compose up -d       # start
docker compose down        # stop
docker exec -it repo-scaffold-dev bash
```

The entire project root is bind-mounted read-write at `/workspace`, so `.env` is
readable and writable. `rs` doesn't write a GitHub token to it, see #366 above.

---

## Commands

Piped or redirected output is UTF-8 on every platform (set once at CLI entry in
`cli.py`), so reading `issue view` / `pr view` output from a subprocess should decode it
as UTF-8. A non-UTF-8 interactive terminal, or an explicit `PYTHONIOENCODING`, keeps its
encoding and prints unrepresentable characters as `?`. See README "Output encoding".

### Issues

```bash
poetry run repo-scaffold issue view   --repo OWNER/REPO --issue-number N [--json]
poetry run repo-scaffold issue list   --repo OWNER/REPO [--state open|closed|all] [--label LABEL] [--json]
poetry run repo-scaffold issue create --repo OWNER/REPO --title "TITLE" [--body "TEXT" | --body-file F] [--template ticket|epic] [--label L] [--assignee U]
poetry run repo-scaffold issue template --repo OWNER/REPO [--kind ticket|epic]
poetry run repo-scaffold issue update --repo OWNER/REPO --issue-number N [--title "TITLE"] [--body "TEXT" | --body-file F] [--state open|closed]
poetry run repo-scaffold issue close  --repo OWNER/REPO --issue-number N
poetry run repo-scaffold issue comment --repo OWNER/REPO --issue-number N --body "TEXT"
poetry run repo-scaffold issue label  --repo OWNER/REPO --issue-number N [--add L] [--remove L]
poetry run repo-scaffold issue assign --repo OWNER/REPO --issue-number N [--add USER] [--remove USER]
```

### Pull Requests

```bash
poetry run repo-scaffold pr list    --repo OWNER/REPO [--json]
poetry run repo-scaffold pr view    --repo OWNER/REPO --pr-number N [--json]
poetry run repo-scaffold pr create  --repo OWNER/REPO --title "TITLE" --head BRANCH [--base main] [--body "TEXT" | --body-file F] [--draft]
poetry run repo-scaffold pr template --repo OWNER/REPO
poetry run repo-scaffold pr update  --repo OWNER/REPO --pr-number N [--title "TITLE"] [--body "TEXT" | --body-file F]
poetry run repo-scaffold pr comment --repo OWNER/REPO --pr-number N --body "TEXT" [--reply-to COMMENT_ID]
poetry run repo-scaffold pr resolve-thread --repo OWNER/REPO --thread-id THREAD_ID
poetry run repo-scaffold pr verify-approval --repo OWNER/REPO --pr-number N [--sha SHA]  # exit 0 only if the PR head has a completed+success rook-approved CHECK RUN from App 5973496 (#417); one-line refusal: missing / wrong app / not success / in progress / head moved / API error / config error. Needs Checks: Read (a token without it gets `API error: 403: token lacks Checks read`); on `enkithoth/*` it reads checks with `GITHUB_TOKEN_CHECKS_READ` and refuses if that is missing or expired (#440); fails closed
poetry run repo-scaffold pr checks  --repo OWNER/REPO --pr-number N [--json]  # 403 without Checks: Read -> Actions runs only, no app checks (#425); enkithoth/* uses GITHUB_TOKEN_CHECKS_READ and refuses instead (#440)
poetry run repo-scaffold pr status  --repo OWNER/REPO --sha SHA --context CONTEXT --state success|failure|pending|error [--description TEXT] [--target-url URL] [--dry-run] [--allow-gate-context]  # commit status; never satisfies an App-pinned check such as rook-approved; refuses --context rook-approved without --allow-gate-context (gate test only)
poetry run repo-scaffold pr wait    --repo OWNER/REPO --pr-number N [--interval 30] [--timeout 1800]
```

`pr wait` polls until all checks pass (exit 0), any check fails (exit 1), or the timeout
is reached (exit 2, default 30 min). Use it to block an agent loop on CI.

**Without Checks: Read (#425).** Not for `enkithoth/*`: there `GITHUB_TOKEN_CHECKS_READ` reads check runs and a 403 refuses (#440, see "Check runs on enkithoth"). Elsewhere, if the token gets 403 from the check-runs API, `pr checks` and `pr wait` print a one-line stderr note and fall back to GitHub Actions workflow runs at the head SHA (every page, latest run per workflow; fails closed past 1,000 runs). That view covers Actions workflows ONLY: app check runs such as `rook-approved` are not in it, so exit 0 from `pr wait` then means "Actions passed", not "every check passed". Always confirm the gate separately with `pr verify-approval` (needs Checks: Read; fails closed).

**Body check (#359).** `issue create`, `issue update --body`, `pr create` and `pr update --body`
check the body against the target repo's issue/PR templates *before* any write to GitHub.
Every `## ` heading of the template must be present and in order (emoji/case ignored), an
Acceptance Criteria section needs at least one `- [ ]` item, and every literal heading the
repo's `validate-issue.yml` / `validate-pr.yml` Action requires must appear verbatim. Text
inside `<!-- ... -->` comments does not count, so a commented-out template does not pass.
On failure the command exits 2, lists what is missing and sends nothing. A repo without
templates is checked against repo-scaffold's bundled templates. Start from the exact
template with `issue template` / `pr template`, fill it in, and pass it with `--body-file`.
Bypass only with `--skip-template-check --reason "why"` (aliases `--skip-body-check`,
`--no-validate`); the reason is required and is appended to the body.

> Never call `pr merge` -- only CODEOWNERS may merge. See CLAUDE.md.

**Approval gate (#417).** `pr verify-approval` is the read-only check that gates (`pr merge`,
agents' `install-reviewed.sh`) use. It trusts only a `rook-approved` **check run** from App
5973496 at the exact head SHA, never a comment or a commit status. It reads every page,
and the newest run by `completed_at` wins, so Rook revokes a pass with a newer failure run.
An incomplete run refuses. Pass `--sha` to pin the SHA you reviewed or will install; any other
head refuses with `head moved`. `pr merge` runs the same check first (`merge refused: ...` on
failure) and sends `sha=<verified head>` so GitHub rejects the merge (409) if the head moves.

**CI and review-thread gate (#434).** After the approval check, `pr merge` also refuses unless,
at that same verified head SHA:
1. **CI is green.** The latest run of every check (except `rook-approved`, checked above) is
   completed with success, skipped or neutral. Refuses if any run is red or unfinished, if no CI
   ran at all, or if the check list is longer than one page (it never judges a partial list).
2. **`pr check-sop` is clean.** Every review thread is replied ("Fixed in <hash>. ..."),
   resolved and +1'd.
Any of this data being unreadable refuses (fail closed). Order: merge hold, approval, CI,
check-sop, Rook audit, then the SHA-pinned merge. This only binds merges made through rs; on a private
repo whose plan has no rulesets (see `check rules` UNPROTECTED) the GitHub UI can still merge.

**Rook audit gate (#446).** Last step before the merge call: `pr merge` runs
`python3 -I $RS_ROOK_AUDIT_SCRIPT --rook-user <Rook> --gate --discord-token-var
$RS_ROOK_AUDIT_DISCORD_VAR --pr <owner/repo>#<n>` (enkithoth/agents `rook-check-audit.py`,
agents#191). It flags any `rook-approved` check that Rook didn't post in his ledger. Only exit 0
merges; exit 1 or 2, a timeout (300 s) or an OSError refuses (`merge refused: rook audit: ...`,
exit 1, nothing sent). Every merger must set:
1. **`RS_ROOK_AUDIT_SCRIPT`**: the absolute path to `shared/scripts/rook-check-audit.py` in a
   worktree pinned to a reviewed agents commit (e.g. `~/worktrees/agents-rook-audit`). There is
   **no default**: never the shared Dropbox checkout, never a fetch from `main`. The pin moves
   only on purpose, after a gate change merges with Rook's check. Unset, relative or missing
   refuses.
2. **`RS_ROOK_AUDIT_DISCORD_VAR`**: the NAME of the merger's own bot Discord token variable
   (e.g. `CLAWDIUS_DISCORD_BOT_TOKEN`); rs never picks one. Unset or not a valid name refuses.
The script also needs `GITHUB_TOKEN_ENKITHOTH` (PR reads) and `GITHUB_TOKEN_CHECKS_READ`
(check runs). Check a setup with the gate alone:
`python3 -I "$RS_ROOK_AUDIT_SCRIPT" --gate --discord-token-var "$RS_ROOK_AUDIT_DISCORD_VAR" --pr OWNER/REPO#N`
(must print `rook-gate: OK, ...` and exit 0). A pin check (worktree at its commit, no local edits)
is a follow-up under enkithoth/agents#186.

**Merge hold (#428).** `pr merge` also refuses while a merge-hold file exists, and it checks
this before the approval gate. rs uses the first of these as an absolute path, never relative
to the cwd:
1. `$RS_MERGE_HOLD_FILE` (one explicit file, mainly for tests)
2. `$AGENTS_ROOT/shared/MERGE-HOLD`
3. `/mnt/cloud_drives/Dropbox/Projects/Software/agents/shared/MERGE-HOLD` (the default agents
   checkout on workpony)

Nothing needs to be set for the hold to work: with neither env var set, rs uses the default
path. It fails closed. A relative path, an agents root that isn't a readable directory, or any
error except "file not found" while checking the file counts as a hold. **To turn the hold on**,
create the file, with a line saying why and until when (rs prints it in the refusal). **To lift
it**, delete the file. This only stops merges made through rs: the GitHub UI or a raw API call
can still merge.

### Docker containers

```bash
poetry run repo-scaffold docker build-base
poetry run repo-scaffold docker spin-up    --repo OWNER/REPO --branch BRANCH [--env-file .env]
poetry run repo-scaffold docker spin-down  --repo OWNER/REPO --branch BRANCH
poetry run repo-scaffold docker list       [--repo OWNER/REPO] [--json]
```

### Branches

```bash
poetry run repo-scaffold branch create --repo OWNER/REPO --name BRANCH [--from main]
poetry run repo-scaffold branch delete --repo OWNER/REPO --name BRANCH

# Rename -- WARNING: an open PR against the branch may close instead of
# following the rename; check the PR after running this.
poetry run repo-scaffold branch rename --repo OWNER/REPO --name BRANCH --new-name NEW_BRANCH
```

### Projects

```bash
poetry run repo-scaffold project list     --project-owner OWNER
poetry run repo-scaffold project view     --project-title "TITLE"
poetry run repo-scaffold project items    --project-title "TITLE" --limit 40
poetry run repo-scaffold project create   --project-owner OWNER --project-title "TITLE" [--description "TEXT"]
poetry run repo-scaffold project edit     --project-owner OWNER --project-title "TITLE" [--title "NEW"] [--description "TEXT"]
poetry run repo-scaffold project item-add --project-title "TITLE" --repo OWNER/REPO --issue-number N
poetry run repo-scaffold project item-delete --project-title "TITLE" --issue-number N
poetry run repo-scaffold project link-repo   --project-title "TITLE" --repo OWNER/REPO
poetry run repo-scaffold project sync-metadata --project-owner OWNER --project-title "TITLE" --repo OWNER/REPO
```

### Backlog

```bash
# Compile individual .md tickets into issues.json
poetry run repo-scaffold import backlog --repo OWNER/REPO

# Push issues.json to GitHub (creates issues; add --with-project for project board items)
poetry run repo-scaffold apply backlog --repo OWNER/REPO --path . --with-project
```

#### Projects v2 permission preflight

`apply backlog` with `--with-project`, `--project-number` or `--project-title` (and
`apply backlog --auth-check` with any of those) runs a read-only permission check
before anything is created. It prints `GitHub Projects permission OK: ...` on success.
On failure it exits 1 and names the token's account, the token type, the owner, the
missing permission and the fix, then `Nothing was created.`

- **Owner slug:** the project owner (`--project-owner`, else the `--repo` owner) must be
  a valid GitHub login: 1-39 letters, digits or single hyphens, no leading or trailing
  hyphen. Anything else fails before any request is made.
- **Classic PAT:** needs the `project` scope (`read:project` is read-only). Fix: add the
  scope at <https://github.com/settings/tokens>, or put a token that has it into
  `GH_TOKEN`/`GITHUB_TOKEN` (environment or `.env`). There is no `gh` fallback.
- **Fine-grained PAT:** needs Organization permissions -> "Projects: Read and write" on
  the owning org, and the token's resource owner must be that org. Fine-grained PATs
  have no user-level Projects permission, so they cannot manage user-owned projects;
  use a classic PAT for those.
- **Existing project (`--project-number`):** the token's account must have Write or
  Admin on that project (GraphQL `viewerCanUpdate` must be true). This is a real write
  check.
- **Limitation:** for a fine-grained PAT with no project number (for example creating
  an organization project by `--project-title`), only read access can be checked
  (`GET /orgs/{org}/projectsV2`). GitHub has no read-only test for "Projects: write",
  so the OK message says write is unverified until the first change; a read-only
  token then fails at the first project write.

### Scaffold Generation

```bash
# New repo from scratch (git init + initial commit + GitHub create)
poetry run repo-scaffold create --repo OWNER/REPO --visibility public --path /path/to/code

# Init scaffold files into an existing local directory
poetry run repo-scaffold init --name NAME --languages go,gin,python,react --owner OWNER --out /path --yes

# Init an infra/config repo (no language stack; SOPS + age secrets, gitleaks, plaintext check)
poetry run repo-scaffold init --kind infra --name NAME --owner OWNER --out /path --yes

# Apply CI workflows to an existing repo
poetry run repo-scaffold apply ci --path . --languages go,gin,python,react

# Apply issue/PR templates to an existing repo
poetry run repo-scaffold apply templates --path . --name NAME --owner OWNER

# Check branch protection rules
# Security features are read from GitHub's answer, never assumed from a 200:
# automated-security-fixes and private-vulnerability-reporting answer 200 either way,
# so their "enabled" field decides (true = PASS, false = DRIFT, missing/non-bool =
# UNKNOWN could not verify, exit 3). vulnerability-alerts is 204 = on, 404 = off.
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

# Apply/sync repo settings, ruleset, and security features (see check rules for what it covers).
# If .github/dependabot.yml can't be committed directly because the ruleset already requires
# PRs, this opens a branch + PR for it instead of just warning -- check for and merge that PR.
# CodeQL default setup is enabled with the repo's own known languages (mapped to CodeQL's
# language identifiers) and the extended query suite, when languages are known -- falls back
# to GitHub's bare auto-detected default setup when they aren't. CodeQL's `actions` language
# (workflow injection, unsafe pull_request_target) is added whenever the default branch has a
# .github/workflows/*.yml or *.yaml (Rook, #406). It never shrinks or
# downgrades what exists (#406): it first reads the live default setup and the workflows.
# A workflow using github/codeql-action/analyze (advanced setup) -> SKIP. Already
# configured -> union of existing + detected languages, existing query suite kept, and
# SKIP when nothing is new. It fails closed (Rook, #407): if the workflow listing, any
# workflow file or the current setup can't be read (HTTP error, network error, bad JSON),
# it prints a WARN line and a SKIP line and changes nothing, because the unread part could
# hide an advanced-setup workflow, a language or the query suite. A missing
# .github/workflows (404) just means no workflows.
# --dry-run does the same reads and prints the exact PATCH payload, or the same WARN/SKIP lines. `repo-scaffold create` passes
# languages the same way: parsed from --languages when it scaffolds a new repo, detected from
# disk when the local directory already exists and isn't touched by scaffolding.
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

# For every drifted repo, open a branch + PR with the updated templates -- never commits
# to the default branch directly, the same way Dependabot always opens a PR rather than
# pushing to main. These PRs are intentionally ticket-less (see Execution SOP).
poetry run repo-scaffold sync templates --repo OWNER/REPO [--repos a,b | --all] [--yes]

# Check managed tool/environment config files (e.g. poetry.toml) for drift. These are
# language-conditional -- a repo's language stack is read from a local checkout the same
# way `check settings` reads it; pass --languages to override when checking a repo you
# don't have registered/checked out locally.
poetry run repo-scaffold check configs --repo OWNER/REPO [--repos a,b | --all] [--languages LANGS]

# For every drifted repo, open a branch + PR with the updated config files -- same
# never-commits-to-default-branch, ticket-less automated-PR behavior as sync templates.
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

# Archive a repo (read-only; reversible via the GitHub UI)
# Prompts for confirmation unless --yes is passed; refuses in a non-interactive shell without --yes.
poetry run repo-scaffold repo archive --repo OWNER/REPO [--yes]

# Delete matching repos -- IRREVERSIBLE, and not the same thing as archiving.
# Preview-only by default; --apply performs the deletion. Remote deletion needs a token
# with `delete_repo` (see Auth) -- there is no `gh` credential fallback.
poetry run repo-scaffold delete --owner OWNER --prefix PREFIX [--exact NAME] [--apply] [--yes]

# Local directories only -- no remote deletion, no token required
poetry run repo-scaffold delete --local-only --local-root PATH [--apply]
```

**Supported languages:** `go`, `gin`, `python`, `react`
(`gin` and `go` are mutually exclusive -- both use go.mod)

---

## Key file locations

| Path | What it is |
|------|-----------|
| `src/repo_scaffold/cli.py` | Argparse entry point -- all subcommands |
| `src/repo_scaffold/generator.py` | Scaffold file generation (CI, templates, SPEC.md, etc.) |
| `src/repo_scaffold/github_api.py` | All GitHub API calls (urllib, no CLI) |
| `src/repo_scaffold/docker_ops.py` | Per-repo Docker container lifecycle (spin-up/down/list/build-base) |
| `src/repo_scaffold/backlog_ops.py` | Issue, milestone, label, project operations |
| `src/repo_scaffold/create_ops.py` | Repo creation, settings, git init |
| `src/repo_scaffold/project_ops.py` | GitHub Projects v2 management |
| `src/repo_scaffold/overwrite_policy.py` | File write/skip/overwrite logic |
| `tests/` | pytest test suite |
| `examples/` | Sample spec, backlog, and ticket files -- see `examples/README.md` |
| `artifacts/` | Gitignored. Ephemeral backlog files live here -- import and discard. |
| `.env.example` | Token and config template |
| `.github/ISSUE_TEMPLATE/epic.md` | Epic issue template |
| `.github/ISSUE_TEMPLATE/ticket.md` | Ticket issue template |
| `.github/pull_request_template.md` | PR template |

---

## Branch naming

Format: `type/NNN-short-description`

- `type`: `feat`, `fix`, `docs`, `chore`, `refactor`, `test`
- `NNN`: the GitHub issue number -- create the issue first if one does not exist
- `short-description`: kebab-case, 3-4 words max

Examples: `feat/153-pr-update-state`, `fix/148-workspace-gcm`, `docs/161-pillar-crt-spec`

`main` is the only long-lived branch. Never reuse a branch after its PR has merged.

---

## PR titles

Format: `type(scope): description (#NNN)`

Example: `feat(pr): add --state flag to pr update (#153)`

The issue number at the end is required so the PR is immediately traceable to its ticket.

---

## PR body check (`validate-pr`)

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

## How to contribute

1. Create or pick an issue from the [repo-scaffold Roadmap](https://github.com/users/blairg23/projects/6). Note the issue number (`NNN`).
2. Create the branch (safe to run locally -- this hits GitHub's API directly, it doesn't touch the local checkout) and open a container for it:
   ```bash
   poetry run repo-scaffold branch create --repo blairg23/repo-scaffold --name feat/NNN-short-description --from main
   poetry run repo-scaffold docker shell --repo blairg23/repo-scaffold --branch feat/NNN-short-description
   ```
   The local checkout stays on `main` throughout -- see "What needs a container (and what doesn't)" above.
3. Inside the container, make changes and commit as usual. The `pre-commit`
   hook (installed via `poetry run pre-commit install`, see README.md setup)
   runs the full gate automatically:
   ```bash
   poetry run tox -e precommit              # what the hook runs
   ```
   To get faster feedback before attempting a commit, run it manually first.
   If Black reformats files, re-stage them and re-run (either way).
4. Commit with a subject + blank line + body (see recent commits for style). No one-liners.
5. Open a PR using the PR template. Title must follow `type(scope): description (#NNN)`:
   ```bash
   poetry run repo-scaffold pr create \
     --repo blairg23/repo-scaffold \
     --title "feat(scope): your change (#NNN)" \
     --head feat/NNN-short-description \
     --body-file .github/pull_request_template.md
   ```
   Fill in the template's sections before opening the PR -- `--body-file` preserves the required fields that `--body "..."` would drop.
6. Add the issue to the project board (issues only -- not PRs):
   ```bash
   poetry run repo-scaffold project item-add \
     --project-title "repo-scaffold Roadmap" \
     --repo blairg23/repo-scaffold \
     --issue-number NNN
   ```
7. Link the issue as a sub-issue of its parent epic:
   ```bash
   poetry run repo-scaffold issue add-sub-issue \
     --repo blairg23/repo-scaffold \
     --parent EPIC_NUMBER \
     --child NNN
   ```

---

## Reading all PR feedback

GitHub stores PR feedback across three separate endpoints. Always check all three before
concluding there is no feedback -- each covers a different type:

```bash
# 1. Inline review threads (line-level comments, may be unresolved)
poetry run repo-scaffold pr review-threads --repo OWNER/REPO --pr-number N --json

# 2. General conversation comments (posted in the PR timeline)
poetry run repo-scaffold pr list-comments --repo OWNER/REPO --pr-number N --json

# 3. Submitted PR reviews (approve / request-changes / comment with a body)
poetry run repo-scaffold pr reviews --repo OWNER/REPO --pr-number N --json
```

`pr check-sop` only covers inline review threads (endpoint 1). Endpoints 2 and 3 must
be checked manually.

---

## Execution SOP

Deciding to execute means, in this order: **create a ticket -> work the ticket -> open a PR -> link both.**

- No implementation work starts without an issue to trace it to. If one doesn't exist, file it first (after searching open AND closed issues for overlap, per Standing rules).
- The PR that implements a ticket must reference it in both places: the PR title ends with `(#NNN)`, and the PR body links it via `Closes #NNN` (or `Related Issues / Epics` in the target repo's own template).
- This holds even for small or "obvious" fixes -- there is no size threshold below which the ticket step is skipped.
- **Exception: automated maintenance PRs opened directly by repo-scaffold's own tooling** (e.g. `sync templates`, `sync configs`, the dependabot.yml PR fallback in `apply rules`) are exempt. These are fully mechanical -- the change is entirely determined by repo-scaffold's own canonical source, no judgment call is being tracked -- the same way Dependabot itself never files a ticket before opening a PR. Agent-driven work is never exempt; this applies only to repo-scaffold's own bot-like automation.

---

## Review thread SOP

For every review thread on a PR you are working on, complete ALL four steps in order:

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

A thread is **NOT done** until all four steps are complete. To get THREAD_ID and COMMENT_ID:
```bash
poetry run repo-scaffold pr review-threads --repo OWNER/REPO --pr-number N --json
```

Verify SOP compliance before declaring work done:
```bash
poetry run repo-scaffold pr check-sop --repo OWNER/REPO --pr-number N
```

**The `check-sop` status check does not always refresh itself.** Step 2 (reply) is a
new review comment, so it re-triggers the workflow automatically. Steps 3 (resolve)
and 4 (react +1) have no corresponding GitHub Actions trigger event -- GitHub doesn't
expose a review thread's resolved/unresolved action, or comment reactions, to
workflow `on:` triggers. If `check-sop` still shows failed/stale after finishing all
four steps, refresh it manually:
```bash
poetry run repo-scaffold pr rerun --repo OWNER/REPO --pr-number N --failed-only
```
Without `--failed-only` it re-runs the newest run of each workflow on the PR's head
commit. With `--failed-only` it re-runs the failed jobs of every check suite whose
newest attempt failed, including older suites of the same workflow: GitHub counts
each suite (one per pull_request/review/review-comment event) for required checks,
so an old failed suite blocks the merge even when a newer run passed (#413).
Skipped runs are counted in one summary line.

---

## Testing

```bash
poetry run pytest                         # all tests
poetry run pytest tests/test_cli.py -q   # CLI only
poetry run tox -e precommit              # full gate: format + lint + type + coverage
```

Coverage must stay at or above 70%.

The suite is sealed off (#430): `tests/conftest.py` puts tmp, HOME and the global git config in a sandbox outside any git repo (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CEILING_DIRECTORIES`), and pytest exits 4 if it can't (e.g. `--basetemp` inside a repo). It also clears every repo-pointing git variable (`git rev-parse --local-env-vars`: `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR`, ...) and `GH_TOKEN`/`GITHUB_TOKEN*`, and removes the sandbox when the run ends (`RS_KEEP_TEST_TMP=1` keeps it). Don't rely on your real `~/.gitconfig` or env tokens in tests. The run also fails if any `.git-credentials*` file is left in the repo under test or a repo around cwd/TMPDIR/HOME.

---

## Standing rules

- **Docs ship with code.** Any PR that adds, changes, or deprecates a feature must update AGENTS.md, CLAUDE.md, and any relevant docs/ files in the same commit. A feature is not done until the docs reflect it. Deprecating a workflow means removing or replacing its documentation immediately -- stale docs cause real agent failures.
- Never use `gh` CLI -- use repo-scaffold commands or `github_api.py` directly.
- Never merge or close PRs -- only CODEOWNERS may do that.
- Never push to a branch whose PR is already merged -- cut a fresh branch from main.
- Always use issue and PR templates -- no freeform bodies.
- Before creating a ticket, search open AND closed issues for overlap. Update the existing ticket instead of creating a duplicate.
- Always add issues to the project board after creating them (issues only, not PRs).
- Commit messages: subject + blank line + body. No one-liners.
- Git identity: confirm `user.name` and `user.email` are real values before the first commit.
- Every ticket must have an `epic:<slug>` label before moving to In Progress. No orphans in the active lane. Tickets without an epic belong in `epic:maintenance` (Maintenance & Chores) until triaged into the correct epic.
- Epic slugs must be lowercase-kebab names derived from the epic title -- never numbers. Example: `epic:agent-orchestrator`, not `epic:48`. A slug must be human-readable without looking up the issue.
- Issue titles must be plain descriptive text -- never invent a prefix scheme. No `REPO-N:`, no `[Ticket]`, no `[EPIC]`, no `A1:`, no Jira-style codes. The issue number is GitHub's job.

### Triage workflow for orphaned tickets

```bash
# 1. Dry run -- see what is unaffiliated
poetry run repo-scaffold issue sync-hierarchy --repo OWNER/REPO

# 2. Label each orphan with the correct epic slug
poetry run repo-scaffold issue label --repo OWNER/REPO --issue-number N --add epic:maintenance

# 3. Re-run with --apply to backfill parent/child links
poetry run repo-scaffold issue sync-hierarchy --repo OWNER/REPO --apply
```

This file is the canonical agent reference. All other docs (CLAUDE.md, docs/WORKFLOW.md, .claude/prompt.md) defer to it for branch naming, PR conventions, execution SOP, and review SOP.

See [CLAUDE.md](CLAUDE.md) for portability and agnosticism requirements.
See [examples/README.md](examples/README.md) for backlog and ticket format examples.
