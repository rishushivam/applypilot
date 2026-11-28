# Web app, phone access, Telegram and `applypilot run` (Phase 4)

`uv run applypilot run` starts, in one process: the web app, the worker, the daily scheduler, the Telegram bot and the
alert watchdog. One instance per data folder (a lock file); a second `run` refuses to start. The same process is
what `install-service` loads at boot.

## What you add to `.env` (I never read it; you paste)
| Key | How to get it |
|---|---|
| `WEB_PASSWORD_HASH` | `uv run applypilot web-password` (type a 12+ character password twice); paste the printed line, keep its quotes |
| `SESSION_SECRET` | `uv run applypilot gen-secret`; paste the printed line |
| `TELEGRAM_BOT_TOKEN` | in Telegram, talk to @BotFather: `/newbot`; it prints the token |
| `TELEGRAM_ALLOWED_CHAT_ID` | send any message to your new bot, then open `https://api.telegram.org/bot<token>/getUpdates` and copy `message.chat.id` (a number) |
`run` refuses to start without the first two. Without the Telegram pair the bot is simply off (it says so).

## Where it listens (local only)
The web app listens on `127.0.0.1` (and `::1`) only. Open it on the Mac at `http://localhost:8787` (`web.port`).
Binding to `0.0.0.0`, `::` or any LAN or public address is refused at startup (tested). The phone does not reach the web
app: it uses Telegram (long polling, outbound only: no tunnel, no open port) to approve or skip. Edits (answering a red
field) and Send are done on the Mac's web page. Telegram messages end with "To edit: open
http://localhost:<port>/review/<id> on the Mac." and never contain an address the phone cannot reach.

Cookies: `web.secure_cookies` is automatic. On a loopback-only app it is OFF, so login works on plain
`http://localhost` in every browser (Secure cookies are not stored over http by all of them). It turns ON only in the
optional https mode below (a `tailscale` bind or `web.allowed_hosts` set), or when you force `true` or `false`. The
cookie is always `HttpOnly` and `SameSite=Strict`.

## Rules the code enforces (each has a test)
- Bind addresses: loopback and `100.64.0.0/10` (Tailscale) only. `0.0.0.0`, `::`, LAN and public addresses make
  `run` refuse to start. The word `tailscale` means this Mac's address and is skipped if Tailscale is not running.
- Host header allow-list (loopback, the bind addresses, `web.allowed_hosts`): anything else gets 400 (DNS rebinding).
- One user: password checked with scrypt, constant time. Failed logins are rate limited (5 per 15 minutes per
  client, 20 overall), even the right password is refused while blocked.
- Session cookie: signed (HMAC-SHA256), expires (12 h), carries the CSRF token. Every POST needs the token (form
  field or `X-CSRF-Token`) and a same-host `Origin`. Open redirects after login are ignored.
- Responses: `Content-Security-Policy` (self only, no inline script), `X-Frame-Options: DENY`, `no-referrer`,
  `no-store` on every page that holds your data. HTML is escaped; the review page is built from the database only.
- Screenshots are served only from `data/applications/<job>/` by a strict file-name pattern (no path tricks).
- Links you add are checked like the CLI checks them (http/https, no private or loopback address) before they are
  queued; the worker checks again.
- Pause (`/settings`, `applypilot pause`, Telegram `/pause`) stops new links, fills and submits everywhere.
- Live sending needs `dry_run: false` in config.yaml AND `applypilot confirm-live` on the Mac AND, on the page, a
  ticked "this really sends it" box. The web app cannot change `dry_run` or the caps.

## Pages
`/` dashboard (review queue, attention list, worker and queue status, spend, last discovery) · `/discovery` preferences, companies and run health (see [discovery.md](discovery.md)) · `/jobs` scored jobs with filters and the reason for each match · `/links` add a link ·
`/jobs`, `/jobs/<id>` · `/review/<id>` field table with source and flag, screenshots, answer a field, Approve (disabled
while a required field is red), Un-approve, Skip, Dry run / Send · `/manual` retry or skip what needs you, or say whether an unconfirmed submit ("submitted_unconfirmed", also those recorded by the browser extension) was sent ·
`/settings` (read-only config, pause) · `/costs` · `/healthz` (no login: worker heartbeat age only).

## The worker and the queue
Actions that take time are rows in `tasks` (`apply`, `submit`, `discover`). The worker runs each as
`python -m applypilot <command>` in a child process, so the CLI's checks are the only path. Timeouts: apply 15 min,
submit 10 min, discover 1 h. `apply` and `discover` are retried with backoff after a timeout; a `submit` is never
retried, and a refused or unsupported link is a finished task. A worker that dies leaves its task `running`; at the next
start it is marked failed ("interrupted"), the job is parked as `needs_attention` (restart reconcile), and nothing is
re-run. The worker writes `data/heartbeat.json` every 10 s; the dashboard, `/healthz` and the watchdog read it.

## Telegram
Long polling only (no webhook, nothing exposed). Only `TELEGRAM_ALLOWED_CHAT_ID` is answered: any other chat gets no
reply and is logged as `telegram.reject` with a hash of the id. When a form is filled the package arrives as a
screenshot plus a message with the red and yellow fields and the hash, with **Approve** (only if nothing required is
red) and **Skip** buttons. A button carries the application id and the hash prefix: an old message cannot approve a
package that changed. Approving does not send it: sending is the Send button in the web app (or `submit`).
Commands: `/pending`, `/status`, `/pause`, `/resume`.

## Alerts (Telegram, once per start and once per recovery)
The worker heartbeat is older than `alerts.worker_stale_seconds` (180 s), or no discovery succeeded in
`alerts.discovery_max_age_hours` (30 h), or a discovery run failed. A failed apply or submit is also messaged.

## Optional, later: phone access over Tailscale (ON HOLD, off by default, not in any checklist)
Nothing here is needed. The code stays so it can be switched on later.
1. Install Tailscale on the Mac and on the phone, sign in to the same account.
2. On the Mac: `tailscale serve --bg 8787` (the port is `web.port`). Tailscale gives you
   `https://<mac-name>.<tailnet>.ts.net`, reachable only from your devices.
3. Put that host name in `config.yaml`: `web: {allowed_hosts: ["<mac-name>.<tailnet>.ts.net"]}`.
4. Open the URL on the phone, sign in, "Add to Home Screen" (it is a PWA).
The app itself still listens only on `127.0.0.1`; `tailscale serve` forwards to it. Cookies are `Secure`,
`HttpOnly`, `SameSite=Strict`, which is why https (the serve URL) is the way in from the phone.
Optional: `web.bind: ["127.0.0.1", "tailscale"]` also binds this Mac's `100.x` address (then use
`secure_cookies: false` and plain http, which is weaker; `serve` is better).

## Not verified (needs your keys)
The live Telegram connection (token, polling, a real photo upload, real button presses). Both are built against fakes: the allow-list, the package message, the buttons, the handlers and the queue
are tested; the network parts are thin glue.
