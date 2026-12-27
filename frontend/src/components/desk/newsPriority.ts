import type { NewsItem, NewsKind } from '../../types';

// Which headlines are shown big. The stored HIGH alone will not do: more than half of all articles carry it, some
// through a keyword inside another word. Display choices, not measured: nothing here says what a price will do.

const NAMED = 0.7; // the ticker is in the headline or summary (backend intraday_news.RELEVANCE_THRESHOLD)
const STRONG_WORDS = 0.6; // backend scoring.assign_impact_level
// Opinion pieces and routine filings, however strongly worded ("3 stocks for 2027")
const NEVER_LOUD = new Set<NewsKind>(['OTHER', 'ANALYST', 'INSIDER']);
const TOP_HOURS = 72; // over a weekend, Friday's news still counts
const TOP_COUNT = 3;
const LOUD_SHARE = 0.25;

const hoursOld = (item: NewsItem, now: number) =>
  item.published_at ? (now - new Date(item.published_at).getTime()) / 3_600_000 : Infinity;

export const isFresh = (item: NewsItem) => hoursOld(item, Date.now()) <= 3;

/** The names an article is really about, strongest first. */
export const namedTickers = (item: NewsItem) =>
  [...(item.related_tickers ?? [])]
    .filter((r) => r.relevance_score >= NAMED)
    .sort((a, b) => b.relevance_score - a.relevance_score)
    .map((r) => r.ticker);

/** 0 = never loud. Rating changes, results, and strongly worded company or market events; names you hold first. */
export function priority(item: NewsItem, held: Set<string>): number {
  if (NEVER_LOUD.has(item.kind)) return 0;
  const named = namedTickers(item);
  const market = item.kind === 'ECONOMY' || item.kind === 'GEOPOLITICAL';
  if (named.length === 0 && !market) return 0;
  const words = Math.abs(item.sentiment_score ?? 0);
  const rating = item.kind === 'UPGRADE' || item.kind === 'DOWNGRADE';
  const high = item.impact_level === 'HIGH' && (item.kind === 'EARNINGS' || words > STRONG_WORDS);
  if (!rating && !high) return 0;
  return 1 + (named.some((t) => held.has(t)) ? 2 : 0) + (rating ? 1 : item.kind === 'EARNINGS' ? 0.75 : 0) + words;
}

/** Up to three recent stories for the big cards, one per company, fresher ones ahead. */
export function topStories(items: NewsItem[], held: Set<string>, now = Date.now()): NewsItem[] {
  const ranked = items
    .map((item) => ({ item, p: priority(item, held), age: hoursOld(item, now) }))
    .filter((x) => x.p > 0 && x.age <= TOP_HOURS)
    .sort((a, b) => b.p - b.age / 24 - (a.p - a.age / 24));
  const seen = new Set<string>();
  const out: NewsItem[] = [];
  for (const { item } of ranked) {
    const named = namedTickers(item);
    const about = named.find((t) => held.has(t)) ?? named[0] ?? 'market';
    if (seen.has(about)) continue;
    seen.add(about);
    out.push(item);
    if (out.length === TOP_COUNT) break;
  }
  return out;
}

/** Ids of the feed rows shown louder: at most one in four. */
export function loudIds(items: NewsItem[], held: Set<string>): Set<number> {
  const ranked = items
    .map((item) => ({ id: item.id, p: priority(item, held) }))
    .filter((x) => x.p > 0)
    .sort((a, b) => b.p - a.p);
  return new Set(ranked.slice(0, Math.ceil(items.length * LOUD_SHARE)).map((x) => x.id));
}
