"""Bridge v1 — shared memory + task queue + callback parsing.

The hybrid loop (2026-11-30, Prateek's dream, in plain words):

  1. Prateek talks to DeepSeek in a Linphone call (fast talker).
  2. After the call, the bot reads what he asked for, queues the
     things it cannot do live (builds, changes, call-backs, reminders)
     into task_queue.jsonl, and writes a short summary into
     shared_memory.md.
  3. Muse in chat reads task_queue.jsonl, does the work with his
     tools, updates shared_memory.md, and queues a call-back task.
  4. callback_watcher.py (disabled by default) dials Prateek once
     over UDP when a call-back is due and tells him the result.

This module is pure Python (no pipecat, no network) so it is easy
to unit-test. No hardcoded STT tricks live here — nothing in this
file touches hearing, word fixes, hotwords or priming.

Files live next to the bot (BASE = this folder):
  shared_memory.md  — one short file both sides read
  task_queue.jsonl  — one JSON object per line, status queued/done/failed
"""
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc

SHARED_MEMORY_FILE = "shared_memory.md"
TASK_QUEUE_FILE = "task_queue.jsonl"

# A call-back older than this is stale — never dial for it.
CALLBACK_STALE_AFTER = timedelta(minutes=30)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def load_shared_memory(base: Path) -> str:
    """Full text of shared_memory.md, or '' if it is missing."""
    p = Path(base) / SHARED_MEMORY_FILE
    try:
        return p.read_text().strip()
    except OSError:
        return ""


NOTES_FILE = "notes.md"
PROACTIVE_FILE = "proactive_calls.json"

NOTE_PATTERNS = [r"\bnote (this|it) down\b", r"\bremember (this|that)\b",
                 r"\bi have an idea\b", r"\bidea:"]


def save_note(base: Path, text: str, when_ist: str) -> None:
    """Append one dated line to notes.md (voice notes / ideas from
    calls). One line per note — the file is the notebook."""
    p = Path(base) / NOTES_FILE
    line = f"- {when_ist}: {text.strip()}\n"
    with p.open("a") as f:
        f.write(line)


def is_note(text: str) -> bool:
    """'note this down' / 'remember this' / 'I have an idea' -> True."""
    return any(re.search(p, text or "", re.IGNORECASE)
               for p in NOTE_PATTERNS)


# Vague hand-offs (2026-11-30 02:22 IST): Prateek says things like
# "take it and let me out" / "complete that" / "pass it to Luffy"
# after the bot already promised to pass something on. These are
# NOT long-task keywords, so parse_task() returns None for them —
# and the old post-call hook silently dropped them. A vague hand-off
# must be saved as a note with the RAW words and queued for chat
# Muse, never dropped. This is saving what he said, not an STT
# trick: no words are corrected or guessed, the raw turn is kept.
HANDOFF_PATTERNS = [
    r"\bpass (it|this|that) to luffy\b",
    r"\btake it\b", r"\btake this\b",
    r"\bcomplete (it|that|this)\b",
    r"\bdo (it|that|this) for me\b",
    r"\bluffy,?\s+(do|take|finish|complete)\b",
    r"\bfor luffy\b",
    # 2026-11-30 03:04 IST live miss: STT heard "Can you ask me to
    # make you a 3D website?" (he meant "ask Luffy to make me a 3D
    # website"). No "Luffy" word, no long-task keyword ("make you",
    # not "make me a"), so parse_task AND is_handoff both returned
    # False and the order was dropped — chat Muse never saw it.
    # An "ask X to make/build/do ..." turn is a hand-off even when
    # the name is garbled out of it.
    r"\bask\b.*\b(make|build|create|do)\b",
    r"\btell\b.*\bluffy\b",
    r"\bask\b.*\bluffy\b",
    r"\bluffy\b.*\bask\b",
]


def is_handoff(text: str) -> bool:
    """A vague 'pass it to Luffy / take it / complete that' -> True."""
    return any(re.search(p, text or "", re.IGNORECASE)
               for p in HANDOFF_PATTERNS)


def _norm(text: str) -> str:
    """Normalised turn text for dedupe: lowercase, collapse space,
    strip trailing punctuation. Two turns that normalise the same
    are the same ask — never queue both."""
    s = (text or "").lower().strip()
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .!?,;:")


