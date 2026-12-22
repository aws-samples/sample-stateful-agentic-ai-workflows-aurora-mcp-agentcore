import type { LongTermMemoryFact, Product, TravelerProfile } from '../../types';
import type { RecoveryEvidence, RecoveryStage } from './recoveryState';

/** The words the recovery options and their summary share. */

export function money(price: number): string {
  return `$${price.toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
}

export function durationLabel(product: Product): string {
  return product.available_sizes?.[0] ?? 'Flexible duration';
}

function inventoryDetails(product: Product): {
  count: number;
  durations: number;
} {
  const entries = Object.entries(product.availability ?? {}).filter(
    ([, value]) => Number(value) > 0,
  );
  return {
    count: entries.reduce((sum, [, value]) => sum + Number(value), 0),
    durations: entries.length,
  };
}

export function availabilityLabel(
  product: Product,
  availabilityObserved: boolean,
): string {
  if (!availabilityObserved) return 'Places not checked yet';
  const inventory = inventoryDetails(product);
  if (!inventory.durations) return 'Duration inventory checked';
  return `${inventory.count} places across ${inventory.durations} stay${
    inventory.durations === 1 ? '' : 's'
  }`;
}

function cleanPreference(value?: string | null): string | null {
  if (!value) return null;
  const trimmed = value
    .trim()
    .replace(/^boutique\s*>\s*chain$/i, 'Boutique hotels');
  if (!trimmed || trimmed.length > 28) return null;
  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
}

export function preferenceChips(
  evidence: RecoveryEvidence,
  facts: LongTermMemoryFact[],
  profile: TravelerProfile | null,
): string[] {
  const chips: string[] = [];
  if (evidence.memoryObserved) {
    const seat = cleanPreference(profile?.seat_preference);
    if (seat) chips.push(seat);

    const usefulFact = facts.find((fact) =>
      /seat|arrival|lodging|hotel|travel_style|trip_goal/i.test(fact.key),
    );
    const factValue = cleanPreference(usefulFact?.value);
    if (factValue && !chips.includes(factValue)) chips.push(factValue);

    chips.push('Context recalled');
  }
  if (evidence.loyaltyObserved) chips.push('Loyalty context');
  return chips.length ? chips.slice(0, 3) : ['Preference match pending'];
}

export function travelerContextReasons(
  evidence: RecoveryEvidence,
  facts: LongTermMemoryFact[],
  profile: TravelerProfile | null,
): { label: string; detail: string }[] {
  if (!evidence.memoryObserved) return [];
  const byKey = new Map(facts.map((fact) => [fact.key, fact.value]));
  const reasons: { label: string; detail: string }[] = [];
  const dietaryNotes = profile?.dietary_notes ?? byKey.get('dietary_notes');
  const shellfishNote = byKey.get('shellfish_allergy');
  if (dietaryNotes || shellfishNote) {
    reasons.push({
      label: 'Saved dietary note',
      detail: dietaryNotes || `Shellfish allergy: ${shellfishNote}`,
    });
  }
  const lodging =
    byKey.get('lodging_preference') ??
    byKey.get('lodging_style') ??
    byKey.get('travel_style');
  if (lodging) {
    reasons.push({
      label: 'Stay preference',
      detail: cleanPreference(lodging) ?? lodging,
    });
  }
  const seat = cleanPreference(profile?.seat_preference);
  if (seat) {
    reasons.push({
      label: 'Long-haul comfort',
      detail: `${seat} saved in the traveler profile`,
    });
  }
  if (evidence.loyaltyObserved) {
    reasons.push({
      label: 'Loyalty context',
      detail: 'Loyalty context was read. Partner benefits still need confirmation.',
    });
  }
  return reasons.slice(0, 3);
}

export function stageBadge(stage: RecoveryStage): string {
  if (stage === 'ready') return 'Ready for review';
  if (stage === 'saved') return 'Shortlist saved';
  if (stage === 'running') return 'Ranking live options';
  return 'Awaiting recovery';
}
