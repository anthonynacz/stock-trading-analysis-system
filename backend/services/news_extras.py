"""Store-only news extras: FMP stock news, company press releases and SEC filings for the watchlist.

Runs after the news phase's normal scan (services/scheduler.py, phase "news": 06:30, 09:45, 16:45 ET and a manual
news phase run; never the hourly intraday scan). It only accumulates a history for offline studies of event-based
news: every row it writes has `is_extra = true`, and no live reader sees it (db/news_sets.py). Nothing here scores
sentiment (sentiment_score and impact_level stay NULL) or feeds the engine, alerts or any page.

What is stored per kind (MarketNews columns):
  news          headline = title, summary = FMP's text snippet, source = site, source_url = url,
                published_at = publishedDate (US/Eastern), category = keyword categoriser; relevance rows from
                utils.scoring.compute_ticker_relevance against the phase's universe map, like the legacy scan.
  press_release headline = title, summary = the first NEWS_EXTRAS["press_excerpt_chars"] characters of the text
                (whitespace collapsed), source = "press release", no URL (FMP gives none), category = keyword
                categoriser; one relevance row (issuer, ISSUER, 1.0).
  filing        headline = "Form 8-K filed with the SEC" (+ any item codes / description FMP adds), no summary,
                source = "SEC", source_url = finalLink (else link), published_at = acceptedDate, category NULL;
                one relevance row (issuer, ISSUER, 1.0). The filing documents themselves are not fetched.

Times: FMP timestamps without an offset are US/Eastern (radar.context.et_to_utc). A date-only value, or a press
release / filing date at exactly 00:00:00 (FMP's spelling of a bare date), is taken as the END of that Eastern
day (23:59:59 ET), so a study never treats an item as public before it may have been.

De-duplication: an item whose URL or content hash is already in market_news (legacy or extra) is not stored
again, and a legacy row is never changed (no marker flip, no relevance row added). Filings are matched by URL
only (their headlines repeat). When the legacy chain later stores the same story, NewsScanner replaces the extra
copy (one row per story; the legacy row wins).

Requests: per ticker 1 stock_news + 1 press-releases + one sec_filings per form in NEWS_EXTRAS["filing_requests"],
sequential, paced at NEWS_EXTRAS["requests_per_second"]. 401 / 402 / 403 on an endpoint turn that endpoint off for
the rest of the run (not in the plan?); a 429 stops the run. Any failure is logged (key masked) and counted; the
step never raises into the news phase. No FMP key: a silent no-op.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time as _time
from collections import Counter
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import NEWS_EXTRAS, settings
from db.models import MarketNews, NewsTickerRelevance
from db.news_sets import KIND_FILING, KIND_NEWS, KIND_PRESS, KINDS, extra_news
from radar import calendar_nyse as cal
from radar.context import _mask, et_to_utc, fmp_request
from services.news_scanner import _content_hash
from utils.scoring import classify_news_category, compute_ticker_relevance

logger = logging.getLogger(__name__)

PROVIDER = "fmp"
ISSUER_SOURCE = "ISSUER"
END_OF_DAY = time(23, 59, 59)
NEWS_SUMMARY_MAX = 2000          # FMP's news "text" is a snippet; bound it anyway
HEADLINE_MAX = 1000
STOP_STATUSES = {429}            # rate limited: stop the run, production shares the key
OFF_STATUSES = {401, 402, 403}   # not allowed (plan / key): that endpoint is off for the rest of the run

# (status, body) = get(path, params)
Getter = Callable[[str, dict], tuple[int | None, Any]]


# ---------------------------------------------------------------- times (pure)

def fmp_time_to_utc(value: Any, *, midnight_is_date: bool = False) -> datetime | None:
    """tz-aware UTC from an FMP time. Offset-less times are US/Eastern; a bare date (and, with
    `midnight_is_date`, a 00:00:00 time) is the end of that Eastern day."""
    if value is None:
        return None
    t = str(value).strip()
    if not t:
        return None
    rest = t[10:].strip().lstrip("T")
    if len(t) == 10 or (midnight_is_date and rest in ("00:00:00", "00:00:00.000", "00:00")):
        try:
            d = date.fromisoformat(t[:10])
        except ValueError:
            return None
        return datetime.combine(d, END_OF_DAY, cal.ET).astimezone(timezone.utc)
    return et_to_utc(t)


# ---------------------------------------------------------------- parsing (pure)

def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def parse_news(sym: str, rows: Any, cap: int) -> tuple[list[dict], int]:
    """(items, dropped) from /api/v3/stock_news rows: the newest `cap` rows of this symbol that have a title and
    a time; rows past the cap are dropped."""
    if not isinstance(rows, list):
        return [], 0
    mine = [r for r in rows if isinstance(r, dict) and (r.get("symbol") or sym).upper() == sym.upper()]
    items = []
    for r in mine[:cap]:
        headline = _clean(r.get("title"), HEADLINE_MAX)
        at = fmp_time_to_utc(r.get("publishedDate"))
        if not headline or at is None:
            continue
        items.append({"kind": KIND_NEWS, "ticker": sym, "headline": headline,
                      "summary": _clean(r.get("text"), NEWS_SUMMARY_MAX) or None,
                      "source": _clean(r.get("site"), 100) or None, "url": (r.get("url") or "").strip() or None,
                      "published_at": at, "category": classify_news_category(headline)})
    return items, max(0, len(mine) - cap)


def parse_press(sym: str, rows: Any, cap: int, excerpt_chars: int) -> tuple[list[dict], int]:
    """(items, dropped) from /api/v3/press-releases/{sym} rows (symbol, date, title, text)."""
    if not isinstance(rows, list):
        return [], 0
    rows = [r for r in rows if isinstance(r, dict)]
    items = []
    for r in rows[:cap]:
        headline = _clean(r.get("title"), HEADLINE_MAX)
        at = fmp_time_to_utc(r.get("date"), midnight_is_date=True)
        if not headline or at is None:
            continue
        items.append({"kind": KIND_PRESS, "ticker": sym, "headline": headline,
                      "summary": _clean(r.get("text"), excerpt_chars) or None, "source": "press release",
                      "url": None, "published_at": at, "category": classify_news_category(headline)})
    return items, max(0, len(rows) - cap)


def filing_headline(row: dict) -> str:
    form = _clean(row.get("type"), 20).upper()
    head = f"Form {form} filed with the SEC"
    extra = row.get("items") or row.get("description")    # not in the documented payload; kept if FMP adds it
    if isinstance(extra, list):
        extra = ", ".join(str(x) for x in extra)
    extra = _clean(extra, 300)
    return f"{head}: {extra}" if extra else head


def parse_filings(sym: str, rows: Any, cap: int, forms: tuple[str, ...]) -> tuple[list[dict], int]:
    """(items, dropped) from /api/v3/sec_filings/{sym} rows (type, fillingDate, acceptedDate, link, finalLink):
    the kept forms only, each needing a link and a time."""
    if not isinstance(rows, list):
        return [], 0
    keep = {f.upper() for f in forms}
    rows = [r for r in rows if isinstance(r, dict) and _clean(r.get("type"), 20).upper() in keep]
    items = []
    for r in rows[:cap]:
        url = (r.get("finalLink") or r.get("link") or "").strip()
        at = fmp_time_to_utc(r.get("acceptedDate"), midnight_is_date=True) or \
            fmp_time_to_utc(r.get("fillingDate"), midnight_is_date=True)
        if not url or at is None:
            continue
        items.append({"kind": KIND_FILING, "ticker": sym, "headline": filing_headline(r), "summary": None,
                      "source": "SEC", "url": url, "published_at": at, "category": None})
    return items, max(0, len(rows) - cap)


# ---------------------------------------------------------------- requests

class Pacer:
    """At most `rps` requests a second (sleeps in the calling thread), plus an optional shared limiter."""

    def __init__(self, rps: float, limiter: Callable[[], None] | None = None) -> None:
        self._gap = 1.0 / max(float(rps), 0.1)
        self._next = 0.0
        self._lock = threading.Lock()
        self._limiter = limiter

    def wait(self) -> None:
        with self._lock:
            now = _time.monotonic()
            if now < self._next:
                _time.sleep(self._next - now)
            self._next = max(now, self._next) + self._gap
        if self._limiter is not None:
            self._limiter()


class Run:
    """One run's request state and counters (meta)."""

    def __init__(self, get: Getter, params: dict) -> None:
        self.get, self.params = get, params
        self.requests = 0
        self.failed = 0
        self.off: dict[str, str] = {}       # endpoint -> reason
        self.stopped: str | None = None
        self.errors: list[str] = []

    def fetch(self, endpoint: str, path: str, query: dict) -> Any:
        if self.stopped or endpoint in self.off:
            return None
        self.requests += 1
        status, body = self.get(path, query)
        if status in STOP_STATUSES:
            self.stopped = f"{endpoint}: HTTP {status}, run stopped"
            self.errors.append(self.stopped)
        elif status in OFF_STATUSES:
            self.off[endpoint] = f"HTTP {status}"
            self.errors.append(f"{endpoint}: HTTP {status}, off for this run")
        if status != 200 or body is None:
            self.failed += 1
            return None
        return body

    def fetch_ticker(self, sym: str) -> tuple[list[dict], int]:
        """(items, dropped over the caps) for one ticker; sequential requests."""
        p = self.params
        items: list[dict] = []
        dropped = 0
        got, d = parse_news(sym, self.fetch("stock_news", "/api/v3/stock_news",
                                            {"tickers": sym, "limit": int(p["news_per_ticker"])}),
                            int(p["news_per_ticker"]))
        items += got
        dropped += d
        got, d = parse_press(sym, self.fetch("press_releases", f"/api/v3/press-releases/{sym}", {"page": 0}),
                             int(p["press_per_ticker"]), int(p["press_excerpt_chars"]))
        items += got
        dropped += d
        for form in p["filing_requests"]:
            got, d = parse_filings(sym, self.fetch(f"sec_filings {form}", f"/api/v3/sec_filings/{sym}",
                                                   {"type": form, "page": 0}),
                                   int(p["filings_per_ticker"]), tuple(p["filing_forms"]))
            items += got
            dropped += d
        return items, dropped


