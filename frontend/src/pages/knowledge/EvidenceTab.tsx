import { TEST_RESULTS, type TestResult } from '../../data/evidence';
import { DocTable, SectionHeading } from './shared';

export default function EvidenceTab() {
  return (
    <div className="space-y-6">
      <div>
        <SectionHeading
          size="lg"
          title="What was tested, and what came out"
          blurb="An idea passes only when it beats its costs by more than luck explains. The rules were written down before each result was seen. So far nothing has passed."
        />
        <DocTable<TestResult>
          rows={TEST_RESULTS}
          rowKey={(r) => r.idea}
          rowClassName="align-top"
          columns={[
            { key: 'idea', header: 'Idea', headerClass: 'w-1/4', className: 'text-text-primary font-medium' },
            { key: 'result', header: 'Result', className: 'text-text-secondary' },
            { key: 'tested', header: 'Tested on', headerClass: 'w-1/4', className: 'text-text-secondary', hideMd: true },
          ]}
        />
      </div>
      <div>
        <SectionHeading title="Why the buy/sell gap matters so much" />
        <p className="text-sm text-text-secondary leading-relaxed">
          You buy an option at the higher price and sell it at the lower one. Across 203 stocks the usual gap was 14% of
          the option's price: about $140 on a $1,000 trade, lost before the stock moves. That is why the trade check starts
          with it.
        </p>
      </div>
      <div>
        <SectionHeading title="Still being tested" />
        <p className="text-sm text-text-secondary leading-relaxed">
          A second version of the score, built on unusual news, options flow and short interest, runs on new days since 28
          December 2026. Its first reading is due in April 2027. Until then it is not shown as a reason to trade.
        </p>
      </div>
    </div>
  );
}
