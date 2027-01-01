# Database

PostgreSQL 16. `db/models.py` is the source of truth; Alembic owns schema migrations.

## Table Groups

**Shared / pipeline-owned** (no `user_id`): `sectors`, `universe_stocks`, `discovery_candidates`, `watchlist_daily_snapshot`, `analyst_ratings`, `earnings_calendar`, `market_news`, `news_ticker_relevance`, `options_snapshots`, `iv_daily`, `suggested_options`, `recommendations`, `recommendation_outcomes`, `multibagger_snapshot`, `industry_recommendations`. Written by the daily APScheduler pipeline; read by every user. `recommendation_outcomes` (one row per rec, T+1/5/20 forward returns) is written by the nightly outcome_scoring worker; `positions.recommendation_id` is a nullable FK linking a position to the rec that prompted it.

**User-owned** (have `user_id` FK to `users`): `watchlist`, `positions`, `strike_snapshots`, `research_results`, `deep_options_analyses`, `multibagger_universe`, `chart_configs`. Routes scope reads/writes by `current_user.id`. **Note:** `watchlist` and `multibagger_universe` carry the column but per-user route scoping is deferred to the Custom Universe Slots feature — the daily pipeline still writes them globally.

**SaaS / auth** (multi-tenancy): `users`, `subscriptions`, `credit_balances`, `credit_ledger`, `chart_configs`. See `backend/auth/CLAUDE.md`.

**Radar** (shared, no `user_id`): `radar_snapshot`, `radar_runtime` (singletons), `radar_baselines` (last 10 days of packs), `radar_member_ticks`, `radar_events`, `radar_scan_log`, `radar_backup_manifest`, `radar_housekeeping_runs`, `radar_table_metrics`, `radar_option_metrics` (one row per ticker, self-pruning, not under housekeeping). `radar_runtime.scan_request` holds the latest "Scan now" / recompute request, `radar_runtime.settings` the scan sensitivity levels, `radar_runtime.option_feed` the MarketData budget and counters (migration `b7e2f4a9c618`), `radar_runtime.fast_quotes` the fast price overlay of the radar page (migration `e4b9d2f6a170`, `radar/live.py`). `radar_option_shadow` (migration `c3d8f1a6b402`, current radar head): the MarketData-vs-Yahoo pairs of the source study (`radar/shadow.py`), unique (ticker, as_of), pruned on write after `SOURCE_STUDY.keep_days` and by housekeeping's 3-month row retention (`RETENTION_ONLY`).
- **Writers:** `radar/store.py` and `radar/housekeeping.py` only.
- **Migration:** `d6e2a4c8b1f9`.

**Quant** (shared, no `user_id`, display only): `quant_daily_bars` (PK ticker+date), `quant_chain_snapshots` (PK ticker+ET date+expiry, columnar JSONB `contracts`), `quant_model_runs` (every fit / evaluation), `quant_vol_forecasts` (PK ticker+as_of+model_version+horizon).
- **Writer:** `quant/store.py` only. JSON columns are JSONB on Postgres (`JSON().with_variant`), JSON on SQLite tests.
- **Migration:** `e4a7c1d9b235` (idempotent `CREATE TABLE IF NOT EXISTS`, like the radar ones).

**FMP use**: `fmp_usage` (PK `day` UTC, `use`; migration `b3f8d1c6e742`, the head): requests and bytes, added to by the backend, the radar and the studies (also by audits that ask FMP, the only thing they write), pruned after 120 days. `radar_context_cache` (`a9e3c7d2f518`): the radar's slow context.

**MarketData (backend)**: `marketdata_budget` (PK `key`, one row `backend`): the on-demand menus' credit budget (`utils/marketdata_options.py`, the only writer; the radar never writes it). Same migration `a5c3e8d1f247` added `positions.price_source / price_basis / price_as_of` and `quote_source` JSON on `deep_options_analyses` and `research_results`. `options_snapshots`, `iv_daily` and `recommendations` never receive MarketData values.

## Alembic Workflow

Container's `entrypoint.sh` runs `alembic upgrade head` before uvicorn starts, so the DB is always at the latest revision when the app boots. Migrations live in `backend/alembic/versions/`. The baseline (`5de04647a468_baseline_schema.py`) delegates to `Base.metadata.create_all` — subsequent migrations are autogen diffs against `db/models.py`.

`db/init_db.py` is **seed-only** post-Alembic adoption — it inserts data (legacy admin user, sectors, multibagger universe, dev test user) but never alters tables. Idempotent and safe to run on every startup.

