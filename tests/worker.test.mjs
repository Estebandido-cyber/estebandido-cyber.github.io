// Unit tests for worker/widgets-sync.js with an in-memory KV. Run: node tests/worker.test.mjs
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const tmp = join(mkdtempSync(join(tmpdir(), 'worker-')), 'worker.mjs');   // .js in repo → load as ES module
writeFileSync(tmp, readFileSync(join(here, '..', 'worker', 'widgets-sync.js')));
const worker = (await import(pathToFileURL(tmp))).default;

function makeEnv() {
  const store = new Map(), meta = new Map(), puts = [];
  const kv = {
    get: async k => (store.has(k) ? store.get(k) : null),
    put: async (k, v, o = {}) => { puts.push({ k, o }); store.set(k, v); if (o.metadata) meta.set(k, o.metadata); else meta.delete(k); },
    list: async ({ prefix = '' } = {}) => ({ list_complete: true, keys: [...store.keys()].filter(k => k.startsWith(prefix))
      .map(name => (meta.has(name) ? { name, metadata: meta.get(name) } : { name })) }),
  };
  return { env: { SYNC_SECRET: 'K', WIDGET_DATA: kv }, store, meta, puts, kv };
}
const call = (env, method, path, { key = 'K', body } = {}) =>
  worker.fetch(new Request('https://x.dev' + path, { method, headers: key ? { 'X-Secret': key } : {}, body }), env)
    .then(async r => ({ status: r.status, text: await r.text(), origin: r.headers.get('access-control-allow-origin') }));

const RealDate = Date;
const setDay = d => { globalThis.Date = class extends RealDate { constructor(...a) { super(...(a.length ? a : [d + 'T10:00:00Z'])); } static now() { return new RealDate(d + 'T10:00:00Z').getTime(); } }; };

let failed = 0;
async function t(name, fn) {
  try { await fn(); console.log('  ✓ worker: ' + name); }
  catch (e) { failed++; console.log('  ✗ worker: ' + name + '\n      ' + e.message); }
}

await t('auth: missing or wrong key → 401, preflight allowed', async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, 'GET', '/data/fire-sim', { key: null })).status, 401);
  assert.equal((await call(env, 'GET', '/data/fire-sim', { key: 'widget-sync-secret-2024' })).status, 401);
  assert.equal((await call(env, 'OPTIONS', '/data/fire-sim', { key: null })).status, 204);
  assert.equal((await call(env, 'GET', '/data/fire-sim')).origin, 'https://estebandido-cyber.github.io');
});

await t('data: save, load, empty key returns {}, bad keys and big bodies rejected', async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, 'POST', '/data/fire-sim', { body: '{"a":1}' })).status, 200);
  assert.equal((await call(env, 'GET', '/data/fire-sim')).text, '{"a":1}');
  assert.equal((await call(env, 'GET', '/data/never-saved')).text, '{}');
  assert.equal((await call(env, 'GET', '/data/Bad_Key')).status, 400);
  assert.equal((await call(env, 'GET', '/data/bak:fire-sim:2026-01-01')).status, 400);
  assert.equal((await call(env, 'POST', '/data/fire-sim', { body: 'x'.repeat(5_000_001) })).status, 413);
  assert.equal((await call(env, 'POST', '/data/workout', { body: 'x'.repeat(4_999_999) })).status, 200);
});

