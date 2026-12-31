# CLAUDE.md

Top-level guidance for this repo. Topic-specific detail lives in nested `CLAUDE.md` files (auto-loaded when working in those subdirectories).

## Project Overview

EdgeFlow is an automated daily analyst-rating-to-options-trade recommendation engine. It monitors analyst upgrades/downgrades, earnings catalysts, market news, and options flow data to generate actionable trade recommendations with strike-level options suggestions. Full-stack app: FastAPI backend, React/TypeScript frontend, PostgreSQL database, all containerized with Docker Compose.

**Branding:** the codebase, container names, DB user, and FastAPI title are all "EdgeFlow" internally. The hosted SaaS product brand is **Vela** (see `vela-strategy.html` at the project root). User-facing UI strings (AppNav title) say "Vela"; everything else stays EdgeFlow until a full rebrand pass is justified.

## Repo Layout

```
agenticanalysis/
├── backend/         # Python 3.12, FastAPI, SQLAlchemy, APScheduler — see backend/CLAUDE.md
│   ├── services/    # Pipeline phases, signal stacking, scanners — see backend/services/CLAUDE.md
│   ├── db/          # PostgreSQL schema + Alembic — see backend/db/CLAUDE.md
│   ├── auth/        # JWT, LEGACY_MODE, entitlements — see backend/auth/CLAUDE.md
│   ├── api/         # REST routes — see backend/api/CLAUDE.md
│   └── utils/       # FinBERT, data sources, yfinance — see backend/utils/CLAUDE.md
├── frontend/        # React 18 + TypeScript, Vite, Tailwind — see frontend/CLAUDE.md
├── docker-compose.yml             # postgres:16 + backend + frontend
├── docker-compose.auth-test.yml   # Override layering JWT mode env vars for smoke tests
└── .env                           # Not in git: POSTGRES_PASSWORD (required by compose), API keys (FMP, Finnhub, NewsAPI), JWT_*, LEGACY_*
```

## Nested CLAUDE.md index

- **`backend/CLAUDE.md`** — stack, common commands, env vars, async SQLAlchemy gotchas, pipeline idempotency
- **`backend/services/CLAUDE.md`** — pipeline phases, signal stacking, entry strategy, strike recommender, industries, charts, multibagger scanner
- **`backend/db/CLAUDE.md`** — table groups, Alembic workflow, key columns, schema caveats
- **`backend/auth/CLAUDE.md`** — LEGACY_MODE, JWT verifier, dev tokens, entitlements & credits
- **`backend/api/CLAUDE.md`** — full endpoint reference
- **`backend/utils/CLAUDE.md`** — FinBERT, data source fallback chains, yfinance sanitization, geopolitical, greeks, IV history
- **`frontend/CLAUDE.md`** — auth/provider hierarchy, dashboard layout, pages, design system
- **`backend/radar/CLAUDE.md`** — Momentum Radar working notes: rules for changing it, what was measured, traps
- **`backend/quant/CLAUDE.md`** — Quant layer: volatility forecast vs implied vol, what was measured, traps
- **`docs/deploy.md`** — the push-to-deploy workflow, its one-time setup, and what a cloud session needs

## Deployment

Production is deployed on a Hetzner VPS at `204.168.198.65`. The only public way in is the password gate,
`https://204-168-198-65.sslip.io` (the API is under `/api` there). The frontend (3000) and backend (8000) ports
are published on the server's localhost only.

Project lives at `/root/edgeflow` on the server. Git remote is `origin = https://github.com/anthonynacz/stock-trading-analysis-system.git`. The server's local branch is `master` but tracks `origin/main` (local dev pushes `master:main`, so prod pulls `main`).

### Deploy workflow

A push to `main` runs `.github/workflows/deploy.yml`, which has the server run `scripts/deploy.sh`: it pulls
and rebuilds only the services whose code changed (`backend/` → `backend` + `radar`, `frontend/` → `frontend`).
The workflow does nothing until its `DEPLOY_*` secrets are set (`docs/deploy.md`). After a deploy, check that
the server's commit is the one you meant to ship (the run log ends with it, or request `status`).

By hand, on the server:
```bash
cd /root/edgeflow
scripts/deploy.sh            # same as the workflow: pull, rebuild what changed, health check
scripts/deploy.sh all        # rebuild backend, radar and frontend whatever changed
```
The backend's `entrypoint.sh` runs `alembic upgrade head` before uvicorn starts, so DB migrations apply automatically on container restart — no manual step needed. The frontend Dockerfile is multi-stage and bakes the compiled bundle in at build time, so a rebuild (not just a restart) is required for any frontend change to be visible.

### Database backups
The `db-backup` compose service writes one verified dump a day (04:30 ET) and one before a deploy with a migration,
on the server's own disk only. Requests, restore steps and limits: `docs/deploy.md` § Database backups.

