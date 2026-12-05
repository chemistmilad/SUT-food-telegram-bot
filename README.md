# Sharif Food Checker

Checks the Sharif dining reservation page for **every dining hall (سلف)** and
notifies you in Persian as soon as that hall's next-week lunch plan is
published. Notifications go to **ntfy** and to a **Telegram bot**.

The checker only navigates to the next week (`method:showNextWeek`). It never
submits a reservation or save action.

## How it works

- **Dining halls are fetched once.** The `selectedSelfDefIdCombo` options are
  saved to `data/selfs.json` on first use and reused afterwards (they are
  stable per user). Re-fetch them with `--refresh-selfs` or `/refresh`.
- **Weekly schedule.** Each hall is checked from **Monday 21:00 Tehran time**
  until its plan is published. Once a hall is notified it is not checked again
  until the next Monday 21:00. When every hall is done, the loop sleeps until
  the next Monday 21:00.
- **Notification format** (title / body):

  ```
  برنامه هفته بعد "کلانا" بارگذاری شد!
  16 آذر - 22:30
  ```

  The body is the send time in the Jalali calendar, Tehran time (UTC+03:30).

- **Per-user targeting.** When a hall's plan is published, only users who
  selected that hall in `/selfs` are notified (ntfy still gets every hall).
  Users redeem an invite code from the panel, and blocked users are skipped.

## Architecture

```
Incoming:   Telegram -> public HTTPS (own domain or ngrok) -> Python webhook (127.0.0.1:8080)
Outgoing:   Python Telegram client -> SOCKS5 proxy (127.0.0.1:10808) -> Telegram API
Direct:     Food checker -> Sharif dining website
Direct:     Food checker -> ntfy
```

- **One image, two/three services.** `bot` (webhook + watcher), an optional
  `ngrok` tunnel, and an optional `food-checker` profile.
- **Host networking.** `bot` and `ngrok` use `network_mode: host` so they can
  reach the host's loopback SOCKS5 proxy without publishing it. The webhook
  server binds to `127.0.0.1:8080`; ngrok or your own reverse proxy forwards
  the public domain to it.
- **ngrok is optional.** It lives in the `ngrok` Compose profile and is only
  started when `NGROK_DOMAIN` is set. With your own domain in
  `WEBHOOK_BASE_URL`, `./start.sh` does not pull or run the ngrok image.
- **One shared watcher.** Only the `bot` service runs the polling loop.
- **Privilege drop happens before gunicorn.** `entrypoint.py` runs migrations
  as root, chowns `/data`, then drops to the volume owner (or
  `APP_UID`/`APP_GID`) before `exec`-ing gunicorn. Dropping inside the WSGI
  worker would make gunicorn's heartbeat `os.utime` fail with `EPERM`.

### Modules

| Module | Responsibility |
|---|---|
| `config.py` | every environment read; the only place `.env` is loaded |
| `timeutil.py` | Tehran time and Jalali calendar formatting |
| `cycle.py` | weekly cycle bounds and one check cycle |
| `parser.py` | lunch-grid parsing (`has_lunch`) |
| `state.py` | `DATA_DIR`, instance lock, state/selfs/session JSON IO |
| `dining_auth.py` | login/session and reservation-page requests |
| `watcher.py` | the polling loop |
| `notify.py` | ntfy + Telegram delivery |
| `telegram_api.py` | Telegram Bot API client |
| `bot.py` | Telegram command/callback dispatcher and bot runtime |
| `panel_project/` | Django settings, URLs and WSGI entry point |
| `panel/` | Django app: models, admin views, templates, delivery services |
| `foodPlanChecker.py` | CLI entry point (`--once`, `--reset-state`, …) |

## Django panel + Telegram webhook

`panel_project` is a single-process Django application that serves the admin
panel, the Telegram webhook and `/healthz` from the same public domain:

- `POST /telegram/webhook` validates `X-Telegram-Bot-Api-Secret-Token` with a
  constant-time comparison, drops duplicate `update_id`s, and hands updates to
  a bounded 4-worker pool (answering `503` when saturated so Telegram retries);
- `GET /healthz` reports watcher freshness for Docker;
- `/` and the panel routes are protected by HTTP Basic Auth validated against
  `PANEL_USERNAME` / `PANEL_PASSWORD`;
- the weekly watcher runs in-process, so panel actions and bot commands share
  one `DiningAuth` session and one `flock` on `/data/.lock`;
- `allowed_updates` covers `message`, `callback_query` and `poll_answer`.

