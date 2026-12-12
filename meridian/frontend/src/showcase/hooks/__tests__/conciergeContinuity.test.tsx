import type { JourneyDocument } from '../../journey/types';
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useMeridianShowcase } from '../useMeridianShowcase';
import { deriveRecoveryStage } from '../../lib/recoveryState';
import { ApiError } from '../../../api/request';
import { deleteMemoryFact, fetchHealth, fetchMemoryProfile, fetchProducts, processOrder, readHold, readBooking, sendChatMessage, updateMemoryFact } from '../../../api/client';

vi.mock('../../../api/client', () => ({
  fetchHealth: vi.fn(), fetchMemoryProfile: vi.fn(), fetchProducts: vi.fn(), sendChatMessage: vi.fn(),
  processOrder: vi.fn(), readHold: vi.fn(), readBooking: vi.fn(), deleteMemoryFact: vi.fn(), updateMemoryFact: vi.fn(),
}));

vi.mock('../../lib/tripWorkspace', async importOriginal => ({
  ...(await importOriginal<typeof import('../../lib/tripWorkspace')>()),
  loadTripWorkspace: () => ({ savedTrips: [], compareTrips: [] }),
  saveTripWorkspace: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  window.history.replaceState(null, '', '/showcase');
  vi.mocked(readHold).mockReset().mockResolvedValue({ message: 'Not recorded yet.', activities: [] });
  vi.mocked(readBooking).mockReset().mockResolvedValue({ message: 'Read.', activities: [] });
  vi.mocked(fetchHealth).mockResolvedValue({ status: 'healthy' });
  vi.mocked(fetchMemoryProfile).mockResolvedValue({ traveler_id: 'trv_meridian_demo', profile: { home_airport: 'JFK' }, facts: [] });
  vi.mocked(fetchProducts).mockResolvedValue([]);
  vi.mocked(sendChatMessage).mockResolvedValue({ message: 'Here are your options.', conversation_id: 'production-thread', products: [], activities: [] });
});

describe('Concierge request context', () => {
  it('sends the displayed party size to managed chat and preserves an explicit override', async () => {
    vi.mocked(fetchMemoryProfile).mockResolvedValue({ traveler_id: 'trv_meridian_demo', profile: { party_size: 2 }, facts: [] });
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.travelersCount).toBe(2));
    await act(async () => { await result.current.submitPrompt('Recall my plan', 4); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ phase: 4, travelers_count: 2 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
    act(() => result.current.setChatFilters({ ...result.current.chatFilters, travelers: 3 }));
    await act(async () => { await result.current.submitPrompt('Plan for three', 4); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ travelers_count: 3 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
    await act(async () => { await result.current.submitPrompt('Keep the same party', 4); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ travelers_count: 3 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });

  it('waits for context authorization instead of submitting a context-off turn while connecting', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    act(() => result.current.setSelectedPhase(4));
    let finish!: (value: Awaited<ReturnType<typeof fetchMemoryProfile>>) => void;
    vi.mocked(fetchMemoryProfile).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    let pending!: Promise<void>;
    act(() => { pending = result.current.setMemoryEnabled(true); });
    await act(async () => { await result.current.submitPrompt('Recall my plan'); });
    expect(sendChatMessage).not.toHaveBeenCalled();
    expect(result.current.error).toMatch(/finish connecting/);
    await act(async () => {
      finish({ traveler_id: 'trv_meridian_demo', profile: { party_size: 2 }, facts: [] });
      await pending;
    });
    await act(async () => { await result.current.submitPrompt('Recall my plan'); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ memory_enabled: true, travelers_count: 2 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });

  it.each(['update', 'delete'] as const)('refreshes the displayed budget after a preference %s', async action => {
    vi.mocked(fetchMemoryProfile).mockResolvedValue({
      traveler_id: 'trv_meridian_demo', profile: { party_size: 2 },
      facts: [{ key: 'budget_cap', value: '$3,200' }], budget_ceiling_per_traveler_cents: 320000,
    });
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.budgetCeilingPerTravelerCents).toBe(320000));
    await act(async () => { await result.current.setMemoryEnabled(true); });
    vi.mocked(updateMemoryFact).mockResolvedValue({ key: 'budget_cap', value: '$2,000' });
    vi.mocked(deleteMemoryFact).mockResolvedValue(undefined);
    vi.mocked(fetchMemoryProfile).mockResolvedValue({
      traveler_id: 'trv_meridian_demo', profile: { party_size: 2 },
      facts: action === 'update' ? [{ key: 'budget_cap', value: '$2,000' }] : [],
      budget_ceiling_per_traveler_cents: action === 'update' ? 200000 : null,
    });
    await act(async () => {
      if (action === 'update') await result.current.updateMemoryPreference('budget_cap', '$2,000');
      else await result.current.deleteMemoryPreference('budget_cap');
    });
    await waitFor(() => expect(result.current.budgetCeilingPerTravelerCents).toBe(action === 'update' ? 200000 : null));
    expect(result.current.previewFacts.some(fact => fact.value === '$3,200')).toBe(false);
  });

  it('carries the server flag that a saved budget is unclear', async () => {
    vi.mocked(fetchMemoryProfile).mockResolvedValue({
      traveler_id: 'trv_meridian_demo', profile: { party_size: 2 },
      facts: [{ key: 'budget_cap', value: '$75 or $5000' }],
      budget_ceiling_per_traveler_cents: null, budget_unclear: true,
    });
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.budgetUnclear).toBe(true));
    expect(result.current.budgetCeilingPerTravelerCents).toBeNull();
  });

  it('shows the dollar prompt the server gives when a budget has no dollar amount', async () => {
    const prompt = 'Enter the budget as a dollar amount, for example $75 per traveler.';
    vi.mocked(updateMemoryFact).mockRejectedValue(new ApiError(prompt, 422, true));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.setMemoryEnabled(true); });
    await act(async () => { await result.current.updateMemoryPreference('budget_cap', 'flexible'); });
    expect(result.current.memoryMutationError).toBe(prompt);
  });

  it('keeps the generic message for a preference update the server did not word', async () => {
    vi.mocked(updateMemoryFact).mockRejectedValue(new ApiError('Request failed (503).', 503, false));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.setMemoryEnabled(true); });
    await act(async () => { await result.current.updateMemoryPreference('budget_cap', '$75'); });
    expect(result.current.memoryMutationError).toBe('That preference could not be updated. Try again.');
  });

  it.each(['disable', 'phase'] as const)('ignores a pending memory read after %s', async action => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    act(() => result.current.setSelectedPhase(4));
    let resolveProfile!: (value: Awaited<ReturnType<typeof fetchMemoryProfile>>) => void;
    vi.mocked(fetchMemoryProfile).mockImplementationOnce(() => new Promise(resolve => { resolveProfile = resolve; }));
    let pending!: Promise<void>;
    act(() => { pending = result.current.setMemoryEnabled(true); });
    if (action === 'phase') act(() => result.current.setSelectedPhase(1));
    else await act(async () => { await result.current.setMemoryEnabled(false); });
    await act(async () => {
      resolveProfile({ traveler_id: 'trv_meridian_demo', profile: { home_airport: 'JFK' }, facts: [{ key: 'seat', value: 'window', confidence: 1 }] });
      await pending;
    });
    expect(result.current.memoryEnabled).toBe(false);
    expect(result.current.memoryLoading).toBe(false);
    expect(result.current.memoryFacts).toEqual([]);
    expect(result.current.travelerProfile).toBeNull();
  });

  it('uses recalled context and the same production conversation without advancing the ladder', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile?.home_airport).toBe('JFK'));
    await act(async () => { await result.current.submitPrompt('Plan Tokyo', 4); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ phase: 4, memory_enabled: true }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
    expect(result.current.selectedPhase).toBe(1);
    expect(result.current.memoryEnabled).toBe(false);
    await act(async () => { await result.current.submitPrompt('Make it quieter', 4); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_id: 'production-thread', phase: 4 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });

  it('keeps a normal SQL ladder request free of traveler memory', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.submitPrompt('City trips under $2000'); });
    const request = vi.mocked(sendChatMessage).mock.calls[0][0];
    expect(request.phase).toBe(1);
    expect(request).not.toHaveProperty('customer_id');
    expect(request).not.toHaveProperty('memory_enabled');
    expect(request).not.toHaveProperty('conversation_id');
  });

  it('authorizes product memory even when the opening profile is unavailable', async () => {
    vi.mocked(fetchMemoryProfile).mockResolvedValue({ traveler_id: 'trv_meridian_demo', facts: [] });
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.submitPrompt('Remember my trip', 4); });
    expect(result.current.previewProfile).toBeNull();
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({
      phase: 4, experience: 'concierge', memory_enabled: true,
    }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
    expect(result.current.memoryEnabled).toBe(false);
  });

  it('keeps a recovery review read-only when replaying its original request', async () => {
    vi.mocked(sendChatMessage).mockResolvedValueOnce({
      message: 'Review a recovery plan.', activities: [], recovery_request: 'Rework my canceled trip and check availability.',
    });
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.submitPrompt('Rework my canceled trip and check availability.', 4); });
    expect(result.current.recoveryRequest).toContain('Rework');
    await act(async () => { await result.current.submitPrompt(result.current.recoveryRequest!, 5, { reviewOnly: true, intent: 'recovery' }); });
    expect(result.current.recoveryRequest).toBeNull();
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ phase: 5, review_only: true, intent: 'recovery' }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
    await act(async () => { await result.current.replayLastPrompt(); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ phase: 5, review_only: true, intent: 'recovery', resume: undefined }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });

  it('sends the recovery intent only when the launching action sets it', async () => {
    vi.mocked(sendChatMessage).mockResolvedValue({
      message: 'Paused for review.', activities: [], conversation_id: 'phase5-thread',
    });
    const words = 'My flight was canceled. Rework my Tokyo trip and check availability.';
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.submitPrompt(words, 5); });
    expect(vi.mocked(sendChatMessage).mock.calls[0][0]).not.toHaveProperty('intent');
    await act(async () => {
      await result.current.submitPrompt(words, 5, { intent: 'recovery' });
    });
    expect(sendChatMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ phase: 5, intent: 'recovery' }),
      expect.any(AbortSignal), expect.any(Function), expect.any(Function),
    );
    await act(async () => { await result.current.replayLastPrompt(); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ phase: 5, intent: 'recovery' }),
      expect.any(AbortSignal), expect.any(Function), expect.any(Function),
    );
  });

  it('keeps the recovery intent of a prompt put in the composer, only for that exact text', async () => {
    vi.mocked(sendChatMessage).mockResolvedValue({
      message: 'Paused for review.', activities: [], conversation_id: 'phase5-thread',
    });
    const story = 'My JFK-to-Tokyo flight was canceled. Rework the trip, then check duration availability for the best three options.';
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.applyPhaseExample(story, false, 5, { intent: 'recovery' }); });
    await act(async () => { await result.current.submitPrompt(undefined, 5); });
    expect(vi.mocked(sendChatMessage).mock.calls[0][0]).toMatchObject({ phase: 5, intent: 'recovery' });

    await act(async () => { await result.current.applyPhaseExample(story, false, 5, { intent: 'recovery' }); });
    act(() => result.current.setCurrentPrompt(`${story} Also check hotels.`));
    await act(async () => { await result.current.submitPrompt(undefined, 5); });
    expect(vi.mocked(sendChatMessage).mock.calls[1][0]).not.toHaveProperty('intent');
  });

  it('drops a pending recovery intent when the phase changes or the send is not Phase 5', async () => {
    vi.mocked(sendChatMessage).mockResolvedValue({
      message: 'Here are trips.', activities: [], conversation_id: 'thread-x',
    });
    const story = 'My JFK-to-Tokyo flight was canceled. Rework the trip, then check duration availability for the best three options.';
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.applyPhaseExample(story, false, 5, { intent: 'recovery' }); });
    act(() => result.current.setSelectedPhase(4));
    act(() => result.current.setCurrentPrompt(story));
    await act(async () => { await result.current.submitPrompt(undefined, 4); });
    expect(vi.mocked(sendChatMessage).mock.calls[0][0]).toMatchObject({ phase: 4 });
    expect(vi.mocked(sendChatMessage).mock.calls[0][0]).not.toHaveProperty('intent');

    await act(async () => { await result.current.submitPrompt(story, 3, { intent: 'recovery' }); });
    expect(vi.mocked(sendChatMessage).mock.calls[1][0]).not.toHaveProperty('intent');
  });

  it('sends the chosen package with the resume of a paused recovery', async () => {
    vi.mocked(sendChatMessage).mockResolvedValueOnce({
      message: 'Paused for review.', activities: [], conversation_id: 'phase5-thread',
      workflow_status: 'paused',
    });
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.submitPrompt('My flight was canceled. Rework my Tokyo trip.', 5); });
    await act(async () => {
      await result.current.submitPrompt('Resume workflow from the saved step', 5, { selectedPackageId: 'CTY-002' });
    });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({
      phase: 5, resume: true, selected_package_id: 'CTY-002', conversation_id: 'phase5-thread',
    }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });

  it('inspects the phase that produced a concierge reply without losing the run', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.submitPrompt('Plan Tokyo', 4); });
    const messages = result.current.messages;
    const trace = result.current.traceSpans;
    expect(result.current.selectedPhase).toBe(1);
    expect(result.current.lastRequestPhase).toBe(4);
    act(() => result.current.inspectCurrentRun());
    expect(result.current.selectedPhase).toBe(4);
    expect(result.current.messages).toBe(messages);
    expect(result.current.traceSpans).toBe(trace);
    expect(result.current.conversationId).toBe('production-thread');
    expect(sendChatMessage).toHaveBeenCalledOnce();
    act(() => result.current.clearChat());
    expect(result.current.lastRequestPhase).toBeNull();
  });

  it('starts a fresh SQL demonstration when explicitly selected after a concierge run', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.submitPrompt('Plan Tokyo', 4); });
    act(() => result.current.setSelectedPhase(1));
    expect(result.current.selectedPhase).toBe(1);
    expect(result.current.lastRequestPhase).toBeNull();
    expect(result.current.messages).toEqual([]);
    expect(result.current.conversationId).toBeNull();
  });

  it('starts a separate ladder turn after returning from Concierge without clicking a phase', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await act(async () => { await result.current.submitPrompt('Plan Tokyo', 4); });
    expect(result.current.selectedPhase).toBe(1);
    vi.mocked(sendChatMessage).mockResolvedValueOnce({ message: 'SQL catalog results.', activities: [] });
    await act(async () => { await result.current.submitPrompt('City trips under $2000'); });
    const requests = vi.mocked(sendChatMessage).mock.calls;
    const request = requests[requests.length - 1][0];
    expect(request.phase).toBe(1);
    expect(request).not.toHaveProperty('conversation_id');
    expect(result.current.conversationId).toBeNull();
    expect(result.current.lastRequestPhase).toBe(1);
    expect(result.current.messages.map(message => message.text)).toEqual(['City trips under $2000', 'SQL catalog results.']);
  });

  it('reruns a concierge request in Production while inspecting its evidence', async () => {
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
    await act(async () => { await result.current.submitPrompt('Plan Tokyo', 4); });
    expect(result.current.selectedPhase).toBe(1);
    await act(async () => { await result.current.replayLastPrompt(); });
    expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({
      phase: 4, memory_enabled: true, conversation_id: 'production-thread',
    }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  });
});


