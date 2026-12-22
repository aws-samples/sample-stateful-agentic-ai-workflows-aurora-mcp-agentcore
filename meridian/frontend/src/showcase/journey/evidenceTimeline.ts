import { hasVerifiedResume, sessionChanged } from './evidence';
import { isObserved, type JourneyDocument } from './types';

export type TimelineIcon = 'traveler' | 'search' | 'saved' | 'stopped' | 'resumed' | 'hold';

export interface TimelineStep {
  id: TimelineIcon;
  label: string;
  service: string;
  /** What happened, as one sentence a room can read. */
  headline: string;
  facts: [string, string][];
  table: string;
}

const recorded = (value: string | number | null | undefined) => (
  value === null || value === undefined || value === '' ? 'Not recorded' : String(value));

/** The journey as steps, oldest first. A step appears only when Aurora holds its record. */
export function evidenceTimeline(document: JourneyDocument): TimelineStep[] {
  const steps: TimelineStep[] = [];
  const { authorization, recommendations, snapshot, hold } = document;
  const executions = isObserved(document.executions) ? document.executions.items : [];
  const first = executions[0] ?? null;
  const latest = executions.length > 1 ? executions[executions.length - 1] : null;
  const stop = document.session_stops && isObserved(document.session_stops)
    ? document.session_stops.items[0] : undefined;
  const abandoned = executions.find(execution => execution.status === 'abandoned');

  if (isObserved(authorization)) {
    const allowed = authorization.decision === 'allow';
    steps.push({
      id: 'traveler', label: allowed ? 'Traveler verified' : 'Traveler refused', service: 'Access check',
      headline: allowed ? 'The signed-in traveler was checked and allowed.' : 'The traveler was refused.',
      facts: [['Traveler', document.traveler_id], ['Decision', authorization.decision],
        ['Reason', recorded(authorization.reason)]],
      table: 'traveler_access_audit',
    });
  }
  if (isObserved(recommendations)) {
    const count = recommendations.items.length;
    steps.push({
      id: 'search', label: 'Alternatives found', service: 'AgentCore Gateway',
      headline: `The search returned ${count} ${count === 1 ? 'trip' : 'trips'}.`,
      facts: [['Trips', String(count)],
        ['First ranked', recorded(recommendations.items[0]?.name ?? recommendations.items[0]?.product_id)]],
      table: 'workflow_snapshots',
    });
  }
  if (isObserved(snapshot)) steps.push({
    id: 'saved', label: 'Step saved', service: 'Amazon Aurora',
    headline: 'The step was saved in the database, not in the worker.',
    facts: [['Snapshot', snapshot.snapshot_id], ['Snapshots', recorded(snapshot.snapshot_count)],
      ['Status', recorded(snapshot.status)]],
    table: 'workflow_snapshots',
  });
  if (stop) steps.push({
    id: 'stopped', label: 'Session stopped', service: 'AgentCore Runtime',
    headline: stop.stopped_during === 'finished'
      ? 'The session ended after the run had finished.' : 'The worker stopped. Its saved step is still here.',
    facts: [['Session', stop.runtime_session_id], ['Stopped', `while ${stop.stopped_during}`],
      ['Last step', recorded(stop.last_step)]],
    table: 'workflow_session_stops',
  });
  else if (abandoned) steps.push({
    id: 'stopped', label: 'Worker interrupted', service: 'AgentCore Runtime',
    headline: 'The worker stopped before it finished.',
    facts: [['Worker', abandoned.worker_id], ['Attempt', String(abandoned.attempt)], ['Status', abandoned.status]],
    table: 'journey_executions',
  });
  if (latest) {
    const resumed = hasVerifiedResume(document);
    const changed = sessionChanged(first, latest);
    steps.push({
      id: 'resumed', label: resumed ? 'Workflow resumed' : 'Another run started', service: 'AgentCore Runtime',
      headline: !resumed ? 'Another run started. Its result is not verified yet.'
        : changed ? 'A new worker picked up the saved step.' : 'The same worker resumed from the saved step.',
      facts: [['First run', recorded(first?.microvm_id ?? first?.worker_id)],
        ['Latest run', recorded(latest.microvm_id ?? latest.worker_id)], ['Status', latest.status]],
      table: 'journey_executions',
    });
  }
  if (isObserved(hold)) steps.push({
    id: 'hold', label: hold.confirmed_at ? 'Booking confirmed' : 'Hold recorded', service: 'Amazon Aurora',
    headline: hold.hold_records === 1
      ? 'One hold is recorded in the database.' : `${hold.hold_records} hold records in this journey.`,
    facts: [['Booking', hold.booking_id], ['Trip', recorded(hold.package_id)],
      ['Total', hold.total_amount ? `$${Number(hold.total_amount).toLocaleString('en-US')}` : 'Not recorded']],
    table: 'bookings',
  });
  return steps;
}
