# Luffy Call LIVE relay — Azure + tunnel (this VM)

Date: 2026-11-27 ~05:10 UTC. Status: **relay LIVE and verified end-to-end
with an echo server; tunnel left running, pointed at 127.0.0.1:8092,
waiting for the real live voice server** (built by another agent — it was
not running on 8092 at handover time).

Topology: phone → `wss://prateek-antseed.duckdns.org/luffy-call/live`
→ Azure Caddy → reverse SSH tunnel → this VM 127.0.0.1:8092.
Azure is a dumb relay; no models run there.

## 1. What the Azure VM looks like (measured 2026-11-27)

- Host: `azureuser@20.189.117.25` (`antseed-gateway`), 2 vCPU, **887 MB RAM
  total, ~371 MB available**, 20 GB disk free. Uptime 13 days.
- No `autossh` on Azure either (checked with `which autossh`).
- Caddy v2.11.9, systemd service `caddy` (`ExecStart: caddy run --environ
  --config /etc/caddy/Caddyfile`, `ExecReload: caddy reload --config
  /etc/caddy/Caddyfile --force`). Admin API listens on 127.0.0.1:2019.
- Config: `/etc/caddy/Caddyfile` is one line,
  `import /etc/caddy/antseed.caddy` — the real site config lives in
  `/etc/caddy/antseed.caddy`.
- Existing slow route (unchanged):
  `handle_path /luffy-call/* { reverse_proxy 127.0.0.1:8091 }` —
  `handle_path` **strips** the `/luffy-call` prefix, so `server.js` sees
  plain paths (`/health`, `/api/messages`).
- Slow service: `luffy-call.service`, `node /home/azureuser/luffy-call/server.js`,
  `User=azureuser`, `WorkingDirectory=/home/azureuser/luffy-call`,
  `Environment=PORT=8091`, `Restart=always`. (Note: on Azure the file is
  `~/luffy-call/server.js` directly, not `server/server.js`.) It was
  **not restarted** for this work. `sudo -n` works for azureuser.

## 2. Caddy change (the only Azure change)

File: `/etc/caddy/antseed.caddy`. Backup before the edit:
`/etc/caddy/antseed.caddy.bak-live-20261127`.

Inserted **before** the generic `/luffy-call/*` block (lines ~130–136):

```caddy
	# Live call (WSS): phone -> Caddy -> reverse SSH tunnel -> this VM :8092.
	# handle_path strips the prefix, so the live server sees path "/".
	# More specific than /luffy-call/* below, so Caddy routes /live here.
	handle_path /luffy-call/live {
		reverse_proxy 127.0.0.1:18092
	}
```

Notes:
- `reverse_proxy` handles the WebSocket Upgrade automatically — no extra
  WS config needed. Verified by the echo test below (real WS frames,
  not just HTTP).
- `handle_path` strips `/luffy-call/live`, so **the live server on 8092
  receives path `/`** (confirmed: echo server logged `conn path=/`).
  The live server must listen on `/` (or accept any path) — it must NOT
  expect `/luffy-call/live`.
- Auth is NOT done by Caddy. The phone must send
  `Authorization: Bearer <token>` on the WS handshake (same token as the
  slow API); the echo test confirmed the header arrives at the backend.
- Reloaded with `sudo -n systemctl reload caddy`; `caddy validate`
  passed before reload. Both `caddy` and `luffy-call` stayed `active`.
- Nothing else on Azure was changed. No resize/rebuild, no DNS change.

## 3. Reverse SSH tunnel (this VM → Azure)

Tunnel command (the watchdog runs exactly this):

```bash
ssh -N -R 127.0.0.1:18092:127.0.0.1:8092 \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes -o ConnectTimeout=20 \
  -i /home/hatch/.ssh/id_ed25519 \
  -o UserKnownHostsFile=/home/hatch/.ssh/known_hosts \
  -o ProxyCommand="python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p" \
  azureuser@20.189.117.25
```

- Azure side binds `127.0.0.1:18092` (localhost-only — Caddy reaches it,
  the internet cannot). Local side forwards to `127.0.0.1:8092`.
- Runs detached via `setsid nohup ... &` from the watchdog.
- Current tunnel ssh pid at handover: **10356** (restarted once by the
  watchdog during the kill test, §5).

### Watchdog (this VM)

- Script: `~/workspace/luffy-call/live/tunnel-watchdog.sh`
  (log: `tunnel-watchdog.log` in the same dir).
- Every minute it checks (a) a tunnel ssh process matching
  `-R 127.0.0.1:18092:127.0.0.1:8092` exists, and (b) Azure actually has
  `127.0.0.1:18092` listening (short probe ssh). If either fails it kills
  any stale tunnel ssh and restarts it. `flock` in the cron line prevents
  overlapping runs.
- Cron entry (root crontab on this VM):

```
* * * * * /usr/bin/flock -n /home/hatch/workspace/luffy-call/live/tunnel-watchdog.lock /home/hatch/workspace/luffy-call/live/tunnel-watchdog.sh >> /home/hatch/workspace/luffy-call/live/tunnel-watchdog.log 2>&1
```

