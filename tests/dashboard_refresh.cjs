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
    coin_flip: {origin: 'live', direction: 'down', status: settled ? 'settled' : 'pending', created_ms: start - 180000,
      issued_ms: start, start_price: '100', end_price: settled ? '101' : null,
      correct: settled ? 0 : null, error: null},
  }));
}

function snapshot(predictions, generatedAt) {
  const by_symbol = Object.fromEntries(symbols.map(symbol => {
    const own = predictions.filter(r => r.symbol === symbol);
    const scored = own.filter(r => r.status === 'settled').length;
    const coins = own.filter(r => r.coin_flip);
    const coinScored = coins.filter(r => r.coin_flip.status === 'settled');
    const paired = coinScored.filter(r => r.status === 'settled');
    return [symbol, {total: own.length, scored, correct: scored, accuracy: scored ? 1 : null,
      always_up_accuracy: scored ? 1 : null, brier_score: scored ? 0.16 : null,
      pending: own.length - scored, failed: 0, ties: 0, wilson_95: null,
      coin_flip: {total: coins.length, scored: coinScored.length, correct: 0,
        live_total: coins.filter(r => r.coin_flip.origin === 'live').length,
        backfilled_total: coins.filter(r => r.coin_flip.origin === 'backfill').length,
        accuracy: coinScored.length ? 0 : null, pending: coins.length - coinScored.length, ties: 0,
        first_window_ms: coins.length ? Math.min(...coins.map(r => r.start_ms)) : null,
        paired_scored: paired.length, paired_coin_correct: 0, paired_codex_correct: paired.length,
        paired_coin_accuracy: paired.length ? 0 : null, paired_codex_accuracy: paired.length ? 1 : null}}];
  }));
  return {generated_at_ms: generatedAt, stats: {horizon_minutes: 15, by_symbol}, predictions};
}

const old = snapshot(rows(boundary - 900000), boundary - 60000);
const fresh = snapshot([...rows(boundary), ...rows(boundary - 900000, true)], boundary + 15000);
const cors = {'access-control-allow-origin': '*'};

async function scenario(browser, initial = {}) {
  const state = {branch: old, revision: fresh, limited: false, offline: false, apiCalls: 0, ...initial};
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
    route.fulfill({json: state.revision, headers: cors}));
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
    assert.equal(await page.locator('#history tr').last().locator('td').nth(8).innerText(), 'Down');
    assert.equal(await page.locator('#history tr').last().locator('td').nth(9).innerText(), 'Incorrect');
    assert.equal(await page.locator('#coin-title').innerText(), symbol.replace('USDT', '') + ' · Coin-flip baseline');
    assert.equal(await page.locator('#coin-accuracy').innerText(), '0.0%');
    assert.equal(await page.locator('#coin-paired').innerText(), 'Same 1 scored window: Codex 100.0% (1/1) · Coin flip 0.0% (0/1).');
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

    // Coin settlement can lag while all model results are already current.
    const staleCoins = [...rows(boundary), ...rows(boundary - 900000, true)];
    for (const row of staleCoins.filter(r => r.status === 'settled')) {
      row.coin_flip.status = 'pending'; row.coin_flip.correct = null;
    }
    const e = await scenario(browser, {branch: snapshot(staleCoins, boundary + 1000)});
    await assertCurrent(e.page);
    assert.equal(e.state.apiCalls, 1);
    assert.deepEqual(e.errors, []);
    await e.page.close();

    // Historical windows have no synthetic coin result; future draws stay hidden.
    const unscoredCoins = [...rows(boundary + 900000), ...rows(boundary)];
    for (const row of unscoredCoins) {
      if (row.start_ms === boundary) row.coin_flip = null;
      else {
        row.status = 'ready'; row.forecast = null; row.issued_ms = null;
        row.coin_flip.status = 'ready'; row.coin_flip.direction = null;
        row.coin_flip.issued_ms = null;
      }
    }
    const f = await scenario(browser, {branch: snapshot(unscoredCoins, boundary + 15000)});
    assert.equal(f.state.apiCalls, 0);
    assert.equal(await f.page.locator('#coin-accuracy').innerText(), '—');
    assert.equal(await f.page.locator('#coin-score').innerText(), '0 / 0');
    assert.equal(await f.page.locator('#coin-status').innerText(), 'Pending 1 · Flat 0');
    assert.equal(await f.page.locator('#history tr').first().locator('td').nth(8).innerText(), '—');
    assert.equal(await f.page.locator('#history tr').first().locator('td').nth(9).innerText(), 'Scheduled');
    assert.equal(await f.page.locator('#history tr').last().locator('td').nth(9).innerText(), '—');
    assert.ok((await f.page.locator('#detail').innerText()).includes('The coin flip is locked and will be revealed'));
    assert.deepEqual(f.errors, []);
    await f.page.close();

    // Retrospective draws count cumulatively while retaining visible provenance.
    const backfilled = [...rows(boundary), ...rows(boundary - 900000, true)];
    for (const row of backfilled.filter(r => r.status === 'settled')) {
      row.coin_flip.origin = 'backfill'; row.coin_flip.created_ms = clock;
    }
    const g = await scenario(browser, {branch: snapshot(backfilled, boundary + 15000)});
    assert.equal(await g.page.locator('#coin-score').innerText(), '0 / 1');
    assert.ok((await g.page.locator('#coin-start').innerText()).includes('Live draws 1 · Backfilled draws 1'));
    assert.equal(await g.page.locator('#history tr').last().locator('td').nth(9).innerText(), 'Incorrect · Backfilled');
    await g.page.locator('#history button').last().click();
    const detail = await g.page.locator('#detail').innerText();
    assert.ok(detail.includes('Backfilled at'));
    assert.ok(detail.includes('Historical simulation'));
    assert.ok(!detail.includes('Locked at'));
    assert.equal(await g.page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(g.errors, []);
    await g.page.close();
    console.log('Passed: cache recovery, overdue model/coin results, no stale rollback, latest-view navigation, rate-limit backoff, network fallback, per-asset baseline comparisons, hidden future draws, backfill provenance and mobile layout.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
