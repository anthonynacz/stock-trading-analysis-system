import type { RadarCatalyst, RadarDirection, RadarIvRiskLevel, RadarOptionMetrics } from '../../types';
import { fmtStrike } from '../../utils/format';
import { etParts, fmtEt, fmtEtDay, fmtEtSec, toMs } from './clock';
import { LIQ_CLASS, fmtCompact, fmtShortDate, fmtUsdCompact, liqHint, liqText } from './optionFilters';
import { kindFor, sideOf } from './optionSide';
import { IvScoreBadge, IvScorePanel } from '../ui/IvScore';
import { ivChangeNote } from './ivPrice';

const n1 = (v: number | null | undefined, suffix = '') =>
  v === null || v === undefined || Number.isNaN(v) ? '—' : `${v.toFixed(1)}${suffix}`;

// The IV badge is the IV cost score (components/ui/IvScore.tsx): coloured by what the option costs to buy now,
// never by the day's IV change (shown apart, read for the direction).
// Holders' warning on the exits list (positions may still be open).
const CRUSH_CLASS = 'bg-red-500/20 text-red-200 border-red-400/60';
const HOLDER_RISK: Partial<Record<RadarIvRiskLevel, string>> = { crushing: 'IV crushing' };

const EARN_TIME: Record<string, string> = { bmo: 'before the open', amc: 'after the close' };

/**
 * The IV cost score badge (what the option costs to buy now, lower is cheaper for calls and puts alike), then
 * today's change as plain text read for the move's direction. `holder` (exits list) adds the crush warning for
 * contracts bought earlier.
 */
export function IvBadge({
  o,
  direction,
  holder = false,
}: {
  o: RadarOptionMetrics | undefined;
  direction?: RadarDirection;
  holder?: boolean;
}) {
  if (!o || !o.iv_pct) return null;
  const chg = o.iv_change_pct;
  const note = ivChangeNote(o, direction);
  const vega = o.vega_per_pt_usd ? `Each IV point is worth about $${o.vega_per_pt_usd.toFixed(0)} per contract.` : '';
  const holderRisk = holder ? HOLDER_RISK[o.iv_risk?.level ?? 'normal'] : undefined;
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
      <IvScoreBadge score={o.iv_score} expandable={false} extraTitle={vega} />
      {note && chg !== null && chg !== undefined && (
        <span className="tabular-nums text-text-secondary cursor-help" title={note}>
          {chg < 0 ? '↓' : '↑'}
          {Math.abs(chg).toFixed(0)}% today
        </span>
      )}
      {holderRisk && (
        <span
          className={`px-1.5 py-px rounded border font-semibold cursor-help ${CRUSH_CLASS}`}
          title={`For contracts already held: ${(o.iv_risk?.reasons ?? []).join(' ')}`}
        >
          <span aria-hidden="true">▼ </span>
          {holderRisk}
        </span>
      )}
    </span>
  );
}

/** Why Yahoo served a row while MarketData is on (radar/marketdata.py fallback reasons), in plain words. */
const FALLBACK_TEXT: Record<string, string> = {
  budget: "MarketData's daily credits are used up until 09:30 ET",
  budget_movers: 'MarketData credits are kept for the radar names today',
  'cache_miss+budget_live': 'no recent MarketData quote, and live reads are paused to save credits',
  cache_miss: 'MarketData had no quote from the last 5 minutes',
  stale: "MarketData's chain was too old",
  ip_blocked: 'MarketData blocked the account for 5 minutes (token used from another address)',
  unauthorized: 'MarketData refused the token',
  plan: "the MarketData plan does not include this request",
  rate_limited: 'MarketData rate limit',
  breaker_open: 'MarketData kept failing, retried every few names',
  no_data: 'MarketData has no chain for this stock',
  network: 'MarketData did not answer',
  busy: 'too many MarketData requests at once',
  symbol: 'MarketData cannot name this contract (adjusted or non-standard)',
  no_quote: 'MarketData has no usable quote for this contract',
  error: 'MarketData answered something unreadable',
};

export function fallbackText(reason: string | null | undefined): string {
  if (!reason) return 'MarketData did not answer';
  return FALLBACK_TEXT[reason] ?? (reason.startsWith('http_') ? `MarketData error ${reason.slice(5)}` : 'MarketData did not answer');
}

