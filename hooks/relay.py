#!/usr/bin/env python3
"""Narrator hook relay: forwards Claude Code hook events to the local server.

Contract: never block or fail the Claude session. Always exit 0, total budget
~2.5s worst case (server cold start), ~50ms warm.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

PORT = int(os.environ.get("NARRATOR_PORT", "4649"))
BASE = f"http://127.0.0.1:{PORT}"
STATE_DIR = os.path.expanduser("~/.narrator")
TOKEN_FILE = os.path.join(STATE_DIR, "token")
SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "server", "narrator_server.py")
LOG = os.path.join(STATE_DIR, "server.log")


def read_token():
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return None


def alive():
    try:
        with urllib.request.urlopen(BASE + "/health", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_server():
    if alive():
        return True
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG, "ab") as log:
            subprocess.Popen(
                [sys.executable, SERVER, "--port", str(PORT)],
                stdout=log, stderr=log,
                start_new_session=True,
            )
    except Exception:
        return False
    for _ in range(8):
        time.sleep(0.25)
        if alive():
            return True
    return False


def post_event(event):
    token = read_token()
    if not token:
        return
    req = urllib.request.Request(
        BASE + "/hook",
        data=json.dumps(event).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=0.8).read()
    except Exception:
        pass


def main():
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except Exception:
        event = {}

    up = ensure_server()
    if up:
        post_event(event)

    # On session start, tell the user where the page is via systemMessage.
    if event.get("hook_event_name") == "SessionStart":
        token = read_token()
        if up and token:
            sid = event.get("session_id", "")
            url = f"{BASE}/s/{sid}?t={token}" if sid else f"{BASE}/?t={token}"
            print(json.dumps({"systemMessage": f"Narrator accessible page: {url}"}))
        else:
            print(json.dumps({"systemMessage":
                              "Narrator: server failed to start; see ~/.narrator/server.log"}))
    sys.exit(0)


if __name__ == "__main__":
    main()
