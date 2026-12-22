import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { EMPTY_FILTERS, useMeridianShowcase } from '../useMeridianShowcase';
import { fetchHealth, fetchMemoryProfile, fetchProducts, sendChatMessage } from '../../../api/client';

vi.mock('../../../api/client', () => ({
  fetchHealth: vi.fn(), fetchMemoryProfile: vi.fn(), fetchProducts: vi.fn(), sendChatMessage: vi.fn(),
  processOrder: vi.fn(), readHold: vi.fn(), readBooking: vi.fn(), confirmBooking: vi.fn(),
  deleteMemoryFact: vi.fn(), updateMemoryFact: vi.fn(),
}));

vi.mock('../../lib/tripWorkspace', async importOriginal => ({
  ...(await importOriginal<typeof import('../../lib/tripWorkspace')>()),
  loadTripWorkspace: () => ({ savedTrips: [], compareTrips: [] }),
  saveTripWorkspace: vi.fn(),
}));

const tokyo = {
  product_id: 'CTY-002', name: 'Tokyo Neon Nights', price: 2500, brand: 'Meridian', category: 'city',
  description: '', image_url: '', available_sizes: ['5 nights', '7 nights'],
  availability: { '5 nights': 10, '7 nights': 7 },
};

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  window.history.replaceState(null, '', '/showcase');
  vi.mocked(fetchHealth).mockResolvedValue({ status: 'healthy' });
  vi.mocked(fetchMemoryProfile).mockResolvedValue({ traveler_id: 'trv_meridian_demo', profile: { party_size: 2 }, facts: [] });
  vi.mocked(fetchProducts).mockResolvedValue([tokyo]);
});

const DECORATED = 'Trips to Tokyo (for 3 travelers, with spa access included)';

async function sendWithFilters() {
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.travelersCount).toBe(2));
  act(() => result.current.setChatFilters({ ...EMPTY_FILTERS, travelers: 3, spa: true }));
  await act(async () => { await result.current.submitPrompt('Trips to Tokyo', 1); });
  return result;
}

const sentMessages = () => vi.mocked(sendChatMessage).mock.calls.map(([body]) => body.message);

describe('Retry sends the same words', () => {
  it('does not add the filters again after each failure', async () => {
    vi.mocked(sendChatMessage).mockRejectedValue(new TypeError('Failed to fetch'));
    const result = await sendWithFilters();
    await act(async () => { await result.current.replayLastPrompt(); });
    await act(async () => { await result.current.replayLastPrompt(); });
    expect(sentMessages()).toEqual([DECORATED, DECORATED, DECORATED]);
  });

  it('keeps the filters after a success has cleared them', async () => {
    vi.mocked(sendChatMessage).mockResolvedValue({ message: 'Options.', conversation_id: 'c', products: [], activities: [] });
    const result = await sendWithFilters();
    expect(result.current.chatFilters).toEqual(EMPTY_FILTERS);
    await act(async () => { await result.current.replayLastPrompt(); });
    expect(sentMessages()).toEqual([DECORATED, DECORATED]);
  });
});
