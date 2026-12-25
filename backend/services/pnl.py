"""Portfolio P&L snapshot worker.

Runs nightly via APScheduler (post-market-close). For each active user
the worker:
  1. Refreshes current_price on all OPEN positions (stocks: yfinance; options:
     config.PNL_SNAPSHOT_OPTION_MARK, the MarketData mid by default).
  2. Computes unrealized P&L (sum across OPEN positions).
  3. Computes realized P&L for positions closed today (closed_at::date
     == snapshot_date).
  4. UPSERTs one row into portfolio_pnl_snapshot keyed by (user_id, date).

Re-running the same day is idempotent: the unique constraint
(user_id, snapshot_date) drives an ON CONFLICT update.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.connection import async_session
from db.models import PortfolioPnlSnapshot, Position, User
from utils.data_sources import DataSourceClient

logger = logging.getLogger(__name__)


async def mark_option_positions(
    positions: list[Position], client: DataSourceClient, *, use_marketdata: bool, consumer: str,
    marks: dict[int, dict] | None = None,
) -> int:
    """Set current_price (and price_source / price_basis / price_as_of) of the OPEN CALL / PUT positions.

    With `use_marketdata` the exact contract is priced from MarketData (utils/marketdata_options.py): the mid of
    a two-sided, sane quote, else its last trade. Any contract MarketData does not price (no token, the budget,
    an adjusted contract, no quote) falls back to Yahoo's last trade: the ticker's spread chain, then the exact
    expiry (the spread holds only 8 expiries). Failures are silent per position (the old price stays).
    Returns how many positions got a new price; `marks`, when given, is filled with {position id: the mark used}
    (price, basis, source, and bid / ask from MarketData)."""
    loop = asyncio.get_event_loop()
    chains: dict[str, dict] = {}
    updated = 0
    for pos in positions:
        if pos.status != "OPEN" or pos.position_type not in ("CALL", "PUT") or not pos.expiry or not pos.strike_price:
            continue
        target = float(pos.strike_price)
        if use_marketdata:
            try:
                mark = await loop.run_in_executor(
                    None, lambda p=pos: client.get_option_contract_quote(
                        p.ticker, p.expiry, "call" if p.position_type == "CALL" else "put",
                        float(p.strike_price), consumer=consumer),
                )
            except Exception:
                logger.exception("marketdata mark failed for %s", pos.ticker)
                mark = None
            if mark and mark.get("price"):
                pos.current_price = Decimal(str(round(float(mark["price"]), 2)))
                pos.price_source, pos.price_basis = "marketdata", mark.get("basis") or "mid"
                pos.price_as_of = _parse_iso(mark.get("as_of")) or datetime.now(timezone.utc)
                if marks is not None:
                    marks[pos.id] = mark
                updated += 1
                continue
        expiry_str = pos.expiry.isoformat()
        side = "calls" if pos.position_type == "CALL" else "puts"
        last_price: float | None = None
        if pos.ticker not in chains:
            try:
                ch = await loop.run_in_executor(
                    None, lambda t=pos.ticker: client.get_options_chain(t, mode="spread"),
                )
                chains[pos.ticker] = ch or {}
            except Exception:
                logger.exception("pnl: chain fetch failed for %s", pos.ticker)
                chains[pos.ticker] = {}
        ch = chains.get(pos.ticker, {})
        chain_map = ch.get("chains", {}) if isinstance(ch, dict) else {}
        exp_chain = chain_map.get(expiry_str) if chain_map else None
        if exp_chain:
            for c in exp_chain.get(side, []):
                strike = c.get("strike")
                if strike is None:
                    continue
                if abs(float(strike) - target) < 0.01:
                    lp = c.get("lastPrice")
                    if lp is not None and float(lp) > 0:
                        last_price = float(lp)
                    break

        if last_price is None:
            try:
                last_price = await loop.run_in_executor(
                    None,
                    client.get_option_contract_price,
                    pos.ticker, expiry_str, target, side,
                )
            except Exception:
                logger.exception("pnl: contract lookup failed for %s %s %s", pos.ticker, expiry_str, target)

        if last_price is not None and last_price > 0:
            pos.current_price = Decimal(str(round(last_price, 2)))
            pos.price_source, pos.price_basis = "yahoo", "last"
            pos.price_as_of = datetime.now(timezone.utc)
            if marks is not None:
                marks[pos.id] = {"price": last_price, "basis": "last", "source": "yahoo"}
            updated += 1
    return updated


def _parse_iso(v: Any) -> datetime | None:
    try:
        return datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


async def _refresh_user_positions(
    session: AsyncSession, user_id: int, client: DataSourceClient
) -> None:
    """Mutate OPEN positions' current_price for user_id in-place. Same rules as /api/positions/refresh-all;
    the option mark follows config.PNL_SNAPSHOT_OPTION_MARK ("marketdata": the MarketData mid, Yahoo when it
    cannot; "yahoo": Yahoo's last trade). Failures per-ticker are swallowed silently."""
    from config import PNL_SNAPSHOT_OPTION_MARK

    pos_q = await session.execute(
        select(Position).where(
            Position.user_id == user_id,
            Position.status == "OPEN",
        )
    )
    positions = list(pos_q.scalars())
    if not positions:
        return

    stock_tickers = sorted({p.ticker for p in positions if p.position_type == "STOCK"})
    loop = asyncio.get_event_loop()
    stock_prices: dict[str, float] = {}

    for tk in stock_tickers:
        try:
            data = await loop.run_in_executor(None, client.get_stock_data, tk)
            p = (data or {}).get("price")
            if p is not None:
                stock_prices[tk] = float(p)
        except Exception:
            logger.exception("pnl: stock fetch failed for %s", tk)

    for pos in positions:
        if pos.position_type == "STOCK":
            price = stock_prices.get(pos.ticker)
            if price is not None:
                pos.current_price = Decimal(str(round(price, 2)))
    await mark_option_positions(positions, client, use_marketdata=PNL_SNAPSHOT_OPTION_MARK == "marketdata",
                                consumer="pnl_snapshot")


def _pnl_for_position(pos: Position) -> Decimal:
    """Unrealized P&L for a single OPEN position. Mirrors the on-the-fly
    computation in api/routes._compute_position_fields."""
    if pos.current_price is None:
        return Decimal("0")
    current = pos.current_price
    if pos.position_type == "STOCK":
        return (current - pos.entry_price) * pos.quantity
    # CALL / PUT: P&L vs premium paid (or entry if no premium captured)
    basis = pos.premium_paid if pos.premium_paid is not None else pos.entry_price
    return (current - basis) * pos.quantity * 100


async def _snapshot_user(session: AsyncSession, user: User, today: date) -> dict[str, Any]:
    """Compute today's P&L row for one user and UPSERT it. Returns a summary
    dict for logging."""
    open_q = await session.execute(
        select(Position).where(
            Position.user_id == user.id,
            Position.status == "OPEN",
        )
    )
    open_positions = list(open_q.scalars())
    unrealized = sum((_pnl_for_position(p) for p in open_positions), Decimal("0"))

    # Realized today: positions whose closed_at falls on `today`
    today_start = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
    today_end = datetime.combine(today, datetime.max.time(), tzinfo=timezone.utc)
    closed_today_q = await session.execute(
        select(Position).where(
            Position.user_id == user.id,
            Position.status == "CLOSED",
            Position.closed_at.is_not(None),
            Position.closed_at.between(today_start, today_end),
        )
    )
    closed_today = list(closed_today_q.scalars())
    realized_today = sum(
        (p.realized_pnl for p in closed_today if p.realized_pnl is not None),
        Decimal("0"),
    )

    # Cumulative realized — sum over ALL closed positions for this user
    cum_q = await session.execute(
        select(Position.realized_pnl).where(
            Position.user_id == user.id,
            Position.status == "CLOSED",
            Position.realized_pnl.is_not(None),
        )
    )
    realized_cum = sum((row[0] for row in cum_q.all()), Decimal("0"))

    stmt = pg_insert(PortfolioPnlSnapshot).values(
        user_id=user.id,
        snapshot_date=today,
        unrealized_pnl=unrealized.quantize(Decimal("0.01")),
        realized_pnl_today=realized_today.quantize(Decimal("0.01")),
        realized_pnl_cumulative=realized_cum.quantize(Decimal("0.01")),
        open_count=len(open_positions),
        closed_count_today=len(closed_today),
    ).on_conflict_do_update(
        constraint="uq_pnl_snapshot_user_date",
        set_=dict(
            unrealized_pnl=unrealized.quantize(Decimal("0.01")),
            realized_pnl_today=realized_today.quantize(Decimal("0.01")),
            realized_pnl_cumulative=realized_cum.quantize(Decimal("0.01")),
            open_count=len(open_positions),
            closed_count_today=len(closed_today),
        ),
    )
    await session.execute(stmt)

    return {
        "user_id": user.id,
        "unrealized": float(unrealized),
        "realized_today": float(realized_today),
        "open_count": len(open_positions),
        "closed_today": len(closed_today),
    }


async def run_pnl_snapshot() -> dict[str, Any]:
    """APScheduler entry. Refresh prices + write today's P&L row per user."""
    from services.run_log import (
        STATUS_FAILED,
        STATUS_SUCCESS,
        record_run_finish,
        record_run_start,
    )

    global_run_id = await record_run_start(phase="pnl_snapshot", user_id=None)
    started = datetime.now(tz=timezone.utc)
    today = started.date()
    summary: dict[str, Any] = {
        "started_at": started.isoformat(),
        "users_processed": 0,
        "errors": 0,
    }
    session = async_session()
    client = DataSourceClient()
    try:
        users_q = await session.execute(select(User).where(User.is_active.is_(True)))
        users = list(users_q.scalars())

        for user in users:
            try:
                await _refresh_user_positions(session, user.id, client)
                row_summary = await _snapshot_user(session, user, today)
                await session.commit()
                summary["users_processed"] += 1
                # Per-user log row (lets a user see "my snapshot ran at X")
                u_run = await record_run_start(phase="pnl_snapshot", user_id=user.id)
                await record_run_finish(u_run, status=STATUS_SUCCESS, meta=row_summary)
            except Exception as exc:
                logger.exception("pnl_snapshot failed for user %s", user.id)
                summary["errors"] += 1
                await session.rollback()
                u_run = await record_run_start(phase="pnl_snapshot", user_id=user.id)
                await record_run_finish(
                    u_run,
                    status=STATUS_FAILED,
                    error_message=f"{type(exc).__name__}: {exc}",
                )
    finally:
        client.close()
        await session.close()

    summary["finished_at"] = datetime.now(tz=timezone.utc).isoformat()
    logger.info("P&L snapshot done: %s", summary)
    await record_run_finish(
        global_run_id,
        status=STATUS_SUCCESS if summary["errors"] == 0 else STATUS_FAILED,
        meta={k: v for k, v in summary.items() if k not in {"started_at", "finished_at"}},
    )
    return summary