it('uses the same party for estimates and holds before and after clearing per-turn filters', async () => {
  vi.mocked(fetchMemoryProfile).mockResolvedValue({ traveler_id: 'trv_meridian_demo', profile: { party_size: 2 }, facts: [] });
  vi.mocked(processOrder).mockResolvedValue({ message: 'Held', activities: [] });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.travelersCount).toBe(2));
  const product = { product_id: 'tokyo', name: 'Tokyo', price: 100, brand: 'Meridian', category: 'city', description: '', image_url: '', available_sizes: ['5 nights'] };
  await act(async () => { await result.current.holdTrip(product); });
  expect(processOrder).toHaveBeenLastCalledWith(expect.objectContaining({ quantity: 2 }), expect.any(AbortSignal), expect.any(Function));
  act(() => result.current.setChatFilters({ ...result.current.chatFilters, travelers: 3 }));
  await act(async () => { await result.current.submitPrompt('Plan Tokyo', 5); });
  expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ travelers_count: 3 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
  expect(result.current.chatFilters.travelers).toBe(0);
  expect(result.current.travelersCount).toBe(3);
  await act(async () => { await result.current.holdTrip(product); });
  expect(processOrder).toHaveBeenLastCalledWith(expect.objectContaining({ quantity: 3 }), expect.any(AbortSignal), expect.any(Function));
});

