"""Scoreboard: the owner's recorded trades after fees, against the same money in an S&P 500 fund on the same days.

Pure functions over position rows and SPY closes; api/desk_routes.py loads them. Rules, fixed here:
- A trade's money is what was paid: premium x 100 x contracts (stock: price x shares), plus the buying fee.
- Fees come from the owner's money rules: a flat fee per order plus a percentage of the order's value. A contract that
  ended at 0 has no selling fee.
- The fund's result is that same money times SPY's change, dividends included, from the close of the day the trade was
  opened to the close of the day it was closed (open trades: the newest stored close). A trade opened and closed the
  same day gives the fund nothing.
- An open trade counts at its current price minus the selling fee, and is shown apart from the closed ones.
- An option without a saved premium is left out and counted in `incomplete`: its `entry_price` is the stock's price.
- No verdict below MIN_TRADES closed trades. From there: ahead / behind only when the 95% range of the average
  difference per trade excludes zero, otherwise "not_clear".
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable

from radar import calendar_nyse as cal

MIN_TRADES = 30

DEFAULT_RULES: dict[str, Any] = {
    "account_size": None,       # whole account, for the per-trade limit
    "option_money": None,       # set aside for options: cash plus what open options cost
    "option_money_at": None,    # when that figure was saved; later results are added to it
    "stop_below": None,         # no new trades once the option money is at or below this
    "max_loss_pct": 2.0,        # % of the account one trade may lose
    "max_open": 3,
    "max_gap_pct": 5.0,         # buy/sell gap as % of the mid price
    "order_fee": 0.0,           # per order, buying and selling each
    "value_fee_pct": 0.0,       # % of the order's value, each way
}
_RANGES = {"account_size": (0, 1e9), "option_money": (0, 1e9), "stop_below": (0, 1e9), "max_loss_pct": (0.1, 100),
           "max_open": (1, 50), "max_gap_pct": (0.5, 100), "order_fee": (0, 100), "value_fee_pct": (0, 5)}
_OPTIONAL = ("account_size", "option_money", "stop_below")


def rules_of(saved: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULT_RULES, **{k: v for k, v in (saved or {}).items() if k in DEFAULT_RULES}}


def merge_rules(saved: dict[str, Any] | None, payload: Any, now: datetime) -> dict[str, Any]:
    """The saved rules with a partial payload applied: unknown keys dropped, numbers clamped, None clears an optional
    amount. A changed option_money restarts its count from `now`."""
    out = rules_of(saved)
    if not isinstance(payload, dict):
        return out
    before = out["option_money"]
    for key, (lo, hi) in _RANGES.items():
        if key not in payload:
            continue
        raw = payload[key]
        if raw is None or raw == "":
            if key in _OPTIONAL:
                out[key] = None
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v):
            continue
        v = max(lo, min(hi, v))
        out[key] = int(v) if key == "max_open" else (None if key in _OPTIONAL and v == 0 else round(v, 4))
    if out["option_money"] != before:
        out["option_money_at"] = None if out["option_money"] is None else now.isoformat()
    return out


def fee(value: float, rules: dict[str, Any]) -> float:
    """One order's fee; nothing for an order worth nothing (an option that expired worthless is not sold)."""
    return rules["order_fee"] + value * rules["value_fee_pct"] / 100 if value > 0 else 0.0


def et_date(at: datetime) -> date:
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(cal.ET).date()


@dataclass(frozen=True)
class FundPrices:
    """SPY closes in date order; dividends included when every row has them."""
    days: list[date]
    closes: list[float]

    @classmethod
    def from_rows(cls, rows: Iterable[tuple[date, float, float | None]]) -> "FundPrices":
        rows = sorted(rows)
        adj = bool(rows) and all(r[2] for r in rows)
        return cls([r[0] for r in rows], [float(r[2] if adj else r[1]) for r in rows])

    def at(self, d: date) -> float | None:
        i = bisect.bisect_right(self.days, d) - 1
        return self.closes[i] if i >= 0 else None

    def change(self, start: date, end: date) -> float | None:
        a, b = self.at(start), self.at(end)
        return None if a is None or b is None else b / a - 1


def paid(pos: Any) -> float | None:
    """What the position cost before fees; None for an option saved without its premium."""
    if pos.position_type == "STOCK":
        return float(pos.entry_price) * pos.quantity
    return float(pos.premium_paid) * 100 * pos.quantity if pos.premium_paid else None


