/*
 * Life Hub — Google Calendar "Fire" bridge (read-only).
 *
 * Lives in the owner's Google account (script.google.com), NOT in this repo's runtime.
 * This file is the reference copy: TOKEN and CALENDAR_ID below are placeholders on purpose
 * (the repo is public). Fill them in only in the Apps Script editor.
 *
 * Setup (once):
 *  1. script.google.com → New project → paste this file into Code.gs.
 *  2. Project Settings → "Show appsscript.json" → paste gas/appsscript.json.
 *  3. Fill CALENDAR_ID (Calendar → Fire → Settings → "Integrate calendar" → Calendar ID)
 *     and TOKEN (any long random string, ≥ 32 characters).
 *  3b. Select testFire → ▶ Run → authorize; the log must show { v: 1, events: […] }.
 *     If it reports a missing permission, remove the "oauthScopes" line from appsscript.json
 *     (Apps Script then asks for full Calendar access) and run again.
 *  4. Deploy → New deployment → Web app → Execute as: Me · Who has access: Anyone → Deploy,
 *     authorize (Google warns "unverified app": Advanced → Go to …). Copy the …/exec URL.
 *  5. Cloudflare → widgets-sync → Settings → Variables and Secrets: CAL_URL = that URL,
 *     CAL_TOKEN = the same TOKEN (both type Secret).
 * After ANY change to this code: Deploy → Manage deployments → Edit → Version: New version
 * (otherwise the URL keeps serving the old code).
 *
 * Request:  GET …/exec?token=TOKEN&start=<epoch ms>&end=<epoch ms>
 * Answer:   { v: 1, events: [{ id, t: title, s: start ms, e: end ms, d?: description, l?: location }] }
 *           timed events only (all-day events are skipped), recurring events already expanded.
 *           Errors: { error: '…' }.
 */

const TOKEN = 'PASTE_A_LONG_RANDOM_TOKEN_HERE';
const CALENDAR_ID = 'PASTE_THE_FIRE_CALENDAR_ID_HERE';
const MAX_SPAN_MS = 43 * 86400000;

function doGet(e) {
  const p = (e && e.parameter) || {};
  if (TOKEN.indexOf('PASTE_') === 0 || p.token !== TOKEN) return json_({ error: 'unauthorized' });
  const start = Number(p.start), end = Number(p.end);
  if (!(start > 0) || !(end > start) || end - start > MAX_SPAN_MS) return json_({ error: 'bad range' });
  const cal = CalendarApp.getCalendarById(CALENDAR_ID);
  if (!cal) return json_({ error: 'calendar not found' });
  const events = cal.getEvents(new Date(start), new Date(end))
    .filter(function (ev) { return !ev.isAllDayEvent(); })
    .map(function (ev) {
      const s = ev.getStartTime().getTime();
      const out = { id: ev.getId() + '@' + s, t: ev.getTitle(), s: s, e: ev.getEndTime().getTime() };
      const d = ev.getDescription(), l = ev.getLocation();
      if (d) out.d = d;
      if (l) out.l = l;
      return out;
    });
  return json_({ v: 1, events: events });
}

// Run this once from the editor (▶ Run): it asks for authorization and logs this week's events,
// so a wrong CALENDAR_ID or a missing permission shows up before deploying.
function testFire() {
  const now = Date.now();
  const res = doGet({ parameter: { token: TOKEN, start: String(now - 7 * 86400000), end: String(now + 7 * 86400000) } });
  Logger.log(res.getContent());
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
