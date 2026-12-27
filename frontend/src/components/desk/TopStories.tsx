import type { NewsItem } from '../../types';
import { formatRelativeTime } from '../../utils/format';
import { KindBadge } from './KindBadge';
import { TickerButton } from './TickerButton';
import { lookOf } from './newsKinds';
import { isFresh, namedTickers } from './newsPriority';

function toneText(score: number | null): string | null {
  if (score == null) return null;
  return Math.abs(score) < 0.3 ? 'neutral wording' : score > 0 ? 'positive wording' : 'negative wording';
}

interface Props {
  held: Set<string>;
  onTicker: (ticker: string) => void;
}

function Story({ item, lead, wide, held, onTicker }: Props & { item: NewsItem; lead: boolean; wide: boolean }) {
  const headline = `font-extrabold text-text-primary leading-tight ${lead ? 'text-2xl sm:text-3xl' : 'text-lg sm:text-xl'}`;
  const facts = [toneText(item.sentiment_score), item.source, item.published_at && formatRelativeTime(item.published_at)];
  return (
    <article
      className={`rounded-xl border-2 bg-gradient-to-br to-card shadow-lg p-4 flex flex-col gap-3 ${lookOf(item.kind).card} ${lead ? 'sm:p-6' : ''} ${wide ? 'md:col-span-2' : ''}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <KindBadge kind={item.kind} size="lg" />
        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded bg-orange-500 text-black text-xs font-extrabold uppercase tracking-wide">
          {isFresh(item) && <span className="w-1.5 h-1.5 rounded-full bg-black motion-safe:animate-pulse" aria-hidden="true" />}
          {isFresh(item) ? 'New, high impact' : 'High impact'}
        </span>
        {namedTickers(item).slice(0, 4).map((t) => (
          <TickerButton key={t} ticker={t} held={held.has(t)} onTicker={onTicker} big />
        ))}
      </div>
      {item.source_url ? (
        <a href={item.source_url} target="_blank" rel="noopener noreferrer" className={`${headline} hover:underline underline-offset-4`}>
          {item.headline}
        </a>
      ) : (
        <p className={headline}>{item.headline}</p>
      )}
      <p className="text-xs text-text-secondary mt-auto">{facts.filter(Boolean).join(' · ')}</p>
    </article>
  );
}

/** The biggest stories of the last three days; the first one is the largest. */
export default function TopStories({ items, ...rest }: Props & { items: NewsItem[] }) {
  if (items.length === 0) return null;
  return (
    <section aria-label="Top stories" className="grid grid-cols-1 md:grid-cols-2 gap-3 sm:gap-4">
      {items.map((item, i) => (
        <Story key={item.id} item={item} lead={i === 0} wide={i === 0 || items.length === 2} {...rest} />
      ))}
    </section>
  );
}
