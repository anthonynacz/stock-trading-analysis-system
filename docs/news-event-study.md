# News event study: does what happened (not the tone) predict returns? (pre-registration)

Written **before** any analysis code, any classification and any look at the labels (2026-12-18). This document
is the contract: `python -m services.news_event_study report` prints one PASS / FAIL / NOT ENOUGH DATA line per
hypothesis against the rules below. Nothing here is tuned after seeing results. Not financial advice: this
measures patterns in past data; nothing in it is a recommendation or a forecast.

It lives in the root `docs/` because the services' design documents live there (`docs/iv-score-design.md`); the
radar keeps its own (`backend/radar/docs/phase-study.md`, the pattern this follows).

## Why

Measured 2026-12-18 on production (`services/signal_report.py`, 10,581 recs, 2026-06-22..12-17): the engine's
news sentiment signals (48-hour plain average of FinBERT tone scores of headline + summary) add nothing over the
other names of the same day; the average's information coefficient (IC) is +0.016 / -0.004 / -0.020 at T+1 / T+5
/ T+20, and three re-weightings were no better. FinBERT reads the tone of the wording, not what happened. This
study asks a language model to read each stored article and say **what happened, to which company, in which
direction, how material, and whether it is new**, then scores those labels with the same yardstick. Nothing in
the live pipeline changes because of this study; a PASS only makes event labels a candidate for a further,
separately pre-registered live shadow test.

## The question

On the same ticker-days and with the same return measurement as the signal report, does a per-ticker-day **event
score** built from model labels predict the next-open, SPY-adjusted forward return, where the FinBERT average does
not?

## Data and filters

- **Sample window:** the recommendations of the last **180 days** before the first `classify` start (the
  signal report's default). The window (`since`, `today`) is written to the cache's manifest at the first start
  and never recomputed on a resume; the report uses it.
- **Ticker-days:** one per stored recommendation (`recommendations`: ticker, date). Its time **t** is the rec's
  generation time, `max(created_at, revised_at)` (mostly the 16:30 ET run), as in the signal report.
- **Articles of a ticker-day:** articles linked to the ticker (`news_ticker_relevance`) with `published_at` in
  `[t - 48 h, t)` **and** `detected_at <= t` (the signal report's no-look-ahead rule: only what the engine could
  have seen at t).
- **Pairs classified:** article-ticker pairs with **relevance >= 0.7** (the ticker is named in the headline (1.0)
  or the summary (0.7); third-party mentions (0.6), API tags (0.5) and searched (0.3) are not classified),
  published in the sample window (from 72 h before `since`), for tickers that have a rec in the window.
  **De-duplicated by `content_hash` per ticker**: one label per (content_hash, ticker), applied to every article
  with that hash for that ticker. A missing `content_hash` is computed as the news scanner does (SHA-256 of
  lower-cased, whitespace-collapsed `headline + " " + summary`). The share of pairs this keeps is unknown until
  `plan` runs on the server; the report prints it.
- **Text sent:** headline (at most 300 characters) and summary (at most 1,000 characters), the source name, the
  ticker and its company name from `universe_stocks`. No publication date or time is sent.

## Taxonomy (fixed enumerations)

One JSON object per article, no free-text field:

| Field | Values |
|---|---|
| `event_type` | earnings_result, guidance, analyst_action, m_and_a, contract_or_customer, product_or_launch, legal_or_regulatory, management_change, capital_raise_or_buyback, insider_or_holder, macro_or_sector, price_move_recap, opinion_or_listicle, other |
| `subject` | primary (the article is about THIS ticker), secondary (it matters to this ticker but is about another company or the sector), mentioned_only |
| `direction` | negative / neutral / positive, scored -1 / 0 / +1: is the reported fact good or bad for this company's shareholders, judged from the text alone |
| `materiality` | low / medium / high |
| `novelty` | new_fact (reports something that just happened or was just announced), follow_up (new detail on a known event), recap_of_known (restates known facts) |
| `confidence` | low / medium / high (reported only; not used in any score) |

The prompt asks for a classification of the text only, never a prediction. An output that does not validate
against these enumerations is retried once, then counted as **unparsed** and left out of every score.

## Scoring rule (fixed)

For a ticker-day, take its articles (above) whose label is parsed and **qualifies**: `subject = primary`,
`novelty = new_fact`, `event_type` not in {price_move_recap, opinion_or_listicle, macro_or_sector}.
Group the qualifying articles into **stories** with the signal report's distinct-story rule: the same first 8
normalised headline words (lowercase, letters and digits) within 24 h of the story's first article. Each story
counts once, with the label of its earliest article:

**event score S = sum over stories of direction x weight(materiality)**, weights low 1, medium 2, high 3.

A ticker-day without a qualifying story has S = 0. Derived scores use the same rule on other article sets:
- **excluded score X:** the parsed articles that do NOT qualify (recaps, opinion, macro / sector, secondary,
  mentioned only, follow-ups, recaps of known facts), same story rule and weights.
- **earnings score E:** qualifying articles with `event_type` in {earnings_result, guidance} only.

**New stories / episodes:** a story is *new* on a ticker-day when its first article was published after the
generation time of the ticker's rec on the previous rec date (every story is new when the ticker had no rec
then). A **positive (negative) event episode** is a ticker-day with at least one new qualifying story of
direction +1 (-1). An **earnings episode** is a ticker-day whose new earnings / guidance stories have a non-zero
sum; its direction is the sign of that sum.

