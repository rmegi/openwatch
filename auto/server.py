#!/usr/bin/env python3
"""openwatch trigger + tiny status UI: GET /ui/{token}, GET /r/{token}?branch=&level=."""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

RULES_FILE = Path("/root/openwatch/auto/rules.md")
SKILL_ROOTS = [
    Path.home() / ".claude" / "skills",
    Path.home() / ".claude" / "plugins",
    Path("/root/openwatch/auto/skills"),
]

ROOT = Path("/root/openwatch")
AUTO = ROOT / "auto"
RUNS_DIR = ROOT / "runs"
OPENWATCH = ROOT / ".venv" / "bin" / "openwatch"
TOKEN_FILE = AUTO / "token"

LEVELS = {
    "easy": ["--engine", "claude", "--jobs", "1"],
    "hard": ["--engine", "codex", "--engine", "claude", "--jobs", "2"],
}

_inflight: dict[str, dict] = {}
_inflight_lock = threading.Lock()


def sh(*args: str, input_text: str | None = None) -> str:
    r = subprocess.run(list(args), input=input_text, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{args[0]} failed ({r.returncode}): {(r.stderr or r.stdout).strip()}")
    return r.stdout


def _engine_name(res: dict) -> str:
    e = res.get("engine")
    return e.get("name", "?") if isinstance(e, dict) else (e or "?")


def find_pr_for_branch(branch: str) -> dict:
    out = sh("gh", "search", "prs",
             f"head:{branch}", "state:open", "author:@me",
             "--json", "number,url,repository")
    hits = json.loads(out)
    if not hits:
        raise HTTPException(404, f"no open PR with head={branch!r} authored by you")
    if len(hits) > 1:
        raise HTTPException(409, f"{len(hits)} open PRs with head={branch!r}")
    h = hits[0]
    return {"url": h["url"], "number": h["number"], "repo": h["repository"]["nameWithOwner"], "branch": branch}


def changed_lines(pr_url: str) -> dict[str, set[int]]:
    patch = sh("gh", "pr", "diff", pr_url)
    out: dict[str, set[int]] = {}
    current: str | None = None
    new_line = 0
    for line in patch.splitlines():
        if line.startswith("diff --git"):
            current = None
        elif line.startswith("+++ b/"):
            current = line[6:]
            out.setdefault(current, set())
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            if m:
                new_line = int(m.group(1))
        elif current is not None:
            if line.startswith("+") and not line.startswith("+++"):
                out[current].add(new_line)
                new_line += 1
            elif line.startswith(" "):
                new_line += 1
    return out


def _sev_label(s) -> str:
    if isinstance(s, dict):
        return str(s.get("label") or "").upper()
    return str(s or "").upper()


def build_review(results: list[dict], diff_lines: dict[str, set[int]]) -> dict:
    inline: list[dict] = []
    overflow: list[str] = []
    summaries: list[str] = []
    for res in results:
        engine = _engine_name(res)
        if res.get("summary"):
            summaries.append(f"**{engine}:** {res['summary']}")
        for f in res.get("findings") or []:
            loc = f.get("location") or {}
            path = loc.get("file")
            line = loc.get("line_end") or loc.get("line_start")
            sev = _sev_label(f.get("severity"))
            trig = f.get("trigger") or f.get("title") or ""
            cons = f.get("consequence") or f.get("claim") or ""
            body = f"**[{engine}{' · ' + sev if sev else ''}]** {trig}" + (f"\n\n{cons}" if cons else "")
            if path and line and int(line) in diff_lines.get(path, set()):
                inline.append({"path": path, "line": int(line), "side": "RIGHT", "body": body})
            else:
                overflow.append(f"- `{path}:{line}` — {body}" if path and line else f"- (no loc) — {body}")
    parts = ["🤖 **openwatch** review"]
    if summaries:
        parts.append("\n\n".join(summaries))
    if overflow:
        parts.append("**Off-diff findings:**\n\n" + "\n".join(overflow))
    elif inline:
        parts.append("All findings posted inline.")
    elif not summaries:
        parts.append("No findings.")
    return {"body": "\n\n".join(parts), "event": "COMMENT", "comments": inline}


def post_review(repo: str, pr_number: int, payload: dict) -> None:
    owner, name = repo.split("/")
    sh("gh", "api", f"repos/{owner}/{name}/pulls/{pr_number}/reviews",
       "--method", "POST", "-H", "Accept: application/vnd.github+json",
       "--input", "-", input_text=json.dumps(payload))


def run_review(pr: dict, level: str) -> None:
    with _inflight_lock:
        _inflight[pr["url"]] = {
            "branch": pr.get("branch"),
            "level": level,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "pr_number": pr["number"],
            "repo": pr["repo"],
            "pr_url": pr["url"],
        }
    try:
        before = {p.name for p in RUNS_DIR.iterdir()} if RUNS_DIR.exists() else set()
        args = list(LEVELS[level])
        if RULES_FILE.exists() and RULES_FILE.stat().st_size > 0:
            args += ["--rules", str(RULES_FILE)]
        sh(str(OPENWATCH), "run", "--pr", pr["url"], *args)
        after = {p.name for p in RUNS_DIR.iterdir()}
        results = []
        for rid in sorted(after - before):
            rf = RUNS_DIR / rid / "result.json"
            if rf.exists():
                results.append(json.loads(rf.read_text()))
        if not results:
            print(f"no result.json for {pr['url']}", flush=True, file=sys.stderr)
            return
        payload = build_review(results, changed_lines(pr["url"]))
        post_review(pr["repo"], pr["number"], payload)
        print(f"posted review on {pr['url']}: {len(payload['comments'])} inline", flush=True)
    except Exception as e:
        print(f"review failed for {pr['url']}: {e}", flush=True, file=sys.stderr)
    finally:
        with _inflight_lock:
            _inflight.pop(pr["url"], None)


def list_recent_runs(limit: int = 20) -> list[dict]:
    if not RUNS_DIR.exists():
        return []
    dirs = sorted((p for p in RUNS_DIR.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    out = []
    for d in dirs:
        rj = d / "result.json"
        if not rj.exists():
            continue
        try:
            res = json.loads(rj.read_text())
        except Exception:
            continue
        pr = res.get("pr") or {}
        out.append({
            "id": d.name,
            "engine": _engine_name(res),
            "status": res.get("status"),
            "pr_url": pr.get("url"),
            "pr_number": pr.get("number"),
            "findings": len(res.get("findings") or []),
            "summary": (res.get("summary") or "")[:200] or None,
            "ended_at": (res.get("timing") or {}).get("ended_at"),
        })
    return out


def _parse_skill(text: str) -> tuple[str | None, str | None, str]:
    """Return (name, description, body) from a SKILL.md with optional YAML frontmatter."""
    if not text.startswith("---"):
        return (None, None, text.strip())
    end = text.find("\n---", 4)
    if end == -1:
        return (None, None, text.strip())
    fm = text[3:end].strip()
    body = text[end + 4:].lstrip("\n")
    name = desc = None
    for line in fm.splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip().strip('"\'')
        if k == "name":
            name = v
        elif k == "description":
            desc = v
    return (name, desc, body.strip())


def list_skills() -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for root in SKILL_ROOTS:
        if not root.exists():
            continue
        for p in root.rglob("SKILL.md"):
            try:
                text = p.read_text(errors="replace")
            except Exception:
                continue
            name, desc, body = _parse_skill(text)
            name = name or p.parent.name
            if name in seen:
                continue
            seen.add(name)
            out.append({"id": str(p), "name": name,
                        "description": desc or "", "body": body})
    return sorted(out, key=lambda s: s["name"])


def detect_agents() -> list[dict]:
    agents = []
    for name in ["codex", "claude"]:
        try:
            v = sh(name, "--version").strip().splitlines()[0]
            agents.append({"name": name, "version": v, "available": True})
        except Exception as e:
            agents.append({"name": name, "version": None, "available": False, "error": str(e)})
    return agents


def load_token() -> str:
    AUTO.mkdir(exist_ok=True)
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(32))
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text().strip()


app = FastAPI()
TOKEN = load_token()
AGENTS = detect_agents()


def _check(token: str) -> None:
    if not secrets.compare_digest(token, TOKEN):
        raise HTTPException(401, "bad token")


def _trigger_core(branch: str, level: str) -> dict:
    if level not in LEVELS:
        raise HTTPException(400, f"level must be one of {list(LEVELS)}")
    pr = find_pr_for_branch(branch)
    with _inflight_lock:
        if pr["url"] in _inflight:
            raise HTTPException(409, "already reviewing this PR")
    threading.Thread(target=run_review, args=(pr, level), daemon=True).start()
    return {"status": "started", "pr": pr["url"], "level": level}


@app.get("/r/{token}")
def trigger(token: str, branch: str = Query(...), level: str = Query("easy")):
    _check(token)
    return _trigger_core(branch, level)


@app.get("/ui/{token}", response_class=HTMLResponse)
def ui(token: str):
    _check(token)
    return HTMLResponse(UI_HTML.replace("__TOKEN__", token))


@app.get("/api/{token}/status")
def api_status(token: str):
    _check(token)
    with _inflight_lock:
        inflight = list(_inflight.values())
    return {"agents": AGENTS, "inflight": inflight, "recent": list_recent_runs(20)}


@app.get("/api/{token}/trigger")
def api_trigger(token: str, branch: str | None = Query(None),
                pr_url: str | None = Query(None), level: str = Query("easy")):
    _check(token)
    if pr_url:
        m = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", pr_url)
        if not m:
            raise HTTPException(400, "bad pr_url")
        repo, number = m.group(1), int(m.group(2))
        try:
            meta = json.loads(sh("gh", "pr", "view", pr_url,
                                 "--json", "headRefName"))
        except RuntimeError as e:
            raise HTTPException(404, f"pr not found: {e}")
        pr = {"url": pr_url, "number": number, "repo": repo, "branch": meta["headRefName"]}
        if level not in LEVELS:
            raise HTTPException(400, f"level must be one of {list(LEVELS)}")
        with _inflight_lock:
            if pr["url"] in _inflight:
                raise HTTPException(409, "already reviewing this PR")
        threading.Thread(target=run_review, args=(pr, level), daemon=True).start()
        return {"status": "started", "pr": pr["url"], "level": level}
    if not branch:
        raise HTTPException(400, "pass branch or pr_url")
    return _trigger_core(branch, level)


@app.get("/api/{token}/repos")
def api_repos(token: str):
    _check(token)
    out = sh("gh", "api",
             "/user/repos?per_page=100&sort=pushed&affiliation=owner,organization_member,collaborator",
             "--jq", ".[].full_name")
    repos = [line for line in out.splitlines() if line]
    return {"repos": repos}


@app.get("/api/{token}/prs")
def api_prs(token: str, repo: str = Query(...)):
    _check(token)
    out = sh("gh", "pr", "list", "--repo", repo, "--state", "open",
             "--json", "number,title,headRefName,url,author",
             "--limit", "50")
    return {"prs": json.loads(out)}


@app.get("/api/{token}/skills")
def api_skills(token: str):
    _check(token)
    return {"skills": [{"id": s["id"], "name": s["name"], "description": s["description"]}
                       for s in list_skills()]}


@app.get("/api/{token}/skill")
def api_skill(token: str, id: str = Query(...)):
    _check(token)
    for s in list_skills():
        if s["id"] == id:
            return {"body": s["body"], "name": s["name"]}
    raise HTTPException(404, "skill not found")


@app.get("/api/{token}/rules")
def api_get_rules(token: str):
    _check(token)
    return {"rules": RULES_FILE.read_text() if RULES_FILE.exists() else ""}


@app.post("/api/{token}/rules")
def api_set_rules(token: str, payload: dict = Body(...)):
    _check(token)
    text = (payload.get("rules") or "").strip()
    if text:
        RULES_FILE.write_text(text)
    elif RULES_FILE.exists():
        RULES_FILE.unlink()
    return {"ok": True, "bytes": len(text)}


@app.get("/healthz")
def healthz():
    return {"ok": True}


UI_HTML = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>openwatch</title>
<style>
  body { font: 14px/1.4 ui-monospace, Menlo, monospace; max-width: 820px; margin: 2rem auto; padding: 0 1rem; color: #ddd; background: #111; }
  h1 { font-size: 1.4rem; margin: 0 0 1.5rem; }
  h2 { font-size: 0.8rem; margin: 2rem 0 0.5rem; color: #888; text-transform: uppercase; letter-spacing: 0.1em; }
  .chip { display: inline-block; padding: 2px 6px; border-radius: 3px; font-size: 11px; background: #333; margin-right: 6px; }
  .ok { background: #1a3; color: #fff; }
  .bad { background: #a31; color: #fff; }
  .pending { background: #a73; color: #fff; }
  .card { border: 1px solid #333; padding: 10px 12px; margin: 6px 0; border-radius: 4px; background: #1a1a1a; }
  a { color: #7af; text-decoration: none; }
  a:hover { text-decoration: underline; }
  input, select, button { background: #222; color: #ddd; border: 1px solid #444; padding: 7px 10px; font: inherit; border-radius: 3px; }
  button { cursor: pointer; background: #2a4; border-color: #2a4; color: #fff; }
  button:hover { background: #3b5; border-color: #3b5; }
  form { display: flex; gap: 8px; align-items: center; margin-bottom: 0.5rem; flex-wrap: wrap; }
  form select, form input { min-width: 0; max-width: 100%; }
  #repo { flex: 1 1 200px; }
  #pr { flex: 2 1 320px; }
  #pr:disabled { opacity: 0.6; }
  form select[name=level] { flex: 0 0 auto; }
  form button { flex: 0 0 auto; }
  #msg { color: #a94; min-height: 1.2em; margin: 4px 0; font-size: 12px; }
  .muted { color: #888; }
  .findings { color: #c84; }
  .no-findings { color: #4a4; }
  .summary { color: #aaa; margin-top: 4px; font-size: 12px; }
  details { margin: 0.5rem 0 1rem; }
  details summary { cursor: pointer; color: #888; font-size: 12px; user-select: none; }
  details summary:hover { color: #ccc; }
  textarea { width: 100%; min-height: 160px; background: #0f0f0f; color: #ddd; border: 1px solid #333; padding: 8px; font: 12px/1.5 ui-monospace, monospace; border-radius: 3px; box-sizing: border-box; }
  .row { display: flex; gap: 8px; align-items: center; margin-top: 6px; }
</style>
</head>
<body>
<h1>🤖 openwatch</h1>

<h2>Review a PR</h2>
<form id="trigger">
  <input id="repo" list="repoList" placeholder="type repo (e.g. shifters)" autocomplete="off" required>
  <datalist id="repoList"></datalist>
  <input id="pr" list="prList" placeholder="pick a repo first" autocomplete="off" required disabled>
  <datalist id="prList"></datalist>
  <select name="level">
    <option value="easy">easy — claude only</option>
    <option value="hard">hard — claude + codex</option>
  </select>
  <button>review</button>
</form>
<div id="msg"></div>

<details>
  <summary>Review rules (Claude only — Codex uses its native review)</summary>
  <div class="row">
    <select id="skill" style="flex: 1 1 200px;"><option value="">(load from skill…)</option></select>
    <button type="button" id="loadSkill">load</button>
    <button type="button" id="appendSkill">append</button>
  </div>
  <textarea id="rules" placeholder="e.g.&#10;- flag any new TODO without a tracking issue&#10;- prefer dependency injection over module globals&#10;- security: reject raw SQL concatenation&#10;&#10;or pick a skill above and click load/append."></textarea>
  <div class="row">
    <button type="button" id="saveRules">save rules</button>
    <span id="rulesMsg" class="muted"></span>
  </div>
</details>

<h2>Agents</h2>
<div id="agents"></div>

<h2>In progress</h2>
<div id="inflight"></div>

<h2>Recent</h2>
<div id="recent"></div>

<script>
const TOKEN = "__TOKEN__";
const API = `/api/${TOKEN}`;
function esc(s) { return String(s ?? "").replace(/[<>&"]/g, c => ({"<":"&lt;",">":"&gt;","&":"&amp;",'"':"&quot;"})[c]); }
function ago(iso) {
  if (!iso) return "";
  const s = Math.max(0, Math.round((Date.now() - new Date(iso)) / 1000));
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.round(s/60) + "m ago";
  if (s < 86400) return Math.round(s/3600) + "h ago";
  return Math.round(s/86400) + "d ago";
}
async function refresh() {
  try {
    const r = await fetch(API + "/status");
    const d = await r.json();
    document.getElementById("agents").innerHTML = d.agents.map(a =>
      `<div class="card"><span class="chip ${a.available ? "ok" : "bad"}">${a.available ? "ready" : "offline"}</span><b>${esc(a.name)}</b> <span class="muted">${esc(a.version || a.error || "")}</span></div>`
    ).join("");
    document.getElementById("inflight").innerHTML = d.inflight.length === 0
      ? '<div class="muted">nothing running</div>'
      : d.inflight.map(i =>
        `<div class="card"><span class="chip pending">running · ${ago(i.started_at)}</span><b>${esc(i.branch)}</b> → <a href="${esc(i.pr_url)}" target="_blank">PR #${i.pr_number}</a> <span class="muted">${esc(i.level)}</span></div>`
      ).join("");
    document.getElementById("recent").innerHTML = d.recent.length === 0
      ? '<div class="muted">no runs yet</div>'
      : d.recent.map(r => {
        const findingsCls = r.findings ? "findings" : "no-findings";
        return `<div class="card"><span class="chip ${r.status === "completed" ? "ok" : "bad"}">${esc(r.status)}</span><b>${esc(r.engine)}</b>${r.pr_url ? ` → <a href="${esc(r.pr_url)}" target="_blank">PR #${r.pr_number}</a>` : ""} <span class="${findingsCls}">${r.findings} findings</span> <span class="muted">${ago(r.ended_at)}</span>${r.summary ? `<div class="summary">${esc(r.summary)}</div>` : ""}</div>`;
      }).join("");
  } catch (e) {
    document.getElementById("msg").textContent = "status fetch failed: " + e;
  }
}
let REPOS = [];
let PR_MAP = {};
async function loadRepos() {
  try {
    const r = await fetch(API + "/repos");
    const d = await r.json();
    REPOS = d.repos;
    document.getElementById("repoList").innerHTML = REPOS.map(x => `<option value="${esc(x)}">`).join("");
  } catch (e) {
    document.getElementById("msg").textContent = "repos fetch failed: " + e;
  }
}
async function loadPRs(repo) {
  const prInput = document.getElementById("pr");
  const dl = document.getElementById("prList");
  prInput.value = "";
  PR_MAP = {};
  if (!REPOS.includes(repo)) {
    prInput.disabled = true;
    prInput.placeholder = "pick a valid repo first";
    dl.innerHTML = "";
    return;
  }
  prInput.disabled = true;
  prInput.placeholder = "loading PRs…";
  dl.innerHTML = "";
  try {
    const r = await fetch(`${API}/prs?repo=${encodeURIComponent(repo)}`);
    const d = await r.json();
    if (d.prs.length === 0) {
      prInput.placeholder = "no open PRs";
      return;
    }
    dl.innerHTML = d.prs.map(p => {
      const who = (p.author && p.author.login) ? ` @${p.author.login}` : "";
      const label = `#${p.number} · ${p.headRefName} — ${p.title}${who}`;
      PR_MAP[label] = p.url;
      return `<option value="${esc(label)}">`;
    }).join("");
    prInput.disabled = false;
    prInput.placeholder = `search ${d.prs.length} open PRs by number, branch, title…`;
  } catch (e) {
    document.getElementById("msg").textContent = "prs fetch failed: " + e;
  }
}
document.getElementById("repo").addEventListener("input", (e) => {
  if (REPOS.includes(e.target.value)) loadPRs(e.target.value);
});
document.getElementById("trigger").addEventListener("submit", async (e) => {
  e.preventDefault();
  const pr_url = PR_MAP[document.getElementById("pr").value];
  const level = e.target.querySelector("select[name=level]").value;
  if (!pr_url) { document.getElementById("msg").textContent = "pick a PR from the list"; return; }
  document.getElementById("msg").textContent = "queueing…";
  try {
    const r = await fetch(`${API}/trigger?pr_url=${encodeURIComponent(pr_url)}&level=${level}`);
    const d = await r.json();
    if (r.ok) {
      document.getElementById("msg").innerHTML = `started · <a href="${esc(d.pr)}" target="_blank">${esc(d.pr)}</a>`;
      refresh();
    } else {
      document.getElementById("msg").textContent = "error: " + (d.detail || JSON.stringify(d));
    }
  } catch (err) {
    document.getElementById("msg").textContent = "error: " + err;
  }
});
async function loadRules() {
  try {
    const r = await fetch(API + "/rules");
    const d = await r.json();
    document.getElementById("rules").value = d.rules || "";
  } catch (e) { /* ignore */ }
}
async function loadSkills() {
  try {
    const r = await fetch(API + "/skills");
    const d = await r.json();
    const sel = document.getElementById("skill");
    if (d.skills.length === 0) {
      sel.innerHTML = '<option value="">no skills found — drop SKILL.md files in ~/.claude/skills/</option>';
      return;
    }
    sel.innerHTML = '<option value="">(load from skill…)</option>' + d.skills.map(s =>
      `<option value="${esc(s.id)}" title="${esc(s.description)}">${esc(s.name)}${s.description ? " — " + esc(s.description.slice(0, 60)) : ""}</option>`
    ).join("");
  } catch (e) { /* ignore */ }
}
async function applySkill(mode) {
  const id = document.getElementById("skill").value;
  if (!id) return;
  const msg = document.getElementById("rulesMsg");
  msg.textContent = "loading skill…";
  try {
    const r = await fetch(`${API}/skill?id=${encodeURIComponent(id)}`);
    const d = await r.json();
    if (!r.ok) { msg.textContent = "error: " + (d.detail || "unknown"); return; }
    const ta = document.getElementById("rules");
    ta.value = mode === "append" && ta.value.trim()
      ? ta.value.trimEnd() + "\n\n" + d.body
      : d.body;
    msg.textContent = `loaded ${d.name}`;
    setTimeout(() => { msg.textContent = ""; }, 2000);
  } catch (e) { msg.textContent = "error: " + e; }
}
document.getElementById("loadSkill").addEventListener("click", () => applySkill("load"));
document.getElementById("appendSkill").addEventListener("click", () => applySkill("append"));
document.getElementById("saveRules").addEventListener("click", async () => {
  const text = document.getElementById("rules").value;
  const msg = document.getElementById("rulesMsg");
  msg.textContent = "saving…";
  try {
    const r = await fetch(API + "/rules", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({rules: text}),
    });
    const d = await r.json();
    msg.textContent = r.ok ? `saved (${d.bytes} bytes)` : "error: " + (d.detail || "unknown");
    setTimeout(() => { msg.textContent = ""; }, 3000);
  } catch (e) { msg.textContent = "error: " + e; }
});
loadRepos();
loadRules();
loadSkills();
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def _selfcheck() -> None:
    diff = {"a.py": {10}}
    res = [{"engine": {"name": "codex"}, "summary": "s", "findings": [
        {"location": {"file": "a.py", "line_start": 10, "line_end": 10},
         "severity": {"label": "P2", "scale": "codex", "rank": 2},
         "title": "x", "claim": "y"}]}]
    p = build_review(res, diff)
    assert p["event"] == "COMMENT"
    assert len(p["comments"]) == 1 and p["comments"][0]["line"] == 10
    assert "**codex:** s" in p["body"]
    assert "P2" in p["comments"][0]["body"]
    runs = list_recent_runs(5)
    assert isinstance(runs, list)
    print("selfcheck OK")


if __name__ == "__main__":
    if "--selfcheck" in sys.argv:
        _selfcheck()
    else:
        uvicorn.run(app, host="0.0.0.0", port=8777)
