#!/usr/bin/env python3
"""Narrator server: accessible navigation/review page for Claude Code sessions.

Python stdlib only. Reads hook events (POST /hook) for timing and the session
transcript JSONL for content. Renders one heading per turn; keeps exactly two
ARIA live regions (an announcer and a role=status word); plays distinct
earcons as the OS-level awareness channel.

Announcement discipline: the announcer changes only on state transitions
(turn complete, needs input, error, stalled, reconnected, session end).
Transcript content updates the page silently; history has no live semantics.
"""
import argparse
import hmac
import html
import json
import math
import os
import re
import secrets
import struct
import subprocess
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

STATE_DIR = os.path.expanduser("~/.narrator")
TOKEN_FILE = os.path.join(STATE_DIR, "token")
CONFIG_FILE = os.path.join(STATE_DIR, "config.json")
SOUND_DIR = os.path.join(STATE_DIR, "sounds")
MAX_BODY = 512 * 1024
STALL_SECONDS = 45
DIFF_LINE_CAP = 400
OUTPUT_CAP = 8 * 1024

LOCK = threading.RLock()
SESSIONS = {}
TOKEN = None
CONFIG = {"sounds": True}
NATIVE_BELL = False


# ---------------------------------------------------------------- utilities

def esc(s):
    return html.escape(str(s), quote=True)


def now():
    return time.time()


def clock(ts=None):
    return time.strftime("%H:%M", time.localtime(ts or now()))


def first_line(s, cap=140):
    s = str(s or "").strip().splitlines()
    s = s[0] if s else ""
    return s[:cap] + ("…" if len(s) > cap else "")


def pretty_tool_name(name):
    m = re.match(r"mcp__[^_]+(?:_[^_]+)*?__(.+)$", str(name))
    base = m.group(1) if m else str(name)
    base = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", base).replace("_", " ")
    return base.strip().capitalize() or str(name)


def load_config():
    global CONFIG, NATIVE_BELL
    try:
        with open(CONFIG_FILE) as f:
            CONFIG.update(json.load(f))
    except Exception:
        pass
    # Native screen-reader mode already rings a bell on completion; if it is
    # active, suppress only the duplicate "done" cue, keep needs/error cues.
    if os.environ.get("CLAUDE_AX_SCREEN_READER") == "1":
        NATIVE_BELL = True
    else:
        try:
            with open(os.path.expanduser("~/.claude/settings.json")) as f:
                if json.load(f).get("axScreenReader") is True:
                    NATIVE_BELL = True
        except Exception:
            pass


# ---------------------------------------------------------------- earcons

def synth_tone(path, notes):
    """notes: list of (freq_hz, ms). Writes a small mono 22.05kHz wav."""
    rate = 22050
    frames = b""
    for freq, ms in notes:
        n = int(rate * ms / 1000)
        for i in range(n):
            fade = min(1.0, i / 200, (n - i) / 400)
            v = int(12000 * fade * math.sin(2 * math.pi * freq * i / rate))
            frames += struct.pack("<h", v)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


def ensure_sounds():
    os.makedirs(SOUND_DIR, exist_ok=True)
    spec = {
        "done.wav": [(880, 110), (1174, 160)],
        "needs.wav": [(587, 130), (0, 40), (587, 130), (0, 40), (880, 180)],
        "error.wav": [(220, 280), (0, 60), (196, 280)],
    }
    for fname, notes in spec.items():
        p = os.path.join(SOUND_DIR, fname)
        if not os.path.exists(p):
            try:
                synth_tone(p, notes)
            except Exception:
                pass


SOUND_QUEUE = []
SOUND_CV = threading.Condition()


def play(kind):
    if not CONFIG.get("sounds", True):
        return
    if kind == "done" and NATIVE_BELL:
        return
    with SOUND_CV:
        if len(SOUND_QUEUE) < 3:
            SOUND_QUEUE.append(kind)
            SOUND_CV.notify()