await t('backups: one per widget per day, holds the previous value, 30-day TTL', async () => {
  const { env, store, puts } = makeEnv();
  setDay('2026-10-20');
  await call(env, 'POST', '/data/fire-sim', { body: '{"v":"A"}' });            // first ever: nothing to back up
  assert.deepEqual([...store.keys()], ['fire-sim']);
  await call(env, 'POST', '/data/fire-sim', { body: '{"v":"B"}' });            // backs up A
  setDay('2026-10-21');
  puts.length = 0;
  await call(env, 'POST', '/data/fire-sim', { body: '{"v":"C"}' });            // backs up B
  await call(env, 'POST', '/data/fire-sim', { body: '{"v":"D"}' });
  await call(env, 'POST', '/data/fire-sim', { body: '{"v":"E"}' });
  assert.equal(puts.length, 4, 'expected 1 backup write + 3 data writes');
  assert.equal(store.get('bak:fire-sim:2026-10-21'), '{"v":"B"}');
  assert.equal(puts.find(p => p.k.startsWith('bak:')).o.expirationTtl, 30 * 86400);
  const list = JSON.parse((await call(env, 'GET', '/backups/fire-sim')).text);
  assert.deepEqual(list.dates, ['2026-10-21', '2026-10-20']);
  assert.equal((await call(env, 'GET', '/backups/fire-sim/2026-10-20')).text, '{"v":"A"}');
  assert.equal((await call(env, 'GET', '/backups/fire-sim/2025-01-01')).status, 404);
  assert.equal((await call(env, 'POST', '/backups/fire-sim', { body: '{}' })).status, 405);
  assert.equal((await call(env, 'GET', '/backups/fire-sim', { key: null })).status, 401);
  globalThis.Date = RealDate;
});

await t('backups: a failing backup never blocks the save', async () => {
  const { env, store, kv } = makeEnv();
  store.set('fire-sim', '{"v":"OLD"}');
  const get = kv.get;
  kv.get = async k => { if (k.startsWith('bak:')) throw new Error('KV down'); return get(k); };
  const warn = console.warn; console.warn = () => {};
  const r = await call(env, 'POST', '/data/fire-sim', { body: '{"v":"NEW"}' });
  console.warn = warn;
  assert.equal(r.status, 200);
  assert.equal(store.get('fire-sim'), '{"v":"NEW"}');
});

await t('hub: summaries saved as metadata on the same put, listed by GET /hub', async () => {
  const { env, puts } = makeEnv();
  setDay('2026-10-20');
  await call(env, 'POST', '/data/fire-sim', { body: JSON.stringify({ savedAt: '2026-10-19T08:00:00Z', S: {}, hub: { total: 1 } }) });
  await call(env, 'POST', '/data/fire-sim', { body: JSON.stringify({ savedAt: '2026-10-20T09:00:00Z', S: {}, hub: { total: 2 } }) }); // + backup
  await call(env, 'POST', '/data/workout', { body: JSON.stringify({ sessions: [], hub: { n: 3 } }) });          // no savedAt → server time
  await call(env, 'POST', '/data/kalstrack', { body: JSON.stringify({ days: {} }) });                           // no hub yet
  await call(env, 'POST', '/data/notes', { body: 'not json' });
  await call(env, 'POST', '/data/xpenser', { body: JSON.stringify({ hub: { t: 'x'.repeat(1200) } }) });         // too big for metadata
  assert.equal(puts.filter(p => !p.k.startsWith('bak:')).length, 6, 'summary must not cost extra writes');
  const r = await call(env, 'GET', '/hub');
  assert.equal(r.status, 200);
  const hub = JSON.parse(r.text);
  assert.deepEqual(hub['fire-sim'], { savedAt: '2026-10-20T09:00:00Z', hub: { total: 2 } });
  assert.deepEqual(hub.workout.hub, { n: 3 });
  assert.equal(hub.workout.savedAt, '2026-10-20T10:00:00.000Z');
  assert.equal(hub.kalstrack.hub, undefined);
  assert.ok(hub.kalstrack.savedAt && hub.notes.savedAt && hub.xpenser.savedAt);
  assert.equal(hub.xpenser.hub, undefined, 'oversized summary dropped, save kept');
  assert.ok(!Object.keys(hub).some(k => k.startsWith('bak:')), 'backups excluded');
  assert.equal((await call(env, 'GET', '/hub', { key: null })).status, 401);
  assert.equal((await call(env, 'POST', '/hub', { body: '{}' })).status, 405);
  globalThis.Date = RealDate;
});

