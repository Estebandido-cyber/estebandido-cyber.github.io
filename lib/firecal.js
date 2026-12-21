/*
 * lib/firecal.js — Google Calendar "Fire", read-only (Do it! week view + Hub tile).
 *
 * Data path: Google Calendar → Apps Script (gas/fire-calendar.gs) → Worker GET /cal (5-min edge cache)
 * → here. Nothing is ever written to Google or to KV. The last answer is kept per device in
 * localStorage 'firecal_v1' so the views paint at once and work offline.
 *
 * Window = Monday 00:00 (local) of the current week → +28 days (this week + 3: the four week tabs).
 * Event = { id, t: title, s: start ms, e: end ms, d?: description, l?: location } (timed only).
 * Colour = by keyword = first word of the title (same rule as Xpenser's recurring keywords),
 * from Week Plan's palette; keywords in the window are coloured in alphabetical order, each at its
 * hashed slot or the next free one, so a keyword keeps its colour while the set of activities stays the same.
 *
 * API: FireCal.load({ fresh }) → { events, at, start, end, ok, cached, error?, detail?, hint? }
 *      FireCal.cached(), FireCal.weekWindow(now), FireCal.keyword(t), FireCal.label(t),
 *      FireCal.colors(events), FireCal.upcoming(events, now, n), FireCal.hours(events, from, to),
 *      FireCal.fmtTime(ms), FireCal.fmtHours(min), FireCal.dayLabel(ms, now)
 */
