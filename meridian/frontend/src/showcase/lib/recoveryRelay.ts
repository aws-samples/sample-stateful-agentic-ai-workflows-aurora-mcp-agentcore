import { hasLiveLease, hasVerifiedResume, sessionChanged } from '../journey/evidence';
import { isObserved, type JourneyDocument } from '../journey/types';
import type { RecoveryStage } from './recoveryState';

/** Where the saved step is between the worker that wrote it and the one that reads it. */
export type RelayPosition = 'first' | 'between' | 'next';

export interface RecoveryRelay {
  position: RelayPosition;
  first: { status: string; active: boolean };
  next: { name: string; status: string; active: boolean };
}

/** The handoff as the journey records it; null until a step is saved.
 *
 * A recorded execution decides who ran. Before the second one exists, only the page's own
 * request says that a worker is about to read the step.
 */
export function deriveRecoveryRelay({ document, stage, stepSaved, resuming, now }: {
  document: JourneyDocument | null;
  stage: RecoveryStage;
  stepSaved: boolean;
  resuming: boolean;
  now: number;
}): RecoveryRelay | null {
  if (!stepSaved && !(document && isObserved(document.snapshot))) return null;
  const executions = document && isObserved(document.executions) ? document.executions.items : [];
  const first = executions[0] ?? null;
  const latest = executions.length > 1 ? executions[executions.length - 1] : null;
  const stops = document?.session_stops && isObserved(document.session_stops)
    ? document.session_stops.items : [];
  const running = !latest && hasLiveLease(first, now);
  const ended = stops.length > 0 || first?.status === 'abandoned' || sessionChanged(first, latest);
  const firstStatus = running ? 'Running' : ended ? 'Session ended' : 'Saved its step';
  if (!latest) {
    const finished = stage === 'ready';
    return {
      position: finished ? 'next' : resuming ? 'between' : 'first',
      first: { status: firstStatus, active: running },
      next: {
        name: 'Next worker',
        status: finished ? 'Finished' : resuming ? 'Reading the step' : 'Not started',
        active: finished,
      },
    };
  }
  const resumed = Boolean(document && hasVerifiedResume(document));
  const live = hasLiveLease(latest, now);
  return {
    position: 'next',
    first: { status: firstStatus, active: false },
    next: {
      name: sessionChanged(first, latest) ? 'New worker' : 'Same worker, new run',
      status: resumed ? 'Finished' : live ? 'Running' : `Run ${latest.status}`,
      active: resumed || live,
    },
  };
}
