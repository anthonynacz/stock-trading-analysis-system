import { useEffect, useState } from 'react';
import type { MoneyRules } from './deskApi';

type Key = Exclude<keyof MoneyRules, 'option_money_at'>;

interface FieldDef {
  key: Key;
  label: string;
  unit: '$' | '%' | '';
  hint: string;
  /** May be left empty (saved as null). */
  optional?: boolean;
  step?: number;
}

const FIELDS: FieldDef[] = [
  { key: 'account_size', label: 'Whole account', unit: '$', optional: true, hint: 'Shares, funds and cash together. Sets the limit per trade.' },
  { key: 'max_loss_pct', label: 'Most to lose on one trade', unit: '%', step: 0.5, hint: 'Of the whole account. An option can lose all you paid for it.' },
  { key: 'option_money', label: 'Money for options', unit: '$', optional: true, hint: 'Cash for options plus what your open options cost. Results of trades you close later are added to it.' },
  { key: 'stop_below', label: 'Stop new trades at', unit: '$', optional: true, hint: 'When your option money falls to this amount.' },
  { key: 'max_open', label: 'Option trades open at once', unit: '', step: 1, hint: 'Fewer is safer when they depend on the same thing.' },
  { key: 'max_gap_pct', label: 'Largest buy/sell gap', unit: '%', step: 0.5, hint: 'You lose this gap on every trade, whatever the stock does.' },
  { key: 'order_fee', label: 'Broker fee per order', unit: '$', step: 0.01, hint: 'Charged when you buy and again when you sell.' },
  { key: 'value_fee_pct', label: 'Other fee, share of the order', unit: '%', step: 0.01, hint: '7 basis points is 0.07%.' },
];

function Field({ def, value, onChange }: { def: FieldDef; value: number | null; onChange: (v: number | null) => void }) {
  // The typed text is kept apart from the number, so "0." and an emptied box can be typed through.
  const [text, setText] = useState(value == null ? '' : String(value));
  useEffect(() => {
    setText((t) => ((t.trim() === '' ? null : Number(t)) === value ? t : value == null ? '' : String(value)));
  }, [value]);
  const id = `money-${def.key}`;
  return (
    <div className="grid grid-cols-1 sm:grid-cols-[1fr_9rem] gap-x-4 gap-y-1 items-start">
      <div>
        <label htmlFor={id} className="text-sm text-text-primary">{def.label}</label>
        <p className="text-xs text-text-secondary" id={`${id}-hint`}>{def.hint}</p>
      </div>
      <div className="flex items-center gap-1.5">
        <span className="w-3 text-sm text-text-secondary">{def.unit === '$' ? '$' : ''}</span>
        <input
          id={id}
          type="number"
          min={0}
          step={def.step ?? 50}
          inputMode="decimal"
          aria-describedby={`${id}-hint`}
          value={text}
          placeholder={def.optional ? 'Not set' : undefined}
          onChange={(e) => {
            setText(e.target.value);
            if (e.target.value.trim() !== '') onChange(Number(e.target.value));
            else if (def.optional) onChange(null);
          }}
          onBlur={() => {
            if (text.trim() === '' && value != null) setText(String(value));
          }}
          className="w-full bg-page border border-border rounded px-2.5 py-1.5 text-sm font-mono text-text-primary focus:border-accent-500"
        />
        <span className="w-3 text-sm text-text-secondary">{def.unit === '%' ? '%' : ''}</span>
      </div>
    </div>
  );
}

export default function MoneyRulesPane({ rules, onChange }: { rules: MoneyRules; onChange: (r: MoneyRules) => void }) {
  return (
    <div>
      <h2 className="text-lg font-bold text-text-primary">Money rules</h2>
      <p className="text-xs text-text-secondary mb-5">
        Your own limits. The trade check and the scoreboard use them. The starting limits are proposals, not measured results.
      </p>
      <div className="space-y-5">
        {FIELDS.map((def) => (
          <Field key={def.key} def={def} value={rules[def.key]} onChange={(v) => onChange({ ...rules, [def.key]: v })} />
        ))}
      </div>
    </div>
  );
}
