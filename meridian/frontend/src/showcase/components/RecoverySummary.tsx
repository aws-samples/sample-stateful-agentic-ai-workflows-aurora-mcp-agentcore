import { Check, Loader2 } from 'lucide-react';
import type { LongTermMemoryFact, Product, TravelerProfile } from '../../types';
import type { RecoveryEvidence, RecoveryStage } from '../lib/recoveryState';
import {
  availabilityLabel, durationLabel, money, preferenceChips, stageBadge, travelerContextReasons,
} from '../lib/recoveryPlan';
import { AuroraIcon } from './ServiceMark';
import { BudgetBar } from './BudgetBar';

const ACTION: Record<RecoveryStage, string> = {
  action: 'Start recovery',
  running: 'Resuming your recovery…',
  saved: 'Resume and request hold',
  ready: 'Review this plan',
};

/** The trip the recovery holds or will hold, its total, and the one action that moves it on. */
export function RecoverySummary({
  product, rank, stage, evidence, travelers, perTravelerCents, memoryFacts, travelerProfile,
  onPrimary, onWhy,
}: {
  product: Product | null;
  /** The trip's place in the ranking; above 1 when the traveler chose another option. */
  rank: number;
  stage: RecoveryStage;
  evidence: RecoveryEvidence;
  travelers: number;
  perTravelerCents?: number | null;
  memoryFacts: LongTermMemoryFact[];
  travelerProfile: TravelerProfile | null;
  onPrimary: () => void;
  onWhy: () => void;
}) {
  const reasons = travelerContextReasons(evidence, memoryFacts, travelerProfile);
  const chips = evidence.memoryObserved || evidence.loyaltyObserved
    ? preferenceChips(evidence, memoryFacts, travelerProfile) : [];
  return (
    <article className="mc-summary" aria-label="Recommended recovery plan">
      <header>
        <h2>{rank === 1 ? 'Recommended trip plan' : 'Your chosen trip plan'}</h2>
        <span className={`mds-decision-status is-${stage}`}>
          {stage === 'running' && <Loader2 size={13} aria-hidden="true" />}
          {stage === 'saved' && <AuroraIcon size={13} aria-hidden="true" />}
          {stage === 'ready' && <Check size={13} aria-hidden="true" />}
          {stageBadge(stage)}
        </span>
      </header>
      {product ? <>
        <div>
          <strong className="mc-summary-name">{product.name}</strong>
          <small>{product.brand || 'Meridian partner'}{product.destination ? `, ${product.destination}` : ''}</small>
        </div>
        <dl>
          <div><dt>Trip length</dt><dd>{durationLabel(product)}</dd></div>
          <div><dt>Places</dt><dd>{availabilityLabel(product, evidence.availabilityObserved)}</dd></div>
          <div><dt>Per traveler</dt><dd>{money(product.price)}</dd></div>
        </dl>
        <p className="mc-summary-total">
          <span>Total for {travelers}</span><b>{money(product.price * travelers)}</b>
        </p>
        <BudgetBar totalDollars={product.price * travelers} travelers={travelers} perTravelerCents={perTravelerCents} />
      </> : <p>No trip was returned. Read the recovery briefing before continuing.</p>}
      <button type="button" className="mc-session-primary mc-summary-action" onClick={onPrimary}
        disabled={stage === 'running' || (stage === 'ready' && !product)}>
        {stage === 'running' && <Loader2 size={17} aria-hidden="true" />}{ACTION[stage]}
      </button>
      <p className="mc-summary-note">
        {stage === 'ready'
          ? 'Package inventory only. Flights not checked. No payment is taken.'
          : 'Places are checked first, then a 15-minute courtesy hold is requested. No payment is taken.'}
      </p>
      {evidence.snapshotObserved && <p className="mc-summary-note"><AuroraIcon size={14} aria-hidden="true" />Plan state saved</p>}
      {chips.length > 0 && <ul className="mc-summary-chips" aria-label="Traveler context recalled">
        {chips.map(chip => <li key={chip}>{chip}</li>)}
      </ul>}
      {reasons.length > 0 && <section aria-label="Saved preferences to review">
        <h3>Saved preferences to review</h3>
        <ul>{reasons.map(reason => <li key={reason.label}><strong>{reason.label}</strong><span>{reason.detail}</span></li>)}</ul>
      </section>}
      <button type="button" className="mc-text-button" onClick={onWhy}>Why this option?</button>
    </article>
  );
}
