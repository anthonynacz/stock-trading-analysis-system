interface Props {
  ticker: string;
  held: boolean;
  onTicker: (ticker: string) => void;
  /** Large, and says "you hold it" in words. */
  big?: boolean;
}

/** A ticker that filters the page to itself; amber when the user holds it. */
export function TickerButton({ ticker, held, onTicker, big = false }: Props) {
  return (
    <button
      type="button"
      onClick={() => onTicker(ticker)}
      title={`Show only ${ticker}${held ? ' (you hold it)' : ''}`}
      className={`rounded border whitespace-nowrap transition-colors ${big ? 'px-2 py-0.5 text-base font-extrabold' : 'px-1.5 py-px text-xs font-bold'} ${
        held
          ? 'bg-amber-900/40 text-amber-300 border-amber-500/40 hover:bg-amber-800/50'
          : 'bg-border/60 text-text-primary border-border hover:bg-border'
      }`}
    >
      {ticker}
      {big && held && <span className="ml-1.5 text-[11px] font-semibold">you hold it</span>}
    </button>
  );
}