def default_getter(key: str, params: dict, limiter: Callable[[], None] | None = None) -> Getter:
    pacer = Pacer(float(params["requests_per_second"]), limiter)

    def get(path: str, query: dict) -> tuple[int | None, Any]:
        pacer.wait()
        return fmp_request(path, query, key=key, timeout=float(params["timeout_s"]), use="news archive")

    return get


# ---------------------------------------------------------------- storage

async def _store_ticker(session: AsyncSession, items: list[dict], ticker_company_map: dict[str, str | None],
                        seen_urls: set[str], seen_hashes: set[str], counts: Counter) -> None:
    """Insert one ticker's new items (with their relevance rows); duplicates of any stored row are skipped."""
    for it in items:
        it["hash"] = None if it["kind"] == KIND_FILING else _content_hash(it["headline"], it["summary"])
    urls = [it["url"] for it in items if it["url"] and it["url"] not in seen_urls]
    hashes = list({it["hash"] for it in items if it["hash"]})
    if urls:
        seen_urls.update(r[0] for r in (await session.execute(
            select(MarketNews.source_url).where(MarketNews.source_url.in_(urls)))).all())
    hash_rows: dict[str, tuple[int, bool]] = {}
    if hashes:
        for h, nid, extra in (await session.execute(
                select(MarketNews.content_hash, MarketNews.id, MarketNews.is_extra)
                .where(MarketNews.content_hash.in_(hashes)))).all():
            hash_rows.setdefault(h, (nid, bool(extra)))
        seen_hashes.update(hash_rows)

    for it in items:
        if (it["url"] and it["url"] in seen_urls) or (it["hash"] and it["hash"] in seen_hashes):
            counts["duplicates"] += 1
            # The same company announcement under a second issuer (a joint release): tag the stored EXTRA
            # row with that issuer too. Legacy rows are never touched.
            row = hash_rows.get(it["hash"]) if it["hash"] else None
            if it["kind"] == KIND_PRESS and row and row[1]:
                await _add_issuer(session, row[0], it["ticker"])
            continue
        if it["url"]:
            seen_urls.add(it["url"])
        if it["hash"]:
            seen_hashes.add(it["hash"])
        row = MarketNews(ticker=it["ticker"], headline=it["headline"], summary=it["summary"], source=it["source"],
                         category=it["category"], sentiment_score=None, impact_level=None,
                         published_at=it["published_at"], source_url=it["url"], content_hash=it["hash"],
                         provider=PROVIDER, kind=it["kind"], is_extra=True)
        if it["kind"] == KIND_NEWS:
            for tk, company in ticker_company_map.items():
                score, source = compute_ticker_relevance(tk, company, it["headline"], it["summary"],
                                                         [it["ticker"]], was_searched_ticker=(tk == it["ticker"]))
                if score > 0:
                    row.ticker_relevances.append(NewsTickerRelevance(
                        ticker=tk, relevance_score=Decimal(str(score)), relevance_source=source))
        else:
            row.ticker_relevances.append(NewsTickerRelevance(
                ticker=it["ticker"], relevance_score=Decimal("1.0"), relevance_source=ISSUER_SOURCE))
        session.add(row)
        counts[it["kind"]] += 1