(function () {
  const LS = 'firecal_v1';
  const WEEKS = 4;
  const PAL = [
    { bg: '#534AB7', tx: '#EEEDFE' }, { bg: '#0F6E56', tx: '#E1F5EE' }, { bg: '#993C1D', tx: '#FAECE7' },
    { bg: '#993556', tx: '#FBEAF0' }, { bg: '#185FA5', tx: '#E6F1FB' }, { bg: '#3B6D11', tx: '#EAF3DE' },
    { bg: '#854F0B', tx: '#FAEEDA' }, { bg: '#A32D2D', tx: '#FCEBEB' }, { bg: '#3C3489', tx: '#EEEDFE' },
    { bg: '#7F77DD', tx: '#EEEDFE' }, { bg: '#1D9E75', tx: '#E1F5EE' }, { bg: '#D85A30', tx: '#FAECE7' },
    { bg: '#5B2D8E', tx: '#F3EAFE' }, { bg: '#1A6B8A', tx: '#E3F4FA' }, { bg: '#7A6010', tx: '#FAF3DC' },
    { bg: '#2D6B3C', tx: '#E3F5EA' }, { bg: '#8A2D60', tx: '#FAE8F2' }, { bg: '#3D5CA8', tx: '#E8EEFB' },
    { bg: '#6B3D1A', tx: '#FAF0E8' }, { bg: '#1A7A6B', tx: '#E0F5F2' },
  ];
  const SKIP = new Set(['le', 'la', 'les', 'l', 'un', 'une', 'des', 'du', 'de', 'el', 'los', 'las', 'the', 'a']);
  const DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

  // ── keywords and colours ──
  const fold = s => (s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  function keyword(title) {
    return fold(title).split(/[^a-z0-9]+/).filter(Boolean).find(w => !SKIP.has(w)) || '';
  }
  function label(title) {                       // the keyword as the owner wrote it: "Bici Saône" → "Bici"
    const k = keyword(title);
    const w = (title || '').split(/\s+/).find(x => keyword(x) === k) || k;
    return w ? w.charAt(0).toUpperCase() + w.slice(1) : '—';
  }
  function hash(str) {                          // FNV-1a
    let h = 0x811c9dc5;
    for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 0x01000193); }
    return h >>> 0;
  }
  function colors(events) {
    const keys = [...new Set((events || []).map(e => keyword(e.t)))].sort();
    const used = new Set(), map = {};
    for (const k of keys) {
      let i = hash(k) % PAL.length;
      for (let n = 0; n < PAL.length && used.has(i); n++) i = (i + 1) % PAL.length;
      used.add(i); map[k] = PAL[i];
    }
    return map;
  }

  // ── time helpers (device local time = Paris for the owner) ──
  function mondayOf(ms) {
    const d = new Date(ms); d.setHours(0, 0, 0, 0);
    d.setDate(d.getDate() - (d.getDay() + 6) % 7);
    return d;
  }
  function addDays(ms, n) { const d = new Date(ms); d.setDate(d.getDate() + n); return d.getTime(); }
  function weekWindow(now = Date.now()) {
    const start = mondayOf(now).getTime();
    return { start, end: addDays(start, WEEKS * 7) };
  }
  const pad = n => String(n).padStart(2, '0');
  function fmtTime(ms) { const d = new Date(ms); return pad(d.getHours()) + ':' + pad(d.getMinutes()); }
  function fmtHours(min) {
    const h = Math.round(min / 6) / 10;          // one decimal, European comma
    return String(h).replace('.', ',') + ' h';
  }
  function dayStart(ms) { const d = new Date(ms); d.setHours(0, 0, 0, 0); return d.getTime(); }
  function dayLabel(ms, now = Date.now()) {
    const diff = Math.round((dayStart(ms) - dayStart(now)) / 86400000);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Tomorrow';
    const d = new Date(ms);
    return DOW[(d.getDay() + 6) % 7] + ' ' + d.getDate();
  }

  // Next n activities that have not ended (one in progress counts first)
  function upcoming(events, now = Date.now(), n = 2) {
    return (events || []).filter(e => e.e > now).sort((a, b) => a.s - b.s || a.e - b.e).slice(0, n);
  }
  // Minutes per keyword inside [from, to), biggest first: [{ k, label, min }]
  function hours(events, from, to) {
    const by = {};
    for (const e of events || []) {
      const m = (Math.min(e.e, to) - Math.max(e.s, from)) / 60000;
      if (m <= 0) continue;
      const k = keyword(e.t);
      (by[k] = by[k] || { k, label: label(e.t), min: 0 }).min += m;
    }
    return Object.values(by).sort((a, b) => b.min - a.min || a.k.localeCompare(b.k));
  }

  // ── data ──
  function valid(ev) {
    return ev && typeof ev.t === 'string' && Number.isFinite(ev.s) && Number.isFinite(ev.e) && ev.e > ev.s;
  }
  function cached() {
    try {
      const c = JSON.parse(localStorage.getItem(LS));
      if (c && Array.isArray(c.events)) { c.events = c.events.filter(valid); return c; }
    } catch (_) {}
    return null;
  }
  // Failure → { error: code, detail: exact reason, hint: what to check }
  const HINTS = [
    [/unauthorized/i, 'CAL_TOKEN in Cloudflare must be exactly the TOKEN written in the Apps Script'],
    [/calendar not found/i, 'CALENDAR_ID in the Apps Script (Calendar → Fire → Settings → Integrate calendar)'],
    [/web page/i, 'Apps Script: Deploy → Manage deployments → Web app, Execute as Me, access Anyone, New version'],
    [/HTTP 404|unreachable|valid URL/i, 'CAL_URL in Cloudflare must be the Web app URL ending in /exec, nothing else (no quotes, not the token)'],
  ];
  function why(e) {
    const st = e && e.status, body = ((e && e.body) || '').trim();
    if (st === 503) return { error: 'not-configured', detail: 'CAL_URL / CAL_TOKEN missing in Cloudflare (Settings → Variables and Secrets)' };
    if (st === 401) return { error: 'key', detail: 'Sync key refused' };
    if (st === 502) return { error: 'calendar', detail: body || 'Calendar error', hint: (HINTS.find(h => h[0].test(body)) || [])[1] };
    if (st === 404) return { error: 'worker', detail: 'The Worker has no /cal yet', hint: 'Paste the latest worker/widgets-sync.js into Cloudflare and Deploy' };
    if (st) return { error: 'http', detail: 'Worker answered HTTP ' + st + (body ? ': ' + body : '') };
    if (e && e.name === 'AbortError') return { error: 'timeout', detail: 'Google Calendar took more than 15 s', hint: 'Try ↻ again' };
    if (navigator.onLine === false) return { error: 'offline', detail: 'No internet connection' };
    return { error: 'offline', detail: 'Could not reach the Worker',
             hint: 'If other widgets sync, the Worker crashed on /cal: paste the latest worker/widgets-sync.js and Deploy, then see Cloudflare → widgets-sync → Logs' };
  }

  async function load({ fresh = false } = {}) {
    const w = weekWindow();
    try {
      const res = await LifeSync.request(`/cal?start=${w.start}&end=${w.end}${fresh ? '&fresh=1' : ''}`);
      const json = await res.json();
      const events = (json.events || []).filter(valid);
      const out = { start: w.start, end: w.end, at: Number(json.at) || Date.now(), events };
      try { localStorage.setItem(LS, JSON.stringify(out)); } catch (_) {}
      return { ...out, ok: true, cached: false };
    } catch (e) {
      const c = cached();
      return { ...(c || { start: w.start, end: w.end, at: null, events: [] }), ok: false, cached: !!c, ...why(e) };
    }
  }

  window.FireCal = { PAL, load, cached, weekWindow, mondayOf, addDays, dayStart, keyword, label, colors,
                     upcoming, hours, fmtTime, fmtHours, dayLabel };
})();