- **Cron was NOT installed on this VM** (no `cron` binary, no
  `cron.service`). Installed 2026-11-27 from the Ubuntu archive .debs
  (`cron-daemon-common` first, then `cron`, both
  `3.0pl1-184ubuntu2`) because `apt-get install cron` failed (apt lists
  broken: noble-backports unsigned). `cron.service` is now enabled +
  active. The .debs were deleted from /tmp after install.
- No systemd service was created on this VM (cron + watchdog was enough).
- Survives this VM restarting: `cron.service` is enabled, and the first
  cron tick after boot (≤1 min) restarts the tunnel if it is down.

## 4. How to check / restart the tunnel

```bash
# Is the tunnel ssh alive on this VM?
pgrep -af "ssh -N -R 127.0.0.1:1809[2]"
# Is Azure listening on 18092?
ssh -i /home/hatch/.ssh/id_ed25519 -o UserKnownHostsFile=/home/hatch/.ssh/known_hosts \
  -o ProxyCommand="python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p" \
  azureuser@20.189.117.25 'ss -tln | grep 18092'
# Force an immediate watchdog check (instead of waiting for the next minute):
/home/hatch/workspace/luffy-call/live/tunnel-watchdog.sh
tail -5 /home/hatch/workspace/luffy-call/live/tunnel-watchdog.log
# Slow paths must stay 200:
curl -s -o /dev/null -w "%{http_code}\n" https://prateek-antseed.duckdns.org/luffy-call/health
# Live path: 502 = tunnel up but nothing listening on this VM :8092 yet;
# a WS handshake failure after the real server starts = check the server, then the tunnel.
curl -s -o /dev/null -w "%{http_code}\n" https://prateek-antseed.duckdns.org/luffy-call/live
```

## 5. Verification (2026-11-27, all through the public internet path)

Test tools (kept in this dir, temporary — not part of the live server):
`echo-server.py` (tiny WS echo server on 127.0.0.1:8092, needs
`websockets` — installed via `pip3 install --break-system-packages websockets==17.4`),
`wss-echo-test.py` (WSS client, Bearer token read from
`~/workspace/luffy-call/secret`, never printed).

- **Before the change**: `GET /luffy-call/health` → 200 (1.18 s),
  `GET /luffy-call/api/messages` (Bearer) → 200 (0.86 s).
- **After Caddy reload, no tunnel yet**: health 200, messages 200,
  `GET /luffy-call/live` → **502** (proves the new route hits 18092,
  not the slow server on 8091).
- **Echo test run 1** (tunnel up, echo server on 8092):
  handshake 1283 ms; text echo 5/5, RTT min/med/max **336/336/338 ms**;
  binary 16 KB echo RTT 687 ms; binary 64 KB echo RTT 997 ms. PASSED.
  Echo server logged `conn path=/` + Authorization header present.
- **Watchdog kill test**: killed tunnel ssh pid 10003 at 05:08:10 UTC;
  cron watchdog restarted it at 05:09:01 (new pid 10356) — **~51 s
  to recovery**, inside one cron minute.
- **Echo test run 2** (over the restarted tunnel): handshake 1684 ms;
  text echo 5/5, RTT **473/476/490 ms**; binary 16 KB 962 ms;
  64 KB 1450 ms. PASSED. (Run 2 was slower than run 1 throughout —
  network variance, not a config difference; both runs pass.)
- **After stopping the echo server**: tunnel ssh still alive (pid 10356),
  Azure `127.0.0.1:18092` still LISTENING, health 200, messages 200,
  `GET /luffy-call/live` → 502 (expected: nothing on 8092 yet).
- Slow `luffy-call` service was never restarted.

## 6. Notes / honest caveats for the live-server builder

- **RTT is ~340–490 ms for a small text frame** phone→Azure→tunnel→VM
  and back, measured twice. The design's Step 0 pass bar was RTT <300 ms;
  the relay alone is already at/over that, before any STT/LLM/TTS. First
  reply in <2 s is still plausible, but sub-second turns are not — the
  tunnel hop is the floor. If turns feel slow, this number is the first
  suspect, not the models.
- **Handshake is 1.3–1.7 s** (TLS + proxy + tunnel). That is once per
  call, not per turn — but the app should show "connecting…" honestly
  and reconnect fast on drop.
- The echo server is **stopped**. To re-test: `python3 echo-server.py`
  (from this dir, background it), then `python3 wss-echo-test.py`.
  Stop it before handing 8092 to the real server — only one process can
  bind 8092.
- If the real server binds a path other than `/`, it will 404 the
  stripped path — fix the server, not Caddy (or ask for the Caddy route
  to change to `handle` to preserve `/luffy-call/live`).
- The token is in `~/workspace/luffy-call/secret` (mode 600). Never print
  it, never put it in a URL, never send it through FreePi/DeepAI paths.