### Admin panel

| View | What it does |
|---|---|
| **Users** | Search/filter every registered user, see their Jalali join date, invite code and subscribed halls; block or unblock them. |
| **Invite Codes** | Create auto-generated or custom codes with a max-use count and expiry; track usage and delete old codes (users keep their history). |
| **Proxy & Bot** | Toggle the Telegram proxy and edit its URL at runtime; save + test the connection without restarting containers. |
| **Polls** | Publish non-anonymous Telegram polls (2–10 options, optional multi-select) and inspect per-option bars plus a per-user voter table. |
| **Notices** | Broadcast a title + body to every active user and see delivered/targeted/failed counts. |

### Bot commands

Owner (`TELEGRAM_OWNER_ID`):

| Command | Action |
|---|---|
| `/status` | current cycle, watcher state, halls announced |
| `/check` | check every hall once and reply with a summary |
| `/start_watch` | start the automatic weekly watcher |
| `/stop_watch` | stop the automatic weekly watcher |
| `/reset` | clear the state and start a fresh cycle |
| `/refresh` | re-fetch the dining-hall list |
| `/test` | send a test Telegram message |
| `/selfs` | choose which halls the owner is notified about |
| `/halls` | list the cached dining halls |
| `/help` | show the command list |

Invited users:

| Command | Action |
|---|---|
| `/start` | start onboarding (asks for an invite code if needed) |
| `/start CODE` | redeem an invite code in one step |
| `/selfs` | toggle subscribed dining halls with inline buttons |
| `/halls` | list the cached dining halls |
| `/help` | show the user command list |

## Telegram transport (SOCKS5)

All Telegram API calls go through `telegram_api.py`, which uses `requests`
with PySocks:

- `TELEGRAM_PROXY_URL` (e.g. `socks5h://127.0.0.1:10808`) is applied to every
  request; `socks5h` resolves DNS on the proxy side.
- `session.trust_env = False`, so `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` are
  ignored — the only proxy used is the configured one.
- A configured proxy is **never bypassed**: if it fails, the call fails.
- HTTP 429 is retried after `retry_after`; transport errors are retried only
  for idempotent methods. `sendMessage` is **not** retried on timeouts to avoid
  duplicate notifications.
- Tokens and proxy credentials are never logged.
- Transport errors are raised `from None`, so the token-bearing request URL
  cannot appear in a chained traceback. In addition, a `logging.Filter`
  attached to the module logger and the root handlers redacts
  `bot<id>:<secret>` patterns from messages, arguments and tracebacks.
- The webhook handler sets a 10-second socket `timeout`, so a stalled client
  connection is closed instead of pinning a handler thread.
- One `requests.Session` is reused per thread (`threading.local`) with
  `trust_env = False` and explicit proxies, keeping the connection pool warm;
  `close_sessions()` closes them on shutdown.

Sharif dining requests and ntfy requests are unaffected and stay direct.

### ngrok outbound proxy

The ngrok agent also supports an outbound proxy (`agent.proxy_url`), which is
useful when ngrok rejects your host IP. Compose sets `NGROK_PROXY_URL` from
`TELEGRAM_PROXY_URL` by default, so ngrok uses the same SOCKS5 proxy as the
bot. Set `NGROK_PROXY_URL` explicitly in `.env` to use a different proxy.

Use `socks5://` (the compose entrypoint rewrites `socks5h://` to `socks5://`,
because ngrok does not understand the curl-style `socks5h` scheme).


## Deployment (Linux + Docker Compose)

### 1. Choose the public HTTPS endpoint

Pick **one** of the two options below.

#### Option A - your own domain (no ngrok)

Point a DNS record (e.g. `bot.example.com`) at the VPS and put a reverse proxy
in front of the local webhook, for example Caddy:

```caddyfile
bot.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Caddy obtains the TLS certificate automatically. nginx + certbot works too.
Then set `WEBHOOK_BASE_URL=https://bot.example.com` and leave `NGROK_DOMAIN`
and `NGROK_AUTHTOKEN` empty. `./start.sh` will not pull or start the ngrok
container in this mode.

#### Option B - ngrok static domain

1. Sign in at <https://dashboard.ngrok.com>.
2. **Domains** → *Create a domain* (free plan gives one static domain, e.g.
   `my-bot.ngrok-free.dev`). Copy the host **without** `https://`.
3. **Getting Started** → *Your Authtoken* → copy the token.

### 2. Configure `.env`

```sh
cp .env.example .env
```

