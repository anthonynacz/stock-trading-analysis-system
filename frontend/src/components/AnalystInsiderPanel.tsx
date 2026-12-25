import { useEffect, useState } from 'react';
import type { AnalystInsider, AnalystRatingRow } from '../types';
import { getAnalystsAndInsiders } from '../utils/api';
import { fmtPrice, fmtUsdShort } from '../utils/format';
import { LoadingRow } from './ui/feedback';

const RATINGS_SHOWN = 5;

const day = (iso: string) =>
  new Date(iso.length === 10 ? iso + 'T00:00:00Z' : iso).toLocaleDateString('en-US', {
    timeZone: 'UTC', month: 'short', day: 'numeric',
  });

function gradeText(r: AnalystRatingRow): string {
  const changed = r.previous_rating && r.new_rating
    && r.previous_rating.toLowerCase() !== r.new_rating.toLowerCase();
  return changed ? r.previous_rating + ' → ' + r.new_rating : r.new_rating || '—';
}

function targetTone(r: AnalystRatingRow): string {
  if (r.new_pt == null || r.previous_pt == null || r.new_pt === r.previous_pt) return 'text-text-primary';
  return r.new_pt > r.previous_pt ? 'text-green-400' : 'text-red-400';
}

/** Analyst changes and insider trades of the last 90 days. Context: Yahoo's targets and FMP's insider trades are never scored. */
export function AnalystInsiderPanel({ ticker }: { ticker: string }) {
  const [loaded, setLoaded] = useState<{ ticker: string; data: AnalystInsider | null } | null>(null);
  const [all, setAll] = useState(false);

  useEffect(() => {
    let live = true;
    setAll(false);
    getAnalystsAndInsiders(ticker)
      .then((data) => live && setLoaded({ ticker, data }))
      .catch(() => live && setLoaded({ ticker, data: null }));
    return () => { live = false; };
  }, [ticker]);

  const loading = loaded?.ticker !== ticker;
  const data = loading ? null : loaded?.data ?? null;
  const ins = data?.insiders;
  const rows = data ? (all ? data.ratings : data.ratings.slice(0, RATINGS_SHOWN)) : [];

  return (
    <div className="border-t border-border/40 pt-3 space-y-2">
      <h4 className="text-[10px] font-semibold text-text-secondary uppercase tracking-wider">
        Analysts and insiders, 90 days
        <span className="normal-case tracking-normal font-normal"> · extra context, mostly not in the score</span>
      </h4>
      {loading && <LoadingRow py="py-2" size={3} />}
      {!loading && !data && <p className="text-[11px] text-text-secondary">Could not be loaded.</p>}
      {data && rows.length === 0 && (
        <p className="text-[11px] text-text-secondary">No analyst change recorded.</p>
      )}
      {rows.length > 0 && (
        <ul className="space-y-1">
          {rows.map((r) => (
            <li key={r.id} className="flex items-baseline gap-2 text-[11px]">
              <span className="text-text-secondary shrink-0 w-11">{day(r.published_at)}</span>
              <span className="text-text-primary min-w-0 flex-1">
                {r.analyst_firm}
                <span className="text-text-secondary"> · {gradeText(r)}</span>
              </span>
              {r.new_pt != null && (
                <span className={'font-mono shrink-0 ' + targetTone(r)} title="Price target">
                  {r.previous_pt != null && r.previous_pt !== r.new_pt && fmtPrice(r.previous_pt, 0) + ' → '}
                  {fmtPrice(r.new_pt, 0)}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {data && data.ratings.length > RATINGS_SHOWN && (
        <button onClick={() => setAll(!all)} className="text-[11px] text-accent-400 hover:underline">
          {all ? 'Show fewer' : 'Show all ' + data.ratings.length}
        </button>
      )}
      {data && !ins && (
        <p className="text-[11px] text-text-secondary">Insider trades: no answer from the provider.</p>
      )}
      {ins && (
        <div className="text-[11px] space-y-1">
          <p className="text-text-secondary">
            Insiders on the open market:{' '}
            {ins.buyers + ins.sellers === 0 ? 'no trades.' : (
              <>
                <span className={ins.buyers ? 'text-green-400' : undefined}>
                  {ins.buyers ? ins.buyers + ' bought ' + fmtUsdShort(ins.bought) : 'none bought'}
                </span>
                {', '}
                <span className="text-text-primary">
                  {ins.sellers ? ins.sellers + ' sold ' + fmtUsdShort(ins.sold) : 'none sold'}
                </span>
              </>
            )}
          </p>
          {ins.latest.slice(0, 3).map((t, i) => (
            <p key={i} className="flex items-baseline gap-2">
              <span className="text-text-secondary shrink-0 w-11">{day(t.date)}</span>
              <span className="text-text-primary min-w-0 flex-1 truncate" title={t.title}>{t.name}</span>
              <span className="font-mono shrink-0">
                {t.side === 'BUY' ? 'bought' : 'sold'}{t.value ? ' ' + fmtUsdShort(t.value) : ''}
              </span>
            </p>
          ))}
        </div>
      )}
    </div>
  );
}
