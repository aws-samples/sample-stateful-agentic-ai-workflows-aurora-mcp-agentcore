import { motion, PresenceContext } from 'motion/react';
import { AuroraIcon } from './ServiceMark';
import { SNAPSHOT_GLOW, STATE_CHANGE, useConfirmedLive } from '../hooks/useLiveCues';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  Circle,
  FileCheck2,
  Headphones,
  Loader2,
  LockKeyhole,
  Route,
  Search,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import type { Product } from '../../types';
import type {
  RecoveryEvidence,
  RecoveryStage,
  RecoveryStepId,
  RecoveryStepView,
} from '../lib/recoveryState';

interface ConciergeAssistanceCardProps {
  stage: RecoveryStage;
  evidence: RecoveryEvidence;
  product: Product | null;
  disabled?: boolean;
  onHotel: () => void;
  onProtection: () => void;
}

interface AgentProofCardProps {
  stage: RecoveryStage;
  evidence: RecoveryEvidence;
  recommendationCount: number;
  traceCount: number;
  onViewProof: () => void;
}

interface RecoveryLaunchCardProps {
  stage: RecoveryStage;
  /** Each step's state and source, as the backend has confirmed it. */
  steps: RecoveryStepView[];
  /** Animate step changes: only after watching this recovery's run. */
  live?: boolean;
  errorDetail?: string | null;
  disabled?: boolean;
  compact?: boolean;
  onStart: () => void;
}

/** The five workflow steps, in the talk's words and order, each named by the id its
 *  backend view carries. */
const LAUNCH_STEPS: {
  id: RecoveryStepId;
  icon: typeof Search | typeof AuroraIcon;
  label: string;
  detail: string;
}[] = [
  {
    id: 'search',
    icon: Search,
    label: 'Find alternatives',
    detail: 'Search and rerank live Tokyo options.',
  },
  {
    id: 'snapshot',
    icon: AuroraIcon,
    label: 'Review and confirm',
    detail: 'Saved in Aurora; waits for your confirmation.',
  },
  {
    id: 'verify',
    icon: CheckCircle2,
    label: 'Check places',
    detail: 'Check places for the top three options.',
  },
  {
    id: 'hold',
    icon: ShieldCheck,
    label: 'Place hold',
    detail: 'One timed hold through the Gateway and Cedar.',
  },
  {
    id: 'result',
    icon: FileCheck2,
    label: 'Show results',
    detail: 'Report the hold as Aurora records it.',
  },
];

function stepView(steps: RecoveryStepView[], id: RecoveryStepId): RecoveryStepView {
  return steps.find(step => step.id === id) ?? { id, state: 'is-pending', source: null };
}

/** ``current`` is the 1-based position of the step in progress, or 0 when none is. */
function timelineNote(
  stage: RecoveryStage, failed: boolean, current: number, total: number,
): string {
  if (failed) return 'Check saved progress before retrying';
  if (stage === 'running') return current ? `Step ${current} of ${total}` : 'Waiting for saved results';
  if (stage === 'saved') return 'Paused for your review';
  if (stage === 'ready') return 'Workflow complete';
  return 'Runs after you confirm';
}

/** The canceled flight: route, status, and why the workflow stopped if it did. */
function DisruptionFlight({ running, failed, errorDetail }: {
  running: boolean;
  failed: boolean;
  errorDetail: string | null;
}) {
  return (
    <div className="mds-mobile-disruption-flight">
      <div className="mds-mobile-disruption-route">
        <span>
          <small>From</small>
          <strong>JFK</strong>
          <em>New York</em>
        </span>
        <span className="mds-mobile-disruption-route-line">
          <i />
          <Circle size={8} fill="currentColor" aria-hidden="true" />
          <i />
          <b>Traveler report</b>
        </span>
        <span>
          <small>To</small>
          <strong>TYO</strong>
          <em>Tokyo</em>
        </span>
      </div>

      <div className="mds-mobile-disruption-status">
        <strong>Canceled</strong>
        <span>
          {failed
            ? 'The workflow was interrupted. Check System evidence for saved progress.'
            : running
              ? 'Meridian is building a recovery plan with saved steps.'
              : 'Live trip-package options are ready to search.'}
        </span>
      </div>

      {failed && (
        <div className="mds-recovery-launch-error" role="alert">
          <AlertTriangle size={17} aria-hidden="true" />
          <span>
            <strong>
              Recovery interrupted
            </strong>
            <small>{errorDetail}</small>
          </span>
        </div>
      )}
    </div>
  );
}

