import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';
import { track } from '../helpers/track';

/**
 * A goal as a filter on the analytics page (#208): picked by name in the
 * filter dialog, by a click on its row, or from its card on the goals page.
 *
 * Every pageview here comes from one address and one browser, so it is one
 * visitor: the goal on /pricing is reached by that visitor, which puts all
 * three pages under "Goal is Priced", and the goal nobody reached puts none.
 */
async function goal(request: any, token: string, websiteId: number, name: string, path: string) {
  const r = await request.post(`/api/v1/analytics/goals?website_id=${websiteId}`, {
    headers: { Authorization: `Bearer ${token}` },
    data: { name, path_pattern: path },
  });
  expect(r.status(), await r.text()).toBe(201);
  return (await r.json()).id as number;
}

test('a goal filters the analytics page to the visitors who reached it', async ({ page, request }) => {
  test.setTimeout(120000);
  const errors: string[] = [];
  page.on('pageerror', (e: Error) => errors.push(e.message));
  page.on('console', (m: any) => { if (m.type() === 'error') errors.push(m.text()); });

  const { sessionToken, websiteId, trackingCode } = await createUserWithWebsite(request);
  const priced = await goal(request, sessionToken, websiteId, 'Priced', '/pricing');
  const never = await goal(request, sessionToken, websiteId, 'Never reached', '/nowhere');
  for (const path of ['/blog/first', '/blog/second', '/pricing']) {
    await track(request, { tracking_code: trackingCode, path, screen_width: 1920 });
  }

  await page.goto('/login');
  await page.evaluate((t: string) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
  await page.goto(`/dashboard/website/${websiteId}?range=30d`);
  const pages = page.locator('[data-card="pages"][data-tab="page"] .rank-row');
  await expect(pages).toHaveCount(3);

  // The dialog: the goal is chosen by its name from a list, not typed.
  const dialog = page.locator('[data-filter-dialog]');
  await page.locator('.dash-toolbar').getByRole('button', { name: 'Filter', exact: true }).click();
  await dialog.locator('#filter-dimension').selectOption('goal');
  await expect(dialog.locator('#filter-value')).toBeHidden();
  const choice = dialog.locator('[data-goal-choice]');
  await expect(choice).toBeVisible();
  await expect(dialog.locator('#filter-operator option[value="contains"]')).toBeDisabled();
  await choice.selectOption({ label: 'Never reached' });
  await dialog.getByRole('button', { name: 'Apply filter' }).click();

  await expect(page).toHaveURL(new RegExp(`goal=${never}`));
  const chip = page.locator('[data-dimension-chip="goal"]');
  await expect(chip).toContainText('Goal');
  await expect(chip).toContainText('Never reached');
  await expect(pages).toHaveCount(0);

  // Off again, and on through the goal's own row in the goals card.
  await chip.locator('button').click();
  await expect(page).not.toHaveURL(/goal=/);
  await expect(pages).toHaveCount(3);
  await page.locator(`[data-filter="goal"][data-value="${priced}"]`).click();
  await expect(page).toHaveURL(new RegExp(`goal=${priced}`));
  await expect(page.locator('[data-dimension-chip="goal"]')).toContainText('Priced');
  await expect(pages).toHaveCount(3);

  // From the goals page: each card links to the visits of its converters,
  // over the period the goals page shows.
  await page.goto(`/dashboard/website/${websiteId}/goals?range=7d`);
  const link = page.locator('.goal-card', { hasText: 'Priced' }).locator('[data-goal-visits]');
  await expect(link).toHaveAttribute('href', new RegExp(`range=7d.*goal=${priced}`));
  await link.click();
  await expect(page).toHaveURL(new RegExp(`/dashboard/website/${websiteId}\\?.*goal=${priced}`));
  await expect(page.locator('[data-dimension-chip="goal"]')).toContainText('Priced');

  expect(errors, errors.join('\n')).toEqual([]);
});
