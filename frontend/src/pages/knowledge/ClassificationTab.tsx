import { ActionBadge } from '../../components/ui/badges';
import { DocTable } from './shared';

const THRESHOLDS = [
  { action: 'STRONG_BUY', range: '60 to 100', desc: 'Many bullish points added up' },
  { action: 'BUY', range: '30 to 59', desc: 'More bullish points than bearish' },
  { action: 'HOLD', range: '-15 to 29', desc: 'No clear lean either way' },
  { action: 'SELL', range: '-30 to -16', desc: 'More bearish points than bullish' },
  { action: 'STRONG_SELL', range: '-100 to -31', desc: 'Many bearish points added up' },
];
type Threshold = (typeof THRESHOLDS)[number];

export default function ClassificationTab() {
  return (
    <div className="space-y-6">
      <div className="bg-amber-500/10 border border-amber-500/30 rounded-lg p-4">
        <h3 className="text-base font-semibold text-text-primary mb-2">Does the score predict returns?</h3>
        <p className="text-xs text-text-secondary">
          Not in our test. Over 10,464 recommendations (late June to 24 December 2026), higher scores were not followed by
          better returns over the next 1, 5 or 20 trading days, compared with the other names of the same day. Strong buys
          trailed the average by 0.45% over 5 days and strong sells beat it by 0.64%, differences that may be chance, so
          the score should not be traded in reverse either. Read the label as a summary of which signals fired, not as a
          forecast. This is one six-month period, and it measured stock moves, not option results.
        </p>
      </div>
      <div>
        <h3 className="text-base font-semibold text-text-primary mb-2">Conviction Score Range</h3>
        <p className="text-xs text-text-secondary mb-4">
          Conviction scores range from -100 to +100. They are computed by stacking all applicable signals
          from the categories listed in the Signal Stacking tab. The final score determines the recommendation action.
          Repeated SELL/STRONG_SELL actions can remove a ticker from the watchlist — see Watchlist Scoring › Toxic Removal.
        </p>
        <DocTable<Threshold>
          rows={THRESHOLDS}
          rowKey={(t) => t.action}
          columns={[
            {
              key: 'action',
              header: 'Action',
              headerClass: 'w-40',
              render: (t) => <ActionBadge action={t.action} size="sm" className="inline-block" />,
            },
            { key: 'range', header: 'Score Range', align: 'center', headerClass: 'w-32', className: 'font-mono text-text-primary' },
            { key: 'desc', header: 'Description', className: 'text-text-secondary' },
          ]}
        />
      </div>
    </div>
  );
}