def sound_worker():
    while True:
        with SOUND_CV:
            while not SOUND_QUEUE:
                SOUND_CV.wait()
            kind = SOUND_QUEUE.pop(0)
        path = os.path.join(SOUND_DIR, kind + ".wav")
        if os.path.exists(path):
            try:
                # Serialized playback; a dying player must not kill the queue.
                subprocess.run(["afplay", path], timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass


# ---------------------------------------------------------------- session state

class Session:
    def __init__(self, sid, transcript_path=None, cwd=None):
        self.sid = sid
        self.transcript_path = transcript_path
        self.cwd = cwd or ""
        self.created = now()
        self.last_event = now()
        self.status = "Ready"
        self.announce_seq = 0
        self.announce_text = ""
        self.version = 0
        self.turns = []            # [{id, rev, html}]
        self.turn_no = 0
        self.pending_tools = {}    # tool_use_id -> {name, input}
        self.current_articles = {} # ("you"|"claude", turn_no) -> parts list
        self.offset = 0
        self.buf = b""
        self.tailer_started = False
        self.stalled_announced = False

    # -- announcements (the ONLY path that writes the live region client-side)
    def announce(self, text, sound=None):
        self.announce_seq += 1
        self.announce_text = text
        if sound:
            play(sound)

    def set_status(self, word):
        if self.status != word:
            self.status = word
            self.version += 1

    # -- turn/content assembly (silent; never announces)
    def bump(self):
        self.version += 1

    def article(self, role):
        key = (role, self.turn_no)
        if key not in self.current_articles:
            self.current_articles[key] = {"parts": [], "rev": 0}
            self.turns.append({"id": f"t{self.turn_no}-{role}", "key": key})
            if len(self.turns) > 400:  # bound memory on very long sessions
                dropped = self.turns.pop(0)
                self.current_articles.pop(dropped["key"], None)
        return self.current_articles[key]

    def add_user_text(self, text, from_hook=False):
        if from_hook:
            # UserPromptSubmit is the authoritative turn boundary.
            self.turn_no += 1
            a = self.article("you")
            a["parts"].append(
                f'<div class="msg">{esc(text or "(prompt submitted)")}</div>')
            a["rev"] += 1
            self.bump()
            return
        t = str(text).strip()
        # Transcripts carry system-injected user lines (reminders, task
        # notifications); those are not turns a person typed.
        if t.startswith("<") or t.startswith("[SYSTEM") or "<system-reminder>" in t:
            return
        key = ("you", self.turn_no)
        if key in self.current_articles and self.current_articles[key]["parts"]:
            marked = esc(t)
            if any(marked in p for p in self.current_articles[key]["parts"]):
                return  # duplicate of the hook-recorded prompt
        self.turn_no += 1
        a = self.article("you")
        a["parts"].append(f'<div class="msg">{esc(text)}</div>')
        a["rev"] += 1
        self.bump()

    def add_claude_text(self, text):
        if self.turn_no == 0:
            self.turn_no = 1
        a = self.article("claude")
        a["parts"].append(f'<div class="msg">{esc(text)}</div>')
        a["rev"] += 1
        self.bump()

    def add_tool(self, sentence, details_html=None):
        if self.turn_no == 0:
            self.turn_no = 1
        a = self.article("claude")
        block = f'<li>{sentence}'
        if details_html:
            block += details_html
        block += "</li>"
        a["parts"].append(f'<ul class="tools">{block}</ul>')
        a["rev"] += 1
        self.bump()

    def render_turns(self):
        out = []
        for t in self.turns[-200:]:
            role, n = t["key"]
            a = self.current_articles[t["key"]]
            who = "You" if role == "you" else "Claude"
            out.append({
                "id": t["id"],
                "rev": a["rev"],
                "html": (
                    f'<article aria-labelledby="h-{t["id"]}">'
                    f'<h2 id="h-{t["id"]}">Turn {n}: {who}</h2>'
                    + "".join(a["parts"]) + "</article>"),
            })
        return out


def get_session(sid, event=None):
    with LOCK:
        s = SESSIONS.get(sid)
        if not s:
            s = SESSIONS[sid] = Session(sid)
        if event:
            tp = event.get("transcript_path")
            if tp and not s.transcript_path:
                s.transcript_path = tp
            if event.get("cwd"):
                s.cwd = event["cwd"]
        return s


# ---------------------------------------------------------------- tool summaries

def summarize_tool(name, tin, result):
    tin = tin if isinstance(tin, dict) else {}
    result = result if isinstance(result, dict) else {}
    fp = result.get("filePath") or tin.get("file_path") or ""
    base = esc(os.path.basename(str(fp))) if fp else ""

    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit") or "structuredPatch" in result:
        patch = result.get("structuredPatch") or []
        plus = minus = 0
        difflines = []
        for hunk in patch if isinstance(patch, list) else []:
            lines = hunk.get("lines", []) if isinstance(hunk, dict) else []
            difflines.append(f'@@ line {hunk.get("newStart", "?")} @@')
            for ln in lines:
                ln = str(ln)
                if ln.startswith("+"):
                    plus += 1
                elif ln.startswith("-"):
                    minus += 1
                difflines.append(ln)
        truncated = len(difflines) > DIFF_LINE_CAP
        difflines = difflines[:DIFF_LINE_CAP]
        if result.get("type") == "create" and not patch:
            content = str(result.get("content") or "")
            nlines = content.count("\n") + 1 if content else 0
            sentence = f"Wrote {base}: new file, {nlines} lines."
            body = esc(content[:OUTPUT_CAP])
            details = (f'<details><summary>File content</summary>'
                       f'<pre>{body}</pre></details>') if content else None
            return sentence, details
        sentence = f"Edited {base}: +{plus} −{minus} lines."
        details = None
        if difflines:
            note = "<p>(diff truncated)</p>" if truncated else ""
            details = (f'<details><summary>Diff for {base} (+{plus} −{minus})</summary>'
                       f'<pre>{esc(chr(10).join(difflines))}</pre>{note}</details>')
        return sentence, details

    if name == "Bash":
        cmd = first_line(tin.get("command", ""), 100)
        out = result.get("stdout")
        if out is None:
            out = result.get("content") or result.get("codeText") or ""
        err = result.get("stderr") or ""
        text = (str(out) + ("\n" + str(err) if err else "")).strip()
        truncated = len(text) > OUTPUT_CAP
        details = None
        if text:
            note = "<p>(output truncated)</p>" if truncated else ""
            details = (f'<details><summary>Command output</summary>'
                       f'<pre>{esc(text[:OUTPUT_CAP])}</pre>{note}</details>')
        return f"Ran command: {esc(cmd)}", details

    if name == "Read":
        return f"Read {base or 'a file'}.", None
    if name in ("Grep", "Glob"):
        pat = esc(first_line(tin.get("pattern", ""), 60))
        return f"Searched for {pat}.", None
    if name == "TodoWrite" or name == "TaskCreate" or name == "TaskUpdate":
        return "Updated the task list.", None
    if name == "Task" or name == "Agent":
        return "Ran a subagent task.", None
    if name in ("WebFetch", "WebSearch"):
        tgt = esc(first_line(tin.get("url", "") or tin.get("query", ""), 80))
        return f"Fetched from the web: {tgt}", None
    return f"Ran {esc(pretty_tool_name(name))}.", None


# ---------------------------------------------------------------- transcript tailer

def tail_loop(s):
    while True:
        time.sleep(1.0)
        try:
            path = s.transcript_path
            if not path or not os.path.exists(path):
                continue
            size = os.path.getsize(path)
            if size < s.offset:      # rotated/truncated
                s.offset = 0
                s.buf = b""
            if size == s.offset:
                continue
            with open(path, "rb") as f:
                f.seek(s.offset)
                chunk = f.read(min(size - s.offset, 4 * 1024 * 1024))
                s.offset = f.tell()
            data = s.buf + chunk
            lines = data.split(b"\n")
            s.buf = lines.pop()
            with LOCK:
                for raw in lines:
                    if raw.strip():
                        try:
                            ingest_transcript_line(s, json.loads(raw))
                        except Exception:
                            pass
        except Exception:
            pass


def ingest_transcript_line(s, d):
    t = d.get("type")
    if t == "assistant":
        msg = d.get("message") or {}
        for block in msg.get("content") or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "text" and block.get("text", "").strip():
                s.add_claude_text(block["text"])
            elif bt == "tool_use":
                if len(s.pending_tools) > 200:  # results that never arrived
                    s.pending_tools.pop(next(iter(s.pending_tools)))
                s.pending_tools[block.get("id")] = {
                    "name": block.get("name", "tool"),
                    "input": block.get("input") or {},
                }
    elif t == "user":
        if d.get("isMeta"):
            return
        msg = d.get("message") or {}
        content = msg.get("content")
        tur = d.get("toolUseResult")
        if isinstance(content, list):
            handled_result = False
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    handled_result = True
                    pend = s.pending_tools.pop(block.get("tool_use_id"), None)
                    name = pend["name"] if pend else "tool"
                    tin = pend["input"] if pend else {}
                    res = tur if isinstance(tur, dict) else {}
                    sentence, details = summarize_tool(name, tin, res)
                    if block.get("is_error"):
                        sentence = f"Tool failed: {sentence}"
                    s.add_tool(sentence, details)
                elif isinstance(block, dict) and block.get("type") == "text" \
                        and block.get("text", "").strip():
                    s.add_user_text(block["text"])
            if handled_result:
                return
        elif isinstance(content, str) and content.strip():
            s.add_user_text(content)


# ---------------------------------------------------------------- hook events

NEEDS_INPUT_TYPES = {"permission_prompt", "idle_prompt", "elicitation_dialog",
                     "agent_needs_input"}
SILENT_TYPES = {"auth_success"}
RESUME_TYPES = {"elicitation_complete", "elicitation_response"}


def handle_event(event):
    name = event.get("hook_event_name", "")
    sid = event.get("session_id", "unknown")
    s = get_session(sid, event)
    s.last_event = now()

    if s.status == "Stalled" and name in ("UserPromptSubmit", "PostToolUse", "Stop"):
        s.stalled_announced = False
        s.set_status("Working")
        s.announce("Narrator: activity resumed.")
    if name == "SessionStart":
        s.set_status("Ready")
    elif name == "UserPromptSubmit":
        s.set_status("Working")
        s.add_user_text(event.get("prompt", ""), from_hook=True)
        if s.transcript_path and not s.tailer_started:
            s.tailer_started = True
            threading.Thread(target=tail_loop, args=(s,), daemon=True).start()
    elif name == "PostToolUse":
        pass  # activity bump only; content arrives via transcript
    elif name == "Stop":
        s.set_status("Done")
        last = first_line(event.get("last_assistant_message", ""))
        s.announce(f"Claude finished. {last}" if last else "Claude finished.",
                   sound="done")
    elif name == "SubagentStop":
        pass
    elif name == "Notification":
        ntype = event.get("notification_type") or event.get("type") or ""
        message = first_line(event.get("message", "") or event.get("title", ""), 160)
        if not ntype and "permission" in message.lower():
            ntype = "permission_prompt"
        if ntype in NEEDS_INPUT_TYPES:
            s.set_status("Needs input")
            label = {
                "permission_prompt": "Permission needed",
                "idle_prompt": "Claude is waiting for you",
                "elicitation_dialog": "Claude is asking a question",
                "agent_needs_input": "An agent needs your input",
            }[ntype]
            s.announce(f"{label}. {message}" if message else f"{label}.",
                       sound="needs")
        elif ntype in RESUME_TYPES:
            s.set_status("Working")
        elif ntype == "agent_completed":
            s.announce(f"Background agent finished. {message}".strip(), sound="done")
        elif ntype in SILENT_TYPES:
            pass
        elif message:
            s.announce(f"Notice: {message}")
    elif name == "SessionEnd":
        s.set_status("Ended")
        reason = event.get("reason", "")
        s.announce(f"Session ended. {reason}".strip())
    elif name in ("PostToolUseFailure", "StopFailure"):
        s.set_status("Error")
        s.announce("Claude hit an error. Check the terminal.", sound="error")
    s.bump()


def watchdog_loop():
    while True:
        time.sleep(5)
        with LOCK:
            for s in SESSIONS.values():
                if s.status == "Working" and not s.stalled_announced \
                        and now() - s.last_event > STALL_SECONDS:
                    grown = False
                    try:
                        grown = (s.transcript_path and
                                 os.path.getsize(s.transcript_path) > s.offset)
                    except Exception:
                        pass
                    if not grown:
                        s.set_status("Stalled")
                        s.stalled_announced = True
                        s.announce(
                            f"Narrator: no activity for {STALL_SECONDS} seconds. "
                            "Claude may be stalled; check the terminal.",
                            sound="error")


# ---------------------------------------------------------------- page + assets

PAGE_CSS = """
:root { --ink:#1a1915; --bg:#faf9f5; --line:#ddd8ca; --accent:#8a3a1e; }
@media (prefers-color-scheme: dark) {
  :root { --ink:#ece9df; --bg:#16150f; --line:#3a382e; --accent:#eda27c; } }
* { box-sizing:border-box; }
body { font:16px/1.6 -apple-system,sans-serif; color:var(--ink);
       background:var(--bg); max-width:900px; margin:0 auto; padding:16px; }
a { color:var(--accent); }
.skip { position:absolute; left:-9999px; }
.skip:focus { position:static; }
.sr-only { position:absolute; width:1px; height:1px; overflow:hidden;
           clip:rect(0 0 0 0); white-space:nowrap; }
.statusbar { border:1px solid var(--line); border-radius:8px; padding:10px 14px;
             display:flex; gap:14px; align-items:baseline; }
#status { font-weight:700; font-size:1.05rem; }
.meta { color:var(--ink); opacity:.65; font-size:.85rem; }
article { border-bottom:1px solid var(--line); padding:14px 0; }
h2 { font-size:1.02rem; margin:0 0 8px; }
.msg { white-space:pre-wrap; margin:6px 0; }
ul.tools { margin:6px 0; padding-left:22px; }
details { margin:6px 0; }
summary { cursor:pointer; }
pre { overflow-x:auto; border:1px solid var(--line); border-radius:6px;
      padding:10px; font-size:.84rem; white-space:pre; }
:focus-visible { outline:3px solid var(--accent); outline-offset:2px; }
"""

APP_JS = """
'use strict';
const qs = new URLSearchParams(location.search);
const TOKEN = qs.get('t') || '';
const SID = document.body.dataset.sid;
let lastSeq = -1, lastVersion = -1, lastOk = Date.now(), disconnected = false;
let lastStatus = '';

function announce(text) {
  document.getElementById('announcer').textContent = text;
}
function setStatusWord(word) {
  if (word !== lastStatus) {
    lastStatus = word;
    document.getElementById('status').textContent = word;
  }
}
async function poll() {
  try {
    const r = await fetch(`/api/state?sid=${encodeURIComponent(SID)}&t=${encodeURIComponent(TOKEN)}`);
    if (!r.ok) throw new Error('bad status');
    const d = await r.json();
    lastOk = Date.now();
    if (disconnected) {
      disconnected = false;
      announce('Narrator reconnected.');
    }
    setStatusWord(d.status);
    if (d.version !== lastVersion) {
      lastVersion = d.version;
      const hist = document.getElementById('history');
      for (const t of d.turns) {
        const el = document.getElementById(t.id);
        if (!el) {
          const wrap = document.createElement('div');
          wrap.innerHTML = t.html;
          const node = wrap.firstElementChild;
          node.id = t.id;
          node.dataset.rev = t.rev;
          hist.appendChild(node);
        } else if (Number(el.dataset.rev) !== t.rev) {
          const wrap = document.createElement('div');
          wrap.innerHTML = t.html;
          const node = wrap.firstElementChild;
          node.id = t.id;
          node.dataset.rev = t.rev;
          el.replaceWith(node);
        }
      }
    }
    if (lastSeq === -1) { lastSeq = d.announce_seq; }
    else if (d.announce_seq !== lastSeq) {
      lastSeq = d.announce_seq;
      if (d.announce_text) announce(d.announce_text);
    }
  } catch (e) { /* handled by staleness timer */ }
}
setInterval(poll, 1500);
poll();
setInterval(() => {
  const secs = Math.round((Date.now() - lastOk) / 1000);
  document.getElementById('meta').textContent =
    secs <= 2 ? 'updated just now' : `updated ${secs}s ago`;
  if (secs > 30 && !disconnected) {
    disconnected = true;
    setStatusWord('Disconnected');
    announce('Narrator lost contact with Claude Code. The page may be stale.');
  }
}, 2000);
"""


def render_page(s, token):
    title = esc(os.path.basename(s.cwd) or s.sid[:8])
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Narrator: {title}</title>
<style>{PAGE_CSS}</style>
</head>
<body data-sid="{esc(s.sid)}">
<a class="skip" href="#history">Skip to conversation</a>
<h1>Narrator</h1>
<p class="meta">Session {esc(s.sid[:8])} in {title}, started {clock(s.created)}.
<a href="/?t={esc(token)}">All sessions</a></p>
<div class="statusbar">
  <span role="status" id="status">{esc(s.status)}</span>
  <span id="meta" class="meta">updated just now</span>
</div>
<div id="announcer" class="sr-only" aria-live="polite"></div>
<main>
  <section id="history" aria-label="Conversation"></section>
</main>
<noscript><p>Narrator needs JavaScript for live updates. Reload for a snapshot.</p></noscript>
<script src="/app.js?t={esc(token)}"></script>
</body>
</html>"""


def render_index(token):
    with LOCK:
        rows = sorted(SESSIONS.values(), key=lambda s: -s.last_event)
        items = "".join(
            f'<li><a href="/s/{esc(s.sid)}?t={esc(token)}">'
            f'{esc(os.path.basename(s.cwd) or s.sid[:8])}</a> '
            f'— {esc(s.status)}, last activity {clock(s.last_event)}</li>'
            for s in rows) or "<li>No sessions yet.</li>"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Narrator sessions</title>
<style>{PAGE_CSS}</style></head>
<body><h1>Narrator sessions</h1><ul>{items}</ul></body></html>"""


# ---------------------------------------------------------------- http server

class Handler(BaseHTTPRequestHandler):
    server_version = "Narrator/0.1"

    def log_message(self, *a):
        pass

    def _headers(self, code=200, ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'self'; connect-src 'self'; base-uri 'none'; "
                         "form-action 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _authed_query(self, q):
        t = (q.get("t") or [""])[0]
        return TOKEN and hmac.compare_digest(t, TOKEN)

    def _deny(self):
        self._headers(403, "text/plain; charset=utf-8")
        self.wfile.write(b"Narrator: missing or bad token. "
                         b"Use the URL printed in your Claude Code session.")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/health":
            self._headers(200, "text/plain; charset=utf-8")
            self.wfile.write(b"ok")
            return
        if not self._authed_query(q):
            self._deny()
            return
        if u.path == "/":
            self._headers()
            self.wfile.write(render_index(TOKEN).encode())
        elif u.path == "/app.js":
            self._headers(200, "text/javascript; charset=utf-8")
            self.wfile.write(APP_JS.encode())
        elif u.path.startswith("/s/"):
            sid = u.path[3:]
            with LOCK:
                s = SESSIONS.get(sid)
            if not s:
                self._headers(404)
                self.wfile.write(
                    f'<p>Unknown session. <a href="/?t={esc(TOKEN)}">All sessions</a></p>'
                    .encode())
                return
            self._headers()
            self.wfile.write(render_page(s, TOKEN).encode())
        elif u.path == "/api/state":
            sid = (q.get("sid") or [""])[0]
            with LOCK:
                s = SESSIONS.get(sid)
                if not s:
                    self._headers(404, "application/json")
                    self.wfile.write(b'{"error":"unknown session"}')
                    return
                payload = {
                    "status": s.status,
                    "version": s.version,
                    "announce_seq": s.announce_seq,
                    "announce_text": s.announce_text,
                    "turns": s.render_turns(),
                }
            self._headers(200, "application/json")
            self.wfile.write(json.dumps(payload).encode())
        else:
            self._headers(404, "text/plain; charset=utf-8")
            self.wfile.write(b"not found")

    def do_POST(self):
        if self.path != "/hook":
            self._headers(404, "text/plain; charset=utf-8")
            self.wfile.write(b"not found")
            return
        auth = self.headers.get("Authorization", "")
        if not (TOKEN and auth.startswith("Bearer ")
                and hmac.compare_digest(auth[7:], TOKEN)):
            self._deny()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._headers(413, "text/plain; charset=utf-8")
            self.wfile.write(b"payload rejected")
            return
        try:
            event = json.loads(self.rfile.read(length))
            if not isinstance(event, dict):
                raise ValueError
        except Exception:
            self._headers(400, "text/plain; charset=utf-8")
            self.wfile.write(b"bad json")
            return
        with LOCK:
            handle_event(event)
        self._headers(200, "application/json")
        self.wfile.write(b'{"ok":true}')


def main():
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4649)
    args = ap.parse_args()

    os.makedirs(STATE_DIR, exist_ok=True)
    TOKEN = secrets.token_urlsafe(24)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(TOKEN)

    load_config()
    ensure_sounds()
    threading.Thread(target=sound_worker, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
