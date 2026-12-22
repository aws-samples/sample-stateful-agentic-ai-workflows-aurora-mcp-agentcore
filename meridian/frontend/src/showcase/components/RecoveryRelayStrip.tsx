import { Cpu } from 'lucide-react';
import { AuroraIcon } from './ServiceMark';
import type { RecoveryRelay } from '../lib/recoveryRelay';

function Worker({ name, status, active }: { name: string; status: string; active: boolean }) {
  return (
    <div className={`mc-relay-worker${active ? ' is-active' : ''}`}>
      <span aria-hidden="true"><Cpu size={20} /></span>
      <div><strong>{name}</strong><small>{status}</small></div>
    </div>
  );
}

/** The saved step passing from the worker that wrote it to the one that resumes from it. */
export function RecoveryRelayStrip({ relay }: { relay: RecoveryRelay }) {
  return (
    <section className={`mc-relay is-${relay.position}`} aria-label="Worker handoff">
      <Worker name="First worker" {...relay.first} />
      <div className="mc-relay-lane">
        <span className="mc-relay-step"><AuroraIcon size={17} aria-hidden="true" />Saved step</span>
      </div>
      <Worker {...relay.next} />
    </section>
  );
}
