#!/usr/bin/env python3
"""Call-back watcher — dials Prateek once when a queued call-back is due.

How it fits the bridge (v1, 2026-11-30):
  * The Linphone call bot (or Muse in chat) queues a callback task in
    task_queue.jsonl with a due_at_utc, e.g. "call me in 2 minutes"
    or "ring me at 11:40", or a "build is done, ring him" task.
  * This watcher runs every 60 s (systemd timer, see
    callback-watcher.timer) and dials at most ONE due thing per run
    — a queued call-back first, else a due proactive caring call —
    over UDP (TLS dials fail 4/4 with ENOSYS — baresip has no sips:
    support). The greeting states the reason for the call.
  * After the dial it restarts the listen service and marks the task
    done/failed (or records the proactive call as called today).
    Stale call-backs (>30 min overdue) are never dialled.
  * PROACTIVE WINDOW (hard rule, Prateek 2026-11-30 01:29 IST):
    self-initiated caring calls ONLY between 08:00 and 24:00 IST.
    First at 8, last at 12 max, never at night like 3am. Callbacks
    he explicitly asked for ("ring me in 2 minutes") are NOT
    limited by this window — only proactive calls are. The window
    is enforced in bridge.due_proactive_calls, not just in the
    schedule file.

SAFETY — read this before enabling:
  * DISABLED BY DEFAULT. The watcher only runs when the file
    callback_watcher.enabled exists next to this script (or env
    CALLBACK_WATCHER_ENABLED=1). Without it, it exits quietly.
  * Only dials sip:<PRATEEK_SIP_USER>@sip.linphone.org from
    linphone.env — never any other number, never a PSTN number.
  * One attempt per due task, then the task is marked done/failed.
    It never loops, never re-dials a failed task on its own.
  * If a dial is already running, or a call is active, it skips.
  * --dry-run prints what it WOULD do and dials nothing.

Usage (on the Azure VM, in ~/luffy-linphone):
  ./callback_watcher.py --once --dry-run   # safe preview, no dial
  ./callback_watcher.py --once             # one real check (needs .enabled)
Enable: touch callback_watcher.enabled && sudo systemctl enable --now callback-watcher.timer
Disable: rm callback_watcher.enabled && sudo systemctl disable --now callback-watcher.timer
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import bridge
from bridge import (call_active, due_proactive_calls, due_tasks,
                    load_tasks, mark_proactive_called, mark_task)  # noqa: E402
from config import Config  # noqa: E402

ENABLE_FILE = BASE / "callback_watcher.enabled"


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def _service_active() -> bool:
    r = _run(["systemctl", "is-active", "luffy-linphone"])
    return r.stdout.strip() == "active"


def _dial_running() -> bool:
    r = _run(["pgrep", "-f", r"sip_bot\.py --dia[l]"])
    return r.returncode == 0 and bool(r.stdout.strip())


def _dial_once(cfg: Config, greeting: str) -> tuple[bool, str]:
    """Stop the listen service, dial once over UDP, restart service.
    Returns (success, outcome note with log path)."""
    log = BASE / f"callback-{datetime.now(timezone.utc):%Y%m%d-%H%M%S-%f}.log"
    env = dict(os.environ)
    env["SIP_TRANSPORT"] = "udp"
    env["LINPHONE_GREETING"] = greeting
    try:
        stopped = _run(["sudo", "systemctl", "stop", "luffy-linphone"], timeout=30)
        if stopped.returncode:
            return False, "could not stop listener; dial skipped"
        time.sleep(2)
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            try:
                result = subprocess.run(
                    [sys.executable, "-u", "sip_bot.py", "--dial", "--debug-sip"],
                    cwd=BASE, env=env, stdout=output, stderr=subprocess.STDOUT,
                    timeout=300)
            except subprocess.TimeoutExpired:
                output.write(b"\nWatcher: dial timed out after 300s\n")
                bridge.clear_call_active(BASE)
                return False, f"dial timed out after 300s, log {log}"
        if result.returncode:
            return False, f"dial exited {result.returncode}, log {log}"
        return True, f"dialled, log {log}"
    finally:
        try:
            started = _run(["sudo", "systemctl", "start", "luffy-linphone"], timeout=30)
            if started.returncode:
                print(f"Listener restart failed: {started.stderr.strip()}", file=sys.stderr)
        except subprocess.TimeoutExpired:
            print("Listener restart timed out", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true",
                    help="check once and exit (systemd timer mode)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would happen, dial nothing")
    args = ap.parse_args()

    enabled = ENABLE_FILE.is_file() or \
        os.environ.get("CALLBACK_WATCHER_ENABLED") == "1"
    if not enabled:
        print("callback watcher DISABLED (no callback_watcher.enabled "
              "file) — doing nothing. To enable: "
              "touch callback_watcher.enabled")
        return 0

    cfg = Config()
    if cfg.missing():
        print(f"callback watcher: missing config {cfg.missing()} — "
              "not dialling")
        return 2

    due = due_tasks(BASE)
    proactive = []
    if not due:
        proactive = due_proactive_calls(BASE)
    if not due and not proactive:
        print("callback watcher: nothing due (no call-backs, no "
              "proactive calls)")
        return 0
    if due:
        task = due[0]
        kind = "callback"
        due_at = task.get("due_at_utc", "?")
        reason = task.get("reason") or task.get("text", "")
        greeting = (f"Hey, it's Luffy — you asked me to ring "
                    f"you. {reason}. What's up?")
        print(f"callback watcher: due task {task.get('id')} "
              f"({task.get('type')}, due {due_at}): {reason}")
    else:
        entry = proactive[0]
        task = None
        kind = "proactive"
        greeting = entry.get("message") or (
            "Hey, it's Luffy — just checking in. What's up?")
        print(f"callback watcher: proactive call due "
              f"{entry.get('id')} ({entry.get('type')} at "
              f"{entry.get('time_ist')} IST)")
    if args.dry_run:
        print(f"[DRY-RUN] would dial {cfg.prateek_sip_uri()} over UDP "
              f"with greeting: {greeting!r}")
        return 0
    if _dial_running():
        print("callback watcher: a dial is already running — skipping")
        return 0
    # Live call in progress (2026-11-30 03:08 IST): the bot marks
    # the call live on connect and clears it on hang-up. Never stop
    # the listen service to dial while Prateek is talking — a
    # provisional item in the queue is not a reason to interrupt.
    active = call_active(BASE)
    if active:
        print(f"callback watcher: call active "
              f"({active.get('direction', '?')}, started "
              f"{active.get('started_at_utc', '?')}) — skipping, "
              f"will check again next minute")
        return 0
    connected, note = _dial_once(cfg, greeting)
    if kind == "proactive":
        mark_proactive_called(BASE, entry["id"])
    if task is not None:
        mark_task(BASE, task["id"], "done" if connected else "failed", note)
    print(f"callback watcher ({kind}): {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