await t('price proxy: ticker validated', async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, 'GET', '/price?ticker=%3Cscript%3E')).status, 400);
});

// Synthetic Yahoo chart: bars at 09:00 Paris (08:00Z, gmtoffset 3600)
const bar = d => Math.floor(new RealDate(d + 'T08:00:00Z').getTime() / 1000);
const chart = (rows, meta = {}) => JSON.stringify({ chart: { result: [{
  meta: { currency: 'EUR', gmtoffset: 3600, dataGranularity: '1d', ...meta },
  timestamp: rows.map(r => bar(r[0])), indicators: { quote: [{ close: rows.map(r => r[1]) }] } }] } });
async function withFetch(responder, fn) {
  const real = globalThis.fetch, urls = [];
  globalThis.fetch = async (u) => { urls.push(String(u)); const [status, body] = responder(String(u)); return new Response(body, { status }); };
  try { await fn(urls); } finally { globalThis.fetch = real; }
}

await t('ath: max of confirmed daily closes; today, nulls and zeros ignored', async () => {
  const { env } = makeEnv();
  setDay('2026-12-03');
  const rows = [['2024-01-02', 5.1], ['2025-02-19', 6.9], ['2025-03-01', null], ['2025-04-07', 0],
                ['2026-11-28', 6.5], ['2026-12-02', 6.6], ['2026-12-03', 7.5]];   // today's 7.5 = intraday, never counts
  await withFetch(() => [200, chart(rows)], async urls => {
    const r = await call(env, 'GET', '/ath?ticker=WPEA.PA');
    assert.equal(r.status, 200);
    assert.deepEqual(JSON.parse(r.text), { ticker: 'WPEA.PA', currency: 'EUR', ath: 6.9, athDate: '2025-02-19',
      close: 6.6, closeDate: '2026-12-02', first: '2024-01-02', n: 4 });
    assert.ok(urls[0].includes('/v8/finance/chart/WPEA.PA?interval=1d&range=max'), urls[0]);
  });
  globalThis.Date = RealDate;
});

await t('ath: never uses weekly/monthly bars (falls back to period1/period2 daily)', async () => {
  const { env } = makeEnv();
  setDay('2026-12-03');
  await withFetch(u => u.includes('range=max') ? [200, chart([['2025-01-06', 9]], { dataGranularity: '1mo' })]
                                                : [200, chart([['2025-01-06', 8], ['2025-01-07', 8.2]])], async urls => {
    const out = JSON.parse((await call(env, 'GET', '/ath?ticker=AAPL')).text);
    assert.equal(urls.filter(u => u.includes('interval=1d')).length, 2);
    assert.ok(urls[1].includes('interval=1d&period1=0&period2='), urls[1]);
    assert.equal(out.ath, 8.2);
  });
  globalThis.Date = RealDate;
});

await t('ath: bad ticker 400, upstream failure 502, needs the key', async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, 'GET', '/ath?ticker=%3Cx%3E')).status, 400);
  assert.equal((await call(env, 'GET', '/ath?ticker=WPEA.PA', { key: null })).status, 401);
  await withFetch(() => [500, 'boom'], async () => {
    assert.equal((await call(env, 'GET', '/ath?ticker=WPEA.PA')).status, 502);
  });
  await withFetch(() => [200, '{"chart":{"result":null}}'], async () => {
    assert.equal((await call(env, 'GET', '/ath?ticker=WPEA.PA')).status, 502);
  });
});