async def _add_issuer(session: AsyncSession, news_id: int, ticker: str) -> None:
    exists = (await session.execute(select(NewsTickerRelevance.id).where(
        NewsTickerRelevance.news_id == news_id, NewsTickerRelevance.ticker == ticker))).first()
    still_extra = (await session.execute(select(MarketNews.id).where(MarketNews.id == news_id, extra_news()))).first()
    if not exists and still_extra:
        session.add(NewsTickerRelevance(news_id=news_id, ticker=ticker, relevance_score=Decimal("1.0"),
                                        relevance_source=ISSUER_SOURCE))


def summary_line(stored: dict[str, int]) -> str:
    return (f"extras stored: {stored.get(KIND_NEWS, 0)} news, {stored.get(KIND_PRESS, 0)} press releases, "
            f"{stored.get(KIND_FILING, 0)} filings")


async def store_extras(session: AsyncSession, tickers: list[str], ticker_company_map: dict[str, str | None], *,
                       get: Getter | None = None, params: dict = NEWS_EXTRAS, key: str | None = None,
                       limiter: Callable[[], None] | None = None) -> dict | None:
    """Fetch and store the extras for `tickers`; commits per ticker. Returns the run's meta, or None when off
    (disabled, or no FMP key and no injected getter). Never raises."""
    key = settings.FMP_API_KEY if key is None else key
    if not params.get("enabled") or not tickers or (get is None and not key):
        return None
    started = _time.monotonic()
    run = Run(get or default_getter(key, params, limiter), params)
    loop = asyncio.get_running_loop()
    counts: Counter = Counter()
    seen_urls: set[str] = set()
    seen_hashes: set[str] = set()
    done = 0
    for sym in tickers:
        if run.stopped:
            break
        try:
            items, dropped = await loop.run_in_executor(None, run.fetch_ticker, sym)
            counts["dropped_over_cap"] += dropped
            await _store_ticker(session, items, ticker_company_map, seen_urls, seen_hashes, counts)
            await session.commit()
            done += 1
        except Exception as e:  # noqa: BLE001 - store-only, never fail the news phase
            await session.rollback()
            msg = f"{sym}: {type(e).__name__}: {_mask(e, key)}"[:200]
            run.errors.append(msg)
            logger.warning("news extras %s", msg)
    stored = {k: counts.get(k, 0) for k in KINDS}
    meta = {"summary": summary_line(stored), "stored": stored, "by_provider": {PROVIDER: sum(stored.values())},
            "duplicates": counts.get("duplicates", 0), "dropped_over_cap": counts.get("dropped_over_cap", 0),
            "tickers": done, "requests": run.requests, "failed_requests": run.failed,
            "seconds": round(_time.monotonic() - started, 1)}
    if run.off:
        meta["endpoints_off"] = run.off
    if run.errors:
        meta["errors"] = run.errors[:20]
    logger.info("News %s (%d requests, %d failed)", meta["summary"], run.requests, run.failed)
    return meta
