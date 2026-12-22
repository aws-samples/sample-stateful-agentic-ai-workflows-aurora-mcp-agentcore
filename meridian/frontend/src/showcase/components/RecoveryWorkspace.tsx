import {
  AlertTriangle,
  ArrowRight,
  ChevronDown,
} from 'lucide-react';
import { useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { ChatComposer } from './ChatComposer';
import type { AdoptableHold, MeridianShowcaseState } from '../hooks/useMeridianShowcase';
import { SHOWCASE_FINALE_PROMPT, type ShowcaseTraceSpan } from '../lib/showcaseAdapters';
import {
  deriveRecoveryEvidence,
  deriveRecoveryStage,
  deriveRecoverySteps,
  type RecoveryEvidence,
  type RecoveryStage,
  type RecoveryStepView,
} from '../lib/recoveryState';
import type { Product } from '../../types';
import { deriveWorkflowState } from '../lib/showcaseProof';
import { usePrefersReducedMotion } from '../lib/prefersReducedMotion';
import { useLiveCues } from '../hooks/useLiveCues';
import { useHoldClock } from '../hooks/useHoldClock';
import { RecoveryBriefing } from './RecoveryBriefing';
import { RecoveryChecks } from './RecoveryChecks';
import { RecoveryBoardingPass } from './RecoveryBoardingPass';
import { HoldReceipt } from './HoldReceipt';
import { isObserved, type JourneyDocument } from '../journey/types';
import { AgentProofCard, ConciergeAssistanceCard, RecoveryLaunchCard } from './RecoveryDecisionCards';
import { RecoveryOptions } from './RecoveryOptions';
import { RecoveryRelayStrip } from './RecoveryRelayStrip';
import { RecoverySummary } from './RecoverySummary';
import { deriveRecoveryRelay, type RecoveryRelay } from '../lib/recoveryRelay';
import { useEvidenceClock } from '../journey/evidence';
import { firstNameOf } from '../lib/travelerIdentity';

const STAY_PROMPT =
  'Find a well-rated hotel near Haneda for tonight with lounge access and an easy airport transfer.';
const RESUME_PROMPT = 'Resume workflow from the saved step';
const PROTECTION_PROMPT =
  'Review my trip protection and change-fee options before rebooking the canceled Tokyo flight.';

/** The spans the recovery steps read, for one recovery thread.
 *
 * A request clears the trace until its response arrives, so a resume shows the
 * steps the paused run confirmed. A resumed run returns the earlier spans again
 * without the snapshot write time measured after that pause; the time is
 * carried over by span id, never re-derived.
 */
function useRecoveryStepSpans(
  spans: ShowcaseTraceSpan[], thread: string | null,
): ShowcaseTraceSpan[] {
  // What the last trace for this thread resolved to, and the trace it came
  // from. Kept in state so a render React discards cannot advance it.
  const [seen, setSeen] = useState<{
    thread: string | null; source: ShowcaseTraceSpan[]; spans: ShowcaseTraceSpan[];
  }>({ thread, source: [], spans: [] });
  const sameThread = seen.thread === thread;
  if (sameThread && (!spans.length || spans === seen.source)) return seen.spans;
  const measured = new Map((sameThread ? seen.spans : []).map(span => [span.id, span.latencyMs]));
  const merged = spans.map(span => (span.latencyMs == null && measured.get(span.id) != null
    ? { ...span, latencyMs: measured.get(span.id) ?? null } : span));
  setSeen({ thread, source: spans, spans: merged });
  return merged;
}

/** Focus the title once for screen readers, without moving the page. */
function useRecoveryDeskFocus() {
  const headingRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => { headingRef.current?.focus({ preventScroll: true }); }, []);
  return headingRef;
}

/** The desk shows only Phase 5's recovery; any other phase leaves it empty. */
function recoveryDeskState(sourceState: MeridianShowcaseState): MeridianShowcaseState {
  return sourceState.selectedPhase === 5 ? sourceState : {
    ...sourceState, messages: [], recommendations: [], traceSpans: [],
    workflowStatus: null, workflowResumedAfterRestart: false, workflowPlanPackageId: null,
    lastPrompt: null,
    conversationId: null, error: null,
  };
}

