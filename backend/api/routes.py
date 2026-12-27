"""EdgeFlow API routes."""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from io import BytesIO

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import Date, cast, select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from db.connection import get_db

logger = logging.getLogger(__name__)


def _jsonable(obj):
    """Recursively convert Decimal/date/datetime for JSON columns."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj
from db.models import (
    AnalystRating,
    UserPreferences,
    DeepOptionsAnalysis,
    IvDaily,
    DiscoveryCandidate,
    EarningsCalendar,
    IndustryRecommendation,
    MarketNews,
    MultibaggerSnapshot,
    MultibaggerUniverse,
    NewsTickerRelevance,
    OptionsSnapshot,
    PipelineRunLog,
    PortfolioPnlSnapshot,
    Position,
    Recommendation,
    RecommendationOutcome,
    ResearchResult,
    Sector,
    StrikeSnapshot,
    UniverseStock,
    Watchlist,
    WatchlistDailySnapshot,
)
from db.news_sets import legacy_news
from services.earnings_calendar import next_earnings, report_before_expiry
from services.exit_watch import Limits, best_price, exit_level, is_open_option, limits as exit_limits, price_paid
from utils.data_sources import DataSourceClient
from utils.labels import action_label
from utils.schemas import (
    AnalystInsiderResponse,
    CandidateApproveRequest,
    CatalystResponse,
    DeepOptionsAnalysisResponse,
    DiscoveryCandidateResponse,
    MarketNewsResponse,
    OptionsSnapshotResponse,
    PipelineDatesResponse,
    PositionCloseRequest,
    PositionCreateRequest,
    PositionResponse,
    PositionUpdateRequest,
    RecommendationResponse,
    ResearchResultResponse,
    RotationBlockedItem,
    RotationCandidate,
    RotationCommitPair,
    RotationCommitRequest,
    RotationCommitResponse,
    RotationGate,
    RotationPreviewItem,
    RotationPreviewRequest,
    RotationPreviewResponse,
    RotationStatusResponse,
    ChartQueryRequest,
    ChartResponse,
    IndustryDetailResponse,
    IndustryForwardPoint,
    IndustryHistoryPoint,
    IndustryRecommendationResponse,
    IndustryTopComponent,
    ScannerDatesResponse,
    ScannerResultResponse,
    ScannerRunResponse,
    ScannerUniverseAddRequest,
    ScannerUniverseItem,
    StrikeSnapshotSaveRequest,
    SuggestedOptionResponse,
    SystemStatusResponse,
    TrendDataPoint,
    TrendResponse,
    UniverseAddRequest,
    UniverseStockResponse,
    UniverseSectorGroup,
    UniverseSummaryResponse,
    WatchlistAddRequest,
    WatchlistChangeItem,
    WatchlistChangesResponse,
    WatchlistItemResponse,
)

router = APIRouter(prefix="/api")


# ── Auth (current user, dev token) ──────────────────────────────────────────

from auth import get_current_user, mint_dev_token  # noqa: E402
from db.models import User  # noqa: E402
from config import settings  # noqa: E402


@router.get("/me")
async def me(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return the currently authenticated user. In LEGACY_MODE this is the
    legacy admin user. Useful as a frontend boot-time call to learn the
    user's id, email, role, and the small subset of preferences that other
    UI components want without a second roundtrip (e.g. risk_profile drives
    the StrikeRecommender's initial tab)."""
    from services.preferences import ensure_preferences

    pref = await ensure_preferences(db, user)
    await db.commit()
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "provider": user.provider,
        "is_active": user.is_active,
        "legacy_mode": settings.LEGACY_MODE,
        "risk_profile": pref.risk_profile,
    }


