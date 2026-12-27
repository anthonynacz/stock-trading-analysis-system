import { lazy, Suspense } from 'react';
import { Link } from 'react-router-dom';
import type { ScoreboardData, ScoreGroup } from './deskApi';
import { FUND_COLOR, YOU_COLOR, dollars, plural, resultClass, shortDay } from './model';

const ScoreChart = lazy(() => import('./ScoreChart'));

function verdictText(g: ScoreGroup): string {
  const v = g.verdict;
  if (v.state === 'too_few') {
    return `Too few trades to tell skill from luck: ${v.trades} of the ${v.needed} needed.`;
  }
  const range = `between ${dollars(v.low)} and ${dollars(v.high)} a trade against the fund`;
  if (v.state === 'ahead') return `Ahead of the fund by more than luck usually explains: ${range}.`;
  if (v.state === 'behind') return `Behind the fund by more than luck usually explains: ${range}.`;
  return `Not clearly better or worse than the fund yet: ${range}.`;
}

function Figure({ label, value, color, className }: { label: string; value: string; color?: string; className: string }) {
  return (
    <div>
      <div className="flex items-center gap-1.5 text-xs text-text-secondary">
        {color && <span className="w-2.5 h-2.5 rounded-full shrink-0" style={{ backgroundColor: color }} />}
        {label}
      </div>
      <div className={`text-2xl font-bold tabular-nums mt-0.5 ${className}`}>{value}</div>
    </div>
  );
}

/** The owner's closed option trades after fees, beside the same money in an S&P 500 fund on the same days. */
export default function Scoreboard({ data }: { data: ScoreboardData }) {
  const g = data.options;
  const { closed, open } = g;
  const diff = closed.fund == null ? null : closed.result - closed.fund;
  const noFees = data.rules.order_fee === 0 && data.rules.value_fee_pct === 0;

  return (
    <section className="bg-card border border-border rounded-lg p-4 space-y-4" aria-labelledby="scoreboard-title">
      <div>
        <h2 id="scoreboard-title" className="text-base font-bold text-text-primary">Your option trades against the index</h2>
        <p className="text-xs text-text-secondary mt-0.5">
          {closed.trades > 0
            ? `${plural(closed.trades, 'closed trade')} since ${g.since ? shortDay(g.since) : 'the start'}, after fees.`
            : 'Fills in as you close trades recorded in Positions.'}
        </p>
      </div>

      {closed.trades > 0 && (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-4">
            <Figure label="Your trades" value={dollars(closed.result)} color={YOU_COLOR} className={resultClass(closed.result)} />
            <Figure label="Same money in the fund" value={dollars(closed.fund)} color={FUND_COLOR} className="text-text-primary" />
            <Figure label="Difference" value={dollars(diff)} className={resultClass(diff)} />
          </div>
          <p className="text-sm text-text-primary bg-page border border-border rounded px-3 py-2">{verdictText(g)}</p>
          {g.curve.length > 1 && (
            <Suspense fallback={<div className="h-[190px]" />}>
              <ScoreChart curve={g.curve} />
            </Suspense>
          )}
          <dl className="grid grid-cols-2 sm:grid-cols-4 gap-x-4 gap-y-2 text-xs">
            {[
              ['Won', `${g.wins} of ${closed.trades}`],
              ['Average win', dollars(g.average_win)],
              ['Average loss', dollars(g.average_loss)],
              ['Without your best trade', dollars(g.without_best)],
            ].map(([k, v]) => (
              <div key={k}>
                <dt className="text-text-secondary">{k}</dt>
                <dd className="font-mono tabular-nums text-text-primary">{v}</dd>
              </div>
            ))}
          </dl>
        </>
      )}

      <div className="text-[11px] text-text-secondary space-y-1 border-t border-border/60 pt-3">
        {open.trades > 0 && (
          <p>
            Not counted above: {plural(open.trades, 'open trade')}, <span className={resultClass(open.result)}>{dollars(open.result)}</span> so far.
          </p>
        )}
        {data.stocks.closed.trades > 0 && (
          <p>
            Stock trades, apart: {dollars(data.stocks.closed.result)} from {plural(data.stocks.closed.trades, 'closed trade')}
            {data.stocks.closed.fund != null && `, against ${dollars(data.stocks.closed.fund)} in the fund`}.
          </p>
        )}
        {g.incomplete > 0 && (
          <p className="text-amber-400">
            {plural(g.incomplete, 'trade')} left out: no premium or no price saved.{' '}
            <Link to="/positions" className="underline underline-offset-2">Open Positions</Link>
          </p>
        )}
        {noFees && (
          <p className="text-amber-400">
            Broker fees are not set, so results look better than they are.{' '}
            <Link to="/settings?pane=money" className="underline underline-offset-2">Add your fees</Link>
          </p>
        )}
        <p>
          The fund is SPY with dividends, bought and sold at the close on the days you opened and closed each trade
          {data.fund_as_of && ` (prices to ${shortDay(data.fund_as_of)})`}. Only trades recorded in Positions count.
        </p>
      </div>
    </section>
  );
}
