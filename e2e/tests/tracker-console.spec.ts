import { readFileSync } from 'node:fs';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { test, expect } from '@playwright/test';

/**
 * The tracker must be silent in a customer's console.
 *
 * It was not. Every page load of every site running it threw:
 *
 *     Uncaught ReferenceError: checkScrollMilestones is not defined
 *
 * recordScrollDepth had that name back when it fired an event at 25, 50, 75
 * and 100 per cent. The rename missed one caller inside a setTimeout, and a
 * free variable in JavaScript is only resolved when it is reached, so the
 * build was clean, the minifier was right not to touch a name it could not
 * resolve, and CI's check that the artifact matched the source passed. It had
 * to reach a real browser to be noticed, and the browser that noticed was a
 * customer's, whose own end-to-end suite asserts zero console errors.
 *
 * There is a static check now (frontend/tracking-script/check-globals.js) that
 * would have caught this one at build time. This test is the other half: it
 * runs the real artifact in a real engine, so it catches the failures a parser
 * cannot see, and it is the shape of the check that actually found the bug.
 *
 * Errors are collected from both channels deliberately. An uncaught throw from
 * a timer callback arrives as 'pageerror', not as a console message, which is
 * exactly how this one behaved.
 */

/** Everything the page complained about, from both channels. */
function collectProblems(page: import('@playwright/test').Page): string[] {
    const problems: string[] = [];
    page.on('console', message => {
        if (message.type() === 'error') problems.push(`console: ${message.text()}`);
    });
    page.on('pageerror', error => problems.push(`pageerror: ${error.message}`));
    return problems;
}

/** A person's user agent. Headless Chromium says "HeadlessChrome", which the
 *  tracker refuses (#103), so the page presents this one instead. */
const PERSON_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36';

/** A page that loads the tracker exactly as a customer's site does. */
async function pageWithTracker(page: import('@playwright/test').Page, baseURL: string,
                               { trackLocalhost = true, doNotTrack = false, asPerson = true, userAgent = '' } = {}) {
    // Playwright's browser reports navigator.webdriver and a HeadlessChrome
    // user agent, and the tracker now refuses both (#103). The page acts as a
    // person unless a test asks otherwise, so the DNT and localhost tests
    // below are refused for their own reason and not for this one.
    // The endpoints are stubbed: this is about whether the script runs, not
    // about what it sends, and a real request would be refused for an
    // unverified domain anyway.
    await page.route('**/api/v1/analytics/**', route =>
        route.fulfill({ status: 200, body: '{"success":true}' }));

    await page.setContent(`
        <!doctype html>
        <html><head><title>Customer site</title></head>
        <body>
            <h1>A page</h1>
            <div style="height: 4000px">Tall enough that scroll depth is measurable.</div>
            <a href="https://example.com/elsewhere">An outbound link</a>
            <a href="/handbook.pdf" download>A download</a>
            ${doNotTrack ? `<script>Object.defineProperty(navigator, 'doNotTrack', { get: () => '1' });</script>` : ''}
            ${asPerson ? `<script>Object.defineProperty(navigator, 'webdriver', { get: () => false });</script>` : ''}
            <script>Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(userAgent || PERSON_UA)} });</script>
            <script src="${baseURL}/static/tracker.min.js"
                    data-tracking-code="console-check"
                    ${trackLocalhost ? 'data-track-localhost="true"' : ''}></script>
        </body></html>
    `, { waitUntil: 'load' });
}

