# Deploying without a laptop

A push to `main` runs `.github/workflows/deploy.yml`. The workflow opens one SSH connection to the server
with a key that can do a single thing: run `scripts/deploy.sh`, which pulls `main` and rebuilds the services
whose code changed. No session (local or cloud) needs an SSH key of its own: it only pushes.

Until the four secrets below exist, the workflow passes without deploying anything.

## One-time setup (about 5 minutes)

**1. Make a key pair for deploys only** (on any machine; do not reuse a personal key):

```bash
ssh-keygen -t ed25519 -N "" -C "github-actions-deploy" -f vela_deploy
```

This writes `vela_deploy` (private) and `vela_deploy.pub` (public).

**2. Allow that key on the server, limited to the deploy script.** Add one line to
`/root/.ssh/authorized_keys` on the server: the options below, a space, then the full content of
`vela_deploy.pub`.

```text
command="/root/edgeflow/scripts/deploy.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA... github-actions-deploy
```

With `command=...` the key cannot open a shell or run anything else: whatever the caller sends is passed to
the script as a request name and checked against a fixed list.

**3. Record the server's host key** (so the workflow refuses to talk to an impostor):

```bash
ssh-keyscan -t ed25519 <server address>
```

Compare the fingerprint with the one your own SSH client already trusts before using the output.

