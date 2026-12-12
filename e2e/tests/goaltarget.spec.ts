import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * A daily target on a goal (#217): set in the dialog, shown on the card,
 * prefilled when the goal is edited, gone when the field is emptied. And
 * the switch for a goal that stops converting, on the settings page.
 */
async function signIn(page: any, request: any) {
  const { sessionToken, websiteId } = await createUserWithWebsite(request);
  await page.goto('/login');
  await page.evaluate((t: string) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
  return websiteId;
}

test('a goal with a daily target says so, and loses it when emptied', async ({ page, request }) => {
  const errors: string[] = [];
  page.on('pageerror', (e: Error) => errors.push(e.message));
  page.on('console', (m: any) => { if (m.type() === 'error') errors.push(m.text()); });

  const websiteId = await signIn(page, request);
  await page.goto(`/dashboard/website/${websiteId}/goals`);

  await page.getByRole('button', { name: /Create.*Goal/i }).first().click();
  await page.locator('[data-goal-form] input').first().pressSequentially('Order placed', { delay: 20 });
  await page.locator('[data-goal-target-input]').fill('1500');
  await page.getByRole('button', { name: /^Create Goal$/ }).click();

  const target = page.locator('.goal-card [data-goal-target]');
  await expect(target).toBeVisible({ timeout: 8000 });
  await expect(target).toHaveText('Tells you at 1,500 a day');

  await page.reload();
  await expect(target).toHaveText('Tells you at 1,500 a day');

  await page.getByRole('button', { name: /^Edit$/i }).first().click();
  await expect(page.locator('[data-goal-target-input]')).toHaveValue('1500');
  await page.locator('[data-goal-target-input]').fill('');
  await page.getByRole('button', { name: /^Update Goal$/ }).click();
  await expect(target).toBeHidden({ timeout: 8000 });

  await page.reload();
  await expect(page.locator('.goal-card')).toHaveCount(1);
  await expect(target).toBeHidden();

  expect(errors, errors.join('\n')).toEqual([]);
});

test('the quiet-goal switch is saved with the traffic alerts', async ({ page, request }) => {
  const websiteId = await signIn(page, request);
  await page.goto(`/dashboard/website/${websiteId}/settings#alerts`);

  const alerts = page.locator('#alerts');
  await alerts.locator('#traffic-alerts-enabled').check();
  const quiet = alerts.locator('[data-goal-quiet]');
  await expect(quiet).toBeChecked();
  await quiet.uncheck();
  await alerts.getByRole('button', { name: /Save Settings/ }).click();
  await expect(alerts.getByText('Alert settings saved.')).toBeVisible();

  await page.reload();
  await expect(page.locator('#alerts [data-goal-quiet]')).not.toBeChecked();
});
