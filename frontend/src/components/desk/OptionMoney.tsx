import { Link } from 'react-router-dom';
import { fmtPrice } from '../../utils/format';
import type { ScoreboardData } from './deskApi';

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex justify-between gap-3 text-xs">
      <span className="text-text-secondary">{label}</span>
      <span className="font-mono tabular-nums text-text-primary">{value}</span>
    </div>
  );
}

/** What is left to trade with, against the owner's own limits. */
export default function OptionMoney({ data }: { data: ScoreboardData }) {
  const { cash, rules } = data;
  const perTrade = rules.account_size == null ? null : (rules.account_size * rules.max_loss_pct) / 100;
  const missing = [cash == null && 'option money', perTrade == null && 'account size'].filter(Boolean).join(' and ');
  return (
    <section className="bg-card border border-border rounded-lg p-4 space-y-2.5">
      <div className="flex items-baseline justify-between gap-3">
        <h2 className="text-sm font-bold text-text-primary">Your limits</h2>
        <Link to="/settings?pane=money" className="text-xs text-accent-300 hover:text-accent-200">Change</Link>
      </div>
      {cash?.stopped && (
        <p className="text-xs text-red-300 bg-red-900/20 border border-red-900/40 rounded px-2.5 py-2">
          New trades are paused: your option money is at or below {fmtPrice(rules.stop_below, 0)}, the point where you chose to stop.
        </p>
      )}
      {cash && (
        <>
          <Row label="Option money now" value={fmtPrice(cash.now, 0)} />
          <Row label="In open trades" value={fmtPrice(cash.in_open_trades, 0)} />
          <Row label="Free" value={fmtPrice(cash.free, 0)} />
        </>
      )}
      {perTrade != null && <Row label={`Most to lose on one trade (${rules.max_loss_pct}%)`} value={fmtPrice(perTrade, 0)} />}
      <Row label="Open option trades" value={`${data.open_options} of ${rules.max_open}`} />
      <Row label="Largest buy/sell gap" value={`${rules.max_gap_pct}%`} />
      {missing && (
        <p className="text-xs text-amber-400">
          Save your {missing} so Vela can check a trade against {missing.includes(' and ') ? 'them' : 'it'}.
        </p>
      )}
    </section>
  );
}