/** The traveler's view of the disruption, with the one action that starts recovery. */
function DisruptionHero({ running, failed, errorDetail, disabled, onStart }: {
  running: boolean;
  failed: boolean;
  errorDetail: string | null;
  disabled: boolean;
  onStart: () => void;
}) {
  return (
    <section
      className="mds-mobile-disruption-card"
      aria-label="Traveler-reported canceled flight"
    >
      <div className="mds-mobile-disruption-topline">
        <span>Meridian trips</span>
        <em>
          {failed ? (
            <AlertTriangle size={13} aria-hidden="true" />
          ) : running ? (
            <Loader2 size={13} aria-hidden="true" />
          ) : (
            <AlertTriangle size={13} aria-hidden="true" />
          )}
          {failed
            ? 'Recovery needs attention'
            : running
              ? 'Recovery in progress'
              : 'Action needed'}
        </em>
      </div>

      <div className="mds-mobile-disruption-hero">
        <div className="mds-mobile-disruption-message">
          <small>Trip update</small>
          <span aria-hidden="true">
            <AlertTriangle size={22} />
          </span>
          <div>
            <h2>Let’s get your trip moving again.</h2>
            <p>
              Search live alternatives, save the shortlist in Aurora, and
              resume to verify availability. You decide what happens next.
            </p>
          </div>
          <button
            type="button"
            className="mds-mobile-disruption-primary"
            onClick={onStart}
            disabled={disabled || running}
          >
            {running ? (
              <Loader2 size={18} aria-hidden="true" />
            ) : (
              <Route size={18} aria-hidden="true" />
            )}
            {running
              ? 'Building plan'
              : failed
                ? 'Retry recovery'
                : 'Start recovery'}
          </button>
        </div>
        <figure className="mds-mobile-disruption-media">
          <img
            src="/travel/recovery-flight.jpg"
            alt="Aircraft on final approach"
            width="1920"
            height="1168"
            loading="eager"
            decoding="async"
          />
        </figure>

        <DisruptionFlight running={running} failed={failed} errorDetail={errorDetail} />
      </div>
    </section>
  );
}

/** The four workflow steps, each moving only when a watched response confirms it. */
function RecoveryStepList({ steps, live, running, failed }: {
  steps: RecoveryStepView[];
  live: boolean;
  running: boolean;
  failed: boolean;
}) {
  // The one emphasis, only when a watched run's response confirms the save.
  const snapshotGlow = useConfirmedLive(
    stepView(steps, 'snapshot').state === 'is-visited', live,
  );
  // A step settles into place only when a response confirms it. While a
  // request is in flight nothing has been confirmed yet, so nothing moves.
  const settles = live && !running;

  // The app's view swap starts with AnimatePresence initial={false}, which
  // would freeze every cue that mounts later inside the first view it
  // paints. The steps decide for themselves when to move.
  return (
    <PresenceContext.Provider value={null}>
      <ol
        className={`mds-recovery-launch-steps${
          running ? ' is-running' : failed ? ' is-failed' : ''
        }`}
        aria-label="Recovery workflow progress"
      >
        {LAUNCH_STEPS.map((step) => {
          const Icon = step.icon;
          const { state: stepState, source } = stepView(steps, step.id);
          // The snapshot step keeps its Aurora mark once Aurora confirms it.
          const aurora = step.id === 'snapshot';
          const done = stepState === 'is-visited' && !aurora;
          return (
            <li
              key={step.label}
              className={stepState}
              aria-current={stepState === 'is-current' ? 'step' : undefined}
            >
              <span>
                <motion.span
                  key={stepState}
                  className="mds-recovery-step-icon"
                  initial={settles && stepState === 'is-visited'
                    ? { opacity: 0, scale: 0.6 } : false}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={STATE_CHANGE}
                >
                  {done
                    ? <Check size={15} strokeWidth={3} aria-hidden="true" />
                    : <Icon size={16} aria-hidden="true" />}
                </motion.span>
                {snapshotGlow && aurora && (
                  <motion.span
                    className="mds-aurora-glow"
                    aria-hidden="true"
                    initial={{ opacity: 0.9, scale: 1 }}
                    animate={{ opacity: 0, scale: 1.9 }}
                    transition={SNAPSHOT_GLOW}
                  />
                )}
              </span>
              <div>
                <strong>{step.label}</strong>
                <small>{step.detail}</small>
                {source && (
                  <motion.em
                    key={source}
                    className="mds-step-source"
                    initial={settles ? { opacity: 0 } : false}
                    animate={{ opacity: 1 }}
                    transition={STATE_CHANGE}
                  >
                    {source}
                  </motion.em>
                )}
              </div>
            </li>
          );
        })}
      </ol>
    </PresenceContext.Provider>
  );
}

export function RecoveryLaunchCard({
  stage,
  steps,
  live = false,
  errorDetail = null,
  disabled = false,
  compact = false,
  onStart,
}: RecoveryLaunchCardProps) {
  const running = stage === 'running';
  const failed = Boolean(errorDetail);
  const currentStep = LAUNCH_STEPS.findIndex(step => stepView(steps, step.id).state === 'is-current') + 1;

  return (
    <article
      className={`mds-decision-card mds-recovery-launch-card is-${stage}${
        failed ? ' has-error' : ''
      }${compact ? ' is-compact' : ''}`}
      aria-label={compact ? 'Live recovery progress' : 'Start travel recovery'}
    >
      {!compact && (
        <DisruptionHero
          running={running}
          failed={failed}
          errorDetail={errorDetail}
          disabled={disabled}
          onStart={onStart}
        />
      )}

      <div className="mds-recovery-timeline-heading">
        <span>{running ? 'Live workflow' : failed ? 'Workflow stopped' : 'Recovery workflow'}</span>
        <small>{timelineNote(stage, failed, currentStep, LAUNCH_STEPS.length)}</small>
      </div>

      <RecoveryStepList steps={steps} live={live} running={running} failed={failed} />

      {!compact && (
        <footer className="mds-recovery-launch-actions">
          <span>
            <LockKeyhole size={14} aria-hidden="true" />
            No booking or purchase without confirmation
          </span>
        </footer>
      )}
    </article>
  );
}