/**
 * Small "delayed" marker: a row Yahoo served (~15 minutes behind) while MarketData's real-time feed is on, or a
 * MarketData chain older than 5 minutes. Nothing when MarketData is off: then every row is Yahoo, as the
 * Scanner health panel says.
 */
export function QuoteDelay({
  o,
}: {
  o: Pick<RadarOptionMetrics, 'source' | 'delayed' | 'quote_age_s' | 'fallback' | 'fallback_reason'> | null | undefined;
}) {
  if (!o) return null;
  const yahoo = o.source === 'yahoo' && o.fallback;
  const oldMd = o.source === 'marketdata' && o.delayed;
  if (!yahoo && !oldMd) return null;
  const mins = o.quote_age_s !== null && o.quote_age_s !== undefined ? Math.round(o.quote_age_s / 60) : null;
  const label = yahoo ? 'delayed ~15 min' : mins !== null && mins < 120 ? `quotes ${mins} min old` : 'last session quotes';
  const title = yahoo
    ? `Option quotes from Yahoo, about 15 minutes behind: ${fallbackText(o.fallback_reason)}.`
    : 'MarketData quotes, but not current: spreads and IV may have moved since.';
  return (
    <span className="px-1.5 py-px rounded border border-slate-400/40 bg-slate-500/10 text-slate-300 font-semibold cursor-help whitespace-nowrap" title={title}>
      {label}
    </span>
  );
}

/** The tooltip of a cached MarketData read: what is known (the read time) and what is not (the quote time). */
export const CACHED_NOTE =
  "MarketData's cached quotes are stated by MarketData to be a few seconds to several minutes old; the exact quote time is not known, so none is shown.";

/**
 * When the row's option quotes were read or current, as a clock time (it stays true while the page sits open
 * between polls, where "40 s ago" would drift).
 * - MarketData, live read: "as of HH:MM:SS" = the chain's newest `updated` (`quote_stamp.updated_max`).
 * - MarketData, cached read (and rows from before the mode was stored): "MarketData, read HH:MM:SS" = when the
 *   answer arrived (`quote_stamp.received_at`, else `as_of`). A cached answer's `updated` may be the time it was
 *   served rather than the quote's time (backend radar.marketdata_probe settles it), so no quote time is claimed.
 * - Yahoo: "read HH:MM"; its quotes are about 15 minutes older and it gives no per-quote time.
 */
export function QuoteAge({
  o,
}: {
  o: Pick<RadarOptionMetrics, 'as_of' | 'source' | 'quote_age_s' | 'quote_mode' | 'quote_stamp'> | null | undefined;
}) {
  const asOf = toMs(o?.as_of);
  if (!o || asOf === null) return null;
  const cls = 'tabular-nums text-text-secondary/80 whitespace-nowrap cursor-help';
  if (o.source === 'marketdata') {
    const st = o.quote_stamp;
    const read = st?.received_at ? st.received_at * 1000 : asOf;
    const sameDay = etParts(read).date === etParts(Date.now()).date;
    const fmt = (t: number) => (sameDay ? fmtEtSec(t) : fmtEtDay(t));
    const cadence = 'Refreshed after each scan and about every 2 minutes between scans.';
    if (o.quote_mode === 'live' && st?.updated_max) {
      const at = st.updated_max * 1000;
      return (
        <span className={cls} title={`MarketData live read: quotes as of ${fmt(at)} (the newest quote time in the chain), received ${fmtEtSec(read)}. ${cadence}`}>
          as of {fmt(at)}
        </span>
      );
    }
    return (
      <span className={cls} title={`Read from MarketData's cache at ${fmt(read)}. ${CACHED_NOTE} ${cadence}`}>
        MarketData, read {fmt(read)}
      </span>
    );
  }
  const sameDay = etParts(asOf).date === etParts(Date.now()).date;
  return (
    <span
      className={cls}
      title={`Read from Yahoo at ${sameDay ? fmtEt(asOf) : fmtEtDay(asOf)}. Yahoo quotes run about 15 minutes behind that and Yahoo gives no per-quote time, so the quotes are from about 15 minutes earlier.`}
    >
      read {sameDay ? fmtEt(asOf) : fmtEtDay(asOf)}
    </span>
  );
}