function workflowErrorDetailOf(spans: ShowcaseTraceSpan[]): string | null {
  const workflowErrorSpan = spans.find(
    (span) =>
      span.status === 'error' ||
      span.category === 'error' ||
      /workflow error/i.test(
        `${span.name} ${span.details ?? ''}`,
      ),
  );
  return workflowErrorSpan?.details ?? null;
}

function recoveryStatusLabel(stage: RecoveryStage, error: string | null): string {
  return stage === 'ready'
    ? 'Recovery plan ready'
    : stage === 'saved'
      ? 'Shortlist saved, ready to verify'
      : stage === 'running'
        ? 'Recovery in progress'
        : error ? 'Recovery needs reconciliation' : 'Recovery ready to start';
}

function RecoveryOverview({ stage, error, showHeading, headingRef, firstName }: {
  stage: RecoveryStage;
  firstName: string | null;
  error: string | null;
  showHeading: boolean;
  headingRef: RefObject<HTMLHeadingElement>;
}) {
  return (
    <header className={`mds-recovery-overview is-${stage}`}>
      {showHeading && <div className="mds-recovery-overview-title">
        <h1 tabIndex={-1} ref={headingRef}>
          {firstName ? `${firstName}'s` : 'Your'} JFK to Tokyo recovery
        </h1>
        <span className="mds-recovery-cancelled-badge">
          <AlertTriangle size={14} aria-hidden="true" />
          Traveler-reported disruption
        </span>
      </div>}
      <div className="mds-recovery-overview-meta">
        {showHeading && <>
          <span>Request: rework a canceled JFK-to-Tokyo trip</span><i aria-hidden="true" />
        </>}
        <strong>{recoveryStatusLabel(stage, error)}</strong>
      </div>
    </header>
  );
}

function RecoveryContext({ stage, state }: {
  stage: RecoveryStage;
  state: MeridianShowcaseState;
}) {
  return (
    <>
      {stage === 'action' && (
        <p className="mc-recovery-action-note">
          Recovery checks package availability and requests a 15-minute courtesy hold on the
          option you choose, or the leading one. No payment is taken; booking confirmation happens later in Concierge.
        </p>
      )}
      <details className="mc-trip-context">
        <summary>
          <span className="mc-trip-context-route">
            <strong>JFK</strong><ArrowRight size={19} aria-hidden="true" /><strong>Tokyo</strong>
          </span>
          <span className="mc-trip-context-note">
            Original flight canceled<small>Traveler-reported, inspect itinerary</small>
          </span>
          <ChevronDown size={18} aria-hidden="true" />
        </summary>
        <RecoveryBoardingPass state={state} />
      </details>
    </>
  );
}

/** The hold this recovery recorded, and the step that takes it back to the traveler. */
function RecoveryHoldHandoff({ state, journeyDocument, onOpenProof, onOpenConcierge }: {
  state: MeridianShowcaseState;
  journeyDocument?: JourneyDocument | null;
  onOpenProof: () => void;
  onOpenConcierge?: (hold: AdoptableHold) => void;
}) {
  const firstName = firstNameOf(state.traveler);
  const confirmer = firstName ? `${firstName} confirms` : 'You confirm';
  const workflowProof = deriveWorkflowState(state.traceSpans);
  const savedHold = journeyDocument?.active_thread_id === state.conversationId
    && isObserved(journeyDocument?.hold) ? journeyDocument.hold : null;
  const { expired, knownExpiry } = useHoldClock(
    savedHold?.hold_expires_at, savedHold?.observed_at, journeyDocument?.received_at,
  );
  const handoffHold: AdoptableHold | null = savedHold?.status === 'held' && knownExpiry && !expired
    ? savedHold
    : null;
  return (
    <>
      {(savedHold || workflowProof.holdId) && <HoldReceipt
        holdId={savedHold?.booking_id ?? workflowProof.holdId}
        createdAt={savedHold?.hold_created_at ?? workflowProof.holdCreatedAt}
        expiresAt={savedHold?.hold_expires_at ?? workflowProof.holdExpiresAt}
        observedAt={savedHold?.observed_at}
        receivedAt={savedHold ? journeyDocument?.received_at : undefined}
        status={savedHold?.status ?? workflowProof.holdStatus}
        compact
      />}
      {handoffHold && onOpenConcierge && (
        <div className="mds-recovery-handoff">
          <div>
            <strong>Bring it home.</strong>
            <span>The package is held. {confirmer} the trip with the concierge; the booking policy decides before Aurora confirms.</span>
          </div>
          <button type="button" className="mc-session-primary" onClick={() => onOpenConcierge(handoffHold)}>
            {firstName ? `Take it back to ${firstName}` : 'Take it back to your trip'}<ArrowRight size={16} aria-hidden="true" />
          </button>
        </div>
      )}
      {!savedHold && workflowProof.holdId && <div className="mds-recovery-handoff">
        <div><strong>Read the receipt before continuing.</strong><span>Verify the held package, party, duration and total from Aurora.</span></div>
        <button type="button" className="mc-session-primary" onClick={onOpenProof}>Read booking receipt<ArrowRight size={16} aria-hidden="true" /></button>
      </div>}
    </>
  );
}

