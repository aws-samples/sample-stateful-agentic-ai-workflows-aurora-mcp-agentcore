import { useState } from 'react';
import { ArrowRight, Database, PauseCircle, RotateCw, Search, Ticket, UserRoundCheck } from 'lucide-react';
import { evidenceTimeline, type TimelineIcon } from '../journey/evidenceTimeline';
import type { JourneyDocument } from '../journey/types';

const ICONS: Record<TimelineIcon, typeof Database> = {
  traveler: UserRoundCheck, search: Search, saved: Database, stopped: PauseCircle, resumed: RotateCw, hold: Ticket,
};

/** The recovery as steps to walk through: pick one, read what happened and where it is recorded. */
export function EvidenceTimeline({ document }: { document: JourneyDocument }) {
  const steps = evidenceTimeline(document);
  const [picked, setPicked] = useState<TimelineIcon | null>(null);
  if (!steps.length) return null;
  // The newest step leads until the reader picks one.
  const at = steps.findIndex(step => step.id === picked);
  const index = at < 0 ? steps.length - 1 : at;
  const step = steps[index];
  const next = steps[index + 1];
  const previous = steps[index - 1];
  return (
    <section className="mc-timeline" aria-label="Recovery step by step">
      <ol>
        {steps.map((item, position) => {
          const Icon = ICONS[item.id];
          return (
            <li key={item.id}>
              <button type="button" aria-current={position === index ? 'step' : undefined} onClick={() => setPicked(item.id)}>
                <span aria-hidden="true"><Icon size={19} /></span>
                <span><strong>{item.label}</strong><small>{item.service}</small></span>
              </button>
            </li>
          );
        })}
      </ol>
      <div className="mc-timeline-detail" aria-live="polite">
        <p>{step.service}, step {index + 1} of {steps.length}</p>
        <h2>{step.headline}</h2>
        <dl>{step.facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
        <p>Read from <code>{step.table}</code></p>
        <div>
          {next && <button type="button" className="mc-session-primary" onClick={() => setPicked(next.id)}>
            Next step<ArrowRight size={17} aria-hidden="true" /></button>}
          {previous && <button type="button" className="mc-text-button" onClick={() => setPicked(previous.id)}>Previous step</button>}
        </div>
      </div>
    </section>
  );
}
