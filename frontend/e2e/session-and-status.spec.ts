/**
 * E2E tests for what the page claims about the session and the backend.
 *
 * The API is mocked, so these run without a backend.
 */

import { expect, test, type Page } from '@playwright/test';

const USER = { email: 'ada@example.com', user_id: 'user-1', groups: [] };
const HEALTH = { status: 'ready', version: '0.1.0', uploads_available: true, checks: [] };

/** Answer a backend path with JSON, or with HTML when the body is a string. */
async function mockApi(page: Page, path: string, body: unknown, status = 200) {
  await page.route(`**${path}`, (route) =>
    route.fulfill({
      status,
      contentType: typeof body === 'string' ? 'text/html' : 'application/json',
      body: typeof body === 'string' ? body : JSON.stringify(body),
    })
  );
}

test('names the page in the browser tab', async ({ page }) => {
  await page.goto('/');

  await expect(page).toHaveTitle('RAG Processor');
  await expect(page.locator('meta[name="description"]')).toHaveAttribute(
    'content',
    /^Upload documents/
  );
});

test('shows the user and a connected API', async ({ page }) => {
  await mockApi(page, '/api/v1/user/me', USER);
  await mockApi(page, '/health/ready', HEALTH);
  await page.goto('/');

  await expect(page.locator('.user-email')).toHaveText('ada@example.com');
  await expect(page.locator('.api-status--connected')).toContainText('Version: 0.1.0');
});

test('does not claim to be connected while uploads would be refused', async ({ page }) => {
  await mockApi(page, '/health/ready', { ...HEALTH, uploads_available: false });
  await page.goto('/');

  await expect(page.locator('.api-status--error')).toContainText('Uploads Unavailable');
  await expect(page.locator('.api-status--connected')).toHaveCount(0);
});

test('is neither signed in nor connected when the server answers with HTML', async ({ page }) => {
  await mockApi(page, '/api/v1/user/me', '<!doctype html><title>RAG Processor</title>');
  await mockApi(page, '/health/ready', '<!doctype html><title>RAG Processor</title>');
  await page.goto('/');

  await expect(page.locator('.api-status--error')).toContainText('API Offline');
  await expect(page.getByText('Could not check your sign-in. Reload the page.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Logout' })).toHaveCount(0);
});

test('says why the user could not be loaded, also on a narrow screen', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await mockApi(page, '/api/v1/user/me', { detail: 'Rate limit exceeded' }, 429);
  await page.goto('/');

  await expect(
    page.getByText('Too many requests. Wait a minute, then reload the page.')
  ).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('button', { name: 'Reload page' })).toBeInViewport({ ratio: 1 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth
  );
  expect(overflow).toBe(0);
});

test('signs in again by loading the page', async ({ page }) => {
  await mockApi(page, '/api/v1/user/me', { detail: 'Token has expired' }, 401);
  await page.goto('/');
  const signIn = page.getByRole('button', { name: 'Sign in' });
  await expect(signIn).toBeVisible();

  await mockApi(page, '/api/v1/user/me', USER);
  await signIn.click();

  await expect(page.locator('.user-email')).toHaveText('ada@example.com');
});

test('logs out of Cloudflare Access', async ({ page }) => {
  await mockApi(page, '/api/v1/user/me', USER);
  await mockApi(page, '/cdn-cgi/access/logout', '<!doctype html><h1>Signed out</h1>');
  await page.goto('/');

  await page.getByRole('button', { name: 'Logout' }).click();

  await expect(page).toHaveURL(/\/cdn-cgi\/access\/logout$/);
  await expect(page.getByRole('heading', { name: 'Signed out' })).toBeVisible();
});

for (const width of [320, 375]) {
  test(`fits a ${width} px wide screen, even with a long email address`, async ({ page }) => {
    const email = 'maximiliane.featherstonehaugh@very-long-department-name.example.co.uk';
    await page.setViewportSize({ width, height: 800 });
    await mockApi(page, '/api/v1/user/me', { ...USER, email });
    await mockApi(page, '/health/ready', HEALTH);
    await page.goto('/');

    await expect(page.locator('.user-email')).toHaveAttribute('title', email);
    await expect(page.getByRole('button', { name: 'Logout' })).toBeInViewport({ ratio: 1 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    );
    expect(overflow).toBe(0);
  });
}

test('small text has enough contrast', async ({ page }) => {
  await mockApi(page, '/health/ready', HEALTH);
  await page.goto('/');
  await expect(page.locator('.api-status--connected')).toBeVisible();

  for (const selector of ['.api-status p', '.api-status small', '.app-footer p', '.app-footer a']) {
    const ratio = await page.locator(selector).first().evaluate(contrastRatio);
    expect(ratio, selector).toBeGreaterThanOrEqual(4.5);
  }
});

/** WCAG contrast ratio of an element's text. Runs in the page. */
function contrastRatio(element: Element): number {
  // Red, green, blue and alpha of a computed colour.
  const parse = (color: string) => {
    const [red, green, blue, alpha = 1] = (color.match(/[\d.]+/g) ?? []).map(Number);
    return [red, green, blue, alpha];
  };
  // What shows when a translucent colour is painted on an opaque one.
  const paint = (top: number[], below: number[]) => [
    ...[0, 1, 2].map((i) => top[i] * top[3] + below[i] * (1 - top[3])),
    1,
  ];
  const luminance = (color: number[]) => {
    const [red, green, blue] = color.slice(0, 3).map((channel) => {
      const value = channel / 255;
      return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
  };

  // Backgrounds from the element up to the first opaque one, painted back down.
  const layers: number[][] = [];
  for (let node: Element | null = element; node; node = node.parentElement) {
    const layer = parse(getComputedStyle(node).backgroundColor);
    layers.push(layer);
    if (layer[3] === 1) {
      break;
    }
  }
  const white = [255, 255, 255, 1];
  const background = layers.reduceRight((below, layer) => paint(layer, below), white);
  const text = luminance(paint(parse(getComputedStyle(element).color), background));
  const surface = luminance(background);
  return (Math.max(text, surface) + 0.05) / (Math.min(text, surface) + 0.05);
}
