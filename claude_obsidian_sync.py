#!/usr/bin/env python3
"""
claude_obsidian_sync.py — Mirror Claude Code chat transcripts into an Obsidian vault.

Reads the JSONL session files Claude Code writes under its projects directory,
extracts the human-readable conversation (skipping verbose tool blobs),
scrubs credentials, and writes one readable Markdown note per session into an
Obsidian vault — with project auto-detection, a graph-friendly filename, and a
generated _INDEX grouped by project.

Designed to run unattended on a schedule (cron / Task Scheduler), so that even
after `/compact` or `/clear` the recent conversation is on disk and reloadable
as context ("read Knowledge/Chat Sync/<file>.md").

Configuration is via environment variables (see CONFIG below) — no hard-coded
personal paths. Sessions inactive for more than INACTIVE_DAYS move to _archive/.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# --- Config (override via environment) ---------------------------------------
# Root that contains Claude Code's per-project session folders.
PROJECTS_ROOT = Path(os.environ.get(
    "CLAUDE_PROJECTS_ROOT",
    str(Path.home() / ".claude" / "projects"),
))
# Destination folder inside your Obsidian vault.
VAULT_DIR = Path(os.environ.get(
    "OBSIDIAN_CHAT_SYNC_DIR",
    str(Path.home() / "ObsidianVault" / "Chat Sync"),
))
ARCHIVE_DIR = VAULT_DIR / "_archive"
INDEX_FILE = VAULT_DIR / "_INDEX.md"
INACTIVE_DAYS = int(os.environ.get("CHAT_SYNC_INACTIVE_DAYS", "7"))

# Project auto-detection. Edit this map for your own projects: each key is a
# label, each value a list of lowercase substrings matched against the session's
# topic + an early body sample. The best-scoring label wins ("general" fallback).
PROJECT_KEYWORDS = {
    "web-app":     ["web app", "frontend", "react", "next.js", "tailwind"],
    "backend":     ["api", "fastapi", "flask", "express", "postgres", "endpoint"],
    "infra":       ["vps", "caddy", "systemd", "docker", "cloudflare", "deploy"],
    "agents":      ["agent", "mcp", "tool use", "claude api", "anthropic sdk"],
    "data":        ["dataset", "etl", "embedding", "rag", "vector"],
    "meta-claude": ["claude code", ".claude/", "memory file", "skill"],
}

# Filename prefix shown as the node label in Obsidian's graph view.
PROJECT_DISPLAY = {
    "web-app": "WebApp", "backend": "Backend", "infra": "Infra",
    "agents": "Agents", "data": "Data", "meta-claude": "Meta", "general": "Chat",
}

# --- Credential scrubbers (order matters: specific before general) ------------
SCRUBBERS = [
    (re.compile(r"sk-ant-api\d{2}-[a-zA-Z0-9_-]{80,}"), "[REDACTED-anthropic-key]"),
    (re.compile(r"sk-proj-[a-zA-Z0-9_-]{40,}"), "[REDACTED-openai-key]"),
    (re.compile(r"sk-[a-zA-Z0-9]{40,}"), "[REDACTED-api-key]"),
    (re.compile(r"pk_(test|live)_[a-zA-Z0-9]{20,}"), "[REDACTED-stripe-publishable]"),
    (re.compile(r"gh[ps]_[a-zA-Z0-9]{36,}"), "[REDACTED-github-token]"),
    (re.compile(r"AKIA[A-Z0-9]{16}"), "[REDACTED-aws-key]"),
    (re.compile(r"eyJ[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{10,}"), "[REDACTED-jwt]"),
    (re.compile(r"(?i)(password|pwd|passwd)\s*[:=]\s*['\"]?([^\s'\"]{6,})"), r"\1: [REDACTED-password]"),
    (re.compile(r"(?i)(api[-_]?key|token|secret|bearer)\s*[:=]\s*['\"]?([a-zA-Z0-9_-]{20,})"), r"\1: [REDACTED]"),
]


def scrub(text):
    if not isinstance(text, str):
        return text
    for pattern, replacement in SCRUBBERS:
        text = pattern.sub(replacement, text)
    return text


def summarize_tool(name, data):
    """One-line summary of a tool invocation, so notes stay readable."""
    if not isinstance(data, dict):
        return ""
    return {
        "Bash":  lambda: f"`{data.get('command', '')[:120]}`",
        "Read":  lambda: f"read `{data.get('file_path', '')}`",
        "Write": lambda: f"write `{data.get('file_path', '')}`",
        "Edit":  lambda: f"edit `{data.get('file_path', '')}`",
        "Grep":  lambda: f"grep `{data.get('pattern', '')[:50]}`",
        "Glob":  lambda: f"glob `{data.get('pattern', '')}`",
    }.get(name, lambda: "")()


def extract_text(message):
    """Pull human-readable text from a message (str or list of content blocks)."""
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)[:1000]
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "tool_use":
            parts.append(f"\n> **[tool: {block.get('name', 'tool')}]** "
                         f"{summarize_tool(block.get('name', ''), block.get('input', {}))}")
        elif btype == "tool_result":
            rc = block.get("content", "")
            snippet = (" ".join(b.get("text", "")[:200] for b in rc if isinstance(b, dict))
                       if isinstance(rc, list) else str(rc))[:400].replace("\n", " ").strip()
            if snippet:
                parts.append(f"\n> *[result]* {snippet}...")
    return "\n".join(parts)


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except (ValueError, AttributeError):
        return None


def detect_project(topic, body_sample):
    sample = (topic + " " + body_sample).lower()
    scores = {p: sum(sample.count(k) for k in kws) for p, kws in PROJECT_KEYWORDS.items()}
    scores = {p: s for p, s in scores.items() if s > 0}
    return max(scores, key=scores.get) if scores else "general"


def slugify(text, max_len=40):
    text = re.sub(r"https?://\S+", " ", text or "", flags=re.IGNORECASE)
    text = re.sub(r"[a-zA-Z]:[\\/][\w\s\-.\\/]+", " ", text)   # strip OS paths
    text = re.sub(r"`[^`]*`", " ", text)                        # strip inline code
    text = re.sub(r"[^\w\s\-]", " ", text)
    text = re.sub(r"\s+", "-", text.strip().lower())
    return re.sub(r"-+", "-", text)[:max_len].strip("-")


def process_session(path):
    try:
        entries = [json.loads(l) for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except Exception:
        return None
    if not entries:
        return None

    first_ts = last_ts = None
    topic, turns, body, sample = "", 0, [], []
    for d in entries:
        ts = parse_ts(d.get("timestamp"))
        if ts:
            first_ts = first_ts or ts
            last_ts = ts
        if d.get("type") not in ("user", "assistant"):
            continue
        msg = d.get("message", {})
        if not isinstance(msg, dict):
            continue
        text = scrub(extract_text(msg).strip())
        if not text:
            continue
        if d["type"] == "user" and not topic and not text.startswith(("<", "Caveat:")):
            topic = text[:100].replace("\n", " ")
        if sum(len(s) for s in sample) < 5000:
            sample.append(text[:500])
        stamp = ts.strftime("%Y-%m-%d %H:%M") if ts else "?"
        who = "You" if d["type"] == "user" else "Claude"
        turns += d["type"] == "user"
        body.append(f"\n## [{stamp}] {who}\n\n{text}\n")

    project = detect_project(topic, " ".join(sample))
    return {
        "id": path.stem, "short_id": path.stem[:8], "first_ts": first_ts, "last_ts": last_ts,
        "turns": turns, "topic": topic, "project": project, "body": body,
    }


def filename_for(info):
    date = info["first_ts"].strftime("%Y-%m-%d") if info["first_ts"] else "undated"
    disp = PROJECT_DISPLAY.get(info["project"], "Chat")
    slug = slugify(info["topic"])
    return f"{disp} {date} {slug or 'session-' + info['short_id']}.md"


def render(info):
    first = info["first_ts"].strftime("%Y-%m-%d %H:%M") if info["first_ts"] else "?"
    last = info["last_ts"].strftime("%Y-%m-%d %H:%M") if info["last_ts"] else "?"
    title = info["topic"][:80] or f"Session {info['short_id']}"
    fm = (f"---\nsession_id: {info['id']}\ndate: {first[:10]}\nlast_activity: {last}\n"
          f"turns: {info['turns']}\nproject: {info['project']}\n"
          f"tags: [chat, project/{info['project']}]\ntitle: \"{title.replace(chr(34), '')}\"\n---\n\n"
          f"# {title}\n\n> Session `{info['short_id']}` · {first} · {info['turns']} turns · "
          f"Project: **{info['project']}**\n\n---\n")
    return fm + "\n".join(info["body"])


def main():
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    if not PROJECTS_ROOT.exists():
        print(f"projects root not found: {PROJECTS_ROOT}", file=sys.stderr)
        sys.exit(1)

    jsonl = sorted((p for d in PROJECTS_ROOT.glob("*") if d.is_dir() for p in d.glob("*.jsonl")),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    threshold = datetime.now(timezone.utc) - timedelta(days=INACTIVE_DAYS)

    sessions = []
    for path in jsonl:
        info = process_session(path)
        if not info:
            continue
        info["archived"] = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) < threshold
        sessions.append(info)

    # Unique filenames (append short id on collision).
    used = set()
    for info in sessions:
        name = filename_for(info)
        if name in used:
            name = name[:-3] + f"_{info['short_id']}.md"
        used.add(name)
        info["filename"] = name

    active_names = {i["filename"] for i in sessions if not i["archived"]}
    # _archive is permanent; only prune the active folder.
    for f in VAULT_DIR.glob("*.md"):
        if not f.name.startswith("_") and f.name not in active_names:
            f.unlink()

    written = 0
    for info in sessions:
        target = (ARCHIVE_DIR if info["archived"] else VAULT_DIR) / info["filename"]
        content = render(info)
        if target.exists() and target.read_text(encoding="utf-8") == content:
            continue  # unchanged — skip the write
        target.write_text(content, encoding="utf-8")
        written += 1

    # Build _INDEX grouped by project.
    active = sorted((s for s in sessions if not s["archived"]),
                    key=lambda s: s["last_ts"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    by_proj = {}
    for s in active:
        by_proj.setdefault(s["project"], []).append(s)

    lines = ["# Chat Sync Index", "",
             f"_Last sync: {datetime.now().strftime('%Y-%m-%d %H:%M')} · {len(active)} active_", "",
             "Credentials are auto-scrubbed before sync.", ""]
    for proj in sorted(by_proj, key=lambda p: (-len(by_proj[p]), p)):
        lines += [f"### {proj} ({len(by_proj[proj])})", "", "| Note | Date | Turns | Topic |", "|---|---|---|---|"]
        for s in by_proj[proj]:
            d = s["first_ts"].strftime("%Y-%m-%d") if s["first_ts"] else "-"
            topic = (s["topic"] or "(empty)")[:80].replace("|", "\\|")
            lines.append(f"| [[{s['filename'][:-3]}]] | {d} | {s['turns']} | {topic} |")
        lines.append("")
    INDEX_FILE.write_text("\n".join(lines), encoding="utf-8")
    print(f"Synced {written} sessions, {len(active)} active.")


if __name__ == "__main__":
    main()
