import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { OnDemandFeed, RadarOptionFeed, RadarQuoteAgeSummary, RadarSnapshot, RadarSourceStudy } from '../../types';
import { fmtInt, fmtNum } from '../../utils/format';
import { etParts, fmtDayLabel, fmtEt, fmtEtDay, toMs } from './clock';
import { publishedLate } from './model';
import { fallbackText } from './OptionInfo';

const SUMMARY = 'cursor-pointer text-sm font-semibold text-text-secondary hover:text-text-primary transition-colors';

function Collapsible({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="bg-card border border-border rounded-lg px-3 py-2.5 sm:px-4">
      <details>
        <summary className={SUMMARY}>{title}</summary>
        <div className="mt-2 text-sm text-text-secondary leading-relaxed space-y-2">{children}</div>
      </details>
    </section>
  );
}

const B = ({ children }: { children: ReactNode }) => <b className="text-text-primary font-semibold">{children}</b>;

/** Plain-language explanation of entries, exits and the columns (from the GitHub radar page). */
export function RadarHowItWorks() {
  return (
    <Collapsible title="How the radar works">
      <p>
        Every 5 minutes from 09:35 to 16:00 ET on market days, the scanner checks the S&amp;P 500, the Nasdaq-100 and
        the day's large movers. A stock <B>enters</B> when, over the last 15 to 30 minutes, it moves much faster than
        the market and than its own normal pace, on heavy volume for that time of day, on the right side of VWAP, and
        the next 5-minute bar confirms the move. Stocks waiting for that confirming bar are listed under{' '}
        <B>Warming up</B>. New entries are possible from about 09:55 to 15:05 ET, so the list is often empty in the
        first minutes of the day.
      </p>
      <p>
        A stock <B>drops off</B> when the move is over: momentum fades, volume dries up, it stalls, reverses sharply,
        gives back most of the move or falls back through VWAP. Everything drops off at the close. Missing data never
        removes a stock right away: a stock that stops trading is marked <B>Halted</B> and kept.
      </p>
      <p>
        Moves are measured against the market (SPY), so a broad rally does not list every stock. When the whole market
        moves sharply, a market-wide banner appears and the radar gets stricter with stocks moving the same way as the
        market. At most 3 stocks per sector and direction are listed; the rest are summed up in a sector banner.
      </p>
      <ul className="list-disc pl-5 space-y-1">
        <li>
          <B>Since entry</B>: price change since the stock entered. The line shows the half hour before entry (grey)
          and the move since (colour); the dashed line and the ring mark the entry price.
        </li>
        <li>
          <B>5 / 15 / 30 min, Today</B>: price change over the last 5, 15 and 30 minutes, and since yesterday's close.
        </li>
        <li>
          <B>RVol</B>: recent volume compared with what is normal for this stock at this time of day (3× means three
          times normal).
        </li>
        <li>
          <B>vs VWAP</B>: distance from today's volume-weighted average price.
        </li>
        <li>
          <B>Intensity</B> (0 to 100): how strong the move's ingredients are right now (pace against the market,
          volume, steadiness). It is used for sorting only. It is not a probability or a forecast, and in testing a
          higher intensity did not mean the move was more likely to continue.
        </li>
        <li>
          <B>Cooling</B>: the last bar fell short; the stock drops off if the next one does too. <B>Late</B>: added
          during a catch-up scan, so it appeared here more than 10 minutes after the move was confirmed. <B>Back</B>:
          on the radar again after dropping off earlier today.
        </li>
      </ul>
      <p>
        More detail in{' '}
        <Link to="/knowledge?tab=radar" className="text-accent-300 hover:text-accent-200">
          Knowledge › Radar
        </Link>
        . To get a Discord message when a stock enters, turn on <B>Momentum Radar entry</B> in{' '}
        <Link to="/settings" className="text-accent-300 hover:text-accent-200">
          Settings › Alerts
        </Link>
        .
      </p>
    </Collapsible>
  );
}

const plural = (n: number, one: string) => `${fmtInt(n)} ${one}${n === 1 ? '' : 's'}`;