/** Where the option quotes of `o` come from, for the details header. */
function sourceLine(o: RadarOptionMetrics): string {
  if (o.source === 'marketdata') {
    if (o.delayed) return 'Option quotes from MarketData (not current)';
    return o.quote_mode === 'live' ? 'Option quotes from MarketData (live read)' : "Option quotes from MarketData's cache (seconds to minutes old)";
  }
  return 'Option quotes from Yahoo (delayed ~15 min)';
}

const KIND_ICON: Record<RadarCatalyst['kind'], string> = { '8-K': '📄', press: '📣', analyst: '🎯', news: '📰' };

/** Why it may be moving: the best catalyst, plus earnings and low-float badges. */
export function CatalystLine({ o }: { o: RadarOptionMetrics | undefined }) {
  if (!o || o.context_source !== 'fmp') return null;
  const top = o.catalysts?.[0];
  const t = toMs(top?.at);
  const earnSoon = o.days_to_earnings !== null && o.days_to_earnings !== undefined && o.days_to_earnings <= 7;
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] leading-snug min-w-0">
      {top ? (
        <span className="text-text-secondary min-w-0" title={o.catalysts?.map((c) => `${c.kind}: ${c.title}`).join('\n')}>
          <span aria-hidden="true">{KIND_ICON[top.kind]} </span>
          <span className="text-text-primary">{top.title}</span>
          {t !== null && <span className="tabular-nums"> · {fmtEt(t)}</span>}
          {(o.catalysts?.length ?? 0) > 1 && <span> · +{(o.catalysts?.length ?? 1) - 1} more</span>}
        </span>
      ) : (
        <span className="text-text-secondary/80" title="No news, press release, 8-K or analyst action in the last 24 hours">
          No news found: a technical or sector move
        </span>
      )}
      {earnSoon && (
        <span className="px-1.5 py-px rounded border border-orange-400/50 bg-orange-500/15 text-orange-200 font-semibold">
          Earnings {fmtShortDate(o.earnings_date)}
          {o.earnings_time && EARN_TIME[o.earnings_time] ? ` ${o.earnings_time.toUpperCase()}` : ''}
        </span>
      )}
      {o.float?.low && (
        <span className="px-1.5 py-px rounded border border-fuchsia-400/50 bg-fuchsia-500/15 text-fuchsia-200 font-semibold" title="Free float under 30M shares: moves can be violent both ways">
          Low float {fmtCompact(o.float.shares)}
        </span>
      )}
    </span>
  );
}

/**
 * Compact one-line summary of the side the move is traded with (calls up, puts down): liquidity pill, IV badge,
 * expiry, open interest, spread, time decay, earnings flag.
 */
export function OptionChip({ o, direction }: { o: RadarOptionMetrics | undefined; direction?: RadarDirection }) {
  if (!o) return <span className="text-[11px] text-text-secondary/70">Option data after the next scan</span>;
  const earn = o.earnings_before_expiry;
  const s = sideOf(o, direction);
  const plural = `${kindFor(direction)}s`;
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-text-secondary">
      {s ? (
        <span className={`px-1.5 py-px rounded border font-semibold cursor-help ${LIQ_CLASS[s.liquidity]}`} title={liqHint(s.liquidity, plural)}>
          {liqText(s.liquidity, plural)}
        </span>
      ) : o.has_options ? (
        <span className="text-text-secondary/70">Put data after the next scan</span>
      ) : (
        <span className={`px-1.5 py-px rounded border font-semibold ${LIQ_CLASS.none}`}>No options</span>
      )}
      <IvBadge o={o} direction={direction} />
      <QuoteDelay o={o} />
      <QuoteAge o={o} />
      {o.has_options && o.expiry && (
        <span className="tabular-nums" title="First expiry at least 7 days out">
          {fmtShortDate(o.expiry)} ({o.dte}d)
        </span>
      )}
      {s && (
        <>
          <span className="tabular-nums" title={`Open interest of ${plural} within ±10% of the price`}>
            OI {fmtCompact(s.ntmOi)}
          </span>
          <span
            className="tabular-nums cursor-help"
            title={`At-the-money ${s.kind} bid-ask spread, % of mid${s.spreadUsd !== null ? `: about $${s.spreadUsd} per contract lost on a round trip` : ''}`}
          >
            spread {n1(s.spreadPct, '%')}
          </span>
          {s.thetaDayUsd !== null && (
            <span className="tabular-nums cursor-help" title={`Time decay of one at-the-money ${s.kind} (100 shares), per calendar day`}>
              decay ${Math.abs(s.thetaDayUsd).toFixed(0)}/day
            </span>
          )}
        </>
      )}
      {earn && (
        <span
          className="px-1.5 py-px rounded border border-red-500/40 bg-red-900/30 text-red-300 font-semibold cursor-help"
          title="Earnings on or before this expiry: option prices usually drop sharply right after the report (IV crush)."
        >
          Earnings {fmtShortDate(o.earnings_date)} before expiry
        </span>
      )}
    </span>
  );
}

