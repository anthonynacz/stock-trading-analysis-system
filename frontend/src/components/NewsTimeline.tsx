import { memo, useState, useMemo } from 'react';
import { EmptyCard } from './ui/feedback';
import type { NewsItem, NewsKind } from '../types';
import { SENTIMENT_COLOR } from '../utils/theme';
import { KindBadge } from './desk/KindBadge';
import { KIND_LOOK, lookOf } from './desk/newsKinds';

interface NewsTimelineProps {
  items: NewsItem[];
  /** Makes the ticker badges buttons. */
  onTicker?: (ticker: string) => void;
  emptyText?: string;
  /** Rows shown bigger (components/desk/newsPriority.ts). */
  loud?: Set<number>;
  industries?: string[];
  industry?: string;
  onIndustryChange?: (industry: string) => void;
}

function formatTime(dateStr: string | null): string {
  if (!dateStr) return '';
  const d = new Date(dateStr);
  return d.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

const PAGE_SIZE = 15;

function NewsTimeline({
  items,
  onTicker,
  emptyText = 'No news available',
  loud,
  industries,
  industry,
  onIndustryChange,
}: NewsTimelineProps) {
  const [kindFilter, setKindFilter] = useState('');
  const [impactFilter, setImpactFilter] = useState('');
  const [page, setPage] = useState(0);

  const kinds = useMemo(() => {
    const present = new Set(items.map((n) => n.kind));
    return (Object.keys(KIND_LOOK) as NewsKind[]).filter((k) => present.has(k));
  }, [items]);

  const filtered = useMemo(() => {
    let result = items;
    if (kindFilter) result = result.filter((n) => n.kind === kindFilter);
    if (impactFilter) result = result.filter((n) => n.impact_level === impactFilter);
    // Non-mutating sorted copy: the API array is shared state held by useNews
    return result.map((n) => ({
      ...n,
      related_tickers: [...(n.related_tickers ?? [])]
        .sort((a, b) => b.relevance_score - a.relevance_score)
        .slice(0, 5),
    }));
  }, [items, kindFilter, impactFilter]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages - 1);

  const paged = filtered.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE);

  return (
    <div className="space-y-3">
      {/* Filters + Pagination */}
      <div className="flex items-center gap-2 flex-wrap">
        {industries && onIndustryChange && (
          <select
            value={industry ?? ''}
            onChange={(e) => { onIndustryChange(e.target.value); setPage(0); }}
            className="bg-card border border-border rounded px-2 py-1 text-xs text-text-primary focus:border-text-secondary"
          >
            <option value="">All industries</option>
            {industries.map((ind) => (
              <option key={ind} value={ind}>{ind}</option>
            ))}
          </select>
        )}
        <select
          value={kindFilter}
          aria-label="Category"
          onChange={(e) => { setKindFilter(e.target.value); setPage(0); }}
          className="bg-card border border-border rounded px-2 py-1 text-xs text-text-primary focus:border-text-secondary"
        >
          <option value="">All categories</option>
          {kinds.map((k) => (
            <option key={k} value={k}>{KIND_LOOK[k].label}</option>
          ))}
        </select>
        <select
          value={impactFilter}
          onChange={(e) => { setImpactFilter(e.target.value); setPage(0); }}
          className="bg-card border border-border rounded px-2 py-1 text-xs text-text-primary focus:border-text-secondary"
        >
          <option value="">All impact</option>
          <option value="HIGH">High</option>
          <option value="MEDIUM">Medium</option>
          <option value="LOW">Low</option>
        </select>
        {filtered.length > 0 && (
          <span className="text-[10px] text-text-secondary self-center">
            {filtered.length} article{filtered.length !== 1 ? 's' : ''}
          </span>
        )}
        {totalPages > 1 && (
          <div className="flex items-center gap-1 ml-auto">
            <button
              onClick={() => setPage(Math.max(0, safePage - 1))}
              disabled={safePage === 0}
              className="px-2 py-1 rounded text-xs text-text-secondary hover:text-text-primary hover:bg-border/60 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
            >
              Prev
            </button>
            <span className="text-xs text-text-secondary tabular-nums">
              {safePage + 1} / {totalPages}
            </span>
            <button
              onClick={() => setPage(Math.min(totalPages - 1, safePage + 1))}
              disabled={safePage === totalPages - 1}
              className="px-2 py-1 rounded text-xs text-text-secondary hover:text-text-primary hover:bg-border/60 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
            >
              Next
            </button>
          </div>
        )}
      </div>

      {/* Items */}
      {filtered.length === 0 ? (
        <EmptyCard>{emptyText}</EmptyCard>
      ) : (
        <div className="space-y-1">
          {paged.map((item) => {
            const big = loud?.has(item.id) ?? false;
            const text = `${big ? 'text-lg font-bold' : 'text-sm'} text-text-primary leading-snug`;
            return (
            <div
              key={item.id}
              className={`flex items-start gap-3 border-l-4 pl-3 ${lookOf(item.kind).edge} ${
                big ? 'pr-3 py-3 my-2 rounded-r-lg bg-gradient-to-r from-orange-500/20 to-transparent' : 'py-2'
              }`}
            >
              {/* Sentiment dot + score */}
              <div className="mt-1 w-12 flex-shrink-0 flex items-center gap-1.5">
                <div
                  className="w-2 h-2 rounded-full"
                  style={{
                    backgroundColor: item.sentiment_score != null
                      ? SENTIMENT_COLOR(item.sentiment_score)
                      : '#8b949e',
                  }}
                />
                {item.sentiment_score != null && (
                  <span
                    className="text-[10px] font-mono font-medium tabular-nums"
                    style={{ color: SENTIMENT_COLOR(item.sentiment_score) }}
                  >
                    {item.sentiment_score > 0 ? '+' : ''}{item.sentiment_score.toFixed(2)}
                  </span>
                )}
              </div>

              <div className="flex-1 min-w-0">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 mb-0.5">
                  <KindBadge kind={item.kind} size={big ? 'lg' : 'sm'} />
                  {big && (
                    <span className="px-2.5 py-1 rounded bg-orange-500 text-black text-xs font-extrabold uppercase tracking-wide whitespace-nowrap">
                      High impact
                    </span>
                  )}
                  {item.published_at && (
                    <span className="text-text-secondary text-[10px] whitespace-nowrap">
                      {formatTime(item.published_at)}
                    </span>
                  )}
                  {item.source && (
                    <span className="px-1.5 py-0.5 rounded bg-border text-text-secondary text-[10px] font-medium">
                      {item.source}
                    </span>
                  )}
                  {item.related_tickers?.length > 0 && (
                    <>
                      {item.related_tickers.map((r) => (
                        <button
                          key={r.ticker}
                          type="button"
                          onClick={() => onTicker?.(r.ticker)}
                          className="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-accent-900/30 text-accent-400 border border-accent-700/30 hover:bg-accent-800/50 transition-colors"
                          title={`Show only ${r.ticker}`}
                        >
                          {r.ticker}
                        </button>
                      ))}
                    </>
                  )}
                </div>
                {item.source_url ? (
                  <a
                    href={item.source_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className={`${text} hover:text-new-entrant transition-colors`}
                    onClick={(e) => e.stopPropagation()}
                  >
                    {item.headline}
                  </a>
                ) : (
                  <p className={text}>{item.headline}</p>
                )}
              </div>
            </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default memo(NewsTimeline);