/** Which source served the option refresh, and MarketData's credits today (null feed: Yahoo only). */
function optionFeedRows(f: RadarOptionFeed | null | undefined): [string, string][] {
  if (!f || !f.enabled) return [['Option quotes', 'Yahoo, about 15 minutes delayed']];
  const last = f.last;
  const at = toMs(last?.at);
  const md = last?.by_source?.marketdata ?? 0;
  const yh = last?.by_source?.yahoo ?? 0;
  const why = Object.entries(last?.fallbacks ?? {})
    .sort((a, b) => b[1] - a[1])
    .map(([r, n]) => `${fallbackText(r)} (${fmtInt(n)})`);
  const stop = f.disabled
    ? `off until 09:30 ET: ${fallbackText(f.disabled)}`
    : f.exhausted
      ? 'off until 09:30 ET: credits used up'
      : f.blocked_until
        ? `paused until ${fmtEt(toMs(f.blocked_until) ?? 0)}: ${fallbackText('ip_blocked')}`
        : null;
  const quotes = [
    `MarketData ${fmtInt(md)} · Yahoo ${fmtInt(yh)}${at !== null ? ` (full refresh at ${fmtEt(at)})` : ''}`,
    f.mode === 'cached' && last ? `${plural(last.cache_hits, 'cached read')}, ${plural(last.live, 'live read')}` : null,
    stop,
    why.length ? `Yahoo because: ${why.join('; ')}` : null,
  ];
  const credits = [
    `${fmtInt(f.day?.credits_used ?? 0)} used today, ${fmtInt(f.left)} left of the radar's ${fmtInt(f.daily_cap)}`,
    f.remaining !== null && f.limit ? `account ${fmtInt(f.remaining)} of ${fmtInt(f.limit)}` : null,
    last ? `last full refresh ${fmtInt(last.credits_used)}` : null,
  ];
  return [
    ['Option quotes', quotes.filter(Boolean).join(' · ')],
    ...quoteAgeRows(f),
    ...fastRows(f, stop !== null),
    ['MarketData credits', credits.filter(Boolean).join(' · ')],
    ...studyRows(f.source_study),
  ];
}

/** A bucket bound in seconds: "30 s", "2 min". */
function fmtAgeBound(s: number): string {
  return s < 60 ? `${s} s` : `${fmtNum(s / 60, s % 60 ? 1 : 0)} min`;
}

/** "median ≤ 30 s, 90% ≤ 1 min, max 2 min (85 rows)" from the bucket summary (bounds, not exact values). */
function ageSummary(s: RadarQuoteAgeSummary, last: number): string | null {
  if (!s.n) return null;
  const q = (v: number | null) => (v === null ? `> ${fmtAgeBound(last)}` : `≤ ${fmtAgeBound(v)}`);
  const max = s.max_s !== null ? `, max ${s.max_s < 60 ? `${s.max_s} s` : `${fmtNum(s.max_s / 60, 1)} min`}` : '';
  return `median ${q(s.median_le_s)}, 90% ${q(s.p90_le_s)}${max} (${plural(s.n, 'row')})`;
}

/** One kind's part of the quote-age line: the bucket summary, or a plain note when the ages say nothing. */
function agePart(label: string, s: RadarQuoteAgeSummary, last: number): string | null {
  const sum = ageSummary(s, last);
  if (!sum) return null;
  if (s.within_2s) {
    return `${label} every reading within 2 s of its receipt (${plural(s.n, 'row')}): MarketData's stamp follows the read, not the quote, so this is not a freshness measure`;
  }
  return `${label} ${sum}`;
}

/** Today's age of the MarketData quotes, full refresh after each scan and fast refreshes apart (receipt time minus
 * MarketData's `updated` stamp; backend radar/quote_ages.py), stamps ahead of our clock, one or many stamps per
 * chain, and the share of rows each source served. */
function quoteAgeRows(f: RadarOptionFeed): [string, string][] {
  const qa = f.quote_ages;
  if (!qa) return [];
  const today = etParts(Date.now()).date;
  const when = qa.day === today ? 'today' : `on ${fmtDayLabel(qa.day)}`;
  const last = qa.edges[qa.edges.length - 1] ?? 1800;
  const md = qa.rows.marketdata ?? 0;
  const yh = qa.rows.yahoo ?? 0;
  const total = md + yh;
  const rowsPart = total
    ? `rows by source: MarketData ${Math.round((100 * md) / total)}%, Yahoo ${Math.round((100 * yh) / total)}% (Yahoo about 15 min behind)`
    : null;
  if (qa.basis !== 'receipt') {
    // Before 2026-12-05 the age was the refresh's start minus `updated`, clamped at 0: always 0, not a measurement.
    const parts = ['not measured yet (the old figure compared the stamp with the refresh start: always 0)', rowsPart];
    return [[`MarketData quote age ${when}`, parts.filter(Boolean).join(' · ')]];
  }
  const s = [qa.full.summary, qa.fast.summary];
  const ahead = s.reduce((n, x) => n + (x.ahead ?? 0), 0);
  const one = s.reduce((n, x) => n + (x.one_stamp ?? 0), 0);
  const many = s.reduce((n, x) => n + (x.many_stamps ?? 0), 0);
  const parts = [
    'measured as receipt time minus MarketData\u2019s “updated” stamp',
    agePart('after each scan', qa.full.summary, last),
    agePart('between scans', qa.fast.summary, last),
    ahead ? `${plural(ahead, 'stamp')} ahead of our clock (counted, age shown as 0)` : null,
    one + many ? `one stamp per chain in ${fmtInt(one)} of ${fmtInt(one + many)} reads` : null,
    rowsPart,
  ].filter(Boolean);
  if (parts.length === 1) return [];
  return [[`MarketData quote age ${when}`, parts.join(' · ')]];
}