await t('history: confirmed daily closes only, in date order, rounded', async () => {
  const { env } = makeEnv();
  setDay('2026-12-03');
  const rows = [['2024-01-02', 5.123456], ['2024-01-03', null], ['2024-01-04', 5.2], ['2026-12-02', 6.6], ['2026-12-03', 7.5]];
  await withFetch(() => [200, chart(rows)], async () => {
    const r = await call(env, 'GET', '/history?ticker=WPEA.PA');
    assert.equal(r.status, 200);
    assert.deepEqual(JSON.parse(r.text), { ticker: 'WPEA.PA', currency: 'EUR', d: ['2024-01-02', '2024-01-04', '2026-12-02'], c: [5.1235, 5.2, 6.6], partial: false });
  });
  assert.equal((await call(env, 'GET', '/history?ticker=%3Cx%3E')).status, 400);
  assert.equal((await call(env, 'GET', '/history?ticker=WPEA.PA', { key: null })).status, 401);
  globalThis.Date = RealDate;
});

await t('history/ath: empty recent daily bars filled from hourly bars; estimates never reach zone or ATH', async () => {
  const daily = chart([['2026-12-16', 6.8], ['2026-12-17', 7], ['2026-12-18', null], ['2026-12-21', null], ['2026-12-22', 7.3]]);
  const hours = (rows, meta) => JSON.stringify({ chart: { result: [{ meta: { currency: 'EUR', gmtoffset: 3600, previousClose: 7.15, ...meta },
    timestamp: rows.map(r => bar(r[0]) + r[1] * 3600), indicators: { quote: [{ close: rows.map(r => r[2]) }] } }] } });
  const rows = [['2026-12-17', 8, 6.99], ['2026-12-18', 0, 7.0], ['2026-12-18', 8, 7.4], ['2026-12-21', 0, 7.1], ['2026-12-21', 8, 7.16], ['2026-12-22', 0, 7.3]];
  const get = async (path, hourly) => {
    let out;
    await withFetch(u => u.includes('interval=1h') ? hourly : [200, daily], async () => {
      out = JSON.parse((await call(makeEnv().env, 'GET', path + '?ticker=WPEA.PA')).text); });
    return out;
  };
  setDay('2026-12-22');
  const open = [200, hours(rows, { regularMarketTime: bar('2026-12-22') })];
  let h = await get('/history', open);
  assert.deepEqual([h.d, h.c, h.partial], [['2026-12-16', '2026-12-17', '2026-12-18', '2026-12-21'], [6.8, 7, 7.4, 7.15], true]);
  let a = await get('/ath', open);
  assert.deepEqual([a.ath, a.athDate, a.close, a.closeDate], [7.15, '2026-12-21', 7.15, '2026-12-21'], 'official previous close counts, the 7.4 estimate does not');
  // Before today's session previousClose belongs to an older day: not used
  const before = [200, hours(rows.slice(0, 5), { regularMarketTime: bar('2026-12-21') })];
  h = await get('/history', before);
  assert.equal(h.c[3], 7.16);
  a = await get('/ath', before);
  assert.deepEqual([a.close, a.closeDate], [7, '2026-12-17']);
  // Hourly chart down: what the daily one has, flagged partial
  h = await get('/history', [500, 'boom']);
  assert.deepEqual([h.d, h.partial], [['2026-12-16', '2026-12-17'], true]);
  globalThis.Date = RealDate;
});

// ── /cal: Google Calendar "Fire" through the Apps Script bridge ──
const calEnv = () => { const m = makeEnv(); m.env.CAL_URL = 'https://script.google.com/macros/s/ABC/exec'; m.env.CAL_TOKEN = 'T0K'; return m; };
const S0 = 1766358000000, S1 = S0 + 28 * 86400000;   // a Monday 00:00 Paris + 4 weeks