test.describe('The tracker is silent in the console', () => {
    test('a page load produces no errors at all', async ({ page, baseURL }) => {
        const problems = collectProblems(page);

        await pageWithTracker(page, baseURL!);

        // The initial scroll reading is on a 100ms timer, and that timer is
        // where the ReferenceError came from. A test that does not wait for it
        // passes against the broken build.
        await page.waitForTimeout(600);

        expect(problems, problems.join('\n')).toEqual([]);
    });

    test('scrolling produces no errors either', async ({ page, baseURL }) => {
        const problems = collectProblems(page);

        await pageWithTracker(page, baseURL!);
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await page.evaluate(() => window.scrollTo(0, 3800));
        await page.waitForTimeout(400);

        expect(problems, problems.join('\n')).toEqual([]);
    });

    test('the public interface is actually there', async ({ page, baseURL }) => {
        /**
         * Guards the two tests above against passing for the wrong reason. A
         * script that fails to load at all is also perfectly quiet.
         */
        await pageWithTracker(page, baseURL!);

        const api = await page.evaluate(() => Object.keys((window as any).argus || {}));

        expect(api).toContain('track');
        expect(api).toContain('trackEvent');
        expect(api).toContain('trackEcommerce');
    });

    test('the initial reading happens without scrolling', async ({ page, baseURL }) => {
        /**
         * The bug was not only noise. That timer takes the first measurement,
         * for a page that is already scrolled when it loads: an anchor link, a
         * restored position on back navigation. While it threw, a visitor who
         * landed halfway down and read without scrolling reported no depth at
         * all, and the dashboard's scroll figures were quietly missing them.
         */
        // Observed rather than intercepted, for two reasons. pageWithTracker
        // registers its own catch-all and Playwright lets the last route
        // registered win, so a second route for the same paths never runs. And
        // the depth goes out through sendBeacon, which a request listener sees
        // and a narrower route may not.
        let depthSent: number | null = null;
        page.on('request', request => {
            if (!request.url().includes('/track-scroll')) return;
            depthSent = JSON.parse(request.postData() || '{}').depth ?? null;
        });

        await pageWithTracker(page, baseURL!);
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);

        // Leaving is what sends it.
        await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
        await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
        await page.waitForTimeout(300);

        expect(depthSent).not.toBeNull();
        expect(depthSent!).toBeGreaterThan(0);
    });

    /**
     * #106. Pageviews and events checked Do Not Track and local development;
     * the scroll report checked neither. A visitor who had asked not to be
     * tracked sent no pageview and then, on leaving, sent the path and how far
     * they read. Both tests below go through exactly the flow the test above
     * proves does send, so they cannot pass by nothing ever being sent.
     */
    async function scrollAndLeave(page: import('@playwright/test').Page) {
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
        await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
        await page.waitForTimeout(300);
    }

    test('Do Not Track also stops the scroll report', async ({ page, baseURL }) => {
        const sent: string[] = [];
        page.on('request', request => {
            if (request.url().includes('/api/v1/analytics/')) sent.push(request.url());
        });

        // Set inside the page, before the tracker, rather than with an init
        // script: an init script only runs on navigation, and navigating to
        // about:blank first left a page that sent nothing at all, so the test
        // passed against the unfixed tracker too.
        await pageWithTracker(page, baseURL!, { doNotTrack: true });
        await scrollAndLeave(page);

        expect(sent, `sent with Do Not Track on:\n${sent.join('\n')}`).toEqual([]);
    });

    test('a local page sends no scroll report either', async ({ page, baseURL }) => {
        const sent: string[] = [];
        page.on('request', request => {
            if (request.url().includes('/api/v1/analytics/')) sent.push(request.url());
        });

        // setContent leaves the page on about:blank, which has no hostname and
        // therefore counts as local, the same as file://.
        await pageWithTracker(page, baseURL!, { trackLocalhost: false });
        await scrollAndLeave(page);

        expect(sent, `sent from a local page:\n${sent.join('\n')}`).toEqual([]);
    });

    /**
     * #103. Crawlers that run JavaScript ran the tracker: Meta's alone sent
     * about 175,000 pageviews to one instance in nine days. Each test goes
     * through the flow that sends a pageview and a scroll report for a person.
     */
    test('an automated browser sends nothing', async ({ page, baseURL }) => {
        const sent: string[] = [];
        page.on('request', r => { if (r.url().includes('/api/v1/analytics/')) sent.push(r.url()); });

        await pageWithTracker(page, baseURL!, { asPerson: false });
        await scrollAndLeave(page);

        expect(sent, sent.join('\n')).toEqual([]);
    });

    test('a crawler user agent sends nothing', async ({ page, baseURL }) => {
        const sent: string[] = [];
        page.on('request', r => { if (r.url().includes('/api/v1/analytics/')) sent.push(r.url()); });

        await pageWithTracker(page, baseURL!, {
            userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36 (compatible; meta-externalagent/1.1)',
        });
        await scrollAndLeave(page);

        expect(sent, sent.join('\n')).toEqual([]);
    });

    /**
     * #109. Google Tag Manager loads the tracker with injectScript, which
     * cannot put data attributes on the tag, so its template passes the
     * settings in window.argusConfig. The tracker used to ignore that, start
     * without a tracking code, and send nothing.
     */
    test('settings from window.argusConfig work, as GTM passes them', async ({ page, baseURL }) => {
        const bodies: any[] = [];
        page.on('request', r => {
            if (r.url().endsWith('/api/v1/analytics/track')) bodies.push(JSON.parse(r.postData() || '{}'));
        });
        await page.route('**/api/v1/analytics/**', route =>
            route.fulfill({ status: 200, body: '{"success":true}' }));

        await page.setContent(`
            <!doctype html><html><head><title>GTM site</title></head><body>
            <script>
                Object.defineProperty(navigator, 'webdriver', { get: () => false });
                Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(PERSON_UA)} });
                window.argusConfig = {
                    trackingCode: 'gtmcode1',
                    apiEndpoint: '${baseURL}/api/v1/analytics/track',
                    trackLocalhost: true
                };
            </script>
            <script src="${baseURL}/static/tracker.min.js"></script>
            </body></html>`, { waitUntil: 'load' });
        await page.waitForTimeout(500);

        expect(bodies.length, 'no pageview was sent').toBe(1);
        expect(bodies[0].tracking_code).toBe('gtmcode1');
    });

    test('trackEvent called from another script keeps the tracking code', async ({ page, baseURL }) => {
        // document.currentScript is the calling script during a synchronous
        // call, so reading the code from it lost the code.
        const events: any[] = [];
        page.on('request', r => {
            if (r.url().endsWith('/track-event')) events.push(JSON.parse(r.postData() || '{}'));
        });
        await pageWithTracker(page, baseURL!);
        await page.addScriptTag({ content: "argus.trackEvent('clicked_cta')" });
        await page.waitForTimeout(400);

        expect(events.map(e => e.tracking_code)).toEqual(['console-check']);
    });

    /**
     * #107. In a single-page app the report of how far /old was read went out
     * after the URL had already changed, and arrived as the depth of /new.
     * Both ways of leaving: pushState, and the back button (popstate), where
     * the URL has changed before any script runs.
     */
    test('a depth is reported for the page it was read on, in a single-page app', async ({ page }) => {
        // The tracker is served from the same made-up origin: Chrome refuses a
        // public-looking page loading a script from 127.0.0.1 (Private Network
        // Access), which has nothing to do with what is tested here.
        const trackerJs = readFileSync('../backend/app/static/tracker.min.js', 'utf8');
        await page.route('http://shop.test/tracker.min.js', route =>
            route.fulfill({ contentType: 'application/javascript', body: trackerJs }));
        await page.route('http://shop.test/api/**', route =>
            route.fulfill({ status: 200, body: '{"success":true}' }));
        await page.route(/^http:\/\/shop\.test\/(old|new)$/, route => route.fulfill({
            contentType: 'text/html',
            body: `<!doctype html><html><body>
                <div style="height: 4000px">Tall enough to scroll.</div>
                <script>
                    Object.defineProperty(navigator, 'webdriver', { get: () => false });
                    Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(PERSON_UA)} });
                </script>
                <script src="/tracker.min.js" data-tracking-code="spa-check"
                        data-api-endpoint="http://shop.test/api/v1/analytics/track" data-track-localhost="true"></script>
            </body></html>`,
        }));
        const depths: { path: string, depth: number }[] = [];
        page.on('request', r => {
            if (r.url().includes('/track-scroll')) depths.push(JSON.parse(r.postData() || '{}'));
        });

        await page.goto('http://shop.test/old');
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await page.evaluate(() => history.pushState({}, '', '/new'));
        await page.waitForTimeout(300);

        expect(depths.map(d => d.path), 'pushState').toEqual(['/old']);

        await page.evaluate(() => window.scrollTo(0, 3500));
        await page.waitForTimeout(400);
        await page.goBack();
        await page.waitForTimeout(300);

        expect(depths.map(d => d.path), 'back button').toEqual(['/old', '/new']);
    });

    /**
     * Automated traffic opens pages and touches nothing. The tracker says
     * when somebody did, once per pageview, and that is what the dashboard
     * counts as an engaged visitor (#298). Three things have to hold for the
     * number to mean anything: a page nobody touches reports nothing, an
     * event a script made up reports nothing, and a person reports once
     * however much they do.
     */
    test('a touch is reported once per pageview, and only when a person made it', async ({ page }) => {
        const trackerJs = readFileSync('../backend/app/static/tracker.min.js', 'utf8');
        await page.route('http://shop.test/tracker.min.js', route =>
            route.fulfill({ contentType: 'application/javascript', body: trackerJs }));
        await page.route('http://shop.test/api/**', route =>
            route.fulfill({ status: 200, body: '{"success":true}' }));
        await page.route(/^http:\/\/shop\.test\/(old|new)$/, route => route.fulfill({
            contentType: 'text/html',
            body: `<!doctype html><html><body>
                <div style="height: 4000px">Tall enough to scroll.</div>
                <script>
                    Object.defineProperty(navigator, 'webdriver', { get: () => false });
                    Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(PERSON_UA)} });
                </script>
                <script src="/tracker.min.js" data-tracking-code="spa-check"
                        data-api-endpoint="http://shop.test/api/v1/analytics/track" data-track-localhost="true"></script>
            </body></html>`,
        }));
        const sent: string[] = [];
        const touched: { path: string }[] = [];
        page.on('request', r => {
            if (r.method() !== 'POST') return;
            sent.push(new URL(r.url()).pathname);
            if (r.url().endsWith('/track-engaged')) touched.push(JSON.parse(r.postData() || '{}'));
        });

        await page.goto('http://shop.test/old');
        // What a crawler does: load, let the script run, scroll to wake the
        // lazy images, and fire a made-up event or two.
        await page.evaluate(() => {
            window.scrollTo(0, 2000);
            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }));
            document.dispatchEvent(new MouseEvent('pointermove', { bubbles: true }));
        });
        await page.waitForTimeout(1400);

        expect(sent, 'the pageview itself was sent, so silence below means something')
            .toContain('/api/v1/analytics/track');
        expect(touched, 'nobody touched anything').toEqual([]);

        await page.mouse.move(120, 140);
        await page.mouse.move(160, 180);
        await page.keyboard.press('ArrowDown');
        await page.waitForTimeout(300);

        expect(touched, 'a person, however busy, is one report').toEqual([{ tracking_code: 'spa-check', path: '/old' }]);

        // A new pageview is marked on its own, and a touch in its first
        // second waits for the pageview to have left before it follows.
        await page.evaluate(() => history.pushState({}, '', '/new'));
        await page.keyboard.press('ArrowDown');
        await page.waitForTimeout(200);
        expect(touched.map(t => t.path), 'held back for the head start').toEqual(['/old']);

        await page.waitForTimeout(1200);
        expect(touched.map(t => t.path), 'then sent, for the new page').toEqual(['/old', '/new']);
    });
});

