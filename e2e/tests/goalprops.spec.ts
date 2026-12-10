import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * A goal on an event that asks for some of its properties (#208): typed one
 * pair a line in the dialog, shown on the card, back in the dialog on edit,
 * and counting only the events that carry the pair.
 */
test('a goal counts only the events with its properties', async ({ page, request }) => {
  const errors: string[] = [];
  page.on('pageerror', (e: Error) => errors.push(e.message));

  const { sessionToken, websiteId, trackingCode } = await createUserWithWebsite(request);
  await page.goto('/login');
  await page.evaluate((t: string) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
  await page.goto(`/dashboard/website/${websiteId}/goals`);

  await page.getByRole('button', { name: /Create.*Goal/i }).first().click();
  await page.locator('[data-goal-form] input').first().pressSequentially('Pro purchase', { delay: 20 });
  const eventField = page.locator('[data-goal-form] input').nth(1);
  await eventField.click();
  await eventField.fill('purchase');
  await page.locator('[data-goal-properties]').fill('plan = pro\nseats: 3');
  await page.getByRole('button', { name: /^Create Goal$/ }).click();

  const card = page.locator('.goal-card');
  await expect(card).toHaveCount(1, { timeout: 8000 });
  await expect(card.locator('[data-goal-props]')).toHaveText('plan = pro, seats = 3');

  await page.getByRole('button', { name: /^Edit$/i }).first().click();
  await expect(page.locator('[data-goal-properties]')).toHaveValue('plan = pro\nseats = 3');
  await page.getByRole('button', { name: 'Cancel' }).first().click();

  const send = async (properties: Record<string, unknown>) => {
    const r = await request.post('/api/v1/analytics/track-event', {
      data: { tracking_code: trackingCode, event_name: 'purchase', properties },
      headers: { 'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) Chrome/141.0 Safari/537.36' },
    });
    expect(r.ok(), await r.text()).toBeTruthy();
  };
  await send({ plan: 'pro', seats: 3 });
  await send({ plan: 'free', seats: 3 });
  await send({ plan: 'pro' });

  await page.reload();
  await expect(page.locator('.goal-card .goal-count')).toHaveText('1');

  // A pair without a value is refused in words, and nothing changes.
  await page.getByRole('button', { name: /^Edit$/i }).first().click();
  await page.locator('[data-goal-properties]').fill('plan');
  await page.getByRole('button', { name: /^Update Goal$/ }).click();
  await expect(page.locator('[data-goal-form]')).toContainText('Give plan a value');

  expect(errors, errors.join('\n')).toEqual([]);
});
