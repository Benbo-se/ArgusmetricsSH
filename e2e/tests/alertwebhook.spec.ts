import { test, expect } from '@playwright/test';
import { createUserWithWebsite } from '../helpers/auth';

/**
 * The alert settings (#217): the switch for a silent hour and the webhook
 * address are saved from the page, and an address inside the server's own
 * network is refused in words by the test button, before anything is sent.
 */
test('a webhook is refused when it points inside, and saved when it does not',
  async ({ page, request }) => {
    const { sessionToken, websiteId } = await createUserWithWebsite(request);
    await page.goto('/login');
    await page.evaluate((t) => { document.cookie = `session_token=${t}; path=/`; }, sessionToken);
    await page.goto(`/dashboard/website/${websiteId}/settings`);

    const section = page.locator('#alerts');
    await section.locator('#traffic-alerts-enabled').check();
    await expect(section.locator('#traffic-drop-enabled')).toBeChecked();

    const test_ = section.locator('[data-webhook-test]');
    await expect(test_).toBeDisabled();

    await section.locator('#alert-webhook').fill('https://10.0.0.5/hook');
    await test_.click();
    await expect(section.locator('[data-webhook-result]')).toHaveText(
      'A webhook has to be on the public internet');

    // Saving the same address is refused the same way, and nothing is stored.
    await section.getByRole('button', { name: 'Save Settings' }).click();
    await expect(section.getByText('A webhook has to be on the public internet')).toHaveCount(2);

    await section.locator('#alert-webhook').fill('https://hooks.example.com/services/x');
    await section.locator('#traffic-drop-enabled').uncheck();
    await section.getByRole('button', { name: 'Save Settings' }).click();
    await expect(section.getByText('Alert settings saved.')).toBeVisible();

    await page.reload();
    await expect(section.locator('#alert-webhook')).toHaveValue('https://hooks.example.com/services/x');
    await expect(section.locator('#traffic-drop-enabled')).not.toBeChecked();
    await expect(section.locator('#traffic-alerts-enabled')).toBeChecked();
  });
