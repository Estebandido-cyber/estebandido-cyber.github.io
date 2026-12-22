/*
 * Cloudflare Worker: widgets-sync
 * Paste into Workers & Pages → widgets-sync → Edit code → Deploy.
 *
 * Requires (Settings → Variables and Secrets):
 *   SYNC_SECRET  (type: Secret)  — the sync key. Never commit it.
 *   WIDGET_DATA  (KV binding)    — already configured.
 *   CAL_URL      (type: Secret)  — the Apps Script web app URL (…/exec) of gas/fire-calendar.gs
 *   CAL_TOKEN    (type: Secret)  — the TOKEN written in that script. Never commit either.
 *
 * Routes:
 *   GET  /data/<key>          → stored JSON ('{}' if empty)
 *   POST /data/<key>          → store body (max 5 MB → 413)
 *   GET  /price?ticker=XXX    → Yahoo Finance chart JSON (used by Lukas)
 *   GET  /ath?ticker=XXX      → { ticker, currency, ath, athDate, close, closeDate, first, n }
 *                               all-time high of the daily CLOSES over the full history,
 *                               confirmed closes only (today's bar is never used)
 *   GET  /history?ticker=XXX  → { ticker, currency, d: [dates], c: [closes], partial } same confirmed daily closes (LUKAS chart);
 *                               days Yahoo left empty are filled from its hourly bars (partial = true while any is)
 *   GET  /backups/<key>       → { key, dates: ['YYYY-MM-DD', …] } newest first
 *   GET  /backups/<key>/<date>→ the backed-up JSON for that day
 *   GET  /hub                 → { <key>: { hub, savedAt } } for every widget (Hub tiles)
 *   GET  /cal?start=MS&end=MS → { v: 1, at, events: [{ id, t, s, e, d?, l? }] } timed events of the
 *                               Google Calendar "Fire" (read-only, via the Apps Script bridge),
 *                               edge-cached 5 min; &fresh=1 skips the cache. 503 if not configured.
 *
 * Hub summaries: when a saved body is JSON with a top-level `hub` object, that
 * object and the body's `savedAt` (or server time) are stored as KV metadata on
 * the same put — no extra write. GET /hub reads them all with one list() call
 * (eventually consistent: may lag a save by up to ~60 s). Metadata is capped at
 * 1 KB by Cloudflare; a bigger summary, a non-JSON body or a body over
 * HUB_PARSE_MAX (CPU budget) is saved normally with savedAt only.
 *
 * Daily backups: on the first save of each day (Europe/Paris), the value that
 * is about to be overwritten is copied to 'bak:<key>:<date>' and auto-deleted
 * after BACKUP_DAYS. So the backup dated D = how the widget looked before
 * its first save on day D. Backup keys contain ':' and can't be reached via /data/.
 */

const ALLOWED_ORIGIN = 'https://estebandido-cyber.github.io';
const KEY_RE    = /^[a-z0-9-]{1,40}$/;          // widget keys like fire-sim, xpenser
const TICKER_RE = /^[A-Za-z0-9.=^_-]{1,20}$/;   // e.g. WPEA.PA, EURUSD=X
const MAX_BODY  = 5_000_000;                    // 5 MB per widget (KV allows 25 MB); keep in sync with LifeSync.LIMIT
const BACKUP_DAYS = 30;
const DATE_RE   = /^\d{4}-\d{2}-\d{2}$/;
const HUB_PARSE_MAX = 1_000_000;                // only parse bodies up to 1 MB for the summary
const META_MAX  = 1000;                         // Cloudflare KV metadata limit is 1024 bytes

// Metadata stored with a widget save: { savedAt, hub? }
function hubMeta(body) {
  let obj = null;
  if (body.length <= HUB_PARSE_MAX) { try { obj = JSON.parse(body); } catch (_) {} }
  const savedAt = (obj && typeof obj.savedAt === 'string' && obj.savedAt.length <= 40) ? obj.savedAt : new Date().toISOString();
  const hub = obj && obj.hub && typeof obj.hub === 'object' && !Array.isArray(obj.hub) ? obj.hub : null;
  if (hub) {
    const meta = { savedAt, hub };
    if (new TextEncoder().encode(JSON.stringify(meta)).length <= META_MAX) return meta;
  }
  return { savedAt };
}