def already_queued(base: Path, text: str, task_type: str) -> bool:
    """True if a task of this type with the same normalised text is
    already in the queue with status queued or provisional. Used
    for note/task dedupe (2026-11-30 03:04 IST: the same question
    "Why did you take this much time to reply?" was queued TWICE,
    once per call). Callbacks/reminders are time-based and are
    never deduped here — the same words at a different due time
    are a new call-back."""
    if task_type in ("callback", "reminder"):
        return False
    n = _norm(text)
    return any(t.get("status") in ("queued", "provisional")
               and t.get("type") == task_type
               and _norm(str(t.get("text", ""))) == n
               for t in load_tasks(base))


# ---- live in-call writing (2026-11-30 03:08 IST) ---------------------
# Prateek: "in the call itself" — DeepSeek must write to memory
# DURING the call, not only after it ends. After each user turn
# (once STT + LLM have processed it) the bot records the turn
# straight away, marked PROVISIONAL. The watcher can see it while
# the call is still live. The post-call hook then finalises it:
# confirms it, dedupes it, and removes garbled provisional lines.
# A garbled turn NEVER becomes a final fact — provisional lines are
# clearly marked, and only the post-call pass promotes them.
# The watcher must NOT dial or interrupt an active call when it
# sees a new provisional item (see callback_watcher.py: it checks
# the call-active marker and skips).

CALL_ACTIVE_FILE = "call_active.json"
LIVE_SECTION = "Live now (provisional)"


def set_call_active(base: Path, direction: str) -> None:
    """Mark a call as live (written on connect, removed on hang-up).
    Lets the watcher know a call is in progress so it never stops
    the listen service to dial while Prateek is talking."""
    p = Path(base) / CALL_ACTIVE_FILE
    p.write_text(json.dumps({
        "direction": direction,
        "started_at_utc": _now_utc().isoformat(),
    }) + "\n")


def clear_call_active(base: Path) -> None:
    (Path(base) / CALL_ACTIVE_FILE).unlink(missing_ok=True)


def call_active(base: Path, max_age_min: int = 120) -> dict | None:
    """The live-call marker, or None. A marker older than max_age_min
    is stale (bot crashed without clearing it) and is ignored, so a
    stale marker can never block call-backs forever."""
    p = Path(base) / CALL_ACTIVE_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text())
        started = datetime.fromisoformat(data["started_at_utc"])
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        if _now_utc() - started > timedelta(minutes=max_age_min):
            return None
        return data
    except (json.JSONDecodeError, KeyError, ValueError):
        return None


def record_live_turn(base: Path, text: str, when_ist: str) -> list:
    """Write one user turn to memory DURING the call.

    1. Appends the raw turn to the 'Live now (provisional)' section
       of shared_memory.md, marked provisional — visible to the
       watcher and to chat Muse while the call is still live.
    2. If the turn is a task / hand-off / note, queues it with
       status 'provisional' (source 'call-live') — NOT 'queued',
       so due_tasks() never dials for it and bridge_watch shows it
       as provisional, not as a done deal.
    Returns the provisional tasks created (usually 0 or 1). The
    post-call hook promotes them (promote_provisional) — nothing
    here ever writes a final fact."""
    s = (text or "").strip()
    if not s:
        return []
    body = (f"- [{when_ist}] {s} (provisional — in call, not final)")
    p = Path(base) / SHARED_MEMORY_FILE
    current = p.read_text() if p.is_file() else ""
    if s not in current:
        update_shared_memory_section(base, LIVE_SECTION, "\n".join(
            _live_lines(base) + [body]))
    out = []
    task = parse_task(s)
    if task is None and is_handoff(s):
        task = {"type": "note", "text": s, "status": "queued",
                "source": "call-handoff"}
    if task is not None and task.get("type") not in (
            "callback", "reminder"):
        if not already_queued(base, s, task["type"]):
            t = dict(task)
            t["status"] = "provisional"
            t["source"] = "call-live"
            out.append(queue_task(base, t))
    elif task is not None:
        # Call-backs/reminders: parse but do NOT queue provisional —
        # a due time must only ever be dialled from the finalised
        # post-call pass, never from a mid-call guess.
        pass
    if is_note(s):
        save_note(base, s + " (provisional — in call)", when_ist)
    return out


