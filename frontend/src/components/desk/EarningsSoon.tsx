import { Link } from 'react-router-dom';
import { useEarnings } from '../../hooks/useEdgeFlow';
import { REPORT_TIME, weekDay } from './model';

const SHOWN = 6;

/** Home page: the next week's reports, held names first. Nothing on a quiet week or a failed fetch: the full list is
 *  one click away on News & earnings. */
export default function EarningsSoon() {
  const { data } = useEarnings();
  const week = (data?.upcoming ?? []).filter((r) => r.days <= 7).sort((a, b) => Number(b.held) - Number(a.held));
  return (
    <section className="bg-card border border-border rounded-lg p-4">
      <div className="flex items-baseline justify-between gap-3 mb-1">
        <h2 className="text-sm font-bold text-text-primary">Earnings, next 7 days</h2>
        <Link to="/news" className="text-xs text-accent-300 hover:text-accent-200">News &amp; earnings</Link>
      </div>
      {week.length === 0 ? (
        <p className="text-xs text-text-secondary py-2">{data ? 'None among the names you follow.' : 'Loading…'}</p>
      ) : (
        <ul className="space-y-1.5 pt-1">
          {week.slice(0, SHOWN).map((r) => (
            <li key={r.ticker} className="flex items-baseline gap-2 text-xs">
              <Link to={`/news?ticker=${encodeURIComponent(r.ticker)}`} className="font-bold text-text-primary hover:text-accent-300">
                {r.ticker}
              </Link>
              {r.held && <span className="text-amber-400">you hold it</span>}
              <span className="ml-auto text-text-secondary">
                {weekDay(r.date)}{r.time && `, ${REPORT_TIME[r.time]}`}
              </span>
            </li>
          ))}
          {week.length > SHOWN && <li className="text-xs text-text-secondary">and {week.length - SHOWN} more</li>}
        </ul>
      )}
    </section>
  );
}
