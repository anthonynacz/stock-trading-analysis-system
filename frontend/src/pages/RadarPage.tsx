import { useEffect, useState } from 'react';
import type { RadarCounts } from '../types';
import { useRadar } from '../hooks/useEdgeFlow';
import { LoadingRow } from '../components/ui/feedback';
import { SegmentedControl, type SegmentOption } from '../components/ui/SegmentedControl';
import {
  TICK_MS,
  fmtDayLabel,
  fmtEt,
  fmtEtDay,
  freshness,
  isLive,
  isRadarSnapshot,
  listsDay,
  radarClock,
  toMs,
} from '../components/radar/clock';
import { RADAR_SORTS, memberKey, sortMembers, type RadarFilter, type RadarSort } from '../components/radar/model';
import { failReason, readFilters, type OptionFilters } from '../components/radar/optionFilters';
import OptionFilterBar from '../components/radar/OptionFilterBar';
import ScanNowButton, { requestActive } from '../components/radar/ScanNowButton';
import SensitivityPanel from '../components/radar/SensitivityPanel';
import { exitRulesFrom } from '../components/radar/exitRules';
import RadarHistory from '../components/radar/RadarHistory';
import { useNow } from '../components/radar/useNow';
import RadarMemberList from '../components/radar/RadarMemberList';
import { RadarContextBanners, RadarScanBanner, RadarStatusBar } from '../components/radar/RadarStatus';
import { RadarEmpty, RadarExitList, RadarHeatingList, RadarSection, RadarTrendingList } from '../components/radar/RadarLists';
import { RadarDisclaimer, RadarHowItWorks, RadarScannerHealth } from '../components/radar/RadarAbout';
import { liveMovers, liveRows } from '../components/radar/live';
import MoversView, { type MoversMode } from '../components/radar/MoversView';
import { readMoverFilters, readMoverSort, type MoverFilters, type MoverSort } from '../components/radar/movers';

const VIEW_KEY = 'vela.radar_view';

const FILTER_OPTIONS: SegmentOption<RadarFilter>[] = [
  { key: 'all', label: 'All' },
  { key: 'up', label: '▲ Up', title: 'Stocks racing up' },
  { key: 'down', label: '▼ Down', title: 'Stocks racing down' },
];

type RadarTab = 'radar' | 'movers';

const TAB_OPTIONS: SegmentOption<RadarTab>[] = [
  { key: 'radar', label: '📡 Momentum radar', title: 'Stocks racing now, measured against the market and their own volatility' },
  { key: 'movers', label: '% Movers', title: "The day's largest plain percentage moves, ordered by option liquidity" },
];

interface RadarView {
  /** Which view of the page is shown. */
  tab: RadarTab;
  /** The Movers view: stock filters, sort and its own option filters. */
  mv: MoverFilters;
  mvSort: MoverSort;
  optMovers: OptionFilters;
  f: RadarFilter;
  sort: RadarSort;
  opt: OptionFilters;
  /** The Trending today list's own option filters (they start as a copy of the radar's). */
  optTrend: OptionFilters;
}

/** Direction filter, sort and option filters, remembered per browser (`localStorage["vela.radar_view"]`). */
function readView(): RadarView {
  const view: RadarView = {
    tab: 'radar',
    mv: readMoverFilters(null),
    mvSort: readMoverSort(null),
    optMovers: readFilters(null),
    f: 'all',
    sort: 'intensity',
    opt: readFilters(null),
    optTrend: readFilters(null),
  };
  try {
    const v = JSON.parse(localStorage.getItem(VIEW_KEY) ?? 'null') as Partial<RadarView> | null;
    view.opt = readFilters(v?.opt);
    view.optTrend = readFilters(v?.optTrend ?? v?.opt);
    view.optMovers = readFilters(v?.optMovers);
    view.mv = readMoverFilters(v?.mv);
    view.mvSort = readMoverSort(v?.mvSort);
    if (v?.tab === 'movers') view.tab = 'movers';
    if (v && FILTER_OPTIONS.some((o) => o.key === v.f)) view.f = v.f as RadarFilter;
    if (v && RADAR_SORTS.some((o) => o.key === v.sort)) view.sort = v.sort as RadarSort;
  } catch {
    // Corrupt or blocked storage: keep the defaults.
  }
  return view;
}

