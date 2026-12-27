import { useMemo } from 'react';
import type { PublishedReport, UpcomingReport } from '../../types';
import { fmtPrice, fmtSigned } from '../../utils/format';
import { TickerButton } from './TickerButton';
import { REPORT_TIME, inDays, resultClass, weekDay } from './model';

type OnTicker = (ticker: string) => void;

// Shown big: reports within a day, names you hold, and results that surprised or moved the stock. Display choices.
const SOON_DAYS = 1;
const BIG_SURPRISE = 0.1;
const BIG_MOVE_PCT = 5;
const ROW = 'py-2.5 border-b border-border/60 last:border-0';

const SLOT_ORDER = { BMO: 0, none: 1, AMC: 2 } as const;

/** Reports coming up, one block per day, before the open first. */
export function UpcomingReports({ rows, onTicker }: { rows: UpcomingReport[]; onTicker: OnTicker }) {
  const days = useMemo(() => {
    const out = new Map<string, Map<keyof typeof SLOT_ORDER, UpcomingReport[]>>();
    for (const r of rows) {
      const day = out.get(r.date) ?? new Map();
      const slot = r.time ?? 'none';
      day.set(slot, [...(day.get(slot) ?? []), r]);
      out.set(r.date, day);
    }
    return [...out].map(([date, slots]) => ({
      date,
      days: rows.find((r) => r.date === date)!.days,
      slots: [...slots].sort(([a], [b]) => SLOT_ORDER[a] - SLOT_ORDER[b]),
    }));
  }, [rows]);

  if (days.length === 0) return <p className="text-xs text-text-secondary py-2">None in the next 30 days.</p>;
  return (
    <ul className="lg:max-h-[30rem] lg:overflow-y-auto">
      {days.map((d) => (
        <li
          key={d.date}
          className={
            d.days <= SOON_DAYS
              ? 'my-2 px-3 py-3 rounded-lg border-2 border-violet-400/70 bg-gradient-to-br from-violet-500/35 to-card'
              : ROW
          }
        >
          <div className="flex items-center justify-between text-sm">
            <span className={d.days <= SOON_DAYS ? 'text-lg font-extrabold text-text-primary' : 'font-semibold text-text-primary'}>
              {weekDay(d.date)}
            </span>
            {d.days <= SOON_DAYS ? (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded bg-violet-600 text-white text-xs font-extrabold uppercase tracking-wide">
                {d.days <= 0 && <span className="w-1.5 h-1.5 rounded-full bg-white motion-safe:animate-pulse" aria-hidden="true" />}
                {inDays(d.days)}
              </span>
            ) : (
              <span className="text-xs text-text-secondary">{inDays(d.days)}</span>
            )}
          </div>
          {d.slots.map(([slot, list]) => (
            <div key={slot} className="mt-1.5">
              <p className="text-[11px] text-text-secondary mb-1">
                {slot === 'none' ? 'Time not known' : REPORT_TIME[slot].replace(/^./, (c) => c.toUpperCase())}
              </p>
              <div className="flex flex-wrap gap-x-3 gap-y-1.5">
                {list.map((r) => (
                  <span key={r.ticker} className="inline-flex items-baseline gap-1.5">
                    <TickerButton ticker={r.ticker} held={r.held} onTicker={onTicker} big={r.held || d.days <= SOON_DAYS} />
                    {r.eps_expected != null && (
                      <span className="text-[11px] font-mono text-text-secondary" title="Expected earnings per share">
                        {fmtPrice(r.eps_expected)}
                      </span>
                    )}
                  </span>
                ))}
              </div>
            </div>
          ))}
        </li>
      ))}
    </ul>
  );
}

function outcome(r: PublishedReport): string {
  if (r.eps_actual == null) return 'Result not in yet';
  const got = `Earned ${fmtPrice(r.eps_actual)} a share`;
  if (r.eps_expected == null) return got;
  const diff = Math.round((r.eps_actual - r.eps_expected) * 100);
  const vs = diff === 0 ? 'as expected' : diff > 0 ? 'more than expected' : 'less than expected';
  return `${got}, ${vs}${diff === 0 ? '' : ` (${fmtPrice(r.eps_expected)})`}`;
}

function isBig(r: PublishedReport): boolean {
  if (r.eps_actual == null) return false;
  const surprise = r.eps_expected ? Math.abs(r.eps_actual / r.eps_expected - 1) : 0;
  return r.held || surprise >= BIG_SURPRISE || Math.abs(r.move_pct ?? 0) >= BIG_MOVE_PCT;
}

const BEAT = {
  up: { text: 'Beat', badge: 'bg-emerald-500 text-black', card: 'border-emerald-400/70 from-emerald-500/30' },
  down: { text: 'Missed', badge: 'bg-red-600 text-white', card: 'border-red-400/70 from-red-500/30' },
  flat: { text: 'In line', badge: 'bg-slate-700 text-white', card: 'border-slate-400/60 from-slate-500/25' },
} as const;

/** The result against the expectation, to the cent; null when either is unknown. */
function verdict(r: PublishedReport) {
  if (r.eps_actual == null || r.eps_expected == null) return null;
  const cents = Math.round((r.eps_actual - r.eps_expected) * 100);
  return cents > 0 ? BEAT.up : cents < 0 ? BEAT.down : BEAT.flat;
}

/** Reports just out: the result against the expectation, and the stock's first session after it. */
export function PublishedReports({ rows, onTicker }: { rows: PublishedReport[]; onTicker: OnTicker }) {
  if (rows.length === 0) return <p className="text-xs text-text-secondary py-2">None in the last 14 days.</p>;
  return (
    <ul className="lg:max-h-[30rem] lg:overflow-y-auto">
      {rows.map((r) => {
        const big = isBig(r);
        const beat = verdict(r);
        const move = r.move_pct != null && (
          <span className={`ml-auto shrink-0 tabular-nums whitespace-nowrap ${big ? 'text-xl font-extrabold' : 'text-xs font-mono'} ${resultClass(r.move_pct)}`} title="The stock's first session after the report">
            <span className={big ? 'text-xs font-semibold' : undefined}>stock </span>{fmtSigned(r.move_pct, 1, '%')}
          </span>
        );
        return (
        <li
          key={`${r.ticker}-${r.date}`}
          className={big ? `my-2 px-3 py-3 rounded-lg border-2 bg-gradient-to-br to-card ${(beat ?? BEAT.flat).card}` : ROW}
        >
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            {beat && (
              <span className={`rounded font-extrabold uppercase tracking-wide ${big ? 'px-2.5 py-1 text-xs' : 'px-1.5 py-px text-[10px]'} ${beat.badge}`}>
                {beat.text}
              </span>
            )}
            <TickerButton ticker={r.ticker} held={r.held} onTicker={onTicker} big={big} />
            <span className="text-[11px] text-text-secondary">
              {weekDay(r.date)}{r.time && `, ${REPORT_TIME[r.time]}`}
            </span>
            {!big && move}
          </div>
          <div className="flex items-end gap-3">
          <p className={`text-text-primary mt-1.5 ${big ? 'text-sm font-semibold' : 'text-xs'}`}>
            {outcome(r)}
            {r.revenue_over_pct != null && (
              <span className="text-text-secondary font-normal">. Sales {fmtSigned(r.revenue_over_pct, 1, '%')} against expected</span>
            )}
          </p>
          {big && move}
          </div>
        </li>
        );
      })}
    </ul>
  );
}
