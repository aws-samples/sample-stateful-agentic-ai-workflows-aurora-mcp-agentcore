import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fetchJourneys } from '../../api/client';
import { localToday } from '../lib/localDate';
import { JourneyChooser } from './JourneyChooser';

vi.mock('../../api/client', () => ({ fetchJourneys: vi.fn() }));

beforeEach(() => { vi.stubEnv('TZ', 'America/Los_Angeles'); });
afterEach(() => { vi.unstubAllEnvs(); });

it('shows a saved time with no zone as UTC converted to local time', async () => {
  vi.mocked(fetchJourneys).mockResolvedValue([{
    journey_id: 'jrn_1', status: 'paused', updated_at: '2026-12-22 20:00:00', active_thread_id: 'phase5-1',
  } as Awaited<ReturnType<typeof fetchJourneys>>[number]]);
  const { container } = render(<JourneyChooser disabled={false} onSelect={vi.fn()} />);
  const details = container.querySelector('details')!;
  details.open = true;
  details.dispatchEvent(new Event('toggle'));
  const row = await screen.findByRole('button', { name: /jrn_1/ });
  expect(row.textContent).toContain(new Date('2026-12-22T20:00:00Z').toLocaleString());
});

it('names the local day, not the UTC day, late in the evening', () => {
  expect(localToday(new Date('2026-12-23T07:30:00Z'))).toBe('2026-12-22');
});