def _live_lines(base: Path) -> list:
    """Current 'Live now (provisional)' lines, without the header."""
    text = load_shared_memory(base)
    if f"## {LIVE_SECTION}" not in text:
        return []
    sec = text.split(f"## {LIVE_SECTION}", 1)[1]
    sec = sec.split("\n## ", 1)[0]
    return [ln for ln in sec.splitlines() if ln.strip().startswith("- ")]


def clear_live_section(base: Path) -> None:
    """End of call: the provisional section is done — the post-call
    pass has promoted (or dropped) every line in it."""
    update_shared_memory_section(
        base, LIVE_SECTION, "- (none — call ended, see Last call)")


def promote_provisional(base: Path) -> dict:
    """Post-call finalise: every 'provisional' task in the queue is
    either promoted to 'queued' (chat Muse will act on it) or
    dropped if an identical queued task already exists. Returns
    {'promoted': n, 'dropped': n}. Garbled provisional turns that
    match no task pattern were never queued at all — they stay only
    in the Last-call summary as raw words, never as facts."""
    tasks = load_tasks(base)
    promoted = dropped = 0
    changed = False
    seen_queued = {_norm(str(t.get("text", "")))
                   for t in tasks
                   if t.get("status") == "queued"
                   and t.get("type") not in ("callback", "reminder")}
    for t in tasks:
        if t.get("status") != "provisional":
            continue
        n = _norm(str(t.get("text", "")))
        if n in seen_queued:
            t["status"] = "dropped"
            t["note"] = "duplicate of an already-queued task"
            dropped += 1
        else:
            t["status"] = "queued"
            seen_queued.add(n)
            promoted += 1
        changed = True
    if changed:
        save_tasks(base, tasks)
    return {"promoted": promoted, "dropped": dropped}


def whats_on_today(base: Path, today=None) -> list:
    """What Prateek has on today, from shared memory + the queue —
    NOT a live calendar (no calendar is wired in v1). Returns short
    plain-English lines. today is a date, default today IST."""
    from datetime import date as _date
    today = today or datetime.now(IST).date()
    lines = []
    text = load_shared_memory(base)
    # Pending tasks section of shared_memory.md.
    if "## Pending tasks" in text:
        sec = text.split("## Pending tasks", 1)[1]
        sec = sec.split("## ", 1)[0]
        for ln in sec.splitlines():
            ln = ln.strip()
            if ln.startswith("- ") and "none queued" not in ln.lower():
                lines.append("Task: " + ln[2:].strip())
    for t in load_tasks(base):
        if t.get("status") != "queued":
            continue
        due_raw = t.get("due_at_utc")
        if due_raw:
            try:
                due = datetime.fromisoformat(due_raw)
                if due.tzinfo is None:
                    due = due.replace(tzinfo=UTC)
                if due.astimezone(IST).date() == today:
                    lines.append(
                        f"{t.get('type', 'task').title()} at "
                        f"{due.astimezone(IST).strftime('%H:%M')}: "
                        f"{t.get('reason') or t.get('text', '')}")
                    continue
            except ValueError:
                pass
        if t.get("type") == "task":
            lines.append("Task: " + str(t.get("text", ""))[:100])
    return lines or ["Nothing queued for today."]


def load_proactive_schedule(base: Path) -> dict:
    """proactive_calls.json — {"enabled": bool, "calls": [...]}.
    Missing file -> disabled, no calls. The file is the schedule;
    Prateek picks the times, the watcher only follows them."""
    p = Path(base) / PROACTIVE_FILE
    if not p.is_file():
        return {"enabled": False, "calls": []}
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {"enabled": False, "calls": []}
    data.setdefault("enabled", False)
    data.setdefault("calls", [])
    return data


def _minutes(hhmm: str) -> int:
    """'08:00' -> 480. '24:00' -> 1440 (midnight, end of day)."""
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_proactive_window(sched: dict, now_ist) -> bool:
    """Hard rule (Prateek, 2026-11-30 01:29 IST): proactive/caring
    calls ONLY between 08:00 and 24:00 IST. First at 8, last at 12
    max, never at night like 3am. Callbacks he asked for are NOT
    limited by this — only self-initiated proactive calls are."""
    window = sched.get("window_ist") or {}
    start = _minutes(window.get("start", "08:00"))
    end = _minutes(window.get("end", "24:00"))
    now_min = now_ist.hour * 60 + now_ist.minute
    if end > start:
        return start <= now_min < end
    return now_min >= start or now_min < end  # overnight window


