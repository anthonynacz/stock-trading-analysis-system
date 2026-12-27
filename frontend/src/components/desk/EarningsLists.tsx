import { useMemo } from 'react';
import type { PublishedReport, UpcomingReport } from '../../types';
import { fmtPrice, fmtSigned } from '../../utils/format';
import { REPORT_TIME, inDays, resultClass, weekDay } from './model';

type OnTicker = (ticker: string) => void;

function TickerButton({ ticker, held, onTicker }: { ticker: string; held: boolean; onTicker: OnTicker }) {
  return (
    <button
      type="button"
      onClick={() => onTicker(ticker)}
      title={`Show only ${ticker}${held ? ' (you hold it)' : ''}`}
      className={`px-1.5 py-px rounded text-xs font-bold border transition-colors ${
        held
          ? 'bg-amber-900/40 text-amber-300 border-amber-500/40 hover:bg-amber-800/50'
          : 'bg-border/60 text-text-primary border-border hover:bg-border'
      }`}
    >
      {ticker}
    </button>
  );
}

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
    <ul className="divide-y divide-border/60 lg:max-h-[30rem] lg:overflow-y-auto">
      {days.map((d) => (
        <li key={d.date} className="py-2.5">
          <div className="flex items-baseline justify-between text-sm">
            <span className="font-semibold text-text-primary">{weekDay(d.date)}</span>
            <span className={`text-xs ${d.days <= 1 ? 'text-amber-400' : 'text-text-secondary'}`}>{inDays(d.days)}</span>
          </div>
          {d.slots.map(([slot, list]) => (
            <div key={slot} className="mt-1.5">
              <p className="text-[11px] text-text-secondary mb-1">
                {slot === 'none' ? 'Time not known' : REPORT_TIME[slot].replace(/^./, (c) => c.toUpperCase())}
              </p>
              <div className="flex flex-wrap gap-x-3 gap-y-1.5">
                {list.map((r) => (
                  <span key={r.ticker} className="inline-flex items-baseline gap-1.5">
                    <TickerButton ticker={r.ticker} held={r.held} onTicker={onTicker} />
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

/** Reports just out: the result against the expectation, and the stock's first session after it. */
export function PublishedReports({ rows, onTicker }: { rows: PublishedReport[]; onTicker: OnTicker }) {
  if (rows.length === 0) return <p className="text-xs text-text-secondary py-2">None in the last 14 days.</p>;
  return (
    <ul className="divide-y divide-border/60 lg:max-h-[30rem] lg:overflow-y-auto">
      {rows.map((r) => (
        <li key={`${r.ticker}-${r.date}`} className="py-2.5">
          <div className="flex items-baseline gap-2">
            <TickerButton ticker={r.ticker} held={r.held} onTicker={onTicker} />
            <span className="text-[11px] text-text-secondary">
              {weekDay(r.date)}{r.time && `, ${REPORT_TIME[r.time]}`}
            </span>
            {r.move_pct != null && (
              <span className={`ml-auto text-xs font-mono tabular-nums ${resultClass(r.move_pct)}`} title="The stock's first session after the report">
                stock {fmtSigned(r.move_pct, 1, '%')}
              </span>
            )}
          </div>
          <p className="text-xs text-text-primary mt-1">
            {outcome(r)}
            {r.revenue_over_pct != null && (
              <span className="text-text-secondary">. Sales {fmtSigned(r.revenue_over_pct, 1, '%')} against expected</span>
            )}
          </p>
        </li>
      ))}
    </ul>
  );
}
