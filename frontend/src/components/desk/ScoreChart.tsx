import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import type { CurvePoint } from './deskApi';
import { FUND_COLOR, YOU_COLOR, dollars, shortDay } from './model';

const TICK = { fill: '#8b949e', fontSize: 10 };

interface TipProps {
  active?: boolean;
  label?: string;
  payload?: { payload: CurvePoint }[];
}

function Tip({ active, label, payload }: TipProps) {
  const p = active ? payload?.[0]?.payload : undefined;
  if (!p || !label) return null;
  return (
    <div className="bg-page border border-border rounded px-2.5 py-1.5 text-[11px] space-y-0.5">
      <div className="text-text-secondary">{shortDay(label)}</div>
      {([['Your trades', p.you, YOU_COLOR], ['S&P 500 fund', p.fund, FUND_COLOR]] as const).map(([name, v, color]) => (
        <div key={name} className="flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full" style={{ backgroundColor: color }} />
          <span className="text-text-secondary">{name}</span>
          <span className="ml-auto pl-3 font-mono text-text-primary">{dollars(v)}</span>
        </div>
      ))}
    </div>
  );
}

/** Running result of the closed trades beside the fund, by closing day. Own chunk: Recharts stays off the landing page. */
export default function ScoreChart({ curve }: { curve: CurvePoint[] }) {
  return (
    <ResponsiveContainer width="100%" height={190}>
      <LineChart data={curve} margin={{ top: 6, right: 8, bottom: 0, left: 0 }}>
        <CartesianGrid stroke="#21262d" vertical={false} />
        <XAxis dataKey="date" tick={TICK} tickLine={false} axisLine={{ stroke: '#21262d' }} tickFormatter={shortDay} minTickGap={48} />
        <YAxis tick={TICK} tickLine={false} axisLine={false} width={52} tickFormatter={(v: number) => dollars(v)} />
        <ReferenceLine y={0} stroke="#8b949e" strokeOpacity={0.5} />
        <Tooltip content={<Tip />} cursor={{ stroke: '#8b949e', strokeOpacity: 0.4 }} />
        <Line type="linear" dataKey="fund" stroke={FUND_COLOR} strokeWidth={2} dot={false} isAnimationActive={false} />
        <Line type="linear" dataKey="you" stroke={YOU_COLOR} strokeWidth={2} dot={false} isAnimationActive={false} />
      </LineChart>
    </ResponsiveContainer>
  );
}
