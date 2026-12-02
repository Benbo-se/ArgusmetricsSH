import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * API tokens on the settings page (#211).
 *
 * The documentation said for months that a token is created "in your website
 * settings", and the settings page had no such thing: the only way to mint
 * one was to call the API by hand. This walks the page as its owner does.
 * Create a token that sends events, use it from outside the browser the way
 * a web server would, see that it reads nothing, delete it, and see that it
 * has stopped working.
 */
test('a token made on the settings page sends events until it is deleted',
  async ({ page, request }) => {
    const { sessionToken, websiteId } = await createUserWithWebsite(request);
    await page.goto('/login');
    await page.evaluate((t) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
    await page.goto(`/dashboard/website/${websiteId}/settings`);

    const section = page.locator('#tokens');
    await expect(section.getByText('No tokens yet.')).toBeVisible();

    await section.getByLabel('Send events').check();
    await section.locator('#token-name').pressSequentially('Shop backend', { delay: 15 });
    await section.getByRole('button', { name: 'Create token' }).click();

    // Shown once, in full, and listed by name and by what it may do.
    const shown = section.locator('#created-token');
    await expect(shown).toBeVisible();
    const token = (await shown.textContent())!.trim();
    expect(token.length).toBeGreaterThan(40);
    const row = section.locator('.token-row');
    await expect(row).toHaveCount(1);
    await expect(row).toContainText('Shop backend');
    await expect(row).toContainText('Sends events');
    await expect(row).not.toContainText(token);

    const send = () => request.post('/api/v1/analytics/events', {
      headers: { Authorization: `Bearer ${token}` },
      data: { events: [{ type: 'event', name: 'order_confirmed' }] },
    });

    // The door opens. What becomes of the event depends on the website (a
    // domain not yet verified records nothing), and that is another test's
    // business: here it is enough that the token was accepted and answered.
    const accepted = await send();
    expect(accepted.status()).toBe(200);
    expect((await accepted.json()).results).toHaveLength(1);

    // It sends. It does not read.
    const read = await request.get(`/api/v1/analytics/stats/${websiteId}`, {
      headers: { 'X-API-Token': token },
    });
    expect(read.status()).toBe(401);

    // Deleting asks first, in the row, and Keep leaves it alone.
    await row.getByRole('button', { name: 'Delete', exact: true }).click();
    const warning = row.getByText('Whatever uses it stops working.');
    await expect(warning).toBeVisible();
    await row.getByRole('button', { name: 'Keep' }).click();
    await expect(warning).toBeHidden();
    expect((await send()).status()).toBe(200);

    await row.getByRole('button', { name: 'Delete', exact: true }).click();
    await row.getByRole('button', { name: 'Delete it' }).click();
    await expect(section.locator('.token-row')).toHaveCount(0);
    expect((await send()).status()).toBe(401);
  });
