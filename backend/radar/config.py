"""Momentum Radar parameters. Changing a signal parameter means bumping PARAMS['params_version'].

Signal defaults come from the replay calibration in radar/docs/github-spec.md section 5 (39 sessions,
Aug-Sep 2026): about 5-7 entries per session on ~500 names, 58% of entries still moving the same way
(vs SPY) 30 minutes later, median 40 minutes on the radar. The intensity score ranks and displays; it
is not a probability and must never be presented as confidence.

In Vela the radar's tables live in Postgres (radar/store.py), so the GitHub version's repository,
data-branch and file-path settings are gone; only the monthly backup directory is a filesystem path.
"""
from __future__ import annotations

import copy
import os

REFERENCE_SYMBOLS = ("SPY", "QQQ", "IWM")
US_EXCHANGES = ("NMS", "NGM", "NCM", "NYQ", "ASE", "PCX", "BTS")

PARAMS: dict = {
    # radar-sm-2 (2026-10-07): the REVERSAL exit reads the 15-minute pace in units of today's realised
    # volatility (session so far, capped at 2x normal) instead of the baseline's. Replay over the 40-session
    # corpus vs radar-sm-1: prec30 0.544 -> 0.549, flap rate 5.3% -> 4.4%, REVERSAL exits 104 -> 27 (the
    # remaining ones are followed by a -49 bp move vs -6 bp before), mean capture 5.5 -> 6.0 bp.
    "params_version": "radar-sm-2",
    "session": {"first_entry_slot": 3, "last_entry_slot": 65, "last_confirm_slot": 66,
                "session_end_slot": 76, "bar_final_grace_s": 45},
    "prefilter": {"zday_abs": 1.5, "rvolc": 1.2},
    "universe": {"price_min": 5.0, "adv20_usd_min": 25_000_000, "median_bar_usd_min": 150_000,
                 "missing_share_max": 0.02, "min_baseline_sessions": 15, "tick_dollar3_min": 750_000},
    "dynamic": {"enabled": True, "max_adds_per_day": 150, "market_cap_min": 2_000_000_000,
                "price_min": 5.0, "abs_change_pct_min": 3.0},
    "baseline": {"sessions": 20, "daily_sessions": 21, "tod_clamp": [0.6, 4.0], "beta_shrink": 0.5,
                 "beta_clamp": [0.3, 2.5], "sigma5_floor": 0.0002,
                 "history_closes": 60},   # daily closes kept per symbol for the Movers view (display only)
    "entry": {"z3": 2.5, "z6": 3.0, "abs_r6": 0.0075, "rvol3": 2.0, "rvolc": 1.0, "er6": 0.45,
              "inplay_zday": 2.5, "inplay_rvolc": 1.5},
    "confirm": {"z6": 2.0, "rvol3": 1.3, "fast_path_score": None},
    "hold": {"fade_z6": 1.0, "fade_z3": 0.0, "dry_rvol3": 0.6, "stall_bars": 6, "stall_z6": 1.5,
             "min_dwell": 3, "soft_fails": 2},
    "hard_exit": {"reversal_z3": 2.5, "reversal_vol": "session", "reversal_vol_cap": 2.0, "reversal_vol_min_bars": 6,
                  "giveback": 0.7, "vwap_cross": 0.0, "stale_bars": 3,
                  "halt_long_bars": 6},
    "reentry": {"cool_same_bars": 6, "cool_opp_bars": 3, "require_new_peak": True, "max_episodes": 3},
    "caps": {"max_members": 12, "max_new_per_tick": 4, "displace_margin": 15, "max_per_sector_dir": 3},
    "market": {"on_spy_z6": 3.0, "on_breadth": 0.60, "off_spy_z6": 2.0, "off_breadth": 0.45,
               "off_bars": 2, "bump": 0.5, "max_new_mkt_dir": 2},
    "halt": {"reopen_block_bars": 2, "move_sigma": 4.0},
    "score_weights": {"thrust": 0.35, "burst_vol": 0.25, "structure": 0.20, "day": 0.10, "accel": 0.10},
}

# "Busy" preset: more names on the radar, lower continuation (~53% at 30 min in replay).
BUSY_OVERRIDES = {"entry": {"inplay_zday": 2.0}}

