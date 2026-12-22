import type { Product } from '../../types';

const MONTH = /\b(january|february|march|april|june|july|august|september|october|november|december)\b|\bin (may)\b/i;

/** The place, and the month when the traveler named one, that every shown trip shares. */
export function tripHeadline(request: string | undefined, trips: Product[]): string | null {
  const places = new Set(trips.map(trip => trip.destination?.trim()).filter(Boolean));
  if (places.size !== 1) return null;
  const [place] = places;
  const named = request?.match(MONTH);
  const month = named?.[1] ?? named?.[2];
  return month ? `${place} in ${month[0].toUpperCase()}${month.slice(1).toLowerCase()}` : `Trips to ${place}`;
}
