/**
 * Argusmetrics page speed (#228): the three Core Web Vitals, once per page.
 *
 * A script of its own, beside tracker.min.js and never inside it, so the
 * tracker stays as small as it is and a site that does not want this sends
 * nothing extra:
 *
 *   <script src="https://YOUR-INSTANCE/static/vitals.min.js" data-tracking-code="YOUR_CODE" defer></script>
 *
 * What it sends, when the page is hidden or left, is the page's path, its
 * screen width and four numbers: Largest Contentful Paint, Interaction to Next
 * Paint and Time to First Byte in milliseconds, and Cumulative Layout Shift.
 * No identifier of any kind: not the visitor hash, not a cookie, nothing that
 * ties one report to another. Browsers without the APIs send nothing.
 *
 * Measured the way the web-vitals library does, in short:
 *   LCP  the last largest-contentful-paint before the first input
 *   INP  the longest interaction (event entries with an interactionId)
 *   CLS  the largest burst of layout shifts, a burst ending after a 1 s gap
 *        or at 5 s long, shifts right after input not counted
 */
(function () {
  'use strict';

  var script = document.currentScript || document.querySelector('script[src*="vitals"][data-tracking-code]');
  if (!script || typeof PerformanceObserver !== 'function' || !window.fetch) return;

  var code = script.getAttribute('data-tracking-code');
  if (!code) return;
  if (navigator.doNotTrack === '1' || window.doNotTrack === '1') return;
  var host = location.hostname;
  if ((host === 'localhost' || host === '127.0.0.1' || host === '[::1]') &&
      script.getAttribute('data-track-localhost') !== 'true') return;

  var endpoint = script.getAttribute('data-api-endpoint');
  if (!endpoint) {
    try {
      endpoint = new URL(script.src).origin + '/api/v1/analytics/track-vitals';
    } catch (e) {
      return;
    }
  }

  var lcp = null;
  var inp = null;
  var cls = 0;
  var burst = 0;
  var burstStart = 0;
  var burstLast = 0;
  var sent = false;

  function watch(type, each, extra) {
    try {
      var options = { type: type, buffered: true };
      for (var key in extra) options[key] = extra[key];
      new PerformanceObserver(function (list) {
        list.getEntries().forEach(each);
      }).observe(options);
    } catch (e) {
      // This browser does not report this kind of entry.
    }
  }

  watch('largest-contentful-paint', function (entry) {
    lcp = entry.startTime;
  });

  watch('layout-shift', function (entry) {
    if (entry.hadRecentInput) return;
    if (burst && entry.startTime - burstLast < 1000 && entry.startTime - burstStart < 5000) {
      burst += entry.value;
    } else {
      burst = entry.value;
      burstStart = entry.startTime;
    }
    burstLast = entry.startTime;
    if (burst > cls) cls = burst;
  });

  watch('event', function (entry) {
    if (entry.interactionId && (inp === null || entry.duration > inp)) inp = entry.duration;
  }, { durationThreshold: 40 });

  function ttfb() {
    var nav = performance.getEntriesByType && performance.getEntriesByType('navigation')[0];
    return nav && nav.responseStart > 0 ? nav.responseStart : null;
  }

  function round(value) {
    return value === null ? null : Math.round(value);
  }

  function send() {
    if (sent) return;
    sent = true;
    var body = {
      tracking_code: code,
      path: location.pathname,
      screen_width: window.screen ? window.screen.width : null,
      lcp: round(lcp),
      inp: round(inp),
      cls: Math.round(cls * 10000) / 10000,
      ttfb: round(ttfb())
    };
    try {
      fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        keepalive: true,
        credentials: 'omit',
        mode: 'cors'
      }).catch(function () {});
    } catch (e) {
      // Nothing to do, and nobody to tell.
    }
  }

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') send();
  });
  window.addEventListener('pagehide', send);
})();
