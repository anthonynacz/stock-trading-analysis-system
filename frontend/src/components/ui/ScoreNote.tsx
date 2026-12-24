import { Link } from 'react-router-dom';

/**
 * Shown wherever the conviction score or its BUY / SELL label leads a view. The measurement behind it:
 * backend/services/score_review.py (2026-12-24); full text in Knowledge › Classification.
 */
export function ScoreNote({ className = '' }: { className?: string }) {
  return (
    <p className={`text-[11px] leading-snug text-amber-300/90 ${className}`}>
      The score and its BUY / SELL label have not been shown to predict returns. Use them as a summary of the signals, not
      a forecast.{' '}
      <Link to="/knowledge?tab=classification" className="underline underline-offset-2 hover:text-amber-200">
        What we measured
      </Link>
    </p>
  );
}
