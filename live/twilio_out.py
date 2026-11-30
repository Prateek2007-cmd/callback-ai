#!/usr/bin/env python3
"""Twilio PSTN call-out for Luffy Call — Phase 1 (spoken message) +
Phase 2 placer (live bridge via Media Streams).

Reads credentials ONLY from ~/workspace/orchestrator/gateway-credentials
(0600) as TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN (env vars accepted as
a fallback for local testing). NEVER prints, logs, or writes the SID or
token anywhere else — not in chat, not in logs, not in code, not in any
other file. Phone numbers are only ever shown masked (last 2 digits).

Usage (from ~/workspace/luffy-call/live):
  ./venv/bin/python twilio_out.py --list-numbers   # read-only verify
  ./venv/bin/python twilio_out.py --create-bin phase1
  ./venv/bin/python twilio_out.py --call-phase1    # REAL CALL — only
                                                   # when Prateek agreed
                                                   # a test time
  ./venv/bin/python twilio_out.py --call-phase2    # only after Phase 1
                                                   # passed

Placing a call writes the returned CallSid to twilio_allowlist.json
(0600, 10-min expiry) so the live server's /luffy-call/twilio WS route
accepts that call's Media Stream and nothing else.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CREDS_FILE = Path.home() / "workspace" / "orchestrator" / "gateway-credentials"
ALLOWLIST_FILE = BASE / "twilio_allowlist.json"
PUBLIC_STREAM_URL = "wss://prateek-antseed.duckdns.org/luffy-call/twilio"

PHASE1_TWIML = (
    "<Response><Say voice=\"alice\">Hey, it's Luffy, calling "
    "from your Twilio trial. This is a test call. If you can hear me, "
    "the Twilio setup works. Talk soon.</Say></Response>"
)
# Phase 2: Twilio connects a Media Stream to the live server. The
# server speaks the greeting itself once the stream starts.
PHASE2_TWIML = (
    f"<Response><Stream url=\"{PUBLIC_STREAM_URL}\"/></Response>"
)


def mask_number(n: str) -> str:
    """Show only the last 2 digits, e.g. +91******42."""
    n = (n or "").strip()
    if len(n) <= 4:
        return "****"
    return n[:3] + "*" * (len(n) - 5) + n[-2:]


def load_creds() -> tuple[str, str]:
    """SID + token from the 0600 credentials file (env fallback)."""
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    tok = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if sid and tok:
        return sid, tok
    if not CREDS_FILE.is_file():
        raise SystemExit(
            "Twilio keys not found: no TWILIO_ACCOUNT_SID / "
            "TWILIO_AUTH_TOKEN in ~/workspace/orchestrator/"
            "gateway-credentials (and no env fallback). Get them via "
            "the device browser from the Twilio Console — never paste "
            "them in chat.")
    for line in CREDS_FILE.read_text().splitlines():
        line = line.strip()
        if line.startswith("TWILIO_ACCOUNT_SID=") and not sid:
            sid = line.split("=", 1)[1].strip()
        elif line.startswith("TWILIO_AUTH_TOKEN=") and not tok:
            tok = line.split("=", 1)[1].strip()
    if not sid or not tok:
        raise SystemExit(
            "Twilio keys incomplete in gateway-credentials: need both "
            "TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.")
    return sid, tok


class Twilio:
    def __init__(self):
        self.sid, self.token = load_creds()
        self.base = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}"

    def _get(self, path: str) -> dict:
        # requests honours proxy env vars by default (needed on this VM).
        r = requests.get(self.base + path, auth=(self.sid, self.token),
                         timeout=20)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, data: dict) -> dict:
        r = requests.post(self.base + path, auth=(self.sid, self.token),
                          data=data, timeout=20)
        r.raise_for_status()
        return r.json()

    def verified_numbers(self) -> list[dict]:
        """OutgoingCallerIds = numbers trial calls may go to."""
        return self._get("/OutgoingCallerIds.json").get(
            "outgoing_caller_ids", [])

    def from_numbers(self) -> list[dict]:
        """IncomingPhoneNumbers = the trial number(s) we call from."""
        return self._get("/IncomingPhoneNumbers.json").get(
            "incoming_phone_numbers", [])

    def create_twiml_bin(self, name: str, twiml: str) -> dict:
        return self._post("/TwiMLBins.json",
                          {"FriendlyName": name, "TwiML": twiml})

    def place_call(self, to: str, from_: str, url: str) -> dict:
        return self._post("/Calls.json",
                          {"To": to, "From": from_, "Url": url})


def register_allowlist(call_sid: str, ttl_s: int = 600) -> None:
    """Record a placed call's CallSid so the WS route accepts its
    stream. File is 0600, pruned on read by the server."""
    try:
        entries = json.loads(ALLOWLIST_FILE.read_text())
        if not isinstance(entries, list):
            entries = []
    except Exception:
        entries = []
    now = time.time()
    entries = [e for e in entries
               if e.get("expires_epoch", 0) > now
               and e.get("call_sid") != call_sid]
    entries.append({"call_sid": call_sid, "expires_epoch": now + ttl_s,
                    "created_epoch": now})
    tmp = ALLOWLIST_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, indent=2))
    tmp.replace(ALLOWLIST_FILE)
    os.chmod(ALLOWLIST_FILE, 0o600)


def pick_numbers(tw: Twilio) -> tuple[str, str]:
    """Destination = first verified caller ID; From = first trial
    incoming number. Prints masked values only."""
    dest = tw.verified_numbers()
    if not dest:
        raise SystemExit("No verified caller IDs on this Twilio account — "
                         "trial calls have nowhere to go.")
    src = tw.from_numbers()
    if not src:
        raise SystemExit("No incoming (trial) phone number on this "
                         "Twilio account.")
    to = dest[0]["phone_number"]
    from_ = src[0]["phone_number"]
    print(f"To (verified):   {mask_number(to)}")
    print(f"From (trial):    {mask_number(from_)}")
    if len(dest) > 1 or len(src) > 1:
        print(f"(note: {len(dest)} verified numbers, "
              f"{len(src)} trial numbers — using the first of each)")
    return to, from_


def main() -> int:
    ap = argparse.ArgumentParser(description="Luffy Call Twilio call-out")
    ap.add_argument("--list-numbers", action="store_true",
                    help="read-only: list verified + trial numbers (masked)")
    ap.add_argument("--create-bin", choices=["phase1", "phase2"],
                    help="create a TwiML Bin and print its URL (no call)")
    ap.add_argument("--call-phase1", action="store_true",
                    help="PLACE A REAL CALL with the spoken message")
    ap.add_argument("--call-phase2", action="store_true",
                    help="PLACE A REAL CALL into the live bridge "
                         "(only after Phase 1 passed)")
    ap.add_argument("--twiml-url", default="",
                    help="use this TwiML Bin URL instead of creating one")
    args = ap.parse_args()

    if not (args.list_numbers or args.create_bin or args.call_phase1
            or args.call_phase2):
        ap.print_help()
        return 2

    tw = Twilio()  # exits cleanly (no values printed) if keys are missing

    if args.list_numbers:
        print("Verified caller IDs (trial may only call these):")
        for n in tw.verified_numbers():
            print(f"  {mask_number(n.get('phone_number', ''))}")
        print("Trial incoming numbers (call From):")
        for n in tw.from_numbers():
            print(f"  {mask_number(n.get('phone_number', ''))}")
        return 0

    if args.create_bin:
        twiml = PHASE1_TWIML if args.create_bin == "phase1" else PHASE2_TWIML
        res = tw.create_twiml_bin(
            f"luffy-call-{args.create_bin}", twiml)
        print(f"TwiML Bin created: {res.get('friendly_name')}")
        print(f"URL: {res.get('url')}")
        return 0

    # --- placing a call (Phase 1 or 2) ---
    to, from_ = pick_numbers(tw)
    if args.twiml_url:
        url = args.twiml_url
    else:
        phase = "phase1" if args.call_phase1 else "phase2"
        twiml = PHASE1_TWIML if args.call_phase1 else PHASE2_TWIML
        res = tw.create_twiml_bin(f"luffy-call-{phase}", twiml)
        url = res.get("url", "")
        print(f"TwiML Bin URL: {url}")
    print(f"Placing call {mask_number(from_)} -> {mask_number(to)} ...")
    call = tw.place_call(to, from_, url)
    # CallSid is an opaque call identifier, not a credential; it is
    # needed to correlate the placed call with the WS allowlist.
    # It is written only to the 0600 allowlist file, never printed.
    call_sid = call.get("sid", "")
    if call_sid:
        register_allowlist(call_sid)
    print(f"Call placed: status={call.get('status')} "
          f"(CallSid recorded in twilio_allowlist.json, 10-min expiry)")
    print("Trial: the phone rings, a robot message plays first — "
          "Prateek must press any key to connect.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
