import { Link } from 'react-router-dom';
import type { Position } from '../../types';
import { fmtPrice, fmtSigned, fmtStrike } from '../../utils/format';
import { dollars, plural, resultClass, shortDay } from './model';

const RANK = { critical: 2, warn: 1, info: 0 } as const;
const TONE = { critical: 'text-red-400', warn: 'text-amber-400', info: 'text-text-secondary' } as const;

const urgency = (p: Position) => Math.max(-1, ...p.health_flags.map((f) => RANK[f.severity]));

/** Open trades, the ones at an exit limit first. The checks are the server's (exit watch and position flags). */
export default function OpenTrades({ positions }: { positions: Position[] }) {
  const rows = [...positions].sort((a, b) => urgency(b) - urgency(a));
  const act = rows.filter((p) => urgency(p) === 2).length;
  return (
    <section className="bg-card border border-border rounded-lg p-4">
      <div className="flex items-baseline justify-between gap-3 mb-1">
        <h2 className="text-sm font-bold text-text-primary">Open trades</h2>
        <Link to="/positions" className="text-xs text-accent-300 hover:text-accent-200">All positions</Link>
      </div>
      {rows.length === 0 ? (
        <p className="text-xs text-text-secondary py-2">
          None recorded.{' '}
          <Link to="/positions?open=true" className="underline underline-offset-2 text-text-primary">Add a trade</Link>{' '}
          to get its exit alerts.
        </p>
      ) : (
        <>
          {act > 0 && <p className="text-xs text-red-400">{plural(act, 'trade')} at a limit you set. Vela never sells for you.</p>}
          <ul className="divide-y divide-border/60">
            {rows.map((p) => {
              const flags = [...p.health_flags].sort((a, b) => RANK[b.severity] - RANK[a.severity]);
              return (
                <li key={p.id} className="py-2.5">
                  <div className="flex items-baseline gap-2 text-sm">
                    <span className="font-bold text-text-primary">{p.ticker}</span>
                    <span className="text-xs text-text-secondary">
                      {p.position_type === 'STOCK'
                        ? plural(p.quantity, 'share')
                        : `${fmtStrike(p.strike_price)} ${p.position_type.toLowerCase()}${p.expiry ? `, ${shortDay(p.expiry)}` : ''}${p.quantity > 1 ? ` ×${p.quantity}` : ''}`}
                    </span>
                    <span className={`ml-auto font-mono tabular-nums text-xs ${resultClass(p.unrealized_pnl)}`}>
                      {dollars(p.unrealized_pnl)}
                      {p.unrealized_pnl_pct != null && ` (${fmtSigned(p.unrealized_pnl_pct, 0, '%')})`}
                    </span>
                  </div>
                  {p.exit_level != null && (
                    <p className="text-[11px] text-text-secondary mt-0.5">
                      Now {fmtPrice(p.current_price)}, exit alert at {fmtPrice(p.exit_level)}
                    </p>
                  )}
                  {flags.slice(0, 3).map((f) => (
                    <p key={f.code} className={`text-[11px] mt-0.5 ${TONE[f.severity]}`}>{f.message}</p>
                  ))}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}
