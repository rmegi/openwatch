# pr-reviewer

Milestone 1 of the PR reviewer kickoff: review one PR revision with Codex and Claude, keep every
result inspectable, and compare engines on the same input without rerunning them.

## Setup

Requirements on the machine (macOS or Linux):

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- git
- GitHub CLI, logged in with read access to the target repository: `gh auth status`
- Codex CLI, logged in: `codex login status`
- Claude Code CLI, logged in: `claude --version`

Install:

```bash
uv venv --python 3.11 .venv
uv pip install -e '.[dev]'
```

## Use

Review the PR's latest revision with both engines, two at a time:

```bash
.venv/bin/pr-reviewer run --pr https://github.com/<owner>/<repo>/pull/<n> --engine codex --engine claude --jobs 2
```

Review a historical revision (for example, the head that Copilot commented on):

```bash
.venv/bin/pr-reviewer run --pr <url> --head <sha> --base <sha> --engine codex
```

or put the same fields in a case file, `{"pr": "<url>", "base": "<sha>", "head": "<sha>"}`, and pass `--case case.json`.

Compare stored runs:

```bash
.venv/bin/pr-reviewer compare --runs <run-id> <run-id>
```

Other options: `--timeout` (seconds per engine, default 1800), `--codex-model`, `--codex-effort`,
`--claude-model`, `--claude-effort`, `--runs-dir` (default `./runs`), `--cache-dir`.

Exit code: 0 if every run completed, 2 if any was partial, 1 if any failed, 130 if cancelled.
Ctrl-C stops running engines and records the runs as cancelled.

## What a run stores

`runs/<run-id>/`:

| File | Contents |
|---|---|
| `manifest.json` | Input: repository, PR, base/head/merge-base, snapshot ID, engine version, model, effort, prompt version, tools, limits, attempt ID |
| `result.json` | Status and reasons, normalized findings, coverage limitations, integrity check, timing, usage, cost, diagnostics |
| `report.md` | The readable report |
| `raw/` | Unmodified engine output (`stdout.txt`, `stderr.txt`, Codex `last_message.md`, Claude `prompt.md`) and the exact command |
| `snapshot/` | The isolated checkout that was reviewed |

Status is one of `completed`, `partial`, `failed` or `cancelled`. A zero exit code is not enough for
`completed`: authentication errors, timeouts, empty or invalid output, and unparseable findings all
produce `failed` or `partial`, never a clean review. If the engine changed the snapshot, the run is
`partial` and the report says so.

Usage is `measured` only when the engine reported it. Actual cost is recorded as `unavailable`
because neither CLI exposes billed cost under a subscription login; Claude's API-equivalent estimate
is kept separately and labelled as an estimate.

## How the engines run

- **Codex**: its native review, `codex exec -s read-only review --base review-base --json --ephemeral`.
  The read-only sandbox also blocks network access.
- **Claude**: `claude -p` with a versioned prompt (`claude-review-v1`), a JSON schema for findings,
  only `Read`, `Grep`, `Glob` and read-only `git` commands allowed, no MCP servers, no saved session.

Each run gets its own snapshot: a new repository holding only the history reachable from the base and
head commits, with no remote and no other branches. Commits made after the reviewed revision are
not present.

## Tests

```bash
.venv/bin/pytest
```

The tests use stand-in engine executables (`tests/fakes/`) and local git repositories. They make no
network calls and use no paid model. Live runs are done by hand with the commands above.
