import { defineConfig } from '@playwright/test';

// Two origins, because the product is two things. The backend serves the app
// and its API; the marketing site is a separate set of static pages served
// elsewhere. They shared one origin behind nginx when these tests were
// written, which is why the landing suite used to point at the app and get a
// redirect to /login.
const APP_URL = process.env.BASE_URL || 'http://127.0.0.1:8020';
const SITE_URL = process.env.SITE_URL || 'http://127.0.0.1:8099';

export default defineConfig({
  testDir: './tests',
  timeout: 30000,
  retries: 1,
  reporter: [['html', { open: 'never' }], ['list']],
  use: {
    baseURL: APP_URL,
    extraHTTPHeaders: {
      'Accept': 'application/json',
    },
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'api',
      testMatch: /api\.spec\.ts/,
    },
    {
      name: 'tracking',
      testMatch: /tracking\.spec\.ts/,
    },
    {
      name: 'auth',
      testMatch: /auth\.spec\.ts/,
    },
    {
      name: 'dashboard',
      testMatch: /dashboard\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // The live debug console: real traffic arrives as a new row with what
      // happened to it, and the details dialog opens and closes.
      name: 'debugconsole',
      testMatch: /debugconsole\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // /ws/live on the dashboard: the first-visit guide turning over when a
      // pageview lands, and conversions announced as they happen.
      name: 'firstvisit',
      testMatch: /(firstvisit|liveconversions|dashboardmotion|funnelcards)\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      name: 'goaledit',
      testMatch: /goal(edit|value|filter|props|target)\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      name: 'goalcreate',
      testMatch: /goalcreate\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // Notes on the traffic graph: the list under it, and the marker and
      // tooltip on the canvas, which nothing but a browser can look at.
      name: 'annotations',
      testMatch: /annotations\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // The settings page's API tokens, from minting one to it no longer
      // working. Needs a browser for the page and a plain client for the
      // token, which is how the two are used.
      name: 'apitokens',
      testMatch: /apitokens\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // A website's blocking rules, from the settings page to a pageview
      // that is not recorded.
      name: 'blockrules',
      testMatch: /(blockrules|alertwebhook)\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // Page speed (#228): the optional vitals script, from a page to the card.
      name: 'vitals',
      testMatch: /vitals\.spec\.ts/,
    },
    {
      name: 'localhost',
      testMatch: /localhost\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      name: 'mobilepadding',
      testMatch: /mobilepadding\.spec\.ts/,
      use: { baseURL: SITE_URL },
    },
    {
      name: 'invite',
      testMatch: /invite\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // Reads the browser console. Alpine's CSP build does not throw on an
      // expression it cannot evaluate, it warns and renders nothing, so this
      // is the only project that can catch a silently dead control.
      name: 'csp',
      testMatch: /csp\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      // Loads the built tracker in a real engine and asserts the console stays
      // clean. No login: this is what a customer's own page does.
      name: 'tracker-console',
      testMatch: /tracker-console\.spec\.ts/,
    },
    {
      // Measures what the built stylesheet does, not whether a class exists.
      // The only check that would have caught Tailwind 4 changing the default
      // border colour underneath 217 elements.
      name: 'css-contract',
      testMatch: /css-contract\.spec\.ts/,
    },
    {
      // Measures what the built stylesheet does, not whether a class exists.
      // The only check that would have caught Tailwind 4 changing the default
      // border colour underneath 217 elements.
      name: 'css-contract',
      testMatch: /css-contract\.spec\.ts/,
    },
    {
      name: 'landing',
      testMatch: /landing\.spec\.ts/,
      use: { baseURL: SITE_URL },
    },
    {
      // The four scenes on the marketing site: that they play, that they
      // hold still for prefers-reduced-motion, and that they switch to the
      // phone layout.
      name: 'animations',
      testMatch: /animations\.spec\.ts/,
      use: { baseURL: SITE_URL },
    },
    {
      name: 'public-dashboard',
      testMatch: /public-dashboard\.spec\.ts/,
    },
    {
      name: 'ecommerce',
      testMatch: /ecommerce\.spec\.ts/,
    },
    {
      name: 'team',
      testMatch: /team\.spec\.ts/,
      dependencies: ['auth'],
    },
    {
      name: 'advanced-features',
      testMatch: /advanced-features\.spec\.ts/,
      dependencies: ['auth'],
    },
  ],
});