it('retains a confirmed hold and workflow evidence without placing it again on reopen', async () => {
  const product = { product_id: 'tokyo', name: 'Tokyo', price: 100, brand: 'Meridian', category: 'city', description: '', image_url: '', available_sizes: ['5 nights'] };
  const order = { order_id: 'HLD-existing', items: [{ product_id: 'tokyo', name: 'Tokyo', quantity: 2, unit_price: 100 }], subtotal: 200, tax: 0, shipping: 0, total: 200, status: 'held', hold_expires_at: new Date(Date.now() + 43200000).toISOString() };
  vi.mocked(processOrder).mockResolvedValue({ message: 'Held', order, activities: [] });
  vi.mocked(sendChatMessage).mockResolvedValue({ message: 'Paused', workflow_status: 'paused', conversation_id: 'same-thread', activities: [{ id: 'saved', timestamp: new Date().toISOString(), activity_type: 'tool_call', title: 'Snapshot saved: AuroraSnapshotStorage.write', telemetry: { category: 'memory_short', component: 'Aurora workflow_snapshots', status: 'ok', fields: [{ label: 'snapshot_durable', value: 'true' }] } }] });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  act(() => result.current.setSelectedPhase(5));
  await act(async () => { await result.current.submitPrompt('My flight was canceled. Rework the trip.', 5); });
  const snapshotTrace = result.current.traceSpans;
  await act(async () => { await result.current.holdTrip(product); });
  expect(result.current.traceSpans).toEqual(expect.arrayContaining(snapshotTrace));
  expect(result.current.conversationId).toBe('same-thread');
  act(() => result.current.closeTripDetails());
  act(() => result.current.openTripDetails(product));
  await act(async () => { await result.current.holdTrip(product); });
  expect(processOrder).toHaveBeenCalledTimes(1);
  act(() => result.current.clearChat());
  expect(result.current.tripHolds).toEqual([{ productId: 'tokyo', order }]);
});

