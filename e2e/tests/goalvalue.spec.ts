import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * A fixed value per goal (#208): set in the dialog, shown on the card as
 * conversions times the value, prefilled when the goal is edited, and gone
 * from the card when the field is emptied.
 */
async function signIn(page: any, request: any) {
  const { sessionToken, websiteId } = await createUserWithWebsite(request);
  await page.goto('/login');
  await page.evaluate((t: string) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
  await page.goto(`/dashboard/website/${websiteId}/goals`);
  return websiteId;
}

test('a goal with a value shows what it is worth, and loses it when emptied',
  async ({ page, request }) => {
    const errors: string[] = [];
    page.on('pageerror', (e: Error) => errors.push(e.message));
    page.on('console', (m: any) => { if (m.type() === 'error') errors.push(m.text()); });

    await signIn(page, request);

    await page.getByRole('button', { name: /Create.*Goal/i }).first().click();
    await page.locator('[data-goal-form] input').first().pressSequentially('Lead', { delay: 20 });
    await page.locator('[data-goal-value]').fill('500');
    // The field shows capitals; what is typed is lower case.
    await page.locator('[data-goal-currency]').fill('sek');
    await page.getByRole('button', { name: /^Create Goal$/ }).click();

    const card = page.locator('.goal-card');
    await expect(card).toHaveCount(1, { timeout: 8000 });
    const worth = card.locator('[data-goal-worth]');
    await expect(worth).toBeVisible();
    await expect(worth).toContainText('0 SEK');
    await expect(worth).toContainText('500 SEK each');

    // Edit: the value is in the dialog.
    await page.getByRole('button', { name: /^Edit$/i }).first().click();
    await expect(page.locator('[data-goal-value]')).toHaveValue('500');
    await expect(page.locator('[data-goal-currency]')).toHaveValue('SEK');

    // Emptied: the card has no worth line.
    await page.locator('[data-goal-value]').fill('');
    await page.getByRole('button', { name: /^Update Goal$/ }).click();
    await expect(worth).toBeHidden({ timeout: 8000 });

    // And the server agrees after a reload.
    await page.reload();
    await expect(page.locator('.goal-card')).toHaveCount(1);
    await expect(page.locator('.goal-card [data-goal-worth]')).toBeHidden();

    // A new goal starts with no value.
    await page.getByRole('button', { name: /Create.*Goal/i }).first().click();
    await expect(page.locator('[data-goal-value]')).toHaveValue('');

    expect(errors, errors.join('\n')).toEqual([]);
  });

test('a value without a currency is refused in the dialog', async ({ page, request }) => {
  await signIn(page, request);
  await page.getByRole('button', { name: /Create.*Goal/i }).first().click();
  await page.locator('[data-goal-form] input').first().pressSequentially('Booking', { delay: 20 });
  await page.locator('[data-goal-value]').fill('250');
  await page.locator('[data-goal-currency]').fill('');
  await page.getByRole('button', { name: /^Create Goal$/ }).click();
  // The browser's own check stops it: the currency is required once a
  // value is typed. Nothing is created.
  await page.waitForTimeout(500);
  await expect(page.locator('.goal-card')).toHaveCount(0);
  const missing = await page.locator('[data-goal-currency]').evaluate(
    (el: HTMLInputElement) => el.validity.valueMissing);
  expect(missing).toBe(true);
});