def trade_result(pos: Any, rules: dict[str, Any], fund: FundPrices, today: date) -> dict[str, Any] | None:
    """One trade after fees beside the fund; None when it cannot be priced."""
    cost = paid(pos)
    closed = pos.status != "OPEN"
    price = pos.close_price if closed else pos.current_price
    if cost is None or price is None:
        return None
    value = float(price) * pos.quantity * (1 if pos.position_type == "STOCK" else 100)
    money = cost + fee(cost, rules)
    start = et_date(pos.opened_at)
    end = et_date(pos.closed_at) if closed and pos.closed_at else today
    change = fund.change(start, end)
    return {"id": pos.id, "ticker": pos.ticker, "opened": start, "closed": end if closed else None, "money": money,
            "fees": fee(cost, rules) + fee(value, rules), "result": value - fee(value, rules) - money,
            "fund": None if change is None else money * change}


def _sums(trades: list[dict[str, Any]]) -> dict[str, Any]:
    known = [t for t in trades if t["fund"] is not None]
    return {"trades": len(trades), "money": round(sum(t["money"] for t in trades), 2),
            "fees": round(sum(t["fees"] for t in trades), 2), "result": round(sum(t["result"] for t in trades), 2),
            "fund": round(sum(t["fund"] for t in known), 2) if len(known) == len(trades) and trades else None}


def verdict(closed: list[dict[str, Any]]) -> dict[str, Any]:
    diffs = [t["result"] - t["fund"] for t in closed if t["fund"] is not None]
    n = len(diffs)
    out: dict[str, Any] = {"state": "too_few", "trades": n, "needed": MIN_TRADES, "low": None, "high": None}
    if n < MIN_TRADES:
        return out
    mean = sum(diffs) / n
    half = 1.96 * math.sqrt(sum((d - mean) ** 2 for d in diffs) / (n - 1)) / math.sqrt(n)
    out.update(low=round(mean - half, 2), high=round(mean + half, 2), average=round(mean, 2))
    out["state"] = "ahead" if mean - half > 0 else "behind" if mean + half < 0 else "not_clear"
    return out


def curve(closed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Running totals by closing day, both lines over the same trades."""
    out: list[dict[str, Any]] = []
    mine = fund = 0.0
    for t in sorted((t for t in closed if t["fund"] is not None), key=lambda t: (t["closed"], t["id"])):
        mine, fund = mine + t["result"], fund + t["fund"]
        row = {"date": t["closed"].isoformat(), "you": round(mine, 2), "fund": round(fund, 2)}
        if out and out[-1]["date"] == row["date"]:
            out[-1] = row
        else:
            out.append(row)
    return out


def group(positions: list[Any], rules: dict[str, Any], fund: FundPrices, today: date) -> dict[str, Any]:
    results = {p.id: trade_result(p, rules, fund, today) for p in positions}
    closed = [r for p in positions if p.status != "OPEN" and (r := results[p.id])]
    live = [r for p in positions if p.status == "OPEN" and (r := results[p.id])]
    wins = [t["result"] for t in closed if t["result"] > 0]
    losses = [t["result"] for t in closed if t["result"] <= 0]
    total = sum(t["result"] for t in closed)
    return {
        "closed": _sums(closed), "open": _sums(live), "verdict": verdict(closed), "curve": curve(closed),
        "wins": len(wins), "average_win": round(sum(wins) / len(wins), 2) if wins else None,
        "average_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "without_best": round(total - max(wins), 2) if wins and len(closed) > 1 else None,
        "incomplete": sum(1 for r in results.values() if r is None),
        "since": min((t["opened"] for t in closed + live), default=None),
    }


def option_cash(positions: list[Any], rules: dict[str, Any]) -> dict[str, Any] | None:
    """The option money now: the saved amount plus what options closed since then made, and how much is free.
    None until an amount is saved."""
    if rules["option_money"] is None:
        return None
    since = datetime.fromisoformat(rules["option_money_at"]) if rules.get("option_money_at") else None
    result = in_open = 0.0
    for p in positions:
        cost = paid(p) if p.position_type != "STOCK" else None
        if cost is None:
            continue
        if p.status == "OPEN":
            in_open += cost + fee(cost, rules)
        elif since and p.closed_at and p.close_price is not None and _aware(p.closed_at) > since:
            value = float(p.close_price) * 100 * p.quantity
            result += value - fee(value, rules) - cost - fee(cost, rules)
    now = rules["option_money"] + result
    return {"saved": rules["option_money"], "result_since": round(result, 2), "now": round(now, 2),
            "in_open_trades": round(in_open, 2), "free": round(now - in_open, 2),
            "stopped": rules["stop_below"] is not None and now <= rules["stop_below"]}


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def scoreboard(positions: list[Any], rules: dict[str, Any], fund: FundPrices, today: date) -> dict[str, Any]:
    options = [p for p in positions if p.position_type != "STOCK"]
    stocks = [p for p in positions if p.position_type == "STOCK"]
    return {"options": group(options, rules, fund, today), "stocks": group(stocks, rules, fund, today),
            "cash": option_cash(positions, rules), "rules": rules,
            "open_options": sum(1 for p in options if p.status == "OPEN"),
            "fund_as_of": fund.days[-1].isoformat() if fund.days else None}
