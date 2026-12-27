import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  checkTrade, getContracts,
  type CheckLevel, type ContractList, type Side, type TradeCheckRequest, type TradeCheckResult,
} from '../components/desk/deskApi';
import { dollars, plural, shortDay } from '../components/desk/model';
import { SegmentedControl } from '../components/ui/SegmentedControl';
import { EmptyCard, ErrorBox, LoadingRow } from '../components/ui/feedback';
import { getApiErrorMessage } from '../utils/api';
import { fmtPrice, fmtSigned, fmtStrike } from '../utils/format';

const INPUT = 'w-full px-2.5 py-2 text-sm bg-page border border-border rounded text-text-primary focus:border-accent-500';
const LABEL = 'block text-xs text-text-secondary mb-1';

const VERDICT: Record<CheckLevel, { title: string; box: string }> = {
  stop: { title: 'Breaks your rules', box: 'border-red-500/50 bg-red-900/20' },
  warn: { title: 'Within your rules, with warnings', box: 'border-amber-500/50 bg-amber-900/20' },
  ok: { title: 'Within your rules', box: 'border-border bg-page' },
};

const MARK: Record<CheckLevel, { sign: string; word: string; className: string }> = {
  stop: { sign: '✕', word: 'Breaks a rule', className: 'bg-red-900/50 text-red-300' },
  warn: { sign: '!', word: 'Warning', className: 'bg-amber-900/50 text-amber-300' },
  ok: { sign: '✓', word: 'Fine', className: 'bg-border text-text-primary' },
};

const ET_TIME = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'America/New_York', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
});

function Num({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div>
      <dt className="text-xs text-text-secondary">{label}</dt>
      <dd className="text-lg font-semibold tabular-nums text-text-primary">{value}</dd>
      {note && <dd className="text-[11px] text-text-secondary leading-snug">{note}</dd>}
    </div>
  );
}

function Result({ r }: { r: TradeCheckResult }) {
  const n = r.numbers;
  const v = VERDICT[r.verdict];
  const record = new URLSearchParams({
    open: 'true', ticker: r.ticker, type: r.side, strike: String(r.strike), expiry: r.expiry, qty: String(r.contracts),
    ...(r.quote.ask != null && { premium: String(r.quote.ask) }),
    ...(n.spot != null && { price: String(n.spot) }),
  });
  return (
    <section className="bg-card border border-border rounded-lg p-4 space-y-4" aria-live="polite">
      <div className={`border rounded-lg px-4 py-3 ${v.box}`}>
        <h2 className="text-base font-bold text-text-primary">{v.title}</h2>
        <p className="text-xs text-text-secondary mt-0.5">
          {plural(r.contracts, 'contract')}: {r.ticker} {fmtStrike(r.strike)} {r.side.toLowerCase()}, {shortDay(r.expiry)}.
          This checks cost and size only. It does not say the trade will make money.
        </p>
      </div>

      {n.cost != null && (
        <dl className="grid grid-cols-2 sm:grid-cols-3 gap-4">
          <Num label="You pay" value={fmtPrice(n.cost, 0)} note={`${fmtPrice(r.quote.ask)} each${n.fees ? ', fee included' : ''}`} />
          <Num label="Most you can lose" value={fmtPrice(n.max_loss, 0)} note="If the option ends worth nothing" />
          <Num label="Cost of getting in and out" value={fmtPrice(n.round_trip, 0)} note={`${n.round_trip_pct}% of what you pay`} />
          <Num
            label="At your exit alert"
            value={dollars(n.exit_loss == null ? null : -n.exit_loss)}
            note={`Sold at ${fmtPrice(n.exit_price)}, ${n.exit_drop_pct}% down. A fast fall can skip past it.`}
          />
          {n.break_even != null && (
            <Num
              label="Break-even at expiry"
              value={fmtPrice(n.break_even)}
              note={`${r.ticker} ${fmtSigned(n.break_even_move_pct, 1, '%')} from ${fmtPrice(n.spot)}, before fees`}
            />
          )}
          {n.reach && (
            <Num
              label="How often it got there before"
              value={`${n.reach.share_pct}%`}
              note={`Of ${n.reach.windows} past stretches of ${plural(n.reach.sessions, 'trading day')}. History, not a forecast.`}
            />
          )}
        </dl>
      )}

      <ul className="space-y-2.5">
        {r.checks.map((c) => (
          <li key={c.key} className="flex gap-2.5">
            <span
              className={`w-5 h-5 rounded-full shrink-0 mt-px flex items-center justify-center text-[11px] font-bold ${MARK[c.level].className}`}
              role="img"
              aria-label={MARK[c.level].word}
            >
              {MARK[c.level].sign}
            </span>
            <div className="min-w-0">
              <p className="text-sm font-semibold text-text-primary">{c.title}</p>
              <p className="text-xs text-text-secondary leading-relaxed">{c.detail}</p>
            </div>
          </li>
        ))}
      </ul>

      <div className="border-t border-border/60 pt-3 space-y-2">
        <p className="text-xs text-text-secondary">
          Use a limit order. Buying costs {fmtPrice(r.quote.ask)} and selling brings {fmtPrice(r.quote.bid)}
          {r.quote.as_of && ` as of ${ET_TIME.format(new Date(r.quote.as_of))} New York`}
          {r.quote.delayed && ', about 15 minutes delayed'}.
        </p>
        <Link to={`/positions?${record}`} className="btn-secondary">I bought it: record the trade</Link>
      </div>
    </section>
  );
}