/**
 * A customer's site and the instance are different origins, which is the only
 * way the tracker is ever used and the one thing the tests above, served from
 * the instance itself, never exercised (#166).
 *
 * Two real HTTP servers on two ports, because a page and an API on different
 * ports are different origins and the browser applies its real CORS rules.
 * Routed (stubbed) responses did not: Playwright's fulfilled preflight was let
 * through for a credentialed beacon, and the test passed against the broken
 * tracker. The "instance" answers as the real one does for these endpoints:
 * Access-Control-Allow-Origin: * and no Allow-Credentials. A POST only counts
 * as received if it got past the preflight, so a report that dies in the CORS
 * check never lands in the lists below.
 */
test.describe('The tracker on a site that is not the instance', () => {
    const CORS = {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': '*',
        'Access-Control-Allow-Headers': '*',
    };
    const trackerJs = readFileSync('../backend/app/static/tracker.min.js', 'utf8');

    let pageviews: any[] = [];
    let depths: any[] = [];
    let instance: Server;
    let site: Server;
    let instanceUrl = '';
    let siteUrl = '';

    function listen(server: Server): Promise<string> {
        return new Promise(resolve => server.listen(0, '127.0.0.1', () =>
            resolve(`http://127.0.0.1:${(server.address() as AddressInfo).port}`)));
    }

    test.beforeAll(async () => {
        instance = createServer((req, res) => {
            if (req.method === 'OPTIONS') {
                res.writeHead(204, CORS).end();
                return;
            }
            let raw = '';
            req.on('data', chunk => raw += chunk);
            req.on('end', () => {
                const body = JSON.parse(raw || '{}');
                if (req.url!.endsWith('/track')) pageviews.push(body);
                if (req.url!.endsWith('/track-scroll')) depths.push(body);
                res.writeHead(200, { ...CORS, 'Content-Type': 'application/json' }).end('{"success":true}');
            });
        });
        instanceUrl = await listen(instance);

        site = createServer((req, res) => {
            if (req.url === '/tracker.min.js') {
                res.writeHead(200, { 'Content-Type': 'application/javascript' }).end(trackerJs);
                return;
            }
            res.writeHead(200, { 'Content-Type': 'text/html' }).end(`<!doctype html><html><body>
                <div style="height: 4000px">Tall enough to scroll.</div>
                <script>
                    Object.defineProperty(navigator, 'webdriver', { get: () => false });
                    Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(PERSON_UA)} });
                </script>
                <script src="/tracker.min.js" data-tracking-code="cors-check"
                        data-api-endpoint="${instanceUrl}/api/v1/analytics/track" data-track-localhost="true"></script>
            </body></html>`);
        });
        siteUrl = await listen(site);
    });

    test.afterAll(() => {
        instance.close();
        site.close();
    });

    test.beforeEach(() => {
        pageviews = [];
        depths = [];
    });

    async function open(page: import('@playwright/test').Page, referer?: string) {
        await page.goto(`${siteUrl}/a`, referer ? { referer } : {});
        await page.waitForTimeout(300);
    }

    async function leave(page: import('@playwright/test').Page) {
        await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
        await page.waitForTimeout(300);
    }

    test('the scroll depth arrives (#166)', async ({ page }) => {
        await open(page);
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await leave(page);

        expect(pageviews.length, 'the pageview, as a control that the servers are reachable').toBe(1);
        expect(depths.length, 'no scroll report reached the server').toBe(1);
        expect(depths[0].path).toBe('/a');
        expect(depths[0].depth).toBeGreaterThan(0);
    });

    test('the depth is reported again once it has grown (#167)', async ({ page }) => {
        await open(page);
        await page.evaluate(() => window.scrollTo(0, 800));
        await page.waitForTimeout(400);
        await leave(page);
        await leave(page); // nothing new since: must not send again
        await page.evaluate(() => window.scrollTo(0, 3800));
        await page.waitForTimeout(400);
        await leave(page);

        expect(depths.length, JSON.stringify(depths)).toBe(2);
        expect(depths[1].depth).toBeGreaterThan(depths[0].depth);
        expect(depths[1].depth).toBeGreaterThan(90);
    });

    test('replaceState on the same path is not a new pageview (#177)', async ({ page }) => {
        await open(page);
        expect(pageviews.length, 'the first pageview').toBe(1);

        await page.evaluate(() => history.replaceState({ scrollY: 120 }, ''));
        await page.waitForTimeout(300);
        expect(pageviews.length, 'replaceState on the same path').toBe(1);

        await page.evaluate(() => history.replaceState({}, '', '/c'));
        await page.waitForTimeout(300);
        expect(pageviews.map(p => p.path), 'replaceState to another path').toEqual(['/a', '/c']);
    });

    test('the referrer is sent on the first pageview only (#177)', async ({ page }) => {
        await open(page, 'https://www.google.com/search?q=x');
        await page.evaluate(() => history.pushState({}, '', '/b'));
        await page.waitForTimeout(300);
        await page.evaluate(() => history.pushState({}, '', '/c'));
        await page.waitForTimeout(300);

        expect(pageviews.map(p => p.path)).toEqual(['/a', '/b', '/c']);
        expect(pageviews.map(p => p.referrer)).toEqual(['https://www.google.com/search', null, null]);
    });
});