Fill in (at minimum):

```dotenv
DINING_USERNAME=...
DINING_PASSWORD=...

TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_OWNER_ID=123456789
TELEGRAM_WEBHOOK_SECRET=

# Option A - own domain (no ngrok):
WEBHOOK_BASE_URL=https://bot.example.com
NGROK_DOMAIN=
NGROK_AUTHTOKEN=

# Option B - ngrok:
# NGROK_DOMAIN=my-bot.ngrok-free.dev
# NGROK_AUTHTOKEN=2abc...your-ngrok-token
# WEBHOOK_BASE_URL=https://my-bot.ngrok-free.dev

TELEGRAM_PROXY_URL=socks5h://127.0.0.1:10808

# Admin panel (HTTP Basic Auth on your public domain)
PANEL_USERNAME=admin
PANEL_PASSWORD=a-strong-password
```

Generate the webhook secret with `openssl rand -hex 32` and paste the result
into `TELEGRAM_WEBHOOK_SECRET`.

Generate the panel password with `openssl rand -base64 24`. If
`DJANGO_SECRET_KEY` is left empty, a random key is generated once and stored in
`DATA_DIR/.django_secret`.

With ngrok, `WEBHOOK_BASE_URL` **must** be `https://` + the same host as
`NGROK_DOMAIN`; the bot refuses to start if they disagree. With your own
domain, leave `NGROK_DOMAIN` empty and `WEBHOOK_BASE_URL` may be any host.

`.env` is git-ignored; never commit it.

### 3. Start the host SOCKS5 proxy

The bot expects a SOCKS5 listener on `127.0.0.1:10808`. For example with
`v2rayA`/`xray`/`sing-box`, point the inbound at `127.0.0.1:10808`. Verify:

```sh
ss -ltnp | grep 10808
```

### 4. Build and start

```sh
mkdir -p data
chmod +x start.sh
./start.sh --build
docker compose ps
```

`start.sh` starts the `ngrok` profile only when `NGROK_DOMAIN` is set. In
own-domain mode it also removes any leftover ngrok container. The equivalent
manual commands are:

```sh
# own domain: no ngrok image is pulled or started
docker compose up -d --build

# ngrok mode
docker compose --profile ngrok up -d --build
```

### 5. Verify SOCKS5 connectivity from inside the container

```sh
docker compose exec bot python -c "import os;print(os.environ.get('TELEGRAM_PROXY_URL'))"
docker compose exec bot python - <<'PY'
import requests
p = {"http": "socks5h://127.0.0.1:10808", "https": "socks5h://127.0.0.1:10808"}
r = requests.get("https://api.telegram.org", proxies=p, timeout=15)
print("via proxy:", r.status_code)
PY
```

### 6. Test `/healthz` locally and publicly

```sh
curl -s http://127.0.0.1:8080/healthz
curl -s https://bot.example.com/healthz   # or https://<NGROK_DOMAIN>/healthz
```

### 7. Check webhook registration

```sh
docker compose exec bot python - <<'PY'
import telegram_api, json
print(json.dumps(telegram_api.get_webhook_info(), indent=2))
PY
```

`url` must be `https://<WEBHOOK_BASE_URL host>/telegram/webhook` and
`last_error_message` should be empty. Then send `/status` to your bot in
Telegram.

### 8. Logs

```sh
docker compose logs -f bot
docker compose --profile ngrok logs -f ngrok   # only in ngrok mode
```

### 9. Restart / stop

```sh
docker compose restart bot
docker compose down
```

When switching from ngrok to your own domain, run `./start.sh` (it removes the
ngrok container) or manually `docker compose --profile ngrok rm -sf ngrok`.

## Operations

### Weekly cycle

The cycle is **automatic**: it restarts every Monday at 21:00 Tehran time.
`data/state.json` holds the current cycle key and the halls already notified.

To force a fresh cycle immediately:

```sh
docker compose run --rm bot python foodPlanChecker.py --reset-state
```

…or send `/reset` to the bot.

### Standalone checker (no Telegram)

```sh
docker compose --profile checker up -d food-checker
```

### One-shot mode

```sh
docker compose run --rm bot python foodPlanChecker.py --once
```

### Health

- **bot**: `GET /healthz` returns 200 only when the watcher thread is alive
  (unless it was deliberately stopped with `/stop_watch`) and the last
  non-error cycle is younger than `HEALTH_MAX_LAST_OK_AGE` seconds (default
  `604800` = one week, because the loop may sleep until Monday). The JSON body
  includes `watcher_running`, `last_ok_age_seconds` and `webhook_registered`;
  an unhealthy bot answers HTTP 503.