/** "N hidden by the option filters: A (why), B (why)… and 12 more" with a show-faded toggle; long lists fold. */
function HiddenLine({
  hidden,
  shown,
  onToggle,
}: {
  hidden: Map<string, { ticker: string; why: string }>;
  shown: boolean;
  onToggle: () => void;
}) {
  const [all, setAll] = useState(false);
  const MAX = 8;
  const items = [...hidden.values()];
  const listed = all ? items : items.slice(0, MAX);
  return (
    <p className="text-xs text-sky-200/90 leading-snug mb-2 rounded border border-sky-500/20 bg-sky-500/5 px-2 py-1">
      {hidden.size} hidden by the option filters: {listed.map((h) => `${h.ticker} (${h.why})`).join(', ')}
      {items.length > MAX && (
        <>
          {all ? '' : '…'}{' '}
          <button type="button" onClick={() => setAll((x) => !x)} className="text-sky-300 hover:text-sky-100 underline-offset-2 hover:underline">
            {all ? 'fewer' : `and ${items.length - MAX} more`}
          </button>
        </>
      )}
      .{' '}
      <button type="button" onClick={onToggle} className="font-semibold text-sky-300 hover:text-sky-100 underline-offset-2 hover:underline">
        {shown ? 'Hide them' : 'Show them faded'}
      </button>
    </p>
  );
}

/**
 * Momentum Radar: US stocks racing up or down right now, from the 5-minute
 * scanner (backend/radar). The snapshot only describes the session it was
 * written in, so everything "live" (members, warming up, banners) is gated on
 * the client's ET market clock; exits and day counts carry over until the next
 * session's first scan.
 */