def due_proactive_calls(base: Path, now: datetime | None = None) -> list:
    """Enabled proactive calls due RIGHT NOW: scheduled time IST is
    within the last 15 minutes, not yet called today, the whole
    schedule is enabled, AND now is inside the 08:00–24:00 IST
    window (hard rule — a call due at 3am is never placed). At most
    the earliest due entry is dialled per watcher run."""
    now = now or _now_utc()
    sched = load_proactive_schedule(base)
    if not sched.get("enabled"):
        return []
    now_ist = now.astimezone(IST)
    if not in_proactive_window(sched, now_ist):
        return []
    today = now_ist.strftime("%Y-%m-%d")
    out = []
    for entry in sched.get("calls", []):
        if not entry.get("enabled"):
            continue
        days = entry.get("days") or ["daily"]
        weekday = now_ist.strftime("%a").lower()[:3]
        if "daily" not in days and weekday not in days:
            continue
        try:
            hh, mm = entry["time_ist"].split(":")
            due_ist = now_ist.replace(hour=int(hh), minute=int(mm),
                                      second=0, microsecond=0)
        except (KeyError, ValueError):
            continue
        if due_ist <= now_ist <= due_ist + timedelta(minutes=15) \
                and entry.get("last_called") != today:
            out.append(entry)
    return sorted(out, key=lambda e: e.get("time_ist", ""))


def mark_proactive_called(base: Path, entry_id: str,
                          today: str | None = None) -> bool:
    """Record that a proactive entry was called today, so the
    watcher does not dial it again in the same 15-minute window."""
    p = Path(base) / PROACTIVE_FILE
    if not p.is_file():
        return False
    data = json.loads(p.read_text())
    today = today or datetime.now(IST).strftime("%Y-%m-%d")
    found = False
    for e in data.get("calls", []):
        if e.get("id") == entry_id:
            e["last_called"] = today
            found = True
    if found:
        p.write_text(json.dumps(data, indent=2) + "\n")
    return found


def update_shared_memory_section(base: Path, section: str,
                                 body: str) -> None:
    """Replace the '## <section>' block in shared_memory.md with body.

    If the section does not exist, append it at the end. If the file
    does not exist, create it with just this section. Other sections
    are left untouched.
    """
    p = Path(base) / SHARED_MEMORY_FILE
    text = p.read_text() if p.is_file() else ""
    header = f"## {section}"
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.strip() == header), None)
    new_block = [header, ""] + body.strip().splitlines()
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(new_block)
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith("## ")), len(lines))
        lines[start:end] = new_block
    p.write_text("\n".join(lines).rstrip() + "\n")


def append_call_summary(base: Path, when_ist: str, duration_s: float,
                        user_asks: list, queued: list) -> None:
    """Record one call in shared_memory.md: replace 'Last call' and
    add one line to 'Call log' (kept to the last 10 lines)."""
    asks = "; ".join(a[:80] for a in user_asks[:5]) or "(no user turns)"
    q = "; ".join(f"{t['type']}: {t['text'][:60]}" for t in queued) \
        or "none queued"
    body = (f"- When: {when_ist}\n"
            f"- Duration: {duration_s:.0f}s\n"
            f"- You asked: {asks}\n"
            f"- Queued for Luffy: {q}")
    update_shared_memory_section(base, "Last call", body)
    p = Path(base) / SHARED_MEMORY_FILE
    text = p.read_text()
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.strip() == "## Call log"), None)
    entry = f"- {when_ist} ({duration_s:.0f}s): {asks} | queued: {q}"
    if start is None:
        lines.extend(["", "## Call log", "", entry])
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith("## ")), len(lines))
        old = [ln for ln in lines[start + 1:end]
               if ln.startswith("- ")]
        lines[start + 1:end] = [""] + (old + [entry])[-10:]
    p.write_text("\n".join(lines).rstrip() + "\n")


# ---- callback / reminder parsing -------------------------------------

