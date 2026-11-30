#!/usr/bin/env python3
"""WSS echo test for the Luffy Call live relay (temporary test tool).

Connects to wss://prateek-antseed.duckdns.org/luffy-call/live with the
Bearer token, sends text + binary frames, checks the echo, prints RTTs.
Token is read from ~/workspace/luffy-call/secret and never printed.
"""
import asyncio
import os
import statistics
import sys
import time

import websockets

URL = "wss://prateek-antseed.duckdns.org/luffy-call/live"
SECRET_FILE = os.path.expanduser("~/workspace/luffy-call/secret")


async def main():
    token = open(SECRET_FILE).read().strip()
    assert token, "empty token"
    t0 = time.monotonic()
    async with websockets.connect(
        URL,
        additional_headers={"Authorization": f"Bearer {token}"},
        open_timeout=20,
    ) as ws:
        handshake_ms = (time.monotonic() - t0) * 1000
        print(f"handshake: {handshake_ms:.0f} ms  path seen by server is logged in echo-server.log")

        # 5x small text round-trips
        rtts = []
        for i in range(5):
            payload = f"hello-live-echo-{i}"
            t = time.monotonic()
            await ws.send(payload)
            got = await asyncio.wait_for(ws.recv(), timeout=20)
            rtts.append((time.monotonic() - t) * 1000)
            assert got == payload, f"echo mismatch: {got!r} != {payload!r}"
        print(f"text echo 5/5 OK  rtt min/med/max = "
              f"{min(rtts):.0f}/{statistics.median(rtts):.0f}/{max(rtts):.0f} ms")

        # 1x binary frame, 16 KB (PCM-like audio chunk size)
        blob = os.urandom(16 * 1024)
        t = time.monotonic()
        await ws.send(blob)
        got = await asyncio.wait_for(ws.recv(), timeout=20)
        bin_ms = (time.monotonic() - t) * 1000
        assert got == blob, "binary echo mismatch"
        print(f"binary echo 16KB OK  rtt = {bin_ms:.0f} ms")

        # 1x larger binary frame, 64 KB
        blob = os.urandom(64 * 1024)
        t = time.monotonic()
        await ws.send(blob)
        got = await asyncio.wait_for(ws.recv(), timeout=20)
        bin_ms = (time.monotonic() - t) * 1000
        assert got == blob, "binary echo mismatch (64KB)"
        print(f"binary echo 64KB OK  rtt = {bin_ms:.0f} ms")

    print("WSS ECHO TEST PASSED")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"WSS ECHO TEST FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
