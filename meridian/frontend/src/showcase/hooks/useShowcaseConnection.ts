import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchHealth, fetchMemoryProfile, fetchProducts } from '../../api/client';
import { CURRENT_TRAVELER } from '../../api/currentTraveler';
import type { BackendHealth } from '../../lib/runConfig';
import type { LongTermMemoryFact, Product, TravelerProfile } from '../../types';
import { healthResponseToStatus, memoryResponseToFacts, type BackendStatus } from '../lib/showcaseAdapters';

const HEALTH_INTERVAL_MS = 60_000;
const CATALOG_MAX_AGE_MS = 5 * 60_000;
const READ_TIMEOUT_MS = 45_000;
type Reason = 'open' | 'idle' | 'focus' | 'profile' | 'catalog';

interface Readiness {
  health: boolean;
  profile: boolean;
  catalogAt: number | null;
}

function issue({ health, profile, catalogAt }: Readiness) {
  if (!health) return 'Meridian could not connect to its service.';
  if (catalogAt === null && !profile) return 'Live trips and traveler details are unavailable.';
  if (catalogAt === null) return 'Live trip data is unavailable.';
  if (!profile) return 'Traveler details are unavailable.';
  return null;
}

const initial = (): Readiness => ({ health: false, profile: false, catalogAt: null });

/** A successful health probe alone cannot clear a failed catalog or traveler read. */
export function useShowcaseConnection(owner: string | null) {
  const [backendStatus, setStatus] = useState<BackendStatus>('checking');
  const [backendHealth, setHealth] = useState<BackendHealth | null>(null);
  const [connectionIssue, setIssue] = useState<string | null>(null);
  const [connectionRefreshing, setRefreshing] = useState(false);
  const [catalog, setCatalog] = useState<Product[]>([]);
  const [previewFacts, setFacts] = useState<LongTermMemoryFact[]>([]);
  const [previewProfile, setProfile] = useState<TravelerProfile | null>(null);
  const [budgetCeilingPerTravelerCents, setBudgetCeiling] = useState<number | null>(null);
  const [budgetUnclear, setBudgetUnclear] = useState(false);
  const ready = useRef(initial());
  const active = useRef<AbortController | null>(null);

  const refresh = useCallback(async (reason: Reason) => {
    const prior = ready.current;
    const checkHealth = !prior.health || !['profile', 'catalog'].includes(reason);
    const checkCatalog = reason === 'open' || reason === 'catalog'
      || prior.catalogAt === null || Date.now() - prior.catalogAt >= CATALOG_MAX_AGE_MS;
    const checkProfile = !prior.profile || ['open', 'profile', 'focus'].includes(reason);
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    setRefreshing(true);
    const timeout = window.setTimeout(() => controller.abort(), READ_TIMEOUT_MS);
    try {
      const [health, trips, profile] = await Promise.allSettled([
        checkHealth ? fetchHealth<BackendHealth>(signal) : undefined,
        checkCatalog ? fetchProducts(undefined, 50, false, signal) : undefined,
        checkProfile ? fetchMemoryProfile(CURRENT_TRAVELER, signal) : undefined,
      ]);
      if (controller !== active.current) return;
      const next = { ...prior };
      if (checkHealth) {
        next.health = health.status === 'fulfilled' && healthResponseToStatus(health.value) === 'online';
        if (health.status === 'fulfilled' && health.value) setHealth(health.value);
      }
      if (checkCatalog) {
        next.catalogAt = null;
        if (trips.status === 'fulfilled' && trips.value) {
          setCatalog(trips.value);
          next.catalogAt = Date.now();
        }
      }
      if (checkProfile) {
        next.profile = false;
        if (profile.status === 'fulfilled' && profile.value) {
          setFacts(memoryResponseToFacts(profile.value));
          setProfile(profile.value.profile ?? null);
          setBudgetCeiling(profile.value.budget_ceiling_per_traveler_cents ?? null);
          setBudgetUnclear(profile.value.budget_unclear === true);
          next.profile = true;
        }
      }
      ready.current = next;
      const problem = issue(next);
      setStatus(problem ? 'offline' : 'online');
      setIssue(problem);
    } finally {
      window.clearTimeout(timeout);
      if (controller === active.current) {
        active.current = null;
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    ready.current = initial();
    setFacts([]);
    setProfile(null);
    setBudgetCeiling(null);
    setBudgetUnclear(false);
    void refresh('open');
    const background = (reason: 'focus' | 'idle') => {
      if (!document.hidden && !active.current) void refresh(reason);
    };
    const onFocus = () => background('focus');
    const interval = window.setInterval(() => background('idle'), HEALTH_INTERVAL_MS);
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onFocus);
    return () => {
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onFocus);
      window.clearInterval(interval);
      active.current?.abort();
      active.current = null;
    };
  }, [owner, refresh]);

  const refreshConnection = useCallback(() => refresh('open'), [refresh]);
  const refreshProfile = useCallback(() => refresh('profile'), [refresh]);
  const refreshCatalog = useCallback(() => refresh('catalog'), [refresh]);
  return {
    backendHealth, backendStatus, connectionIssue, connectionRefreshing, refreshConnection,
    catalog, previewProfile, previewFacts, budgetCeilingPerTravelerCents, budgetUnclear,
    setBudgetCeiling, setBudgetUnclear, refreshProfile, refreshCatalog,
  };
}