_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12,
}
_WORD_NUM_RE = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s+(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", re.IGNORECASE)
_A_NUM_RE = re.compile(
    r"\b(?:in|after)\s+an?\s+(second|sec|minute|min|hour|hr)\b",
    re.IGNORECASE)


def _normalise_amounts(s: str) -> str:
    """Spoken numbers -> digits before the regexes run.

    Root cause of the 2026-11-30 02:07 IST miss: Prateek said
    \"Call me in one minute, okay?\" and the old regexes only
    matched digits (\\d+), so parse_callback returned None and the
    post-call hook queued 0 tasks. People say \"one\" / \"two\" /
    \"a minute\" out loud far more often than \"1\" / \"2\" — normalise
    those first. This is parsing his words, not an STT trick: it
    never invents a time, it only reads the number he said."""
    def _word(m):
        return f"{_WORD_NUMBERS[m.group(1).lower()]} {m.group(2)}"
    s = _WORD_NUM_RE.sub(_word, s)
    s = _A_NUM_RE.sub(lambda m: f"in 1 {m.group(1)}", s)
    return s


_MIN_RE = re.compile(
    r"\b(?:call|ring)\s+me\s+(?:back\s+)?(?:in|after)\s+(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b",
    re.IGNORECASE)
_AT_RE = re.compile(
    r"\b(?:call|ring)\s+me\s+(?:back\s+)?at\s+(\d{1,2})[:.\s](\d{2})\s*([ap]\.?m\.?)?\b",
    re.IGNORECASE)
_REMIND_RE = re.compile(
    r"\bremind\s+me\s+(?:in|after)\s+(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b(?:\s*(?:to|about)\s+(.+))?",
    re.IGNORECASE)
_REMIND_AT_RE = re.compile(
    r"\bremind\s+me\s+at\s+(\d{1,2})[:.\s](\d{2})\s*([ap]\.?m\.?)?\b(?:\s*(?:to|about)\s+(.+))?",
    re.IGNORECASE)


def _amount_to_seconds(n: int, unit: str) -> int:
    u = unit.lower()
    if u.startswith("hour") or u.startswith("hr"):
        return n * 3600
    if u.startswith("min"):
        return n * 60
    return n


def _next_time_at(hour: int, minute: int, ampm: str | None,
                  now: datetime) -> datetime:
    """Next occurrence of HH:MM in IST, from now (UTC)."""
    h = hour
    if ampm:
        a = ampm.lower().replace(".", "")
        if a == "pm" and h < 12:
            h += 12
        if a == "am" and h == 12:
            h = 0
    now_ist = now.astimezone(IST)
    due_ist = now_ist.replace(hour=h, minute=minute, second=0,
                              microsecond=0)
    if due_ist <= now_ist:
        due_ist += timedelta(days=1)
    return due_ist.astimezone(UTC)


def parse_callback(text: str, now: datetime | None = None) -> dict | None:
    """'call me in 2 minutes' / 'ring me at 11:40' / 'remind me in
    30 minutes to ...' -> a callback/reminder task dict, or None.

    due_at_utc is ISO-8601. 'in N ...' is relative to now; 'at HH:MM'
    is the next HH:MM in IST (tomorrow if that time already passed
    today). Nothing here dials anything — it only parses words."""
    now = now or _now_utc()
    s = _normalise_amounts((text or "").strip())
    m = _MIN_RE.search(s)
    if m:
        secs = _amount_to_seconds(int(m.group(1)), m.group(2))
        due = now + timedelta(seconds=secs)
        return {"type": "callback", "due_at_utc": due.isoformat(),
                "due_at_ist": due.astimezone(IST).strftime("%H:%M IST"),
                "text": s, "reason": f"call back in {secs // 60 or 1} min"}
    m = _AT_RE.search(s)
    if m:
        due = _next_time_at(int(m.group(1)), int(m.group(2)),
                            m.group(3), now)
        return {"type": "callback", "due_at_utc": due.isoformat(),
                "due_at_ist": due.astimezone(IST).strftime("%H:%M IST"),
                "text": s, "reason": "call back at asked time"}
    m = _REMIND_RE.search(s)
    if m:
        secs = _amount_to_seconds(int(m.group(1)), m.group(2))
        due = now + timedelta(seconds=secs)
        return {"type": "reminder",
                "due_at_utc": due.isoformat(),
                "due_at_ist": due.astimezone(IST).strftime("%H:%M IST"),
                "text": s, "reason": (m.group(3) or "reminder").strip()}
    m = _REMIND_AT_RE.search(s)
    if m:
        due = _next_time_at(int(m.group(1)), int(m.group(2)),
                            m.group(3), now)
        return {"type": "reminder",
                "due_at_utc": due.isoformat(),
                "due_at_ist": due.astimezone(IST).strftime("%H:%M IST"),
                "text": s, "reason": (m.group(4) or "reminder").strip()}
    return None


def parse_task(text: str, now: datetime | None = None) -> dict | None:
    """One user turn -> a queued task, or None if it is just talk.

    Call-backs/reminders first (they carry a due time), then any
    long task the call bot cannot do live (build/deploy/report/
    research/change — see context.is_long_task). An 'ask Luffy to
    make/build ...' turn is a task even when the name is garbled
    out of it (2026-11-30 03:04 IST: "Can you ask me to make you a
    3D website?" — 'make you', not 'make me a', so the old
    long-task pattern missed it and it was dropped). A vague
    hand-off with no build in it ('take it', 'pass it to Luffy')
    becomes a note, never dropped. Small talk returns None and is
    never queued."""
    from context import is_long_task  # local import: context is standalone
    s = (text or "").strip()
    if not s:
        return None
    cb = parse_callback(s, now)
    if cb:
        cb["status"] = "queued"
        return cb
    if is_long_task(s):
        return {"type": "task", "text": s, "status": "queued"}
    if is_handoff(s):
        if re.search(r"\b(make|build|create|do)\b.*\b(website|app|site|"
                     r"deck|game|video|report)\b|\b(make|build|create)\b",
                     s, re.IGNORECASE):
            return {"type": "task", "text": s, "status": "queued"}
        return {"type": "note", "text": s, "status": "queued",
                "source": "call-handoff"}
    return None


# ---- task queue (JSONL, one object per line) --------------------------

def queue_task(base: Path, task: dict) -> dict:
    """Append one task to task_queue.jsonl and return it (with id)."""
    t = dict(task)
    t.setdefault("id", uuid.uuid4().hex[:8])
    t.setdefault("status", "queued")
    t.setdefault("created_at_utc", _now_utc().isoformat())
    t.setdefault("source", "call")
    p = Path(base) / TASK_QUEUE_FILE
    with p.open("a") as f:
        f.write(json.dumps(t) + "\n")
    return t


def load_tasks(base: Path) -> list:
    p = Path(base) / TASK_QUEUE_FILE
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text().splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def save_tasks(base: Path, tasks: list) -> None:
    p = Path(base) / TASK_QUEUE_FILE
    p.write_text("".join(json.dumps(t) + "\n" for t in tasks))


def mark_task(base: Path, task_id: str, status: str,
              note: str = "") -> bool:
    """Set one task's status (done/failed). Returns True if found."""
    tasks = load_tasks(base)
    found = False
    for t in tasks:
        if t.get("id") == task_id:
            t["status"] = status
            if note:
                t["note"] = note
            found = True
    if found:
        save_tasks(base, tasks)
    return found


def due_tasks(base: Path, now: datetime | None = None) -> list:
    """Queued callbacks/reminders whose due time has arrived and
    which are not stale (>30 min overdue — never dial for those)."""
    now = now or _now_utc()
    out = []
    for t in load_tasks(base):
        if t.get("status") != "queued":
            continue
        if t.get("type") not in ("callback", "reminder"):
            continue
        due_raw = t.get("due_at_utc")
        if not due_raw:
            continue
        try:
            due = datetime.fromisoformat(due_raw)
        except ValueError:
            continue
        if due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        if due <= now <= due + CALLBACK_STALE_AFTER:
            out.append(t)
    return sorted(out, key=lambda t: t.get("due_at_utc", ""))


if __name__ == "__main__":  # tiny CLI for Muse-in-chat to queue by hand
    import argparse
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "whats-on-today":
        for line in whats_on_today(Path(".")):
            print("- " + line)
        raise SystemExit(0)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("text", nargs="+", help="task text, e.g. 'call me in 2 minutes'")
    ap.add_argument("--base", default=".")
    ap.add_argument("--source", default="chat")
    args = ap.parse_args()
    text = " ".join(args.text)
    task = parse_task(text) or {"type": "task", "text": text,
                                "status": "queued"}
    task["source"] = args.source
    print(json.dumps(queue_task(Path(args.base), task), indent=2))
