import type { RadarFastQuotes, RadarLiveRow, RadarMover } from '../../types';

/**
 * The fast price overlay (GET /api/radar `fast_quotes`, backend radar/live.py): fresher prices between scans,
 * for display only. Verdicts, exit gauges and filters keep reading the scan's values; only the shown numbers
 * (price, today, since entry, 2 / 4 MIN) and the Movers ranking use these.
 */
export type LiveRows = Record<string, RadarLiveRow>;

export const liveRows = (fq: RadarFastQuotes | null | undefined): LiveRows => fq?.rows ?? {};

/** Fresh value when the overlay has one, else the scan's. */
export const fresher = (v: number | null | undefined, scan: number | null | undefined): number | null =>
  v ?? scan ?? null;

export const MOVE_2M_HINT =
  'Move over about the last 2 minutes (against a price 1¼ to 2¾ minutes old), from the fast price refresh between ' +
  'scans. Display only: entries and exits are decided by the 5-minute scan. A dash: no price that old yet.';
export const MOVE_4M_HINT =
  'Move over about the last 4 minutes (against a price 3 to 5 minutes old), from the fast price refresh between ' +
  'scans. Display only: entries and exits are decided by the 5-minute scan. A dash: no price that old yet.';

/** Movers with today's move and price from the overlay (the list then re-ranks on them); multi-day moves stay. */
export function liveMovers(movers: RadarMover[] | null, rows: LiveRows): RadarMover[] | null {
  if (!movers) return movers;
  return movers.map((m) => {
    const r = rows[m.ticker];
    return r && r.chg_day_pct !== null ? { ...m, price: r.price, change_pct: r.chg_day_pct } : m;
  });
}
