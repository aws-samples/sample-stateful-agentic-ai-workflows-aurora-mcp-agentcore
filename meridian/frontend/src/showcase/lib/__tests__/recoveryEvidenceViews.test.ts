import { describe, expect, it } from 'vitest';
import { evidenceTimeline } from '../../journey/evidenceTimeline';
import type { JourneyDocument, JourneyExecution } from '../../journey/types';
import { deriveRecoveryRelay } from '../recoveryRelay';

const NOW = Date.parse('2026-10-28T12:00:00Z');
const run = (attempt: number, microvm: string, status: string, lease: string | null = null): JourneyExecution => ({
  execution_id: `exe_${attempt}`, attempt, worker_id: microvm, microvm_id: microvm, status,
  started_at: null, ended_at: null, lease_expires_at: lease,
});
const none = { status: 'unavailable' as const, reason: 'none' };
const seen = <T>(value: T) => ({ status: 'observed', source: 's', ...value });

function journey(items: JourneyExecution[], extra: object = {}) {
  return {
    journey_id: 'j', traveler_id: 'trv', status: 'active', active_thread_id: 't',
    snapshot_store: { kind: 'Aurora', durable: true }, executions: seen({ items }),
    snapshot: seen({ thread_id: 't', snapshot_id: 'snap', parent_snapshot_id: null, committed_at: null }),
    recommendations: none, selected_plan: none, pending_decision: none, conversation: none,
    authorization: none, hold: none, rls: none, ...extra,
  } as unknown as JourneyDocument;
}
const resumed = seen({ conversation_id: 't', workflow_status: 'resumed', resumed_from_snapshot: 'snap', execution_id: 'exe_2' });
const relay = (document: JourneyDocument | null, options: Partial<Parameters<typeof deriveRecoveryRelay>[0]> = {}) =>
  deriveRecoveryRelay({ document, stage: 'saved', stepSaved: true, resuming: false, now: NOW, ...options });

describe('the worker handoff', () => {
  it('shows nothing before a step is saved', () => {
    expect(relay(null, { stepSaved: false })).toBeNull();
  });
  it('leaves the step with the first worker until something reads it', () => {
    expect(relay(journey([run(1, 'vm-a', 'paused')]))).toMatchObject({ position: 'first', next: { status: 'Not started' } });
  });
  it('says the session ended only when a stop or an abandoned run is recorded', () => {
    expect(relay(journey([run(1, 'vm-a', 'paused')]))!.first.status).toBe('Saved its step');
    expect(relay(journey([run(1, 'vm-a', 'abandoned')]))!.first.status).toBe('Session ended');
    expect(relay(journey([run(1, 'vm-a', 'paused')], { session_stops: seen({ items: [{}] }) }))!.first.status).toBe('Session ended');
  });
  it('moves the step while the resume request is in flight', () => {
    expect(relay(null, { stage: 'running', resuming: true })!.position).toBe('between');
  });
  it('calls a second run a new worker only when the microVM changed', () => {
    const live = '2026-10-28T12:01:00Z';
    expect(relay(journey([run(1, 'vm-a', 'paused'), run(2, 'vm-b', 'running', live)]))!.next)
      .toEqual({ name: 'New worker', status: 'Running', active: true });
    expect(relay(journey([run(1, 'vm-a', 'paused'), run(2, 'vm-a', 'succeeded')], { workflow: resumed }))!.next)
      .toEqual({ name: 'Same worker, new run', status: 'Finished', active: true });
  });
  it('does not call an unverified second run finished', () => {
    expect(relay(journey([run(1, 'vm-a', 'paused'), run(2, 'vm-b', 'failed')]))!.next)
      .toEqual({ name: 'New worker', status: 'Run failed', active: false });
  });
});

describe('the evidence timeline', () => {
  it('lists only what Aurora recorded, in order', () => {
    const document = journey([run(1, 'vm-a', 'paused'), run(2, 'vm-b', 'succeeded')], {
      workflow: resumed, authorization: seen({ decision: 'allow', reason: 'binding' }),
      hold: seen({ booking_id: 'HLD-1', package_id: 'TKY-005', total_amount: '5598.00', hold_records: 1 }),
    });
    const steps = evidenceTimeline(document);
    expect(steps.map(step => step.id)).toEqual(['traveler', 'saved', 'resumed', 'hold']);
    expect(steps[2].headline).toBe('A new worker picked up the saved step.');
    expect(steps[3].facts).toContainEqual(['Total', '$5,598']);
  });
  it('does not claim a resume without its receipt, or an allowed traveler who was refused', () => {
    const steps = evidenceTimeline(journey([run(1, 'vm-a', 'paused'), run(2, 'vm-b', 'running')], {
      authorization: seen({ decision: 'deny', reason: 'no binding' }),
    }));
    expect(steps[0].headline).toBe('The traveler was refused.');
    expect(steps.find(step => step.id === 'resumed')!.headline).toContain('not verified yet');
  });
  it('is empty for a journey with no records', () => {
    expect(evidenceTimeline(journey([], { snapshot: none }))).toEqual([]);
  });
});