export default function TradeCheckPage() {
  const [params] = useSearchParams();
  const [ticker, setTicker] = useState((params.get('ticker') ?? '').toUpperCase());
  const [side, setSide] = useState<Side>(params.get('side') === 'PUT' ? 'PUT' : 'CALL');
  const [expiry, setExpiry] = useState(params.get('expiry') ?? '');
  const [strike, setStrike] = useState(params.get('strike') ? String(Number(params.get('strike'))) : '');
  const [contracts, setContracts] = useState('1');
  const [list, setList] = useState<ContractList | null>(null);
  const [result, setResult] = useState<TradeCheckResult | null>(null);
  const [busy, setBusy] = useState<'list' | 'check' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);

  const run = useCallback(async (body: TradeCheckRequest) => {
    const mine = ++seq.current;
    setBusy('check');
    setError(null);
    setResult(null);
    try {
      const r = await checkTrade(body);
      if (mine === seq.current) setResult(r);
    } catch (e) {
      if (mine === seq.current) setError(getApiErrorMessage(e, 'The check failed. Try again.'));
    } finally {
      if (mine === seq.current) setBusy(null);
    }
  }, []);

  const load = useCallback(async (t: string) => {
    const mine = ++seq.current;
    setBusy('list');
    setError(null);
    setResult(null);
    try {
      const l = await getContracts(t);
      if (mine === seq.current) setList(l);
      return mine === seq.current ? l : null;
    } catch (e) {
      if (mine === seq.current) {
        setList(null);
        setError(getApiErrorMessage(e, 'Could not load the contracts. Try again.'));
      }
      return null;
    } finally {
      if (mine === seq.current) setBusy(null);
    }
  }, []);

  // Arriving from a suggested contract: load the list, then check that contract.
  useEffect(() => {
    if (!ticker) return;
    void load(ticker).then((l) => {
      if (l && strike && expiry) void run({ ticker, side, strike: Number(strike), expiry, contracts: 1 });
    });
    return () => {
      seq.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const changed = <T,>(set: (v: T) => void) => (v: T) => {
    set(v);
    seq.current += 1;
    setBusy(null);
    setResult(null);
  };

  const strikes = useMemo(() => {
    const e = list?.expiries.find((x) => x.expiry === expiry);
    return (e ? (side === 'CALL' ? e.calls : e.puts) : []).map((r) => ({ ...r, key: String(r.strike) }));
  }, [list, expiry, side]);
  // The strikes offered start around the stock price, so the usual ones are in view when the list opens.
  const near = list ? strikes.reduce<string>((best, r) =>
    (best === '' || Math.abs(r.strike - list.spot) < Math.abs(Number(best) - list.spot) ? r.key : best), '') : '';

  const count = Math.floor(Number(contracts));
  const ready = !!list && !!expiry && !!strike && count >= 1 && count <= 1000 && busy === null;

  return (
    <div className="max-w-7xl mx-auto px-3 py-4 sm:px-4 sm:py-6 space-y-4">
      <div>
        <h1 className="text-2xl font-bold text-text-primary">Check a trade</h1>
        <p className="text-sm text-text-secondary mt-0.5">
          Pick the contract you have in mind. You see what it costs, what it can lose, and whether it fits{' '}
          <Link to="/settings?pane=money" className="underline underline-offset-2 text-text-primary">your limits</Link>.
        </p>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4 sm:gap-6 items-start">
        <div className="lg:col-span-2 bg-card border border-border rounded-lg p-4 space-y-4">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              setExpiry('');
              setStrike('');
              void load(ticker);
            }}
          >
            <label htmlFor="tc-ticker" className={LABEL}>Stock</label>
            <div className="flex gap-2">
              <input
                id="tc-ticker"
                className={`${INPUT} uppercase`}
                value={ticker}
                maxLength={10}
                autoComplete="off"
                placeholder="AAPL"
                onChange={(e) => {
                  changed(setTicker)(e.target.value.trim().toUpperCase());
                  setList(null);
                }}
              />
              <button type="submit" className="btn-secondary shrink-0" disabled={!ticker || busy !== null}>
                {busy === 'list' ? 'Loading…' : 'Show contracts'}
              </button>
            </div>
          </form>

          {list && (
            <form
              className="space-y-4"
              onSubmit={(e) => {
                e.preventDefault();
                if (ready) void run({ ticker: list.ticker, side, strike: Number(strike), expiry, contracts: count });
              }}
            >
              <p className="text-xs text-text-secondary">
                {list.ticker} is at <span className="font-mono text-text-primary">{fmtPrice(list.spot)}</span>
                {list.earnings_date && `. Next earnings ${shortDay(list.earnings_date)}`}
              </p>
              <div>
                <span className={LABEL}>I think the stock will</span>
                <SegmentedControl
                  fullWidth
                  options={[{ key: 'CALL', label: 'Rise (call)' }, { key: 'PUT', label: 'Fall (put)' }]}
                  value={side}
                  onChange={(k) => {
                    changed(setSide)(k as Side);
                    setStrike('');
                  }}
                />
              </div>
              <div>
                <label htmlFor="tc-expiry" className={LABEL}>Expiry</label>
                <select id="tc-expiry" className={INPUT} value={expiry} onChange={(e) => changed(setExpiry)(e.target.value)}>
                  <option value="">Choose a date</option>
                  {expiry && !list.expiries.some((e) => e.expiry === expiry) && <option value={expiry}>{shortDay(expiry)}</option>}
                  {list.expiries.map((e) => (
                    <option key={e.expiry} value={e.expiry}>
                      {shortDay(e.expiry)} · {plural(e.days, 'day')}{e.earnings_before ? ' · earnings before' : ''}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="tc-strike" className={LABEL}>Strike</label>
                <select
                  id="tc-strike"
                  className={INPUT}
                  value={strike}
                  disabled={!expiry}
                  onChange={(e) => changed(setStrike)(e.target.value)}
                >
                  <option value="">{near ? `Choose a strike (stock is near ${fmtStrike(Number(near))})` : 'Choose a strike'}</option>
                  {strike && !strikes.some((r) => r.key === strike) && <option value={strike}>{fmtStrike(Number(strike))}</option>}
                  {strikes.map((r) => (
                    <option key={r.key} value={r.key}>
                      {fmtStrike(r.strike)} · costs {fmtPrice(r.ask * 100, 0)}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="tc-count" className={LABEL}>Contracts (100 shares each)</label>
                <input
                  id="tc-count"
                  type="number"
                  min={1}
                  max={1000}
                  className={INPUT}
                  value={contracts}
                  onChange={(e) => changed(setContracts)(e.target.value)}
                />
              </div>
              <button type="submit" className="btn-primary w-full justify-center py-2.5 text-sm" disabled={!ready}>
                {busy === 'check' ? 'Checking…' : 'Check this trade'}
              </button>
              <p className="text-[11px] text-text-secondary">Single calls and puts only. Spreads are not covered.</p>
            </form>
          )}
        </div>

        <div className="lg:col-span-3">
          {error ? <ErrorBox message={error} />
            : busy === 'check' ? <LoadingRow label="Reading the live price…" />
            : result ? <Result r={result} />
            : <EmptyCard className="hidden lg:block">The answer appears here.</EmptyCard>}
        </div>
      </div>
    </div>
  );
}
