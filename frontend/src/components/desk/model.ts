import { DASH, fmtPrice } from '../../utils/format';

// Checked against the card colour for colour-blind readers (blue / orange, dark steps).
export const YOU_COLOR = '#338ced';
export const FUND_COLOR = '#e76624';

/** `+$45`, `-$1,234`, `$0`: whole dollars, sign first. */
export function dollars(v: number | null | undefined, digits = 0): string {
  if (v == null || Number.isNaN(v)) return DASH;
  const text = fmtPrice(Math.abs(v), digits);
  return Number(Math.abs(v).toFixed(digits)) === 0 ? text : `${v < 0 ? '-' : '+'}${text}`;
}

/** `4 Dec` from an ISO date, without shifting the day by the viewer's time zone. */
export function shortDay(iso: string): string {
  const [y, m, d] = iso.slice(0, 10).split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
}

/** `Tue 4 Jan`. */
export function weekDay(iso: string): string {
  const [y, m, d] = iso.slice(0, 10).split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' });
}

/** `in 3 days`, `tomorrow`, `today`. */
export const inDays = (n: number) => (n <= 0 ? 'today' : n === 1 ? 'tomorrow' : `in ${n} days`);

export const REPORT_TIME = { BMO: 'before the open', AMC: 'after the close' } as const;

export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

export function resultClass(v: number | null | undefined): string {
  if (v == null || Math.round(v) === 0) return 'text-text-primary';
  return v > 0 ? 'text-green-400' : 'text-red-400';
}