RUNTIME: dict = {
    "warmup_et": "09:10",          # worker builds the day's baseline pack from here
    "tick_offset_s": 50,           # scan at each 5-minute boundary + 50 s (bar final at +45 s)
    "last_tick_after_close_s": 50, # final tick at close + 50 s processes the last bars
    "tick_timeout_s": 270,
    "loop_retire_min": 330,        # GitHub runner job budget; the Vela worker does not retire (PORT_SPEC section 5)
    "fetch_workers": 16,
    "fetch_timeout_s": 12,
    "stale_warning_min": 12,       # the page and GET /api/radar flag a stale scan after this many minutes
}

# Financial Modeling Prep (radar/fetch.py): the primary source of quotes, 5-minute bars, daily bars and movers
# when FMP_API_KEY is set in the environment (empty: Yahoo first, as before). Yahoo, then Nasdaq, serve whatever
# FMP did not, call by call. Measured on the production key in 2026-10 (the FMP notes in radar/fetch.py's docstring).
FMP: dict = {
    "enabled": True,
    "timeout_s": 10,
    "workers": 8,                  # concurrent 5-minute and daily requests
    "quote_batch": 600,            # symbols per /quote request (the 542-symbol universe went in one, 0.2-1 s)
    "daily_batch": 5,              # /historical-price-full answers at most 5 symbols per request
    "intraday_window_days": 10,    # /historical-chart/5min returns at most 10 calendar days per request
    # Today's 5-minute bars are FMP's 1-minute bars summed: its 5-minute endpoint serves the newest bar 3-4 minutes
    # late. A bar's last minute reaches FMP 15-50 s after the bar ends; a bar still missing it is provisional
    # (Bars.provisional_last: the engine holds decisions on it) until this many seconds after its end.
    "settle_s": 90,
    # Multi-day 5-minute ranges (the baselines): "yahoo" = Yahoo first, FMP only fills symbols Yahoo missed;
    # "fmp" = FMP's 5-minute endpoint first. Its history is off the basis of FMP's own 1-minute bars (an opening
    # minute counted twice, bars missing volume) and of Yahoo's; FMP's 1-minute sums match Yahoo's bars best
    # (the FMP notes in radar/fetch.py's docstring). Switching changes the baselines at the next warmup.
    "bars_history": "yahoo",
    # Today's 5-minute bars (the scan): "fmp" = FMP's 1-minute sums first; "yahoo" = Yahoo first, FMP fills misses
    # (keeps the scan on the baselines' basis while those come from Yahoo).
    # 2026-10-15: "yahoo" in production. FMP's 1-minute volume differs from the Yahoo-built baselines by > 10% on
    # ~18% of symbol-days, which would shift the volume gates; FMP serves the scan's bars only when Yahoo fails.
    # Moving the scan to FMP bars means building the baselines from FMP too (the 1-minute engine work, backtested).
    "bars_today": "yahoo",
    "movers_screen_limit": 10_000, # stock-screener rows (US stocks, cap >= $2B, price >= $5: ~2,100 in 2026-10)
}

# Monthly gzip backups of archived radar rows (radar/housekeeping.py); a docker volume in production.
BACKUP_DIR = os.environ.get("RADAR_BACKUP_DIR", "/backups/radar")
# Nightly housekeeping (US Eastern) and the row-level retention of hot rows, backups and manifest entries.
HOUSEKEEPING = {"schedule_et": "03:30", "retention_months": 3}

# Plain movers (radar/movers.py): the largest percentage moves since the prior close among the scanned stocks,
# with no market adjustment and no volatility scaling. Display only (the "Movers" view of the radar page).
MOVERS: dict = {
    "min_abs_pct": 2.0,            # smaller moves are not listed
    "max_rows_per_side": 60,       # the largest gainers and the largest losers kept in the snapshot, each
    # Multi-day view: the move over the last N sessions (today included), from the pack's daily closes.
    "windows": [3, 5, 10, 20],
    "window_min_abs_pct": 5.0,     # smaller multi-day moves are not listed for their window
    "window_rows_per_side": 25,    # the largest gainers and losers kept per window, each
    # Setups (labels of a multi-day pattern, not forecasts). Daily-bar study, 536 names, 2026-03-31..11-10
    # (156 sessions), next 5 sessions against SPY: down 8%+ over 5 days and still above the 50-day average
    # +1.6% on average, right 54% of the time (48% for any stock-day; both halves agree, +1.7% and +1.3%);
    # the same drop below the 50-day average +0.7% / 51%; up 15%+ over 5 days +0.0% / 45% (-0.8% in the
    # second half).
    "dip_chg_5d_max": -8.0,
    "stretched_chg_5d_min": 15.0,
    "setup_rows": 40,              # dips in an uptrend kept even when no window lists them
    "options_per_refresh": 50,     # movers whose option metrics are refreshed after a scan (oldest reading first)
    "context_ttl_min": 30,         # their catalysts / float / earnings dates are re-read at most this often
}

