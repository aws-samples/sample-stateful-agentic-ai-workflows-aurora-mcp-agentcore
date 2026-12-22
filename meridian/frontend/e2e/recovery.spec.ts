import { expect, test } from '@playwright/test';
import { pausedJourneyDocument } from './fixtures/journeyDocument';
import { pausedRecovery } from './fixtures/pausedRecovery';
import { failChat, fulfillChat, isChatCall } from './fixtures/chatRoutes';

// Deterministic UI fixture, using real catalog destination and duration
// strings (including the longest single-word destination, Yellowstone). These
// broke mid-word between 1280 and 1440px before the I1 fix: the command
// layout squeezed the alternatives into a narrow column, and a specificity
// bug rendered the compact route at title-2 instead of title-3.
function alternative(
  id: string,
  name: string,
  destination: string,
  nights: string,
  price: number,
) {
  return {
    product_id: id, name, brand: 'Meridian partner', price, category: 'City & Culture',
    destination, region: destination, description: `${name} package.`,
    image_url: `/travel/catalog/${id}.jpg`, available_sizes: [nights],
    availability: { [nights]: 3 },
  };
}
const products = [
  alternative('TYO-001', 'Tokyo Culture & Cuisine', 'Tokyo', '5 nights', 2499),
  alternative('AML-002', 'Amalfi Coast Villa Week', 'Positano', '5 nights', 1599),
  alternative('FAM-002', 'Yellowstone Wildlife Safari', 'Yellowstone', '8 nights', 2799),
  alternative('TUS-004', 'Tuscany Wine & Wellness', 'Chianti', '6 nights', 3299),
];

test.beforeEach(async ({ page }) => {
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname;
    if (isChatCall(new URL(route.request().url()))) {
      return fulfillChat(route, {
        message: 'Your Tokyo replacement plan is ready.',
        products,
        activities: [],
        conversation_id: 'i1-recovery-test',
        workflow_status: 'complete',
      });
    }
    const health = { status: 'healthy', bedrock_model_id: 'fixture',
      embedding_model_id: 'fixture', snapshot_store: 'fixture' };
    const memory = { traveler_id: 'trv_meridian_demo', facts: [] };
    return route.fulfill({ json: path.endsWith('/health')
      ? health
      : path.includes('/memory/') ? memory : { products: [] } });
  });
});

test('recovery options never break a word at 1440', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/showcase?view=recovery');
  await page.getByRole('button', { name: 'Start recovery' }).click();
  const routeLabels = page.locator('.mc-option-price b');
  await expect(routeLabels.first()).toBeVisible();
  expect(await routeLabels.count()).toBeGreaterThan(0);
  for (const label of await routeLabels.all()) {
    const isSingleLine = await label.evaluate((el) => {
      const lineHeight = parseFloat(window.getComputedStyle(el).lineHeight);
      return el.getBoundingClientRect().height <= lineHeight + 1;
    });
    expect(isSingleLine, `"${await label.textContent()}" wraps to more than one line`).toBe(true);
  }
});

for (const motion of ['no-preference', 'reduce'] as const) {
  test(`snapshot confirmation with ${motion} motion`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: motion });
    await page.route(isChatCall, route => fulfillChat(
      route, pausedRecovery(products, route.request().postDataJSON().conversation_id),
    ));
    await page.setViewportSize({ width: 1920, height: 1080 });
    await page.goto('/showcase?view=recovery&present=1');
    // The desk is the first view painted here, the case the view swap's
    // AnimatePresence initial={false} once froze: read the glow as it mounts.
    await page.evaluate(() => {
      new MutationObserver(() => {
        const glow = document.querySelector<HTMLElement>('.mds-aurora-glow');
        if (glow && !document.body.dataset.glowStart) {
          document.body.dataset.glowStart = glow.style.opacity;
        }
      }).observe(document.body, { childList: true, subtree: true });
    });
    await page.getByRole('button', { name: 'Start recovery' }).click();
    const snapshot = page.locator('.mds-recovery-launch-steps li')
      .filter({ hasText: 'Review and confirm' });
    await expect(snapshot).toHaveClass(/is-visited/);
    await expect(snapshot.locator('.mds-step-source')).toHaveText('Aurora Data API, 458 ms');
    await expect(page.locator('.mc-summary .mds-decision-status')).toHaveText('Shortlist saved');
    await expect(page.locator('.mds-aurora-glow')).toHaveCount(motion === 'reduce' ? 0 : 1);
    if (motion === 'no-preference') {
      // It mounts at its starting keyframe and animates out, not at its end state.
      await expect(page.locator('body')).toHaveAttribute('data-glow-start', '0.9');
    }
    if (motion === 'reduce') {
      await expect.poll(() => page.evaluate(() => document.getAnimations()
        .filter(animation => animation.playState === 'running').length)).toBe(0);
      expect(await snapshot.locator('.mds-recovery-step-icon').evaluate(el => el.style.opacity))
        .not.toBe('0');
    }
  });
}