@router.get("/me/entitlements")
async def my_entitlements(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return the user's tier, feature flags, monthly quotas, and current
    credit balances. Frontend uses this to render the upgrade prompts +
    credit-balance widget. ADMIN tier returns UNLIMITED (sentinel) for
    every numeric field."""
    from services.entitlements import (
        UNLIMITED,
        FEATURE_TO_QUOTA_FIELD,
        get_balances_summary,
        get_entitlements_for,
        get_subscription,
        get_tier_for,
    )
    from dataclasses import asdict

    sub = await get_subscription(db, user)
    tier = get_tier_for(user, sub)
    ent = get_entitlements_for(tier)
    balances = await get_balances_summary(db, user)

    return {
        "tier": tier,
        "tier_label": ent.label,
        "subscription_status": sub.status if sub else "NONE",
        "current_period_end": (
            sub.current_period_end.isoformat()
            if sub and sub.current_period_end
            else None
        ),
        "entitlements": asdict(ent),
        "credits": {
            feature: {
                "balance": balances.get(feature, 0),
                "monthly_quota": getattr(ent, FEATURE_TO_QUOTA_FIELD[feature]),
            }
            for feature in FEATURE_TO_QUOTA_FIELD
        },
        "unlimited_sentinel": UNLIMITED,
    }


@router.get("/me/preferences")
async def get_my_preferences(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Returns the user's full personalization config + the catalog used to
    render the Settings UI in one round-trip (so the frontend doesn't need a
    second call to enumerate signal groups, sectors, alert keys)."""
    from services.preferences import (
        ensure_preferences,
        get_catalog,
        serialize_preferences,
    )

    pref = await ensure_preferences(db, user)
    await db.commit()
    return {
        "preferences": serialize_preferences(pref),
        "catalog": get_catalog(),
    }


@router.put("/me/preferences")
async def update_my_preferences(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Partial update — only the keys present in payload are merged. Returns
    the updated preferences. See services/preferences.py for validation rules."""
    from services.preferences import (
        ensure_preferences,
        serialize_preferences,
        validate_and_merge,
    )

    pref = await ensure_preferences(db, user)
    pref = await validate_and_merge(db, user, payload or {}, pref)
    return {"preferences": serialize_preferences(pref)}


@router.post("/dev/token")
async def dev_token(payload: dict):
    """Mint a short-lived HS256 JWT for local testing. Disabled by default;
    set DEV_TOKEN_ENABLED=true AND JWT_HS256_SECRET=<long-random> to enable."""
    if not settings.DEV_TOKEN_ENABLED:
        raise HTTPException(status_code=403, detail="Dev token endpoint disabled")
    email = (payload or {}).get("email")
    if not email:
        raise HTTPException(status_code=400, detail="email required in body")
    ttl = int((payload or {}).get("ttl_minutes") or 60)
    try:
        token = mint_dev_token(email, ttl_minutes=ttl)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"access_token": token, "token_type": "Bearer", "expires_in": ttl * 60}


# ── Watchlist ───────────────────────────────────────────────────────────────


async def _get_unusual_options_set(db: AsyncSession) -> set[str]:
    """Unusual call volume in the last completed session (shared helper,
    same rule as the daily rotation — services/unusual_options.py)."""
    from services.unusual_options import get_unusual_options_tickers

    return await get_unusual_options_tickers(db)


def _apply_protection(
    item: WatchlistItemResponse,
    unusual_tickers: set[str],
    open_position_tickers: set[str] | None = None,
) -> WatchlistItemResponse:
    """Set rotation_protected flag and reasons on a watchlist response item."""
    reasons: list[str] = []
    if item.is_locked:
        reasons.append("Locked — protected from auto-rotation")
    if item.is_manual:
        reasons.append("Manually added — not subject to auto-rotation")
    if open_position_tickers and item.ticker in open_position_tickers:
        reasons.append("Open position — never rotated out automatically")
    if item.ticker in unusual_tickers:
        reasons.append("Unusual options activity — last session's call volume ≥3x the 20-session average")
    if reasons:
        item.rotation_protected = True
        item.protection_reasons = reasons
    return item


@router.get("/watchlist", response_model=list[WatchlistItemResponse])
async def get_watchlist(
    sector: str | None = Query(None),
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
):
    effective_date = target_date or date.today()
    is_today = effective_date == date.today()

    # Get snapshot statuses for the effective date
    snap_stmt = select(WatchlistDailySnapshot).where(
        WatchlistDailySnapshot.snapshot_date == effective_date,
    )
    if sector:
        snap_stmt = snap_stmt.where(WatchlistDailySnapshot.sector == sector)
    snap_result = await db.execute(snap_stmt)
    snapshots = snap_result.scalars().all()
    status_map: dict[str, str] = {s.ticker: s.status for s in snapshots}
    sector_map: dict[str, str | None] = {s.ticker: s.sector for s in snapshots}

    # Fetch protection inputs once for the annotations
    unusual_tickers = await _get_unusual_options_set(db) if is_today else set()
    if is_today:
        from services.watchlist_manager import get_open_position_tickers

        open_positions = await get_open_position_tickers(db)
    else:
        open_positions = set()

    if is_today:
        # For today: query active watchlist, overlay snapshot statuses,
        # then also append REMOVED items from snapshot
        stmt = (
            select(Watchlist)
            .options(selectinload(Watchlist.sector))
            .where(Watchlist.is_active.is_(True))
        )
        if sector:
            stmt = stmt.join(Watchlist.sector).where(Sector.name == sector)

        result = await db.execute(stmt)
        items = result.scalars().all()

        response = []
        seen_tickers: set[str] = set()
        for item in items:
            sector_name = item.sector.name if item.sector else None
            status = status_map.get(item.ticker, "EXISTING")
            response.append(
                WatchlistItemResponse(
                    id=item.id,
                    ticker=item.ticker,
                    company_name=item.company_name or "",
                    sector=sector_name,
                    added_date=item.added_date,
                    is_active=item.is_active,
                    is_manual=item.is_manual,
                    is_locked=item.is_locked,
                    entry_reason=item.entry_reason,
                    status=status,
                )
            )
            seen_tickers.add(item.ticker)

        # Append REMOVED items from snapshot that aren't in active watchlist
        for snap in snapshots:
            if snap.status == "REMOVED" and snap.ticker not in seen_tickers:
                # Look up watchlist metadata for removed ticker
                wl_result = await db.execute(
                    select(Watchlist)
                    .options(selectinload(Watchlist.sector))
                    .where(Watchlist.ticker == snap.ticker)
                    .order_by(Watchlist.added_date.desc())
                    .limit(1)
                )
                wl_row = wl_result.scalar_one_or_none()
                response.append(
                    WatchlistItemResponse(
                        id=wl_row.id if wl_row else 0,
                        ticker=snap.ticker,
                        company_name=wl_row.company_name or "" if wl_row else "",
                        sector=snap.sector,
                        added_date=wl_row.added_date if wl_row else effective_date,
                        is_active=False,
                        is_manual=wl_row.is_manual if wl_row else False,
                        is_locked=wl_row.is_locked if wl_row else False,
                        entry_reason=wl_row.entry_reason if wl_row else None,
                        status="REMOVED",
                    )
                )
        return [_apply_protection(r, unusual_tickers, open_positions) for r in response]
    else:
        # Historical: drive entirely from snapshots, join Watchlist for metadata
        all_tickers = [s.ticker for s in snapshots]
        wl_result = await db.execute(
            select(Watchlist)
            .options(selectinload(Watchlist.sector))
            .where(Watchlist.ticker.in_(all_tickers))
        )
        wl_map: dict[str, Watchlist] = {}
        for wl in wl_result.scalars().all():
            # Keep the most recent entry per ticker
            if wl.ticker not in wl_map or (wl.added_date and wl.added_date > wl_map[wl.ticker].added_date):
                wl_map[wl.ticker] = wl

        response = []
        for snap in snapshots:
            wl = wl_map.get(snap.ticker)
            response.append(
                WatchlistItemResponse(
                    id=wl.id if wl else 0,
                    ticker=snap.ticker,
                    company_name=wl.company_name or "" if wl else "",
                    sector=snap.sector or (wl.sector.name if wl and wl.sector else None),
                    added_date=wl.added_date if wl else effective_date,
                    is_active=snap.status != "REMOVED",
                    is_manual=wl.is_manual if wl else False,
                    is_locked=wl.is_locked if wl else False,
                    entry_reason=wl.entry_reason if wl else None,
                    status=snap.status,
                )
            )
        return [_apply_protection(r, unusual_tickers) for r in response]


# ── Watchlist manual add/remove ─────────────────────────────────────────────


@router.post("/watchlist", response_model=WatchlistItemResponse, status_code=201)
async def add_to_watchlist(
    body: WatchlistAddRequest,
    db: AsyncSession = Depends(get_db),
):
    import asyncio

    ticker = body.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="Ticker is required")

    # Check if already active
    existing = await db.execute(
        select(Watchlist).where(Watchlist.ticker == ticker, Watchlist.is_active.is_(True))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"{ticker} is already on the watchlist")

    # Fetch company name + sector via yfinance
    client = DataSourceClient()
    try:
        loop = asyncio.get_event_loop()
        stock_data = await loop.run_in_executor(None, client.get_stock_data, ticker)
        company_name = stock_data.get("company_name", ticker) if stock_data else ticker
    finally:
        client.close()

    # Auto-detect EdgeFlow sector from yfinance sector/industry
    from services.universe_discoverer import YFINANCE_SECTOR_MAP

    sector_id = None
    sector_name = None
    if stock_data:
        yf_sector = stock_data.get("sector") or ""
        yf_industry = stock_data.get("industry") or ""
        edgeflow_sector = YFINANCE_SECTOR_MAP.get(yf_sector)
        # Refine: semiconductor industry overrides to AI/Semiconductors
        if "semiconductor" in yf_industry.lower() or "chip" in yf_industry.lower():
            edgeflow_sector = "AI/Semiconductors"
        if edgeflow_sector:
            row = await db.execute(
                select(Sector).where(Sector.name == edgeflow_sector)
            )
            sector_obj = row.scalar_one_or_none()
            if sector_obj:
                sector_id = sector_obj.id
                sector_name = sector_obj.name

    from services.watchlist_manager import record_snapshot_change

    wl = Watchlist(
        ticker=ticker,
        company_name=company_name,
        sector_id=sector_id,
        added_date=date.today(),
        is_active=True,
        is_manual=True,
        entry_reason="manually added",
    )
    db.add(wl)
    await record_snapshot_change(db, ticker, "NEW_ENTRANT", sector_name)
    await db.commit()
    await db.refresh(wl)

    return WatchlistItemResponse(
        id=wl.id,
        ticker=wl.ticker,
        company_name=wl.company_name or "",
        sector=sector_name,
        added_date=wl.added_date,
        is_active=True,
        is_manual=True,
        is_locked=wl.is_locked,
        entry_reason=wl.entry_reason,
        status="EXISTING",
    )


@router.delete("/watchlist/{ticker}")
async def remove_from_watchlist(
    ticker: str,
    db: AsyncSession = Depends(get_db),
):
    from services.watchlist_manager import record_snapshot_change

    result = await db.execute(
        select(Watchlist)
        .options(selectinload(Watchlist.sector))
        .where(
            Watchlist.ticker == ticker.upper(),
            Watchlist.is_active.is_(True),
            Watchlist.is_manual.is_(True),
        )
    )
    wl = result.scalar_one_or_none()
    if not wl:
        raise HTTPException(status_code=404, detail=f"No manual entry found for {ticker.upper()}")

    wl.is_active = False
    wl.removed_date = date.today()
    wl.exit_reason = "manually removed"
    await record_snapshot_change(
        db, wl.ticker, "REMOVED", wl.sector.name if wl.sector else None,
    )
    await db.commit()
    return {"status": "removed", "ticker": ticker.upper()}


@router.put("/watchlist/{ticker}/lock")
async def toggle_lock(
    ticker: str,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Watchlist).where(
            Watchlist.ticker == ticker.upper(),
            Watchlist.is_active.is_(True),
        )
    )
    wl = result.scalar_one_or_none()
    if not wl:
        raise HTTPException(status_code=404, detail=f"No active entry for {ticker.upper()}")

    wl.is_locked = not wl.is_locked
    await db.commit()
    return {"ticker": ticker.upper(), "is_locked": wl.is_locked}


# ── Watchlist rotate-out (manual swap + on-demand recommendation) ───────────

# Module-level state for the background recommendation-generation worker.
# Mutated in place (never reassigned) so polling reads stay coherent — same
# pattern as multibagger_scanner.scanner_run_state. ``tickers``: ticker -> pending|analyzing|
# done|error; ``errors``: ticker -> message.
_rotation_run_state: dict = {
    "running": False,
    "started_at": None,
    "tickers": {},
    "errors": {},
}


async def _run_rotation_analysis_background(added_tickers: list[str]):
    """Generate a fresh recommendation for each rotated-in ticker.

    Mirrors the /research refresh chain (ratings → earnings → news → options →
    analyze_single) but persists to the shared ``recommendations`` table via
    ``persist_revision`` instead of ``research_results``. One DataSourceClient
    is reused; each ticker gets its own session so a single failure doesn't
    abort the batch.
    """
    from db.connection import async_session
    from services.analyst_tracker import AnalystTracker
    from services.earnings_calendar import EarningsCalendarService
    from services.news_scanner import NewsScanner
    from services.options_analyzer import OptionsAnalyzer
    from services.recommendation_engine import RecommendationEngine

    _rotation_run_state["running"] = True
    _rotation_run_state["started_at"] = datetime.utcnow().isoformat()
    client = DataSourceClient()
    try:
        for ticker in added_tickers:
            _rotation_run_state["tickers"][ticker] = "analyzing"
            try:
                async with async_session() as session:
                    tracker = AnalystTracker(session, client)
                    earnings_svc = EarningsCalendarService(session, client)
                    scanner = NewsScanner(session, client)
                    analyzer = OptionsAnalyzer(session, client)

                    # Company name for news relevance scoring (best-effort).
                    cn_res = await session.execute(
                        select(UniverseStock.company_name).where(
                            UniverseStock.ticker == ticker
                        )
                    )
                    company_name = cn_res.scalar_one_or_none()

                    # Refresh per-ticker data — each step is non-fatal so the
                    # recommendation can still be generated from existing data.
                    try:
                        await tracker.scan_ratings([ticker])
                    except Exception:
                        logger.exception("Rotation: ratings refresh failed for %s", ticker)
                    try:
                        await earnings_svc.refresh_calendar([ticker])
                    except Exception:
                        logger.exception("Rotation: earnings refresh failed for %s", ticker)
                    try:
                        cmap = {ticker: company_name} if company_name else {}
                        await scanner.scan_news([ticker], cmap)
                    except Exception:
                        logger.exception("Rotation: news refresh failed for %s", ticker)
                    try:
                        await analyzer.analyze_ticker(ticker)
                    except Exception:
                        logger.exception("Rotation: options refresh failed for %s", ticker)

                    await session.commit()

                    engine = RecommendationEngine(
                        session, client, tracker, earnings_svc, scanner, analyzer,
                    )
                    result = await engine.analyze_single(ticker)
                    # persist_revision commits its own session internally.
                    await engine.persist_revision(
                        ticker, result, reason="watchlist_rotation"
                    )
                _rotation_run_state["tickers"][ticker] = "done"
            except Exception as e:
                logger.exception("Rotation analysis failed for %s", ticker)
                _rotation_run_state["tickers"][ticker] = "error"
                _rotation_run_state["errors"][ticker] = str(e)
    finally:
        client.close()
        _rotation_run_state["running"] = False


@router.post("/watchlist/rotate-out/preview", response_model=RotationPreviewResponse)
async def rotate_out_preview(
    body: RotationPreviewRequest,
    user: User = Depends(get_current_user),
):
    """Preview a manual rotate-out.

    For each selected ticker: evaluate the 'strong imminent potential' gate
    (hard block) and propose the strongest next-in-line replacement candidate.
    Read-only — runs in its own session that is never committed, so the
    ``score_candidates`` call's lazy ``company_name`` backfill is discarded
    on session close.
    """
    from db.connection import async_session
    from services.earnings_calendar import EarningsCalendarService
    from services.watchlist_manager import WatchlistManager, get_open_position_tickers

    requested = list(dict.fromkeys(
        t.strip().upper() for t in body.tickers if t and t.strip()
    ))
    if not requested:
        return RotationPreviewResponse(items=[])

    client = DataSourceClient()
    try:
        async with async_session() as session:
            manager = WatchlistManager(session, client)
            earnings_svc = EarningsCalendarService(session, client)

            active = {w.ticker for w in await manager.get_active_watchlist()}
            valid = [t for t in requested if t in active]

            unusual = await manager._get_unusual_options_tickers()
            open_positions = await get_open_position_tickers(session)
            proposals = await manager.propose_replacements(valid) if valid else {}

            items: list[RotationPreviewItem] = []
            for t in requested:
                if t not in active:
                    items.append(RotationPreviewItem(
                        ticker=t,
                        gate=RotationGate(
                            blocked=True, reasons=["Not on the active watchlist"]
                        ),
                        candidate=None,
                    ))
                    continue
                gate = await manager.evaluate_rotation_gate(
                    t, unusual_tickers=unusual, earnings_service=earnings_svc,
                    open_position_tickers=open_positions,
                )
                cand = (proposals.get(t) or [None])[0]
                items.append(RotationPreviewItem(
                    ticker=t,
                    gate=RotationGate(blocked=gate["blocked"], reasons=gate["reasons"]),
                    candidate=RotationCandidate(**cand) if cand else None,
                ))
            return RotationPreviewResponse(items=items)
    finally:
        client.close()


@router.post("/watchlist/rotate-out/commit", response_model=RotationCommitResponse)
async def rotate_out_commit(
    body: RotationCommitRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
):
    """Commit a manual rotate-out.

    Re-validates the imminent-potential gate server-side (hard block — never
    trust the client), then for each allowed pair: removes the outgoing ticker
    (auto or manual — its own logic, unlike ``DELETE /watchlist/{ticker}``
    which only removes manual entries), adds the candidate as a grace-locked
    entry (``is_locked=True`` so the next daily rotation won't evict it),
    records scoped daily snapshots, and kicks off background recommendation
    generation for the new tickers.
    """
    import asyncio

    from db.connection import async_session
    from services.earnings_calendar import EarningsCalendarService
    from services.universe_discoverer import YFINANCE_SECTOR_MAP
    from services.watchlist_manager import (
        GRACE_LOCK_REASON,
        WatchlistManager,
        get_open_position_tickers,
        record_snapshot_change,
    )

    if _rotation_run_state["running"]:
        return RotationCommitResponse(status="already_running")

    # Normalize + de-dup: first add wins per remove, and an add is used once.
    pairs: list[tuple[str, str]] = []
    seen_remove: set[str] = set()
    seen_add: set[str] = set()
    for p in body.pairs:
        rem = (p.remove or "").strip().upper()
        add = (p.add or "").strip().upper()
        if not rem or not add or add == rem:
            continue
        if rem in seen_remove or add in seen_add:
            continue
        seen_remove.add(rem)
        seen_add.add(add)
        pairs.append((rem, add))

    if not pairs:
        return RotationCommitResponse(status="no_op")

    # Claim the rotation lock atomically — there is no `await` between the
    # `running` guard above and this assignment, so two concurrent commits
    # cannot both pass. Released in `finally` unless we hand off to the worker
    # (which clears it when it finishes).
    _rotation_run_state["running"] = True
    analysis_started = False

    today = date.today()
    client = DataSourceClient()
    committed: list[RotationCommitPair] = []
    blocked: list[RotationBlockedItem] = []
    try:
        async with async_session() as session:
            manager = WatchlistManager(session, client)
            earnings_svc = EarningsCalendarService(session, client)
            unusual = await manager._get_unusual_options_tickers()
            open_positions = await get_open_position_tickers(session)

            active_rows = await manager.get_active_watchlist()
            active_map = {w.ticker: w for w in active_rows}
            active_set = set(active_map)

            for rem, add in pairs:
                if rem not in active_set:
                    blocked.append(RotationBlockedItem(
                        ticker=rem, reasons=["Not on the active watchlist"]
                    ))
                    continue
                if add in active_set:
                    blocked.append(RotationBlockedItem(
                        ticker=rem, reasons=[f"{add} is already on the watchlist"]
                    ))
                    continue

                gate = await manager.evaluate_rotation_gate(
                    rem, unusual_tickers=unusual, earnings_service=earnings_svc,
                    open_position_tickers=open_positions,
                )
                if gate["blocked"]:
                    blocked.append(RotationBlockedItem(
                        ticker=rem, reasons=gate["reasons"]
                    ))
                    continue

                # ---- removal (handles auto entries too) ----
                rem_row = active_map[rem]
                rem_row.is_active = False
                rem_row.removed_date = today
                rem_row.exit_reason = "rotated out (manual)"
                rem_sector = rem_row.sector.name if rem_row.sector else None

                # ---- resolve company + sector for the incoming ticker ----
                us_res = await session.execute(
                    select(UniverseStock)
                    .options(selectinload(UniverseStock.sector))
                    .where(UniverseStock.ticker == add)
                )
                us = us_res.scalar_one_or_none()
                company_name = us.company_name if us else None
                sector_id = us.sector_id if us else None
                add_sector = us.sector.name if us and us.sector else None

                # Fallback to yfinance if the ticker isn't in the universe.
                if sector_id is None or not company_name:
                    loop = asyncio.get_event_loop()
                    stock_data = await loop.run_in_executor(
                        None, client.get_stock_data, add
                    )
                    if stock_data:
                        company_name = company_name or stock_data.get("company_name") or add
                        if sector_id is None:
                            yf_sector = stock_data.get("sector") or ""
                            yf_industry = (stock_data.get("industry") or "").lower()
                            ef_sector = YFINANCE_SECTOR_MAP.get(yf_sector)
                            if "semiconductor" in yf_industry or "chip" in yf_industry:
                                ef_sector = "AI/Semiconductors"
                            if ef_sector:
                                srow = await session.execute(
                                    select(Sector).where(Sector.name == ef_sector)
                                )
                                sobj = srow.scalar_one_or_none()
                                if sobj:
                                    sector_id = sobj.id
                                    add_sector = sobj.name

                # ---- addition (resurrect-or-insert, grace-locked) ----
                # Grace lock: expires after config.LOCK_DAYS trading days.
                entry_reason = GRACE_LOCK_REASON
                dup_res = await session.execute(
                    select(Watchlist).where(
                        Watchlist.ticker == add,
                        Watchlist.added_date == today,
                    )
                )
                dup = dup_res.scalar_one_or_none()
                if dup:
                    dup.is_active = True
                    dup.removed_date = None
                    dup.is_locked = True
                    dup.exit_reason = None
                    dup.weak_days = 0
                    dup.entry_reason = entry_reason
                    if sector_id is not None:
                        dup.sector_id = sector_id
                    if company_name:
                        dup.company_name = company_name
                else:
                    session.add(Watchlist(
                        ticker=add,
                        company_name=company_name,
                        sector_id=sector_id,
                        added_date=today,
                        is_active=True,
                        is_locked=True,
                        entry_reason=entry_reason,
                    ))

                # ---- daily snapshot: this change's own rows (others kept) ----
                await record_snapshot_change(session, rem, "REMOVED", rem_sector, today)
                await record_snapshot_change(session, add, "NEW_ENTRANT", add_sector, today)

                committed.append(RotationCommitPair(remove=rem, add=add))

            await session.commit()

        if committed:
            added = [c.add for c in committed]
            # Seed per-ticker state so the status poller sees the new run.
            _rotation_run_state["tickers"] = {t: "pending" for t in added}
            _rotation_run_state["errors"] = {}
            background_tasks.add_task(_run_rotation_analysis_background, added)
            analysis_started = True
    finally:
        client.close()
        # If we never handed off to the worker, release the lock we claimed.
        if not analysis_started:
            _rotation_run_state["running"] = False

    return RotationCommitResponse(
        status="committed" if committed else "no_op",
        committed=committed,
        blocked=blocked,
        analysis_started=analysis_started,
    )


@router.get("/watchlist/rotate-out/status", response_model=RotationStatusResponse)
async def rotate_out_status():
    """Poll the rotate-out background analysis state."""
    return RotationStatusResponse(
        running=_rotation_run_state["running"],
        started_at=_rotation_run_state["started_at"],
        tickers=dict(_rotation_run_state["tickers"]),
        errors=dict(_rotation_run_state["errors"]),
    )


# ── Watchlist history ───────────────────────────────────────────────────────


@router.get("/watchlist/history")
async def get_watchlist_history(
    ticker: str | None = Query(None),
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
):
    cutoff = date.today() - timedelta(days=days)
    stmt = (
        select(WatchlistDailySnapshot)
        .where(WatchlistDailySnapshot.snapshot_date >= cutoff)
        .order_by(WatchlistDailySnapshot.snapshot_date.desc())
    )
    if ticker:
        stmt = stmt.where(WatchlistDailySnapshot.ticker == ticker.upper())

    result = await db.execute(stmt)
    snapshots = result.scalars().all()

    return [
        {
            "snapshot_date": s.snapshot_date,
            "ticker": s.ticker,
            "status": s.status,
            "sector": s.sector,
        }
        for s in snapshots
    ]


# ── Watchlist changes (entrants / exiters) ─────────────────────────────────


@router.get("/watchlist/changes", response_model=WatchlistChangesResponse)
async def get_watchlist_changes(
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
):
    effective_date = target_date or date.today()
    stmt = select(WatchlistDailySnapshot).where(
        WatchlistDailySnapshot.snapshot_date == effective_date,
        WatchlistDailySnapshot.status.in_(["NEW_ENTRANT", "REMOVED"]),
    )
    result = await db.execute(stmt)
    changes = result.scalars().all()

    # Look up entry_reason / exit_reason from the Watchlist table
    change_tickers = [c.ticker for c in changes]
    reason_map: dict[str, str | None] = {}
    if change_tickers:
        wl_result = await db.execute(
            select(Watchlist).where(Watchlist.ticker.in_(change_tickers))
        )
        for wl in wl_result.scalars().all():
            # Entrants: added_date matches effective_date
            if wl.added_date == effective_date and wl.entry_reason:
                reason_map.setdefault(f"entry:{wl.ticker}", wl.entry_reason)
            # Exiters: removed_date matches effective_date
            if wl.removed_date == effective_date and wl.exit_reason:
                reason_map.setdefault(f"exit:{wl.ticker}", wl.exit_reason)

    return WatchlistChangesResponse(
        date=effective_date,
        entrants=[
            WatchlistChangeItem(
                ticker=c.ticker,
                sector=c.sector,
                reason=reason_map.get(f"entry:{c.ticker}"),
            )
            for c in changes if c.status == "NEW_ENTRANT"
        ],
        exiters=[
            WatchlistChangeItem(
                ticker=c.ticker,
                sector=c.sector,
                reason=reason_map.get(f"exit:{c.ticker}"),
            )
            for c in changes if c.status == "REMOVED"
        ],
    )


# ── Pipeline dates ─────────────────────────────────────────────────────────


@router.get("/pipeline-dates", response_model=PipelineDatesResponse)
async def get_pipeline_dates(db: AsyncSession = Depends(get_db)):
    cutoff = date.today() - timedelta(days=90)
    stmt = (
        select(func.distinct(WatchlistDailySnapshot.snapshot_date))
        .where(WatchlistDailySnapshot.snapshot_date >= cutoff)
        .order_by(WatchlistDailySnapshot.snapshot_date.desc())
    )
    result = await db.execute(stmt)
    dates = [row[0] for row in result.all()]
    return PipelineDatesResponse(dates=dates)


# ── Recommendations ─────────────────────────────────────────────────────────


async def _ticker_sector_map(
    db: AsyncSession, tickers: list[str]
) -> dict[str, str]:
    """Build ticker → sector name map for the given tickers."""
    if not tickers:
        return {}
    result = await db.execute(
        select(UniverseStock.ticker, Sector.name)
        .join(Sector, UniverseStock.sector_id == Sector.id)
        .where(UniverseStock.ticker.in_(tickers))
    )
    return {ticker: sector for ticker, sector in result.all()}


def _attach_sectors(
    recs: list[Recommendation], sector_map: dict[str, str]
) -> list[RecommendationResponse]:
    out: list[RecommendationResponse] = []
    for rec in recs:
        resp = RecommendationResponse.model_validate(rec)
        resp.sector = sector_map.get(rec.ticker)
        out.append(resp)
    return out


def _apply_signal_weights_to_response(
    resp: RecommendationResponse, weights: dict[str, float]
) -> RecommendationResponse:
    """In-place set weighted_conviction_score, weighted_action, and replace
    `signals` with weighted variants so the UI's signal-bullet list shows
    the user's adjusted points. Idempotent for weight=1 across the board."""
    from services.preferences import apply_signal_weights

    raw_conv = float(resp.conviction_score) if resp.conviction_score is not None else 0.0
    new_conv, new_action, weighted_signals = apply_signal_weights(
        raw_conv, resp.action, resp.signals, weights,
    )
    resp.weighted_conviction_score = Decimal(str(round(new_conv, 2)))
    resp.weighted_action = new_action
    if resp.signals is not None:
        resp.signals = weighted_signals
    return resp


@router.get("/recommendations", response_model=list[RecommendationResponse])
async def get_recommendations(
    action: str | None = Query(None),
    min_conviction: float | None = Query(None, ge=0, le=100),
    target_date: date | None = Query(None, alias="date"),
    sort: str = Query("conviction", pattern="^(conviction|revised_at)$"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Returns today's (or given-date) recommendations. Each row is also
    re-weighted by the caller's signal_group_weights — `weighted_conviction_score`
    and `weighted_action` reflect the personalization, while raw
    `conviction_score` / `action` preserve the engine's neutral output.

    `sort=conviction` (default) orders by weighted conviction desc.
    `sort=revised_at` orders by revision recency desc, conviction as tiebreaker;
    the weighted re-sort is suppressed so recently-rewritten recs stay on top.
    """
    from services.preferences import (
        ensure_preferences,
        get_signal_group_weights,
    )

    effective_date = target_date or date.today()
    stmt = (
        select(Recommendation)
        .options(selectinload(Recommendation.suggested_options))
        .where(Recommendation.recommendation_date == effective_date)
    )
    if sort == "revised_at":
        stmt = stmt.order_by(
            Recommendation.revised_at.desc().nulls_last(),
            Recommendation.conviction_score.desc(),
        )
    else:
        stmt = stmt.order_by(Recommendation.conviction_score.desc())
    if action:
        stmt = stmt.where(Recommendation.action == action.upper())
    if min_conviction is not None:
        stmt = stmt.where(Recommendation.conviction_score >= min_conviction)

    result = await db.execute(stmt)
    recs = result.scalars().all()
    sector_map = await _ticker_sector_map(db, [r.ticker for r in recs])
    out = _attach_sectors(recs, sector_map)

    pref = await ensure_preferences(db, user)
    await db.commit()
    weights = get_signal_group_weights(pref)
    for resp in out:
        _apply_signal_weights_to_response(resp, weights)
    # Personalized weighted re-sort only applies to conviction-mode. In
    # revised_at-mode the user wants recency, so leave SQL order intact.
    if sort == "conviction":
        out.sort(
            key=lambda r: float(r.weighted_conviction_score or r.conviction_score or 0),
            reverse=True,
        )
    return out


@router.get("/recommendations/{ticker}", response_model=list[RecommendationResponse])
async def get_recommendations_by_ticker(
    ticker: str,
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from services.preferences import (
        ensure_preferences,
        get_signal_group_weights,
    )

    stmt = (
        select(Recommendation)
        .options(selectinload(Recommendation.suggested_options))
        .where(Recommendation.ticker == ticker.upper())
    )
    if target_date:
        stmt = stmt.where(Recommendation.recommendation_date == target_date)
    else:
        cutoff = date.today() - timedelta(days=30)
        stmt = stmt.where(Recommendation.recommendation_date >= cutoff)
    stmt = stmt.order_by(Recommendation.recommendation_date.desc())
    result = await db.execute(stmt)
    recs = result.scalars().all()
    if not recs:
        raise HTTPException(status_code=404, detail=f"No recommendations found for {ticker.upper()}")
    sector_map = await _ticker_sector_map(db, [ticker.upper()])
    out = _attach_sectors(recs, sector_map)

    pref = await ensure_preferences(db, user)
    await db.commit()
    weights = get_signal_group_weights(pref)
    for resp in out:
        _apply_signal_weights_to_response(resp, weights)
    return out


# ── News ────────────────────────────────────────────────────────────────────


@router.get("/news")
async def get_news(
    ticker: str | None = Query(None),
    mode: str = Query("general"),
    category: str | None = Query(None),
    impact_level: str | None = Query(None),
    industry: str | None = Query(None),
    min_relevance: float = Query(0.3, ge=0.0, le=1.0),
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    # Resolve industry → list of universe tickers in that sector
    industry_tickers: list[str] | None = None
    if industry:
        ind_result = await db.execute(
            select(UniverseStock.ticker)
            .join(Sector, UniverseStock.sector_id == Sector.id)
            .where(Sector.name == industry, UniverseStock.is_active.is_(True))
        )
        industry_tickers = [row[0] for row in ind_result.all()]
        if not industry_tickers:
            return []

    if mode == "ticker" and ticker:
        # Join through relevance table — find all news relevant to this ticker
        stmt = (
            select(MarketNews)
            .join(NewsTickerRelevance)
            .where(
                NewsTickerRelevance.ticker == ticker.upper(),
                NewsTickerRelevance.relevance_score >= min_relevance,
            )
            .options(selectinload(MarketNews.ticker_relevances))
            .order_by(MarketNews.published_at.desc())
            .limit(limit)
        )
        if industry_tickers is not None:
            stmt = stmt.where(NewsTickerRelevance.ticker.in_(industry_tickers))
    elif mode == "watchlist":
        # Find news relevant to any active watchlist ticker
        active_result = await db.execute(
            select(Watchlist.ticker).where(Watchlist.is_active.is_(True))
        )
        watchlist_tickers = [row[0] for row in active_result.all()]
        if not watchlist_tickers:
            return []
        scope_tickers = watchlist_tickers
        if industry_tickers is not None:
            scope_tickers = [t for t in watchlist_tickers if t in set(industry_tickers)]
            if not scope_tickers:
                return []
        stmt = (
            select(MarketNews)
            .join(NewsTickerRelevance)
            .where(
                NewsTickerRelevance.ticker.in_(scope_tickers),
                NewsTickerRelevance.relevance_score >= min_relevance,
            )
            .options(selectinload(MarketNews.ticker_relevances))
            .order_by(MarketNews.published_at.desc())
            .limit(limit)
        )
    else:
        # General mode — original behavior. Industry filter still routes through
        # the relevance table to scope articles to tickers in that sector.
        if industry_tickers is not None:
            stmt = (
                select(MarketNews)
                .join(NewsTickerRelevance)
                .where(
                    NewsTickerRelevance.ticker.in_(industry_tickers),
                    NewsTickerRelevance.relevance_score >= min_relevance,
                )
                .options(selectinload(MarketNews.ticker_relevances))
                .order_by(MarketNews.published_at.desc())
                .limit(limit)
            )
            if ticker:
                stmt = stmt.where(MarketNews.ticker == ticker.upper())
        else:
            stmt = (
                select(MarketNews)
                .options(selectinload(MarketNews.ticker_relevances))
                .order_by(MarketNews.published_at.desc())
                .limit(limit)
            )
            if ticker:
                stmt = stmt.where(MarketNews.ticker == ticker.upper())

    stmt = stmt.where(legacy_news())
    if category:
        stmt = stmt.where(MarketNews.category == category.upper())
    if impact_level:
        stmt = stmt.where(MarketNews.impact_level == impact_level.upper())

    result = await db.execute(stmt)
    news_items = result.scalars().unique().all()
    return [MarketNewsResponse.from_news(n) for n in news_items]


@router.get("/news/breaking")
async def get_breaking_news_route(
    hours: int = Query(4, ge=1, le=48),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Material headlines (same rule as the intraday rescore) for watchlist +
    held tickers in the last `hours`, newest first, with today's rec and its
    revision diff when that headline triggered a rescore."""
    from services.breaking_news import get_breaking_news
    return await get_breaking_news(db, user.id, hours, limit)


# ── Analysts and insiders (page context) ───────────────────────────────


@router.get("/analysts/{ticker}", response_model=AnalystInsiderResponse)
async def get_analysts_and_insiders(ticker: str, db: AsyncSession = Depends(get_db)):
    """Rating and price-target changes of the last 90 days, and open-market insider trades of the last 90."""
    import asyncio

    from services.analyst_tracker import insider_summary, merge_for_display

    ticker = ticker.strip().upper()
    now = datetime.now(timezone.utc)
    rows = (await db.execute(select(AnalystRating).where(
        AnalystRating.ticker == ticker, AnalystRating.published_at >= now - timedelta(days=90)))).scalars().all()
    # An empty list is a provider that did not answer: a listed company always has some filing.
    trades: list[dict] | None
    try:
        trades = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
            None, DataSourceClient().get_insider_trades, ticker), 20)
    except Exception:  # noqa: BLE001 - the ratings are still worth showing
        trades = None
    return {"ticker": ticker, "ratings": merge_for_display(list(rows)), "insiders": insider_summary(trades or None, now.date())}


# ── Catalysts ───────────────────────────────────────────────────────────────


@router.get("/catalysts", response_model=list[CatalystResponse])
async def get_catalysts(db: AsyncSession = Depends(get_db)):
    today = date.today()
    horizon = today + timedelta(days=14)

    # Only names the user follows: on the watchlist now or before, or held. Since 2026-10-23 the rotation also
    # stores earnings dates of non-watchlist candidates it scores (services/watchlist_manager.py), which must
    # not reach this list.
    followed = select(Watchlist.ticker).union(select(Position.ticker).where(Position.status == "OPEN"))
    stmt = (
        select(EarningsCalendar)
        .where(EarningsCalendar.earnings_date.between(today, horizon))
        .where(EarningsCalendar.ticker.in_(followed))
        .order_by(EarningsCalendar.earnings_date.asc())
    )
    result = await db.execute(stmt)
    earnings = result.scalars().all()

    # Dedup: a ticker can only have one genuine earnings event within the
    # next 14 days. The earnings_calendar table allows duplicates because
    # its natural key is (ticker, earnings_date) — so a date revision from
    # the upstream source creates a NEW row instead of updating the old one.
    # We keep the first occurrence in ASC order (= soonest date), which is
    # almost always the more recently confirmed estimate.
    seen: set[str] = set()
    deduped: list[EarningsCalendar] = []
    for e in earnings:
        if e.ticker in seen:
            continue
        seen.add(e.ticker)
        deduped.append(e)
    earnings = deduped

    response = []
    for e in earnings:
        days_until = (e.earnings_date - today).days

        # Determine window status
        if e.catalyst_window_start and e.catalyst_window_end:
            if today < e.catalyst_window_start:
                window_status = "APPROACHING"
            elif today <= e.catalyst_window_end:
                window_status = "ACTIVE"
            else:
                window_status = "POST"
        else:
            # No explicit window: derive from days_until
            if days_until > 5:
                window_status = "APPROACHING"
            elif days_until >= 0:
                window_status = "ACTIVE"
            else:
                window_status = "POST"

        response.append(
            CatalystResponse(
                ticker=e.ticker,
                earnings_date=e.earnings_date,
                earnings_time=e.earnings_time,
                fiscal_quarter=e.fiscal_quarter,
                consensus_eps=e.consensus_eps,
                days_until=days_until,
                window_status=window_status,
            )
        )

    return response


# ── Reports ──────────────────────────────────────────────────────────────


@router.get("/reports/daily")
async def get_daily_report(
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
):
    """Generate and download a PDF daily analysis report."""
    from services.report_generator import generate_daily_report

    effective_date = target_date or date.today()
    pdf_bytes = await generate_daily_report(effective_date, db)
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=edgeflow-{effective_date}.pdf",
        },
    )


# ── Strike snapshots ──────────────────────────────────────────────────────


@router.post("/strikes/snapshots", status_code=201)
async def save_strike_snapshot(
    body: StrikeSnapshotSaveRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Save current strike scan results for historical review."""
    today = date.today()
    saved = 0

    for ticker, ticker_data in body.results.items():
        current_price = ticker_data.get("current_price")
        # Extract the 3 risk-level pairs as the stored JSON
        results_json = {
            level: ticker_data.get(level)
            for level in ("conservative", "moderate", "aggressive")
            if ticker_data.get(level) is not None
        }

        # Upsert: check for existing row owned by this user (uniqueness is on
        # (snapshot_date, ticker) globally for now; we still scope to the
        # current user when matching so cross-tenant rows don't shadow).
        existing = await db.execute(
            select(StrikeSnapshot).where(
                StrikeSnapshot.snapshot_date == today,
                StrikeSnapshot.ticker == ticker.upper(),
                StrikeSnapshot.user_id == user.id,
            )
        )
        row = existing.scalar_one_or_none()
        if row:
            row.current_price = Decimal(str(round(current_price, 2))) if current_price else None
            row.budget = Decimal(str(body.budget)) if body.budget else None
            row.results = results_json
        else:
            row = StrikeSnapshot(
                user_id=user.id,
                snapshot_date=today,
                ticker=ticker.upper(),
                current_price=Decimal(str(round(current_price, 2))) if current_price else None,
                budget=Decimal(str(body.budget)) if body.budget else None,
                results=results_json,
            )
            db.add(row)
        saved += 1

    await db.commit()
    return {"status": "saved", "snapshot_date": str(today), "tickers_saved": saved}


@router.get("/strikes/snapshots/dates")
async def get_strike_snapshot_dates(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return dates that have saved strike snapshots."""
    stmt = (
        select(func.distinct(StrikeSnapshot.snapshot_date))
        .where(StrikeSnapshot.user_id == user.id)
        .order_by(StrikeSnapshot.snapshot_date.desc())
    )
    result = await db.execute(stmt)
    dates = [row[0] for row in result.all()]
    return {"dates": dates}


@router.get("/strikes/snapshots")
async def get_strike_snapshot(
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Load a saved strike snapshot for a given date."""
    effective_date = target_date or date.today()
    stmt = select(StrikeSnapshot).where(
        StrikeSnapshot.snapshot_date == effective_date,
        StrikeSnapshot.user_id == user.id,
    )
    result = await db.execute(stmt)
    rows = result.scalars().all()

    if not rows:
        raise HTTPException(status_code=404, detail=f"No snapshot found for {effective_date}")

    results: dict[str, dict] = {}
    budget = None
    for row in rows:
        budget = float(row.budget) if row.budget else budget
        results[row.ticker] = {
            "ticker": row.ticker,
            "current_price": float(row.current_price) if row.current_price else None,
            "max_budget": float(row.budget) if row.budget else None,
            **(row.results or {}),
        }

    return {
        "results": results,
        "scanned": len(results),
        "with_results": len(results),
        "snapshot_date": str(effective_date),
        "budget": budget,
    }


# ── Options ─────────────────────────────────────────────────────────────────


@router.get("/options/watchlist/strikes")
async def recommend_strikes_watchlist(
    budget: float | None = Query(None, ge=50, le=100000),
    db: AsyncSession = Depends(get_db),
):
    """Scan all active watchlist tickers for strike recommendations."""
    from services.options_analyzer import OptionsAnalyzer

    # Get active watchlist tickers
    result = await db.execute(
        select(Watchlist).where(Watchlist.is_active.is_(True))
    )
    active = result.scalars().all()
    tickers = [w.ticker for w in active]

    if not tickers:
        return {"results": {}, "scanned": 0, "with_results": 0}

    client = DataSourceClient()
    try:
        analyzer = OptionsAnalyzer(db, client)
        results: dict[str, dict] = {}
        for ticker in tickers:
            try:
                # Up to 60 tickers: MarketData's cached chains only (1 credit each), Yahoo on a miss.
                data = await analyzer.recommend_strikes_all(ticker, budget, consumer="watchlist_strikes")
                # Only include if at least one risk level has results
                has_any = any(
                    data.get(level, {}).get("recommended_call") is not None
                    or data.get(level, {}).get("recommended_put") is not None
                    for level in ("conservative", "moderate", "aggressive")
                )
                if has_any:
                    results[ticker] = data
            except Exception:
                pass  # skip tickers with no options data
        return {
            "results": results,
            "scanned": len(tickers),
            "with_results": len(results),
        }
    finally:
        client.close()


# ── Deep options analysis — declared BEFORE /options/{ticker} to avoid path shadowing ──


def _bias_from_action(action: str | None) -> tuple[str, float]:
    """Map a recommendation action to (directional_bias, conviction magnitude)."""
    if not action:
        return "NEUTRAL", 0.0
    a = action.upper()
    if a in ("STRONG_BUY", "BUY"):
        return "BULLISH", 1.0
    if a in ("STRONG_SELL", "SELL"):
        return "BEARISH", 1.0
    return "NEUTRAL", 0.0


@router.post("/options/deep/{ticker}", response_model=DeepOptionsAnalysisResponse)
async def analyze_options_deep(
    ticker: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Run an expert-level options analysis for a single ticker."""
    import asyncio
    import re

    from services.deep_options_analyzer import DeepOptionsAnalyzer

    ticker = ticker.upper().strip()
    if not re.match(r"^[A-Z]{1,5}$", ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker format")

    client = DataSourceClient()
    try:
        loop = asyncio.get_event_loop()
        stock_data = await loop.run_in_executor(None, client.get_stock_data, ticker)
        if not stock_data or not stock_data.get("price"):
            raise HTTPException(status_code=404, detail=f"No price data for {ticker}")
        company_name = stock_data.get("company_name")

        # Directional bias: prefer latest Recommendation, else latest ResearchResult.
        bias = "NEUTRAL"
        conviction = 0.0
        rec_stmt = (
            select(Recommendation)
            .where(Recommendation.ticker == ticker)
            .order_by(Recommendation.recommendation_date.desc())
            .limit(1)
        )
        rec = (await db.execute(rec_stmt)).scalar_one_or_none()
        if rec:
            bias, _ = _bias_from_action(rec.action)
            conviction = float(rec.conviction_score) if rec.conviction_score is not None else 0.0
        else:
            research_stmt = (
                select(ResearchResult)
                .where(ResearchResult.ticker == ticker)
                .order_by(ResearchResult.analyzed_at.desc())
                .limit(1)
            )
            research = (await db.execute(research_stmt)).scalar_one_or_none()
            if research:
                bias, _ = _bias_from_action(research.action)
                conviction = (
                    float(research.conviction_score)
                    if research.conviction_score is not None else 0.0
                )

        earnings_stmt = (
            select(EarningsCalendar)
            .where(
                EarningsCalendar.ticker == ticker,
                EarningsCalendar.earnings_date >= date.today(),
            )
            .order_by(EarningsCalendar.earnings_date.asc())
            .limit(1)
        )
        ec = (await db.execute(earnings_stmt)).scalar_one_or_none()
        earnings_date = ec.earnings_date if ec else None

        analyzer = DeepOptionsAnalyzer(db, client)
        report = await analyzer.analyze(
            ticker,
            directional_bias=bias,
            conviction_score=conviction,
            earnings_date=earnings_date,
            consumer="options_lab",
        )

        row = DeepOptionsAnalysis(
            user_id=user.id,
            ticker=ticker,
            company_name=company_name,
            stock_price=(
                Decimal(str(report["stock_price"]))
                if report.get("stock_price") is not None else None
            ),
            iv_rank=(
                Decimal(str(report["iv_rank"]))
                if report.get("iv_rank") is not None else None
            ),
            iv_percentile=(
                Decimal(str(report["iv_percentile"]))
                if report.get("iv_percentile") is not None else None
            ),
            directional_bias=report.get("directional_bias"),
            conviction_score=(
                Decimal(str(report["conviction_score"]))
                if report.get("conviction_score") is not None else None
            ),
            verdict=report.get("verdict"),
            greeks_detail=_jsonable(report.get("greeks_detail")),
            vol_structure=_jsonable(report.get("vol_structure")),
            positioning=_jsonable(report.get("positioning")),
            liquidity=_jsonable(report.get("liquidity")),
            strategy=_jsonable(report.get("strategy")),
            hidden_risks=_jsonable(report.get("hidden_risks")),
            iv_score=_jsonable(report.get("iv_score")),
            rationale=report.get("rationale"),
            quote_source=_jsonable(report.get("quote_source")),
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)

        # Cap history at 5 runs per (user, ticker) — drop the oldest beyond that.
        keep_stmt = (
            select(DeepOptionsAnalysis.id)
            .where(
                DeepOptionsAnalysis.ticker == ticker,
                DeepOptionsAnalysis.user_id == user.id,
            )
            .order_by(DeepOptionsAnalysis.analyzed_at.desc())
            .limit(5)
        )
        keep_ids = [i for (i,) in (await db.execute(keep_stmt)).all()]
        if keep_ids:
            stale = (
                await db.execute(
                    select(DeepOptionsAnalysis)
                    .where(
                        DeepOptionsAnalysis.ticker == ticker,
                        DeepOptionsAnalysis.user_id == user.id,
                    )
                    .where(DeepOptionsAnalysis.id.notin_(keep_ids))
                )
            ).scalars().all()
            for old in stale:
                await db.delete(old)
            if stale:
                await db.commit()

        return DeepOptionsAnalysisResponse.model_validate(row)
    finally:
        client.close()


@router.get("/options/deep", response_model=list[DeepOptionsAnalysisResponse])
async def list_deep_options(
    ticker: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Order by execution date (newest day first), then ticker alphabetically,
    # then analyzed_at desc to break ties within the same day + ticker.
    stmt = (
        select(DeepOptionsAnalysis)
        .where(DeepOptionsAnalysis.user_id == user.id)
        .order_by(
            cast(DeepOptionsAnalysis.analyzed_at, Date).desc(),
            DeepOptionsAnalysis.ticker.asc(),
            DeepOptionsAnalysis.analyzed_at.desc(),
        )
    )
    if ticker:
        stmt = stmt.where(DeepOptionsAnalysis.ticker == ticker.upper())
    stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    return [DeepOptionsAnalysisResponse.model_validate(r) for r in result.scalars().all()]


@router.get("/options/deep/{id_}", response_model=DeepOptionsAnalysisResponse)
async def get_deep_options(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(DeepOptionsAnalysis).where(
            DeepOptionsAnalysis.id == id_,
            DeepOptionsAnalysis.user_id == user.id,
        )
    )
    row = res.scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="Deep options analysis not found")
    return DeepOptionsAnalysisResponse.model_validate(row)


@router.delete("/options/deep/{id_}")
async def delete_deep_options(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    res = await db.execute(
        select(DeepOptionsAnalysis).where(
            DeepOptionsAnalysis.id == id_,
            DeepOptionsAnalysis.user_id == user.id,
        )
    )
    row = res.scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="Deep options analysis not found")
    await db.delete(row)
    await db.commit()
    return {"status": "deleted"}


@router.get("/options/{ticker}", response_model=OptionsSnapshotResponse)
async def get_options_snapshot(
    ticker: str,
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(OptionsSnapshot)
        .where(OptionsSnapshot.ticker == ticker.upper())
        .order_by(OptionsSnapshot.snapshot_time.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    snapshot = result.scalars().first()
    if not snapshot:
        raise HTTPException(status_code=404, detail=f"No options snapshot found for {ticker.upper()}")
    return snapshot


@router.get("/options/{ticker}/iv-history")
async def get_iv_history(
    ticker: str,
    days: int = Query(365, ge=30, le=730),
    db: AsyncSession = Depends(get_db),
):
    """Clean daily IV30 and HV20 (iv_daily), oldest first, in percent: the IV cost score's history."""
    since = date.today() - timedelta(days=days)
    rows = await db.execute(
        select(IvDaily.day, IvDaily.iv30, IvDaily.hv20)
        .where(IvDaily.ticker == ticker.upper(), IvDaily.day >= since, IvDaily.iv30.isnot(None))
        .order_by(IvDaily.day)
    )
    return {
        "ticker": ticker.upper(),
        "points": [
            {"day": d.isoformat(), "iv30_pct": round(float(iv) * 100, 1),
             "hv20_pct": round(float(hv) * 100, 1) if hv is not None else None}
            for d, iv, hv in rows.all()
        ],
    }


@router.get("/options/{ticker}/strikes")
async def recommend_strikes(
    ticker: str,
    risk: str | None = Query(None, pattern="^(conservative|moderate|aggressive)$"),
    budget: float | None = Query(None, ge=50, le=100000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """When `risk` is omitted, fall back to the user's saved risk_profile
    preference (default 'moderate' for fresh users). Explicit `?risk=...`
    always wins so the frontend can offer per-call overrides without saving."""
    from services.options_analyzer import OptionsAnalyzer
    from services.preferences import ensure_preferences

    if risk is None:
        pref = await ensure_preferences(db, user)
        risk = pref.risk_profile or "moderate"
        await db.commit()

    client = DataSourceClient()
    try:
        analyzer = OptionsAnalyzer(db, client)
        result = await analyzer.recommend_strikes(ticker.upper(), risk, budget, consumer="strikes")
        return result
    finally:
        client.close()


@router.get("/options/{ticker}/strikes/all")
async def recommend_strikes_all(
    ticker: str,
    budget: float | None = Query(None, ge=50, le=100000),
    db: AsyncSession = Depends(get_db),
):
    from services.options_analyzer import OptionsAnalyzer

    client = DataSourceClient()
    try:
        analyzer = OptionsAnalyzer(db, client)
        result = await analyzer.recommend_strikes_all(ticker.upper(), budget, consumer="strikes")
        return result
    finally:
        client.close()


# ── Trends ─────────────────────────────────────────────────────────────────


def _compute_sma(values: list[float | None], window: int) -> list[float | None]:
    """Compute simple moving average, returning None where window is incomplete."""
    result: list[float | None] = []
    for i in range(len(values)):
        if i < window - 1:
            result.append(None)
            continue
        w = [v for v in values[i - window + 1 : i + 1] if v is not None]
        result.append(round(sum(w) / len(w), 4) if w else None)
    return result


@router.get("/trends/{ticker}", response_model=TrendResponse)
async def get_ticker_trends(
    ticker: str,
    days: int = Query(20, ge=5, le=90),
    sma: int = Query(5, ge=2, le=20),
    db: AsyncSession = Depends(get_db),
):
    """Return daily trend data for a ticker with SMA overlays."""
    t = ticker.upper()
    lookback = days + sma  # extra rows so SMA is populated from first requested day

    # 1. Business-day spine from recommendation dates
    date_stmt = (
        select(Recommendation.recommendation_date)
        .where(Recommendation.ticker == t)
        .distinct()
        .order_by(Recommendation.recommendation_date.desc())
        .limit(lookback)
    )
    date_result = await db.execute(date_stmt)
    all_dates = sorted([row[0] for row in date_result.all()])
    if not all_dates:
        return TrendResponse(ticker=t, days=days, sma_window=sma, data=[])

    start_date = all_dates[0]

    # 2. Recommendations: price, target, conviction, signal_count
    rec_stmt = (
        select(
            Recommendation.recommendation_date,
            Recommendation.current_price,
            Recommendation.target_price,
            Recommendation.conviction_score,
            Recommendation.signal_count,
        )
        .where(Recommendation.ticker == t, Recommendation.recommendation_date >= start_date)
        .order_by(Recommendation.recommendation_date.asc())
    )
    rec_result = await db.execute(rec_stmt)
    rec_rows = {row[0]: row for row in rec_result.all()}

    # 3. News sentiment + article count: daily aggregates via relevance junction
    news_date = cast(MarketNews.published_at, Date)
    news_stmt = (
        select(
            news_date.label("news_date"),
            func.avg(MarketNews.sentiment_score).label("avg_sent"),
            func.count(MarketNews.id).label("article_count"),
        )
        .join(NewsTickerRelevance)
        .where(
            NewsTickerRelevance.ticker == t,
            NewsTickerRelevance.relevance_score >= 0.3,
            MarketNews.published_at >= start_date,
            legacy_news(),
        )
        .group_by(news_date)
    )
    news_result = await db.execute(news_stmt)
    news_rows = {
        row[0]: {"sentiment": float(row[1]) if row[1] is not None else None, "count": int(row[2])}
        for row in news_result.all()
    }

    # 4. Assemble raw data points on the date spine
    raw: list[dict] = []
    for d in all_dates:
        rec = rec_rows.get(d)
        price = float(rec[1]) if rec and rec[1] is not None else None
        target = float(rec[2]) if rec and rec[2] is not None else None
        conviction = float(rec[3]) if rec and rec[3] is not None else None
        sig_count = int(rec[4]) if rec and rec[4] is not None else None
        news = news_rows.get(d, {})
        raw_sent = news.get("sentiment")
        sentiment = round((raw_sent + 1) * 50, 2) if raw_sent is not None else None
        article_count = news.get("count", 0)
        raw.append({
            "date": d, "price": price, "target_price": target,
            "conviction": conviction, "signal_count": sig_count,
            "sentiment": sentiment, "article_count": article_count,
        })

    # 5. Compute SMAs
    prices = [r["price"] for r in raw]
    convictions = [r["conviction"] for r in raw]
    sig_counts = [float(r["signal_count"]) if r["signal_count"] is not None else None for r in raw]
    sentiments = [r["sentiment"] for r in raw]

    price_sma = _compute_sma(prices, sma)
    conviction_sma = _compute_sma(convictions, sma)
    signal_count_sma = _compute_sma(sig_counts, sma)
    sentiment_sma = _compute_sma(sentiments, sma)

    # 6. Trim to requested days and build response
    output_start = max(0, len(raw) - days)
    data = []
    for i in range(output_start, len(raw)):
        r = raw[i]
        data.append(TrendDataPoint(
            date=r["date"], price=r["price"], target_price=r["target_price"],
            conviction=r["conviction"], signal_count=r["signal_count"],
            sentiment=r["sentiment"], article_count=r["article_count"],
            price_sma=price_sma[i], conviction_sma=conviction_sma[i],
            signal_count_sma=signal_count_sma[i], sentiment_sma=sentiment_sma[i],
        ))

    return TrendResponse(ticker=t, days=days, sma_window=sma, data=data)


# ── Universe management ─────────────────────────────────────────────────────


@router.get("/universe", response_model=UniverseSummaryResponse)
async def get_universe(db: AsyncSession = Depends(get_db)):
    """List the full universe grouped by sector, plus pending candidate count."""
    stmt = (
        select(Sector)
        .options(selectinload(Sector.universe_stocks))
        .order_by(Sector.name)
    )
    result = await db.execute(stmt)
    sectors = result.scalars().all()

    groups = []
    total = 0
    for sector in sectors:
        active = [s for s in sector.universe_stocks if s.is_active]
        active.sort(key=lambda s: s.ticker)
        total += len(active)
        groups.append(UniverseSectorGroup(
            name=sector.name,
            stock_count=len(active),
            stocks=[
                UniverseStockResponse(
                    id=s.id,
                    ticker=s.ticker,
                    company_name=s.company_name,
                    sector=sector.name,
                    source=s.source,
                    is_active=s.is_active,
                    added_at=s.added_at,
                )
                for s in active
            ],
        ))

    pending_result = await db.execute(
        select(func.count()).select_from(DiscoveryCandidate).where(
            DiscoveryCandidate.status == "PENDING"
        )
    )
    pending_count = pending_result.scalar() or 0

    return UniverseSummaryResponse(
        sectors=groups,
        total_stocks=total,
        pending_candidates=pending_count,
    )


@router.post("/universe", response_model=UniverseStockResponse, status_code=201)
async def add_to_universe(
    body: UniverseAddRequest,
    db: AsyncSession = Depends(get_db),
):
    """Manually add a stock to the universe."""
    import asyncio

    ticker = body.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="Ticker is required")

    # Check if already exists
    existing = await db.execute(
        select(UniverseStock).where(UniverseStock.ticker == ticker, UniverseStock.is_active.is_(True))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"{ticker} is already in the universe")

    # Find sector
    sector_result = await db.execute(
        select(Sector).where(Sector.name == body.sector)
    )
    sector = sector_result.scalar_one_or_none()
    if not sector:
        raise HTTPException(status_code=400, detail=f"Unknown sector: {body.sector}")

    # Fetch company name
    client = DataSourceClient()
    try:
        loop = asyncio.get_event_loop()
        stock_data = await loop.run_in_executor(None, client.get_stock_data, ticker)
        company_name = stock_data.get("company_name") if stock_data else None
    finally:
        client.close()

    stock = UniverseStock(
        ticker=ticker,
        company_name=company_name,
        sector_id=sector.id,
        source="MANUAL",
        is_active=True,
    )
    db.add(stock)
    await db.commit()
    await db.refresh(stock)

    return UniverseStockResponse(
        id=stock.id,
        ticker=stock.ticker,
        company_name=stock.company_name,
        sector=sector.name,
        source=stock.source,
        is_active=stock.is_active,
        added_at=stock.added_at,
    )


@router.delete("/universe/{ticker}")
async def remove_from_universe(
    ticker: str,
    db: AsyncSession = Depends(get_db),
):
    """Soft-remove a stock from the universe."""
    result = await db.execute(
        select(UniverseStock).where(
            UniverseStock.ticker == ticker.upper(),
            UniverseStock.is_active.is_(True),
        )
    )
    stock = result.scalar_one_or_none()
    if not stock:
        raise HTTPException(status_code=404, detail=f"No active universe entry for {ticker.upper()}")

    stock.is_active = False
    await db.commit()
    return {"status": "removed", "ticker": ticker.upper()}


@router.get("/universe/candidates", response_model=list[DiscoveryCandidateResponse])
async def get_candidates(db: AsyncSession = Depends(get_db)):
    """List pending discovery candidates."""
    stmt = (
        select(DiscoveryCandidate)
        .where(DiscoveryCandidate.status == "PENDING")
        .order_by(DiscoveryCandidate.discovered_at.desc())
    )
    result = await db.execute(stmt)
    return [DiscoveryCandidateResponse.model_validate(c) for c in result.scalars().all()]


@router.post("/universe/candidates/{candidate_id}/approve", response_model=UniverseStockResponse)
async def approve_candidate(
    candidate_id: int,
    body: CandidateApproveRequest,
    db: AsyncSession = Depends(get_db),
):
    """Approve a discovery candidate into the universe."""
    candidate = await db.get(DiscoveryCandidate, candidate_id)
    if not candidate or candidate.status != "PENDING":
        raise HTTPException(status_code=404, detail="Pending candidate not found")

    # Find sector
    sector_result = await db.execute(
        select(Sector).where(Sector.name == body.sector)
    )
    sector = sector_result.scalar_one_or_none()
    if not sector:
        raise HTTPException(status_code=400, detail=f"Unknown sector: {body.sector}")

    # Check if ticker already in universe
    existing = await db.execute(
        select(UniverseStock).where(
            UniverseStock.ticker == candidate.ticker,
            UniverseStock.is_active.is_(True),
        )
    )
    if existing.scalar_one_or_none():
        # Mark candidate as approved anyway
        candidate.status = "APPROVED"
        candidate.resolved_at = datetime.utcnow()
        await db.commit()
        raise HTTPException(status_code=409, detail=f"{candidate.ticker} is already in the universe")

    # Create universe stock
    stock = UniverseStock(
        ticker=candidate.ticker,
        company_name=candidate.company_name,
        sector_id=sector.id,
        source="DISCOVERED",
        is_active=True,
    )
    db.add(stock)

    candidate.status = "APPROVED"
    candidate.resolved_at = datetime.utcnow()
    await db.commit()
    await db.refresh(stock)

    return UniverseStockResponse(
        id=stock.id,
        ticker=stock.ticker,
        company_name=stock.company_name,
        sector=sector.name,
        source=stock.source,
        is_active=stock.is_active,
        added_at=stock.added_at,
    )


@router.post("/universe/candidates/{candidate_id}/dismiss")
async def dismiss_candidate(
    candidate_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Dismiss a discovery candidate."""
    candidate = await db.get(DiscoveryCandidate, candidate_id)
    if not candidate or candidate.status != "PENDING":
        raise HTTPException(status_code=404, detail="Pending candidate not found")

    candidate.status = "DISMISSED"
    candidate.resolved_at = datetime.utcnow()
    await db.commit()
    return {"status": "dismissed", "ticker": candidate.ticker}


@router.post("/universe/discover")
async def trigger_discovery(background_tasks: BackgroundTasks):
    """Trigger universe discovery manually."""
    from services.scheduler import run_pipeline_phase

    background_tasks.add_task(run_pipeline_phase, "discovery")
    return {"status": "discovery_started"}


# ── Status ──────────────────────────────────────────────────────────────────


@router.get("/status", response_model=SystemStatusResponse)
async def get_status(db: AsyncSession = Depends(get_db)):
    from services.scheduler import get_scheduler_status, last_refresh
    from utils.db_backups import backup_status

    # Check DB connectivity
    db_connected = True
    try:
        await db.execute(select(func.count()).select_from(Watchlist))
    except Exception:
        db_connected = False

    # Scheduler status
    sched_status = get_scheduler_status()

    # Active watchlist count
    count_result = await db.execute(
        select(func.count()).select_from(Watchlist).where(Watchlist.is_active.is_(True))
    )
    active_count = count_result.scalar() or 0

    return SystemStatusResponse(
        db_connected=db_connected,
        scheduler_running=sched_status.get("running", False),
        active_watchlist_count=active_count,
        last_refresh=last_refresh,
        version="1.0.0",
        last_backup=(backup := backup_status())["at"],
        backup_late=backup["late"],
    )


# ── Pipeline ───────────────────────────────────────────────────────────────


def _check_pipeline_trigger_entitlement(user: User, db: AsyncSession) -> None:
    """Raise 402 feature_locked if user's tier doesn't allow manual triggers.

    The pipeline writes to globally-readable tables, so a single trigger
    serves every user. We gate this entitlement primarily for cost control
    (FMP rate limit) — FREE/STARTER rely on the daily cron.
    """
    # Synchronous helper — caller is async, but we need only sub + tier resolution
    # which we already have via earlier deps. To keep this simple, the route
    # itself does the check inline.
    pass


async def _try_start_pipeline(
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    user: User,
    phases: list[str] | None = None,
) -> dict:
    """Shared logic for /refresh and /pipeline/run.

    1. Checks the user's manual_pipeline_trigger entitlement (402 if denied;
       ADMIN bypasses).
    2. If phases were requested, validates each against the user's
       allowed_pipeline_phases tuple (per-tier allowlist). Phases outside
       the allowlist → 402 with denied_phases detail.
    3. If no phases requested, defaults to the user's full allowed set.
    4. If a pipeline is already running, returns 200 with status='joined_existing'
       (no new run kicked off; UI polls /pipeline/status to see it finish).
    5. Otherwise schedules the run as a background task and returns
       status='started'.
    """
    from services.entitlements import (
        FeatureLocked,
        get_entitlements_for,
        get_subscription,
        get_tier_for,
    )
    from services.scheduler import ALL_PHASES, pipeline_run, run_tracked_pipeline

    sub = await get_subscription(db, user)
    tier = get_tier_for(user, sub)
    ent = get_entitlements_for(tier)
    if not ent.manual_pipeline_trigger:
        raise FeatureLocked("manual_pipeline_trigger", tier)

    allowed = set(ent.allowed_pipeline_phases)
    if phases:
        # Validate phase names exist
        invalid = [p for p in phases if p not in ALL_PHASES]
        if invalid:
            raise HTTPException(status_code=400, detail=f"Unknown phases: {invalid}")
        # Validate user's tier permits each
        denied = [p for p in phases if p not in allowed]
        if denied:
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "feature_locked",
                    "feature": "pipeline_phases",
                    "tier": tier,
                    "denied_phases": denied,
                    "allowed_phases": list(ent.allowed_pipeline_phases),
                    "message": (
                        f"The {tier} tier may run "
                        f"{', '.join(ent.allowed_pipeline_phases) or '<no phases>'}. "
                        f"Upgrade to access {', '.join(denied)}."
                    ),
                },
            )
        requested = list(phases)
    else:
        # Default to the full allowed set for this tier
        requested = list(ent.allowed_pipeline_phases)

    if pipeline_run.get("status") == "running":
        return {
            "status": "joined_existing",
            "phases": list(pipeline_run.get("phases") or []),
            "current": pipeline_run.get("current"),
            "started_at": pipeline_run.get("started_at"),
            "completed": list(pipeline_run.get("completed") or []),
        }

    background_tasks.add_task(run_tracked_pipeline, requested)
    return {"status": "started", "phases": requested}


@router.post("/refresh")
async def trigger_refresh(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Legacy endpoint — runs the full pipeline. Tier-gated on
    `manual_pipeline_trigger`; soft-merges concurrent calls."""
    return await _try_start_pipeline(background_tasks, db, user)


@router.post("/pipeline/run")
async def run_pipeline(
    background_tasks: BackgroundTasks,
    body: dict | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Start pipeline with optional phase selection.

    Body: { "phases": ["watchlist", "ratings", ...] }
    Omit or pass empty phases for full pipeline. Tier-gated.
    """
    phases = (body or {}).get("phases") or None
    return await _try_start_pipeline(background_tasks, db, user, phases)


@router.get("/pipeline/status")
async def get_pipeline_status():
    """Poll pipeline progress."""
    from services.scheduler import get_pipeline_run_status

    return get_pipeline_run_status()


# ── Research ───────────────────────────────────────────────────────────────


async def _research_to_response(
    db: AsyncSession, research: ResearchResult
) -> ResearchResultResponse:
    """Convert a ResearchResult to its response, attaching sector via universe lookup."""
    sector_map = await _ticker_sector_map(db, [research.ticker])
    resp = ResearchResultResponse.model_validate(research)
    resp.sector = sector_map.get(research.ticker)
    return resp


@router.post("/research/{ticker}", response_model=ResearchResultResponse)
async def analyze_ticker(
    ticker: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Run a full on-demand analysis for any ticker."""
    import asyncio
    import re

    from services.analyst_tracker import AnalystTracker
    from services.earnings_calendar import EarningsCalendarService
    from services.news_scanner import NewsScanner
    from services.options_analyzer import OptionsAnalyzer
    from services.recommendation_engine import RecommendationEngine
    from services.entitlements import check_and_consume

    ticker = ticker.upper().strip()
    if not re.match(r"^[A-Z]{1,5}$", ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker format")

    # Credit gate — ADMIN bypass; FREE/insufficient → 402. Run BEFORE expensive
    # pipeline work so we don't burn API quota on a request the user can't pay
    # for. If the analysis later fails, the credit is still spent — that's
    # consistent with how SaaS APIs typically handle "you used your turn"
    # (Stripe, Twilio, etc. behave the same on errored billable calls).
    await check_and_consume(db, user, "research", ref_id=f"research:{ticker}")

    data_client = DataSourceClient()

    # Fetch stock data to get company name + validate ticker exists
    loop = asyncio.get_event_loop()
    stock_data = await loop.run_in_executor(
        None, data_client.get_stock_data, ticker
    )
    if not stock_data or not stock_data.get("price"):
        raise HTTPException(status_code=404, detail=f"No price data found for {ticker}")

    company_name = stock_data.get("company_name")

    # Instantiate all services
    tracker = AnalystTracker(db, data_client)
    earnings_svc = EarningsCalendarService(db, data_client)
    scanner = NewsScanner(db, data_client)
    analyzer = OptionsAnalyzer(db, data_client)

    # Refresh data from APIs for this ticker
    try:
        await tracker.scan_ratings([ticker])
    except Exception:
        pass  # Non-fatal — analysis can proceed with existing data
    try:
        await earnings_svc.refresh_calendar([ticker])
    except Exception:
        pass
    try:
        ticker_company_map = {ticker: company_name} if company_name else {}
        await scanner.scan_news([ticker], ticker_company_map)
    except Exception:
        pass
    try:
        await analyzer.analyze_ticker(ticker)
    except Exception:
        pass

    await db.commit()

    # Run scoring engine (does NOT write to recommendations table). The suggested contracts come from a
    # MarketData-first chain (user-owned research_results only); the options_snapshots row above, the IV
    # reading it may write to iv_daily and the Greek signals stay on Yahoo.
    engine = RecommendationEngine(
        db, data_client, tracker, earnings_svc, scanner, analyzer,
    )
    result = await engine.analyze_single(ticker, chain_source="marketdata")

    # Persist to research_results
    research = ResearchResult(
        user_id=user.id,
        ticker=ticker,
        company_name=company_name,
        action=result["action"],
        conviction_score=Decimal(str(result["conviction_score"])),
        signal_count=result["signal_count"],
        signals=_jsonable(result["signals"]),
        rationale=result["rationale"],
        catalyst_type=result["catalyst_type"],
        entry_strategy=result["entry_strategy"],
        exit_rules=result["exit_rules"],
        risk_level=result["risk_level"],
        current_price=(
            Decimal(str(result["current_price"]))
            if result["current_price"] is not None
            else None
        ),
        target_price=(
            Decimal(str(result["target_price"]))
            if result["target_price"] is not None
            else None
        ),
        stop_loss_price=(
            Decimal(str(result["stop_loss_price"]))
            if result["stop_loss_price"] is not None
            else None
        ),
        options_data=_jsonable(result["options_data"]),
        suggested_options=_jsonable(result["suggested_contracts"]),
        quote_source=_jsonable(result.get("quote_source")),
        enrichment_status="PENDING",
    )
    db.add(research)
    await db.commit()
    await db.refresh(research)

    # Deep-news + bull/bear/watch enrichment. Best-effort: any failure inside
    # the enricher leaves the base research intact and just marks the status.
    try:
        from services.research_enricher import enrich as _enrich_research

        enrichment = await _enrich_research(
            db, ticker, company_name, result, data_client,
        )
        research.enrichment_status = enrichment.status
        research.enrichment_error = enrichment.error
        research.news_summary = enrichment.news_summary
        research.news_clusters = _jsonable(enrichment.news_clusters)
        research.sentiment_timeline = _jsonable(enrichment.sentiment_timeline)
        research.top_headlines = _jsonable(enrichment.top_headlines)
        research.bull_case = enrichment.bull_case
        research.bear_case = enrichment.bear_case
        research.watch_text = enrichment.watch_text
        await db.commit()
        await db.refresh(research)
    except Exception as e:
        logger.exception("Enrichment failed for %s", ticker)
        research.enrichment_status = "FAILED"
        research.enrichment_error = str(e)[:500]
        await db.commit()
        await db.refresh(research)

    return await _research_to_response(db, research)


@router.get("/research", response_model=list[ResearchResultResponse])
async def list_research(
    ticker: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """List research results, optionally filtered by ticker."""
    stmt = (
        select(ResearchResult)
        .where(ResearchResult.user_id == user.id)
        .order_by(ResearchResult.analyzed_at.desc())
    )
    if ticker:
        stmt = stmt.where(ResearchResult.ticker == ticker.upper())
    stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    rows = result.scalars().all()
    sector_map = await _ticker_sector_map(db, [r.ticker for r in rows])
    out: list[ResearchResultResponse] = []
    for r in rows:
        resp = ResearchResultResponse.model_validate(r)
        resp.sector = sector_map.get(r.ticker)
        out.append(resp)
    return out


@router.get("/research/{id_}", response_model=ResearchResultResponse)
async def get_research(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Get a single research result by ID."""
    res = await db.execute(
        select(ResearchResult).where(
            ResearchResult.id == id_, ResearchResult.user_id == user.id
        )
    )
    result = res.scalars().first()
    if not result:
        raise HTTPException(status_code=404, detail="Research result not found")
    return await _research_to_response(db, result)


@router.delete("/research/{id_}")
async def delete_research(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Delete a research result."""
    res = await db.execute(
        select(ResearchResult).where(
            ResearchResult.id == id_, ResearchResult.user_id == user.id
        )
    )
    result = res.scalars().first()
    if not result:
        raise HTTPException(status_code=404, detail="Research result not found")
    await db.delete(result)
    await db.commit()
    return {"status": "deleted"}


# ── Positions ────────────────────────────────────────────────────────────────


def _compute_position_fields(
    pos: Position,
    watchlist_tickers: set[str],
    rec_map: dict[str, RecommendationResponse],
    exits: tuple[Limits, dict],
) -> PositionResponse:
    """Build a PositionResponse with computed P&L and recommendation overlay.

    `exits` is `_exit_context`'s answer: the user's exit limits and the next earnings date per ticker."""
    current = float(pos.current_price) if pos.current_price is not None else None
    entry = float(pos.entry_price)
    premium = float(pos.premium_paid) if pos.premium_paid is not None else None

    unrealized_pnl = None
    unrealized_pnl_pct = None
    if pos.status == "OPEN" and current is not None:
        if pos.position_type == "STOCK":
            unrealized_pnl = (current - entry) * pos.quantity
            cost_basis = entry * pos.quantity
        else:
            # CALL/PUT: current_price = current option premium
            basis = premium if premium is not None else entry
            unrealized_pnl = (current - basis) * pos.quantity * 100
            cost_basis = basis * pos.quantity * 100
        if cost_basis and cost_basis != 0:
            unrealized_pnl_pct = round(unrealized_pnl / cost_basis * 100, 2)
        unrealized_pnl = round(unrealized_pnl, 2)

    days_to_expiry = None
    if pos.expiry:
        days_to_expiry = (pos.expiry - date.today()).days

    is_on_watchlist = pos.ticker in watchlist_tickers
    rec_response = rec_map.get(pos.ticker)

    health_flags = _compute_position_health(pos, current, days_to_expiry, rec_response, exits)
    followed = is_open_option(pos) and exits[0].enabled

    return PositionResponse(
        id=pos.id,
        ticker=pos.ticker,
        company_name=pos.company_name,
        position_type=pos.position_type,
        quantity=pos.quantity,
        entry_price=pos.entry_price,
        current_price=pos.current_price,
        strike_price=pos.strike_price,
        premium_paid=pos.premium_paid,
        expiry=pos.expiry,
        stop_loss=pos.stop_loss,
        target_price=pos.target_price,
        status=pos.status,
        opened_at=pos.opened_at,
        closed_at=pos.closed_at,
        close_price=pos.close_price,
        realized_pnl=pos.realized_pnl,
        notes=pos.notes,
        unrealized_pnl=Decimal(str(unrealized_pnl)) if unrealized_pnl is not None else None,
        unrealized_pnl_pct=unrealized_pnl_pct,
        days_to_expiry=days_to_expiry,
        is_on_watchlist=is_on_watchlist,
        recommendation=rec_response,
        health_flags=health_flags,
        best_price=best_price(pos) if followed else None,
        exit_level=exit_level(pos, exits[0].drop_pct) if followed else None,
        price_source=pos.price_source,
        price_basis=pos.price_basis,
        price_as_of=pos.price_as_of,
    )


def _compute_position_health(
    pos: Position,
    current_price: float | None,
    days_to_expiry: int | None,
    rec: RecommendationResponse | None,
    exits: tuple[Limits, dict],
) -> list[dict]:
    """Position-aware overlay: surface conditions worth a user's attention.

    Computed fresh on every read (cheap — pure logic over already-loaded data).
    Skipped for CLOSED positions since they're informational.
    """
    flags: list[dict] = []
    if pos.status != "OPEN":
        return flags

    # 1. EXPIRED — option past expiry but still marked OPEN
    if pos.expiry and days_to_expiry is not None and days_to_expiry < 0:
        flags.append({
            "code": "EXPIRED",
            "severity": "critical",
            "message": (
                f"Expired {abs(days_to_expiry)} day"
                f"{'s' if abs(days_to_expiry) != 1 else ''} ago — close the position."
            ),
        })

    # 2. DTE_WARNING — option ≤7d to expiry
    elif (
        pos.position_type in ("CALL", "PUT")
        and days_to_expiry is not None
        and 0 <= days_to_expiry <= 7
    ):
        flags.append({
            "code": "DTE_WARNING",
            "severity": "warn",
            "message": (
                f"{days_to_expiry} day{'s' if days_to_expiry != 1 else ''} to expiry"
                " — consider rolling or closing."
            ),
        })

    # 3. STOP_BREACH — current price below stop_loss (STOCK) or below strike+0 for CALL
    if current_price is not None and pos.stop_loss is not None:
        stop = float(pos.stop_loss)
        # For STOCK: breached when price <= stop
        # For CALL: stop is in option-premium space; same comparison
        # For PUT: stop is also premium space
        if pos.position_type == "STOCK" and current_price <= stop:
            flags.append({
                "code": "STOP_BREACH",
                "severity": "critical",
                "message": (
                    f"Price ${current_price:.2f} at/below stop ${stop:.2f}."
                ),
            })
        elif pos.position_type in ("CALL", "PUT") and current_price <= stop:
            flags.append({
                "code": "STOP_BREACH",
                "severity": "critical",
                "message": (
                    f"Premium ${current_price:.2f} at/below stop ${stop:.2f}."
                ),
            })

    # 3b. EXIT_LIMIT / EARNINGS_BEFORE_EXPIRY — the exit watch's conditions (services/exit_watch.py)
    if is_open_option(pos):
        lim, reports = exits
        best = best_price(pos)
        if (lim.enabled and current_price is not None and best is not None
                and current_price <= round(best * (1 - lim.drop_pct / 100), 2)):
            flags.append({
                "code": "EXIT_LIMIT",
                "severity": "critical",
                "message": (
                    f"Premium ${current_price:.2f} is {round((best - current_price) / best * 100)}% below "
                    f"{'what you paid' if best == price_paid(pos) else 'its best price'} (${best:.2f}). "
                    f"Your limit is {lim.drop_pct}%."
                ),
            })
        report = reports.get(pos.ticker)
        if report and report_before_expiry(pos.expiry, *report):
            flags.append({
                "code": "EARNINGS_BEFORE_EXPIRY",
                "severity": "warn",
                "message": f"Reports earnings on {report[0].isoformat()}, before this option expires.",
            })

    # 4. TARGET_HIT — current price reached target
    if current_price is not None and pos.target_price is not None:
        tgt = float(pos.target_price)
        if pos.position_type == "STOCK" and current_price >= tgt:
            flags.append({
                "code": "TARGET_HIT",
                "severity": "info",
                "message": f"Target ${tgt:.2f} reached. Take profits or trail stop.",
            })
        elif pos.position_type in ("CALL", "PUT") and current_price >= tgt:
            flags.append({
                "code": "TARGET_HIT",
                "severity": "info",
                "message": f"Premium target ${tgt:.2f} reached.",
            })

    # 5. SIGNAL_CONFLICT — held instrument vs current rec direction
    if rec is not None:
        # Use weighted_action when present (user-personalized), else raw action.
        rec_action = (
            rec.weighted_action if getattr(rec, "weighted_action", None) else rec.action
        )
        bullish_rec = rec_action in ("BUY", "STRONG_BUY")
        bearish_rec = rec_action in ("SELL", "STRONG_SELL")
        if pos.position_type == "CALL" and bearish_rec:
            flags.append({
                "code": "SIGNAL_CONFLICT",
                "severity": "warn",
                "message": (
                    f"You hold a call and the signals are now {action_label(rec_action).lower()}."
                ),
            })
        elif pos.position_type == "PUT" and bullish_rec:
            flags.append({
                "code": "SIGNAL_CONFLICT",
                "severity": "warn",
                "message": (
                    f"You hold a put and the signals are now {action_label(rec_action).lower()}."
                ),
            })
        elif pos.position_type == "STOCK" and bearish_rec:
            flags.append({
                "code": "SIGNAL_CONFLICT",
                "severity": "warn",
                "message": (
                    f"You hold the stock and the signals are now {action_label(rec_action).lower()}."
                ),
            })

    # 6. CONVICTION_DROP — current weighted/raw conviction is meaningfully negative
    #    relative to whatever was true when the position was opened. We don't
    #    persist the open-time conviction, so the heuristic is "current
    #    conviction <= -30 for a long-style position" which is the SELL band.
    if rec is not None and rec.conviction_score is not None:
        conv = float(
            rec.weighted_conviction_score
            if getattr(rec, "weighted_conviction_score", None) is not None
            else rec.conviction_score
        )
        # CALL/STOCK = bullish-leaning; PUT = bearish-leaning. Flag when the
        # current direction has flipped strongly against the position.
        if pos.position_type in ("CALL", "STOCK") and conv <= -30:
            flags.append({
                "code": "CONVICTION_DROP",
                "severity": "warn",
                "message": (
                    f"Conviction is {conv:+.0f} — strongly against your long position."
                ),
            })
        elif pos.position_type == "PUT" and conv >= 30:
            flags.append({
                "code": "CONVICTION_DROP",
                "severity": "warn",
                "message": (
                    f"Conviction is {conv:+.0f} — strongly against your short position."
                ),
            })

    return flags


async def _exit_context(db: AsyncSession, tickers: set[str], user: User) -> tuple[Limits, dict]:
    """The user's exit limits and {ticker: (next earnings date, BMO / AMC)} for the position flags."""
    cfg = (await db.execute(
        select(UserPreferences.alerts_config).where(UserPreferences.user_id == user.id)
    )).scalars().first()
    return exit_limits(cfg), await next_earnings(db, tickers)


async def _get_watchlist_context(
    db: AsyncSession,
    position_tickers: set[str] | None = None,
    user: User | None = None,
) -> tuple[set[str], dict[str, RecommendationResponse]]:
    """Load active watchlist tickers and latest recommendations for each.

    Also queries recommendations for *position_tickers* not on the watchlist,
    and falls back to research_results when no recommendation exists.
    """
    wl_result = await db.execute(
        select(Watchlist.ticker).where(Watchlist.is_active.is_(True))
    )
    watchlist_tickers = {row[0] for row in wl_result.all()}

    # All tickers we need recommendations for
    all_tickers = watchlist_tickers | (position_tickers or set())

    rec_map: dict[str, RecommendationResponse] = {}
    if all_tickers:
        rec_result = await db.execute(
            select(Recommendation)
            .where(Recommendation.ticker.in_(all_tickers))
            .order_by(Recommendation.recommendation_date.desc())
            .options(selectinload(Recommendation.suggested_options))
        )
        for rec in rec_result.scalars():
            if rec.ticker not in rec_map:
                rec_map[rec.ticker] = RecommendationResponse.model_validate(rec)

    # For tickers still missing, fall back to research_results
    missing = all_tickers - set(rec_map.keys())
    if missing:
        from db.models import ResearchResult as RR
        rr_result = await db.execute(
            select(RR)
            .where(RR.ticker.in_(missing))
            .order_by(RR.analyzed_at.desc())
        )
        for rr in rr_result.scalars():
            if rr.ticker not in rec_map:
                # Build a RecommendationResponse from research result
                opts = []
                if rr.suggested_options:
                    for o in rr.suggested_options:
                        opts.append(SuggestedOptionResponse(
                            id=o.get("id", 0),
                            contract_type=o.get("contract_type", "CALL"),
                            strike=o.get("strike"),
                            expiry=o.get("expiry"),
                            premium_estimate=o.get("premium_estimate"),
                            delta_estimate=o.get("delta_estimate"),
                            strategy=o.get("strategy"),
                            strategy_rationale=o.get("strategy_rationale"),
                            days_to_expiry=o.get("days_to_expiry"),
                            breakeven_price=o.get("breakeven_price"),
                            **{f: o.get(f) for f in ("bid", "ask", "price_basis", "quote_source", "quote_at",
                                                     "earnings_date")},
                        ))
                rec_map[rr.ticker] = RecommendationResponse(
                    id=rr.id,
                    recommendation_date=rr.analyzed_at.date() if rr.analyzed_at else date.today(),
                    ticker=rr.ticker,
                    action=rr.action,
                    conviction_score=rr.conviction_score,
                    signal_count=rr.signal_count,
                    signals=rr.signals,
                    rationale=rr.rationale,
                    catalyst_type=rr.catalyst_type,
                    entry_strategy=rr.entry_strategy,
                    exit_rules=rr.exit_rules,
                    risk_level=rr.risk_level,
                    current_price=rr.current_price,
                    target_price=rr.target_price,
                    stop_loss_price=rr.stop_loss_price,
                    suggested_options=opts,
                )

    # Apply user signal weighting to each rec so embedded recommendations on
    # positions reflect personalization. Skipped when user is None (e.g.
    # internal callers that don't want weighting).
    if user is not None:
        from services.preferences import (
            ensure_preferences,
            get_signal_group_weights,
        )
        pref = await ensure_preferences(db, user)
        await db.commit()
        weights = get_signal_group_weights(pref)
        for resp in rec_map.values():
            _apply_signal_weights_to_response(resp, weights)

    return watchlist_tickers, rec_map


def _trade_time(day: date | None, what: str, not_before: datetime | None = None) -> datetime:
    """When a trade happened: now, or noon New York time of an earlier day the owner names."""
    from radar.calendar_nyse import ET
    from services.scoreboard import et_date

    now = datetime.now(timezone.utc)
    if day is None or day == et_date(now):
        return now
    if day > et_date(now):
        raise HTTPException(status_code=400, detail=f"The {what} date is in the future")
    if not_before is not None and day < et_date(not_before):
        raise HTTPException(status_code=400, detail=f"The {what} date is before the trade was opened")
    at = datetime(day.year, day.month, day.day, 12, tzinfo=ET)
    return max(at, not_before) if not_before is not None else at


async def _owned_position(db: AsyncSession, id_: int, user: User) -> Position:
    """Load a position iff it's owned by the current user. 404 otherwise.

    Returning 404 (not 403) on cross-tenant access is intentional: it doesn't
    leak the existence of other users' rows.
    """
    result = await db.execute(
        select(Position).where(Position.id == id_, Position.user_id == user.id)
    )
    pos = result.scalars().first()
    if not pos:
        raise HTTPException(status_code=404, detail="Position not found")
    return pos


@router.post("/positions", response_model=PositionResponse, status_code=201)
async def create_position(
    body: PositionCreateRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Create a new tracked position."""
    import asyncio

    ticker = body.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="Ticker is required")
    if body.position_type not in ("CALL", "PUT", "STOCK"):
        raise HTTPException(status_code=400, detail="position_type must be CALL, PUT, or STOCK")

    opened_at = _trade_time(body.opened_on, "opening")

    # Fetch company name + current stock price
    client = DataSourceClient()
    try:
        loop = asyncio.get_event_loop()
        stock_data = await loop.run_in_executor(None, client.get_stock_data, ticker)
        company_name = stock_data.get("company_name", ticker) if stock_data else ticker
        stock_price = stock_data.get("price") if stock_data else None
    finally:
        client.close()

    # For STOCK positions, current_price = stock price. For options, user provides it.
    current_price = None
    if body.position_type == "STOCK" and stock_price is not None:
        current_price = Decimal(str(stock_price))

    # Validate the rec link quietly — a stale/bogus id degrades to unlinked
    # rather than failing the create.
    rec_id = None
    if body.recommendation_id is not None:
        rec_exists = await db.execute(
            select(Recommendation.id).where(Recommendation.id == body.recommendation_id)
        )
        rec_id = rec_exists.scalar()

    pos = Position(
        user_id=user.id,
        ticker=ticker,
        company_name=company_name,
        position_type=body.position_type,
        quantity=body.quantity,
        entry_price=body.entry_price,
        current_price=current_price,
        strike_price=body.strike_price,
        premium_paid=body.premium_paid,
        expiry=body.expiry,
        stop_loss=body.stop_loss,
        target_price=body.target_price,
        status="OPEN",
        opened_at=opened_at,
        notes=body.notes,
        recommendation_id=rec_id,
    )
    db.add(pos)
    await db.commit()
    await db.refresh(pos)

    watchlist_tickers, rec_map = await _get_watchlist_context(db, {pos.ticker}, user=user)
    return _compute_position_fields(pos, watchlist_tickers, rec_map, await _exit_context(db, {pos.ticker}, user))


@router.get("/positions", response_model=list[PositionResponse])
async def list_positions(
    status: str | None = Query(None),
    ticker: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """List positions with computed P&L and recommendation overlay."""
    query = (
        select(Position)
        .where(Position.user_id == user.id)
        .order_by(Position.opened_at.desc())
    )
    if status:
        query = query.where(Position.status == status.upper())
    if ticker:
        query = query.where(Position.ticker == ticker.upper())

    result = await db.execute(query)
    positions = result.scalars().all()

    pos_tickers = {p.ticker for p in positions}
    watchlist_tickers, rec_map = await _get_watchlist_context(db, pos_tickers, user=user)
    exits = await _exit_context(db, {p.ticker for p in positions}, user)
    return [_compute_position_fields(p, watchlist_tickers, rec_map, exits) for p in positions]


# NOTE: literal-path /positions routes (pnl-history, refresh-all) MUST be
# declared before /positions/{id_} below; FastAPI matches in registration
# order and "/positions/pnl-history" would otherwise be caught as id_.

@router.get("/positions/pnl-history")
async def get_pnl_history(
    days: int = Query(90, ge=1, le=730),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Daily P&L snapshots for the current user, newest first.

    Returns `{daily, monthly}` where:
      - daily: per-day rows from portfolio_pnl_snapshot for the last N days
      - monthly: aggregated realized P&L per calendar month (MM-YYYY ->
        sum of realized_pnl_today + last unrealized snapshot of the month)
    """
    cutoff = date.today() - timedelta(days=days)
    stmt = (
        select(PortfolioPnlSnapshot)
        .where(
            PortfolioPnlSnapshot.user_id == user.id,
            PortfolioPnlSnapshot.snapshot_date >= cutoff,
        )
        .order_by(PortfolioPnlSnapshot.snapshot_date.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()

    daily = [
        {
            "date": r.snapshot_date.isoformat(),
            "unrealized_pnl": float(r.unrealized_pnl),
            "realized_pnl_today": float(r.realized_pnl_today),
            "realized_pnl_cumulative": float(r.realized_pnl_cumulative),
            "open_count": r.open_count,
            "closed_count_today": r.closed_count_today,
        }
        for r in rows
    ]

    monthly_acc: dict[str, dict] = {}
    for r in rows:
        key = r.snapshot_date.strftime("%Y-%m")
        if key not in monthly_acc:
            monthly_acc[key] = {
                "month": key,
                "realized_pnl": 0.0,
                "closed_count": 0,
                "latest_unrealized": float(r.unrealized_pnl),  # rows ordered newest-first
                "latest_open_count": r.open_count,
            }
        monthly_acc[key]["realized_pnl"] += float(r.realized_pnl_today)
        monthly_acc[key]["closed_count"] += r.closed_count_today

    monthly = sorted(monthly_acc.values(), key=lambda m: m["month"], reverse=True)

    return {"daily": daily, "monthly": monthly}


@router.get("/positions/{id_}", response_model=PositionResponse)
async def get_position(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Get a single position with computed fields."""
    pos = await _owned_position(db, id_, user)
    watchlist_tickers, rec_map = await _get_watchlist_context(db, {pos.ticker}, user=user)
    return _compute_position_fields(pos, watchlist_tickers, rec_map, await _exit_context(db, {pos.ticker}, user))


@router.put("/positions/{id_}", response_model=PositionResponse)
async def update_position(
    id_: int,
    body: PositionUpdateRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Update mutable position fields."""
    pos = await _owned_position(db, id_, user)

    if body.stop_loss is not None:
        pos.stop_loss = body.stop_loss
    if body.target_price is not None:
        pos.target_price = body.target_price
    if body.notes is not None:
        pos.notes = body.notes
    if body.current_price is not None:
        pos.current_price = body.current_price
        if pos.position_type in ("CALL", "PUT"):
            pos.price_source, pos.price_basis = "manual", None
            pos.price_as_of = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(pos)

    watchlist_tickers, rec_map = await _get_watchlist_context(db, {pos.ticker}, user=user)
    return _compute_position_fields(pos, watchlist_tickers, rec_map, await _exit_context(db, {pos.ticker}, user))


@router.post("/positions/{id_}/close", response_model=PositionResponse)
async def close_position(
    id_: int,
    body: PositionCloseRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Close an open position and compute realized P&L."""
    pos = await _owned_position(db, id_, user)
    if pos.status != "OPEN":
        raise HTTPException(status_code=409, detail="Position is already closed")

    pos.closed_at = _trade_time(body.closed_on, "closing", pos.opened_at)
    pos.status = "CLOSED"
    pos.close_price = body.close_price
    if body.notes:
        pos.notes = (pos.notes or "") + ("\n" if pos.notes else "") + body.notes

    # Compute realized P&L
    close = float(body.close_price)
    entry = float(pos.entry_price)
    premium = float(pos.premium_paid) if pos.premium_paid is not None else None

    if pos.position_type == "STOCK":
        pos.realized_pnl = Decimal(str(round((close - entry) * pos.quantity, 2)))
    else:
        basis = premium if premium is not None else entry
        pos.realized_pnl = Decimal(str(round((close - basis) * pos.quantity * 100, 2)))

    await db.commit()
    await db.refresh(pos)

    watchlist_tickers, rec_map = await _get_watchlist_context(db, {pos.ticker}, user=user)
    return _compute_position_fields(pos, watchlist_tickers, rec_map, await _exit_context(db, {pos.ticker}, user))


@router.delete("/positions/{id_}")
async def delete_position(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Delete a position."""
    pos = await _owned_position(db, id_, user)
    await db.delete(pos)
    await db.commit()
    return {"status": "deleted"}


@router.post("/positions/{id_}/refresh-price", response_model=PositionResponse)
async def refresh_position_price(
    id_: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Refresh one position's price: a stock via yfinance; an option at the exact contract's MarketData mid
    (Yahoo's last trade when MarketData cannot price it; services/pnl.mark_option_positions)."""
    import asyncio

    pos = await _owned_position(db, id_, user)

    client = DataSourceClient()
    try:
        loop = asyncio.get_event_loop()
        stock_data = await loop.run_in_executor(None, client.get_stock_data, pos.ticker)
        price = stock_data.get("price") if stock_data else None
    finally:
        client.close()

    if price is not None and pos.position_type == "STOCK":
        pos.current_price = Decimal(str(price))
        await db.commit()
        await db.refresh(pos)
    elif pos.position_type in ("CALL", "PUT") and pos.status == "OPEN":
        from services.pnl import mark_option_positions

        client = DataSourceClient()
        try:
            if await mark_option_positions([pos], client, use_marketdata=True, consumer="positions"):
                await db.commit()
                await db.refresh(pos)
        finally:
            client.close()

    watchlist_tickers, rec_map = await _get_watchlist_context(db, {pos.ticker}, user=user)
    return _compute_position_fields(pos, watchlist_tickers, rec_map, await _exit_context(db, {pos.ticker}, user))


@router.post("/positions/refresh-all", response_model=list[PositionResponse])
async def refresh_all_positions(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Refresh current_price for every open position the user owns, then return
    the freshly computed P&L for each. Per-ticker fetches are deduped: one
    stock-data call per unique ticker, one options-chain call per unique
    ticker with at least one CALL/PUT position. Failures are silent per
    position (existing current_price retained)."""
    import asyncio
    import logging
    logger_refresh = logging.getLogger(__name__)

    result = await db.execute(
        select(Position).where(
            Position.user_id == user.id,
            Position.status == "OPEN",
        )
    )
    positions = list(result.scalars())
    if not positions:
        return []

    stock_tickers = sorted({
        p.ticker for p in positions if p.position_type == "STOCK"
    })

    from services.pnl import mark_option_positions

    client = DataSourceClient()
    loop = asyncio.get_event_loop()
    stock_prices: dict[str, float] = {}
    updated = 0
    try:
        for tk in stock_tickers:
            try:
                data = await loop.run_in_executor(None, client.get_stock_data, tk)
                p = (data or {}).get("price")
                if p is not None:
                    stock_prices[tk] = float(p)
            except Exception:
                logger_refresh.exception("refresh_all: stock fetch failed for %s", tk)
        for pos in positions:
            if pos.position_type == "STOCK":
                price = stock_prices.get(pos.ticker)
                if price is not None:
                    pos.current_price = Decimal(str(round(price, 2)))
                    updated += 1
        # Options: the exact contract's MarketData mid (user-pressed refresh), Yahoo's last trade otherwise.
        updated += await mark_option_positions(positions, client, use_marketdata=True, consumer="positions")
    finally:
        client.close()

    if updated > 0:
        await db.commit()
        for pos in positions:
            await db.refresh(pos)

    pos_tickers = {p.ticker for p in positions}
    watchlist_tickers, rec_map = await _get_watchlist_context(db, pos_tickers, user=user)
    exits = await _exit_context(db, {p.ticker for p in positions}, user)
    return [_compute_position_fields(p, watchlist_tickers, rec_map, exits) for p in positions]


# ── Multi-bagger scanner ────────────────────────────────────────────────────

@router.get("/scanner/universe", response_model=list[ScannerUniverseItem])
async def scanner_universe_list(db: AsyncSession = Depends(get_db)):
    """List all active tickers in the scanner universe."""
    result = await db.execute(
        select(MultibaggerUniverse)
        .where(MultibaggerUniverse.is_active.is_(True))
        .order_by(MultibaggerUniverse.theme, MultibaggerUniverse.ticker)
    )
    return result.scalars().all()


@router.post("/scanner/universe", response_model=ScannerUniverseItem, status_code=201)
async def scanner_universe_add(
    payload: ScannerUniverseAddRequest, db: AsyncSession = Depends(get_db)
):
    """Add a ticker to the scanner universe."""
    ticker = payload.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="Ticker required")

    existing = await db.execute(
        select(MultibaggerUniverse).where(MultibaggerUniverse.ticker == ticker)
    )
    row = existing.scalars().first()
    if row:
        if not row.is_active:
            row.is_active = True
            row.theme = payload.theme or row.theme
            await db.commit()
            await db.refresh(row)
        return row

    row = MultibaggerUniverse(
        ticker=ticker,
        theme=payload.theme,
        source="MANUAL",
        is_active=True,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.delete("/scanner/universe/{ticker}")
async def scanner_universe_remove(ticker: str, db: AsyncSession = Depends(get_db)):
    """Soft-remove a ticker from the scanner universe (sets is_active=False)."""
    ticker = ticker.strip().upper()
    result = await db.execute(
        select(MultibaggerUniverse).where(MultibaggerUniverse.ticker == ticker)
    )
    row = result.scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="Ticker not in scanner universe")
    row.is_active = False
    await db.commit()
    return {"status": "removed", "ticker": ticker}


@router.get("/scanner/dates", response_model=ScannerDatesResponse)
async def scanner_dates(db: AsyncSession = Depends(get_db)):
    """Distinct scanner run dates, most recent first (last 180 days)."""
    cutoff = date.today() - timedelta(days=180)
    result = await db.execute(
        select(func.distinct(MultibaggerSnapshot.run_date))
        .where(MultibaggerSnapshot.run_date >= cutoff)
        .order_by(MultibaggerSnapshot.run_date.desc())
    )
    return ScannerDatesResponse(dates=[r[0] for r in result.all()])


@router.get("/scanner/results", response_model=list[ScannerResultResponse])
async def scanner_results(
    target_date: date | None = Query(None, alias="date"),
    tier: str | None = Query(None),
    theme: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Fetch scanner results for a date (default: latest available)."""
    if target_date is None:
        latest = await db.execute(
            select(func.max(MultibaggerSnapshot.run_date))
        )
        target_date = latest.scalar()
        if target_date is None:
            return []

    stmt = (
        select(MultibaggerSnapshot)
        .where(MultibaggerSnapshot.run_date == target_date)
        .order_by(MultibaggerSnapshot.composite_score.desc())
    )
    if tier:
        stmt = stmt.where(MultibaggerSnapshot.tier == tier.upper())
    if theme:
        stmt = stmt.where(MultibaggerSnapshot.theme == theme.upper())
    result = await db.execute(stmt)
    return result.scalars().all()


@router.post("/scanner/run", response_model=ScannerRunResponse)
async def scanner_run(background_tasks: BackgroundTasks):
    """Trigger a scanner run. Runs in the background — poll /scanner/status.

    Run state lives in services.multibagger_scanner so the weekly scheduled
    scan and manual runs share one single-flight guard."""
    from services.multibagger_scanner import run_multibagger_scan, scanner_run_state

    if scanner_run_state["running"]:
        return ScannerRunResponse(status="already_running")
    background_tasks.add_task(run_multibagger_scan)
    return ScannerRunResponse(status="started")


@router.get("/scanner/status")
async def scanner_status():
    """Poll scanner run state."""
    from services.multibagger_scanner import scanner_run_state

    return {
        "running": scanner_run_state["running"],
        "started_at": scanner_run_state["started_at"],
        "last_result": scanner_run_state["last_result"],
    }


# ── Industry recommendations (sector-level) ────────────────────────────────

@router.get("/industries", response_model=list[IndustryRecommendationResponse])
async def industries_list(
    target_date: date | None = Query(None, alias="date"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Latest (or given-date) industry recommendations — one row per industry.

    Each row's conviction is multiplied by the user's `industry_weights[name]`
    preference (default 1.0) to produce `weighted_conviction_score`. Sort
    order uses the weighted value, so muted sectors (weight=0) sink to the
    bottom and boosted sectors (weight=2) rise. Raw `conviction_score` is
    preserved on the response so the UI can show the delta.
    """
    if target_date is None:
        latest = await db.execute(select(func.max(IndustryRecommendation.rec_date)))
        target_date = latest.scalar()
        if target_date is None:
            return []
    stmt = (
        select(IndustryRecommendation)
        .where(IndustryRecommendation.rec_date == target_date)
    )
    result = await db.execute(stmt)
    rows = list(result.scalars().all())

    from services.preferences import ensure_preferences
    pref = await ensure_preferences(db, user)
    await db.commit()
    weights = pref.industry_weights or {}

    out: list[IndustryRecommendationResponse] = []
    for row in rows:
        resp = IndustryRecommendationResponse.model_validate(row)
        weight = float(weights.get(row.industry, 1.0))
        weighted = float(row.conviction_score) * weight
        # Clamp to [-100, 100] same band as the underlying score
        weighted = max(-100.0, min(100.0, weighted))
        resp.weighted_conviction_score = Decimal(str(round(weighted, 2)))
        resp.industry_weight = Decimal(str(round(weight, 2)))
        out.append(resp)

    out.sort(key=lambda r: float(r.weighted_conviction_score or 0), reverse=True)
    return out


@router.get("/industries/{industry:path}", response_model=IndustryDetailResponse)
async def industry_detail(industry: str, db: AsyncSession = Depends(get_db)):
    """Detail for one industry: latest rec, 30d history, and today's member recs.

    Note: ``:path`` converter lets values like "AI/Semiconductors" match.
    """
    latest_q = await db.execute(
        select(IndustryRecommendation)
        .where(IndustryRecommendation.industry == industry)
        .order_by(IndustryRecommendation.rec_date.desc())
        .limit(1)
    )
    latest = latest_q.scalars().first()
    if not latest:
        raise HTTPException(status_code=404, detail=f"No recommendations for industry '{industry}'")

    # 30-day history
    cutoff = date.today() - timedelta(days=30)
    hist_q = await db.execute(
        select(IndustryRecommendation)
        .where(
            IndustryRecommendation.industry == industry,
            IndustryRecommendation.rec_date >= cutoff,
        )
        .order_by(IndustryRecommendation.rec_date.asc())
    )
    history_rows = hist_q.scalars().all()
    history = [
        IndustryHistoryPoint(
            rec_date=h.rec_date,
            action=h.action,
            conviction_score=h.conviction_score,
            signal_count=h.signal_count,
        )
        for h in history_rows
    ]

    # Today's member recommendations — eager-load suggested_options to avoid
    # lazy-load errors when Pydantic serializes the relationship.
    from config import SECTORS
    cfg = SECTORS.get(industry)
    members: list = []
    if cfg:
        members_tickers = cfg["universe"]
        mem_q = await db.execute(
            select(Recommendation)
            .where(
                Recommendation.recommendation_date == latest.rec_date,
                Recommendation.ticker.in_(members_tickers),
            )
            .options(selectinload(Recommendation.suggested_options))
            .order_by(Recommendation.conviction_score.desc())
        )
        members = list(mem_q.scalars().all())

    # Top components (representative tickers) — enrich with live financials.
    # Pulled from yfinance via the cached DataSourceClient.get_stock_data so
    # the second request hits the cache. Empty rep list = empty top_components.
    import asyncio as _asyncio
    from services.industry_summary import (
        build_executive_summary,
        compute_forward_outlook,
    )

    rep_tickers_raw = latest.representative_tickers or []
    data_client = DataSourceClient()
    loop = _asyncio.get_event_loop()
    top_components: list[IndustryTopComponent] = []
    for rep in rep_tickers_raw[:3]:
        ticker = rep.get("ticker") if isinstance(rep, dict) else None
        if not ticker:
            continue
        try:
            sd = await loop.run_in_executor(None, data_client.get_stock_data, ticker)
        except Exception:
            sd = {}
        price = sd.get("price")
        market_cap = sd.get("market_cap")
        pe = sd.get("pe_ratio")
        wk_high = sd.get("fifty_two_week_high")
        pct_from_high = None
        if price is not None and wk_high and wk_high > 0:
            pct_from_high = (float(price) - float(wk_high)) / float(wk_high) * 100.0
        top_components.append(
            IndustryTopComponent(
                ticker=ticker,
                company_name=sd.get("company_name"),
                action=str(rep.get("action") or "HOLD"),
                conviction=Decimal(str(rep.get("conviction", 0))),
                price=Decimal(str(price)) if price is not None else None,
                market_cap=(
                    Decimal(str(market_cap)) if market_cap is not None else None
                ),
                pe_ratio=Decimal(str(pe)) if pe is not None else None,
                pct_from_52w_high=(
                    Decimal(str(round(pct_from_high, 2)))
                    if pct_from_high is not None
                    else None
                ),
                sector_industry=sd.get("industry"),
            )
        )

    # 5-day forward conviction projection
    history_scores = [float(h.conviction_score) for h in history]
    fwd_dicts = compute_forward_outlook(
        current_conviction=float(latest.conviction_score),
        history_scores=history_scores,
        etf_momentum_20d=(
            float(latest.etf_momentum_20d) if latest.etf_momentum_20d is not None else None
        ),
        avg_news_sentiment=(
            float(latest.avg_news_sentiment) if latest.avg_news_sentiment is not None else None
        ),
        active_catalyst_count=int(latest.active_catalyst_count or 0),
    )
    forward_outlook = [IndustryForwardPoint(**fp) for fp in fwd_dicts]

    # Executive summary — composed from facts.
    component_dicts = [
        {
            "ticker": c.ticker,
            "action": c.action,
            "conviction": float(c.conviction),
            "market_cap": float(c.market_cap) if c.market_cap is not None else None,
            "price": float(c.price) if c.price is not None else None,
        }
        for c in top_components
    ]
    executive_summary = build_executive_summary(
        industry=industry,
        action=latest.action,
        conviction=float(latest.conviction_score),
        member_count=int(latest.member_count or 0),
        bullish_count=int(latest.bullish_count or 0),
        bearish_count=int(latest.bearish_count or 0),
        breadth_above_50d_pct=(
            float(latest.breadth_above_50d_pct)
            if latest.breadth_above_50d_pct is not None
            else None
        ),
        etf_symbol=latest.etf_symbol,
        etf_rsi_14=(
            float(latest.etf_rsi_14) if latest.etf_rsi_14 is not None else None
        ),
        etf_momentum_20d=(
            float(latest.etf_momentum_20d)
            if latest.etf_momentum_20d is not None
            else None
        ),
        avg_news_sentiment=(
            float(latest.avg_news_sentiment)
            if latest.avg_news_sentiment is not None
            else None
        ),
        news_article_count=int(latest.news_article_count or 0),
        geopolitical_points=(
            float(latest.geopolitical_points)
            if latest.geopolitical_points is not None
            else None
        ),
        active_catalyst_count=int(latest.active_catalyst_count or 0),
        top_components=component_dicts,
        top_signals=latest.signals or [],
    )

    return IndustryDetailResponse(
        industry=industry,
        latest=latest,
        history=history,
        members=members,
        executive_summary=executive_summary,
        top_components=top_components,
        forward_outlook=forward_outlook,
    )


# ── Chart builder (dynamic visualizations) ─────────────────────────────────

@router.post("/charts/query", response_model=ChartResponse)
async def charts_query(payload: ChartQueryRequest, db: AsyncSession = Depends(get_db)):
    """Run a chart query for the given dataset and spec."""
    from services.chart_builder import ChartBuilder

    builder = ChartBuilder(db)
    try:
        result = await builder.query(payload.dataset, payload.spec)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/charts/datasets")
async def charts_datasets():
    """List available datasets and their metric/aggregation options.

    Frontend uses this to render the dataset picker + dataset-specific forms
    without hard-coding the metric keys, so backend additions show up
    automatically (within the curated dataset shape).
    """
    from services.chart_builder import INDUSTRY_METRICS, TICKER_METRICS

    return {
        "datasets": [
            {
                "key": "ticker_time_series",
                "label": "Ticker Time Series",
                "description": "One ticker, multiple metrics over time. Line chart.",
                "chart_type": "line",
                "metrics": [
                    {"key": k, "label": v["label"], "source": v["source"]}
                    for k, v in TICKER_METRICS.items()
                ],
            },
            {
                "key": "signal_breakdown",
                "label": "Signal Breakdown",
                "description": "Recommendation signals grouped by name. Bar chart.",
                "chart_type": "bar",
                "aggregations": ["count", "sum", "avg", "min", "max"],
                "actions": ["STRONG_BUY", "BUY", "HOLD", "SELL", "STRONG_SELL"],
            },
            {
                "key": "industry_comparison",
                "label": "Industry Comparison",
                "description": "Industry-level metric across industries (snapshot) or over time (trend).",
                "chart_type": "line | bar",
                "views": ["trend", "snapshot"],
                "metrics": [
                    {"key": k, "label": v["label"]} for k, v in INDUSTRY_METRICS.items()
                ],
            },
        ],
    }


# ── Schedule observability ──────────────────────────────────────────────────


@router.get("/schedule/runs")
async def get_schedule_runs(
    hours: int = Query(72, ge=1, le=168),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Recent pipeline run history. Global phase rows are visible to every
    user; per-user worker rows (digest/alerts/retention) are scoped to
    current_user.id unless the caller is ADMIN."""
    from sqlalchemy import or_

    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=hours)
    stmt = select(PipelineRunLog).where(PipelineRunLog.started_at >= cutoff)
    if user.role != "ADMIN":
        stmt = stmt.where(
            or_(PipelineRunLog.user_id.is_(None), PipelineRunLog.user_id == user.id)
        )
    stmt = stmt.order_by(PipelineRunLog.started_at.desc()).limit(1000)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "phase": r.phase,
            "user_id": r.user_id,
            "status": r.status,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "duration_ms": r.duration_ms,
            "error_message": r.error_message,
            "meta": _jsonable(r.meta) if r.meta else None,
        }
        for r in rows
    ]


# ── Recommendation outcomes (performance feedback loop) ─────────────────────

_OUTCOME_HORIZONS = (1, 5, 20)
_BULLISH_ACTIONS = {"BUY", "STRONG_BUY"}
_BEARISH_ACTIONS = {"SELL", "STRONG_SELL"}


def _outcome_bucket() -> dict:
    return {"n": 0, "sum_ret": 0.0, "dir_n": 0, "hits": 0, "sum_adj_ret": 0.0}


def _finalize_bucket(b: dict) -> dict:
    return {
        "n": b["n"],
        "avg_return_pct": round(b["sum_ret"] / b["n"], 2) if b["n"] else None,
        "directional_n": b["dir_n"],
        "hit_rate": round(b["hits"] / b["dir_n"], 3) if b["dir_n"] else None,
        "avg_adj_return_pct": round(b["sum_adj_ret"] / b["dir_n"], 2) if b["dir_n"] else None,
    }


@router.get("/outcomes/summary")
async def outcomes_summary(
    days: int = Query(90, ge=7, le=365),
    min_signal_n: int = Query(3, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Aggregate forward-return performance of scored recommendations.

    `overall` / `by_action`: per-horizon sample size, average raw return,
    and direction-adjusted hit rate (HOLD rows count toward returns but not
    hit rate). `signals`: per-signal attribution — a signal is "right" at a
    horizon when the forward return has the same sign as its points, so both
    bullish and bearish signals are scored fairly. Signals below
    `min_signal_n` samples at T+5 are omitted as noise.
    """
    cutoff = date.today() - timedelta(days=days)
    rows = await db.execute(
        select(RecommendationOutcome, Recommendation.signals)
        .join(Recommendation, Recommendation.id == RecommendationOutcome.recommendation_id)
        .where(RecommendationOutcome.recommendation_date >= cutoff)
    )

    overall = {n: _outcome_bucket() for n in _OUTCOME_HORIZONS}
    by_action: dict[str, dict] = {}
    sig_stats: dict[str, dict] = {}
    scored_rows = 0

    for outcome, signals in rows.all():
        scored_rows += 1
        direction = 1 if outcome.action in _BULLISH_ACTIONS else (
            -1 if outcome.action in _BEARISH_ACTIONS else 0)
        action_buckets = by_action.setdefault(
            outcome.action, {n: _outcome_bucket() for n in _OUTCOME_HORIZONS})

        rets: dict[int, float] = {}
        for n in _OUTCOME_HORIZONS:
            ret = getattr(outcome, f"return_t{n}_pct")
            if ret is None:
                continue
            ret = float(ret)
            rets[n] = ret
            for b in (overall[n], action_buckets[n]):
                b["n"] += 1
                b["sum_ret"] += ret
                if direction != 0:
                    b["dir_n"] += 1
                    adj = direction * ret
                    b["sum_adj_ret"] += adj
                    if adj > 0:
                        b["hits"] += 1

        # Per-signal attribution (T+5 / T+20 only — T+1 is mostly noise)
        for sig in (signals or []):
            points = sig.get("points") if isinstance(sig, dict) else None
            name = (sig.get("signal") or sig.get("name")) if isinstance(sig, dict) else None
            if not name or not points:
                continue
            sign = 1 if points > 0 else -1
            st = sig_stats.setdefault(name, {
                "count": 0, "sum_points": 0.0,
                5: {"n": 0, "hits": 0, "sum_adj": 0.0},
                20: {"n": 0, "hits": 0, "sum_adj": 0.0},
            })
            st["count"] += 1
            st["sum_points"] += float(points)
            for n in (5, 20):
                if n not in rets:
                    continue
                adj = sign * rets[n]
                st[n]["n"] += 1
                st[n]["sum_adj"] += adj
                if adj > 0:
                    st[n]["hits"] += 1

    signals_out = []
    for name, st in sig_stats.items():
        if st[5]["n"] < min_signal_n:
            continue
        entry = {
            "name": name,
            "count": st["count"],
            "avg_points": round(st["sum_points"] / st["count"], 1),
        }
        for n in (5, 20):
            h = st[n]
            entry[f"t{n}"] = {
                "n": h["n"],
                "hit_rate": round(h["hits"] / h["n"], 3) if h["n"] else None,
                "avg_adj_return_pct": round(h["sum_adj"] / h["n"], 2) if h["n"] else None,
            }
        signals_out.append(entry)
    signals_out.sort(key=lambda s: (s["t5"]["hit_rate"] or 0), reverse=True)

    return {
        "window_days": days,
        "rows": scored_rows,
        "overall": {f"t{n}": _finalize_bucket(overall[n]) for n in _OUTCOME_HORIZONS},
        "by_action": {
            act: {f"t{n}": _finalize_bucket(bs[n]) for n in _OUTCOME_HORIZONS}
            for act, bs in sorted(by_action.items())
        },
        "signals": signals_out,
    }


def _job_phase_label(job) -> str:
    """Map an APScheduler job to its phase name as stored in pipeline_run_log."""
    func_name = getattr(job.func, "__name__", str(job.func))
    if func_name == "run_pipeline_phase":
        args = job.args or ()
        return args[0] if args else "pipeline"
    if func_name == "run_retention_sweep":
        return "retention_sweep"
    if func_name == "run_digest_dispatch":
        return "digest_dispatch"
    if func_name == "run_alerts_scan":
        return "alerts_scan"
    if func_name == "run_pnl_snapshot":
        return "pnl_snapshot"
    if func_name == "run_intraday_news_scan":
        return "intraday_news"
    if func_name == "run_multibagger_scan":
        return "multibagger_scan"
    if func_name == "run_outcome_scoring":
        return "outcome_scoring"
    if func_name == "run_exit_watch":
        return "exit_watch"
    return func_name


@router.get("/schedule/upcoming")
async def get_schedule_upcoming(
    hours: int = Query(24, ge=1, le=72),
    user: User = Depends(get_current_user),
):
    """Next fire times for every APScheduler job within the requested window.

    Computed at request time from the live scheduler's cron triggers — no
    persistence, no caching. If the scheduler isn't running (e.g. in some
    test contexts), returns an empty list."""
    from services import scheduler as sched_mod

    if sched_mod.scheduler is None or not sched_mod.scheduler.running:
        return []

    import pytz
    now = datetime.now(tz=pytz.timezone("US/Eastern"))
    end = now + timedelta(hours=hours)
    out: list[dict] = []

    for job in sched_mod.scheduler.get_jobs():
        trigger = job.trigger
        phase = _job_phase_label(job)
        # APScheduler's get_next_fire_time(previous, now) ignores `previous`
        # once it's past `now` — so to enumerate future fires we advance the
        # "now" cursor past each fire and re-query with previous=None.
        cursor = now
        # The exit watch fires every 5 minutes: its next run stands for the rest.
        for _ in range(1 if job.id == "exit_watch" else 200):  # hard cap
            next_fire = trigger.get_next_fire_time(None, cursor)
            if next_fire is None or next_fire > end:
                break
            out.append({
                "job_id": job.id,
                "phase": phase,
                "fires_at": next_fire.isoformat(),
            })
            cursor = next_fire + timedelta(microseconds=1)

    out.sort(key=lambda x: x["fires_at"])
    return out


# ── Momentum Radar ──────────────────────────────────────────────────────────
#
# The radar worker (radar/worker.py, its own container) writes the radar_*
# tables every 5 minutes. These routes only read them, plus one admin-only
# housekeeping trigger. Radar data is market-wide and shared: every
# authenticated user sees the same snapshot. Everything here is educational
# analysis of what is moving now, not financial advice.

import functools  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
from typing import Any  # noqa: E402

from fastapi.concurrency import run_in_threadpool  # noqa: E402
from sqlalchemy import inspect as sa_inspect  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402

from db.models import RadarBackupManifest, RadarHousekeepingRun, RadarTableMetric  # noqa: E402

_RADAR_BAR_S = 300            # one 5-minute bar: the first scan is due one bar after the open
_RADAR_FINAL_GRACE_S = 300    # radar.html FINAL_GRACE: the final tick may land minutes after close + offset
_RADAR_EVENTS_LIMIT = 500
_RADAR_HISTORY_LIMIT = 2000      # radar trips (exit + its entry) per history request
_RADAR_SCAN_TTL_S = 180          # = radar.worker.SCAN_REQUEST_TTL_S: an older pending request has expired
_RADAR_SCAN_COOLDOWN_S = 30      # between two "Scan now" requests
_RADAR_RUNNING_MAX_S = 330       # a running request is live this long (RUNTIME.tick_timeout_s + margin)
_RADAR_SCAN_LOG_TAIL = 50
_RADAR_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_RADAR_NO_DATA_MESSAGE = "The radar has not published any data yet."

# Manual housekeeping run started from the API. Mutated in place (never
# reassigned) so /radar/health reads stay coherent, like _rotation_run_state.
_radar_hk_state: dict[str, Any] = {
    "running": False,
    "run_id": None,
    "mode": None,
    "started_at": None,
    "finished_at": None,
    "status": None,
    "error": None,
}


@functools.lru_cache(maxsize=1)
def _radar_store_singleton():
    from radar.store import RadarStore

    return RadarStore()


def get_radar_store():
    """FastAPI dependency: the process-wide RadarStore.

    One instance per process because RadarStore owns a sync SQLAlchemy engine
    and its pool; building one per request would open a new pool on every
    30-second poll. Imported lazily so a broken radar package cannot stop the
    rest of the API from booting. Tests override this dependency with a fake.
    """
    return _radar_store_singleton()


def _radar_epoch(value: Any) -> float | None:
    """Epoch seconds of an ISO-8601 string ("...Z") or a datetime; None if absent or unparseable."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def radar_is_stale(state: dict, now: datetime) -> bool:
    """True when scans are due and none has landed for RUNTIME.stale_warning_min.

    Port of radar.html `freshness()` so the page and the API agree:
    - scans are due from open + one bar until close + tick offset + grace
      (half days included); outside that window nothing is stale;
    - the scanner's own session times win over the local calendar when its
      snapshot is dated today (an unscheduled closure or a late calendar fix);
    - a failed tick still rewrites the snapshot (`generated_at`), so a radar
      that is running but failing is reported by `status`, not as stale;
    - before today's first scan lands, the clock runs from when it was due,
      so "no scan yet today" also turns stale.
    """
    from radar import calendar_nyse as cal
    from radar.config import RUNTIME

    stale_s = float(RUNTIME["stale_warning_min"]) * 60.0
    offset_s = float(RUNTIME["tick_offset_s"])
    now_s = now.timestamp()
    today = now.astimezone(cal.ET).date()

    session = cal.session_for(today)
    open_s = float(session.open_epoch) if session else None
    close_s = float(session.close_epoch) if session else None
    snap_session = state.get("session") or {}
    if snap_session.get("date") == today.isoformat():
        snap_open = _radar_epoch(snap_session.get("open"))
        snap_close = _radar_epoch(snap_session.get("close"))
        if snap_open is not None and snap_close is not None:
            open_s, close_s = snap_open, snap_close
    if open_s is None or close_s is None:
        return False

    first_scan = open_s + _RADAR_BAR_S
    if not first_scan <= now_s < close_s + offset_s + _RADAR_FINAL_GRACE_S:
        return False
    tick = _radar_epoch(state.get("tick_id"))
    if tick is not None and tick >= first_scan:
        last = _radar_epoch(state.get("generated_at")) or tick
    else:
        last = first_scan + offset_s
    return now_s - last > stale_s


def _radar_ticker(raw: str) -> str:
    sym = (raw or "").strip().upper()
    if not _RADAR_TICKER_RE.match(sym):
        raise HTTPException(status_code=400, detail=f"Invalid ticker: {raw!r}")
    return sym


def _radar_session_date(raw: str) -> str:
    try:
        return date.fromisoformat(raw.strip()).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="session must be YYYY-MM-DD") from None


def _radar_default_session(state: dict, now: datetime) -> str:
    """ET date of the latest processed bar, else today's ET date.

    Not `state.session.date`: after the close the heartbeat is already labelled
    with the next session, which has no rows yet.
    """
    from radar.calendar_nyse import ET

    last_bar = _radar_epoch((state or {}).get("last_bar"))
    moment = datetime.fromtimestamp(last_bar, tz=timezone.utc) if last_bar is not None else now
    return moment.astimezone(ET).date().isoformat()


def _radar_model_dict(obj: Any) -> dict:
    """Every mapped column of an ORM row, JSON-safe."""
    return _jsonable({a.key: getattr(obj, a.key) for a in sa_inspect(type(obj)).column_attrs})


async def _radar_ops_status(db: AsyncSession) -> dict:
    """Latest housekeeping run, latest measurement set and the backup manifest.

    PORT_SPEC section 4 pins no RadarStore read for these ops tables
    (radar.housekeeping writes them on its own engine), so they are read here,
    read-only, like any other table. Newest by timestamp, id breaking ties
    (all metrics of one run share a measured_at).
    """
    run = (await db.execute(
        select(RadarHousekeepingRun)
        .order_by(RadarHousekeepingRun.started_at.desc(), RadarHousekeepingRun.id.desc())
        .limit(1)
    )).scalars().first()
    latest_measured = (
        select(RadarTableMetric.run_id)
        .order_by(RadarTableMetric.measured_at.desc(), RadarTableMetric.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    metrics = (await db.execute(
        select(RadarTableMetric)
        .where(RadarTableMetric.run_id == latest_measured)
        .order_by(RadarTableMetric.table_name)
    )).scalars().all()
    manifest = (await db.execute(
        select(RadarBackupManifest).order_by(RadarBackupManifest.table_name, RadarBackupManifest.month)
    )).scalars().all()
    return {
        "housekeeping": _radar_model_dict(run) if run is not None else None,
        "table_metrics": [_radar_model_dict(m) for m in metrics],
        "backup_manifest": [_radar_model_dict(m) for m in manifest],
    }


@router.get("/radar")
async def radar_snapshot(
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Current radar snapshot (github-spec section 6 state.json) plus `stale`.

    Before the worker has written anything this is still a 200, with
    `status: "no_data"` and no `schema` / `tick_id` (the frontend tells the
    two shapes apart by those keys).
    """
    state = await run_in_threadpool(store.load_state)
    scan_request = await run_in_threadpool(_radar_scan_request, store)
    if not state:
        return {"status": "no_data", "stale": False, "message": _RADAR_NO_DATA_MESSAGE,
                "scan_request": scan_request}
    # Members, warming-up names and today's exits (positions on them may still be open: IV keeps mattering).
    extended = await run_in_threadpool(_radar_extended, store)
    tickers = [x.get("ticker") for x in (state.get("members") or []) + (state.get("heating") or [])
               + (state.get("recent_exits") or []) + (state.get("trending") or []) + (state.get("movers") or [])
               + ((extended or {}).get("movers") or [])
               if isinstance(x, dict) and x.get("ticker")]
    options = await run_in_threadpool(_radar_options, store, tickers)
    option_feed = await run_in_threadpool(_radar_option_feed, store)
    ondemand_feed = await run_in_threadpool(_ondemand_feed)
    fast_quotes = await run_in_threadpool(_radar_fast_quotes, store, state)
    return {**state, "stale": radar_is_stale(state, datetime.now(timezone.utc)),
            "options": _jsonable(options), "scan_request": scan_request, "extended": extended,
            "option_feed": option_feed, "ondemand_feed": ondemand_feed, "fast_quotes": fast_quotes}


def _radar_fast_quotes(store, state: dict) -> dict | None:
    """The fast price overlay between scans (radar/live.py `overlay`: latest prices, today, since entry, 2 / 4
    minute moves). A separate key: the snapshot fields stay the scan's record. None when there is none, it has
    aged out, or it cannot be read."""
    try:
        from radar.live import overlay
        return overlay(store.get_fast_quotes(), state, datetime.now(timezone.utc).timestamp())
    except Exception:  # noqa: BLE001
        logger.warning("Radar fast quotes unreadable", exc_info=True)
        return None


def _ondemand_feed() -> dict | None:
    """The backend's own MarketData usage (utils/marketdata_options.py: Options Lab, strikes, Research,
    positions, P&L snapshot), shown next to the radar's in Scanner health; None without a token."""
    try:
        from utils.marketdata_options import usage
        return usage()
    except Exception:  # noqa: BLE001
        logger.warning("On-demand MarketData usage unreadable", exc_info=True)
        return None


def _radar_saved_settings(store) -> dict | None:
    try:
        return store.get_settings()
    except Exception:  # noqa: BLE001 - the calibrated defaults apply
        logger.warning("Radar settings unreadable", exc_info=True)
        return None


@router.get("/radar/settings")
async def radar_settings(
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """The scan sensitivity: saved levels and their thresholds (`saved`), the dials with what each notch
    sets, and who saved it when. The thresholds the current results were computed with are in the
    snapshot's `sensitivity`."""
    from radar.config import sensitivity_dials, sensitivity_summary

    saved = await run_in_threadpool(_radar_saved_settings, store)
    levels = saved.get("levels") if isinstance(saved, dict) else None
    return {"saved": sensitivity_summary(levels), "dials": sensitivity_dials(),
            "updated_at": (saved or {}).get("updated_at"), "updated_by": (saved or {}).get("updated_by")}


@router.put("/radar/settings", status_code=202)
async def radar_settings_apply(
    body: dict,
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Save the scan sensitivity ({"levels": {dial: 0..6}}) and queue a recompute of the session with it
    (a "rebuild" request the worker runs within seconds; GET /radar `scan_request` follows it). Missing
    dials keep the calibrated notch. 422 on unknown dials or out-of-range levels, 409 `already_running`
    while a scan is running (its outcome would overwrite the queued recompute). Admin only: the
    sensitivity applies to everyone's radar."""
    from radar.config import SENSITIVITY, SENSITIVITY_LEVELS, sensitivity_levels, sensitivity_summary

    if user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Changing the radar sensitivity is admin only")

    raw = body.get("levels") if isinstance(body, dict) else None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail={"error": "invalid", "message": "Send {\"levels\": {...}}."})
    bad = [k for k, v in raw.items() if k not in SENSITIVITY or not isinstance(v, int) or isinstance(v, bool)
           or not 0 <= v < SENSITIVITY_LEVELS]
    if bad:
        raise HTTPException(status_code=422, detail={
            "error": "invalid", "message": f"Unknown dial or level out of 0..{SENSITIVITY_LEVELS - 1}: {', '.join(bad)}"})
    now = datetime.now(timezone.utc)
    current = await run_in_threadpool(store.get_scan_request)
    if isinstance(current, dict) and current.get("status") == "running" \
            and now.timestamp() - (_radar_epoch(current.get("started_at") or current.get("requested_at")) or 0.0) \
            <= _RADAR_RUNNING_MAX_S:
        raise HTTPException(status_code=409, detail={
            "error": "already_running", "message": "A scan is running. Apply again in a few seconds."})
    levels = sensitivity_levels(raw)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    await run_in_threadpool(store.put_settings, {"levels": levels, "updated_at": stamp, "updated_by": user.email})
    request = {"id": now.strftime("%Y%m%dT%H%M%S.%fZ"), "kind": "rebuild", "status": "pending",
               "requested_at": stamp, "requested_by": user.email}
    await run_in_threadpool(store.put_scan_request, request)
    return {"saved": sensitivity_summary(levels), "request": request}


def _radar_scan_request(store) -> dict | None:
    """The latest "Scan now" request, None when it cannot be read (an older worker schema, a DB hiccup):
    the snapshot must still load."""
    try:
        return store.get_scan_request()
    except Exception:  # noqa: BLE001
        logger.warning("Radar scan request unreadable", exc_info=True)
        return None


def _radar_extended(store) -> dict | None:
    """The latest pre-market / after-hours movers scan (radar/extended.py); None when there is none or it
    cannot be read (an older schema, a DB hiccup): the snapshot must still load."""
    try:
        return store.get_extended()
    except Exception:  # noqa: BLE001
        logger.warning("Radar extended-hours movers unreadable", exc_info=True)
        return None


def _radar_option_feed(store) -> dict | None:
    """The MarketData option feed's budget and counters (radar/marketdata.py); None without a token, before
    its first refresh, or when unreadable (the snapshot must still load)."""
    try:
        return store.get_option_feed()
    except Exception:  # noqa: BLE001
        logger.warning("Radar option feed unreadable", exc_info=True)
        return None


def _radar_options(store, tickers: list[str]) -> dict:
    """{ticker: option metrics} of the radar names (radar/options.py); {} when unreadable."""
    try:
        return store.load_option_metrics(tickers)
    except Exception:  # noqa: BLE001
        logger.warning("Radar option metrics unreadable", exc_info=True)
        return {}


def _radar_scan_window(now: datetime) -> str | None:
    """Why a "Scan now" cannot run at `now`, else None: the worker scans from open + 5 min to the close."""
    from radar import calendar_nyse as cal

    ts = now.timestamp()
    s = cal.session_for(now.astimezone(cal.ET).date())
    if s is None or not (s.open_epoch + 300 <= ts < s.close_epoch):
        return ("The market is closed: the radar scans only during regular hours, from 5 minutes after "
                "the open to the close.")
    return None


@router.post("/radar/scan", status_code=202)
async def radar_scan_now(
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Ask the radar worker for a scan now (the latest completed 5-minute bar, fresh quotes and option
    metrics). The worker polls for requests every few seconds and records the outcome in the request,
    which GET /radar returns as `scan_request`. 409 `market_closed` outside the scan window, 409
    `already_requested` while one is pending or running, 429 `cooldown` right after the last one."""
    now = datetime.now(timezone.utc)
    closed = _radar_scan_window(now)
    if closed:
        raise HTTPException(status_code=409, detail={"error": "market_closed", "message": closed})
    current = await run_in_threadpool(store.get_scan_request)
    if isinstance(current, dict):
        asked = _radar_epoch(current.get("requested_at")) or 0.0
        if current.get("status") in ("pending", "running") and now.timestamp() - asked <= _RADAR_SCAN_TTL_S:
            raise HTTPException(status_code=409, detail={
                "error": "already_requested", "message": "A scan is already on its way.", "request": current})
        last = _radar_epoch(current.get("finished_at")) or asked     # the gap is between scans
        if now.timestamp() - last < _RADAR_SCAN_COOLDOWN_S:
            raise HTTPException(status_code=429, detail={
                "error": "cooldown", "message": "A scan just ran. Try again in a few seconds."})
    request = {"id": now.strftime("%Y%m%dT%H%M%S.%fZ"), "status": "pending",
               "requested_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "requested_by": user.email}
    await run_in_threadpool(store.put_scan_request, request)
    return request


def radar_trips(events: list[dict]) -> list[dict]:
    """Pair every EXIT with its ENTER (same session, ticker and episode): one row per stay on the radar,
    newest exit first. An exit whose entry fell outside the window keeps entry fields derived from the
    exit (entry price from the move since entry)."""
    enters = {(e.get("session"), e.get("ticker"), e.get("episode")): e for e in events if e.get("type") == "ENTER"}
    trips = []
    for x in events:
        if x.get("type") != "EXIT":
            continue
        e = enters.get((x.get("session"), x.get("ticker"), x.get("episode"))) or {}
        move, price = x.get("move_since_entry_pct"), x.get("price")
        entry_price = e.get("price")
        if entry_price is None and move is not None and price:
            entry_price = round(price / (1.0 + move / 100.0), 4)
        trips.append({
            "ticker": x.get("ticker"), "direction": x.get("dir"), "session": x.get("session"),
            "episode": x.get("episode"), "entered_at": e.get("ts"), "entry_price": entry_price,
            "entry_detail": e.get("detail"), "entry_intensity": e.get("intensity"), "late": bool(e.get("late")),
            "exited_at": x.get("ts"), "exit_price": price, "held_min": x.get("held_min"),
            "move_since_entry_pct": move, "exit_reason": x.get("reason"), "exit_detail": x.get("detail"),
        })
    trips.sort(key=lambda t: _radar_epoch(t.get("exited_at")) or 0.0, reverse=True)
    return trips


@router.get("/radar/history")
async def radar_history(
    days: int = Query(30, ge=1, le=92),
    ticker: str | None = Query(None, max_length=12),
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Stays on the radar that ended in the last `days` days (hot table; 3-month retention), newest
    first: entry and exit time and price, minutes held, move, exit reason. Max 2000."""
    sym = _radar_ticker(ticker) if ticker else None
    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = await run_in_threadpool(
        store.recent_events, since=since, ticker=sym, limit=2 * _RADAR_HISTORY_LIMIT, types=("ENTER", "EXIT"),
    )
    trips = radar_trips(_jsonable(events or []))[:_RADAR_HISTORY_LIMIT]
    return {"days": days, "ticker": sym, "trips": trips}


@router.get("/radar/events")
async def radar_events(
    days: int = Query(1, ge=1, le=90),
    ticker: str | None = Query(None, max_length=12),
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """ENTER / EXIT events of the last `days` days, newest first (max 500)."""
    sym = _radar_ticker(ticker) if ticker else None
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = await run_in_threadpool(
        store.recent_events, since=since, ticker=sym, limit=_RADAR_EVENTS_LIMIT,
    )
    rows = sorted(rows or [], key=lambda e: _radar_epoch(e.get("ts")) or 0.0, reverse=True)
    return _jsonable(rows[:_RADAR_EVENTS_LIMIT])


@router.get("/radar/ticker/{ticker}")
async def radar_ticker_ticks(
    ticker: str,
    session: str | None = Query(None, description="Session date YYYY-MM-DD; default: the latest scanned session"),
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """One ticker's member / heating rows for a session, oldest first (detail chart)."""
    sym = _radar_ticker(ticker)
    if session:
        session_date = _radar_session_date(session)
    else:
        state = await run_in_threadpool(store.load_state)
        session_date = _radar_default_session(state, datetime.now(timezone.utc))
    rows = await run_in_threadpool(store.member_ticks, sym, session_date)
    rows = sorted(rows or [], key=lambda r: _radar_epoch(r.get("tick")) or 0.0)
    return {"ticker": sym, "session": session_date, "ticks": _jsonable(rows)}


@router.get("/radar/health")
async def radar_health(
    db: AsyncSession = Depends(get_db),
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Scan-log tail (50 newest runs), latest housekeeping run and table
    metrics, the backup manifest, and the state of an API-started run."""
    scan_log = await run_in_threadpool(store.scan_log_tail, _RADAR_SCAN_LOG_TAIL)
    ops = await _radar_ops_status(db)
    return {
        "scan_log": _jsonable(scan_log or []),
        **ops,
        "manual_housekeeping": dict(_radar_hk_state),
    }


def _radar_backup_dir_problem(store, backup_dir: str, now: datetime) -> dict | None:
    """Why a housekeeping run started here must not use `backup_dir`, else None.

    The worker archives into radar.config.BACKUP_DIR (the radar_backups
    volume) and indexes every partition in radar_backup_manifest; a run
    started from the API reconciles that same manifest with the files this
    container sees. So both modes, dry-run included, need:
    - a writable directory: an unmounted volume path is absent or read-only;
    - the worker's files: when the manifest lists live partitions (inside
      retention) and the directory holds none of them, it is not the worker's
      volume (typically a fresh, empty mount point). The run would report
      every partition as missing and record a false ERROR that freezes the
      tables on /radar/health.
    One partition missing out of several is real damage, and expired entries
    are dropped by housekeeping's retention: both are left to the run.
    Blocking (filesystem and one small query): call it in the threadpool.
    """
    from radar import housekeeping
    from radar.config import HOUSEKEEPING

    def problem(reason: str, message: str) -> dict:
        return {"error": "backup_dir_unavailable", "reason": reason, "backup_dir": backup_dir, "message": message}

    if not os.path.isdir(backup_dir):
        return problem("missing", (
            f"Backup directory {backup_dir} does not exist in the API container. Mount the radar_backups "
            "volume there, at the radar worker's RADAR_BACKUP_DIR, before running housekeeping."))
    if not os.access(backup_dir, os.W_OK | os.X_OK):
        return problem("not_writable", (
            f"Backup directory {backup_dir} is not writable in the API container. Mount the radar_backups "
            "volume read-write there before running housekeeping."))

    table = RadarBackupManifest.__table__
    try:
        with store.engine.connect() as conn:
            entries = conn.execute(select(table.c.table_name, table.c.month)).all()
    except SQLAlchemyError:
        logger.warning("Radar housekeeping pre-check could not read %s", table.name, exc_info=True)
        return None   # the run itself reports why the radar tables cannot be read
    cutoff = housekeeping.retention_cutoff(
        now.astimezone(timezone.utc).date(), int(HOUSEKEEPING.get("retention_months", 3)))
    live = sorted(
        (name, month) for name, month in entries
        if name in housekeeping.POLICIES and housekeeping.month_bounds(month)[1] > cutoff
    )
    if live and not any(os.path.isfile(housekeeping.partition_path(backup_dir, name, month))
                        for name, month in live):
        listed = ", ".join(f"{name}/{month}" for name, month in live[:3]) + (", ..." if len(live) > 3 else "")
        return problem("manifest_partitions_absent", (
            f"Backup directory {backup_dir} holds none of the {len(live)} backup partitions listed in "
            f"radar_backup_manifest ({listed}): it is not the radar_backups volume the radar worker writes. "
            f"Mount radar_backups at {backup_dir} in the backend service. If the volume itself was lost, "
            "the nightly housekeeping run reports the missing partitions."))
    return None


def _radar_hk_refuse_overlap() -> None:
    if _radar_hk_state["running"]:
        raise HTTPException(
            status_code=409,
            detail={"error": "already_running", "run_id": _radar_hk_state["run_id"],
                    "mode": _radar_hk_state["mode"]},
        )


def _radar_housekeeping_task(run_id: str, mode: str, store, backup_dir: str) -> None:
    """Background body of POST /radar/housekeeping.

    A plain (sync) function on purpose: Starlette runs sync background tasks
    in its threadpool, so the blocking DB, file and VACUUM work never stalls
    the event loop. housekeeping.run works on the API's RadarStore (the
    database these routes read) and on the backup directory the trigger
    checked, radar.config.BACKUP_DIR, the one the worker's nightly run uses.
    It serializes against the nightly run (advisory lock; a clash reports
    status "busy"). Failures land in `_radar_hk_state`, never raised.
    """
    try:
        from radar import housekeeping

        # record_dry_run: keep a radar_housekeeping_runs row of the plan, so an
        # admin's dry-run shows up on /radar/health under the promised run id.
        report = housekeeping.run(mode=mode, trigger="manual", run_id=run_id, record_dry_run=True,
                                  store=store, backup_dir=backup_dir)
        _radar_hk_state.update(status=str((report or {}).get("status") or "done"))
    except Exception as exc:
        logger.exception("Radar housekeeping %s (%s) failed", run_id, mode)
        _radar_hk_state.update(status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _radar_hk_state.update(running=False, finished_at=datetime.now(timezone.utc).isoformat())


@router.post("/radar/housekeeping", status_code=202)
async def radar_housekeeping_trigger(
    background_tasks: BackgroundTasks,
    mode: str = Query("dry-run", pattern="^(dry-run|apply)$"),
    store=Depends(get_radar_store),
    user: User = Depends(get_current_user),
):
    """Admin only: run radar housekeeping (measure, archive, retention) now.

    Returns 202 with the run id at once; follow it on GET /radar/health.
    `dry-run` (the default) only plans, `apply` archives and purges. Both are
    refused with 503 `backup_dir_unavailable` unless this container sees the
    worker's backup directory (see `_radar_backup_dir_problem`): apply would
    archive onto the wrong disk and then delete the hot rows, and a dry-run
    would record a false ERROR run for partitions it cannot see.
    """
    if user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Radar housekeeping is admin only")
    _radar_hk_refuse_overlap()
    from radar import config as radar_config
    from radar import housekeeping

    # Read at call time (RADAR_BACKUP_DIR, the default of the worker's run) and
    # handed to the run, so it uses exactly the directory checked here.
    backup_dir = radar_config.BACKUP_DIR
    problem = await run_in_threadpool(_radar_backup_dir_problem, store, backup_dir, datetime.now(timezone.utc))
    if problem:
        raise HTTPException(status_code=503, detail=problem)
    _radar_hk_refuse_overlap()   # again: another request may have started a run during the check

    started = datetime.now(timezone.utc)
    run_id = housekeeping.new_run_id(started)
    _radar_hk_state.clear()
    _radar_hk_state.update(
        running=True, run_id=run_id, mode=mode, started_at=started.isoformat(),
        finished_at=None, status="running", error=None,
    )
    background_tasks.add_task(_radar_housekeeping_task, run_id, mode, store, backup_dir)
    return {"status": "accepted", "run_id": run_id, "mode": mode}