## Evaluation (the signal report's machinery, unchanged)

- **Returns:** `quant_daily_bars`, entry at the open of the first session after the rec date (dividend-adjusted),
  exit at the close k sessions later (k = 1, 5, 20), minus SPY over the same prices (`signal_report.forward_returns`,
  open entry).
- **IC:** per date, Spearman rank correlation between the score and the return over the ticker-days of that date
  (at least 5 names), averaged over dates; t with Newey-West lag k-1 (`signal_report.information_coefficient`).
  Top-minus-bottom quintile is printed beside it.
- **IC universe (H1, H3):** the ticker-days on which the engine's FinBERT average exists (at least one linked
  article, any relevance, in the window): the same ticker-days for both, so the comparison is like for like.
- **Same-day baseline (H2):** per date, mean return of the episodes minus mean return of the other recs of that
  date without a qualifying story of that sign in the window; averaged over dates with both groups; 95% interval
  by the moving-block bootstrap (block = k, 1,000 draws, seed 7) (`signal_report.block_bootstrap_ci`).
- **Halves:** the rec dates of the sample sorted; the first floor(n/2) dates are the first half, the rest the
  second. Every hypothesis must hold in **both halves**.

## Hypotheses and pass criteria

Below a minimum the verdict is **NOT ENOUGH DATA**.

| | Hypothesis | PASS when | Minimum per half |
|---|---|---|---|
| H1 | The event score S predicts the T+1 return better than the FinBERT average | IC(S, T+1) > 0 with t >= 2 over the whole sample; IC > 0 in each half; and the per-date IC of S minus the IC of the engine average (same ticker-days, common dates) has a mean > 0 over the whole sample and in each half | 20 dates with an IC of S; 50 ticker-days with S != 0 |
| H2 | Positive event episodes beat, negative event episodes lag, the other names of the same day at T+1 | positive: interval lower bound > 0; negative: interval upper bound < 0; each in each half (two verdicts, H2+ and H2-) | 30 episodes with a T+1 return; 20 dates with both groups |
| H3 | The articles the rule excludes carry no signal (the filter removes noise, not signal) | abs(t) < 2 for IC(X, T+1) over the whole sample and in each half | 20 dates with an IC of X; 50 ticker-days with X != 0 |
| H4 | Earnings / guidance direction predicts T+1 and the drift to T+5 | per earnings episode x = direction x (return minus the mean return of all recs that date); per-date mean of x averaged over dates with t >= 2 (Newey-West lag k-1) and mean > 0, at T+1 and at T+5, in each half | 40 earnings episodes; 15 dates |

What a verdict means: H1 and H2 PASS make event labels a candidate for a separately pre-registered live shadow
test (labels computed, not used), nothing more. FAIL on H1 and H2 closes event-based news for this engine as
measured. H3 FAIL means the filter throws away signal (or keeps anti-signal): the rule would need a new version,
measured on new data. H4 informs whether an earnings-only signal is worth testing.

## Leakage (hindsight) controls

A language model may have been trained on text written after an article's date and so "know" what the stock did
next; its labels could then carry the outcome. Mitigations, all fixed now:
1. The prompt asks for a classification of the text only, explicitly not a prediction; the output has no
   free-text field, only the enumerations above, so no forecast can ride into the score. No date is sent.
2. **Training cutoff:** the model's stated training cutoff is kept in a constant with its source. If it is
   known, the report repeats H1's IC and H2 on the ticker-days dated after the cutoff (plus 2 days), separately.
   If it is unknown, the report says so and every result is to be read as potentially contaminated.
3. **Anonymised control:** a random subsample of **300** classified pairs (seed 20261218) is classified again with
   the ticker and the company name replaced by `[COMPANY]` and dates removed from the text (month-day dates,
   numeric dates, years, weekday names). Reported: agreement of the direction labels (and of event type and
   subject) between the named and anonymised runs. **Direction agreement below 85% is reported as evidence of
   leakage or name bias.** Also reported: how often each run's non-zero direction matches the sign of the
   ticker's SPY-adjusted open-to-close return in the first session opening after publication; a named run that
   matches materially more often than the anonymised one is the signature of hindsight.

## Not tuned, reported apart

- No change to the taxonomy, weights, filters, story rule, windows, horizons, minimums, prompt or model after any
  label exists. A changed prompt is a new **prompt version** (a constant in the cache key), classified anew and
  reported separately from version 1; it never replaces this verdict.