await t('cal: forwards range + token, keeps timed events only, sorted, fields clipped', async () => {
  const { env } = calEnv();
  const ev = [
    { id: 'b', t: 'Drums', s: S0 + 7200000, e: S0 + 9000000, d: 'x'.repeat(3000), l: 'Studio' },
    { id: 'a', t: 'Bici Saône', s: S0 + 3600000, e: S0 + 7200000, extra: 1 },
    { id: 'bad1', t: '', s: S0, e: S0 + 1 }, { id: 'bad2', t: 'No end', s: S0 }, { id: 'bad3', t: 'Backwards', s: S0 + 5, e: S0 },
  ];
  await withFetch(() => [200, JSON.stringify({ v: 1, events: ev })], async urls => {
    const r = await call(env, 'GET', `/cal?start=${S0}&end=${S1}`);
    assert.equal(r.status, 200);
    const u = new URL(urls[0]);
    assert.equal(u.origin + u.pathname, 'https://script.google.com/macros/s/ABC/exec');
    assert.equal(u.searchParams.get('token'), 'T0K');
    assert.equal(u.searchParams.get('start'), String(S0));
    assert.equal(u.searchParams.get('end'), String(S1));
    const out = JSON.parse(r.text);
    assert.equal(out.v, 1);
    assert.deepEqual(out.events.map(e => e.id), ['a', 'b']);
    assert.equal(out.events[0].extra, undefined);
    assert.equal(out.events[1].d.length, 2000);
    assert.equal(out.events[1].l, 'Studio');
    assert.ok(!r.text.includes('T0K'), 'token must never reach the browser');
  });
});

await t('cal: not configured 503, bad range 400, needs the key, GET only', async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, 'GET', `/cal?start=${S0}&end=${S1}`)).status, 503);
  const c = calEnv().env;
  assert.equal((await call(c, 'GET', `/cal?start=${S0}&end=${S0}`)).status, 400);
  assert.equal((await call(c, 'GET', `/cal?start=abc&end=${S1}`)).status, 400);
  assert.equal((await call(c, 'GET', `/cal?start=${S0}&end=${S0 + 50 * 86400000}`)).status, 400);
  assert.equal((await call(c, 'GET', `/cal?start=${S0}&end=${S1}`, { key: null })).status, 401);
  assert.equal((await call(c, 'POST', `/cal?start=${S0}&end=${S1}`, { body: '{}' })).status, 405);
});

await t('cal: a bad CAL_URL or a crash answers 502 with the reason (never an exception without CORS)', async () => {
  for (const bad of ['"https://script.google.com/macros/s/ABC/exec"', 'T0K', 'http://script.google.com/x']) {
    const { env } = calEnv(); env.CAL_URL = bad;
    const r = await call(env, 'GET', `/cal?start=${S0}&end=${S1}`);
    assert.equal(r.status, 502, bad); assert.ok(r.text.includes('CAL_URL is not a valid URL'), r.text);
    assert.equal(r.origin, 'https://estebandido-cyber.github.io');
  }
  const { env } = calEnv(); env.CAL_URL = '  https://script.google.com/macros/s/ABC/exec \n';   // stray spaces are fine
  await withFetch(() => [200, '{"v":1,"events":[]}'], async () => {
    assert.equal((await call(env, 'GET', `/cal?start=${S0}&end=${S1}`)).status, 200);
  });
  const real = globalThis.fetch; globalThis.fetch = async () => { throw new Error('dns'); };
  try { const r = await call(env, 'GET', `/cal?start=${S0}&end=${S1}`); assert.equal(r.status, 502); assert.ok(r.text.includes('unreachable'), r.text); }
  finally { globalThis.fetch = real; }
});

await t('cal: script errors, HTML pages and upstream failures → 502', async () => {
  const { env } = calEnv();
  for (const [status, body, says] of [[200, '{"error":"unauthorized"}', 'Calendar: unauthorized'], [200, '<html>Sign in</html>', 'web page'],
                                      [404, 'Not found', 'HTTP 404'], [200, '{"v":1}', 'bad answer']]) {
    await withFetch(() => [status, body], async () => {
      const r = await call(env, 'GET', `/cal?start=${S0}&end=${S1}`);
      assert.equal(r.status, 502, body);
      assert.ok(r.text.includes(says), r.text);
    });
  }
});

process.exit(failed ? 1 : 0);