/** The MarketData-vs-Yahoo study: that it is collecting, how much, until when (findings: the radar-compare report). */
function studyRows(st: RadarSourceStudy | null | undefined): [string, string][] {
  if (!st || st.state === 'off') return [];
  const ends = st.ends ? fmtDayLabel(st.ends) : null;
  const collected = `${plural(st.pairs, 'MarketData / Yahoo pair')} over ${plural(st.sessions, 'session')}`;
  if (st.state === 'ended') return [['Source study', `ended${ends ? ` ${ends}` : ''}: ${collected} · findings in the radar-compare report`]];
  const today = st.day && st.day.date === etParts(Date.now()).date ? st.day : null;
  return [
    [
      'Source study',
      [
        `collecting: ${collected}${ends ? `, ends ${ends}` : ''}`,
        today ? `today ${fmtInt(today.recorded)} recorded, ${fmtInt(today.failed + today.no_quotes)} Yahoo reads without a quote` : null,
        'findings in the radar-compare report',
      ]
        .filter(Boolean)
        .join(' · '),
    ],
  ];
}

/** Why a fast refresh kept a row as it was (radar.options.refresh_fast), in plain words. */
const KEPT_TEXT: Record<string, string> = {
  cache_miss: 'no newer cached quote',
  not_newer: 'older copy than the row',
  unchanged: 'same quotes as before',
  yahoo_row: 'on Yahoo this scan',
  no_row_today: 'not read yet today',
  empty: 'no quotes',
  stale: 'quote too old',
};

/** The fast refresh between scans: when it last ran, rows updated vs kept, its credits today. */
function fastRows(f: RadarOptionFeed, feedOff: boolean): [string, string][] {
  const fast = f.fast;
  if (!fast) return [];
  if (!fast.enabled) return [['Fast option refresh', 'off (quotes refresh once per scan)']];
  const every = fast.interval_s ? `every ${fmtNum(fast.interval_s / 60, fast.interval_s % 60 ? 1 : 0)} min` : 'between scans';
  const last = fast.last;
  const at = toMs(last?.at);
  const kept = Object.entries(last?.kept_reasons ?? {})
    .sort((a, b) => b[1] - a[1])
    .map(([r, n]) => `${KEPT_TEXT[r] ?? fallbackText(r)} ${fmtInt(n)}`);
  const parts = [
    `${every} between scans for the radar's names, MarketData cached quotes only`,
    last && at !== null
      ? `last ${fmtEt(at)}: ${fmtInt(last.updated)} updated, ${fmtInt(last.kept)} kept${kept.length ? ` (${kept.join(', ')})` : ''}`
      : 'not run yet today',
    fast.day ? `${plural(fast.day.credits_used, 'credit')} today in ${plural(fast.day.runs, 'run')}` : null,
    feedOff ? 'paused while MarketData is off' : f.left <= fast.floor ? `paused: credits left at or under ${fmtInt(fast.floor)}` : null,
  ];
  return [['Fast option refresh', parts.filter(Boolean).join(' · ')]];
}

const CONSUMER_LABEL: Record<string, string> = {
  options_lab: 'Options Lab',
  strikes: 'Strikes',
  watchlist_strikes: 'Watchlist scan',
  research: 'Research',
  positions: 'Positions',
  pnl_snapshot: 'P&L snapshot',
  exit_watch: 'Exit alerts',
  engine_contracts: 'Suggested contracts',
};