- **Exploratory** (printed under that heading, never a verdict): the **fresh** timing variant (S using only
  articles published at or after 16:00 ET of the last session before the rec date: news the market had the least
  time to price) at T+1; ICs of S at T+5 and T+20; H2 on all ticker-days instead of episodes.

## Caveats (printed with the report)

- **Multiple comparisons:** 4 hypotheses (5 verdicts), each tested on the whole sample and two halves, plus the
  exploratory lines: about one |t| >= 2 can appear by chance among them.
- One sample, one market period (about six months); halves are not independent of regime changes inside it.
- The labels come from one model at one prompt version; a different model may label differently.
- Returns ignore costs and options; the ticker-days are the engine's recs (a selected universe), not the market.
- Recs are stored per last write (mostly 16:30 ET); later news on the same day is outside the window by design.

## Amendments

- **2026-12-18, before any label exists and before any model run or data was seen:** the news phase now also
  stores FMP stock news, company press releases and SEC filings (8-K, 6-K and amendments) for the watchlist, with
  `market_news.is_extra = true` (`services/news_extras.py`). The engine never sees these rows, so they are
  **excluded from the pre-registered sample**: the study reads only `is_extra = false` (`db.news_sets.legacy_news`),
  the set the engine's news signals were built from. Extras may be reported only in a clearly separate
  **exploratory** section, once enough history has accumulated, never as or within a verdict. Nothing else changes:
  hypotheses, taxonomy, weights, filters, windows and pass criteria are as written above.
- **2026-12-24, recorded after the run (implementation details, no rule changed):** the sample manifest is written at
  the first start that passes the approval and budget checks; article rows deleted since then count as unparsed;
  `classify` pauses during the weekday pipeline phases.

## Result (2026-12-24, prompt version 1)

Sample 2026-06-26..2026-12-23, 10,487 recs on 131 dates; 208,316 pairs labelled, 0 unparsed, $14.88. Returns are
next-session open to close of T+k minus SPY.

| | Verdict | Whole | First half | Second half |
|---|---|---|---|---|
| H1: event score vs T+1 | FAIL | IC -0.002, t -0.1 | -0.014, t -1.0 | +0.010, t +0.6 |
| H2+: positive episodes, T+1 | FAIL | +16 bp [+4, +29] | +16 [-1, +33] | +17 [-3, +37] |
| H2-: negative episodes, T+1 | FAIL (wrong sign) | +23 bp [+2, +45] | +37 [+7, +73] | +9 [-16, +34] |
| H3: excluded articles (control) | PASS | IC -0.012, t -0.9 | +0.007, t +0.4 | -0.030, t -1.5 |
| H4: earnings / guidance, T+1 | FAIL | +39 bp, t +2.2 | +19, t +0.9 | +58, t +2.0 |
| H4: earnings / guidance, T+5 | FAIL | +77 bp, t +1.3 | +13, t +0.2 | +144, t +1.4 |

- The event score is no better than the FinBERT average (IC difference -0.012, t -0.8).
- Names with a positive and names with a negative event both beat the same-day names, so the labelled direction does
  not separate winners from losers.
- **Label reliability:** the anonymised control agrees on direction in 66% of pairs (bar: 85%), on event type in 67%,
  on subject in 49%. There is no named-vs-named repeat, so name bias or leakage cannot be told apart from
  run-to-run noise. Noisy labels could also hide a weak effect: this is "not found", not proof of absence.
- Only 6% of pairs had a direction, the company as subject and a new fact; 93% were rated low materiality.

## Label audit (designed 2026-12-24, after the result and before any audit label)

The study checked the format of its labels, not their accuracy, and its articles were linked to tickers by a rule that
let ordinary words match ("buy now" -> NOW). `services/news_label_audit.py` measures both on a fixed sample (200 pairs
that counted in the score, 200 that did not, seed 20261224): agreement with a stronger model that has not seen the
labels, agreement of the study's model with itself, the share of wrong links, and 30 pairs read blind by the owner.
**Bar, fixed now:** direction agreement with the referee of at least 85% on the pairs that counted. Below it the result
above is reported as "labels too unreliable to tell", not as evidence against event-based news. The audit never changes
the verdicts themselves; a new test needs a new version on new data.

**Audit result (2026-12-24, 400 pairs, $1.24): below the bar, so the study is inconclusive.**

| Agreement of the study's labels with | Direction, counted pairs | Direction, whole | Subject, whole | Event type, whole |
|---|---|---|---|---|
| the stronger model | 81% [75%, 86%] | 84% | 76% | 66% |
| the study's model, second run | 76% | 87% | 77% | 66% |

- The bar (85%) lies inside the interval: a narrow miss, but the bar was fixed first.
- Sign errors are rare (1 of 400). The study's model mostly missed news: it called 59 pairs neutral that the stronger
  model called positive (45) or negative (14).
- The model disagrees with its own second run about as often as with the stronger model: noise, not a different view.
- Wrong links: 0% of counted pairs, 58% of the others. Today's matching rule drops 110,445 of the 208,316 links.
- The owner's blind reading is still open.
