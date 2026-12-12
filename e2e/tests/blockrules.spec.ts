import { test, expect, APIRequestContext } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * Blocking rules on the settings page (#221).
 *
 * Walks the section as an owner does: a value that is not a rule is refused
 * with a sentence, a rule is added, the traffic it describes stops being
 * recorded and the rule says so, and deleting it lets that traffic in again.
 */
const UA = 'Mozilla/5.0 (X11; Linux x86_64) Chrome/141.0 Safari/537.36';

async function visit(request: APIRequestContext, code: string, path: string) {
  for (let attempt = 0; attempt < 30; attempt++) {
    const r = await request.post('/api/v1/analytics/track', {
      data: { tracking_code: code, path }, headers: { 'User-Agent': UA },
    });
    if (r.status() === 429) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      continue;
    }
    expect(r.ok(), `${r.status()} ${await r.text()}`).toBeTruthy();
    return (await r.json()).message as string;
  }
  throw new Error('/track still rate limited after a minute');
}

test('a rule made on the settings page turns traffic away until it is deleted',
  async ({ page, request }) => {
    const { sessionToken, websiteId, trackingCode } = await createUserWithWebsite(request);
    await page.goto('/login');
    await page.evaluate((t) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
    await page.goto(`/dashboard/website/${websiteId}/settings`);

    const section = page.locator('#blocking');
    await expect(section.getByText('No rules yet.')).toBeVisible();

    // The reader's own address is offered, and one click puts it in the field.
    await section.locator('[data-block-own]').click();
    await expect(section.locator('#block-value')).not.toHaveValue('');

    // Too wide to be an office: refused, in words.
    await section.locator('#block-value').fill('0.0.0.0/0');
    await section.getByRole('button', { name: 'Add rule' }).click();
    await expect(section.locator('[data-block-error]')).toContainText('too wide');
    await expect(section.locator('[data-block-rule]')).toHaveCount(0);

    // The field explains itself per kind.
    await section.locator('#block-kind').selectOption('path');
    await expect(section.locator('[data-block-help]')).toContainText('stands for anything');
    await section.locator('#block-value').fill('/admin/**');
    await section.getByRole('button', { name: 'Add rule' }).click();

    const row = section.locator('[data-block-rule]');
    await expect(row).toHaveCount(1);
    await expect(row).toContainText('/admin/*');
    await expect(row).toContainText('nothing turned away yet');
    await expect(section.locator('[data-block-error]')).toBeHidden();

    expect(await visit(request, trackingCode, '/admin/users')).toBe('Tracking skipped (Blocked)');
    expect(await visit(request, trackingCode, '/pricing')).toBe('Pageview recorded');

    await page.reload();
    await expect(row).toContainText('1 request turned away');

    // Only the page that was let through is on the dashboard.
    await page.goto(`/dashboard/website/${websiteId}/report/page`);
    await expect(page.locator('[data-report-row]')).toHaveCount(1);
    await expect(page.locator('[data-report-row]')).toContainText('/pricing');

    await page.goto(`/dashboard/website/${websiteId}/settings`);
    await row.getByRole('button', { name: 'Delete', exact: true }).click();
    await row.getByRole('button', { name: 'Delete it' }).click();
    await expect(section.getByText('No rules yet.')).toBeVisible();

    expect(await visit(request, trackingCode, '/admin/users')).toBe('Pageview recorded');
  });

test('a page rule can leave out the pageviews already stored, and deleting it gives them back',
  async ({ page, request }) => {
    const { sessionToken, websiteId, trackingCode } = await createUserWithWebsite(request);
    await visit(request, trackingCode, '/staging/home');
    await visit(request, trackingCode, '/pricing');

    await page.goto('/login');
    await page.evaluate((t) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
    await page.goto(`/dashboard/website/${websiteId}/settings`);
    const section = page.locator('#blocking');

    // An address is never stored: there is no box to tick.
    await expect(section.locator('[data-block-history]')).toBeHidden();
    await section.locator('#block-kind').selectOption('path');
    await expect(section.locator('[data-block-history]')).toBeVisible();

    await section.locator('#block-value').fill('/staging/*');
    await section.locator('[data-block-history]').check();
    await section.getByRole('button', { name: 'Add rule' }).click();

    const row = section.locator('[data-block-rule]');
    await expect(row).toHaveCount(1);
    await expect(row.locator('[data-block-activity]')).toContainText('1 earlier pageviews left out');

    const pageviews = async () => (await (await page.request.get(
      `/api/v1/analytics/query/${websiteId}?start_date=2020-01-01&end_date=2099-01-01&metrics=pageviews`,
    )).json()).results[0].pageviews;
    expect(await pageviews()).toBe(1);

    await row.getByRole('button', { name: 'Delete', exact: true }).click();
    await expect(row).toContainText('the earlier pageviews it left out count again');
    await row.getByRole('button', { name: 'Delete it' }).click();
    await expect(section.locator('[data-block-rule]')).toHaveCount(0);
    expect(await pageviews()).toBe(2);
  });