it('keeps a late hold receipt without overwriting a new phase conversation', async () => {
  const product = { product_id: 'tokyo', name: 'Tokyo', price: 100, brand: 'Meridian', category: 'city', description: '', image_url: '', available_sizes: ['5 nights'] };
  let resolveHold!: (value: Awaited<ReturnType<typeof processOrder>>) => void;
  vi.mocked(processOrder).mockImplementation(() => new Promise(resolve => { resolveHold = resolve; }));
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  let pending!: Promise<void>;
  act(() => { pending = result.current.holdTrip(product); });
  act(() => result.current.setSelectedPhase(3));
  await act(async () => { await result.current.submitPrompt('A new question'); });
  const messages = result.current.messages;
  const traces = result.current.traceSpans;
  await act(async () => {
    resolveHold({ message: 'Old hold reply', activities: [], order: { order_id: 'HLD-late', items: [], subtotal: 100, tax: 0, shipping: 0, total: 100, status: 'held', hold_expires_at: new Date(Date.now() + 43200000).toISOString() } });
    await pending;
  });
  expect(result.current.tripHolds[0].order.order_id).toBe('HLD-late');
  expect(result.current.messages).toEqual(messages);
  expect(result.current.traceSpans).toEqual(traces);
});


it.each(['Resume workflow from the saved step', 'Resume workflow from snapshot'])('restores a saved recovery and sends "%s" to its original thread', async (prompt) => {
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  const document = {
    traveler_id: 'trv_meridian_demo', active_thread_id: 'saved-thread',
    workflow: { status: 'observed', source: 'snapshot', conversation_id: 'saved-thread',
      query: 'I need a different way to Tokyo.', message: 'Shortlist saved.', recovery: true,
      workflow_status: 'paused', next_nodes: ['availability'], activities: [], travelers_count: 3 },
    recommendations: { status: 'observed', source: 'snapshot', items: [] },
  } as unknown as JourneyDocument;
  act(() => result.current.restoreJourney(document));
  expect(result.current.selectedPhase).toBe(5);
  expect(result.current.workflowStatus).toBe('paused');
  expect(deriveRecoveryStage(result.current)).toBe('saved');
  expect(result.current.travelersCount).toBe(3);
  await act(async () => { await result.current.submitPrompt(prompt); });
  expect(sendChatMessage).toHaveBeenLastCalledWith(expect.objectContaining({ resume: true, conversation_id: 'saved-thread', travelers_count: 3 }), expect.any(AbortSignal), expect.any(Function), expect.any(Function));
});

