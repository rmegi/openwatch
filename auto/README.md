# openwatch/auto — private-URL trigger + web UI

A tiny FastAPI service that exposes openwatch behind a secret-token URL, so a
PR review can be fired from a browser bookmark, curl, or Slack. Includes a
small web UI to pick repo + PR, edit Claude review rules (optionally loaded
from installed Claude Code skills), and watch in-flight / recent runs.

Not part of the openwatch CLI proper — this is a thin wrapper around it.

## Install (on a host that already has openwatch set up)

```
uv pip install --python .venv/bin/python fastapi "uvicorn[standard]"
sudo cp auto/openwatch-trigger.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openwatch-trigger
```

A random token is created on first start at `auto/token`. The UI is served at
`http://<host>:8777/ui/<token>`. The programmatic trigger is
`GET /r/<token>?branch=<name>&level=easy|hard`.

## Paths (hard-coded today; env-var-ize later)

- `/root/openwatch` — repo root
- `/root/openwatch/.venv/bin/openwatch` — openwatch CLI
- `/root/openwatch/runs` — openwatch run outputs
- `/root/openwatch/auto/rules.md` — Claude `--rules` file
- `/root/.claude/skills`, `/root/.claude/plugins`, `auto/skills` — SKILL.md scan roots

## Caveats

- `--rules` only applies to Claude; openwatch exposes no prompt override for Codex.
- gh must be logged in with `repo` scope so posting PR reviews works.
- Service runs as root with `HOME=/root` so gh/codex/claude find their creds.
- Token is a bearer secret — anyone with the URL can trigger reviews.
