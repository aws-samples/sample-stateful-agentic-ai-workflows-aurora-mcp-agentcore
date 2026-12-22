import { describe, expect, it } from 'vitest';
import type { Product } from '../../../types';
import { tripHeadline } from '../tripHeadline';

const trip = (destination?: string) => ({ product_id: destination ?? 'x', destination }) as Product;

describe('tripHeadline', () => {
  it('names the shared place and the month the traveler asked for', () => {
    expect(tripHeadline('A slow week in Tokyo in OCTOBER', [trip('Tokyo'), trip('Tokyo')])).toBe('Tokyo in October');
    expect(tripHeadline('Lisbon in May', [trip('Lisbon')])).toBe('Lisbon in May');
  });
  it('names only the place when no month was asked for, and never reads the verb may as one', () => {
    expect(tripHeadline('We may visit Tokyo', [trip('Tokyo')])).toBe('Trips to Tokyo');
  });
  it('claims nothing for mixed, unknown or missing trips', () => {
    expect(tripHeadline('Tokyo or Paris', [trip('Tokyo'), trip('Paris')])).toBeNull();
    expect(tripHeadline('Tokyo', [trip()])).toBeNull();
    expect(tripHeadline('Tokyo', [])).toBeNull();
  });
});
