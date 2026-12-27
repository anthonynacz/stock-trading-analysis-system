import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { BRAND, DocTable, SectionHeading } from './shared';

const A = ({ to, children }: { to: string; children: ReactNode }) => (
  <Link to={to} className="text-accent-300 hover:text-accent-200 underline underline-offset-2">{children}</Link>
);

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="bg-card border border-border rounded-lg p-4">
      <h4 className="text-sm font-semibold text-text-primary mb-1.5">{title}</h4>
      <div className="text-xs text-text-secondary leading-relaxed space-y-1.5">{children}</div>
    </div>
  );
}

interface EntryRow {
  label: string;
  condition: string;
  meaning: string;
}

const ENTRY_ROWS: EntryRow[] = [
  { label: 'Pre-position', condition: 'Score 30 or more within 14 days before earnings, or 25 or more with a leading signal (several analyst changes, insider buying, unusual option positions)', meaning: 'An event is coming up.' },
  { label: 'Reactive', condition: 'Score 30 or more and the stock is up more than 3% today', meaning: 'Buying now chases the move.' },
  { label: 'Pullback', condition: 'Score 30 or more and the stock is down more than 3% today', meaning: 'The signals are positive but the price is falling.' },
  { label: 'Wait', condition: 'Score 15 to 29, or 30 or more without a move yet', meaning: 'Positive, nothing pressing.' },
  { label: 'Hold', condition: 'Score below 15', meaning: 'Mixed or weak signals.' },
  { label: 'Already moved', condition: 'More than 5% today in the direction of the signals', meaning: 'The label is lowered to Mixed.' },
];

export default function TradingGuideTab() {
  return (
    <div className="space-y-8">
      <div className="bg-amber-500/10 border border-amber-500/30 rounded-lg p-4">
        <h3 className="text-base font-semibold text-text-primary mb-1.5">What {BRAND} can and cannot do</h3>
        <p className="text-sm text-text-secondary leading-relaxed">
          {BRAND} gathers prices, news, earnings dates, analyst changes and option quotes in one place. It checks the cost
          and size of a trade you choose, reminds you of your exit, and keeps your score against an index fund. It has not
          shown that it can pick winning trades: <A to="/knowledge?tab=evidence">see the test results</A>. Nothing here is
          financial advice.
        </p>
      </div>

      <div>
        <SectionHeading size="lg" title="Using it day to day" />
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <Card title="1. Start on the home page">
            <p>Open trades that reached one of your limits come first, then your results against the index fund.</p>
          </Card>
          <Card title="2. Look things up">
            <p>
              <A to="/signals">Signals</A> sums up what fired for each watchlist stock. <A to="/research">Research</A> does the
              same for any other stock. <A to="/radar">Radar</A> shows what is moving now. These tell you what happened, not
              what comes next.
            </p>
          </Card>
          <Card title="3. Check before you buy">
            <p>
              Put your contract into <A to="/check">Check a trade</A>. If it breaks one of your rules, skip it or make it
              smaller. Use a limit order.
            </p>
          </Card>
          <Card title="4. Record it, and record the exit">
            <p>
              Save the premium you paid in <A to="/positions">Positions</A>. {BRAND} then checks the price every 5 minutes
              while the market is open and tells you when your limit is reached. It never sells for you.
            </p>
          </Card>
        </div>
      </div>

      <div>
        <SectionHeading
          size="lg"
          title="Money rules"
          blurb={<>You set these in <A to="/settings?pane=money">Settings</A>. The starting limits are proposals, not measured results.</>}
        />
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <Card title="Size by what you can lose">
            <p>An option can end worth nothing, so count the whole price as the loss. The starting limit is 2% of your whole account per trade.</p>
          </Card>
          <Card title="Refuse a wide gap">
            <p>Above 5% between the buy and sell price, the trade starts too far behind.</p>
          </Card>
          <Card title="Only money set aside for options">
            <p>No borrowed money, and no more than a few trades at once. Two trades on the same idea count as one big one.</p>
          </Card>
          <Card title="Decide where you stop">
            <p>Pick the amount at which new trades stop. The trade check then refuses new ones.</p>
          </Card>
        </div>
      </div>

      <div>
        <SectionHeading size="lg" title="What moves an option's price" />
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <Card title="The stock (delta)">
            <p>A delta of 0.50 means the option gains about $0.50 when the stock rises $1. Far-off strikes have a low delta and need a big move.</p>
          </Card>
          <Card title="Time (theta)">
            <p>Every day costs a little, and the last week costs the most.</p>
          </Card>
          <Card title="Expected movement (implied volatility)">
            <p>Options get dearer before known events and often drop right after them, even when the stock moves your way. The IV cost badge shows whether they are cheap or dear now.</p>
          </Card>
          <Card title="Speed of change (gamma)">
            <p>Close to expiry, small stock moves swing the option's price a lot, in both directions. A stop can be skipped past.</p>
          </Card>
        </div>
      </div>

      <div>
        <SectionHeading
          size="lg"
          title="Entry labels on Signals"
          blurb="They describe where the stock stands today. No entry label has been shown to improve results."
        />
        <DocTable<EntryRow>
          size="xs"
          rows={ENTRY_ROWS}
          rowKey={(r) => r.label}
          columns={[
            { key: 'label', header: 'Label', className: 'text-text-primary font-medium whitespace-nowrap' },
            { key: 'condition', header: 'When', className: 'text-text-secondary' },
            { key: 'meaning', header: 'Meaning', className: 'text-text-secondary' },
          ]}
        />
      </div>
    </div>
  );
}