# Extended-hours movers (radar/extended.py): plain percentage moves of the last pre-market / after-hours trade
# against the last regular close. Display only (the Movers view outside the regular session); FMP only.
EXTENDED: dict = {
    # One scan every 30 minutes in pre-market and after hours (every 10 until 2026-12-31): a scan downloads 5-10 MB of FMP's
    # 20 GB per 30 days (radar/fmp_usage.py).
    "interval_s": 1800,
    "timeout_s": 120,              # hard cap on a scan (worker subprocess timeout), option metrics included
    "fetch_timeout_s": 15,
    "workers": 8,
    "batch": 500,                  # symbols per quote / trade request (the symbols travel in the URL)
    "cap_min": 2_000_000_000,      # names outside the universe: US stocks of at least this market cap...
    "price_min": 5.0,              # ...and this price (also the floor for universe names)
    "min_abs_pct": 2.0,            # smaller moves are not listed
    "max_abs_pct": 80.0,           # larger ones are bad prints or corporate actions
    "max_rows_per_side": 60,
    "volume_rows_per_side": 30,    # the largest movers get their traded volume (one request each)
    "close_grace_s": 900,          # a quote stamped up to this long after the close is still the closing price
    "options_per_scan": 30,        # movers whose option metrics are read after a scan (oldest reading first)
    "options_fresh_min": 45,       # ...skipping the ones read this recently
}

# Option-chain metrics for radar names (radar/options.py): display and the page's call-option filters only,
# never read by the engine. Fetched after each scan for the members and warming-up names.
OPTIONS: dict = {
    "min_dte": 7,                  # the first expiry at least this many calendar days out (skips 0-6 DTE)
    "swing_dte": (14, 31),         # the "swing" premium shown in the Movers view: first expiry 2 weeks to a month out
    # Sanity limits on that premium (stale Yahoo quotes on thin contracts): time value above what 300%
    # annualised volatility gives an at-the-money option, or put-call parity off by more than 8% of the price.
    "swing_max_iv": 3.0,
    "swing_parity_tol": 0.08,
    "ntm_band": 0.10,              # "near the money": strikes within ±10% of the stock price
    "weekly_window_days": 35,      # >= 4 expiries inside this window counts as weekly options
    "max_tickers": 45,
    "workers": 4,
    "fetch_timeout_s": 10,
    "timeout_s": 75,               # hard cap on the whole refresh (worker subprocess timeout)
    "keep_days": 7,                # rows older than this are pruned on write
    "history_days": 21,            # radar_option_history: every reading, for radar/option_lag.py
    # Call liquidity grade: near-the-money call open interest and volume today (summed over strikes within
    # ntm_band: one strike's numbers are noisy) and the at-the-money call's bid-ask spread as % of mid
    # (Yahoo quotes are delayed, so the limits are loose). Good when all "good" limits hold, fair when the
    # "fair" ones hold, else thin.
    "grade": {"good": {"oi": 2000, "spread_pct": 10.0, "ntm_volume": 500},
              "fair": {"oi": 300, "spread_pct": 25.0, "ntm_volume": 0}},
    # Fast refresh between scans (`python -m radar.options --fast`, run by the worker): the radar's own names
    # (members, warming up, active trending, today's exits) and movers_per_refresh movers re-read every interval_s
    # from MarketData's cache only: never Yahoo, never a live read, never FMP; a ticker without a newer cached
    # quote keeps its row. Regular session only, and only with MARKETDATA_TOKEN set and the feed on (mode
    # "cached"). Slots are interval_s apart from each scan's start (5-minute boundary + RUNTIME.tick_offset_s):
    # with 120 s, boundary + 2:50 and + 4:50, the next scan at + 5:50. The fast price refresh (LIVE) shares them.
    "fast": {
        "enabled": True,           # False: only the full refresh after each scan, exactly as before
        "interval_s": 120,         # cadence inside each 5-minute cycle
        "timeout_s": 40,           # hard cap on one fast option refresh (worker subprocess timeout)
        # A slot runs only if LIVE.timeout_s + timeout_s + guard_s fit before the next scan starts.
        "guard_s": 10,
        "late_s": 45,              # a slot the worker reaches later than this (a long scan) is skipped
        "min_gap_s": 60,           # ...as is one this soon after the same kind of refresh started
        # Movers per fast refresh: the oldest readings first among those with a MarketData row from today (the
        # full refresh's rotation, MOVERS.options_per_refresh, puts them there). 40 x ~154 slots = ~6.2k credits
        # a day at most; ~50 names in 4 workers take ~15 s, well inside timeout_s.
        "movers_per_refresh": 40,
    },
}