// All widget summaries in one response (skips bak:* and keys saved before summaries existed)
async function listHub(kv) {
  const out = {};
  let cursor;
  for (let page = 0; page < 10; page++) {
    const r = await kv.list(cursor ? { cursor } : {});
    for (const k of r.keys) {
      if (KEY_RE.test(k.name) && k.metadata && typeof k.metadata === 'object') out[k.name] = k.metadata;
    }
    if (r.list_complete !== false || !r.cursor) break;
    cursor = r.cursor;
  }
  return out;
}

function today() {
  try { return new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Paris' }).format(new Date()); }
  catch (_) { return new Date().toISOString().slice(0, 10); }
}

// Copy the current value to bak:<key>:<today> once per day, before it is overwritten
async function backupBeforeWrite(kv, key) {
  const bakKey = `bak:${key}:${today()}`;
  if (await kv.get(bakKey) !== null) return;          // already backed up today
  const current = await kv.get(key);
  if (!current || current === '{}') return;            // nothing worth keeping
  await kv.put(bakKey, current, { expirationTtl: BACKUP_DAYS * 86400 });
}

// ── All-time high from the full daily history (LUKAS "Máximo histórico y zona") ──
// Only confirmed closes count: bars dated today or later (exchange time) are dropped, so an
// intraday quote or an after-close market-maker estimate can never become the ATH.
// Yahoo's `close` is split-adjusted, not dividend-adjusted.
const ATH_TTL = 6 * 3600;
const ATH_TTL_PARTIAL = 1800;                     // some recent daily bar is still missing upstream: ask again soon
function yahooChart(ticker, query) {
  return fetch(`https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(ticker)}?${query}`, {
    headers: { 'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json' },
    cf: { cacheTtl: 0 },   // never reuse a stored Yahoo response: the URL is the same every day, so an edge copy
  });                      // could be yesterday's and lag the close by a day. The computed result is cached instead.
}
// Confirmed daily closes (date-ordered): today's bar (exchange date) and empty/zero closes dropped
function confirmedCloses(json, nowMs = Date.now()) {
  const res = json && json.chart && json.chart.result && json.chart.result[0];
  if (!res) return null;
  const meta = res.meta || {}, ts = res.timestamp || [];
  const close = (res.indicators && res.indicators.quote && res.indicators.quote[0] && res.indicators.quote[0].close) || [];
  const off = Number(meta.gmtoffset) || 0;                       // bars start at the session open: an hour of DST drift can't change the date
  const day = sec => new Date((sec + off) * 1000).toISOString().slice(0, 10);
  const today = day(Math.floor(nowMs / 1000));
  const d = [], c = [];
  for (let i = 0; i < ts.length; i++) {
    const v = close[i];
    if (typeof v !== 'number' || !isFinite(v) || v <= 0) continue;
    const dd = day(ts[i]);
    if (dd >= today) continue;                                    // not a confirmed close yet
    if (d.length && dd <= d[d.length - 1]) { if (dd === d[d.length - 1]) c[c.length - 1] = v; continue; }
    d.push(dd); c.push(v);
  }
  return d.length ? { currency: meta.currency || null, d, c } : null;
}
// Yahoo sometimes leaves recent daily bars empty (close null) or out for days (Euronext, 18 and 21 Dec 2026).
// True when a bar of the last 30 days is empty or the last weekday before today has no close.
function hasRecentGap(json, s, nowMs = Date.now()) {
  const res = json.chart.result[0], off = Number(res.meta && res.meta.gmtoffset) || 0;
  const iso = ms => new Date(ms + off * 1000).toISOString().slice(0, 10);
  const have = new Set(s.d), today = iso(nowMs), since = iso(nowMs - 30 * 86400000);
  let back = 1;
  while ([0, 6].includes(new Date(nowMs + off * 1000 - back * 86400000).getUTCDay())) back++;
  return s.d[s.d.length - 1] < iso(nowMs - back * 86400000)
    || (res.timestamp || []).some(t => { const d = iso(t * 1000); return d >= since && d < today && !have.has(d); });
}
// Fills the missing days from the hourly chart:
//   - the last session, once today's has started: meta.previousClose = the official close
//   - any other day: its last hourly price = an estimate (no closing auction, ~0,1 % off), listed in `est`
// Days without hourly bars (holidays) stay out. partial = something is estimated or the hourly chart failed.
function fillGaps(s, hourly, nowMs = Date.now()) {
  const h = confirmedCloses(hourly, nowMs);                      // last hourly price of each day before today
  if (!h) return { ...s, est: [], partial: true };
  const meta = hourly.chart.result[0].meta || {}, off = Number(meta.gmtoffset) || 0;
  const day = sec => new Date((sec + off) * 1000).toISOString().slice(0, 10);
  const started = day(Number(meta.regularMarketTime) || 0) === day(Math.floor(nowMs / 1000));
  const byDay = new Map(s.d.map((d, i) => [d, s.c[i]])), est = [];
  h.d.forEach((d, i) => {
    if (byDay.has(d) || d < s.d[0]) return;
    if (started && i === h.d.length - 1 && meta.previousClose > 0) byDay.set(d, meta.previousClose);
    else { byDay.set(d, h.c[i]); est.push(d); }
  });
  const d = [...byDay.keys()].sort();
  return { currency: s.currency, d, c: d.map(x => byDay.get(x)), est, partial: est.length > 0 };
}
// Official closes only: an estimate must never set the zone or the ATH
function athFromSeries(all, ticker) {
  const est = new Set(all.est || []), idx = all.d.map((_, i) => i).filter(i => !est.has(all.d[i]));
  const s = { currency: all.currency, d: idx.map(i => all.d[i]), c: idx.map(i => all.c[i]) };
  let ath = -Infinity, athDate = null;
  s.c.forEach((v, i) => { if (v > ath) { ath = v; athDate = s.d[i]; } });
  const n = s.d.length;
  return { ticker, currency: s.currency, ath, athDate, close: s.c[n - 1], closeDate: s.d[n - 1], first: s.d[0], n };
}
// Full series for LUKAS's chart: { ticker, currency, d: ['YYYY-MM-DD'…], c: [close…] }, closes rounded to 4 decimals
function historyFromSeries(s, ticker) {
  return { ticker, currency: s.currency, d: s.d, c: s.c.map(v => Math.round(v * 1e4) / 1e4), partial: !!s.partial };
}
async function athFor(ticker, build = athFromSeries) {
  let r = await yahooChart(ticker, 'interval=1d&range=max');
  let json = r.ok ? await r.json() : null;
  const gran = json && json.chart && json.chart.result && json.chart.result[0] && json.chart.result[0].meta && json.chart.result[0].meta.dataGranularity;
  if (!r.ok || (gran && gran !== '1d')) {                         // never accept weekly/monthly bars: they hide daily highs
    const end = Math.floor(Date.now() / 86400000 + 1) * 86400;   // end of today (UTC)
    r = await yahooChart(ticker, `interval=1d&period1=0&period2=${end}`);
    json = r.ok ? await r.json() : null;
  }
  if (!json) return { status: r.status === 404 ? 404 : 502, body: 'Upstream ' + r.status };
  let s = confirmedCloses(json);
  if (!s) return { status: 502, body: 'No daily closes' };
  if (hasRecentGap(json, s)) {
    let hourly = null;
    try { const h = await yahooChart(ticker, 'interval=1h&range=1mo'); hourly = h.ok ? await h.json() : null; } catch {}
    s = fillGaps(s, hourly);
  }
  return { status: 200, body: JSON.stringify(build(s, ticker)), partial: !!s.partial };
}

// ── Google Calendar "Fire" (read-only) via the Apps Script bridge (gas/fire-calendar.gs) ──
const CAL_TTL = 300;                              // 5 min edge cache
const CAL_MAX_SPAN = 43 * 86400000;               // at most ~6 weeks per request
const clip = (v, n) => (typeof v === 'string' && v ? v.slice(0, n) : undefined);
// Keep only well-formed timed events, newest shape only; unknown fields dropped
function cleanCal(json) {
  if (!json || typeof json !== 'object' || !Array.isArray(json.events)) return null;
  const events = [];
  for (const ev of json.events) {
    if (!ev || typeof ev !== 'object') continue;
    const s = Number(ev.s), e = Number(ev.e), t = clip(ev.t, 200);
    if (!t || !isFinite(s) || !isFinite(e) || e <= s) continue;
    const out = { id: clip(String(ev.id || ''), 200) || `${s}-${t}`, t, s, e };
    const d = clip(ev.d, 2000), l = clip(ev.l, 300);
    if (d) out.d = d;
    if (l) out.l = l;
    events.push(out);
  }
  events.sort((a, b) => a.s - b.s || a.e - b.e);
  return events;
}
async function calendar(env, url) {
  if (!env.CAL_URL || !env.CAL_TOKEN) return { status: 503, body: 'Calendar not configured' };
  const start = Number(url.searchParams.get('start')), end = Number(url.searchParams.get('end'));
  if (!Number.isInteger(start) || !Number.isInteger(end) || start <= 0 || end <= start || end - start > CAL_MAX_SPAN) {
    return { status: 400, body: 'Bad range' };
  }
  const cache = typeof caches !== 'undefined' ? caches.default : null;
  const cacheKey = new Request(`https://cal.cache/${start}/${end}`);
  if (cache && url.searchParams.get('fresh') !== '1') {
    const hit = await cache.match(cacheKey);
    if (hit) return { status: 200, body: await hit.text() };
  }
  let target;
  try { target = new URL(String(env.CAL_URL).trim()); } catch (_) { target = null; }
  if (!target || target.protocol !== 'https:') {
    return { status: 502, body: 'Calendar: CAL_URL is not a valid URL (it must be the Web app URL, https://script.google.com/macros/s/…/exec, without quotes)' };
  }
  target.searchParams.set('token', env.CAL_TOKEN);
  target.searchParams.set('start', String(start));
  target.searchParams.set('end', String(end));
  let r, json = null;
  try {
    r = await fetch(target.toString(), { redirect: 'follow', headers: { 'Accept': 'application/json' } });
    try { json = JSON.parse(await r.text()); } catch (_) {}      // Apps Script errors come back as an HTML page
  } catch (e) { return { status: 502, body: 'Calendar: Apps Script unreachable (check CAL_URL)' }; }
  if (!r.ok) return { status: 502, body: `Calendar: Apps Script answered HTTP ${r.status} (check CAL_URL ends in /exec)` };
  if (!json) return { status: 502, body: 'Calendar: Apps Script answered a web page, not data (deployment must be a Web app, access Anyone, with the latest version)' };
  if (json.error) return { status: 502, body: 'Calendar: ' + String(json.error).slice(0, 100) };
  const events = cleanCal(json);
  if (!events) return { status: 502, body: 'Calendar: bad answer' };
  const body = JSON.stringify({ v: 1, at: Date.now(), events });
  if (cache) await cache.put(cacheKey, new Response(body, { headers: { 'Content-Type': 'application/json', 'Cache-Control': `max-age=${CAL_TTL}` } }));
  return { status: 200, body };
}

function cors() {
  return {
    'Access-Control-Allow-Origin': ALLOWED_ORIGIN,
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, X-Secret, Accept',
    'Access-Control-Max-Age': '86400',
    'Vary': 'Origin',
  };
}

// Constant-time comparison so the key can't be guessed by timing
function safeEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export default {
  async fetch(request, env) {
    const CORS = cors();

    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });

    if (!env.SYNC_SECRET || !safeEqual(request.headers.get('X-Secret') || '', env.SYNC_SECRET)) {
      return new Response('Unauthorized', { status: 401, headers: CORS });
    }

    const url = new URL(request.url);

    // ── Price proxy for Lukas ──
    if (url.pathname === '/price') {
      const ticker = url.searchParams.get('ticker') || '';
      if (!TICKER_RE.test(ticker)) return new Response('Bad ticker', { status: 400, headers: CORS });
      const yahoo = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(ticker)}?interval=1d&range=1d`;
      const r = await fetch(yahoo, {
        headers: { 'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json' },
        cf: { cacheTtl: 300, cacheEverything: true },   // 5-min edge cache
      });
      return new Response(await r.text(), {
        status: r.status,
        headers: { ...CORS, 'Content-Type': 'application/json' },
      });
    }

    // ── All-time high (daily closes, full history) for Lukas ──
    if (url.pathname === '/ath' || url.pathname === '/history') {
      const ticker = url.searchParams.get('ticker') || '';
      if (!TICKER_RE.test(ticker)) return new Response('Bad ticker', { status: 400, headers: CORS });
      const kind = url.pathname.slice(1);
      const cache = typeof caches !== 'undefined' ? caches.default : null;
      const cacheKey = new Request(`https://${kind}-v2.cache/${encodeURIComponent(ticker)}/${today()}`);   // a new day always recomputes
      const hit = cache && await cache.match(cacheKey);
      if (hit) return new Response(await hit.text(), { headers: { ...CORS, 'Content-Type': 'application/json' } });
      let out;
      try { out = await athFor(ticker, kind === 'ath' ? athFromSeries : historyFromSeries); } catch (e) { out = { status: 502, body: 'Upstream error' }; }
      if (out.status === 200 && cache) {
        await cache.put(cacheKey, new Response(out.body, { headers: { 'Content-Type': 'application/json', 'Cache-Control': `max-age=${out.partial ? ATH_TTL_PARTIAL : ATH_TTL}` } }));
      }
      return new Response(out.body, { status: out.status, headers: { ...CORS, 'Content-Type': out.status === 200 ? 'application/json' : 'text/plain' } });
    }

    // ── Google Calendar "Fire" (Do it! week + Hub tile) ──
    if (url.pathname === '/cal') {
      if (request.method !== 'GET') return new Response('Method not allowed', { status: 405, headers: CORS });
      let out;
      try { out = await calendar(env, url); }
      catch (e) { out = { status: 502, body: 'Calendar: Worker error ' + String(e && e.message || e).slice(0, 120) }; }   // never crash: a crash has no CORS header
      return new Response(out.body, { status: out.status,
        headers: { ...CORS, 'Content-Type': out.status === 200 ? 'application/json' : 'text/plain', 'Cache-Control': 'no-store' } });
    }

    // ── Hub summaries ──
    if (url.pathname === '/hub' || url.pathname === '/hub/') {
      if (request.method !== 'GET') return new Response('Method not allowed', { status: 405, headers: CORS });
      return new Response(JSON.stringify(await listHub(env.WIDGET_DATA)),
        { headers: { ...CORS, 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } });
    }

    // ── Daily backups (read-only) ──
    if (url.pathname.startsWith('/backups/')) {
      if (request.method !== 'GET') return new Response('Method not allowed', { status: 405, headers: CORS });
      const [key, date] = url.pathname.slice('/backups/'.length).replace(/\/$/, '').split('/');
      if (!KEY_RE.test(key || '')) return new Response('Bad key', { status: 400, headers: CORS });
      if (date === undefined) {
        const list = await env.WIDGET_DATA.list({ prefix: `bak:${key}:` });
        const dates = list.keys.map(k => k.name.split(':')[2]).sort().reverse();
        return new Response(JSON.stringify({ key, dates }), { headers: { ...CORS, 'Content-Type': 'application/json' } });
      }
      if (!DATE_RE.test(date)) return new Response('Bad date', { status: 400, headers: CORS });
      const value = await env.WIDGET_DATA.get(`bak:${key}:${date}`);
      if (value === null) return new Response('No backup for that date', { status: 404, headers: CORS });
      return new Response(value, { headers: { ...CORS, 'Content-Type': 'application/json' } });
    }

    // ── Widget data ──
    if (!url.pathname.startsWith('/data/')) return new Response('Not found', { status: 404, headers: CORS });
    const key = url.pathname.slice('/data/'.length).replace(/\/$/, '');
    if (!KEY_RE.test(key)) return new Response('Bad key', { status: 400, headers: CORS });

    if (request.method === 'GET') {
      const value = await env.WIDGET_DATA.get(key);
      return new Response(value || '{}', { headers: { ...CORS, 'Content-Type': 'application/json' } });
    }

    if (request.method === 'POST') {
      const body = await request.text();
      if (body.length > MAX_BODY) return new Response('Too large', { status: 413, headers: CORS });
      try { await backupBeforeWrite(env.WIDGET_DATA, key); }
      catch (e) { console.warn('backup failed', key, e); }   // never block the save
      await env.WIDGET_DATA.put(key, body, { metadata: hubMeta(body) });
      return new Response('OK', { headers: CORS });
    }

    return new Response('Method not allowed', { status: 405, headers: CORS });
  },
};