it('does not treat a read-only search mentioning a canceled flight as a recovery', async () => {
  vi.mocked(sendChatMessage).mockResolvedValueOnce({
    message: 'Trips.', activities: [], conversation_id: 'phase5-thread', workflow_status: 'complete',
  });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  await act(async () => { await result.current.submitPrompt('My flight was canceled.', 5); });
  expect(deriveRecoveryStage(result.current)).toBe('action');
});

it('keeps the ranking and opens the package the recovery holds, not the top-ranked one', async () => {
  vi.mocked(sendChatMessage).mockResolvedValueOnce({
    message: 'Held.', activities: [], conversation_id: 'phase5-thread', workflow_status: 'resumed',
    workflow_plan_package_id: 'KYO-001', products: [
    { product_id: 'TKY-003', name: 'Tokyo Culture Week', price: 1949 },
    { product_id: 'KYO-001', name: 'Kyoto Rail Extension', price: 2100 },
    { product_id: 'OSA-002', name: 'Osaka Food Weekend', price: 1500 },
  ],
  } as unknown as Awaited<ReturnType<typeof sendChatMessage>>);
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  await act(async () => { await result.current.submitPrompt('My flight was canceled. Rework my Tokyo trip.', 5); });
  expect(sendChatMessage).toHaveBeenCalledTimes(1);
  expect(result.current.recommendations.map(p => p.product_id)).toEqual(['TKY-003', 'KYO-001', 'OSA-002']);
  expect(result.current.workflowPlanPackageId).toBe('KYO-001');
  expect(result.current.selectedTrip?.product_id).toBe('KYO-001');
});

