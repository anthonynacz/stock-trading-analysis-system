import type { Position, QuoteSourceTag } from '../../types';
import { CACHED_NOTE, QuoteDelay } from '../radar/OptionInfo';
import { fmtEt, fmtEtDay, toMs } from '../radar/clock';

/** `14:32 ET` today, `Wed, Dec 2, 16:00 ET` on another day. */
function when(t: number): string {
  return new Date(t).toDateString() === new Date().toDateString() ? fmtEt(t) : fmtEtDay(t);
}

/**
 * Where an on-demand option result's quotes came from (backend utils/marketdata_options.py): "real-time" for a
 * current live MarketData read, "MarketData" (read time only) for a cached one, otherwise the radar's QuoteDelay wording ("delayed ~15 min" when Yahoo answered while
 * MarketData is on, "quotes N min old" / "last session quotes" for an old MarketData chain). Nothing for a plain
 * Yahoo answer without a MarketData token, as on the radar.
 */
export function QuoteSource({ tag }: { tag: QuoteSourceTag | null | undefined }) {
  if (!tag) return null;
  if (tag.source === 'marketdata' && !tag.delayed && tag.mode === 'cached') {
    // A cached answer's `updated` may be the time it was served: claim the read time only.
    const read = toMs(tag.read_at ?? null);
    return (
      <span
        className="px-1.5 py-px rounded border border-emerald-500/40 bg-emerald-500/10 text-emerald-300 text-[10px] font-semibold cursor-help whitespace-nowrap"
        title={`Option quotes from MarketData's cache${read !== null ? `, read ${when(read)}` : ''}. ${CACHED_NOTE}`}
      >
        MarketData
      </span>
    );
  }
  if (tag.source === 'marketdata' && !tag.delayed) {
    const at = toMs(tag.as_of);
    return (
      <span
        className="px-1.5 py-px rounded border border-emerald-500/40 bg-emerald-500/10 text-emerald-300 text-[10px] font-semibold cursor-help whitespace-nowrap"
        title={`Option quotes from MarketData, real-time${at !== null ? ` (as of ${when(at)})` : ''}.`}
      >
        real-time
      </span>
    );
  }
  return (
    <span className="text-[10px]">
      <QuoteDelay o={tag} />
    </span>
  );
}

/** "mid, as of 14:32 ET · MarketData" / "last trade · Yahoo (delayed)" / "manual price" for an option position. */
export function positionMarkText(p: Pick<Position, 'price_source' | 'price_basis' | 'price_as_of'>): string | null {
  if (!p.price_source) return null;
  if (p.price_source === 'manual') return 'manual price';
  const at = toMs(p.price_as_of ?? null);
  if (p.price_source === 'marketdata') {
    const basis = p.price_basis === 'mid' ? 'mid' : 'last trade';
    return `${basis}${at !== null ? `, as of ${when(at)}` : ''} · MarketData`;
  }
  return `last trade${at !== null ? `, refreshed ${when(at)}` : ''} · Yahoo (delayed)`;
}

export function PositionMark({ position }: { position: Position }) {
  const text = positionMarkText(position);
  if (!text) return null;
  const title =
    position.price_source === 'marketdata'
      ? position.price_basis === 'mid'
        ? 'Marked at the midpoint of the contract’s bid and ask (MarketData, real-time).'
        : 'MarketData had no usable two-sided quote: marked at the last trade.'
      : position.price_source === 'yahoo'
        ? 'Marked at Yahoo’s last trade, about 15 minutes delayed; on a thin contract it can be hours old.'
        : 'Price entered by hand.';
  return (
    <span className="text-[10px] text-text-secondary cursor-help" title={title}>
      {text}
    </span>
  );
}
