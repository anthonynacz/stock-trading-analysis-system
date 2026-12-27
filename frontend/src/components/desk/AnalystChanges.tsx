import { useState } from 'react';
import type { AnalystChange, NewsKind } from '../../types';
import { fmtPrice } from '../../utils/format';
import { KindBadge } from './KindBadge';
import { TickerButton } from './TickerButton';
import { weekDay } from './model';
import { KIND_LOOK } from './newsKinds';

const TARGETS_SHOWN = 6;
const KIND: Record<AnalystChange['change'], NewsKind> = {
  UPGRADE: 'UPGRADE', DOWNGRADE: 'DOWNGRADE', TARGET_UP: 'TARGET_UP', TARGET_DOWN: 'TARGET_DOWN', NEW: 'ANALYST',
};

function target(c: AnalystChange): string | null {
  if (c.new_pt == null) return null;
  const now = fmtPrice(c.new_pt, 0);
  return c.previous_pt == null || c.previous_pt === c.new_pt ? `target ${now}` : `target ${fmtPrice(c.previous_pt, 0)} → ${now}`;
}

type OnTicker = (ticker: string) => void;

function RatingCard({ c, onTicker }: { c: AnalystChange; onTicker: OnTicker }) {
  return (
    <li className={`rounded-lg border-2 bg-gradient-to-br to-card px-3 py-3 space-y-1.5 ${KIND_LOOK[KIND[c.change]].card}`}>
      <div className="flex flex-wrap items-center gap-2">
        <KindBadge kind={KIND[c.change]} size="lg" />
        <TickerButton ticker={c.ticker} held={c.held} onTicker={onTicker} big />
        <span className="ml-auto text-xs text-text-secondary">{weekDay(c.date)}</span>
      </div>
      <p className="text-base font-bold text-text-primary leading-snug">{c.previous_rating} → {c.new_rating}</p>
      <p className="text-xs text-text-secondary">{[c.firm, target(c)].filter(Boolean).join(' · ')}</p>
    </li>
  );
}

function SmallRow({ c, onTicker }: { c: AnalystChange; onTicker: OnTicker }) {
  return (
    <li className="py-2 space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        {c.change === 'NEW' ? (
          <span className="px-1.5 py-px rounded border text-[10px] font-extrabold uppercase tracking-wide bg-slate-800 text-slate-200 border-slate-500">New coverage</span>
        ) : (
          <KindBadge kind={KIND[c.change]} />
        )}
        <TickerButton ticker={c.ticker} held={c.held} onTicker={onTicker} />
        <span className="ml-auto text-[11px] text-text-secondary">{weekDay(c.date)}</span>
      </div>
      <p className="text-xs text-text-primary">
        {[c.firm, c.change === 'NEW' ? c.new_rating : null, target(c)].filter(Boolean).join(' · ')}
      </p>
    </li>
  );
}

/** Upgrades and downgrades as big cards, then new coverage and moved price targets as small rows. */
export function AnalystChanges({ rows, onTicker }: { rows: AnalystChange[]; onTicker: OnTicker }) {
  const [all, setAll] = useState(false);
  if (rows.length === 0) return <p className="text-xs text-text-secondary py-2">None in the last 14 days.</p>;
  const ratings = rows.filter((c) => c.change === 'UPGRADE' || c.change === 'DOWNGRADE');
  const rest = rows.filter((c) => c.change !== 'UPGRADE' && c.change !== 'DOWNGRADE');
  return (
    <div className="lg:max-h-[36rem] lg:overflow-y-auto">
      {ratings.length > 0 ? (
        <ul className="space-y-2.5 mt-2">
          {ratings.map((c) => <RatingCard key={c.id} c={c} onTicker={onTicker} />)}
        </ul>
      ) : (
        <p className="text-xs text-text-secondary py-2">No upgrades or downgrades.</p>
      )}
      {rest.length > 0 && (
        <ul className="divide-y divide-border/60 mt-2">
          {(all ? rest : rest.slice(0, TARGETS_SHOWN)).map((c) => <SmallRow key={c.id} c={c} onTicker={onTicker} />)}
        </ul>
      )}
      {rest.length > TARGETS_SHOWN && (
        <button type="button" onClick={() => setAll(!all)} className="text-xs text-accent-300 hover:text-accent-200 py-1">
          {all ? 'Show fewer' : `Show all ${rest.length}`}
        </button>
      )}
    </div>
  );
}
