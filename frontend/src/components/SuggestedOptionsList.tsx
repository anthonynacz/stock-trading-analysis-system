import { Link } from 'react-router-dom';
import type { SuggestedOption } from '../types';
import { fmtNum, fmtPrice, fmtStrike } from '../utils/format';
import { ContractNote } from './ui/ContractNote';
import { checkHref } from './desk/deskApi';

const ET_TIME = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});

function fmtDay(iso: string): string {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric' });
}

/** What the contract costs to buy now: the ask, for 100 shares. */
function QuoteLine({ opt }: { opt: SuggestedOption }) {
  if (opt.price_basis === 'last') {
    return (
      <p className="text-[11px] text-amber-400">
        Last trade only, no buy or sell quote. Check the live price before ordering.
      </p>
    );
  }
  if (opt.price_basis !== 'mid' || opt.bid == null || opt.ask == null) return null;
  const spreadPct = ((opt.ask - opt.bid) / ((opt.ask + opt.bid) / 2)) * 100;
  return (
    <p className="text-[11px] text-text-secondary">
      Buy <span className="font-mono text-text-primary">{fmtPrice(opt.ask)}</span>
      {' · '}Sell <span className="font-mono text-text-primary">{fmtPrice(opt.bid)}</span>
      {' · '}
      <span className={spreadPct > 10 ? 'text-amber-400' : undefined}>spread {fmtNum(spreadPct, 1)}%</span>
      {' · '}
      <span className="text-text-primary">{fmtPrice(opt.ask * 100, 0)} per contract</span>
      {opt.quote_at && (
        <span title={opt.quote_source === 'yahoo' ? 'Yahoo, about 15 minutes delayed' : undefined}>
          {' · '}{ET_TIME.format(new Date(opt.quote_at))} ET{opt.quote_source === 'yahoo' && ', delayed'}
        </span>
      )}
    </p>
  );
}

/** One contract per entry: type · strike · expiry · price, then the quote behind it and an earnings warning. */
export function SuggestedOptionsList({ options, ticker }: { options: SuggestedOption[]; ticker: string }) {
  return (
    <div className="space-y-2">
      <ContractNote />
      {options.map((opt, i) => (
        <div key={opt.id || i} className="text-xs space-y-0.5">
          <div className="flex items-center gap-2">
            <span className={opt.contract_type === 'CALL' ? 'text-green-400 font-semibold' : 'text-red-400 font-semibold'}>
              {opt.contract_type ?? '—'}
            </span>
            <span className="font-mono text-text-primary">{fmtStrike(opt.strike)}</span>
            <span className="text-text-secondary">{opt.expiry ?? '—'}</span>
            {opt.premium_estimate != null && (
              <span className="font-mono text-text-secondary ml-auto">{fmtPrice(opt.premium_estimate)}</span>
            )}
          </div>
          <QuoteLine opt={opt} />
          {opt.earnings_date && (
            <p className="text-[11px] text-amber-400">
              Earnings {fmtDay(opt.earnings_date)}, before this option expires. Prices often drop right after a report.
            </p>
          )}
          {opt.contract_type && opt.strike != null && opt.expiry && (
            <Link
              to={checkHref({ ticker, side: opt.contract_type as 'CALL' | 'PUT', strike: opt.strike, expiry: opt.expiry })}
              className="inline-block text-[11px] text-accent-300 hover:text-accent-200 underline underline-offset-2"
            >
              Check cost and size
            </Link>
          )}
        </div>
      ))}
    </div>
  );
}
