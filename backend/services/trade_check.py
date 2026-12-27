"""Trade check: what a contract the owner picked costs, what it can lose, and whether it fits their own money rules.

It never says a trade is good. No setup in this app has passed a test (services/CLAUDE.md), so the answer is about cost
and size only: "stop" checks are the owner's rules broken, "warn" checks are facts worth knowing before buying.
`evaluate` is pure; api/desk_routes.py fetches the quote and the stored data."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from radar import calendar_nyse as cal
from services.scoreboard import fee

FEW_DAYS = 7            # calendar days: time decay is fastest
PRICEY_IV = 60          # utils/iv_score.py: "pricey" and up
MIN_WINDOWS = 250       # past windows needed before the break-even history is shown


def sessions_to(today: date, expiry: date) -> int:
    n, d = 0, today
    while d < expiry:
        d = date.fromordinal(d.toordinal() + 1)
        n += cal.is_trading_day(d)
    return n


def reach_share(closes: list[float], sessions: int, move: float, call: bool) -> dict[str, Any] | None:
    """How often the stock ended a stretch of that many sessions past the break-even move, in its own recent past.
    The stretches overlap, so this is a description, not a probability."""
    if sessions < 1 or len(closes) - sessions < MIN_WINDOWS:
        return None
    moves = [closes[i + sessions] / closes[i] - 1 for i in range(len(closes) - sessions)]
    hit = sum(1 for m in moves if (m >= move if call else m <= move))
    return {"share_pct": round(100 * hit / len(moves)), "windows": len(moves), "sessions": sessions}


def _usd(v: float) -> str:
    return f"${v:,.0f}" if abs(v) >= 100 else f"${v:,.2f}"


def evaluate(*, side: str, strike: float, expiry: date, contracts: int, bid: float | None, ask: float | None,
             spot: float | None, rules: dict[str, Any], cash: dict[str, Any] | None, open_options: int,
             held: int, earnings: tuple[date, str | None] | None, earnings_first: bool, iv: dict[str, Any] | None,
             drop_pct: int, closes: list[float], today: date, session_open: bool) -> dict[str, Any]:
    call = side == "CALL"
    days = (expiry - today).days
    checks: list[dict[str, str]] = []

    def add(key: str, level: str, title: str, detail: str) -> None:
        checks.append({"key": key, "level": level, "title": title, "detail": detail})

    numbers: dict[str, Any] = {"days_left": days, "bid": bid, "ask": ask, "spot": spot}
    if not bid or not ask or ask < bid:
        add("quote", "stop", "No buy and sell price",
            "Without both prices the cost of this trade is not known. Try a strike closer to the stock price, or look "
            "again when the market is open.")
    else:
        mid = (bid + ask) / 2
        value, back = ask * 100 * contracts, bid * 100 * contracts
        buy_fee, sell_fee = fee(value, rules), fee(back, rules)
        cost = value + buy_fee
        gap_pct = (ask - bid) / mid * 100
        round_trip = cost - (back - sell_fee)
        level_price = round(ask * (1 - drop_pct / 100), 2)
        exit_loss = cost - (level_price * 100 * contracts - fee(level_price * 100 * contracts, rules))
        numbers.update(mid=round(mid, 4), cost=round(cost, 2), fees=round(buy_fee + sell_fee, 2),
                       gap_pct=round(gap_pct, 1), round_trip=round(round_trip, 2),
                       round_trip_pct=round(round_trip / cost * 100, 1), max_loss=round(cost, 2),
                       exit_price=level_price, exit_loss=round(exit_loss, 2), exit_drop_pct=drop_pct)

        if gap_pct > rules["max_gap_pct"]:
            add("gap", "stop", f"Buy/sell gap is {gap_pct:.1f}%",
                f"Your limit is {rules['max_gap_pct']:g}%. Buying and selling straight back would lose "
                f"{_usd(round_trip)}.")
        else:
            add("gap", "ok", f"Buy/sell gap is {gap_pct:.1f}%",
                f"Within your {rules['max_gap_pct']:g}% limit. Buying and selling straight back would lose "
                f"{_usd(round_trip)}, fees included.")

        if rules["account_size"]:
            limit = rules["account_size"] * rules["max_loss_pct"] / 100
            text = (f"An option can end worth nothing, so the most you can lose is {_usd(cost)}. Your limit per trade is "
                    f"{_usd(limit)} ({rules['max_loss_pct']:g}% of the account).")
            if cost > limit:
                fits = int(limit // (cost / contracts))
                more = (f" {fits} contract{'s' if fits != 1 else ''} would fit." if fits else
                        " Even one contract is too big.")
                add("size", "stop", "Too big for your account", text + more)
            else:
                add("size", "ok", "Size fits your account", text)
        else:
            add("size", "warn", "No account size saved",
                f"The most you can lose is {_usd(cost)}. Save your account size to check it against your limit.")

        if cash is None:
            add("cash", "warn", "No option money saved", "Save the amount you set aside for options to check it here.")
        elif cost > cash["free"]:
            add("cash", "stop", "Not enough option money",
                f"This costs {_usd(cost)} and {_usd(max(cash['free'], 0))} is free. The rest would come from your other "
                "savings or borrowed money.")
        else:
            add("cash", "ok", "Option money covers it",
                f"{_usd(cash['free'] - cost)} of your option money would be left.")

        gap_loss = (ask - bid) / ask * 100
        if gap_loss >= drop_pct / 2:
            add("exit", "warn", "Your exit limit is close from the start",
                f"The gap alone puts you {gap_loss:.0f}% down, and your exit alert is at {drop_pct}% down.")

        if spot:
            even = strike + ask if call else strike - ask
            move = even / spot - 1
            numbers.update(break_even=round(even, 2), break_even_move_pct=round(move * 100, 1))
            reach = reach_share(closes, sessions_to(today, expiry), move, call)
            if reach:
                numbers["reach"] = reach

    if cash and cash["stopped"]:
        add("stopped", "stop", "New trades are paused",
            f"Your option money is at {_usd(cash['now'])}, and you chose to stop at {_usd(rules['stop_below'])}.")
    if open_options >= rules["max_open"]:
        add("open", "stop", f"{open_options} option trades already open", f"Your limit is {rules['max_open']} at once.")
    if held:
        add("held", "warn", "You already hold options on this stock", "Two trades on one stock win or lose together.")
    if earnings and earnings_first:
        when, timing = earnings
        at = {"BMO": " before the open", "AMC": " after the close"}.get(timing or "", "")
        add("earnings", "warn", f"Earnings on {when.day} {when:%b}{at}",
            "That is before this option expires. Option prices often drop right after a report, even when the stock "
            "moves your way.")
    if days <= FEW_DAYS:
        add("time", "warn", f"{days} day{'s' if days != 1 else ''} left" if days else "Expires today",
            "Options lose value fastest in the last week.")
    if iv and iv.get("score") is not None and float(iv["score"]) >= PRICEY_IV:
        add("iv", "warn", f"Options on this stock are {iv.get('label', 'pricey')} now",
            f"The IV cost score is {float(iv['score']):.0f} of 100. If it falls back, the option loses value even with "
            "the stock unchanged.")
    if not session_open:
        add("closed", "warn", "The market is closed", "These prices are from the last session. Check again after the open.")

    levels = {c["level"] for c in checks}
    checks.sort(key=lambda c: ("stop", "warn", "ok").index(c["level"]))
    return {"verdict": "stop" if "stop" in levels else "warn" if "warn" in levels else "ok", "checks": checks,
            "numbers": numbers}


def in_regular_session(now: datetime) -> bool:
    return cal.phase_at(now)[0] == "regular"
