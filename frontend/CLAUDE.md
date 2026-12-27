# Frontend

React 18 + TypeScript, Vite, Tailwind CSS. Entrypoint: `src/main.tsx` → `src/App.tsx`.

```
src/
├── App.tsx                     # BrowserRouter; providers; pathless ProtectedLayout route + lazy pages
├── contexts/
│   ├── AuthContext.tsx         # Fetches /api/me, holds token in localStorage, listens for vela:unauthorized
│   ├── EntitlementsContext.tsx # Fetches /api/me/entitlements, exposes tier/credits/isAdmin
│   └── ResearchContext.tsx, OptionsLabContext.tsx
├── pages/                      # HomePage, TradeCheckPage, Dashboard (= Signals), ResearchPage, PositionsPage, ...
│   └── knowledge/              # One lazy file per Knowledge tab + shared.tsx (content constants)
├── components/                 # AppNav, RequireAuth, TickerDetail, RecommendationCard, StrikeRecommender, ...
│   ├── desk/                   # Home + trade check: deskApi (types, calls, checkHref), Scoreboard, OpenTrades, MoneyRulesPane, ...
│   └── ui/                     # feedback (Spinner/LoadingRow/ErrorBox/EmptyCard/PageSpinner), badges,
│                               #   ConvictionBar, SegmentedControl, TabBar, LockedBadge
├── hooks/
│   ├── useEdgeFlow.ts          # Data fetching hooks (foreground vs background refetch)
│   └── usePolling.ts           # Visibility-aware interval used by every poller
├── data/evidence.ts            # Test results (home page count, Knowledge › Test results)
├── types/index.ts              # TypeScript interfaces
└── utils/
    ├── api.ts                  # Axios client; request/response interceptors; getApiErrorMessage/isQuotaError
    ├── format.ts               # fmtNum/fmtPrice/fmtStrike/fmtSigned/fmtPct/fmtMarketCap/fmtDelta/...
    ├── options.ts              # RISK_LEVELS, isHeavyTheta
    ├── theme.ts                # BRAND, PALETTE, ACTION_COLORS/ACTION_TEXT_CLASS and other colour maps
    └── recommendation.ts       # classifyConviction, detectDemotion
```

## Common Commands

```bash
cd frontend && npm install && npm run dev   # local dev server (proxies /api to localhost:8000)
cd frontend && npm run dev:prodapi          # proxy /api to the deployed site via .env.prodapi; its gate login goes in the untracked .env.prodapi.local as API_PROXY_AUTH=user:password
cd frontend && npx tsc --noEmit             # type check
cd frontend && npm run build                # tsc + vite build (what the Dockerfile runs)
```

## Auth + Provider Hierarchy

