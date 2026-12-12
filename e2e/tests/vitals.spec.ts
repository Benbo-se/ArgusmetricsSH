import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';
import { track } from '../helpers/track';

// Headless Chromium says so in its user agent, and the bot check turns it
// away, as it should. A visitor's browser does not.
test.use({ userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36' });

/**
 * Page speed (#228), end to end: a page carrying vitals.min.js reports when
 * it is left, and the dashboard shows the card. The browser is a real one,
 * so the numbers are whatever Chromium measured; what is checked is that
 * they arrive and are shown, and that the console stays clean.
 */
test('a page with the vitals script reports, and the dashboard shows page speed', async ({ page, request, baseURL }) => {
  const errors: string[] = [];
  page.on('pageerror', (e: Error) => errors.push(e.message));
  page.on('console', (m: any) => { if (m.type() === 'error') errors.push(m.text()); });

  const { sessionToken, websiteId, trackingCode } = await createUserWithWebsite(request);
  // A site that has never had a pageview gets the first-visit guide, not the
  // dashboard; the tracker would have sent one with the page.
  await track(request, { tracking_code: trackingCode, path: '/' },
    'Mozilla/5.0 (X11; Linux x86_64) Chrome/141.0 Safari/537.36');

  // A customer's page on its own origin, and the instance under a public
  // name. Chromium will not let a public page reach a loopback address, so
  // the instance's requests go through Playwright to the one under test.
  await page.route('http://instance.example/**', async (route) => {
    const url = route.request().url().replace('http://instance.example', baseURL as string);
    await route.fulfill({ response: await route.fetch({ url }) });
  });
  await page.route('http://customer.example/', (route) => route.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><html><body>
      <h1 style="font-size:64px">A customer's page</h1>
      <p>Enough text to paint.</p><button id="b">Click</button>
      <script src="http://instance.example/static/vitals.min.js" data-tracking-code="${trackingCode}"></script>
    </body></html>`,
  }));
  await page.goto('http://customer.example/');
  await page.click('#b');
  await page.waitForTimeout(500);
  // The page going out of sight is when it reports.
  const sent = page.waitForRequest((r) => r.url().endsWith('/api/v1/analytics/track-vitals'));
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  const request_ = await sent;
  const body = JSON.parse(request_.postData() || '{}');
  const answer = await request_.response();
  expect(answer?.status()).toBe(200);
  expect((await answer?.json()).message).toBe('Recorded');
  expect(body.tracking_code).toBe(trackingCode);
  expect(body.lcp).toBeGreaterThan(0);
  expect(Object.keys(body).sort()).toEqual(['cls', 'inp', 'lcp', 'path', 'screen_width', 'tracking_code', 'ttfb']);

  await page.goto('/login');
  await page.evaluate((t) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
  await expect(async () => {
    await page.goto(`/dashboard/website/${websiteId}?range=today`);
    await expect(page.locator('[data-vitals]')).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 10000 });
  await expect(page.locator('[data-vital="lcp"]')).toContainText(/ms|s/);

  expect(errors.filter((e) => !e.includes('track-vitals')), errors.join('\n')).toEqual([]);
});
