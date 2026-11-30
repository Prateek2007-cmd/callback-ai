#!/usr/bin/env python3
"""Fire due Luffy Call callbacks ("ring me in N minutes").

Run every minute from server-watchdog.sh (which the luffy-call-live
watchdog cron runs). Reads jobs from callbacks.json next to this file
(written by the live server's schedule_callback), and for each due job
does the exact slow-flow ring from cron-body.md:

  POST /api/message -> TTS voice note -> scp to the VM audio/ ->
  POST /api/reply -> POST /api/ring (FCM instant ring).

Jobs are durable JSON, so a due callback still rings even if the live
call ended long before the timer fired. One pending job at a time by
design (the server replaces on re-schedule), so no double-rings.

Usage: check_callbacks.py [--dry-run]
  --dry-run prints what it would do, changes nothing, rings nothing.
Logs to callbacks.log. Never prints the API token.
"""
import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
CALLBACKS_FILE = BASE / "callbacks.json"
LOG_FILE = BASE / "callbacks.log"
LOCK_FILE = BASE / "callbacks.lock"
SECRET = Path.home() / "workspace" / "luffy-call" / "secret"
AUDIO_DIR = Path.home() / "workspace" / "luffy-call" / "audio"
API = "https://prateek-antseed.duckdns.org/luffy-call"
VM_AUDIO = "azureuser@20.189.117.25:/home/azureuser/luffy-call/audio/"
SCP_BASE = ["scp", "-i", "/home/hatch/.ssh/id_ed25519",
            "-o", "UserKnownHostsFile=/home/hatch/.ssh/known_hosts",
            "-o", "ProxyCommand=python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p"]
MAX_ATTEMPTS = 3


def log(msg):
    # Single write path: append to callbacks.log. server-watchdog.sh
    # sends this script's stdout to /dev/null so lines are not doubled.
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_jobs():
    try:
        data = json.loads(CALLBACKS_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_jobs(jobs):
    tmp = CALLBACKS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(jobs, indent=2))
    tmp.replace(CALLBACKS_FILE)


def api(method, path, payload=None, dry_run=False):
    token = SECRET.read_text().strip()
    cmd = ["curl", "-s", "--max-time", "30", "-X", method, API + path,
           "-H", f"Authorization: Bearer {token}",
           "-H", "Content-Type: application/json"]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    if dry_run:
        log(f"[dry-run] would run: curl {method} {path} {payload or ''}")
        return {"dry_run": True}
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    if r.returncode != 0:
        raise RuntimeError(f"curl {method} {path} failed rc={r.returncode}: {r.stderr[:200]}")
    try:
        return json.loads(r.stdout) if r.stdout.strip() else {}
    except json.JSONDecodeError:
        raise RuntimeError(f"curl {method} {path} bad JSON: {r.stdout[:200]}")


def minutes_display(seconds):
    if seconds < 60:
        return f"{seconds} seconds"
    m = seconds // 60
    if seconds % 60 == 0:
        return f"{m} minute{'s' if m != 1 else ''}"
    return f"{m} minutes and {seconds % 60} seconds"


def fire(job, dry_run=False):
    job_id = job["id"]
    seconds = job["seconds"]
    when = minutes_display(seconds)
    if job.get("test"):
        reply_text = ("Hi Prateek, this is a test ring. You asked me to "
                      f"call you back in {when}. The timer works.")
        msg_text = f"[callback test] Ring me in {when}."
    else:
        reply_text = ("Hi Prateek, this is your call back. You asked me "
                      f"to ring you in {when}. I'm here — what do you need?")
        msg_text = f"[callback] You asked me to ring you in {when} — time's up."
    # Custom text override (e.g. fixed-clock reminders): when a job
    # carries its own reply_text / msg_text, use those verbatim.
    if job.get("reply_text"):
        reply_text = str(job["reply_text"])
    if job.get("msg_text"):
        msg_text = str(job["msg_text"])
    log(f"firing {job_id} (asked: {job.get('raw_text', '')!r})")
    # 1. create the message
    msg = api("POST", "/api/message", {"text": msg_text}, dry_run)
    if dry_run:
        log("[dry-run] stop here — no message, no TTS, no ring")
        return True
    message_id = msg.get("id")
    if not message_id:
        raise RuntimeError(f"/api/message returned no id: {msg}")
    # 2. voice note
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    audio_name = f"callback-{message_id}.mp3"
    local_mp3 = AUDIO_DIR / audio_name
    tts = subprocess.run(
        ["/opt/hatch/bin/tts", "speak", "--output", str(local_mp3),
         "--text-stdin"],
        input=reply_text.encode(), capture_output=True, timeout=120)
    if tts.returncode != 0 or not local_mp3.exists():
        raise RuntimeError(f"TTS failed rc={tts.returncode}: {tts.stderr[:200]}")
    # 3. upload to the VM
    scp = subprocess.run(SCP_BASE + [str(local_mp3), VM_AUDIO],
                         capture_output=True, text=True, timeout=120)
    if scp.returncode != 0:
        raise RuntimeError(f"scp failed rc={scp.returncode}: {scp.stderr[:200]}")
    # 4. post the reply
    rep = api("POST", "/api/reply",
              {"messageId": message_id, "replyText": reply_text,
               "audioFile": audio_name}, dry_run)
    if rep.get("error") or not rep.get("ok", True):
        raise RuntimeError(f"/api/reply failed: {rep}")
    # 5. ring
    ring = api("POST", "/api/ring", {"messageId": message_id}, dry_run)
    log(f"ring result for {job_id}: {ring}")
    return True


def main():
    dry_run = "--dry-run" in sys.argv
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another check_callbacks is running, exiting")
            return 0
        jobs = load_jobs()
        now = time.time()
        changed = False
        for job in jobs:
            if job.get("status") != "pending":
                continue
            if job.get("due_epoch", 0) > now:
                continue
            job["status"] = "firing"
            if not dry_run:
                job["attempts"] = job.get("attempts", 0) + 1
            save_jobs(jobs)
            changed = True
            try:
                fire(job, dry_run)
                if dry_run:
                    job["status"] = "pending"  # dry run changes nothing
                else:
                    job["status"] = "done"
                    job["fired_at"] = now
                log(f"{job['id']}: done")
            except Exception as e:
                log(f"{job['id']}: FAILED ({e})")
                if dry_run:
                    job["status"] = "pending"
                elif job.get("attempts", 0) >= MAX_ATTEMPTS:
                    job["status"] = "dead"
                    job["last_error"] = str(e)[:300]
                else:
                    job["status"] = "pending"  # retry next minute
                    job["last_error"] = str(e)[:300]
            save_jobs(jobs)
        if not changed:
            log("no due callbacks")
        return 0


if __name__ == "__main__":
    sys.exit(main())
