# openwatch

Review GitHub pull requests with Codex and Claude, keep every result inspectable, and compare the
engines on exactly the same input. This is Milestone 1 of the PR reviewer kickoff, plus the case
builder needed to start Milestone 2 (historical comparison against Copilot findings).

## Server setup (Linux)

1. Install the tools:
   - Python 3.11+ and [uv](https://docs.astral.sh/uv/)
   - git
   - [GitHub CLI](https://cli.github.com/)
   - Codex CLI: `npm install -g @openai/codex`
   - Claude Code CLI: `npm install -g @anthropic-ai/claude-code`

2. Log in. These hosts usually have no browser, so use the headless options:

   ```bash
   gh auth login                 # choose "Paste an authentication token" or the device flow
   codex login --device-auth     # prints a code to enter on another device
   claude setup-token            # creates a long-lived token for a subscription login
   ```

   Using an API key instead (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) bills every review per token.
   `openwatch doctor` warns when one is set.

3. Install openwatch:

   ```bash
   git clone <this repo> openwatch && cd openwatch
   uv venv --python 3.11 .venv
   uv pip install -e '.[dev]'
   ```

4. Check the machine before spending any model usage:

   ```bash
   .venv/bin/openwatch doctor --repo <owner>/<repo>
   ```

   It checks Python, git, `gh` login and repository access, Codex and Claude installation and login,
   that the installed CLIs still have the options openwatch uses, and that the runs and cache folders
   are writable with enough free disk. Exit code 0 means ready.

Optional environment: `OPENWATCH_RUNS_DIR` (default `./runs`), `OPENWATCH_CACHE_DIR` (default
`~/.cache/openwatch/repos`).

## Review a PR

The PR's latest revision, both engines at once:

```bash
.venv/bin/openwatch run --pr https://github.com/<owner>/<repo>/pull/<n> --engine codex --engine claude --jobs 2
```

When more than one engine runs, a comparison is written to `runs/comparisons/`.

Options: `--base`/`--head` (explicit commits), `--rules FILE` (review guidance for Claude, e.g.
`rules/robot-code-v1.md`), `--timeout` (seconds per engine, default 1800), `--codex-model`,
`--codex-effort`, `--claude-model`, `--claude-effort`.

Exit code: 0 if every run completed, 2 if any was partial, 1 if any failed, 130 if cancelled.
Ctrl-C stops running engines and records the runs as cancelled.

## Historical cases from Copilot reviews

```bash
.venv/bin/openwatch case --pr https://github.com/<owner>/<repo>/pull/<n>
.venv/bin/openwatch run --case cases/<owner>-<repo>-<n>-r1/case.json --engine codex --engine claude --jobs 2 --rules rules/robot-code-v1.md
```

`case` writes one folder per Copilot review of the PR:

- `case.json`, which the engines may see: the commit Copilot reviewed (head) and its fork point
  from the base branch (base). The PR description is left out by default because it may have been
  edited after the review; `--include-description` keeps it.
- `evaluator.json`, for scoring only: Copilot's comments, later PR commits, and an empty
  `human_judgment` slot per comment (confirmed, incorrect, pre-existing, intentional, needs context).
  It is never given to an engine.

The snapshot for a case holds only history up to those two commits, so later fixes are not visible.

## Other commands

```bash
.venv/bin/openwatch list                                 # stored runs
.venv/bin/openwatch compare --runs <run-id> <run-id>     # compare without rerunning engines
```

Global options go before the command: `openwatch --runs-dir /data/runs list`.

## What a run stores

`runs/<run-id>/`:

| File | Contents |
|---|---|
| `manifest.json` | Input: repository, PR, case ID, base/head/merge-base, snapshot ID, engine version, model, effort, prompt and rules version, tools, limits, attempt ID |
| `result.json` | Status and reasons, normalized findings, coverage limitations, integrity check, timing, usage, cost, diagnostics |
| `report.md` | The readable report |
| `raw/` | Unmodified engine output (`stdout.txt`, `stderr.txt`, Codex `last_message.md`, Claude `prompt.md`) and the exact command |
| `snapshot/` | The isolated checkout that was reviewed |

Status is one of `completed`, `partial`, `failed` or `cancelled`. A zero exit code is not enough for
`completed`: authentication errors, timeouts, empty or invalid output, and unparseable findings all
produce `failed` or `partial`, never a clean review. Specifically:

- **Codex** must emit `turn.completed` and write its final message file; otherwise the run failed.
  Native review gives only rendered text, so a review with no findings section counts as clean only
  when the message positively says nothing was found (for example "did not find any bugs" or "the
  patch looks correct") and says nothing about being unable to finish. Anything else is `partial`
  and needs a human to read the original output.
- **Claude** must return `findings` (list), `summary` (string), `coverage_limitations` (list of
  strings) and `review_complete` (boolean). Missing or wrongly typed fields fail the run; the
  received result and its findings stay in diagnostics.
- If the report cannot be rendered, the run is recorded as `failed` with the error, and a minimal
  `report.md` says so.
- `integrity.source_unchanged` is `true` or `false` only when the check completed; if the check
  itself fails it is `null` (unknown) and the run is `partial`.
- Timeouts and Ctrl-C also apply while the prompt is being sent, and queued engines that have not
  started are not launched after cancellation.

Usage is `measured` only when the engine reported real numeric counters (booleans excluded); empty
or all-zero usage is unavailable. Codex review mode (0.179) reports zero for every token count, so
its usage is recorded as unavailable. Actual cost is unavailable for
both engines under a subscription login; Claude's API-equivalent estimate is kept separately and
labelled as an estimate.

## How the engines run

- **Codex**: its native review, `codex exec -s read-only review --base review-base --json --ephemeral`.
  The read-only sandbox also blocks network access. `--rules` is not applied to Codex.
- **Claude**: `claude -p` with a versioned prompt (`claude-review-v1`), a JSON schema for findings,
  only `Read`, `Grep`, `Glob` and read-only `git` commands allowed, no MCP servers, no saved session.

Each run gets its own snapshot: a new repository holding only the history reachable from the base and
head commits, with no remote and no other branches.

## Known limits

- Codex does not report which model it used in review mode.
- The two engines do not get identical instructions: Codex uses its native review, Claude uses the
  openwatch prompt plus optional rules.
- Git submodules and companion repositories (e.g. RCU) are not added to the snapshot yet.
- Snapshots are kept per run; delete old `runs/<id>/snapshot` folders if disk gets tight.

## Tests

```bash
.venv/bin/pytest
```

The tests use stand-in `gh`, `codex` and `claude` executables (`tests/fakes/`) and local git
repositories. They make no network calls and use no paid model. CI runs them on Linux and macOS.
