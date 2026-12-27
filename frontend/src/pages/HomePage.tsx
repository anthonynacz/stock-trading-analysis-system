import { useMemo } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import BreakingNews from '../components/BreakingNews';
import EarningsSoon from '../components/desk/EarningsSoon';
import OpenTrades from '../components/desk/OpenTrades';
import OptionMoney from '../components/desk/OptionMoney';
import Scoreboard from '../components/desk/Scoreboard';
import { ErrorBox, LoadingRow } from '../components/ui/feedback';
import { TEST_RESULTS } from '../data/evidence';
import { useBreakingNews, usePositions, useScoreboard } from '../hooks/useEdgeFlow';
import { BRAND } from '../utils/theme';

/** Landing page: the owner's own trades and results first. Signals, radar and news live one click away. */
export default function HomePage() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const board = useScoreboard();
  const positions = usePositions('OPEN');
  const news = useBreakingNews(24, 30);
  const held = useMemo(
    () => (news.data ?? []).filter((i) => i.tickers.some((t) => t.held)).slice(0, 5),
    [news.data],
  );

  // Links sent before the signals page had its own address (Discord alerts, bookmarks).
  const ticker = params.get('ticker');
  if (ticker) return <Navigate to={`/signals?ticker=${encodeURIComponent(ticker)}`} replace />;

  return (
    <div className="max-w-7xl mx-auto px-3 py-4 sm:px-4 sm:py-6 space-y-4 sm:space-y-6">
      <section className="bg-card border border-border rounded-lg p-4 flex flex-col sm:flex-row sm:items-center gap-3">
        <div className="min-w-0">
          <h1 className="text-lg font-bold text-text-primary">No trade idea today</h1>
          <p className="text-sm text-text-secondary mt-0.5">
            None of the {TEST_RESULTS.length} ideas tested so far has beaten its costs and luck, so {BRAND} suggests no
            trades. When you have your own idea, check its cost and size first.
          </p>
        </div>
        <div className="flex gap-2 sm:ml-auto shrink-0">
          <Link to="/check" className="btn-primary px-4 py-2">Check a trade</Link>
          <Link to="/knowledge?tab=evidence" className="btn-secondary px-4 py-2">Test results</Link>
        </div>
      </section>

      <BreakingNews
        items={held}
        loading={news.loading}
        error={null}
        hours={24}
        strikes={false}
        onOpenDetail={(t) => navigate(`/signals?ticker=${encodeURIComponent(t)}`)}
      />

      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4 sm:gap-6 items-start">
        <div className="lg:col-span-2 lg:order-2 space-y-4 sm:space-y-6">
          {positions.loading && !positions.data ? (
            <LoadingRow />
          ) : positions.error && !positions.data ? (
            <ErrorBox message={positions.error} />
          ) : (
            <OpenTrades positions={positions.data ?? []} />
          )}
          <EarningsSoon />
          {board.data && <OptionMoney data={board.data} />}
        </div>
        <div className="lg:col-span-3 lg:order-1">
          {board.loading && !board.data ? (
            <LoadingRow />
          ) : board.error && !board.data ? (
            <ErrorBox message={board.error} />
          ) : (
            board.data && <Scoreboard data={board.data} />
          )}
        </div>
      </div>
    </div>
  );
}