**4. Add four repository secrets** (GitHub → the repo → Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `DEPLOY_HOST` | the server address |
| `DEPLOY_USER` | `root` |
| `DEPLOY_SSH_KEY` | the whole content of the private file `vela_deploy` |
| `DEPLOY_KNOWN_HOSTS` | the line printed by step 3 |

**5. Delete the local key files** once the secret is saved, then test: GitHub → Actions → Deploy →
Run workflow → `status`. It prints the deployed commit and the containers and changes nothing.

## Using it

- **Normal case:** push to `main`. The run log shows what was rebuilt and ends with `deploy: done, <commit> is live`.
- **By hand from GitHub:** Actions → Deploy → Run workflow, and pick `auto`, `all`, `backend`, `radar`,
  `frontend`, `gate`, `status`, `quant-backfill` (no rebuild: fills the quant price store in the running backend,
  scores the model and writes the forecasts) or `quant-audit` (changes nothing: prints the audit of the stored
  daily bars and the scorecard with its per-ticker breakdown, `--no-record`; output lands in the public run log)
  or `radar-compare` (changes nothing: `python -m radar.source_compare` in the running radar container, the
  MarketData-vs-Yahoo option quote report of the source study; tickers and aggregate numbers only, public log)
  or `radar-probe` (writes nothing, spends a few MarketData credits, under 200: `python -m radar.marketdata_probe`
  in the running radar container, two cached reads and one small live read per ticker that show whether a cached
  answer's `updated` is the snapshot's time or the time it was served; tickers, times and numbers only, never the
  token; `backend/radar/CLAUDE.md`).
- **`signal-report`** changes nothing: `python -m services.signal_report` in the running backend container (SELECTs
  only in a read-only session, 60 s statement timeout, niced, stops itself at 10 min). It prints whether the
  recommendation signals, news sentiment first, beat the other names of the same day on SPY-adjusted forward
  returns, plus the exploratory sentiment variants; signal names, tickers and aggregates only (public log).
  `backend/services/CLAUDE.md` § Outcome Scoring.
- **The news event study** (`docs/news-event-study.md`, the pre-registration; read-only for production, writes only
  `news-event-study/` on the radar backup volume, which the backend mounts too):
  - `news-event-plan` changes nothing and calls no model: `python -m services.news_event_study plan` in the
    running backend container. Prints the article-ticker pairs after the filters and de-duplication, the token
    and cost estimate with the prices assumed (verify them on the provider's pricing page), the caps, whether
    `ANTHROPIC_API_KEY` is present (yes / no) and whether a start would be refused. Counts only, public log.
  - **Spend needs approval in code:** `APPROVED_MAX_DOLLARS` in `backend/services/news_event_study.py` (0 = no
    spend) is the owner's approval after reading the plan: $25 on 2026-12-22, for an estimate of $9 to $18. A
    change is a commit; pushing it rebuilds the backend like any backend change.
  - `news-event-study` runs the preflight (refused without the key, while a run is going, without approval or
    beyond the caps), then starts `classify` **detached** in the backend container (`docker compose exec -d`,
    `nice -n 19`, one request at a time, at most 40 a minute, paused on weekdays 09:30-10:50 and 16:10-17:25 ET
    while the pipeline phases run) and returns after one status print. Spend is counted from the API's usage
    numbers across resumes and stops at the cap.
  - `news-event-report` changes nothing: status, then once classification has finished the pre-registered
    verdicts (aggregates only, never article text).
  - **A deploy that recreates the backend container stops a running classification.** The labels survive on the
    volume (one line per article-ticker pair, written as each request returns): status says "interrupted", and
    `news-event-study` resumes without resending anything already labelled.
  - `news-label-audit` checks the accuracy of those labels (`services/news_label_audit.py`): detached, resumable, at
    most $5 (`AUDIT_MAX_DOLLARS`), labels to `news-label-audit/` on the same volume. `news-label-report` changes
    nothing and prints its counts. `scripts/news-judge.sh`, by hand on the server, lets the owner read 30 articles
    blind; it is the only part that shows article text.
  - `news-link-retest` changes nothing and calls no model: `python -m services.news_link_retest`, the news sentiment
    signal of the last 180 days with corrected article links, against forward returns. Aggregates only.
  - `finbert-review` changes nothing and calls no model: `python -m services.finbert_review`, FinBERT's stored scores
    against the labels above. Counts only.
  - `score-review` changes nothing and calls no model: `python -m services.score_review`, whether the recommendation
    score and each signal family rank stocks, plus four news tests. Aggregates only.
  - `score-v2-report` changes nothing: `python -m services.score_v2`, the new score's test on recommendations dated
    after 2026-12-24 (`docs/score-v2-test.md`). Progress only until 60 rec dates have finished (about 1 April 2027).
  - `cheap-options-test` changes nothing: `python -m quant.cheap_test`, whether buying the options the Volatility page
    calls cheap made money (model prices over the `iv_daily` history, real quotes from the chain snapshots).
  - `contract-audit` changes nothing: `python -m services.contract_audit`, whether the option contracts attached to
    recommendations are tradable, fairly priced and worth buying.
  - `contract-replay` starts `python -m services.contract_replay run` **detached** in the backend container: it downloads
    past option prices for the recommendations' contracts (MarketData credits, hard limit in the code), to files on the
    radar backup volume, never the database. Outside market hours only; starting it again resumes, also after a deploy.
  - `contract-replay-report` changes nothing: the download's progress, then its results. Aggregates only.
  - `daytrade-test` changes nothing and downloads nothing: `python -m services.daytrade_study`, whether any of seven
    same-day setups makes money with options after spread and commission (the phase study's stored 1-minute bars).
  - `monthly-study` starts `python -m services.monthly_study run` **detached** in the backend container, like `contract-replay`:
    nine years of monthly option prices on 60 names (MarketData credits, hard limit in the code), files on the backup volume.
  - `monthly-study-report` changes nothing: the download's progress, then its results. Aggregates only.
  - `source-audit` changes nothing: `python -m services.source_audit`, whether earnings dates, ratings, insider trades,
    prices and implied vol are right, complete and on time (stored rows, and ~40 names asked live).
  - `ops-audit` changes nothing: `python -m services.ops_audit`, whether scheduled jobs and radar scans run on time,
    whether alerts arrive, and how full and fast the server is. Counts, times and sizes only.
  - `earnings-data-check` changes nothing: `python -m services.earnings_data_check`, whether the FMP plan's past report
    dates, expected EPS and delisted companies are good enough to test the drift after earnings surprises.
  - `earnings-drift` starts `python -m services.earnings_drift_study run` **detached** in the backend container: past report
    dates and share prices from FMP (about 1,600 requests, no extra cost), files on the backup volume.
  - `earnings-drift-report` changes nothing: the download's progress, then its results. Aggregates only.
  - `slow-rules` changes nothing: `python -m services.slow_rules_study`, monthly trend and momentum rules on funds and stocks
    against holding index funds (needs the finished `earnings-drift` files; asks Yahoo for 15 price histories).
- **The radar phase study** (`backend/radar/docs/phase-study.md`, read-only for production):
  - `radar-phase-study` starts `python -m radar.tools.phase_study auto` **detached** in the running radar container
    (`docker compose exec -d`, without `DATABASE_URL`, single-threaded, niced) and returns after one status print.
    It downloads FMP 1-minute history for the radar universe (about 17,300 requests at 3 a second: ~1 h 40 min),
    then replays the engine on five grid offsets (minutes). It writes only its cache, `phase-study/` on the radar
    backup volume. It is refused from 09:20 to 16:15 ET on trading days (production shares the FMP key and the
    radar scans then), while it already runs, and without `FMP_API_KEY`; a run reaching 09:20 pauses itself.
  - `radar-phase-report` changes nothing: the study's state, progress and last log lines, and once it has
    finished, the pre-registered report (tickers and aggregates only, public log). Run it once in a while, not in
    a loop.
  - **A deploy that recreates the radar container stops a running study.** The cache survives on the volume:
    status then says "interrupted", and `radar-phase-study` resumes (finished fetch windows and replayed offsets are
    kept; the window in progress is fetched again).
- **By hand on the server:** `scripts/deploy.sh [request]`.

What `auto` rebuilds: `backend/` changes → `backend` and `radar` (one image); `frontend/` changes →
`frontend`; `gate/` → the password gate; `docker-compose.yml` → all of them; anything else, and any `.md` file wherever it lives → nothing.

## Server `.env`

`/root/edgeflow/.env` is not in git and must hold `POSTGRES_PASSWORD` and `JWT_HS256_SECRET` (plus the API keys). `docker-compose.yml`
takes the database password from it; without it `docker compose` stops with
`required variable POSTGRES_PASSWORD is missing a value` and the running containers are left as they are.
`JWT_HS256_SECRET` signs login tokens: generate it with `openssl rand -hex 32`; replacing it only signs
everyone out (tokens last an hour).

**MarketData (optional, the radar's real-time option chains):** add `MARKETDATA_TOKEN=<token>` to `.env`, then
run the `radar` request (`scripts/deploy.sh radar`): `up -d` recreates the container because its environment
changed (`docker compose restart` would keep the old environment). Removing the line and doing the same switches
back to Yahoo. Use the token from this server only: a request from another IP address blocks the account for
5 minutes. Check it in Scanner health on the radar page ("Option quotes", "MarketData credits").

## Database backups

The compose service `db-backup` (`scripts/db-backup.sh`, postgres image) writes one verified `pg_dump` a day at 04:30 ET to
the `db_backups` volume, and one before every deploy that carries a migration (no backup, no migration). It keeps the
newest 7 and the newest of each of the last 4 weeks. The dashboard's status light says "BACKUP LATE" after 30 hours
without one.
- `db-backup-status` changes nothing (ages, sizes, free disk); `db-backup-test` restores the newest backup into a throwaway
  PostgreSQL inside the backup container and counts its rows.
- **They are on the server's own disk.** They cover a bad migration, a wrong delete or a damaged table, not the loss of the
  server: that needs Hetzner's own Backups option (Cloud Console, the server, Backups) or a copy elsewhere.
- **Restore** (by hand; replaces the whole database). Stop the writers, restore into a new database, then swap:
  ```bash
  cd /root/edgeflow && docker compose stop backend radar
  docker compose exec db-backup ls -lh /backups/db
  docker compose exec db-backup createdb edgeflow_restored
  docker compose exec db-backup pg_restore --exit-on-error --no-owner -d edgeflow_restored /backups/db/<file>
  docker compose exec db psql -U edgeflow -d postgres -c 'ALTER DATABASE edgeflow RENAME TO edgeflow_old' -c 'ALTER DATABASE edgeflow_restored RENAME TO edgeflow'
  docker compose start backend radar
  ```
  Keep `edgeflow_old` until the site is checked.

## Password gate

The `gate` service (Caddy, `gate/Caddyfile`) serves the whole site over HTTPS behind one username and
password (HTTP basic auth). It forwards everything to the frontend, whose nginx passes `/api` to the backend.
It is a compose profile, so it only runs where `.env` enables it:

```text
COMPOSE_PROFILES=gate
SITE_ADDRESS=<host name of the site, no http://>
```

- **Host name:** a name that resolves to the server, with ports 80 and 443 open (Caddy needs both to get
  its certificate). Without a domain, `<the server address with dashes>.sslip.io` works.
- **Login:** `scripts/gate-user.sh <username>` asks for the password, stores only its bcrypt hash in
  `gate/users.caddy` (not in git) and restarts the gate. Run it again to change the login.
- **Nothing else is public:** `docker-compose.yml` publishes the frontend (3000) and backend (8000) on
  127.0.0.1 only, so the gate cannot be bypassed. Docker's published ports ignore `ufw`, which is why the
  binding, not a firewall rule, closes them. On the server itself `curl http://localhost:8000/...` still works.
- **No login file, no site:** Caddy refuses to start without `gate/users.caddy`.
- **Deploys:** `scripts/deploy.sh gate` restarts it; `all`, and `auto` when `gate/` or `docker-compose.yml`
  changed, do too, then check that `https://<SITE_ADDRESS>/` asks for the password.
- **The app's own login page does not work behind the gate:** a browser sends either the gate's
  credentials or the app's token, not both, and the gate drops the header before the backend. Fine while
  `LEGACY_MODE` is on; real accounts (`backend/auth/CLAUDE.md`) replace the gate, they do not sit behind it.

### Rotating the database password

Postgres only reads `POSTGRES_PASSWORD` when the data volume is first created, so a rotation changes it in
two places: inside the database, then in `.env`. On the server, in `/root/edgeflow`:

```bash
NEW=$(openssl rand -hex 24)
```

```bash
docker compose exec -T db psql -U edgeflow -d edgeflow -v ON_ERROR_STOP=1 -c "ALTER USER edgeflow PASSWORD '$NEW'"
```

```bash
cp .env .env.bak && chmod 600 .env .env.bak && sed -i '/^POSTGRES_PASSWORD=/d' .env && echo "POSTGRES_PASSWORD=$NEW" >> .env
```

```bash
docker compose up -d backend radar && unset NEW
```

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/api/radar/health
```

Between the `ALTER USER` and the restart, open connections keep working and new ones fail, so run the steps
back to back (outside market hours: the `radar` worker restarts, and `db` is recreated for a few seconds
because its environment changed; the data volume is untouched). Delete `.env.bak` once the health check
answers. Hex passwords are URL-safe, which the `DATABASE_URL` built in `docker-compose.yml` needs.

## When it fails

- **"cannot reach the API" in the browser after a backend-only deploy:** the frontend's nginx was still proxying
  to the address the old backend container had (2026-12-18). Its `/api` location now looks `backend` up on each
  request, and the deploy checks `http://localhost:3000/api/radar/health` and restarts the frontend once if the
  API does not answer through it. By hand: `docker compose restart frontend`.
- **A frontend-only deploy restarted the backend** (2026-12-18): the frontend depends on the backend, so
  `up --build frontend` rebuilt the backend image as well. The script now passes `--no-deps` when only the
  frontend is rebuilt. By hand, use `docker compose up -d --build --no-deps frontend`.

- **"untracked working tree files would be overwritten":** a stray file sits where a new tracked file
  should go (typically an empty stub left by `docker compose run -v <file>:/app/...`). Delete it on the
  server and run the workflow again.
- **"required variable POSTGRES_PASSWORD (or JWT_HS256_SECRET) is missing a value":** add it to the server's `.env` (above).
- **"the password gate does not ask for a password":** the run prints the gate's last log lines. A
  certificate error means the host name does not point to the server or port 80/443 is closed; "File to
  import not found" means `scripts/gate-user.sh` was never run.
- **"the backend does not answer":** the containers were rebuilt but the API is not up after 3 minutes.
  `docker compose logs --tail=200 backend` on the server shows why (a failed migration is the usual cause).
- **Deploys during market hours** restart the `radar` worker. It resumes from its stored state; the scan
  in progress is lost and the next one runs on schedule.

## Cloud sessions

A Claude Code cloud session on this repo needs, in its environment:

- **Setup:** `pip install -r backend/requirements.txt` and `npm ci --prefix frontend`. The requirements
  include `torch` and `transformers` (FinBERT), which are large; the radar code and its tests do not need them.
- **Checks:** `cd backend && python -m pytest tests/radar -q` (about 5 minutes) and
  `npx tsc --noEmit -p frontend`.
- **Secrets:** only what the task needs (for example `FMP_API_KEY` for live data experiments), stored as
  environment secrets. Nothing secret belongs in the repo: it is public.
- **No server access:** deploy by pushing to `main`; read production through the app's own API.