`App.tsx` wraps every route in `AuthProvider` → `EntitlementsProvider` → (other context providers). Protected pages sit under one pathless `ProtectedLayout` route (`<RequireAuth>` + `<AppNav>` mounted once, `<Suspense>` + `<Outlet>`); only `HomePage` and `LoginPage` are imported eagerly — every other page is `React.lazy` and must keep its default export. `RequireAuth` redirects to `/login` (with `state.from`) when `user` is null (won't happen in LEGACY_MODE; the legacy admin always resolves) and shows a retry panel when `/api/me` fails for a non-401 reason (API outage). `/login` is the only public route.

- `AuthContext` — fetches `/api/me` on mount + on token change; persists token in `localStorage["vela.access_token"]`. Axios `request` interceptor in `utils/api.ts` attaches `Authorization: Bearer <token>` automatically (no-op when no token). The `response` interceptor clears the stored token on any 401 and dispatches a `vela:unauthorized` window event (`UNAUTHORIZED_EVENT`); `AuthContext` listens and nulls `user`, so `RequireAuth` bounces to `/login`.
- `getApiErrorMessage(err, fallback)` / `isQuotaError(err)` in `utils/api.ts` are the only sanctioned error extractors — FastAPI `detail` may be an object (402 quota / feature-lock payloads), never render it raw.
- `EntitlementsContext` — fetches `/api/me/entitlements`; exposes `data / loading / isAdmin / isUnlimited(n) / refresh` (no `error` — a failed fetch is non-fatal). `fmtCount(n, sentinel)` renders `∞` when `n >= sentinel`.
- `LoginPage` — email-only form that calls `POST /api/dev/token`; navigates back to `location.state.from` after login. **Real auth provider integration is deferred** — when adopted (Supabase / Clerk / Auth0), replace this page's body but keep the `setToken` → `refresh()` → navigate flow intact.
- `AppNav` — top nav rebranded **Vela**. Right side: 🔬 credit balance widget (research credits this period / monthly quota), tier chip (FREE/STARTER/PRO/PREMIUM/ADMIN, color-coded), `LEGACY` chip when backend is in legacy mode, user initials avatar, sign-out (only when an explicit token is held).

## Data Hooks + Polling

`hooks/useEdgeFlow.ts` hooks return `{ data, loading, error, refetch }`. `loading` means "no data yet": interval ticks call `refetch({ background: true })`, which never flips `loading`, so sections don't unmount every minute (expanded cards, filters and in-progress forms survive). Page gates must read `x.loading && !x.data`. When a hook's params change (new fetcher identity) `data`/`error` are reset to `null` before the foreground fetch, so the same gate also covers param-change fetches (date step, tab switch, sort toggle). Stale responses are dropped via a per-hook sequence counter (also bumped on unmount). All intervals go through `hooks/usePolling.ts` (`usePolling(refetch, ms | null)`): ticks skip while `document.hidden`, a single catch-up fires on return if a full interval elapsed, and `null` disables polling (historical dates). Job-status polls (`useRotationStatus`, PipelineRunner, Scanner) stay on their own short-lived intervals.

## Home and trade check

The app makes no trade suggestion, because no tested idea passed (`backend/services/CLAUDE.md` § Scoreboard). Keep it that way until one does.
- **`/` HomePage**: "No trade idea today", news on held names, `OpenTrades` (limits reached first), `OptionMoney`, `Scoreboard` (`useScoreboard`; `ScoreChart` is its own chunk so Recharts stays off the landing page; its two colours are checked for colour-blind readers). `/?ticker=X` redirects to `/signals?ticker=X` (old alert links).
- **`/check` TradeCheckPage**: choose a contract, see cost and limits. `?ticker&side&strike&expiry` (build it with `checkHref`) fills the form and runs. "I bought it" opens the Positions form filled in.
- **`/news` NewsPage** ("News & earnings"): the one place for both; Signals keeps only the breaking strip. One filter (`?scope=held|general`, `?ticker=`; default followed = watchlist + open trades) drives `NewsTimeline` and `EarningsLists` (`useEarnings`: coming up, just reported). `AnalystChanges` (`useAnalystChanges`) shows upgrades and downgrades as big cards. Phones show one part at a time. Home's `EarningsSoon` lists the next 7 days.
- **News looks:** `desk/newsKinds.ts` holds one badge / colour / symbol per `kind` (`KindBadge`, also on the breaking strip); orange = high impact, amber = you hold it, so no kind uses them. `desk/newsPriority.ts` picks what is shown big (up to 3 cards, at most 1 feed row in 4). Never key size on `impact_level === 'HIGH'` alone: over half of all articles carry it.
- **`ContractNote`** sits beside every contract the app picks by rule (suggested options, strike cards).

## Signals page (Dashboard.tsx)

The app uses react-router-dom with routes: `/` (Home), `/signals` (`Dashboard.tsx`), `/check` (Check a trade), `/news` (News & earnings), `/research` (Research), `/options-lab` (Options Lab), `/scanner` (Scanner), `/industries` (Industries), `/charts` (Charts), `/positions` (Positions), `/performance` (Performance), `/quant` (Volatility, under More), `/schedule` (Schedule), `/settings` (Settings), `/knowledge` (Knowledge), `/login` (public). A top nav bar (`AppNav`) links all protected pages. Nginx SPA fallback (`try_files $uri $uri/ /index.html`) handles client-side routing.

The Signals page has the following sections (signals per stock are the primary view; the watchlist is a secondary, collapsed section):
1. **StatusBar** — Date stepper (left/right arrows to navigate pipeline days), refresh button, system status
1a. **BreakingNews** — Strip of material headlines (last 4h, `GET /api/news/breaking`, `useBreakingNews` polls every 2 min) for watchlist + held tickers: sentiment chip, HIGH-impact badge, ticker buttons (amber when a position is held), source/age, `REV prior → current` diff when that headline triggered an intraday rescore, and a `Strikes` button that opens the detail panel with the strike recommender auto-run (`TickerDetail focus='strikes'` → `StrikeRecommender autoRun`). Renders nothing when empty or on fetch error.
2. **WatchlistChanges** — Horizontal bar showing NEW_ENTRANT (green) and REMOVED (red) badges for the selected date
3. **Recommendations + TickerDetail** — 3:2 column layout. Left: expandable cards with signal bullet lists, price/risk row, entry/exit strategy; each card header has a `Details` button (and the expanded body a `View details` button) that opens the ticker in the right-hand detail panel (trend charts, price, signals, options flow, strike recommender; a full-screen overlay below `lg`). Cards revised by intraday news show the triggering headline (parsed from `revision_reason`'s `intraday_news[...]: ` prefix) under the header with the same `Strikes` shortcut. Header has an `All | By entry` grouping toggle (persisted to `localStorage["vela.rec_group"]`; "By entry" groups the positive names under Pre-position / Reactive / Wait headings per `entry_strategy`, unknown values get their own group, HOLD/SELL collapse into a `<details>` at the bottom — `groupByEntry` in `Dashboard.tsx`) and a `Top conviction | Recently revised` sort toggle (persisted to `localStorage["vela.rec_sort"]`) that switches the API's `sort=` param. `RecommendationCard` shows a `REV · Xh ago` chip on rows revised within the last 4h, with hover tooltip surfacing `revision_reason`. `StatusBar` shows "News Xm ago" pulled from `last_refresh.intraday_news`. On desktop the panel scrolls into view when a ticker is picked from a lower section. `/signals?ticker=X` preselects a ticker on load (used by Discord alert deep links).
4. **Industries** — Compact `IndustryCard` grid (`compact` prop hides the detail rows) linking to `/industries?industry=`
5. **Strike Scanner** — Budget slider, "Scan Watchlist" button, "Save Snapshot" button. Historical dates auto-load the saved snapshot for that date; today shows the live scan. Results in 2-column grid with risk level tabs.
6. **Watchlist** — Collapsible section at the bottom (collapsed by default; state persisted to `localStorage["vela.watchlist_open"]`). Header shows the count and the add-ticker input even when collapsed; expanded, it renders the sector-grouped `WatchlistGrid` (status/manual/lock badges, click opens the detail panel in section 3).

## Key UI Features

- **Manual watchlist**: Input field in watchlist header to add tickers. Manual entries show an accent (emerald) MANUAL badge and X remove button on hover.
- **Rotate-out (multi-select swap)**: An amber checkbox on each watchlist card and recommendation card (selection is keyed by ticker, shared across both views; disabled for locked/REMOVED tickers). `Dashboard` holds the `selected: Set<string>`. A floating `SelectionActionBar` appears while any are selected → "Rotate out (n)" opens `RotationPreviewModal`, which previews per-ticker the gate result (blocked rows red, excluded) and the proposed replacement candidate (or "no eligible replacement"), commits the confirmed swaps, then polls `useRotationStatus` (2s) showing per-ticker pending/analyzing/done/error until the new recs are generated. **Hard block**: tickers with strong imminent potential cannot be rotated out (no override). New entrants come in grace-locked (🔒). API wrappers: `previewRotateOut` / `commitRotateOut` / `getRotationStatus` in `utils/api.ts`.
- **Lock toggle**: Hover any card to see lock/unlock icon. Locked tickers show 🔒 and are protected from rotation.
- **Strike finder** (`StrikeRecommender`): Budget slider ($50-$10,000), single "Find Strikes" fetch returns all 3 risk profiles, tabs switch instantly. Green/gray dots on tabs indicate which profiles have results. Call cards (green border) and put cards (red border) show strike, expiry, premium, delta, breakeven, OI, and explanation.
- **Score note**: `components/ui/ScoreNote.tsx` says the conviction score has not been shown to predict returns (measured
  in `backend/services/CLAUDE.md` § Score review; full text in Knowledge › Classification). It sits under the Signals page's
  header and under Conviction in `TickerDetail` / `ResearchDetail`. Keep it until a score passes its test.
- **Sentiment indicators**: Options flow metrics (Put/Call Ratio, volumes) show color-coded sentiment tags (Bullish/Bearish/Neutral/Elevated).
- **IV cost score**: `components/ui/IvScore.tsx` is the one IV badge everywhere:
  - `IvScoreBadge` shows "IV Pricey 68 ●●○" plus an event tag; click to expand.
  - `IvScorePanel` lists the parts, inputs and notes; the `full` variant is for the Options Lab.
  - Text helpers live in `utils/ivScore.ts`.
  - Used on the Options Flow row, the Radar badge and details, the Options Lab tile and breakdown, and `IvHistoryChart` (GET /api/options/{ticker}/iv-history). Bands mirror `backend/utils/iv_score.py`.
- **Analysts and insiders**: `AnalystInsiderPanel` (TickerDetail, ResearchDetail; GET /api/analysts/{ticker}): rating and price-target changes and open-market insider trades, 90 days. Mostly not scored (`backend/services/CLAUDE.md` § analyst_tracker). `OptionsFlowSection` says when the volume is the previous session's (`volume_today_share` < 0.5).
- **Labels**: stored actions are shown through `getActionLabel` ("Strongly positive" ... "Strongly negative"; `backend/utils/labels.py`), entry strategies through `entryLabel`. Never print the raw value. BUY / SELL stay for option legs and insider trades.
- **Date navigation**: Historical dates poll-disabled, driven from `watchlist_daily_snapshot`. Today drives from active watchlist + snapshot overlay.

## Quote source markers

`components/ui/QuoteSource.tsx`: `QuoteSource` shows "real-time" for a current live MarketData read, "MarketData" (read time, `CACHED_NOTE` title) for a cached one, and otherwise the radar's `QuoteDelay` wording ("delayed ~15 min" when Yahoo answered while MarketData is on; nothing without a token). Used in the Options Lab detail header, the StrikeRecommender result and Research's Suggested Options. `PositionMark` writes "mid, as of HH:MM ET · MarketData" / "last trade, refreshed HH:MM ET · Yahoo (delayed)" / "manual price" under open option positions (card and detail), from `price_source` / `price_basis` / `price_as_of`.

## Research Page

On-demand single-ticker analysis at `/research`. Enter any ticker (not just watchlist members) to run a full pipeline assessment: analyst ratings, news/sentiment, earnings, options flow, signal stacking, and recommendation. Results are persisted to `research_results` table with JSON-embedded options data and suggested contracts.

Layout: ticker input + "Analyze" button at top, 3:2 grid-to-detail layout below. Research grid shows cards with ticker, action badge, conviction bar, price, timestamp, and delete button on hover. Click a card to open the detail panel (same visual patterns as TickerDetail: price/targets, conviction bar, signal bullets, entry/exit, options flow, suggested options, trend chart, strike recommender). Analysis takes ~30-60s per ticker (runs all pipeline phases for a single ticker).

## Positions Page

Portfolio tracking at `/positions`. Informational only — no broker integration. Supports CALL, PUT, and STOCK position types. Summary bar shows open count, total unrealized P&L, win/loss counts. Open/Closed tabs filter positions. 3:2 grid layout: position cards (left) with P&L-colored borders, detail panel (right) with recommendation overlay for watchlist tickers or "Run Analysis" button for non-watchlist tickers. Inline AddPositionForm with conditional fields (strike/premium/expiry for options). TickerDetail's and the trade check's "I bought it: record the trade" button navigates to `/positions?open=true&ticker=X&...` with pre-filled form data. "Bought on" / "Sold on" dates (empty = today) let past trades be recorded for the scoreboard. P&L: STOCK = (current - entry) * qty; CALL/PUT = (current - premium) * qty * 100.

## Performance Page

Recommendation outcome analytics at `/performance` (backed by `GET /api/outcomes/summary`, data from the nightly outcome_scoring job). Window selector (30/90/180d). Sections: overall hit-rate tiles per horizon (T+1/5/20), by-action table, and a per-signal hit-rate table (sortable by hit rate / avg adjusted return / sample size) meant to inform Signal Weights tuning in Settings. Empty state explains the 18:00 ET scoring job. The record-the-trade link from TickerDetail carries `rec=<id>` which PositionsPage forwards as `recommendation_id` on create (dropped if the user changes the ticker in the form).

## Knowledge Page

Documentation page at `/knowledge`. Tabs (`?tab=` keys, deep-linkable): guide, evidence, signals, classification, watchlist, strikes, optionslab, strategies, radar, quant, pipeline — one lazy file each under `pages/knowledge/`, rendered by `KnowledgePage.tsx` via a `TAB_COMPONENTS` map. Strategies hosts the interactive expiration-payoff SVG. Content constants (`WATCHLIST_LIMITS` = the rotation rules of `backend/config.py`, `IV_BUCKETS`, `DTE_BUCKETS` in `pages/knowledge/shared.tsx`, signal points in `SignalsTab.tsx`) mirror `backend/services/CLAUDE.md` — update both when limits, thresholds, or signal points change. The guide ("How to use") covers the daily routine, money rules, what moves an option and the entry labels; it must not promise what the tests did not show.

## Settings Page

`/settings` — left nav with eight panes (`?pane=money` deep-links): Profile, Money rules, Risk Profile, Signal Weights, Industry Weights, Alerts, Custom Universe, AM Digest (`SECTIONS` in `SettingsPage.tsx`); a draft of `/api/me/preferences` is edited locally and saved via `usePreferences`. Discord delivery requires `alerts_config.channel === "discord"` — the Alerts pane sets it via the Delivery `SegmentedControl` (Discord option is Premium/Admin only) and the webhook input, which also flips `channel` to `discord` when a URL is entered (back to `email` when cleared).

## Radar Page
`/radar` (lazy `RadarPage.tsx` with `components/radar/*`):
- **Polling:** `GET /api/radar` every 30 s while scanning, otherwise every 5 min (`useRadar`).
- **Dashboard:** `RadarStrip` shows "On the radar now".
- **Knowledge:** the `radar` tab.
- **Page tools:** `ScanNowButton` (POST /api/radar/scan, polls every 3 s while pending), `OptionFilterBar` + `optionFilters.ts` (option filters, saved in `vela.radar_view`; liquidity / OI / spread read the traded side: calls for up moves, puts for down, via `optionSide.ts`), `VerdictBadge` + `verdict.ts` (No red flags / Caution / Avoid entry checklist per name; the code calls the first `favorable`), `ivPrice.ts` (the IV badge = the IV cost score's label from `o.iv_score`, i.e. what the option costs to buy now; the day's IV change is plain text read for the direction; the red "IV crushing" warning is for holders, on the exits list only; the "IV cost" filter replaces the old IV/HV one), `ExitWatch` (gauges per member; `exitRules.ts` mirrors `PARAMS.hard_exit` / `PARAMS.hold`), `RadarHistory` (GET /api/radar/history, loaded when opened), `SensitivityPanel` (sliders; GET/PUT /api/radar/settings; the exit thresholds in effect come from `state.sensitivity` via `exitRulesFrom`).
- **Movers tab:** `MoversView.tsx` + `movers.ts` (pure model). The "Move over" period re-ranks the list on today's or a multi-day move (`moverRows` puts the period's move in `change_pct` and the option side judged in `direction`); setup chips, a multi-day columns toggle, stock filters, its own option filters and the "2-4 wk premium" column (`swingOf`). Chip counts (sectors, setups) are computed with every other filter applied. All of its state lives in `view.mv` / `view.mvSort` / `view.optMovers` inside `vela.radar_view`. Setup labels and their backtest numbers are in `SETUP_META`: keep them in step with `backend/radar/config.py` `MOVERS`.
- **Quote source:** `QuoteDelay` (`OptionInfo.tsx`) marks a row "delayed ~15 min" only when Yahoo served it while MarketData is on (`o.fallback`), or a MarketData chain was old; Scanner health shows `option_feed` (counts per source, credits, fallback reasons). Without a token nothing is marked. `QuoteAge` (same file) follows it on every radar option row (members, warming up, trending, exits, Movers): "as of HH:MM:SS ET" only for a MarketData live read (`quote_stamp.updated_max`); "MarketData, read HH:MM:SS ET" for cached reads and rows without `quote_mode` (receipt time; the title says cached quotes are stated seconds to minutes old and the quote time is not known: a cached `updated` may be the serve time, `backend/radar/CLAUDE.md`); "read HH:MM ET" for Yahoo (fetch time only, ~15 min older). A clock time, not "N s ago", so it stays true between polls. Scanner health adds "MarketData quote age today" (`option_feed.quote_ages`: receipt minus `updated`, bucket medians / p90 as "≤" bounds, full vs fast, "every reading within 2 s ... not a freshness measure" when `within_2s`, stamps ahead of our clock, one stamp per chain, rows by source; "not measured yet" for a document without `basis`) and "Source study" (`option_feed.source_study`: pairs, sessions, end date; the findings come from the `radar-compare` report).
- **Fast prices (display only):** `components/radar/live.ts` reads `fast_quotes` (backend `radar/live.py`): the member table / cards, warming-up and trending lines show its price, today and since entry, plus the `2 min` / `4 min` columns (cards: `2m` / `4m`; a dash without a reference); Movers take today's % from it and re-rank. Verdicts, exit gauges and filters keep the scan's values. Status bar: "Prices N min ago"; Scanner health: "Fast prices", "Fast option refresh" (`option_feed.fast`).
- **On-demand MarketData:** Scanner health also lists `ondemand_feed` (the backend's credits by menu, left of its 30k, last fallback).
- **Mirrored values:** `components/radar/clock.ts` mirrors `backend/radar/calendar_nyse.py` holidays and `RUNTIME` timings, so update both together.

## Quant (Volatility) Page
`/quant` (lazy `QuantPage.tsx` + `components/quant/*`), nav label "Volatility". Display only: never wire its reading into `verdict.ts`, the radar, Options Lab or conviction.
- **Data:** `useQuantVol` (GET /api/quant/vol, 10 min) and `useQuantStatus` (GET /api/quant/status, 1 min; 3 s while a job runs or just after an admin start). Vols are annualised fractions: format with `fmtVol` in `quant/model.ts`.
- **Pieces:** `VolTable` (sortable; phones hide price / last-21d / earnings and put the reading under the ticker), `TickerVolDrawer` (GET /api/quant/vol/{ticker}, Recharts lines, HTML legend), `ModelPanel` (scorecard vs `trailing_21d` with the three-state `har_verdict`, a note when the long-run mean beats HAR, the cleaning counts; survivorship caveat, coverage, jobs; admin `Run now` = POST /api/quant/run/{job}, 409 shown as "already running"), `EarlyDaysNote`.
- **Reading colours** are for a buyer: cheap green, fair grey, rich amber; not comparable / insufficient history / no IV are neutral dashed. `READING_CFG` in `quant/model.ts` mirrors `backend/quant/config.py` READING. View (sort, sector, reading) in `localStorage["vela.quant_view"]`.

## Design System

Dark theme. Font: Inter. Background: `#0f1117` (page), `#161b22` (cards), `#21262d` (borders). Text: `#e6edf3` (primary), `#8b949e` (secondary). Brand string comes from `BRAND` in `utils/theme.ts` — never hardcode "Vela".

Action colors: STRONG_BUY `#2ea043`, BUY `#56d364`, HOLD `#d29922`, SELL `#f85149`, STRONG_SELL `#da3633` — only ever via `ACTION_COLORS` / `ACTION_TEXT_CLASS` from `utils/theme.ts`. New entrant: `#58a6ff`. Manual badge: accent (emerald).

- **Buttons / panels**: `.btn`, `.btn-primary`, `.btn-secondary`, `.btn-danger` and `.detail-panel` are `@layer components` classes in `index.css`; add per-site layout modifiers (`w-full`, `whitespace-nowrap`) alongside them instead of inventing new colour treatments.
- **Focus**: a base `:focus-visible` accent ring is applied globally in `index.css` — never add `focus:outline-none`.
- **Feedback states**: use `components/ui/feedback.tsx` (`Spinner`, `LoadingRow`, `ErrorBox`, `EmptyCard`, `PageSpinner`) rather than inline spinner/error/empty markup; sizes are literal class maps (Tailwind purge).
- **Formatters**: all number rendering goes through `utils/format.ts`. `fmtSigned` renders zero as `+0`; `fmtPct(v)` expects a percent and `fmtPct(v, d, { fraction: true })` a ratio (Scanner/Performance data are fractions, Options Lab percents); `fmtStrike` drops cents on whole-dollar strikes.

## Build / Deploy

`vite.config.ts` splits `node_modules` into stable `vendor-react` / `vendor-router` / `vendor-axios` / `vendor-recharts` chunks (function-form `manualChunks`) so app-only deploys don't invalidate library bytes; pages and Knowledge tabs are their own lazy chunks. `nginx.conf` gzips text assets, serves `/assets/` with `Cache-Control: immutable` (hashed filenames), and `no-cache` for `index.html`; `/api` proxies to the backend with 300s read timeouts for slow research calls.

## Maintaining this file

Update this file when routes are added/removed, the provider hierarchy changes, dashboard sections are restructured, a new page or Knowledge tab is added, design tokens or shared `ui/` primitives / formatter contracts change, or `localStorage` keys / axios interceptor / polling behavior changes. Full rules in the root `CLAUDE.md` § Maintaining these files. Surface what you changed in your reply.