export function ConciergeAssistanceCard({
  stage,
  evidence,
  product,
  disabled = false,
  onHotel,
  onProtection,
}: ConciergeAssistanceCardProps) {
  const ready = stage === 'ready';
  const contextLabel = evidence.memoryObserved
    ? 'Traveler context recalled'
    : 'Traveler context available after recall';
  return (
    <article
      className="mds-decision-card mds-concierge-assistance-card"
      aria-label="Concierge assistance"
    >
      <header className="mds-decision-card-head">
        <span className="mds-decision-card-kicker">
          <Headphones size={17} aria-hidden="true" />
          Concierge assistance
        </span>
        <Sparkles size={16} aria-hidden="true" />
      </header>
      <div className="mds-concierge-hotel-media" data-theme="dark">
        <img
          src="/travel/haneda-hotel.jpg"
          alt="Airport hotel room overlooking Haneda runways"
          width="1600"
          height="900"
          loading="lazy"
        />
        <span className="mds-concierge-hotel-media-shade" />
        <em>{ready ? 'Search ready' : 'Queued'}</em>
        <div>
          <small>Haneda, hotel assistance</small>
          <strong>Airport-area stay shortlist</strong>
          <span>
            {product
              ? `Aligned to ${product.name}`
              : 'Ready after a replacement plan is selected'}
          </span>
        </div>
      </div>
      <div className="mds-concierge-context-chips">
        {evidence.memoryObserved && <span>Context recalled</span>}
        {evidence.loyaltyObserved && <span>Loyalty context</span>}
        <span>{ready ? 'Check lounge options' : 'Hotel options'}</span>
        <span>{ready ? 'Check transfer options' : 'Transfer support'}</span>
      </div>
      <p>{contextLabel}. Nothing is booked automatically.</p>
      <footer className="mds-concierge-assistance-actions">
        <button
          type="button"
          className="is-primary"
          onClick={onHotel}
          disabled={disabled || !ready}
        >
          Find hotel options
        </button>
        <button
          type="button"
          onClick={onProtection}
          disabled={disabled || !ready}
        >
          Review protection
        </button>
      </footer>
    </article>
  );
}

function ProofRow({
  label,
  detail,
  status,
}: {
  label: string;
  detail: string;
  status: 'done' | 'running' | 'pending';
}) {
  return (
    <li className={`is-${status}`}>
      <span aria-hidden="true">
        {status === 'done' ? (
          <Check size={12} strokeWidth={3} />
        ) : status === 'running' ? (
          <Loader2 size={13} />
        ) : (
          <Circle size={10} />
        )}
      </span>
      <div>
        <strong>{label}</strong>
        <small>{detail}</small>
      </div>
    </li>
  );
}

export function AgentProofCard({
  stage,
  evidence,
  recommendationCount,
  traceCount,
  onViewProof,
}: AgentProofCardProps) {
  const running = stage === 'running';
  const statusFor = (observed: boolean) =>
    observed ? 'done' : running ? 'running' : 'pending';

  return (
    <article
      className="mds-decision-card mds-agent-proof-card"
      aria-label="Agent proof"
    >
      <header className="mds-decision-card-head">
        <span className="mds-decision-card-kicker">
          <ShieldCheck size={17} aria-hidden="true" />
          Agent proof
        </span>
        <small>{traceCount ? `${traceCount} observed spans` : 'Awaiting run'}</small>
      </header>
      <ul>
        <ProofRow
          label="Live alternatives"
          detail={
            evidence.alternativesObserved
              ? `${recommendationCount} ranked options returned`
              : 'No live result observed yet'
          }
          status={statusFor(evidence.alternativesObserved)}
        />
        <ProofRow
          label="Traveler context"
          detail={
            evidence.memoryObserved
              ? 'Preference context recalled'
              : 'Recall not observed in this run'
          }
          status={statusFor(evidence.memoryObserved)}
        />
        <ProofRow
          label="Duration inventory"
          detail={
            evidence.availabilityObserved
              ? 'Top-option inventory verified'
              : 'Inventory check pending'
          }
          status={statusFor(evidence.availabilityObserved)}
        />
        <ProofRow
          label="Durable workflow"
          detail={
            evidence.snapshotObserved
              ? evidence.durableSnapshot
                ? 'Saved step kept in Aurora'
                : 'Saved step seen on current worker'
              : 'Saved step not observed yet'
          }
          status={statusFor(evidence.snapshotObserved)}
        />
      </ul>
      <button type="button" onClick={onViewProof}>
        View system evidence
        <ArrowRight size={15} aria-hidden="true" />
      </button>
    </article>
  );
}