for (const width of [1440, 390]) {
  test(`a shortlisted alternative can be held instead of the top plan at ${width}`, async ({ page }) => {
    const sent: Record<string, unknown>[] = [];
    await page.route(isChatCall, route => {
      const body = route.request().postDataJSON();
      sent.push(body);
      if (!body.selected_package_id) {
        return fulfillChat(route, pausedRecovery(products, body.conversation_id));
      }
      // The resumed run keeps the ranking and names the package it held.
      return fulfillChat(route, {
        message: 'Held the chosen package.', products, activities: [],
        conversation_id: body.conversation_id, workflow_status: 'resumed',
        workflow_plan_package_id: body.selected_package_id,
      });
    });
    await page.setViewportSize({ width, height: 1000 });
    await page.goto('/showcase?view=recovery');
    await page.getByRole('button', { name: 'Start recovery' }).click();
    const third = page.getByRole('article', { name: 'Recovery option 3' });
    await expect(third.getByRole('radio')).toBeVisible();
    await expect(page.getByRole('article', { name: 'Recovery option 4' }).getByRole('radio')).toHaveCount(0);
    for (const button of await third.locator('.mc-option-actions button').all()) {
      const fits = await button.evaluate(el => el.scrollWidth <= el.clientWidth + 1
        && el.getBoundingClientRect().right <= el.closest('.mc-option')!.getBoundingClientRect().right + 1);
      expect(fits, `${await button.getAttribute('aria-label') ?? await button.textContent()} overflows`)
        .toBe(true);
    }
    await third.getByText('Yellowstone Wildlife Safari').click();
    await expect(third.getByRole('radio')).toBeChecked();
    expect(sent).toHaveLength(1);
    await page.getByRole('button', { name: 'Resume and request hold' }).click();
    await expect.poll(() => sent.length).toBe(2);
    expect(sent[1]).toMatchObject({
      phase: 5, resume: true, selected_package_id: 'FAM-002',
      conversation_id: sent[0].conversation_id,
    });
    const plan = page.getByRole('article', { name: 'Recommended recovery plan' });
    await expect(plan.getByText('Your chosen trip plan')).toBeVisible();
    await expect(plan.locator('.mc-summary-name'))
      .toHaveText('Yellowstone Wildlife Safari');
    await expect(page.getByRole('article', { name: 'Recovery option 1' })).toBeVisible();
    await plan.getByRole('button', { name: 'Review this plan' }).click();
    await expect(page.getByRole('dialog').getByRole('heading', { level: 2 }))
      .toHaveText('Yellowstone Wildlife Safari');
  });
}

/** Routes the journey list, document and stop endpoints for one recovery thread. */
async function routeJourney(
  page: import('@playwright/test').Page,
  documentFor: (thread: string, stopped: boolean) => object,
) {
  const state = { thread: '', stopped: false, stopCalls: 0 };
  await page.route(url => url.pathname === '/api/journeys', route => {
    const thread = new URL(route.request().url()).searchParams.get('thread_id') ?? state.thread;
    return route.fulfill({ json: { journeys: thread ? [{
      journey_id: 'jrn_e2e', status: 'active', snapshot_store: 'Aurora workflow_snapshots',
      active_thread_id: thread, execution_count: 1,
      created_at: '2026-10-07 09:59:00+00', updated_at: '2026-10-07 09:59:00+00',
    }] : [] } });
  });
  await page.route(url => url.pathname === '/api/journeys/jrn_e2e', route => route.fulfill({
    json: documentFor(state.thread, state.stopped),
  }));
  return state;
}

test('a presenter stop while the session waits shows the rail row from Aurora', async ({ page }) => {
  const state = await routeJourney(page, (thread, stopped) =>
    pausedJourneyDocument(thread, { stopped, products }));
  await page.route(isChatCall, route => {
    state.thread = route.request().postDataJSON().conversation_id;
    return fulfillChat(route, pausedRecovery(products, state.thread));
  });
  await page.route(url => url.pathname === '/api/journeys/jrn_e2e/stop-session', route => {
    state.stopped = true;
    state.stopCalls += 1;
    return route.fulfill({ json: { stopped: true, runtime_session_id: 'rt-wf-e2e',
      outcome: 'stopped', stopped_at: '2026-10-07 10:00:00+00',
      stopped_during: 'waiting', last_step: null } });
  });
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto('/showcase?view=recovery');
  await page.getByRole('button', { name: 'Start recovery' }).click();
  await page.getByRole('button', { name: 'Stop runtime session' }).click();
  await page.getByRole('button', { name: 'Stop session' }).click();
  const rail = page.getByRole('region', { name: 'Journey progress' });
  await expect(rail.getByText('Session stopped while waiting')).toBeVisible();
  await expect(rail.getByText('for the review answer')).toBeVisible();
  expect(state.stopCalls).toBe(1);
});

test('a presenter stop mid-run fails the request and the desk offers Resume', async ({ page }) => {
  const state = await routeJourney(page, (thread, stopped) => pausedJourneyDocument(thread, stopped
    ? { stopped, status: 'abandoned', stoppedDuring: 'running', lastStep: 'search', products }
    : { stopped, status: 'running', products }));
  let releaseChat!: () => void;
  const chatReleased = new Promise<void>(resolve => { releaseChat = resolve; });
  await page.route(isChatCall, async route => {
    state.thread = route.request().postDataJSON().conversation_id;
    await chatReleased;
    return failChat(route, 503, 'Recovery was interrupted. The saved steps stay in Aurora.');
  });
  await page.route(url => url.pathname === '/api/journeys/jrn_e2e/stop-session', route => {
    state.stopped = true;
    state.stopCalls += 1;
    releaseChat();
    return route.fulfill({ json: { stopped: true, runtime_session_id: 'rt-wf-e2e',
      outcome: 'stopped', stopped_at: '2026-10-07 10:00:00+00',
      stopped_during: 'running', last_step: 'search' } });
  });
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto('/showcase?view=recovery');
  await page.getByRole('button', { name: 'Start recovery' }).click();
  await page.getByRole('button', { name: 'Stop runtime session' }).click();
  await page.getByRole('button', { name: 'Stop session' }).click();
  const rail = page.getByRole('region', { name: 'Journey progress' });
  await expect(rail.getByText('Session stopped mid-run')).toBeVisible();
  await expect(rail.getByText('after search, lease released')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Resume and request hold' })).toBeVisible();
  expect(state.stopCalls).toBe(1);
});
