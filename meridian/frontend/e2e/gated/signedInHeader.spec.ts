import { expect, test, type Page } from '@playwright/test';

// Unsigned tokens in the shape the sign-in service returns. The page reads their claims only for
// display; nothing here reaches a real API, which is routed to fixtures below.
const encode = (value: object) => Buffer.from(JSON.stringify(value)).toString('base64url');
const token = (claims: object) =>
  `${encode({ alg: 'none', typ: 'JWT' })}.${encode(claims)}.fixture`;
const TOKENS = {
  access_token: token({ traveler_id: 'trv_fixture', token_use: 'access' }),
  id_token: token({ name: 'Alex Rivera', token_use: 'id' }),
  token_type: 'Bearer', expires_in: 3600,
};
const MEMORY = {
  traveler_id: 'trv_fixture', profile: { home_airport: 'JFK' },
  facts: [{ key: 'hotel_style', value: 'Quiet boutique hotels', confidence: 1 }],
  budget_ceiling_per_traveler_cents: null,
};

function fixtureFor(path: string): object {
  if (path === '/api/me') return { traveler_id: 'trv_fixture' };
  if (path.endsWith('/health')) return { status: 'healthy' };
  if (path.includes('/memory/')) return MEMORY;
  return path.includes('/journeys') ? { journeys: [] } : { products: [] };
}

const accountButton = (page: Page) => page.locator('.mc-account > summary');

async function signIn(page: Page) {
  await page.route('https://cognito-idp.us-east-1.amazonaws.com/', route => route.fulfill({
    json: { AuthenticationResult: {
      AccessToken: TOKENS.access_token, IdToken: TOKENS.id_token, ExpiresIn: TOKENS.expires_in,
    } }, headers: { 'access-control-allow-origin': '*' },
  }));
  await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({
    json: fixtureFor(new URL(route.request().url()).pathname),
  }));
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.goto('/showcase');
  await page.getByLabel('Email', { exact: true }).fill('alex@example.test');
  await page.getByLabel('Password', { exact: true }).fill('fixture-only-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(accountButton(page)).toBeVisible();
}

// The traveler appears once in the app's chrome: in the header's account menu.
const headerAvatars = (page: Page) => page.locator('.mds-shell-header .mds-traveler-initials:visible');
const BRIEF_BUTTON = { name: 'Open Alex Rivera travel brief', exact: true };

test('the signed-in header shows the traveler once; the menu opens the brief', async ({ page }) => {
  await signIn(page);
  await expect(page.getByRole('heading', { name: 'Your concierge', exact: true })).toBeVisible();
  await expect(headerAvatars(page)).toHaveCount(1);
  await expect(accountButton(page).getByText('Alex Rivera', { exact: true })).toBeVisible();
  await accountButton(page).click();
  await page.getByRole('group', { name: 'Account' }).getByRole('button', BRIEF_BUTTON).click();
  const brief = page.getByRole('region', { name: 'Travel brief details', exact: true });
  await expect(brief.getByText('Quiet boutique hotels', { exact: true })).toBeVisible();
});

test('the menu signs the traveler out, but not from a shared fullscreen stage', async ({ page }) => {
  await signIn(page);
  await accountButton(page).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Present fullscreen' }).click();
  await expect(page.locator('.mds-root')).toHaveAttribute('data-fullscreen', 'true');
  await expect(headerAvatars(page)).toHaveCount(1);
  await accountButton(page).click();
  await expect(page.getByRole('button', BRIEF_BUTTON)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeHidden();
});

test('every surface shows the traveler once, in the same place', async ({ page }) => {
  await signIn(page);
  const surfaces = page.getByRole('navigation', { name: 'Meridian capability ladder', exact: true });
  for (const surface of ['Capability ladder', 'Recovery desk', 'System evidence', 'Solution briefing']) {
    await surfaces.getByRole('button', { name: new RegExp(`^${surface}`) }).click();
    await expect(headerAvatars(page)).toHaveCount(1);
    await expect(accountButton(page).getByText('Alex Rivera', { exact: true })).toBeVisible();
  }
});