/** The package the recovery holds or will hold. */
function recoveryPlan(state: MeridianShowcaseState): Product | null {
  const ranked = state.recommendations ?? [];
  return ranked.find((product) => product.product_id === state.workflowPlanPackageId)
    ?? ranked[0] ?? null;
}

/** The recovery once it has options: the handoff and the choice, beside the one decision. */
function RecoveryDecision({
  state, stage, evidence, steps, live, relay, aside, handoff, briefingRef, chosenId, onChoose,
  onStart, onOpenProof,
}: {
  state: MeridianShowcaseState;
  stage: RecoveryStage;
  evidence: RecoveryEvidence;
  steps: RecoveryStepView[];
  live: boolean;
  relay: RecoveryRelay | null;
  aside?: ReactNode;
  handoff: ReactNode;
  briefingRef: RefObject<HTMLElement>;
  chosenId: string | null;
  onChoose: (packageId: string) => void;
  onStart: () => void;
  onOpenProof: () => void;
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const ranked = state.recommendations ?? [];
  const planned = recoveryPlan(state);
  // The traveler's pick leads until the run names the package it holds.
  const plan = (stage !== 'ready' && ranked.find(product => product.product_id === chosenId)) || planned;
  const waitingForReview = stage === 'saved' && state.workflowStatus === 'paused';
  const resume = () => {
    state.setSelectedPhase(5);
    if (waitingForReview && plan && plan !== planned) {
      void state.submitPrompt(RESUME_PROMPT, 5, { selectedPackageId: plan.product_id });
    } else {
      void state.submitPrompt(RESUME_PROMPT, 5);
    }
  };
  const runWorkflowPrompt = (prompt: string) => {
    state.setSelectedPhase(5);
    void state.applyPhaseExample(prompt, true, 5);
  };
  const explain = () => {
    const briefing = briefingRef.current;
    if (!briefing) return;
    const details = briefing.querySelector('details');
    if (details) details.open = true;
    briefing.scrollIntoView({ behavior: prefersReducedMotion ? 'auto' : 'smooth', block: 'start' });
    briefing.querySelector<HTMLElement>('summary')?.focus();
  };
  const primary = () => {
    if (stage === 'saved') resume();
    else if (stage === 'ready') { if (plan) state.openTripDetails(plan); }
    else onStart();
  };
  return (
    <div className="mc-recovery-grid">
      <div className="mc-recovery-main">
        <RecoveryLaunchCard stage={stage} steps={steps} live={live} compact disabled onStart={onStart} />
        {relay && <RecoveryRelayStrip relay={relay} />}
        {handoff}
        {ranked.length > 0 && <section aria-label="Recovery decisions">
          <RecoveryOptions
            products={ranked} selectedId={plan?.product_id ?? null} travelers={state.travelersCount || 1}
            availabilityObserved={evidence.availabilityObserved} choosing={waitingForReview}
            disabled={state.isLoading} onSelect={product => onChoose(product.product_id)}
            onView={state.openTripDetails} onCompare={state.compareTrip}
          />
        </section>}
        {stage !== 'running' && <div className="mc-recovery-support">
          <ConciergeAssistanceCard
            stage={stage} evidence={evidence} product={plan} disabled={state.isLoading}
            onHotel={() => runWorkflowPrompt(STAY_PROMPT)}
            onProtection={() => runWorkflowPrompt(PROTECTION_PROMPT)}
          />
          <AgentProofCard
            stage={stage} evidence={evidence} recommendationCount={ranked.length}
            traceCount={state.traceSpans?.length ?? 0} onViewProof={onOpenProof}
          />
        </div>}
      </div>
      <aside className="mc-recovery-aside" aria-label="Your recovery">
        {(ranked.length > 0 || stage !== 'running') && <RecoverySummary
          product={plan} rank={plan ? ranked.indexOf(plan) + 1 : 1} stage={stage} evidence={evidence}
          travelers={state.travelersCount || 1} perTravelerCents={state.budgetCeilingPerTravelerCents}
          memoryFacts={state.memoryFacts} travelerProfile={state.travelerProfile}
          onPrimary={primary} onWhy={explain}
        />}
        {aside}
      </aside>
    </div>
  );
}

/** Before there are options: a reconciliation prompt when a response was lost, or the launch card. */
function RecoveryLaunch({ state, stage, steps, errorDetail, onStart, onOpenProof }: {
  state: MeridianShowcaseState;
  stage: RecoveryStage;
  steps: RecoveryStepView[];
  errorDetail: string | null;
  onStart: () => void;
  onOpenProof: () => void;
}) {
  if (state.error && state.conversationId) {
    return (
      <section className="mds-recovery-launch-system" role="status">
        <h2>Check this recovery before continuing.</h2>
        <p>
          The last response was not received. Its thread is preserved; open System evidence
          or re-read this recovery to inspect saved progress.
        </p>
        <button type="button" onClick={onOpenProof}>Open System evidence</button>
      </section>
    );
  }
  return (
    <section
      className="mds-recovery-launch-system"
      aria-label="Start recovery"
    >
      <RecoveryLaunchCard
        stage={stage}
        steps={steps}
        errorDetail={errorDetail}
        disabled={state.isLoading}
        onStart={onStart}
      />
    </section>
  );
}

function RecoveryBriefingSection({ state, briefingRef }: {
  state: MeridianShowcaseState;
  briefingRef: RefObject<HTMLElement>;
}) {
  return (
    <section
      ref={briefingRef}
      className="mds-recovery-briefing"
      aria-label="Recovery briefing"
    >
      <div className="mds-recovery-briefing-head">
        <span>Recovery briefing</span>
        <button
          type="button"
          onClick={state.clearChat}
          disabled={state.isLoading}
        >
          Clear
        </button>
      </div>
      {state.error && (
        <div className="mds-error-banner" role="alert">
          <span className="mds-error-banner-copy">
            {state.error}
          </span>
          <span className="mds-error-banner-actions">
            {state.lastPrompt && !state.conversationId && (
              <button
                type="button"
                className="mds-error-retry"
                onClick={() => void state.replayLastPrompt()}
                disabled={state.isLoading}
              >
                Retry
              </button>
            )}
            <button
              type="button"
              className="mds-error-dismiss"
              onClick={state.clearError}
            >
              Dismiss
            </button>
          </span>
        </div>
      )}
      <RecoveryBriefing state={state} />
    </section>
  );
}

export function RecoveryWorkspace({
  state: sourceState,
  onOpenProof = () => {},
  onOpenConcierge,
  showComposer = true,
  showHeading = true,
  journeyDocument,
  aside,
}: {
  state: MeridianShowcaseState;
  onOpenProof?: () => void;
  /** Take the held package back to the concierge, where the traveler confirms the trip. */
  onOpenConcierge?: (hold: AdoptableHold) => void;
  showComposer?: boolean;
  showHeading?: boolean;
  journeyDocument?: JourneyDocument | null;
  /** The journey's saved progress, shown under the decision. */
  aside?: ReactNode;
}) {
  const state = recoveryDeskState(sourceState);
  const recoveryStage = deriveRecoveryStage(state);
  const recoveryEvidence = deriveRecoveryEvidence(state);
  const workflowErrorDetail = workflowErrorDetailOf(state.traceSpans);
  const briefingRef = useRef<HTMLElement>(null);
  const headingRef = useRecoveryDeskFocus();
  const isResumingFromSnapshot =
    recoveryStage === 'running' &&
    state.workflowStatus === 'paused' &&
    /resume|checkpoint|snapshot/i.test(state.lastPrompt ?? '');
  const stepSpans = useRecoveryStepSpans(state.traceSpans, state.conversationId);
  const recoverySteps = deriveRecoverySteps(stepSpans, recoveryStage, {
    resumeMode: isResumingFromSnapshot,
    failed: Boolean(workflowErrorDetail),
  });
  const liveCues = useLiveCues(state.conversationId, state.isLoading);
  // Kept here, not in the decision, so the pick is still there after an error replaces the desk.
  const [choice, setChoice] = useState<{ thread: string | null; packageId: string | null }>(
    { thread: null, packageId: null });
  const now = useEvidenceClock(journeyDocument ?? null);
  const active = recoveryStage !== 'action';
  const relay = active ? deriveRecoveryRelay({
    document: journeyDocument?.active_thread_id === state.conversationId ? journeyDocument ?? null : null,
    stage: recoveryStage, stepSaved: recoveryEvidence.snapshotObserved || isResumingFromSnapshot,
    resuming: isResumingFromSnapshot, now,
  }) : null;

  const startRecovery = () => {
    state.setSelectedPhase(5);
    void state.applyPhaseExample(SHOWCASE_FINALE_PROMPT, true, 5, { intent: 'recovery' });
  };
  const hasConversation =
    state.messages.length > 0 || state.isLoading || Boolean(state.error);
  // Before the traveler starts, the hero and the workflow it will run come
  // first; the hold note and the itinerary follow them on the stage.
  const launchFirst = recoveryStage === 'action' && !(state.error && state.conversationId);
  const recoveryContext = <RecoveryContext stage={recoveryStage} state={state} />;

  const handoff = (
    <RecoveryHoldHandoff
      state={state} journeyDocument={journeyDocument}
      onOpenProof={onOpenProof} onOpenConcierge={onOpenConcierge}
    />
  );

  return (
    <div
      className={`mds-recovery-workspace${
        recoveryStage === 'running' ? ' is-running' : ''
      }${hasConversation ? ' has-conversation' : ''}`}
    >
      <RecoveryOverview
        stage={recoveryStage} error={state.error} showHeading={showHeading} headingRef={headingRef}
        firstName={firstNameOf(state.traveler)}
      />

      {active ? (
        <RecoveryDecision
          state={state} stage={recoveryStage} evidence={recoveryEvidence} steps={recoverySteps}
          live={liveCues} relay={relay} aside={aside} handoff={handoff} briefingRef={briefingRef}
          chosenId={choice.thread === state.conversationId ? choice.packageId : null}
          onChoose={packageId => setChoice({ thread: state.conversationId, packageId })}
          onStart={startRecovery} onOpenProof={onOpenProof}
        />
      ) : <>
        {!launchFirst && recoveryContext}
        {handoff}
        <RecoveryLaunch
          state={state} stage={recoveryStage} steps={recoverySteps} errorDetail={workflowErrorDetail}
          onStart={startRecovery} onOpenProof={onOpenProof}
        />
        {launchFirst && recoveryContext}
        {journeyDocument && aside}
      </>}

      {hasConversation && (
        <RecoveryChecks state={state} journeyDocument={journeyDocument} onOpenProof={onOpenProof} />
      )}
      {active && recoveryContext}
      {hasConversation && <RecoveryBriefingSection state={state} briefingRef={briefingRef} />}

      {showComposer && recoveryStage === 'ready' && (
        <ChatComposer state={state} recoveryMode />
      )}
    </div>
  );
}