Workflow for a schema change:
```
# 1. Edit db/models.py
# 2. Generate migration
docker compose exec backend alembic revision --autogenerate -m "your_change"
# 3. Review the generated file in backend/alembic/versions/
# 4. Apply locally
docker compose exec backend alembic upgrade head
# 5. Commit + deploy — entrypoint.sh runs `alembic upgrade head` on prod startup
```

All `DateTime` columns use `DateTime(timezone=True)` (maps to PostgreSQL `TIMESTAMPTZ`). This is required because asyncpg strictly rejects tz-aware Python datetimes for `TIMESTAMP WITHOUT TIME ZONE` columns.

## Key Columns Added After Initial Schema

These columns were added via `ALTER TABLE` and may need to be re-added if the database is recreated from models alone:
- `watchlist.is_manual`, `watchlist.is_locked` — `BOOLEAN NOT NULL DEFAULT FALSE`
- `watchlist.weak_days` — `INTEGER NOT NULL DEFAULT 0`, rotation hysteresis counter (migration `c9e4b7a2d5f1`)
- `pipeline_run_log` rows with phase `watchlist_rotation` are the once-per-day rotation marker (meta `et_date`, added, removed, refreshed); written by `watchlist_manager`, not by `run_log`
- `watchlist_daily_snapshot` — `UNIQUE(snapshot_date, ticker)` (`uq_snapshot_date_ticker`)
- `options_snapshots.atm_iv` — `NUMERIC(6,4)`. Since 2026-10-23 it holds the clean IV30 behind the snapshot's `iv_score` (JSON, migration `c9e4b2a7d315`). Older rows are front-week junk; IV history lives in `iv_daily` (one clean reading per ticker per trading day; `source` yahoo = live capture `services/iv_collector.py`, eodhd = backfill `services/iv_backfill.py`).
- `recommendations.prior_action / prior_conviction_score / revision_number / revised_at / revision_reason` — same-day revision tracking. `revision_reason` is populated by the intraday news rescore path with the headline that triggered the revision; daily pipeline revisions leave it NULL.
- `market_news.content_hash` — `VARCHAR(64)`, SHA-256 of normalized `(headline + summary)`. Indexed (`ix_news_content_hash`). Sentiment cache key in `NewsScanner.scan_news`: same hash → reuse existing `sentiment_score` instead of re-running FinBERT. Catches wire-story reprints that share text but differ in `source_url`. Backward-compatible NULL on rows predating the column.
- `market_news.provider / kind / is_extra` (migration `f2b8c4d6a913`, idempotent, on the head `c3d8f1a6b402`): `provider` finnhub / fmp / newsapi (NULL = older row, not knowable; backfilled `finnhub` only for finnhub.io URLs), `kind` news / press_release / filing (default news), `is_extra` true for the store-only extras (`services/news_extras.py`). Readers filter with `db.news_sets.legacy_news()`; index `ix_news_extra_kind_published (is_extra, kind, published_at)`. Downgrade deletes the extras. No retention touches `market_news`.
- `suggested_options.bid / ask / price_basis / quote_source / quote_at / earnings_date` and `positions.peak_price / peak_at` (migration `b6d1f3a8c524`, idempotent): the quote behind a suggested contract, and the best price the exit watch has seen. NULL on older rows.
- `analyst_ratings.source` (migration `d4a7e2c91b63`): fmp / finnhub / NULL = scored, `yahoo` = shown only.
- `options_snapshots.volume_today_share` (migration `e8b3c5d17f20`): share of the volume from contracts traded that day; NULL = not known.
- `user_preferences.money_rules` (JSON, migration `f7c1d9e4a230`): account size, option money, limits and broker fees; NULL = `services/scoreboard.py DEFAULT_RULES`. Personal: never log it.
- **All user-owned tables** — `user_id INTEGER REFERENCES users(id)` added by `_ensure_user_id_columns()` in `init_db.py` on first startup after the retrofit. Idempotent.

## Known Schema Caveats

- **`strike_snapshots` unique constraint**: Currently `UNIQUE(snapshot_date, ticker)` — global, not per-user. In LEGACY_MODE this is fine (one user); in JWT mode two different users saving the same `(date, ticker)` will collide. Fix: change to `UNIQUE(snapshot_date, ticker, user_id)`.
- **Watchlist + multibagger universe per-user scoping**: Tables have `user_id` columns (backfilled to legacy admin), but routes don't filter by user yet — the daily pipeline writes them globally. Per-user scoping deferred to the Custom Universe Slots feature (see `vela-strategy.html` §2).

## Maintaining this file

Update this file whenever you change table-group membership, add a new schema caveat, alter the Alembic workflow, or add an `ALTER TABLE` that lives outside an Alembic migration. Don't list every column — `db/models.py` is authoritative for that. Full rules in the root `CLAUDE.md` § Maintaining these files. Surface what you changed in your reply.