it('restores the held package of a saved recovery after a refresh', async () => {
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  const document = {
    traveler_id: 'trv_meridian_demo', active_thread_id: 'saved-thread',
    workflow: { status: 'observed', source: 'snapshot', conversation_id: 'saved-thread',
      query: 'My Tokyo flight was canceled. Rework the trip.', message: 'Held.',
      workflow_status: 'resumed', next_nodes: [], activities: [], travelers_count: 2 },
    recommendations: { status: 'observed', source: 'snapshot', items: [
    { product_id: 'TKY-003', name: 'Tokyo Culture Week', price: 1949 },
    { product_id: 'KYO-001', name: 'Kyoto Rail Extension', price: 2100 },
    { product_id: 'OSA-002', name: 'Osaka Food Weekend', price: 1500 },
  ] },
    selected_plan: { status: 'observed', source: 'snapshot:saved-thread#channel:hold_package', package_id: 'OSA-002' },
  } as unknown as JourneyDocument;
  act(() => result.current.restoreJourney(document));
  expect(result.current.workflowPlanPackageId).toBe('OSA-002');
  expect(result.current.selectedTrip?.product_id).toBe('OSA-002');
  expect(result.current.recommendations[0].product_id).toBe('TKY-003');
});

it.each(['phase', 'clear'])('ignores late responses after %s and leaves newer loading state alone', async (action) => {
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  let resolveOld!: (value: Awaited<ReturnType<typeof sendChatMessage>>) => void;
  vi.mocked(sendChatMessage).mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }));
  let oldRequest!: Promise<void>;
  act(() => { oldRequest = result.current.submitPrompt('Old SQL question'); });
  const oldSignal = vi.mocked(sendChatMessage).mock.calls[0][1];
  act(() => action === 'phase' ? result.current.setSelectedPhase(3) : result.current.clearChat());
  expect(oldSignal?.aborted).toBe(true);
  expect(result.current.isLoading).toBe(false);
  await act(async () => { await result.current.submitPrompt('Current question'); });
  await act(async () => { resolveOld({ message: 'Stale SQL result', activities: [], conversation_id: 'old-thread' }); await oldRequest; });
  expect(result.current.messages.map(message => message.text).join(' ')).not.toContain('Stale SQL result');
  expect(result.current.conversationId).toBe('production-thread');
  expect(result.current.isLoading).toBe(false);
});

const healthyService = {
  status: 'healthy', bedrock_model_id: 'configured-model',
  embedding_model_id: 'configured-embedding', snapshot_store: 'Aurora workflow_snapshots',
};

