# A new score, tested on recommendations that do not exist yet (pre-registration)

Written 2026-12-24, before any recommendation it will be judged on. Code: `backend/services/score_v2.py`. Read-only;
the live score, labels and recommendations do not change. Measured patterns, not advice.

## Why

On 10,464 recommendations (131 dates to 2026-12-24) the live conviction score did not rank stocks: IC -0.025 at T+5,
t -0.9 (`backend/services/CLAUDE.md` § Score review). Three small leads came out of about 25 verdicts on that sample, so
some may be luck. They can only be judged on new data.

## The rule (fixed)

- **Direction score**, -2 to +1: the stored options-flow points divided by 15, clipped to +-1, minus 1 when "High Short
  Interest" or "Stock Already Moved" fired. News tone, sector news, geopolitics, trend, analysts and earnings are out:
  none passed.
- **Big-move reading**: log((articles naming the company in the last 48 h + 1) / (the name's usual 48 h over the 28 days
  before + 1)). It says how much, never which way.

## The tests (T+5, from the next session's open, daily rank correlation)

| Test | Passes when |
|---|---|
| D | the direction score ranks returns minus SPY, and its average beats the live score's on the same dates |
| M1 | the big-move reading ranks the size of the move relative to the name's own usual move, holding the rec day's move fixed |
| M2 | the same, relative to the name's 30-day implied vol that day (`iv_daily`) |

M1 without M2 means the bigger move is already in the option price: true, but not worth paying for.

**Two looks, no others.** Sample: recommendation dates from 2026-12-28.

| Look | Finished rec dates | Expected | Bar |
|---|---|---|---|
| 1 | first 60 | about 1 April 2027 | t >= 2.8, right sign in both halves |
| 2 | first 120 | about 28 June 2027 | t >= 2.0, right sign in both halves |

The bars keep the chance that luck alone passes one test across both looks at about 2.5%, so about 7% for the three
tests together. The report prints progress only until a look is due and always uses exactly its first 60 / 120 dates.

**Power, honestly:** if the leads are exactly as strong as they looked, each has roughly even odds of passing at 120
dates, and leads usually shrink. A FAIL means "not strong enough to rely on", not "proven useless".

## What a verdict means

- D PASS: propose showing the new score beside the live one. Switching the live score needs the owner's decision.
- M1 and M2 PASS: propose a "bigger move than priced" flag. It still says nothing about costs or timing.
- Anything else: the live labels keep their note and no replacement is proposed from these leads.

## Change log

Changes to the inputs during the test (options-flow signals, short interest, stock already moved, article matching, IV
capture):
- IV capture (written 2026-12-25, meant to be live before the first test day, 2026-12-28): half days are captured at 12:00
  ET (none before: the 15:00 run found the market closed) and names without a reading are tried a second time. More
  readings, measured the same way.

Not an input, listed because it changes the live score that test D compares against: moved earnings dates are removed
(`services/earnings_calendar.py`, written 2026-12-25, in force from its deploy). Ratings without a firm or a real date
are no longer stored, and a Finnhub insider trade is sized by the trade, not by the holding left after it (written
2026-12-25, in force from their deploy). Yahoo's rating history and FMP's insider trades are shown and add no points.

Known property of an input, kept as it was: the options-flow points of the 10:00 run mostly use the previous session's
volume. Since 2026-12-25 the signal text says so; the points did not change.

Also not an input, but it changes the live score: a rating now counts on its day and through the next trading session, and
for as long after it first reaches us if a feed was late (before: 48 hours, which lost Friday's on Monday).
