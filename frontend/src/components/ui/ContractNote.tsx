import { Link } from 'react-router-dom';

/** Beside every contract the app picks by rule. Numbers: data/evidence.ts (contract replay, 2026-12-25). */
export function ContractNote({ className = '' }: { className?: string }) {
  return (
    <p className={`text-[11px] leading-snug text-amber-300/90 ${className}`}>
      Picked by a rule that has not made money: in our test such contracts lost 14.6% a trade on average.{' '}
      <Link to="/knowledge?tab=evidence" className="underline underline-offset-2 hover:text-amber-200">
        Test results
      </Link>
    </p>
  );
}