describe('Live connection readiness', () => {
  it('checks health while idle, bounds catalog age and reads traveler context on focus', async () => {
    vi.useFakeTimers();
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    const { unmount } = renderHook(() => useMeridianShowcase());
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(1);
      expect(fetchProducts).toHaveBeenCalledTimes(1);
      expect(vi.mocked(fetchHealth).mock.calls.length).toBeGreaterThan(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(fetchProducts).toHaveBeenCalledTimes(2);
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(1);
      await act(async () => { window.dispatchEvent(new Event('focus')); });
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(2);
      expect(fetchProducts).toHaveBeenCalledTimes(2);
      unmount();
      await act(async () => { window.dispatchEvent(new Event('focus')); });
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('pauses idle checks in a hidden tab and refreshes once when returning', async () => {
    vi.useFakeTimers();
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    const { unmount } = renderHook(() => useMeridianShowcase());
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000); });
      expect(fetchHealth).toHaveBeenCalledTimes(1);
      hidden.mockReturnValue(false);
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new Event('focus'));
      });
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(2);
      expect(fetchProducts).toHaveBeenCalledTimes(2);
    } finally {
      hidden.mockRestore();
      unmount();
      vi.useRealTimers();
    }
  });

  it('does not let a successful SQL reply hide an unavailable traveler read', async () => {
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    vi.mocked(fetchMemoryProfile).mockRejectedValue(new Error('Traveler read unavailable'));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.connectionRefreshing).toBe(false));
    await act(async () => { await result.current.submitPrompt('City trips under $2,000'); });
    await waitFor(() => expect(result.current.connectionRefreshing).toBe(false));
    expect(result.current.backendStatus).toBe('offline');
    expect(result.current.connectionIssue).toBe('Traveler details are unavailable.');
  });

  it('lets a slow profile read finish without periodic polling canceling it', async () => {
    vi.useFakeTimers();
    let resolveProfile!: (value: Awaited<ReturnType<typeof fetchMemoryProfile>>) => void;
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    vi.mocked(fetchMemoryProfile).mockImplementationOnce(() => new Promise(resolve => { resolveProfile = resolve; }));
    const { result, unmount } = renderHook(() => useMeridianShowcase());
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(31000); });
      const signal = vi.mocked(fetchMemoryProfile).mock.calls[0][1];
      expect(signal?.aborted).toBe(false);
      expect(fetchMemoryProfile).toHaveBeenCalledTimes(1);
      expect(result.current.connectionRefreshing).toBe(true);
      await act(async () => {
        resolveProfile({ traveler_id: 'trv_meridian_demo', profile: { home_airport: 'JFK' }, facts: [] });
      });
      expect(result.current.backendStatus).toBe('online');
      expect(result.current.connectionRefreshing).toBe(false);
    } finally {
      unmount();
      vi.useRealTimers();
    }
  });

  it('still aborts a stalled readiness read and reports unavailable details', async () => {
    vi.useFakeTimers();
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    vi.mocked(fetchMemoryProfile).mockImplementationOnce((_, signal) => new Promise((__, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
    }));
    const { result, unmount } = renderHook(() => useMeridianShowcase());
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(45000); });
      expect(vi.mocked(fetchMemoryProfile).mock.calls[0][1]?.aborted).toBe(true);
      expect(result.current.connectionRefreshing).toBe(false);
      expect(result.current.backendStatus).toBe('offline');
      expect(result.current.connectionIssue).toBe('Traveler details are unavailable.');
    } finally {
      unmount();
      vi.useRealTimers();
    }
  });

  it.each(['catalog', 'profile'] as const)('does not report live when the %s read fails', async (dependency) => {
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    if (dependency === 'catalog') vi.mocked(fetchProducts).mockRejectedValueOnce(new Error('Unavailable'));
    else vi.mocked(fetchMemoryProfile).mockRejectedValueOnce(new Error('Unavailable'));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.connectionRefreshing).toBe(false));
    expect(result.current.backendStatus).toBe('offline');
    expect(result.current.connectionIssue).toContain('unavailable');
  });

  it('recovers failed opening reads without losing the current draft or enabling ladder memory', async () => {
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    vi.mocked(fetchProducts).mockRejectedValueOnce(new Error('Session expired'));
    vi.mocked(fetchMemoryProfile).mockRejectedValueOnce(new Error('Session expired'));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(result.current.connectionIssue).not.toBeNull());
    act(() => result.current.setCurrentPrompt('Keep my draft'));
    await act(async () => { await result.current.refreshConnection(); });
    expect(result.current.backendStatus).toBe('online');
    expect(result.current.connectionIssue).toBeNull();
    expect(result.current.previewProfile?.home_airport).toBe('JFK');
    expect(result.current.currentPrompt).toBe('Keep my draft');
    expect(result.current.memoryEnabled).toBe(false);
  });

  it('ignores a delayed failure from an older connection check', async () => {
    vi.mocked(fetchHealth).mockResolvedValue(healthyService);
    let rejectOld!: (reason: Error) => void;
    vi.mocked(fetchProducts).mockImplementationOnce(() => new Promise((_, reject) => { rejectOld = reject; }));
    const { result } = renderHook(() => useMeridianShowcase());
    await waitFor(() => expect(fetchProducts).toHaveBeenCalled());
    await act(async () => { await result.current.refreshConnection(); });
    expect(result.current.backendStatus).toBe('online');
    await act(async () => { rejectOld(new Error('Old failure')); });
    expect(result.current.backendStatus).toBe('online');
    expect(result.current.connectionIssue).toBeNull();
  });
});


