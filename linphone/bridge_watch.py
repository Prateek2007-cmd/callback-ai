#!/usr/bin/env python3
"""bridge_watch.py — how chat Muse sees what changed in the bridge.

THE HONEST LOOP (2026-11-30 02:23 IST, Prateek: "how will
DeepSeek send you something that I have said, you constantly see
whether memory changed and when changed then you see what changed
and act accordingly?"):

  Call -> DeepSeek writes a structured summary into
  shared_memory.md ("Last call" + "Call log") and queues tasks
  into task_queue.jsonl -> chat Muse reads the diff -> Muse acts
  (builds, updates memory) -> DeepSeek reads the updated memory
  on the next call and rings him back with the result.

There is NO live push channel from the call bot to chat Muse.
No webhook, no socket, no notification lands in chat by itself.
The loop closes in two concrete ways:

  1. When Prateek talks to chat Muse, Muse reads task_queue.jsonl
     + shared_memory.md FIRST (that is the standing rule for this
     chat) and acts on anything queued since the last check.
  2. The callback watcher on Azure (systemd timer, every ~60 s)
     dials him when a call-back task is due — that is the only
     part that moves by itself, and it only dials, it does not
     build anything.

This script is the diff tool for step 1: run it and it prints ONLY
what changed since the last run — new queued tasks, the new "Last
call" summary, and the new "Call log" lines — then records the
state so the next run shows only newer changes. State lives in
.bridge-watch-state.json next to this file (hashes + mtimes, no
secrets, no call content beyond what is already in those files).

Usage:
  ./venv/bin/python bridge_watch.py            # print changes, update state
  ./venv/bin/python bridge_watch.py --reset    # forget state, next run shows all
  ./venv/bin/python bridge_watch.py --base ~/luffy-linphone
Run it by hand, or from a cron / loop every few minutes. It never
dials, never edits the queue, never touches the service.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

BASE_DEFAULT = Path(__file__).resolve().parent
STATE_FILE = ".bridge-watch-state.json"
WATCHED = ("shared_memory.md", "task_queue.jsonl", "notes.md")


def _hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def _load_state(base: Path) -> dict:
    p = base / STATE_FILE
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(base: Path, state: dict) -> None:
    (base / STATE_FILE).write_text(json.dumps(state, indent=2) + "\n")


def _new_tasks(base: Path, old: str) -> list:
    """Queued tasks in task_queue.jsonl whose id was not in the old
    file content (compared by id, not by line number)."""
    p = base / "task_queue.jsonl"
    if not p.is_file():
        return []
    old_ids = set()
    for ln in (old or "").splitlines():
        try:
            old_ids.add(json.loads(ln).get("id"))
        except (json.JSONDecodeError, AttributeError):
            pass
    out = []
    for ln in p.read_text().splitlines():
        try:
            t = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if t.get("id") not in old_ids and t.get("status") in (
                "queued", "provisional"):
            out.append(t)
    return out


def _section(text: str, header: str) -> str:
    if header not in text:
        return ""
    sec = text.split(header, 1)[1]
    return sec.split("\n## ", 1)[0].strip()


def check(base: Path, state: dict) -> tuple[list, dict]:
    """Return (human-readable change lines, new state). Pure: reads
    files, never writes anything except the state the caller saves.
    First run (no state yet) is a silent baseline — everything
    already in the files is old news, not a change."""
    changes = []
    new_state = dict(state)
    mem_path = base / "shared_memory.md"
    mem = mem_path.read_text() if mem_path.is_file() else ""
    if not state:
        for name in ("shared_memory.md", "task_queue.jsonl", "notes.md"):
            p = base / name
            new_state[name] = {
                "hash": _hash(p),
                "text": p.read_text() if p.is_file() else ""}
        return [], new_state
    old_mem = state.get("shared_memory.md", {}).get("text", "")
    if mem and mem != old_mem:
        last = _section(mem, "## Last call")
        old_last = _section(old_mem, "## Last call")
        if last and last != old_last:
            changes.append("NEW LAST CALL:\n" + last)
        log = _section(mem, "## Call log")
        old_log = _section(old_mem, "## Call log")
        if log != old_log:
            new_lines = [ln for ln in log.splitlines()
                         if ln.startswith("- ") and ln not in old_log]
            for ln in new_lines[-5:]:
                changes.append("CALL LOG: " + ln)
        # Live now (provisional) — turns written DURING a call
        # (2026-11-30 03:08 IST). Shown as provisional, never as
        # final: the call is still live when these appear.
        live = _section(mem, "## Live now (provisional)")
        old_live = _section(old_mem, "## Live now (provisional)")
        if live and live != old_live:
            for ln in live.splitlines():
                if ln.startswith("- ") and ln not in old_live:
                    changes.append("LIVE NOW (provisional, in call): "
                                   + ln[2:])
        # Tasks from chat Muse — things Prateek told Luffy in CHAT
        # to do (2026-11-30 03:09 IST correction: chat-told tasks,
        # not call-told). Chat Muse writes this section; DeepSeek
        # reads it at call start.
        chat_tasks = _section(mem, "## Tasks from chat Muse")
        old_chat = _section(old_mem, "## Tasks from chat Muse")
        if chat_tasks and chat_tasks != old_chat:
            for ln in chat_tasks.splitlines():
                if ln.startswith("- ") and ln not in old_chat:
                    changes.append("NEW TASK FROM CHAT MUSE: " + ln[2:])
        if not last and not log and not live and not chat_tasks:
            changes.append("shared_memory.md changed (no Last call / "
                           "Call log section yet).")
    for name in ("task_queue.jsonl", "notes.md"):
        p = base / name
        content = p.read_text() if p.is_file() else ""
        new_state[name] = {"hash": _hash(p)}
        if name == "task_queue.jsonl":
            for t in _new_tasks(base, state.get(name, {}).get("text", "")):
                tag = ("PROVISIONAL (in call now, not final)"
                       if t.get("status") == "provisional"
                       else "NEW QUEUED TASK")
                changes.append(
                    f"{tag} [{t.get('type')}] "
                    f"{t.get('text', '')[:120]} "
                    f"(id {t.get('id')}, source "
                    f"{t.get('source', '?')})")
        elif content != state.get(name, {}).get("text", ""):
            new_lines = [ln for ln in content.splitlines()
                         if ln not in
                         state.get(name, {}).get("text", "")]
            for ln in new_lines[-5:]:
                changes.append(f"NEW NOTE: {ln}")
        new_state[name]["text"] = content
    new_state["shared_memory.md"] = {"hash": _hash(mem_path), "text": mem}
    return changes, new_state


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default=str(BASE_DEFAULT))
    ap.add_argument("--reset", action="store_true",
                    help="forget saved state; next run shows everything")
    args = ap.parse_args()
    base = Path(args.base)
    state_file = base / STATE_FILE
    if args.reset and state_file.is_file():
        state_file.unlink()
        print("bridge_watch: state reset — next run shows all changes")
        return 0
    state = _load_state(base)
    changes, new_state = check(base, state)
    _save_state(base, new_state)
    if not changes:
        print("bridge_watch: no changes since last check")
        return 0
    print(f"bridge_watch: {len(changes)} change(s) since last check")
    for c in changes:
        print("- " + c.replace("\n", "\n  "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
