import { useCallback, useEffect, useRef, useState } from 'react';
import { readBooking, readHold } from '../../api/client';
import { runWithDeadline } from '../../api/request';
import type { Order } from '../../types';
import { parseDatabaseTime } from '../journey/evidence';
import {
  loadBookingRecovery, reconcileReferences, saveBookingRecovery, type BookingRecovery,
} from '../lib/bookingRecovery';

export interface TripHold {
  productId: string;
  order: Order;
}

interface Lookup {
  productId: string;
  intentKey?: string;
  bookingId?: string;
  order?: Order;
}

function rank(order: Order, now: number): number {
  if (order.status === 'confirmed') return 2;
  return order.status === 'held' && parseDatabaseTime(order.hold_expires_at) > now ? 1 : 0;
}

/** Keep unresolved intents until Aurora answers. Multiple requests may name the same booking. */
export function selectReceipt(lookups: Lookup[], savedId?: string, now = Date.now()) {
  const byId = new Map<string, Order>();
  const retired: string[] = [];
  let unresolved = false;
  for (const { order, intentKey, productId, bookingId } of lookups) {
    if (!order?.order_id || (bookingId && order.order_id !== bookingId)
        || !order.items.some(item => item.product_id === productId)
        || !['held', 'expired', 'released', 'confirmed'].includes(order.status)) {
      unresolved = true;
      continue;
    }
    const existing = byId.get(order.order_id);
    // A confirmation is final. Otherwise prefer the direct booking read for that ID.
    if (!existing || (existing.status !== 'confirmed' && (bookingId || order.status === 'confirmed'))) {
      byId.set(order.order_id, order);
    }
    if (intentKey && ['expired', 'released'].includes(order.status)) retired.push(intentKey);
  }
  const [order] = Array.from(byId.values()).sort((a, b) => (
    rank(b, now) - rank(a, now)
    || (parseDatabaseTime(b.hold_created_at) || 0) - (parseDatabaseTime(a.hold_created_at) || 0)
    || Number(b.order_id === savedId) - Number(a.order_id === savedId)
    || a.order_id.localeCompare(b.order_id)
  ));
  if (savedId && !byId.has(savedId)) return { unresolved: true, retired: [] };
  const bookingId = order && !['expired', 'released'].includes(order.status) ? order.order_id : null;
  return { order, bookingId, retired, unresolved };
}

async function readReferences(saved: BookingRecovery, signal: AbortSignal): Promise<Lookup[]> {
  const reads: Lookup[] = [
    ...Object.entries(saved.intents).map(([intentKey, intent]) => ({ productId: intent.productId, intentKey })),
    ...Object.entries(saved.bookings).map(([productId, bookingId]) => ({ productId, bookingId })),
  ];
  const results = await Promise.allSettled(reads.map(({ intentKey, bookingId }) =>
    bookingId ? readBooking(bookingId, signal) : readHold(saved.intents[intentKey!], signal),
  ));
  return results.map((result, i) => ({
    ...reads[i], order: result.status === 'fulfilled' ? result.value.order ?? undefined : undefined,
  }));
}

const UNRESOLVED = 'A saved booking request still needs reconciliation. Open its trip and retry the same hold to check Aurora before sending it again.';

/** Device storage contains addresses. Only a current read or a returned receipt can populate a trip. */
export function useBookingReceipts(travelerId: string | null, onError: (message: string) => void) {
  const [receipts, setReceipts] = useState<{ owner: string | null; holds: TripHold[] }>({ owner: null, holds: [] });
  const touched = useRef(new Set<string>());
  const show = useCallback((productId: string, order: Order) => {
    setReceipts(prior => ({
      owner: travelerId,
      holds: [...(prior.owner === travelerId ? prior.holds : []).filter(hold => hold.productId !== productId), { productId, order }],
    }));
  }, [travelerId]);
  const rememberOrder = useCallback((productId: string, order: Order) => {
    if (!travelerId) return;
    touched.current.add(productId);
    show(productId, order);
    try {
      saveBookingRecovery(travelerId, { intents: {}, bookings: { [productId]: order.order_id } });
    } catch {
      onError('The receipt was returned, but its reference could not be saved on this device. Keep the booking ID before reloading.');
    }
  }, [onError, show, travelerId]);

  useEffect(() => {
    if (!travelerId) return;
    const controller = new AbortController();
    const { signal } = controller;
    touched.current = new Set();
    async function restore(owner: string) {
      const saved = loadBookingRecovery(owner);
      const lookups = await runWithDeadline(child => readReferences(saved, child), signal);
      for (const id of new Set(lookups.map(row => row.productId))) {
        const current = () => !signal.aborted && !touched.current.has(id);
        if (!current()) continue;
        // A request the server refused has nothing to reconcile unless Aurora returns a booking.
        const rows = lookups.filter(row => row.productId === id
          && (row.order || !row.intentKey || !saved.intents[row.intentKey].uncommitted));
        const result = selectReceipt(rows, saved.bookings[id]);
        if (result.unresolved) onError(UNRESOLVED);
        if (!result.order) continue;
        const applied = await reconcileReferences(
          owner, saved, id, result.bookingId ?? null, result.retired, current,
        );
        if (applied && current()) show(id, result.order);
      }
    }
    void restore(travelerId).catch(err => {
      if (!signal.aborted) onError(err instanceof Error ? err.message : 'Saved bookings could not be read.');
    });
    return () => controller.abort();
  }, [onError, show, travelerId]);

  return { tripHolds: receipts.owner === travelerId ? receipts.holds : [], rememberOrder };
}