it('addresses a recovery before dispatch and blocks blind replay after a lost response', async () => {
  vi.mocked(sendChatMessage).mockRejectedValueOnce(new Error('Connection lost'));
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  await act(async () => { await result.current.submitPrompt('My flight was canceled. Rework the trip.', 5); });
  const request = vi.mocked(sendChatMessage).mock.calls[0][0];
  expect(request.conversation_id).toMatch(/^phase5-/);
  expect(new URL(window.location.href).searchParams.get('thread')).toBe(request.conversation_id);
  expect(result.current.conversationId).toBe(request.conversation_id);
  expect(result.current.selectedPhase).toBe(5);
  act(() => result.current.clearError());
  await act(async () => { await result.current.replayLastPrompt(); });
  expect(sendChatMessage).toHaveBeenCalledTimes(1);
  expect(result.current.error).toContain('Re-read this recovery');
});

it('shows live text, then replaces it with one completed reply', async () => {
  let finish!: (value: Awaited<ReturnType<typeof sendChatMessage>>) => void;
  let emit!: NonNullable<Parameters<typeof sendChatMessage>[2]>;
  vi.mocked(sendChatMessage).mockImplementationOnce((_request, _signal, onEvent) => {
    emit = onEvent!;
    return new Promise(resolve => { finish = resolve; });
  });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  let pending!: Promise<void>;
  act(() => { pending = result.current.submitPrompt('Plan Tokyo', 4); });
  act(() => {
    emit({ type: 'conversation', conversation_id: 'stream-thread' });
    emit({ type: 'delta', text: 'Here is ' });
    emit({ type: 'delta', text: 'Tokyo.' });
  });
  expect(result.current.isLoading).toBe(true);
  expect(result.current.messages).toEqual([
    expect.objectContaining({ role: 'user' }),
    { role: 'bot', text: 'Here is Tokyo.', streaming: true },
  ]);
  expect(result.current.conversationId).toBe('stream-thread');
  await act(async () => {
    finish({ message: 'Here is Tokyo.', conversation_id: 'stream-thread', products: [], activities: [] });
    await pending;
  });
  expect(result.current.messages).toHaveLength(2);
  expect(result.current.messages[1].streaming).toBeUndefined();
  expect(result.current.isLoading).toBe(false);
});

it('marks interrupted text incomplete and ignores late events from an abandoned turn', async () => {
  let emit!: NonNullable<Parameters<typeof sendChatMessage>[2]>;
  vi.mocked(sendChatMessage).mockImplementationOnce((_request, _signal, onEvent) => {
    emit = onEvent!;
    return new Promise(() => {});
  });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  let pending!: Promise<void>;
  act(() => { pending = result.current.submitPrompt('Plan Tokyo', 4); });
  act(() => { emit({ type: 'delta', text: 'Partial answer' }); });
  await act(async () => { result.current.stopWaiting(); await pending; });
  expect(result.current.messages[1]).toMatchObject({ text: 'Partial answer', incomplete: true, streaming: false });
  act(() => { result.current.clearChat(); emit({ type: 'delta', text: 'Late text' }); });
  expect(result.current.messages).toEqual([]);
});


it('previews only live catalog matches and discards them on interruption', async () => {
  const trip = { product_id: 'CTY-002', name: 'Tokyo', brand: 'Meridian', price: 1000, description: '', image_url: '/travel/tokyo.jpg', category: 'City' };
  vi.mocked(fetchProducts).mockResolvedValue([trip]);
  let emit!: NonNullable<Parameters<typeof sendChatMessage>[2]>;
  vi.mocked(sendChatMessage).mockImplementationOnce((_request, _signal, onEvent) => {
    emit = onEvent!;
    return new Promise(() => {});
  });
  const { result } = renderHook(() => useMeridianShowcase());
  await waitFor(() => expect(result.current.catalog).toHaveLength(1));
  await waitFor(() => expect(result.current.previewProfile).not.toBeNull());
  let pending!: Promise<void>;
  act(() => { pending = result.current.submitPrompt('Plan Tokyo', 4); });
  act(() => { emit({ type: 'candidates', package_ids: ['CTY-002', 'invented'] }); });
  expect(result.current.streamingRecommendations).toEqual([trip]);
  expect(result.current.recommendations).toEqual([]);
  await act(async () => { result.current.stopWaiting(); await pending; });
  expect(result.current.streamingRecommendations).toEqual([]);
  act(() => { result.current.clearChat(); emit({ type: 'candidates', package_ids: ['CTY-002'] }); });
  expect(result.current.streamingRecommendations).toEqual([]);
});