- **food-checker**: the loop touches `data/last_ok` after every non-error
  check. Because the loop may legitimately sleep until the next Monday, that
  healthcheck allows a one-week freshness window.

## Troubleshooting

| Symptom | Check |
|---|---|
| `proxy connection failed` in logs | Is the SOCKS5 proxy listening on `127.0.0.1:10808`? `ss -ltnp \| grep 10808`. The bot never falls back to a direct connection. |
| `Could not reach Telegram` at startup | Verify the proxy works (step 5) and `TELEGRAM_PROXY_URL` uses `socks5h://`. |
| ngrok exits immediately | `NGROK_DOMAIN`/`NGROK_AUTHTOKEN` empty or wrong; see `docker compose logs ngrok`. |
| ngrok `ERR_NGROK_8012` (agent not connected) | The tunnel is down; the bot keeps retrying webhook registration in the background. Restart `ngrok` once it reconnects. |
| Telegram `last_error_message: connection refused` | The webhook server is not up or bound elsewhere. Check `WEBHOOK_HOST`/`WEBHOOK_PORT` and `curl http://127.0.0.1:8080/healthz`. |
| `address already in use` on 8080 | Another process owns the port: `ss -ltnp \| grep 8080`, then change `WEBHOOK_PORT` (and restart both `bot` and `ngrok`). |
| `Another instance is already running` at startup | Both the `bot` service and the `food-checker` profile are running (or two containers share `/data`). Run only one: stop the extra service or `docker compose --profile checker down`. |
| `NGROK_DOMAIN`/`WEBHOOK_BASE_URL` mismatch | Startup fails with an explicit error; make the hosts identical. |
| `Configuration error: TELEGRAM_WEBHOOK_SECRET must be set` | Set `TELEGRAM_WEBHOOK_SECRET` (or `ALLOW_INSECURE_WEBHOOK=1` for local experiments only). |
| `permission denied` writing `/data` | The container fixes ownership automatically; ensure `./data` exists and is not on a filesystem that forbids `chown` (e.g. some NFS mounts). |
| Bot silent for a user | They must redeem a valid invite code first; check they are not **Blocked** in the panel. |
| Panel returns 503 | `PANEL_PASSWORD` is empty in `.env`. |
| Panel returns 401 repeatedly | Wrong `PANEL_USERNAME`/`PANEL_PASSWORD`; the browser caches Basic Auth, so close the tab or use a private window after changing them. |

## Network isolation trade-offs (Linux only)

- `network_mode: host` means the containers share the host's network stack.
  They can reach `127.0.0.1:10808`, but they also see every host interface.
  Nothing new is exposed publicly: the webhook binds to `127.0.0.1` and the
  proxy stays loopback-only.
- Host networking is **Linux-only**; on Docker Desktop (macOS/Windows) it does
  not work as expected.
- Because host networking is used, `ports:` and `networks:` are not set. Port
  collisions with other host services are possible — change `WEBHOOK_PORT` if
  needed.

## Validation

```sh
DATA_DIR=./data .venv/bin/python manage.py check
DATA_DIR=./data .venv/bin/python manage.py migrate --noinput
```

Docker Compose is validated with:

```sh
docker compose config --quiet
```

### Local run (without Docker)

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
DATA_DIR=./data .venv/bin/python foodPlanChecker.py --once

