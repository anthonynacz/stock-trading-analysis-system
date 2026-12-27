import { useEffect, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import NewsTimeline from '../components/NewsTimeline';
import { AnalystChanges } from '../components/desk/AnalystChanges';
import { PublishedReports, UpcomingReports } from '../components/desk/EarningsLists';
import TopStories from '../components/desk/TopStories';
import { loudIds, topStories } from '../components/desk/newsPriority';
import { SegmentedControl } from '../components/ui/SegmentedControl';
import { TabBar } from '../components/ui/TabBar';
import { ErrorBox, LoadingRow } from '../components/ui/feedback';
import { useAnalystChanges, useEarnings, useNews, usePositions } from '../hooks/useEdgeFlow';
import { getIndustries } from '../utils/api';

type Part = 'news' | 'analysts' | 'earnings';
type Scope = 'followed' | 'held' | 'general';

const SCOPES: { key: Scope; label: string; title: string }[] = [
  { key: 'followed', label: 'Names I follow', title: 'Your watchlist and your open trades' },
  { key: 'held', label: 'My open trades', title: 'Only names you hold' },
  { key: 'general', label: 'All news', title: 'Everything collected, market news included' },
];

const EMPTY: Record<Scope, string> = {
  followed: 'No news on the names you follow',
  held: 'No news on your open trades',
  general: 'No news available',
};

/** News and earnings in one place. One filter drives both; it lives in the address, so a filtered view can be linked. */
export default function NewsPage() {
  const [params, setParams] = useSearchParams();
  const ticker = (params.get('ticker') ?? '').trim().toUpperCase();
  const scope: Scope = SCOPES.find((s) => s.key === params.get('scope'))?.key ?? 'followed';
  const [typed, setTyped] = useState(ticker);
  const [part, setPart] = useState<Part>('news');
  const [industry, setIndustry] = useState('');
  const [industries, setIndustries] = useState<string[]>([]);

  useEffect(() => setTyped(ticker), [ticker]);
  useEffect(() => {
    let gone = false;
    getIndustries()
      .then((d) => {
        if (!gone) setIndustries([...new Set(d.map((i) => i.industry).filter(Boolean) as string[])].sort());
      })
      .catch(() => undefined); // only the industry filter goes missing
    return () => {
      gone = true;
    };
  }, []);

  const news = useNews({
    mode: ticker ? 'ticker' : scope,
    ticker: ticker || undefined,
    industry: ticker ? undefined : industry || undefined,
    limit: 200,
  });
  const earnings = useEarnings(ticker || undefined);

  const analysts = useAnalystChanges(ticker || undefined);
  const positions = usePositions('OPEN');
  const held = useMemo(() => new Set((positions.data ?? []).map((p) => p.ticker)), [positions.data]);
  const top = useMemo(() => topStories(news.data ?? [], held), [news.data, held]);
  const feed = useMemo(() => (news.data ?? []).filter((n) => !top.includes(n)), [news.data, top]);
  const loud = useMemo(() => loudIds(feed, held), [feed, held]);

  const show = (next: { scope?: Scope; ticker?: string }) => {
    const q = new URLSearchParams();
    if (next.ticker) q.set('ticker', next.ticker);
    else if (next.scope && next.scope !== 'followed') q.set('scope', next.scope);
    setParams(q);
  };
  const onTicker = (t: string) => show({ ticker: t });

  const onlyHeld = !ticker && scope === 'held';
  const upcoming = useMemo(
    () => (earnings.data?.upcoming ?? []).filter((r) => !onlyHeld || r.held),
    [earnings.data, onlyHeld],
  );
  const reported = useMemo(
    () => (earnings.data?.reported ?? []).filter((r) => !onlyHeld || r.held),
    [earnings.data, onlyHeld],
  );

  const changes = useMemo(
    () => (analysts.data ?? []).filter((c) => !onlyHeld || c.held),
    [analysts.data, onlyHeld],
  );
  const whose = ticker || (onlyHeld ? 'Your open trades' : 'Names you follow');

  return (
    <div className="max-w-7xl mx-auto px-3 py-4 sm:px-4 sm:py-6 space-y-4 sm:space-y-6">
      <div className="space-y-3">
        <h1 className="text-2xl font-bold text-text-primary">News &amp; earnings</h1>
        <div className="flex flex-wrap items-center gap-2">
          <SegmentedControl<Scope | ''>
            options={SCOPES}
            value={ticker ? '' : scope}
            onChange={(k) => show({ scope: k as Scope })}
          />
          <form
            className="flex items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              show(typed ? { ticker: typed } : { scope });
            }}
          >
            <input
              aria-label="One stock"
              placeholder="One stock, e.g. AAPL"
              value={typed}
              maxLength={10}
              autoComplete="off"
              onChange={(e) => setTyped(e.target.value.trim().toUpperCase())}
              className="w-44 px-2.5 py-1.5 text-xs bg-page border border-border rounded text-text-primary focus:border-accent-500"
            />
            <button type="submit" className="btn-secondary" disabled={!typed || typed === ticker}>Show</button>
          </form>
          {ticker && (
            <Link to={`/signals?ticker=${encodeURIComponent(ticker)}`} className="text-xs text-accent-300 hover:text-accent-200">
              {ticker} signals and prices
            </Link>
          )}
        </div>
      </div>

      {/* Side by side from lg up; one at a time below, so neither buries the other */}
      <TabBar<Part>
        className="lg:hidden"
        tabs={[{ key: 'news', label: 'News' }, { key: 'analysts', label: 'Analysts' }, { key: 'earnings', label: 'Earnings' }]}
        active={part}
        onChange={setPart}
      />

      <div className={`${part === 'news' ? '' : 'hidden'} lg:block`}>
        <TopStories items={top} held={held} onTicker={onTicker} />
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4 sm:gap-6 items-start">
        <div className={`${part === 'news' ? 'hidden' : ''} lg:block lg:col-span-2 lg:order-2 space-y-4 sm:space-y-6`}>
          <section className={`${part === 'analysts' ? '' : 'hidden'} lg:block bg-card border border-border rounded-lg p-4`}>
            <h2 className="text-sm font-bold text-text-primary">Analyst changes</h2>
            <p className="text-[11px] text-text-secondary">{whose}, last 14 days, as published by the firms.</p>
            {analysts.error && !analysts.data ? (
              <ErrorBox message={analysts.error} />
            ) : analysts.loading && !analysts.data ? (
              <LoadingRow />
            ) : (
              <AnalystChanges key={`${scope}|${ticker}`} rows={changes} onTicker={onTicker} />
            )}
          </section>
          <div className={`${part === 'earnings' ? '' : 'hidden'} lg:block space-y-4 sm:space-y-6`}>
          {earnings.error && !earnings.data ? (
            <ErrorBox message={earnings.error} />
          ) : earnings.loading && !earnings.data ? (
            <LoadingRow />
          ) : (
            <>
              <section className="bg-card border border-border rounded-lg p-4">
                <h2 className="text-sm font-bold text-text-primary">Coming up</h2>
                <p className="text-[11px] text-text-secondary">
                  {whose}, next 30 days. New York dates, with the expected earnings per share.
                </p>
                <UpcomingReports rows={upcoming} onTicker={onTicker} />
              </section>
              <section className="bg-card border border-border rounded-lg p-4">
                <h2 className="text-sm font-bold text-text-primary">Just reported</h2>
                <p className="text-[11px] text-text-secondary">Last 14 days. Results are read at 07:00 and 17:00 New York time.</p>
                <PublishedReports rows={reported} onTicker={onTicker} />
              </section>
            </>
          )}
          </div>
        </div>

        <section className={`${part === 'news' ? '' : 'hidden'} lg:block lg:col-span-3 lg:order-1 bg-card border border-border rounded-lg p-4 space-y-3`}>
          <div>
            <h2 className="text-sm font-bold text-text-primary">{top.length > 0 ? 'More news' : 'News'}</h2>
            <p className="text-[11px] text-text-secondary">
              Big: upgrades, downgrades, results and strongly worded events, your open trades first. The number is the tone
              of the text, from -1 to +1; in our test it did not predict prices.
            </p>
          </div>
          {news.loading && !news.data ? (
            <LoadingRow />
          ) : news.error && !news.data ? (
            <ErrorBox message={news.error} />
          ) : (
            <NewsTimeline
              key={`${scope}|${ticker}`}
              items={feed}
              loud={loud}
              industries={ticker || industries.length === 0 ? undefined : industries}
              industry={industry}
              onIndustryChange={setIndustry}
              onTicker={onTicker}
              emptyText={top.length > 0 ? 'Nothing beyond the stories above' : ticker ? `No news stored for ${ticker}. News is collected for the names you follow.` : EMPTY[scope]}
            />
          )}
        </section>
      </div>
    </div>
  );
}