/** The backend's own MarketData use (Options Lab, strikes, Research, positions; backend utils/marketdata_options.py). */
function onDemandRows(f: OnDemandFeed | null | undefined): [string, string][] {
  if (!f || !f.enabled) return [];
  const by = Object.entries(f.day?.by_consumer ?? {})
    .filter(([, n]) => n > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([c, n]) => `${CONSUMER_LABEL[c] ?? c} ${fmtInt(n)}`);
  const stop = f.disabled
    ? `off until 09:30 ET: ${fallbackText(f.disabled)}`
    : f.exhausted
      ? 'off until 09:30 ET: credits used up'
      : f.blocked_until
        ? `paused until ${fmtEt(toMs(f.blocked_until) ?? 0)}: ${fallbackText('ip_blocked')}`
        : null;
  const err = f.last_error;
  const errAt = toMs(err?.at);
  const served = Object.values(f.day?.served ?? {}).reduce(
    (acc, s) => ({ md: acc.md + (s.marketdata ?? 0), yh: acc.yh + (s.yahoo ?? 0) }),
    { md: 0, yh: 0 },
  );
  return [
    [
      'On-demand MarketData',
      [
        `${fmtInt(f.day?.credits_used ?? 0)} used today, ${fmtInt(f.left)} left of the backend's ${fmtInt(f.daily_allowance)}`,
        by.length ? by.join(', ') : null,
        `answered by MarketData ${fmtInt(served.md)} · Yahoo ${fmtInt(served.yh)}`,
        stop,
        err && errAt !== null ? `last fallback ${fmtEt(errAt)} (${CONSUMER_LABEL[err.consumer] ?? err.consumer} ${err.ticker}): ${fallbackText(err.reason)}` : null,
      ]
        .filter(Boolean)
        .join(' · '),
    ],
  ];
}

/** The fast price overlay between scans (backend radar/live.py): when it last refreshed, how many names. */
function fastPriceRows(st: RadarSnapshot): [string, string][] {
  const fq = st.fast_quotes;
  const at = toMs(fq?.at);
  if (!fq || at === null) return [];
  return [
    [
      'Fast prices',
      `FMP quotes about every 2 min between scans, display only · last ${fmtEt(at)} · ${plural(Object.keys(fq.rows).length, 'name')}`,
    ],
  ];
}

/** What the last scan reported about itself (all from the snapshot). */
export function RadarScannerHealth({ st }: { st: RadarSnapshot }) {
  const h = st.health ?? ({} as Partial<RadarSnapshot['health']>);
  const src = st.source ?? ({} as Partial<RadarSnapshot['source']>);
  const k = st.counts ?? ({} as Partial<RadarSnapshot['counts']>);
  const tick = toMs(st.tick_id);
  const lastOk = toMs(src.last_ok_at);
  const loopStart = toMs(h.loop_started_at);
  const rows: [string, string][] = [
    ['Last scan', `${tick !== null ? fmtEtDay(tick) : '—'} · ${st.status}${st.message ? ` (${st.message})` : ''}`],
    ['Scan took', h.last_tick_ms !== null && h.last_tick_ms !== undefined ? `${fmtNum(h.last_tick_ms / 1000, 1)} s` : '—'],
    [
      'Stocks checked',
      k.universe !== null && k.universe !== undefined
        ? `${fmtInt(k.universe)}${k.stage_b !== null && k.stage_b !== undefined ? ` (${fmtInt(k.stage_b)} looked at closely)` : ''}`
        : '—',
    ],
    [
      'Data source',
      [
        src.primary === 'fmp'
          ? `FMP for quotes and movers, ${src.name ? src.name.charAt(0).toUpperCase() + src.name.slice(1) : 'Yahoo'} for 5-minute bars`
          : src.name
            ? src.name.charAt(0).toUpperCase() + src.name.slice(1)
            : '—',
        src.status,
        src.consecutive_failures ? `${src.consecutive_failures} failed calls in a row` : null,
        lastOk !== null ? `last good answer ${fmtEt(lastOk)}` : null,
      ]
        .filter(Boolean)
        .join(' · '),
    ],
    [
      'Scans today',
      h.ticks_today !== null && h.ticks_today !== undefined
        ? `${fmtInt(h.ticks_today)}${h.ticks_skipped ? ` (${fmtInt(h.ticks_skipped)} missed)` : ''}`
        : '—',
    ],
    ['Scanner run', loopStart !== null ? `started ${fmtEt(loopStart)}${h.loop_run_id ? ` · ${h.loop_run_id}` : ''}` : '—'],
    ['Signal settings', st.params_version || '—'],
    ...fastPriceRows(st),
    ...optionFeedRows(st.option_feed),
    ...onDemandRows(st.ondemand_feed),
  ];
  // Always 0 in Vela (no git publishing); only worth a line when it is not.
  if (h.published_late) rows.push(['Published late', publishedLate(h.published_late)]);

  return (
    <Collapsible title="Scanner health">
      <dl className="text-xs leading-relaxed">
        {rows.map(([label, value]) => (
          <div key={label}>
            <dt className="inline font-semibold text-text-primary">{label}: </dt>
            <dd className="inline">{value}</dd>
          </div>
        ))}
      </dl>
    </Collapsible>
  );
}

export function RadarDisclaimer() {
  return (
    <p className="text-[11px] text-text-secondary leading-relaxed pb-4">
      Educational analysis of what is moving now, not a forecast and not financial advice. Prices come from free data
      sources and can be delayed or missing; confirm live quotes elsewhere. Times are US Eastern (ET).
    </p>
  );
}