### Password gate
The `gate` compose service (Caddy, `gate/Caddyfile`) puts HTTPS and one username/password in front of the
whole site. It runs only where `.env` has `COMPOSE_PROFILES=gate` (the server); the login is set with
`scripts/gate-user.sh`. Details: `docs/deploy.md` § Password gate.

### Useful server-side commands
```bash
docker compose ps                       # Check container status
docker compose logs --tail=200 -f       # All logs, follow
docker compose logs --tail=200 -f backend
docker compose up -d --build --no-deps frontend   # Frontend-only rebuild (--no-deps: leave the backend alone)
```

### Single-replica constraint
APScheduler runs in-process inside the backend container. Multiple backend replicas would cause duplicate pipeline runs and upsert races on shared tables (`recommendations`, `watchlist_daily_snapshot`, etc.). Keep `docker-compose.yml` at one backend instance until the scheduler moves to a dedicated worker (or an external lock, e.g. a Postgres advisory lock keyed on phase, is introduced).

## Working rules

- **This checkout can be shared by several sessions.** Before committing, run `git status -sb`: confirm the
  branch, stage only the files you changed (never `git add -A`), and use a separate worktree when someone
  else's uncommitted work touches the same files. Local `master` tracks `origin/main`: push `master:main`.
- **The repo is public.** No keys, tokens, passwords or `.env` content in code, docs, commit messages or
  logs. Mask a secret before printing anything that may contain one.
- **Production data is read-only** unless the user asks for a write: `SELECT`s and the app's own API. Deploy
  when the user says so, not as a side effect of finishing a change.
- **Prove it before calling it done:** tests for the change, then the real page or a dry run on live data;
  after a deploy, the deployed commit and the feature on the live site.
- **No trade suggestions.** No tested idea has passed, so the UI shows signal summaries, checks the cost of a trade the
  owner picked, and scores their results (`backend/services/CLAUDE.md` § Scoreboard). A new idea needs a passed test first.
- **Nothing here is financial advice.** Entry verdicts and setups are rule checklists and measured patterns,
  and the UI says so.

## Momentum Radar (separate `radar` container)

A 5-minute racing-stocks scanner, `backend/radar/`. It was ported from the daily-market-analysis repo; `backend/radar/PORT_SPEC.md` is binding and `backend/radar/docs/` holds the design docs.
- **Runs:** in its own compose service `radar` (same image, `python -m radar.worker`), not in the backend's APScheduler. Keep exactly one `radar` instance; a Postgres advisory lock (key 771234) also guards this.
- **Writes:** only `radar_*` tables, through `radar/store.py` (and the FMP download counter `fmp_usage`, `radar/fmp_usage.py`).
- **Housekeeping:** archives tables to verified monthly gz backups on the `radar_backups` volume when lookups degrade, with 3-month retention. It runs nightly at 03:30 ET, or from `POST /api/radar/housekeeping` (admin).
- **Alerts:** new radar entries are pushed by the worker as the `radar_entry` Discord alert.
- **Scan now:** `POST /api/radar/scan` writes `radar_runtime.scan_request`; the worker polls it every 5 s and runs an extra tick of the latest boundary under its own scan_log run id (schedule and counters untouched).
- **Sensitivity:** 5 dials of 7 notches (`radar.config.SENSITIVITY`; notch 3 = calibrated PARAMS exactly) saved in `radar_runtime.settings` via `PUT /api/radar/settings`; each tick applies `effective_params(levels)`. Apply queues a `kind: "rebuild"` request: `radar.tick --rebuild` replays the session from a fresh engine and replaces that session's member_ticks/events (`commit_tick(replace_session=...)`). Only notch 3 is replay-calibrated.
- **Trending today (2026-10-15):** `radar/trend.py`, run by the engine every slot as display-only state (`st["trend"]`, snapshot `trending`); never touches members (replay scorecard unchanged). Rule and backtest: `backend/radar/docs/trend-day.md`. Listed names stay in Stage A and in the options/catalyst refresh.
- **IV visibility + market context (2026-10-15):** `radar/options.py` adds the ~30-day IV (term ratio), the day's first IV reading and the change since, vega $/IV point per contract, and `iv_risk` (crushing / high / elevated / normal with plain reasons). `radar/context.py` merges FMP catalysts (news, press releases, 8-K, analyst actions; FMP news times are US/Eastern), exact earnings dates with bmo/amc, and free float into the same metrics row. Today's exits stay in the options refresh. The FMP key is never logged (httpx logging is turned down, errors masked).
- **Put side + entry verdict (2026-10-16):** `radar/options.py` stores both sides of the chosen expiry under `sides.call` / `sides.put` (`side_metrics`: ATM quote, delta, Black-Scholes time decay $/day per contract, `spread_move_pct` = stock move that only pays the spread, near-the-money OI/volume, liquidity grade); the legacy call fields stay. The frontend trades up moves with calls and down moves with puts (`optionSide.ts`), and `verdict.ts` gives each member / heating / trending name a No red flags / Caution / Avoid verdict with one plain sentence (spread and liquidity first, then IV crush / earnings / rich IV, momentum state, last hour, DTE <= 3). Rules-based checklist, labelled as not advice; thresholds follow the options P&L backtest (spread <= 10% ~ break-even, > 15% loses).
- **Movers view (2026-11-11):** `radar/movers.py`, a display-only list of plain percentage moves (today and over 3 / 5 / 10 / 20 sessions) with multi-day setups, written into the snapshot as `movers`; their option metrics ride along in `radar/options.py`, including `swing`, the cost of an at-the-money contract 2 weeks to a month out. Details and the study behind the setups: `backend/radar/CLAUDE.md`.
- **IV cost score (2026-10-23):** every IV badge (Radar, dashboard, Options Lab) and the IV rules read one 0–100 score built from a clean daily IV30 history (`iv_daily`, 15:00 ET capture) and IV vs realised vol. See `docs/iv-score-design.md`, `backend/utils/CLAUDE.md` and `backend/services/CLAUDE.md`.
- **Fast refreshes (2026-12-04, display only):** between scans (boundary + 2:50 and + 4:50) the worker refreshes stock prices (one FMP batch quote, `radar/live.py`, `radar_runtime.fast_quotes`, the 2 / 4 MIN columns) and option quotes from MarketData's cache (radar names + 40 movers). Rules: `backend/radar/CLAUDE.md` § Fast refreshes.
- **Option metrics:** after each successful scan the worker runs `python -m radar.options` (subprocess) for members and warming-up names: option chain of the first expiry ≥ 7 DTE, stored one row per ticker in `radar_option_metrics` (pruned after 7 days). Display/filters only; the engine never reads it. Source: MarketData.app (real-time, `radar/marketdata.py`) when `MARKETDATA_TOKEN` is set, Yahoo (~15 min delayed) otherwise and per ticker on any MarketData failure; rules in `backend/radar/CLAUDE.md` § Data and experiments.

