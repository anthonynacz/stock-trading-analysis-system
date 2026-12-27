import { Link } from 'react-router-dom';

/**
 * Shown wherever the conviction score or its label leads a view. The measurement behind it:
 * backend/services/score_review.py (2026-12-24); full text in Knowledge › Classification.
 */
export function ScoreNote({ className = '' }: { className?: string }) {
  return (
    <p className={`text-[11px] leading-snug text-amber-300/90 ${className}`}>
      The score sums up which signals fired. It has not been shown to predict returns, so it is not a reason to buy or sell.{' '}
      <Link to="/knowledge?tab=classification" className="underline underline-offset-2 hover:text-amber-200">
        What we measured
      </Link>
    </p>
  );
}
