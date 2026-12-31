import { useCallback, useEffect, useState } from 'react';
import { getFmpUsage, type FmpUsage } from '../utils/api';
import { usePolling } from '../hooks/usePolling';

const LABEL: Record<string, string> = {
  'radar news': 'Radar: news, analysts, earnings dates',
  'extended hours': 'Before- and after-hours prices',
  'fast prices': 'Radar: prices between scans',
  'radar scan': 'Radar: the scan itself',
  'news archive': 'News saved for later tests',
  news: 'News',
  'analyst ratings': 'Analyst ratings',
  earnings: 'Earnings dates and results',
  'insider trades': 'Insider trades',
  'market lists': 'Market lists',
  'daily bars': 'Daily prices',
  studies: 'Tests and studies',
  other: 'Other',
};

function size(bytes: number): string {
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
  if (bytes >= 1e6) return `${Math.round(bytes / 1e6)} MB`;
  return `${Math.max(bytes > 0 ? 1 : 0, Math.round(bytes / 1e3))} KB`;
}

/** Data downloaded from FMP against the plan's 30-day limit. */
export default function FmpUsageCard() {
  const [data, setData] = useState<FmpUsage | null>(null);
  const [failed, setFailed] = useState(false);
  const load = useCallback(async () => {
    try {
      setData(await getFmpUsage());
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, []);
  useEffect(() => {
    load();
  }, [load]);
  usePolling(load, 300_000);

  if (!data) {
    return failed ? <p className="text-sm text-text-secondary">FMP data use could not be read.</p> : null;
  }
  const share = data.bytes / data.limit_bytes;
  // Colour by where it is heading: the pace once a whole week is counted, else what is used so far.
  const worst = Math.max(share, (data.pace_bytes ?? 0) / data.limit_bytes);
  const tone = worst >= 0.9 ? 'bg-red-500' : worst >= 0.75 ? 'bg-amber-500' : 'bg-emerald-500';
  const since = data.since ? new Date(`${data.since}T12:00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) : null;

  return (
    <section className="bg-card border border-border rounded-lg p-4 space-y-3" aria-label="FMP data use">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h2 className="text-base font-bold text-text-primary">FMP data use</h2>
        <p className="text-sm text-text-primary tabular-nums">
          <strong>{size(data.bytes)}</strong> of {size(data.limit_bytes)}
          <span className="text-text-secondary">{data.whole_window || !since ? ' in the last 30 days' : ` since ${since}`}</span>
        </p>
      </div>
      <div className="h-2 rounded bg-black/30 overflow-hidden" role="img" aria-label={`${Math.round(share * 100)}% of the limit`}>
        <div className={`h-full rounded ${tone}`} style={{ width: `${Math.min(100, Math.max(share * 100, data.bytes ? 1 : 0))}%` }} />
      </div>
      <p className="text-sm text-text-secondary">
        {!data.whole_window && since && `Downloads before ${since} are not counted. `}
        {data.pace_bytes !== null
          ? `At this pace: about ${size(data.pace_bytes)} every 30 days.`
          : 'A monthly pace appears after one full week of counting.'}{' '}
        FMP may count a little differently, so its own dashboard has the final say.
      </p>
      {data.uses.length > 0 && (
        <details>
          <summary className="cursor-pointer text-sm text-text-secondary hover:text-text-primary">What uses it</summary>
          <ul className="mt-2 divide-y divide-border">
            {data.uses.map((u) => (
              <li key={u.use} className="py-1.5 flex items-baseline justify-between gap-3 text-sm">
                <span className="text-text-primary min-w-0">{LABEL[u.use] ?? u.use}</span>
                <span className="text-text-secondary tabular-nums shrink-0">
                  {size(u.bytes)} · {Math.round((100 * u.bytes) / Math.max(data.bytes, 1))}%
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