/**
 * #279 and #280, on a made-up site that answers every path, as a single-page
 * app does. The tracker and the endpoints are served from that same origin
 * (see the single-page test above for why), and what is asserted is what
 * leaves the browser.
 */
test.describe('The tracker counts once and keeps secrets out of the path', () => {
    const trackerJs = readFileSync('../backend/app/static/tracker.min.js', 'utf8');
    const HEX = 'd41d8cd98f00b204e9800998ecf8427e';
    const UUID = '550e8400-e29b-41d4-a716-446655440000';

    type Sent = { pageviews: any[], events: any[], depths: any[] };

    async function site(page: import('@playwright/test').Page, attributes = '', copies = 1): Promise<Sent> {
        const sent: Sent = { pageviews: [], events: [], depths: [] };
        const tag = `<script src="/tracker.min.js" data-tracking-code="once-check"
            data-api-endpoint="http://shop.test/api/v1/analytics/track" data-track-localhost="true" ${attributes}></script>`;

        await page.route('http://shop.test/**', route => {
            const url = new URL(route.request().url());
            if (url.pathname === '/tracker.min.js') {
                return route.fulfill({ contentType: 'application/javascript', body: trackerJs });
            }
            if (url.pathname.startsWith('/api/')) {
                return route.fulfill({ status: 200, body: '{"success":true}' });
            }
            return route.fulfill({
                contentType: 'text/html',
                body: `<!doctype html><html><body>
                    <div style="height: 4000px">Tall enough to scroll.</div>
                    <script>
                        Object.defineProperty(navigator, 'webdriver', { get: () => false });
                        Object.defineProperty(navigator, 'userAgent', { get: () => ${JSON.stringify(PERSON_UA)} });
                    </script>
                    ${tag.repeat(copies)}
                </body></html>`,
            });
        });
        page.on('request', request => {
            const body = () => JSON.parse(request.postData() || '{}');
            if (request.url().endsWith('/track')) sent.pageviews.push(body());
            if (request.url().endsWith('/track-event')) sent.events.push(body());
            if (request.url().endsWith('/track-scroll')) sent.depths.push(body());
        });
        return sent;
    }

    async function go(page: import('@playwright/test').Page, path: string) {
        await page.evaluate(to => history.pushState({}, '', to), path);
        await page.waitForTimeout(250);
    }

    /** What a router that renders the tag in its head does on each page change. */
    async function addTagAgain(page: import('@playwright/test').Page) {
        await page.evaluate(() => new Promise<void>(resolve => {
            const tag = document.createElement('script');
            tag.src = '/tracker.min.js';
            tag.setAttribute('data-tracking-code', 'once-check');
            tag.setAttribute('data-api-endpoint', 'http://shop.test/api/v1/analytics/track');
            tag.setAttribute('data-track-localhost', 'true');
            tag.onload = () => resolve();
            document.head.appendChild(tag);
        }));
    }

    async function toHash(page: import('@playwright/test').Page, hash: string) {
        await page.evaluate(to => { window.location.hash = to; }, hash);
        await page.waitForTimeout(250);
    }

    test('a site routed in the fragment is measured page by page when asked (#177)', async ({ page }) => {
        const sent = await site(page, 'data-hash-routing="true"');

        await page.goto('http://shop.test/app/#/start');
        await page.waitForTimeout(300);
        await toHash(page, '#/pricing');
        await toHash(page, '#!/users/7?token=abc');
        // The same route again, and a place on the page, are not new pages.
        await toHash(page, '#!/users/7?token=def');
        // Back twice: once to the same route with the other query, which is
        // not a page change, and once more to the page before.
        for (let step = 0; step < 2; step++) {
            await page.evaluate(() => history.back());
            await page.waitForTimeout(250);
        }

        expect(sent.pageviews.map(p => p.path)).toEqual(
            ['/app/start', '/app/pricing', '/app/users/7', '/app/pricing']
        );
        expect(JSON.stringify(sent.pageviews), 'what followed the ? in the fragment').not.toContain('abc');
    });

    test('without the setting a fragment is a place on the page, not a page (#177)', async ({ page }) => {
        const sent = await site(page);

        await page.goto('http://shop.test/a');
        await page.waitForTimeout(300);
        await toHash(page, '#/pricing');
        await toHash(page, '#section');

        expect(sent.pageviews.map(p => p.path)).toEqual(['/a']);
    });

    test('with the setting an ordinary anchor is still not a page, and excluded routes stay out (#177)', async ({ page }) => {
        const sent = await site(page, 'data-hash-routing="true" data-exclude-paths="/admin"');

        await page.goto('http://shop.test/');
        await page.waitForTimeout(300);
        await toHash(page, '#section');
        await toHash(page, '#/admin/users');
        await toHash(page, '#/pricing');

        expect(sent.pageviews.map(p => p.path)).toEqual(['/', '/pricing']);
    });

    test('a second copy of the script does not count anything twice (#279)', async ({ page }) => {
        const sent = await site(page, '', 2);

        await page.goto('http://shop.test/a');
        await page.waitForTimeout(300);
        expect(sent.pageviews.map(p => p.path), 'the tag twice in the page').toEqual(['/a']);

        // The case from production: the tag put back in at every page change.
        for (const path of ['/b', '/c', '/d']) {
            await addTagAgain(page);
            await go(page, path);
        }

        expect(sent.pageviews.map(p => p.path)).toEqual(['/a', '/b', '/c', '/d']);
        // Truthy, not true: the build writes booleans as 1 and 0.
        expect(await page.evaluate(() => Boolean((window as any).argusTrackerLoaded)),
            'the flag keeps its name in the built file, so two builds agree on it').toBe(true);
    });

    test('excluded paths send nothing, and the pages around them still count (#280)', async ({ page }) => {
        const sent = await site(page, 'data-exclude-paths="/admin, /aktivera/*"');

        await page.goto('http://shop.test/admin/users');
        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await page.evaluate(() => (window as any).argus.trackEvent('saved_user'));
        await page.evaluate(() => (window as any).argus.track());
        await go(page, '/pricing');
        expect(sent.pageviews.map(p => p.path), 'leaving the admin area').toEqual(['/pricing']);
        expect(sent.events, 'an event on an excluded page').toEqual([]);
        expect(sent.depths, 'the depth of an excluded page').toEqual([]);

        await page.evaluate(() => (window as any).argus.trackEvent('clicked_cta'));
        await go(page, '/admin');
        await go(page, '/pricing');
        await go(page, `/aktivera/${HEX}`);
        await go(page, '/aktivera');
        await go(page, '/administrator');

        expect(sent.pageviews.map(p => p.path))
            .toEqual(['/pricing', '/pricing', '/aktivera', '/administrator']);
        expect(sent.events.map(e => e.event_name), 'the control: events are sent elsewhere')
            .toEqual(['clicked_cta']);
    });

    test('a token in the path is masked, in the page and in the referrer (#280)', async ({ page }) => {
        const sent = await site(page);

        await page.goto(`http://shop.test/reset-password/${HEX}?token=abc&ref=mail`,
            { referer: `https://mail.example/invite/${UUID}/open?id=7` });
        await page.waitForTimeout(300);
        await go(page, '/blog/how-to-install-argusmetrics-on-your-own-server');
        await go(page, '/shop/iphone-15-pro-max-256gb-black-titanium');
        await go(page, '/orders/1234567890123456789');
        await go(page, '/invite/V1StGXR8_Z5jdHi6B-myT4kq9XnLpW0c');

        expect(sent.pageviews.map(p => p.path)).toEqual([
            '/reset-password/:token?ref=mail',
            '/blog/how-to-install-argusmetrics-on-your-own-server',
            '/shop/iphone-15-pro-max-256gb-black-titanium',
            '/orders/1234567890123456789',
            '/invite/:token',
        ]);
        expect(sent.pageviews[0].referrer).toBe('https://mail.example/invite/:token/open');

        await page.evaluate(() => window.scrollTo(0, 2000));
        await page.waitForTimeout(400);
        await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
        await page.waitForTimeout(300);
        expect(sent.depths.map(d => d.path), 'the depth carries the masked path too').toEqual(['/invite/:token']);
    });

    /**
     * Links are looked at when they are clicked, by one listener on the
     * document, where there used to be a listener on every link and an
     * observer for links added later. The page keeps the clicks from
     * navigating, so everything can be clicked in one visit.
     */
    test('clicks on outbound links and downloads are reported, wherever the link came from', async ({ page }) => {
        const sent = await site(page, 'data-exclude-outbound="partner.example"');
        await page.goto('http://shop.test/links');
        await page.evaluate(() => {
            // On the window and in the capture phase, so it also holds for the
            // link below that stops its click from going any further.
            window.addEventListener('click', event => event.preventDefault(), true);
            document.body.insertAdjacentHTML('afterbegin', `
                <a id="out" href="https://elsewhere.example/page?secret=1">Elsewhere</a>
                <a id="nested" href="https://nested.example/"><span id="inner"><img alt="A logo" src="data:,"></span></a>
                <a id="quiet" href="https://quiet.example/">Quiet</a>
                <a id="blank" href="/pricing" target="_blank">Pricing in a new tab</a>
                <a id="file" href="/files/Handbook.PDF">The handbook</a>
                <a id="named" href="/export" download="report.csv">An export</a>
                <a id="inside" href="/about">About</a>
                <a id="partner" href="https://shop.partner.example/">A partner</a>
                <button id="nolink">Not a link</button>`);
            // A site's own handler that keeps the click to itself.
            document.getElementById('quiet')!.addEventListener('click', event => event.stopPropagation());
        });
        // Added after the tracker started, as a single-page app adds them.
        await page.evaluate(() => document.body.insertAdjacentHTML('afterbegin',
            '<a id="late" href="https://late.example/">Late</a>'));

        for (const id of ['out', 'inner', 'quiet', 'blank', 'file', 'named', 'late', 'inside', 'partner', 'nolink']) {
            await page.evaluate(target => document.getElementById(target)!.click(), id);
        }
        await page.waitForTimeout(400);

        const outbound = sent.events.filter(e => e.event_name === 'Outbound Link').map(e => e.properties);
        expect(outbound.map(p => p.url)).toEqual([
            'https://elsewhere.example/page',
            'https://nested.example/',
            'https://quiet.example/',
            'http://shop.test/pricing',
            'https://late.example/',
        ]);
        expect(outbound.map(p => p.text)).toEqual(['Elsewhere', 'A logo', 'Quiet', 'Pricing in a new tab', 'Late']);
        expect(outbound.every(p => p.from_page === '/links')).toBe(true);

        const downloads = sent.events.filter(e => e.event_name === 'file_download').map(e => e.properties);
        expect(downloads.map(p => [p.filename, p.file_type, p.url])).toEqual([
            ['Handbook.PDF', 'pdf', 'http://shop.test/files/Handbook.PDF'],
            ['report.csv', 'csv', 'http://shop.test/export'],
        ]);
        expect(sent.events.length, 'nothing for the inside link, the excluded domain or the button').toBe(7);
    });

    test('the masking can be turned off', async ({ page }) => {
        const sent = await site(page, 'data-mask-path-tokens="false"');

        await page.goto(`http://shop.test/commit/${HEX}`);
        await page.waitForTimeout(300);

        expect(sent.pageviews.map(p => p.path)).toEqual([`/commit/${HEX}`]);
    });
});
