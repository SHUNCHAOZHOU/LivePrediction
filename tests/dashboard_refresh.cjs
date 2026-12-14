// Browser regression checks. Requires Playwright and its Chromium browser.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const symbols = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'DOGEUSDT'];
const boundary = Math.floor(Date.now() / 900000) * 900000;
const clock = boundary + 60000;
const sha = 'a'.repeat(40);
const dataUrl = 'https://raw.githubusercontent.com/owner/repo/live-data/snapshot.json';
const html = fs.readFileSync(path.join(__dirname, '../liveprediction/dashboard.html'), 'utf8')
  .replace('<head>', `<head><meta name="prediction-data-url" content="${dataUrl}">`);
const forecast = {
  direction: 'up', probability_up: 0.6, summary: 'Fixture forecast.',
  counterargument: 'Fixture counterargument.', news: {status: 'none_found', summary: 'No new catalyst.'},
  sources: [{url: 'https://example.com/market', kind: 'market', evidence: 'Fixture source.'}],
};

function rows(start, settled = false) {
  return symbols.map(symbol => ({
    id: `${symbol}-${start}`, symbol, created_ms: start - 180000, start_ms: start, due_ms: start + 900000,
    issued_ms: start, status: settled ? 'settled' : 'pending', forecast,
    start_price: '100', end_price: settled ? '101' : null, correct: settled ? 1 : null,
    return_pct: settled ? 1 : null, settled_ms: settled ? start + 901000 : null, error: null,
  }));
}

function snapshot(predictions, generatedAt) {
  const by_symbol = Object.fromEntries(symbols.map(symbol => {
    const own = predictions.filter(r => r.symbol === symbol);
    const scored = own.filter(r => r.status === 'settled').length;
    return [symbol, {total: own.length, scored, correct: scored, accuracy: scored ? 1 : null,
      always_up_accuracy: scored ? 1 : null, brier_score: scored ? 0.16 : null,
      pending: own.length - scored, failed: 0, ties: 0, wilson_95: null}];
  }));
  return {generated_at_ms: generatedAt, stats: {horizon_minutes: 15, by_symbol}, predictions};
}

const old = snapshot(rows(boundary - 900000), boundary - 60000);
const fresh = snapshot([...rows(boundary), ...rows(boundary - 900000, true)], boundary + 15000);
const cors = {'access-control-allow-origin': '*'};

async function scenario(browser, initial = {}) {
  const state = {branch: old, limited: false, offline: false, apiCalls: 0, ...initial};
  const page = await browser.newPage({viewport: {width: 390, height: 844}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(now => {
    window.testNow = now;
    Date.now = () => window.testNow;
    // Drive refreshes explicitly so this regression check never waits on a timer.
    window.setInterval = () => 0;
  }, clock);
  await page.route('https://dashboard.test/', route => route.fulfill({contentType: 'text/html', body: html}));
  await page.route(dataUrl + '*', route => state.offline ? route.abort() : route.fulfill({json: state.branch, headers: cors}));
  await page.route('https://api.github.com/repos/owner/repo/git/ref/heads/live-data*', route => {
    state.apiCalls++;
    return state.limited
      ? route.fulfill({status: 403, json: {message: 'Rate limit exceeded'}, headers: {
        ...cors, 'x-ratelimit-reset': String((clock + 600000) / 1000),
        'access-control-expose-headers': 'x-ratelimit-reset',
      }})
      : route.fulfill({json: {object: {sha}}, headers: cors});
  });
  await page.route(`https://raw.githubusercontent.com/owner/repo/${sha}/snapshot.json`, route =>
    route.fulfill({json: fresh, headers: cors}));
  await page.goto('https://dashboard.test/');
  await page.waitForFunction(() => !document.querySelector('#refresh-data').disabled);
  return {page, state, errors};
}

async function refresh(page) {
  await page.evaluate(() => refresh(true));
}

async function assertCurrent(page) {
  for (const symbol of symbols) {
    await page.click(`[data-symbol="${symbol}"]`);
    assert.equal(await page.locator('#history tr').count(), 2);
    const first = await page.locator('#history tr').first().innerText();
    assert.ok(first.includes('Awaiting result'));
    assert.ok((await page.locator('#history tr').last().innerText()).includes('Correct'));
  }
}

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    // A cached branch response omits the current window. Resolve the latest
    // commit and keep its data even if subsequent branch reads are older.
    const a = await scenario(browser);
    await assertCurrent(a.page);
    assert.equal(a.state.apiCalls, 1);
    await a.page.locator('#history button').last().click();
    assert.equal(await a.page.locator('#show-latest').isVisible(), true);
    await a.page.click('#show-latest');
    assert.equal(await a.page.locator('#show-latest').isVisible(), false);
    await a.page.locator('#history button').last().click();
    await a.page.click('#refresh-data');
    await a.page.waitForFunction(() => !document.querySelector('#refresh-data').disabled);
    assert.equal(await a.page.locator('#show-latest').isVisible(), false);
    await assertCurrent(a.page);
    assert.equal(a.state.apiCalls, 1, 'Repeated refresh must respect the metadata cooldown');
    assert.equal(await a.page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(a.errors, []);
    await a.page.close();

    // The current forecast can be present while the previous result is stale.
    const b = await scenario(browser, {branch: snapshot([...rows(boundary), ...rows(boundary - 900000)], boundary + 1000)});
    await assertCurrent(b.page);
    assert.equal(b.state.apiCalls, 1);
    assert.deepEqual(b.errors, []);
    await b.page.close();

    // Rate limiting must leave the cached history visible, display its age,
    // and defer metadata retries until the server's reset time.
    const c = await scenario(browser, {limited: true});
    assert.equal(await c.page.locator('#history tr').count(), 1);
    assert.ok((await c.page.locator('#connection').innerText()).startsWith('Waiting for latest data'));
    await refresh(c.page);
    assert.equal(c.state.apiCalls, 1);
    c.state.limited = false;
    await c.page.evaluate(now => {window.testNow = now;}, clock + 601001);
    await refresh(c.page);
    assert.equal(c.state.apiCalls, 2);
    await assertCurrent(c.page);
    assert.deepEqual(c.errors, []);
    await c.page.close();

    // A broken mutable-branch request can still recover through the commit URL.
    const d = await scenario(browser, {offline: true});
    await assertCurrent(d.page);
    assert.equal(d.state.apiCalls, 1);
    assert.deepEqual(d.errors, []);
    await d.page.close();
    console.log('Passed: missing-window recovery, overdue result recovery, no stale rollback, latest-view navigation, rate-limit backoff, network fallback and mobile layout.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