# run the panel + webhook locally (needs a public HTTPS tunnel, see above)
# this applies migrations and starts Django's threaded server on WEBHOOK_PORT
DATA_DIR=./data .venv/bin/python bot.py
```

`DATA_DIR` defaults to `/data`; override it when running outside the
container.

## Assumptions / notes

- **Owner vs invited users.** `TELEGRAM_OWNER_ID` keeps the operational
  commands. Everyone else must redeem an invite code from the panel, after
  which they can pick dining halls with `/selfs`. Blocked users get no replies
  and no notifications.
- **Proxy is panel-owned.** `TELEGRAM_PROXY_URL` only seeds the panel's
  `BotSettings` row the first time the database is created; afterwards the
  value saved in the panel is used for every Telegram call.
- **The webhook secret is required for a public deployment.** When
  `WEBHOOK_BASE_URL` is set, an empty `TELEGRAM_WEBHOOK_SECRET` is a fatal
  configuration error and the bot refuses to start. Generate one with
  `openssl rand -hex 32`. `ALLOW_INSECURE_WEBHOOK=1` is an explicit opt-out
  that accepts unauthenticated webhook calls (local experiments only).
- **One watcher at a time.** The bot owns the loop. Run either the `bot`
  service or the `food-checker` profile, not both, so they don't check the
  same halls twice. As a hard guard, both take an exclusive `flock` on
  `/data/.lock` at startup and exit with a clear error when it is already
  held. Short-lived CLI commands (`--once`, `--reset-state`, …) skip the lock.
- **Shared session, one lock.** `DiningAuth` serialises every use of its
  `requests.Session` (requests, `login`, `get_csrf_token`) behind a re-entrant
  lock, and a re-login is double-checked so only one thread logs in.
  `state.json` reads/writes/resets go through one module-level lock shared by
  the watcher and the bot's command workers.
- **Webhook backpressure.** The handler queues an update *before* answering
  `200`; when the 4-worker pool is saturated it answers `503` so Telegram
  retries, and the `update_id` is only marked as seen after the update was
  accepted.
- **Container hardening.** Every compose service sets
  `security_opt: ["no-new-privileges:true"]`. The ngrok service receives only
  `NGROK_AUTHTOKEN`, `NGROK_DOMAIN` and `WEBHOOK_PORT` (no `env_file`, so the
  dining credentials and bot token never reach it), and its image is pinned to
  a specific release tag instead of `latest`.
- **Dependencies.** The bot's HTTP server uses only the standard library.
  Runtime dependencies are `requests[socks]` (with PySocks for SOCKS5),
  `beautifulsoup4` for HTML parsing and `python-dotenv` for loading `.env`.
- **No fixed uid.** The container starts as root, fixes ownership of `/data`
  (keeping the volume's existing owner, or `APP_UID`/`APP_GID` when it is
  root-owned), then drops to that non-root uid via `setuid`. This is why the
  image works on any machine without matching a host uid. Run the container
  without `user:` overrides so it can perform this step. On a host run the
  process is already non-root and the step is a no-op.
- Tehran is treated as a fixed UTC+03:30 offset (Iran no longer observes DST).
- Persian titles are sent as RFC 2047-encoded `Title` headers, the encoding
  ntfy documents for non-ASCII headers. Titles are joined onto a single line
  because `requests` rejects header values containing line breaks.
- Dining-hall display names keep the original text (including ZWNJ) with only
  the trailing ` - <id>` removed.
- The 3-strikes login-failure notification and the prolonged-error notification
  use priority `3`.
- `ntfy` priority values are normalized to the 1-5 range; the function default
  `"default"` maps to `3`.
- `NTFY_URL` is the ntfy **base** URL (e.g. `https://ntfy.sh`), never a topic
  path: the endpoint used is `<NTFY_URL>/<NTFY_TOPIC>`.
- Login-failure, repeated-error and recovered alerts are sent through
  `notify.broadcast`, which fans out to ntfy and Telegram and logs the
  channels that failed.
- The debug dump is written to `/data/debug_next_week.html` (not beside the
  script) so the non-root container user can write it.
- Session cookies are stored in `/data/session.json` with mode `0600`. The
  password is never written to disk or logs.
- The 3-strikes login cooldown is kept in memory, so it resets when the
  container restarts. Restart only after fixing the credentials.
- `notify.send` retries up to 3 times with short backoff (interruptible via
  `stop_event`) and never raises.
- The loop re-reads `/data/state.json` and `/data/selfs.json` every cycle, so
  `--reset-state` and `--refresh-selfs` take effect without a restart.
- If **no** channel accepts a "published" notification, that hall is not
  marked as notified and the announcement is retried on the next check. A
  partial success (one channel delivered) still marks the hall.
- `POLL_INTERVAL` (default `30` seconds) is the base delay between normal poll
  cycles (one dining hall per cycle), with up to ±5 s of jitter. It is not a
  per-hall schedule: transient errors use an exponential backoff (30 s → 300 s)
  instead, and once every hall is announced the loop sleeps until the next
  Monday 21:00.
- **ngrok configuration.** The `ngrok` service writes a v3 config file at
  container start (`url: https://$NGROK_DOMAIN`, upstream
  `http://127.0.0.1:$WEBHOOK_PORT`) instead of relying on CLI flags, so the
  static domain and upstream are unambiguous across agent versions.
- **Webhook registration retries.** On startup the bot registers the webhook
  in a background thread with exponential backoff (15s → 5min). A temporary
  ngrok or proxy outage does not restart the watcher.