# Fast stock prices between scans (radar/live.py): display only, never read by the engine, the verdicts or the
# filters. One FMP batch /quote for the radar's names and the listed movers right after each scan and in the
# fast slots (OPTIONS["fast"]: boundary + 2:50 and + 4:50), stored in radar_runtime.fast_quotes with a short
# ring of recent prices. GET /api/radar serves it as `fast_quotes` (price, today, since entry, 2 / 4 min moves).
# Silent no-op without FMP_API_KEY. Regular session only.
LIVE: dict = {
    "enabled": True,               # False: prices change only with each 5-minute scan, as before
    "timeout_s": 8,                # one refresh (runs inside the worker: one or two HTTP requests)
    "batch": 600,                  # symbols per /quote request (= FMP["quote_batch"]): ~350 names is one request
    "max_tickers": 600,            # radar names first, then movers
    "ring_s": 330,                 # price points kept per ticker (enough for the 4-minute window)
    "max_points": 8,
    "max_age_s": 300,              # a quote older than this is not shown (after the close, after a failed refresh)
    # The 2 / 4 MIN moves: the latest price against the stored price whose age (seconds before the latest one) is
    # inside the window, the one nearest the target; none inside: no value (a dash). Points come ~90-120 s apart
    # (after the scan, + 2:50, + 4:50), so a 2-minute reference is 75-165 s old and a 4-minute one 180-300 s.
    "windows": {"2m": {"min_s": 75, "max_s": 165, "target_s": 120},
                "4m": {"min_s": 180, "max_s": 300, "target_s": 240}},
}