function Fact({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div title={hint} className={hint ? 'cursor-help' : undefined}>
      <dt className="inline text-text-secondary">{label} </dt>
      <dd className="inline text-text-primary tabular-nums">{children}</dd>
    </div>
  );
}

/** What the option costs to buy now (the IV cost score and its why), today's IV change, holders' risks. */
function IvSection({ o, direction }: { o: RadarOptionMetrics; direction?: RadarDirection }) {
  const note = ivChangeNote(o, direction);
  const first = o.iv_first;
  const firstAt = toMs(first?.at);
  return (
    <div className="space-y-1.5">
      {o.iv_score ? (
        <IvScorePanel score={o.iv_score} />
      ) : (
        <IvScoreBadge score={null} />
      )}
      <div className="rounded border border-border/70 px-2.5 py-2 space-y-1.5 text-[11px] leading-snug">
        {note && <p>{note}</p>}
        {o.iv_risk?.reasons?.length ? (
          <div>
            <span className="font-semibold">If you already hold contracts:</span>
            <ul className="list-disc pl-4 space-y-0.5">
              {o.iv_risk.reasons.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
          </div>
        ) : null}
        <dl className="flex flex-wrap gap-x-5 gap-y-1 text-text-primary">
          <Fact label="Today" hint="Change of the at-the-money call IV since the first reading today (same expiry)">
            {first && firstAt !== null
              ? `${n1(first.pct, '%')} at ${fmtEt(firstAt)} → ${n1(o.iv_pct, '%')} (${o.iv_change_pts !== null && o.iv_change_pts !== undefined ? `${o.iv_change_pts > 0 ? '+' : ''}${o.iv_change_pts.toFixed(1)} pts` : '—'})`
              : '—'}
          </Fact>
          {o.vega_per_pt_usd ? (
            <Fact label="1 IV point" hint="Black-Scholes vega of one at-the-money contract (100 shares)">
              ≈ ${o.vega_per_pt_usd.toFixed(0)} per contract
            </Fact>
          ) : null}
        </dl>
      </div>
    </div>
  );
}

/** The full option picture of one name, for the expanded member details. Informational only. */
export function OptionDetails({ o, direction }: { o: RadarOptionMetrics | undefined; direction?: RadarDirection }) {
  if (!o) return null;
  const a = sideOf(o, direction);
  const kind = kindFor(direction);
  const Kind = kind === 'put' ? 'Put' : 'Call';
  return (
    <div className="rounded border border-border/70 bg-card/40 px-3 py-2.5 space-y-2">
      <div className="flex items-baseline justify-between gap-2 flex-wrap">
        <span className="text-[10px] font-bold uppercase tracking-wider text-text-secondary">{Kind}s, IV & catalysts</span>
        <span className="text-[11px] text-text-secondary">
          {sourceLine(o)} · {o.as_of.slice(11, 16)} UTC
        </span>
      </div>
      {o.has_options && o.iv_pct ? <IvSection o={o} direction={direction} /> : null}
      {o.catalysts && o.catalysts.length > 0 && (
        <ul className="space-y-0.5 text-[11px] leading-snug">
          {o.catalysts.map((c) => {
            const t = toMs(c.at);
            return (
              <li key={`${c.kind}|${c.at}|${c.title}`} className="text-text-secondary">
                <span aria-hidden="true">{KIND_ICON[c.kind]} </span>
                {c.url ? (
                  <a href={c.url} target="_blank" rel="noreferrer" className="text-text-primary hover:text-accent-300">
                    {c.title}
                  </a>
                ) : (
                  <span className="text-text-primary">{c.title}</span>
                )}
                <span className="tabular-nums">
                  {' '}
                  · {c.source} · {t !== null ? fmtEt(t) : ''}
                </span>
              </li>
            );
          })}
        </ul>
      )}
      <dl className="flex flex-wrap gap-x-5 gap-y-1 text-xs">
        <Fact label="Stock $ volume" hint="Typical dollar volume traded per day (20-day median)">
          {fmtUsdCompact(o.adv_usd)}/day
        </Fact>
        {o.float && (
          <Fact label="Free float" hint="Shares available to trade">
            {fmtCompact(o.float.shares)}
            {o.float.free_pct !== null ? ` (${o.float.free_pct}%)` : ''}
          </Fact>
        )}
        {o.has_options && o.expiry ? (
          <>
            <Fact label="Expiry" hint="First expiry at least 7 days out">
              {fmtShortDate(o.expiry)} ({o.dte} days){o.weeklies ? ' · weeklies' : ' · monthlies only'}
            </Fact>
            {a ? (
              <>
                <Fact label={`At-the-money ${kind}`} hint="Strike nearest the price: bid / ask, volume today, open interest">
                  {a.strike !== null ? fmtStrike(a.strike) : '—'} · {a.bid ?? '—'} / {a.ask ?? '—'} · vol {fmtCompact(a.volume)} · OI {fmtCompact(a.oi)}
                </Fact>
                <Fact label={`Near-the-money ${kind}s`} hint={`${Kind}s with strikes within ±10% of the price`}>
                  OI {fmtCompact(a.ntmOi)} · {fmtCompact(a.ntmVolume)} traded today
                </Fact>
                <Fact label="Spread" hint={`At-the-money ${kind} bid-ask spread in % of mid: what a round trip costs`}>
                  {n1(a.spreadPct, '%')}
                  {a.spreadUsd !== null ? ` · ≈ $${a.spreadUsd} per contract` : ''}
                  {a.spreadMovePct !== null ? ` · stock must move ${a.spreadMovePct.toFixed(1)}% to cover it` : ''}
                </Fact>
                <Fact label="Time decay" hint={`Black-Scholes theta of one at-the-money ${kind} (100 shares), per calendar day, and as % of its price`}>
                  {a.thetaDayUsd !== null ? `≈ $${Math.abs(a.thetaDayUsd).toFixed(0)}/day` : '—'}
                  {a.thetaPct !== null ? ` (${a.thetaPct.toFixed(1)}% of the price)` : ''}
                </Fact>
                <Fact
                  label="Break-even"
                  hint={`Stock move needed by expiry for the at-the-money ${kind} bought at the ask to break even, against the 1σ move its IV implies`}
                >
                  {a.breakevenPct !== null && a.breakevenPct !== undefined ? `${a.breakevenPct > 0 ? '+' : ''}${a.breakevenPct.toFixed(1)}%` : '—'}
                  {o.expected_move_pct !== null ? ` · implied ±${o.expected_move_pct.toFixed(1)}%` : ''}
                </Fact>
              </>
            ) : (
              <Fact label={`${Kind}s`}>data after the next scan</Fact>
            )}
            <Fact label="Put/call volume" hint="Put volume over call volume today for this expiry">
              {o.put_call_volume !== null ? o.put_call_volume.toFixed(2) : '—'}
            </Fact>
          </>
        ) : (
          <Fact label="Options">none listed</Fact>
        )}
        <Fact label="Next earnings">
          {o.earnings_date
            ? `${fmtShortDate(o.earnings_date)}${o.earnings_time && EARN_TIME[o.earnings_time] ? ` ${EARN_TIME[o.earnings_time]}` : ''} (${o.days_to_earnings} days${
                o.earnings_estimate ? ', estimated' : ''
              })${o.earnings_before_expiry ? ' · before expiry' : ''}`
            : '—'}
        </Fact>
        {o.last_earnings_date && (
          <Fact label="Last earnings">
            {fmtShortDate(o.last_earnings_date)}
            {o.last_earnings_time && EARN_TIME[o.last_earnings_time] ? ` ${EARN_TIME[o.last_earnings_time]}` : ''}
          </Fact>
        )}
      </dl>
    </div>
  );
}
