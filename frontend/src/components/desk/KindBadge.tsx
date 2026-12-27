import type { NewsKind } from '../../types';
import { KIND_LOOK, lookOf } from './newsKinds';

const SIZE = { sm: 'px-1.5 py-px text-[10px]', lg: 'px-2.5 py-1 text-xs' } as const;

/** What a headline is about. Nothing for a headline that fits no category. */
export function KindBadge({ kind, size = 'sm' }: { kind: NewsKind; size?: keyof typeof SIZE }) {
  const look = lookOf(kind);
  if (look === KIND_LOOK.OTHER) return null;
  return (
    <span className={`inline-flex items-center gap-1 rounded border font-extrabold uppercase tracking-wide whitespace-nowrap ${SIZE[size]} ${look.badge}`}>
      <span aria-hidden="true">{look.mark}</span>
      {look.label}
    </span>
  );
}