# MarketData.app (radar/marketdata.py): real-time option chains for the radar's option refresh only, Yahoo the
# fallback per ticker. Off unless MARKETDATA_TOKEN is set in the environment. Extended hours stay on Yahoo.
# Docs read 2026-11-28 (www.marketdata.app/docs/api/...): live chains cost 1 credit per contract returned;
# mode=cached costs 1 credit per request whatever its size (seconds to minutes old, paid plans only, not trials;
# 203 = served, 204 = nothing within maxage, free); the daily counter resets 09:30 ET; Trader = 100k credits a
# day and real-time options (OPRA agreement, non-professional), Starter = 10k and 15-minute delayed options.
MARKETDATA: dict = {
    "base_url": "https://api.marketdata.app/v1",
    "timeout_s": 10,
    # "cached": one request per ticker and refresh (1 credit) for every expiry 0..window_dte days out, a live
    # request only on a cache miss (radar names only). "live": every ticker live (~50-90 credits each): with ~80
    # names x 79 refreshes a day that is ~400k+ credits, far over Trader's 100k.
    "mode": "cached",
    "cached_maxage_min": 5,        # cached data older than this is a miss (204, no credit)
    "window_dte": 70,              # the cached request's expiries: the weekly count (0-35), front, ~30-day, swing
    # Strikes per expiry: within ntm_band (+ slack) of the latest radar price when it is known, so the near-the-money
    # OI / volume sums and the liquidity grade see the same strikes as with Yahoo's full chain; else the strike_limit
    # strikes nearest the money (AMD 2026-11-28: 33 strikes within ±10%; 20 strikes kept only 55% of its OI).
    "strike_slack": 0.02,
    "strike_limit": 40,
    "term_strike_limit": 2,        # live mode: the ~30-day and swing expiries need only the at-the-money pair
    "live_on_miss": True,          # a cache miss of a radar name (not a mover) is read live
    # Daily budget (credits). Left = min(the X-Api-Ratelimit-Remaining header, daily_cap - used today). As it
    # shrinks, live reads stop first, then the movers, then everything: the rest of the day runs on Yahoo.
    # Trader's 100k a day is shared: 60k radar, 30k the backend's on-demand menus (backend config.py
    # MARKETDATA_ONDEMAND), 10k for the owner's own use. Was 90k until 2026-12-04 (radar alone on the token).
    "daily_cap": 60_000,
    "live_floor": 25_000,          # no live reads at or below this
    "movers_floor": 10_000,        # movers on Yahoo at or below this
    "reserve": 2_000,              # nothing on MarketData at or below this, until the 09:30 ET reset
    # Fast refreshes (OPTIONS["fast"]) stop first: their movers at fast_movers_floor, their radar names at
    # fast_floor (both above live_floor), so the order as credits shrink is fast movers, fast radar names, live
    # reads, movers, everything. Per day (~154 fast slots, 1 credit per cached request that answers, a 204 free):
    # ~8 radar names = ~1.2k (45 names, max_tickers: ~7k) plus up to 40 movers = ~6.2k.
    "fast_movers_floor": 35_000,
    "fast_floor": 30_000,
    # Fast refreshes ask for a copy at most this old: one older than the interval is what the last refresh
    # already stored (no credit spent on a repeat); the full refresh keeps cached_maxage_min.
    "fast_maxage_min": 2,
    # Freshness: age = the time the answer arrived (our clock) minus the newest `updated` of the response. During the
    # regular session a chain older than max_age_s counts as failed (Yahoo serves the ticker); older than
    # delayed_after_s it is shown as delayed. Whether `updated` on a cached answer is the snapshot's time or the time
    # it was served is not known yet (radar.marketdata_probe settles it): if it is a serve time, neither rule can
    # trigger. An `updated` later than the receipt by more than stamp_ahead_tol_s is counted (stamp_ahead), the age
    # floored at 0.
    "max_age_s": 600,
    "delayed_after_s": 300,
    "stamp_ahead_tol_s": 2,
    # Breaker per endpoint (chain, expirations), the radar's data-source pattern (radar/fetch.py): this many failed
    # requests in a row open it; while open every probe_every-th ticker tries again; good_to_close probes close it.
    "breaker_trip": 3,
    "probe_every": 3,
    "good_to_close": 2,
    "ip_block_s": 300,             # a 403 (the token used from another IP address) blocks the account 5 minutes
}

# Quote age of the option rows (radar/quote_ages.py): a per-day histogram in radar_runtime.option_feed
# (`quote_ages`), full refreshes and fast refreshes apart, for Scanner health. Seconds; the last bucket is
# "older than the last edge". Fixed size whatever the day's volume; it starts over with each ET day.
QUOTE_AGE_EDGES_S: tuple[int, ...] = (5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 450, 600, 900, 1800)

# MarketData vs Yahoo at the same moment (radar/shadow.py collects, radar/source_compare.py reports). In the full
# option refresh only, with MarketData on and in the regular session: after the real work is stored, a sample of
# the tickers MarketData just served is read again from Yahoo ("shadow" reads) and the pair is stored in
# radar_option_shadow. Never in fast refreshes, never a MarketData request, never the live row, iv_first, the feed
# counters or the fallback statistics. Display / study only.
SOURCE_STUDY: dict = {
    "enabled": True,
    # The study runs this many trading sessions from the first day it collects (kept in option_feed.source_study
    # `started`), then stops by itself; `end_date` ("YYYY-MM-DD", last day included) overrides that when set.
    "trading_days": 10,
    "end_date": None,
    "per_refresh": 12,             # tickers per refresh: radar names first (where a decision is made), then movers
    "workers": 3,
    "fetch_timeout_s": 6,          # per Yahoo request, and never past the deadline below
    # Time cap, counted from the start of the refresh (OPTIONS.timeout_s = 75 s kills the process): no shadow read
    # starts after start_by_s, and whatever is still running at deadline_s is abandoned (daemon threads).
    "start_by_s": 40,
    "deadline_s": 58,
    "keep_days": 45,               # rows pruned on write; housekeeping's 3-month retention catches the rest
}