export default function RadarPage() {
  const radar = useRadar();
  const now = useNow(15_000, radar.data);
  const [view, setView] = useState<RadarView>(readView);
  const [showHidden, setShowHidden] = useState(false);
  const [allTrending, setAllTrending] = useState(false);
  const [showHiddenTrending, setShowHiddenTrending] = useState(false);
  /** Movers view: null follows the clock (the newer of the two lists), else the user's pick for this visit. */
  const [moversMode, setMoversMode] = useState<MoversMode | null>(null);
  useEffect(() => {
    try {
      localStorage.setItem(VIEW_KEY, JSON.stringify(view));
    } catch {
      // Storage unavailable (private mode): the view just isn't remembered.
    }
  }, [view]);

  const st = isRadarSnapshot(radar.data) ? radar.data : null;
  const scanRequest = st ? st.scan_request : radar.data?.scan_request;
  const rules = exitRulesFrom(st?.sensitivity);
  const notPublished = radar.data !== null && st === null;
  const loading = radar.loading && !radar.data;
  const c = radarClock(now, st);
  const f = freshness(c, st);
  const live = isLive(c, st);

  // Leftovers of a scan that stopped early (or of yesterday) are not on the radar now.
  const all = live ? st.members ?? [] : [];
  const options = st?.options;
  const inDir = sortMembers(
    all.filter((m) => view.f === 'all' || m.direction === view.f),
    view.sort,
  );
  // Option filters: hidden names are listed by reason and can be shown faded.
  const hidden = new Map<string, { ticker: string; why: string }>();
  for (const m of inDir) {
    const why = failReason(view.opt, options?.[m.ticker], m.last_price, m.direction);
    if (why) hidden.set(memberKey(m), { ticker: m.ticker, why });
  }
  const members = showHidden ? inDir : inDir.filter((m) => !hidden.has(memberKey(m)));
  const dimmed = showHidden ? new Set(hidden.keys()) : undefined;
  const heatingAll = live ? st.heating ?? [] : [];
  const heating = heatingAll.filter(
    (h) => (view.f === 'all' || h.direction === view.f) && !failReason(view.opt, options?.[h.ticker], h.price, h.direction),
  );
  const heatingHidden = heatingAll.length - heating.length;
  const exits = st?.recent_exits ?? [];
  // Trending names stay listed until the next session's first scan (like exits). Busy days list dozens: show the
  // strongest active names first (largest day move for the stock, in its own daily volatility), then the rest.
  const trending = st?.trending ?? [];
  const TRENDING_SHOWN = 12;
  // The list's own option filters (its filter bar): hidden names are listed by reason and can be shown faded.
  const trendingHidden = new Map<string, { ticker: string; why: string }>();
  const trendingInDir = trending.filter((t) => view.f === 'all' || t.direction === view.f);
  for (const t of trendingInDir) {
    const why = failReason(view.optTrend, options?.[t.ticker], t.price, t.direction);
    if (why) trendingHidden.set(`${t.ticker}|${t.flagged_at}`, { ticker: t.ticker, why });
  }
  const trendingVisible = trendingInDir
    .filter((t) => showHiddenTrending || !trendingHidden.has(`${t.ticker}|${t.flagged_at}`))
    .sort((a, b) => Number(b.active) - Number(a.active) || Math.abs(b.zday ?? 0) - Math.abs(a.zday ?? 0));
  const trendingDimmed = showHiddenTrending ? new Set(trendingHidden.keys()) : undefined;

  // Movers view: the last scan's plain percentage moves stay listed until the next session's first scan.
  // Today's move and price from the fast price overlay between scans (display only); the list re-ranks on them.
  const fast = liveRows(c.scanning ? st?.fast_quotes : null);
  const fastAt = toMs(st?.fast_quotes?.at);
  const movers = liveMovers(st?.movers ?? null, fast);
  const moversAt = toMs(st?.movers_as_of);
  const moversNote =
    "The day's largest plain percentage moves since yesterday's close among the scanned stocks: no market adjustment, " +
    'no volatility scaling. Ordered by option liquidity (calls for stocks that are up, puts for stocks that are down), ' +
    'then by dollars traded today. A list to browse, not a signal: nothing here says a move will continue.' +
    (moversAt !== null ? ` Prices as of ${live ? fmtEt(moversAt) : fmtEtDay(moversAt)}.` : '') +
    (Object.keys(fast).length && fastAt !== null
      ? ` Today's moves refreshed at ${fmtEt(fastAt)} between scans; multi-day moves and setups update with each scan.`
      : '');
  const moversEmpty = c.scanning
    ? 'No stock has moved 2% or more yet, or the first scan of the day has not run.'
    : 'No movers to show. The list fills with the first scan of the next session.';
  const onRadar = new Set(all.map((m) => m.ticker));
  // Pre-market / after-hours movers (radar/extended.py). Shown by default while they are newer than the last
  // regular-session scan, i.e. from the close until the next session's first scan.
  const ext = st?.extended && st.extended.movers ? st.extended : null;
  const extAt = toMs(ext?.as_of);
  const extLabel = ext ? (ext.phase === 'pre' ? 'Pre-market' : 'After hours') : null;
  const extNewer = extAt !== null && extAt > (moversAt ?? 0);
  const mode: MoversMode = ext ? moversMode ?? (extNewer ? 'extended' : 'regular') : 'regular';
  const extNote = ext
    ? `${extLabel} moves: each stock's last extended-hours trade against its close of ${fmtDayLabel(ext.ref_day)}, ` +
      'among the radar stocks and other US stocks above $2B. Ordered by option liquidity as of the last regular session, ' +
      'then by dollars traded in extended hours. A list to browse, not a signal.' +
      (extAt !== null ? ` Prices as of ${fmtEtDay(extAt)}; refreshed every 10 minutes from 4:00 AM to the open and from the close to 8:00 PM ET.` : '') +
      (ext.status === 'degraded' ? ' Some prices could not be read: the list may be incomplete.' : '')
    : '';

  const summary: string[] = [];
  const day = st ? listsDay(st) : null;
  if (st) {
    const scan = st.status !== 'closed';
    const k: Partial<RadarCounts> = st.counts ?? {};
    const tick = toMs(st.tick_id);
    if (scan && !live && tick !== null) summary.push(`As of the scan of ${fmtEtDay(tick)}`);
    if (scan && k.universe) summary.push(live ? `Checking ${k.universe} stocks` : `${k.universe} stocks checked`);
    if (day && k.entered_today != null && k.exited_today != null) {
      summary.push(
        `${k.entered_today} entered and ${k.exited_today} dropped off ${day === c.today ? 'today' : `on ${fmtDayLabel(day)}`}`,
      );
    }
  }

  const resumes = c.upcoming
    ? c.upcoming.date === c.today
      ? `today at ${fmtEt(c.upcoming.open + TICK_MS)}`
      : `on ${fmtEtDay(c.upcoming.open + TICK_MS)}`
    : null;
  const membersEmpty = all.length
    ? 'Nothing racing in this direction right now.'
    : c.scanning
      ? 'Nothing is racing right now. Stocks appear here within a few minutes of taking off.'
      : `The radar is empty outside market hours.${resumes ? ` It starts again ${resumes}.` : ''}`;
  const nothingYet = radar.error || notPublished ? 'Nothing to show yet.' : null;

  return (
    <div className="min-h-screen bg-page text-text-primary">
      <div className="max-w-6xl mx-auto px-3 py-4 sm:px-4 sm:py-6 space-y-3 sm:space-y-4">
        <header>
          <h1 className="text-xl sm:text-2xl font-bold mb-1">
            <span aria-hidden="true">📡</span> Momentum Radar
          </h1>
          <p className="text-sm text-text-secondary max-w-3xl">
            US stocks racing up or down right now. The radar checks about 550 stocks every 5 minutes while the market
            is open, and a stock stays on it until its move is over.
          </p>
          <div className="mt-3">
            <SegmentedControl
              options={TAB_OPTIONS}
              value={view.tab}
              onChange={(tab) => setView((v) => ({ ...v, tab }))}
            />
          </div>
        </header>

        <RadarStatusBar c={c} st={st} f={f} />
        <ScanNowButton
          request={scanRequest}
          canScan={c.scanning}
          closedHint={`The radar scans only while the market is open${resumes ? `; it starts again ${resumes}` : ''}.`}
          refetch={radar.refetch}
        />
        {view.tab === 'radar' && (
          <SensitivityPanel applied={st?.sensitivity} busy={requestActive(scanRequest, now)} onApplied={radar.refetch} />
        )}
        <RadarScanBanner c={c} st={st} f={f} error={radar.error} notPublished={notPublished} />
        {view.tab === 'movers' && (
          <MoversView
            movers={mode === 'extended' && ext ? ext.movers : movers}
            mode={mode}
            onMode={setMoversMode}
            extendedLabel={extLabel}
            options={options}
            loading={loading}
            emptyText={nothingYet ?? (mode === 'extended' ? 'No stock has moved 2% or more in extended hours.' : moversEmpty)}
            note={mode === 'extended' ? extNote : moversNote}
            onRadar={onRadar}
            now={now}
            filters={view.mv}
            onFilters={(mv) => setView((v) => ({ ...v, mv }))}
            sort={view.mvSort}
            onSort={(mvSort) => setView((v) => ({ ...v, mvSort }))}
            opt={view.optMovers}
            onOpt={(optMovers) => setView((v) => ({ ...v, optMovers }))}
          />
        )}
        {view.tab === 'radar' && (
          <>
        {live && <RadarContextBanners st={st} />}

        <RadarSection
          id="radar-members"
          title="On the radar"
          count={st ? all.length : null}
          note={summary.length ? summary.join(' · ') : null}
          tools={
            <div className="flex items-center gap-2 flex-wrap w-full sm:w-auto">
              <SegmentedControl
                variant="joined"
                options={FILTER_OPTIONS}
                value={view.f}
                onChange={(fKey) => setView((v) => ({ ...v, f: fKey }))}
              />
              <select
                aria-label="Sort by"
                value={view.sort}
                onChange={(e) => setView((v) => ({ ...v, sort: e.target.value as RadarSort }))}
                className="bg-card border border-border rounded px-2 py-1.5 text-xs text-text-primary focus:border-text-secondary"
              >
                {RADAR_SORTS.map((s) => (
                  <option key={s.key} value={s.key}>
                    {s.label}
                  </option>
                ))}
              </select>
            </div>
          }
        >
          <div className="mb-2">
            <OptionFilterBar
              value={view.opt}
              onChange={(opt) => setView((v) => ({ ...v, opt }))}
              onCallPreset={() => setView((v) => ({ ...v, f: 'up' }))}
            />
          </div>
          {hidden.size > 0 && <HiddenLine hidden={hidden} shown={showHidden} onToggle={() => setShowHidden((x) => !x)} />}
          {loading ? (
            <LoadingRow />
          ) : !st ? (
            <RadarEmpty>{nothingYet ?? membersEmpty}</RadarEmpty>
          ) : members.length === 0 ? (
            <RadarEmpty>{hidden.size ? 'Every stock on the radar is hidden by the option filters.' : membersEmpty}</RadarEmpty>
          ) : (
            <RadarMemberList
              members={members}
              tickId={st.tick_id}
              options={options}
              dimmed={dimmed}
              rules={rules}
              now={now}
              live={fast}
            />
          )}
        </RadarSection>

        <RadarSection
          id="radar-heating"
          title="Warming up"
          count={st ? heating.length : null}
          note={`Passed the entry checks on the last 5-minute bar and wait for one more bar to confirm. Not on the radar yet.${
            heatingHidden ? ` ${heatingHidden} hidden by the direction or option filters.` : ''
          }`}
        >
          {loading ? (
            <LoadingRow py="py-4" />
          ) : !st ? (
            <RadarEmpty>{nothingYet ?? 'No stocks warming up right now.'}</RadarEmpty>
          ) : heating.length === 0 ? (
            <RadarEmpty>No stocks warming up right now.</RadarEmpty>
          ) : (
            <RadarHeatingList items={heating} options={options} now={now} live={fast} />
          )}
        </RadarSection>

        <RadarSection
          id="radar-trending"
          title="Trending today"
          count={st ? trending.filter((t) => t.active).length : null}
          note="Stocks grinding one way since the open on heavy volume, flagged from 09:50 to 13:30 ET; a name drops off after four closes on the wrong side of VWAP. A watchlist, not a signal: in backtests about half kept going to the close, and since late September they lost on average. Often listed long before the radar enters, or for names the radar never takes."
        >
          <div className="mb-2">
            <OptionFilterBar value={view.optTrend} onChange={(optTrend) => setView((v) => ({ ...v, optTrend }))} />
          </div>
          {trendingHidden.size > 0 && (
            <HiddenLine hidden={trendingHidden} shown={showHiddenTrending} onToggle={() => setShowHiddenTrending((x) => !x)} />
          )}
          {loading ? (
            <LoadingRow py="py-4" />
          ) : !st ? (
            <RadarEmpty>{nothingYet ?? 'Nothing trending yet.'}</RadarEmpty>
          ) : trending.length === 0 ? (
            <RadarEmpty>{c.scanning ? 'Nothing trending yet today. Names can appear from 09:50 ET.' : 'Nothing trended this session.'}</RadarEmpty>
          ) : trendingVisible.length === 0 ? (
            <RadarEmpty>
              {trendingHidden.size ? 'Every trending stock is hidden by the option filters.' : 'No trending stocks in this direction.'}
            </RadarEmpty>
          ) : (
            <>
              <RadarTrendingList
                items={allTrending ? trendingVisible : trendingVisible.slice(0, TRENDING_SHOWN)}
                options={options}
                now={now}
                dimmed={trendingDimmed}
                live={fast}
              />
              {trendingVisible.length > TRENDING_SHOWN && (
                <button
                  type="button"
                  onClick={() => setAllTrending((x) => !x)}
                  className="mt-2 text-xs font-semibold text-accent-300 hover:text-accent-200"
                >
                  {allTrending ? 'Show the strongest 12' : `Show all ${trendingVisible.length} (strongest ${TRENDING_SHOWN} shown)`}
                </button>
              )}
            </>
          )}
        </RadarSection>

        <RadarSection
          id="radar-exits"
          title="Recently dropped off"
          count={st ? exits.length : null}
          note={
            st && exits.length > 0 && day !== c.today
              ? day
                ? `From the session of ${fmtDayLabel(day)}.`
                : 'From the last session.'
              : null
          }
        >
          {loading ? (
            <LoadingRow py="py-4" />
          ) : !st ? (
            <RadarEmpty>{nothingYet ?? 'Nothing has dropped off this session.'}</RadarEmpty>
          ) : exits.length === 0 ? (
            <RadarEmpty>Nothing has dropped off this session.</RadarEmpty>
          ) : (
            <RadarExitList items={exits} rules={rules} options={options} />
          )}
        </RadarSection>

        <RadarHistory rules={rules} />

        <RadarHowItWorks />
          </>
        )}
        {st && <RadarScannerHealth st={st} />}
        <RadarDisclaimer />
      </div>
    </div>
  );
}
