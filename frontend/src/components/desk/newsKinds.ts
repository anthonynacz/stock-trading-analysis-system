import type { NewsKind } from '../../types';

export interface KindLook {
  label: string;
  /** A shape beside the colour, so a kind is never told by colour alone. */
  mark: string;
  badge: string;
  /** Left edge of a feed row. */
  edge: string;
  /** Border, tint and glow of a big card. */
  card: string;
}

// Solid badges = a rating changed or results are out; outlined = the rest. Literal class strings (Tailwind purge).
// Orange means high impact and amber means "you hold it", so no kind uses them.
export const KIND_LOOK: Record<NewsKind, KindLook> = {
  UPGRADE: {
    label: 'Upgrade', mark: '▲', badge: 'bg-emerald-500 text-black border-emerald-400', edge: 'border-l-emerald-500',
    card: 'border-emerald-400/70 from-emerald-500/35 via-emerald-900/20 shadow-emerald-500/25',
  },
  DOWNGRADE: {
    label: 'Downgrade', mark: '▼', badge: 'bg-red-600 text-white border-red-400', edge: 'border-l-red-500',
    card: 'border-red-400/70 from-red-500/35 via-red-900/20 shadow-red-500/25',
  },
  TARGET_UP: {
    label: 'Target raised', mark: '↑', badge: 'bg-emerald-950 text-emerald-300 border-emerald-500/60', edge: 'border-l-emerald-700',
    card: 'border-emerald-500/50 from-emerald-500/20 via-emerald-900/10 shadow-emerald-500/10',
  },
  TARGET_DOWN: {
    label: 'Target cut', mark: '↓', badge: 'bg-red-950 text-red-300 border-red-500/60', edge: 'border-l-red-800',
    card: 'border-red-500/50 from-red-500/20 via-red-900/10 shadow-red-500/10',
  },
  EARNINGS: {
    label: 'Earnings', mark: '$', badge: 'bg-violet-600 text-white border-violet-400', edge: 'border-l-violet-500',
    card: 'border-violet-400/70 from-violet-500/35 via-violet-900/20 shadow-violet-500/25',
  },
  ANALYST: {
    label: 'Analyst view', mark: '◎', badge: 'bg-slate-800 text-slate-200 border-slate-500', edge: 'border-l-slate-500',
    card: 'border-slate-400/60 from-slate-500/25 via-slate-800/20 shadow-slate-500/10',
  },
  DEAL: {
    label: 'Deal', mark: '⇄', badge: 'bg-cyan-950 text-cyan-300 border-cyan-500/60', edge: 'border-l-cyan-500',
    card: 'border-cyan-400/60 from-cyan-500/25 via-cyan-900/20 shadow-cyan-500/20',
  },
  LEGAL: {
    label: 'Legal', mark: '§', badge: 'bg-pink-950 text-pink-300 border-pink-500/60', edge: 'border-l-pink-500',
    card: 'border-pink-400/60 from-pink-500/25 via-pink-900/20 shadow-pink-500/20',
  },
  ECONOMY: {
    label: 'Economy', mark: '%', badge: 'bg-blue-950 text-blue-300 border-blue-500/60', edge: 'border-l-blue-500',
    card: 'border-blue-400/60 from-blue-500/25 via-blue-900/20 shadow-blue-500/20',
  },
  GEOPOLITICAL: {
    label: 'World', mark: '⚑', badge: 'bg-blue-950 text-blue-300 border-blue-500/60', edge: 'border-l-blue-500',
    card: 'border-blue-400/60 from-blue-500/25 via-blue-900/20 shadow-blue-500/20',
  },
  INSIDER: {
    label: 'Insiders', mark: '◆', badge: 'bg-lime-950 text-lime-300 border-lime-600/60', edge: 'border-l-lime-600',
    card: 'border-lime-500/50 from-lime-500/20 via-lime-900/10 shadow-lime-500/10',
  },
  PRODUCT: {
    label: 'Business', mark: '●', badge: 'bg-slate-900 text-slate-300 border-slate-600', edge: 'border-l-slate-600',
    card: 'border-slate-400/50 from-slate-500/20 via-slate-800/20 shadow-slate-500/10',
  },
  OTHER: {
    label: 'Other', mark: '', badge: 'bg-border text-text-secondary border-border', edge: 'border-l-transparent',
    card: 'border-slate-400/50 from-slate-500/20 via-slate-800/20 shadow-slate-500/10',
  },
};

/** A kind this build does not know yet (a newer backend, or an older one mid-deploy) looks like Other. */
export const lookOf = (kind: NewsKind | undefined): KindLook => (kind && KIND_LOOK[kind]) || KIND_LOOK.OTHER;