# ---------------------------------------------------------------- scan sensitivity (radar page sliders)
# Five dials of 7 notches each (0..6). Notch 3 is the calibrated PARAMS above, exactly; lower notches are
# stricter (fewer, stronger entries; for "exit": quicker exits), higher ones more sensitive (more and earlier
# entries, more false starts; for "exit": more patient holds). Saved in radar_runtime.settings and applied by
# the tick through effective_params(); the replay calibration only covers notch 3. The pack's
# params_version is unchanged, so moving a dial never rebuilds the baselines.
SENSITIVITY_LEVELS = 7
SENSITIVITY_DEFAULT = 3
SENSITIVITY: dict[str, dict] = {
    "thrust": {
        "label": "Move strength", "left": "Bigger moves only", "right": "Smaller moves too",
        "hint": "How fast the stock must be moving against the market (15 and 30 minutes) to enter.",
        "scale": [1.4, 1.25, 1.1, 1.0, 0.9, 0.8, 0.7],         # x entry.z3, entry.z6, entry.abs_r6, confirm.z6
    },
    "volume": {
        "label": "Volume surge", "left": "Heavy volume only", "right": "Lighter volume too",
        "hint": "How unusual the volume must be: the last 15 minutes and the day so far, against normal.",
        "rvol3": [3.0, 2.5, 2.25, 2.0, 1.75, 1.5, 1.25],         # entry.rvol3 (confirm.rvol3 scales with it)
        "inplay_rvolc": [2.0, 1.8, 1.65, 1.5, 1.35, 1.2, 1.1],  # entry.inplay_rvolc
    },
    "day": {
        "label": "Day move", "left": "Big day movers only", "right": "Quieter days too",
        "hint": "How unusual the stock's whole day must be (in its own daily volatility) to count as in play.",
        "inplay_zday": [3.5, 3.0, 2.75, 2.5, 2.25, 2.0, 1.5],
    },
    "cutoff": {
        "label": "Late-day entries", "left": "Stop early", "right": "Until near the close",
        "hint": "Until when new stocks may enter. Later entries have less time left in the session.",
        # last_entry_slot (bar closing 13:30 .. 15:45 ET on a full day; half days keep the same distance
        # from the close); confirmation is allowed one bar later.
        "last_entry_slot": [47, 53, 59, 65, 69, 72, 74],
    },
    "exit": {
        "label": "Exit patience", "left": "Quick exits", "right": "Patient holds",
        "hint": "How much of a pullback a stock on the radar may take before it is dropped.",
        "reversal_z3": [1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.5],
        "giveback": [0.5, 0.55, 0.6, 0.7, 0.75, 0.8, 0.85],
        "soft_fails": [1, 2, 2, 2, 2, 3, 3],
    },
}


def _slot_close_et(slot: int) -> str:
    """Close time (ET, full day) of 5-minute slot `slot` (slot 0 = 09:30-09:35)."""
    m = 9 * 60 + 30 + 5 * (slot + 1)
    return f"{m // 60:02d}:{m % 60:02d}"