## Quant layer (`backend/quant/`, display only)

Daily bars, per-strike option chain snapshots, and a HAR volatility forecast compared with ~30-day implied vol
("options rich / fair / cheap", relative to a reference distribution, not advice). Writes only `quant_*`
tables; never feeds conviction, radar or verdicts. Jobs run as subprocesses from the backend's APScheduler
(chains 15:40 ET, bars + forecast 17:05 ET). Backfill + evaluation + forecast: the Deploy workflow's
`quant-backfill` request, or `scripts/deploy.sh quant-backfill` on the server. Read-only bars audit + scorecard
breakdown (nothing written): the `quant-audit` request.
Rules and measurements: `backend/quant/CLAUDE.md`.

## Maintaining these files

Treat the CLAUDE.md files as the project's living memory. Keep them accurate and lean.

**At the start of every session**, read the root file fully. Nested files auto-load when you touch their subdirectory — don't preemptively read them all.

**During and at the end of every task**, update the relevant file when:
- A new architectural decision, convention, or constraint is established
- A non-obvious gotcha, workaround, or "here be dragons" area is discovered
- A command, script, file path, dependency, or environment requirement changes
- A pattern in a file turns out to be wrong, outdated, or superseded
- The user corrects you on something you'll likely get wrong again

**When updating, follow these rules:**
1. **Edit the most-local file that covers the topic.** Don't promote subdirectory detail to the root — root stays thin.
2. **Prune aggressively.** If information is no longer true, delete it — do not leave stale notes with "(deprecated)" tags unless the deprecation itself is load-bearing context.
3. **Prefer editing over appending.** If a section already covers the topic, revise it in place rather than adding a new one.
4. **Record decisions, not narration.** "We use Zod for runtime validation at API boundaries" — yes. "We discussed validation options today" — no.
5. **Keep it skimmable.** Short sections, concrete examples, no filler. If a section exceeds ~15 lines, consider whether half of it is still essential.
6. **Do not record speculation.** Only commit patterns that are actually in use or firmly decided. Ideas and open questions belong in issues/TODOs, not here.
7. **Cross-link, don't duplicate.** Reference other files by path (e.g., `see backend/services/CLAUDE.md § Signal Stacking`) rather than copying content.
8. **Surface the change.** When you update one of these files, briefly mention what you changed and why in your reply, so I can sanity-check it.

If you're unsure whether something belongs in any of these files, ask before writing it.
