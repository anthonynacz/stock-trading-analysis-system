// What was tested and what came out. Every number is recorded in backend/services/CLAUDE.md or backend/radar/CLAUDE.md:
// change it there first. Shown on the home page (count only) and in Knowledge › Test results.

export interface TestResult {
  idea: string;
  result: string;
  tested: string;
}

export const TEST_RESULTS: TestResult[] = [
  {
    idea: 'Signal score (positive / negative)',
    result: 'Higher scores were not followed by better returns. "Strongly positive" names trailed the others by 0.45% over 5 days.',
    tested: '10,464 readings, June to December 2026',
  },
  {
    idea: 'Contracts suggested with a signal',
    result: 'Lost 14.6% a trade on average after 10 trading days, before commissions. 30% made money.',
    tested: '1,398 trades, April to December 2026, bought and sold at quoted prices',
  },
  {
    idea: 'News tone',
    result: 'Right 49.5% of the time when it changed the order of two stocks: a coin flip.',
    tested: '16,081 same-day pairs, 2026',
  },
  {
    idea: 'Same-day trades (seven setups)',
    result: 'None passed.',
    tested: '6,323 signals over 69 days, only 607 with a usable option',
  },
  {
    idea: 'Monthly options (seven structures)',
    result: 'None passed. Calls averaged +5.3% a month, within the range of luck. Put spreads lost 26.3%.',
    tested: '6,468 stock-months, 2018 to 2026',
  },
  {
    idea: 'Buying after earnings reports',
    result: 'No group passed: -0.27% to +0.42% over 20 trading days.',
    tested: '12,558 reports, 2018 to 2025',
  },
  {
    idea: 'Slow trend and momentum rules on funds and stocks',
    result: 'None passed. The trend rule on the S&P 500 earned 9.3% a year with a worst fall of 25%, against 10.7% and 55% for just holding.',
    tested: 'Six monthly rules, funds since the 1990s',
  },
];