def sensitivity_levels(raw: object) -> dict[str, int]:
    """Valid levels for every dial (missing or bad values -> the calibrated notch)."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key in SENSITIVITY:
        v = raw.get(key)
        out[key] = v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < SENSITIVITY_LEVELS             else SENSITIVITY_DEFAULT
    return out


def effective_params(levels: object = None) -> dict:
    """PARAMS with the sensitivity levels applied (a deep copy; notch 3 everywhere returns PARAMS' values)."""
    lv = sensitivity_levels(levels)
    p = copy.deepcopy(PARAMS)
    e, c, hx, hold, pf = p["entry"], p["confirm"], p["hard_exit"], p["hold"], p["prefilter"]
    f = SENSITIVITY["thrust"]["scale"][lv["thrust"]]
    if f != 1.0:
        e["z3"], e["z6"] = round(e["z3"] * f, 3), round(e["z6"] * f, 3)
        e["abs_r6"], c["z6"] = round(e["abs_r6"] * f, 5), round(c["z6"] * f, 3)
    vol = SENSITIVITY["volume"]
    if lv["volume"] != SENSITIVITY_DEFAULT:
        c["rvol3"] = round(c["rvol3"] * vol["rvol3"][lv["volume"]] / e["rvol3"], 3)
        e["rvol3"], e["inplay_rvolc"] = vol["rvol3"][lv["volume"]], vol["inplay_rvolc"][lv["volume"]]
    e["inplay_zday"] = SENSITIVITY["day"]["inplay_zday"][lv["day"]]
    slot = SENSITIVITY["cutoff"]["last_entry_slot"][lv["cutoff"]]
    p["session"]["last_entry_slot"], p["session"]["last_confirm_slot"] = slot, slot + 1
    ex = SENSITIVITY["exit"]
    hx["reversal_z3"], hx["giveback"] = ex["reversal_z3"][lv["exit"]], ex["giveback"][lv["exit"]]
    hold["soft_fails"] = ex["soft_fails"][lv["exit"]]
    # Stage A must still let through every name the in-play gate can accept (defaults: 1.5 and 1.2).
    pf["zday_abs"] = min(pf["zday_abs"], round(e["inplay_zday"] - 1.0, 3))
    pf["rvolc"] = min(pf["rvolc"], round(e["inplay_rvolc"] - 0.3, 3))
    return p


def sensitivity_dials() -> list[dict]:
    """The dials for the radar page: label, ends, hint, and what every notch sets (plain words)."""
    out = []
    for key, d in SENSITIVITY.items():
        notches = []
        for lv in range(SENSITIVITY_LEVELS):
            s = sensitivity_summary({key: lv})
            e, x = s["entry"], s["exit"]
            text = {
                "thrust": f"{e['z15']:g}σ in 15 min or {e['z30']:g}σ in 30 min, and a {e['move30_pct']:g}% move",
                "volume": f"last 15 min {e['rvol15']:g}× normal volume, day so far {e['day_rvol']:g}×",
                "day": f"the day's move at least {e['day_z']:g}σ of its usual daily range",
                "cutoff": (f"new entries until {e['cutoff_et']} ET, {e['cutoff_min_before_close']} min before the close "
                           "(half days: the same time before the close)"),
                "exit": (f"drops at {x['reversal_z15']:g}σ against the move, {x['giveback_pct']}% given back, or "
                         + ("1 weak bar" if x["soft_fails"] == 1 else f"{x['soft_fails']} weak bars in a row")),
            }[key]
            notches.append({"level": lv, "text": text})
        out.append({"key": key, "label": d["label"], "left": d["left"], "right": d["right"], "hint": d["hint"],
                    "notches": notches})
    return out


def sensitivity_summary(levels: object = None) -> dict:
    """The levels and the thresholds they produce, for the page (and the exit-watch gauges)."""
    lv = sensitivity_levels(levels)
    p = effective_params(lv)
    e, hx, hold = p["entry"], p["hard_exit"], p["hold"]
    return {
        "levels": lv,
        "default": SENSITIVITY_DEFAULT,
        "calibrated": all(v == SENSITIVITY_DEFAULT for v in lv.values()),
        "entry": {"z15": e["z3"], "z30": e["z6"], "move30_pct": round(100 * e["abs_r6"], 2), "rvol15": e["rvol3"],
                  "day_rvol": e["inplay_rvolc"], "day_z": e["inplay_zday"],
                  "cutoff_et": _slot_close_et(p["session"]["last_entry_slot"]),
                  "cutoff_min_before_close": 5 * (78 - 1 - p["session"]["last_entry_slot"])},
        "exit": {"reversal_z15": hx["reversal_z3"], "giveback_pct": round(100 * hx["giveback"]),
                 "soft_fails": hold["soft_fails"], "fade_z30": hold["fade_z6"], "fade_z15": hold["fade_z3"],
                 "dry_rvol": hold["dry_rvol3"], "stall_min": 5 * hold["stall_bars"], "stall_z30": hold["stall_z6"],
                 "min_dwell_min": 5 * hold["min_dwell"]},
    }
