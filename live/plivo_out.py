#!/usr/bin/env python3
"""Plivo PSTN call-out for Luffy Call — Phase 1 (spoken message) +
Phase 2 placer (live bridge via audio streaming).

Reads credentials ONLY from ~/workspace/orchestrator/gateway-credentials
(0600) as PLIVO_AUTH_ID + PLIVO_AUTH_TOKEN (env vars accepted as a
fallback for local testing). NEVER prints, logs, or writes the Auth ID
or Auth Token anywhere else — not in chat, not in logs, not in code,
not in any other file. Phone numbers are only ever shown masked
(last 2 digits).

Plivo API: HTTP Basic auth (Auth ID as username, Auth Token as
password) at https://api.plivo.com/v1/Account/<AuthID>/. Calls are
JSON: POST /Call/ {"from","to","answer_url","answer_method"} returns
{"request_uuid": ...} — that UUID is the call's identifier, and the
stream `start` event carries it as callId.

Usage (from ~/workspace/luffy-call/live):
  ./venv/bin/python plivo_out.py --account       # read-only verify
  ./venv/bin/python plivo_out.py --list-numbers  # read-only, masked
  ./venv/bin/python plivo_out.py --call-phase1   # REAL CALL — only
                                                  # when Prateek agreed
                                                  # a test time
  ./venv/bin/python plivo_out.py --call-phase2   # only after Phase 1
                                                  # passed

Placing a call writes the returned request_uuid to
plivo_allowlist.json (0600, 10-min expiry) so the live server's
/luffy-call/plivo WS route accepts that call's audio stream and
nothing else.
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
ALLOWLIST_FILE = BASE / "plivo_allowlist.json"

# Public Answer URLs served by the live server (GET and POST).
PUBLIC_ANSWER_URL = "https://prateek-antseed.duckdns.org/luffy-call/plivo/answer"
PUBLIC_ANSWER_SAY_URL = "https://prateek-antseed.duckdns.org/luffy-call/plivo/answer-say"
# Prateek's verified mobile — the ONLY number this tool ever dials.
DEFAULT_TO = "+91XXXXXXXXXX"

PHASE1_SPEAK = (
    "Hey, it is Luffy, calling from your Plivo number. "
    "This is a test call. If you can hear me, the Plivo setup works. "
    "Talk soon."
)


def mask_number(n: str) -> str:
    """Show only the last 2 digits, e.g. +91******40."""
    n = (n or "").strip()
    if len(n) <= 4:
        return "****"
    return n[:3] + "*" * (len(n) - 5) + n[-2:]


def load_creds() -> tuple[str, str]:
    """Auth ID + Auth Token from the 0600 credentials file (env fallback)."""
    auth_id = os.environ.get("PLIVO_AUTH_ID", "").strip()
    token = os.environ.get("PLIVO_AUTH_TOKEN", "").strip()
    if auth_id and token:
        return auth_id, token
    if not CREDS_FILE.is_file():
        raise SystemExit(
            "Plivo keys not found: no PLIVO_AUTH_ID / PLIVO_AUTH_TOKEN "
            "in ~/workspace/orchestrator/gateway-credentials (and no "
            "env fallback). Get them via the device browser from the "
            "Plivo Console — never paste them in chat.")
    for line in CREDS_FILE.read_text().splitlines():
        line = line.strip()
        if line.startswith("PLIVO_AUTH_ID=") and not auth_id:
            auth_id = line.split("=", 1)[1].strip()
        elif line.startswith("PLIVO_AUTH_TOKEN=") and not token:
            token = line.split("=", 1)[1].strip()
    if not auth_id or not token:
        raise SystemExit(
            "Plivo keys incomplete in gateway-credentials: need both "
            "PLIVO_AUTH_ID and PLIVO_AUTH_TOKEN.")
    return auth_id, token


class Plivo:
    def __init__(self):
        self.auth_id, self.token = load_creds()
        self.base = f"https://api.plivo.com/v1/Account/{self.auth_id}"

    def _get(self, path: str) -> dict:
        # requests honours proxy env vars by default (needed on this VM).
        r = requests.get(self.base + path,
                         auth=(self.auth_id, self.token), timeout=20)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, payload: dict) -> dict:
        r = requests.post(self.base + path, json=payload,
                          auth=(self.auth_id, self.token), timeout=20)
        r.raise_for_status()
        return r.json()

    def account(self) -> dict:
        """Read-only account check (cash_credits, account type)."""
        return self._get("/")

    def numbers(self) -> list[dict]:
        """Phone numbers owned by this account. (Note: /PhoneNumber/
        is the number *search* endpoint and 400s without country_iso;
        owned numbers live under /Number/.)"""
        return self._get("/Number/").get("objects", [])

    def place_call(self, to: str, from_: str, answer_url: str) -> dict:
        return self._post("/Call/", {
            "from": from_, "to": to,
            "answer_url": answer_url, "answer_method": "POST"})


def register_allowlist(call_uuid: str, ttl_s: int = 600) -> None:
    """Record a placed call's UUID so the WS route accepts its stream.
    File is 0600, pruned on read by the server."""
    try:
        entries = json.loads(ALLOWLIST_FILE.read_text())
        if not isinstance(entries, list):
            entries = []
    except Exception:
        entries = []
    now = time.time()
    entries = [e for e in entries
               if e.get("expires_epoch", 0) > now
               and e.get("call_uuid") != call_uuid]
    entries.append({"call_uuid": call_uuid, "expires_epoch": now + ttl_s,
                    "created_epoch": now})
    tmp = ALLOWLIST_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, indent=2))
    tmp.replace(ALLOWLIST_FILE)
    os.chmod(ALLOWLIST_FILE, 0o600)


def pick_from_number(pl: Plivo) -> str:
    """From = first Plivo number owned by this account."""
    nums = pl.numbers()
    if not nums:
        raise SystemExit("No phone numbers on this Plivo account — "
                         "buy a US number first (trial credit).")
    from_ = nums[0].get("number", "")
    print(f"From (Plivo):    {mask_number(from_)}")
    if len(nums) > 1:
        print(f"(note: {len(nums)} numbers — using the first)")
    return from_


def main() -> int:
    ap = argparse.ArgumentParser(description="Luffy Call Plivo call-out")
    ap.add_argument("--account", action="store_true",
                    help="read-only: verify account + credit (no values)")
    ap.add_argument("--list-numbers", action="store_true",
                    help="read-only: list owned numbers (masked)")
    ap.add_argument("--call-phase1", action="store_true",
                    help="PLACE A REAL CALL with the spoken message")
    ap.add_argument("--call-phase2", action="store_true",
                    help="PLACE A REAL CALL into the live bridge "
                         "(only after Phase 1 passed)")
    ap.add_argument("--answer-url", default="",
                    help="use this Answer URL instead of the default")
    args = ap.parse_args()

    if not (args.account or args.list_numbers or args.call_phase1
            or args.call_phase2):
        ap.print_help()
        return 2

    pl = Plivo()  # exits cleanly (no values printed) if keys are missing

    if args.account:
        acct = pl.account()
        print(f"Account: {acct.get('name', '(unnamed)')}")
        print(f"Cash credits: ${acct.get('cash_credits')}")
        print(f"Account type: {acct.get('account_type')}")
        return 0

    if args.list_numbers:
        print("Plivo numbers owned by this account:")
        for n in pl.numbers():
            print(f"  {mask_number(n.get('number', ''))}")
        return 0

    # --- placing a call (Phase 1 or 2) ---
    from_ = pick_from_number(pl)
    to = DEFAULT_TO
    print(f"To (verified):   {mask_number(to)}")
    if args.answer_url:
        url = args.answer_url
    else:
        url = (PUBLIC_ANSWER_SAY_URL if args.call_phase1
               else PUBLIC_ANSWER_URL)
    print(f"Answer URL: {url}")
    print(f"Placing call {mask_number(from_)} -> {mask_number(to)} ...")
    call = pl.place_call(to, from_, url)
    # request_uuid is an opaque call identifier, not a credential; it
    # is needed to correlate the placed call with the WS allowlist.
    # It is written only to the 0600 allowlist file, never printed.
    call_uuid = call.get("request_uuid", "")
    if call_uuid:
        register_allowlist(call_uuid)
    print(f"Call placed: {call.get('message', '')} "
          f"(call UUID recorded in plivo_allowlist.json, 10-min expiry)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
