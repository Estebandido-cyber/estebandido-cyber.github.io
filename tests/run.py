#!/usr/bin/env python3
"""
Life Hub test suite — run before every push:

    python3 tests/run.py            # everything
    python3 tests/run.py xpenses    # only tests whose name contains "xpenses"

Needs: Python Playwright + Chromium, Node 18+, npm (Chart.js is fetched once into tests/.cache).

Rules for these tests:
  • The network is fully mocked. A catch-all route answers every request; the real
    Cloudflare Worker, Google and CDNs are never contacted.
  • Tests use their OWN inputs, never the widgets' defaults, and check RULES
    (e.g. "donut sum = Your expenses") rather than snapshots, so adding/renaming
    rows or changing defaults does not require editing tests. Only a change in
    how money is calculated should.
"""
import functools, glob, http.server, json, os, re, shutil, socketserver, subprocess, sys, tempfile, threading, time, traceback, urllib.parse

os.environ.setdefault('PW_EXPERIMENTAL_SERVICE_WORKER_NETWORK_EVENTS', '1')   # let routes see service-worker fetches
from playwright.sync_api import sync_playwright

ROOT  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, 'tests', '.cache')
PAGES = sorted(os.path.basename(p) for p in glob.glob(os.path.join(ROOT, '*.html')))
WORKER_HOST = 'widgets-sync.estebandido80.workers.dev'
KEY  = 'TEST-KEY'
CORS = {'Access-Control-Allow-Origin': '*'}
JSONH = {**CORS, 'Content-Type': 'application/json'}

# Pages whose save function is not global (script wrapped in an IIFE): trigger via the UI
SAVE_BY_CLICK = {'WEEK_PLANNER.html': '#clearbtn'}
# Read-only access to another widget's cloud data (GET only, never POST)
CROSS_READS = {'kals_track.html': {'workout', 'water'}, 'notes.html': {'docs'}}   # notes.html also owns 'docs' (Docs section), saved only on Docs edits
DRIVE_STATUS_IDS = ['drive-status-bar', 'drive-status', 'statusText']
# Pages still served but without a Hub tile: Week Plan (retired Dec 2026, its week now comes from Google Calendar in Do it!)
NO_TILE = {'weekplanner'}


# ───────────────────────── helpers ─────────────────────────
def read(name): return open(os.path.join(ROOT, name), encoding='utf-8').read()

CACHE_DEPS = ['chart.js@4.4.1', 'leaflet@1.9.4']   # installed together: a separate `npm i --no-save` prunes the other

def cache_deps():
    nm = os.path.join(CACHE, 'node_modules')
    if not all(os.path.exists(os.path.join(nm, p)) for p in ('chart.js/dist/chart.umd.js', 'leaflet/dist/leaflet.js')):
        os.makedirs(CACHE, exist_ok=True)
        subprocess.run(['npm', 'i', '--silent', '--no-save', '--no-audit', '--no-fund', '--prefix', CACHE, *CACHE_DEPS], check=True)
    return nm

def chart_js(): return os.path.join(cache_deps(), 'chart.js', 'dist', 'chart.umd.js')

def leaflet_dir(): return os.path.join(cache_deps(), 'leaflet', 'dist')

def widget_info():
    """Discover cloud key / Drive file / Drive functions from the HTML itself."""
    out = {}
    for f in PAGES:
        s = read(f)
        key = re.search(r"LifeSync\.cloud\('([a-z0-9-]+)'\)", s)
        drv = re.search(r"(?:GD|DRIVE)_FILENAME\s*=\s*'([^']+)'", s)
        sv  = re.search(r"function (\w+)\(\) \{ DRIVE\.save\(\); \}", s)
        ld  = re.search(r"function (\w+)\(\) \{ DRIVE\.load\(\); \}", s)
        out[f] = dict(key=key and key.group(1), drive=drv and drv.group(1), save=sv and sv.group(1), load=ld and ld.group(1))
    return out

def wait_until(pg, fn, timeout=6.0):
    """Poll fn() while letting Playwright process events (time.sleep would freeze the mocked network)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v: return v
        except Exception:
            pass
        pg.wait_for_timeout(100)
    return fn()


class FakeWorker:
    """Mock of worker/widgets-sync.js: /data/<key>, and /hub built from each save's `hub` (KV metadata)."""
    def __init__(self):
        self.store, self.meta, self.log, self.offline, self.max_body, self.ath, self.hist = {}, {}, [], False, None, {}, {}
        self.cal, self.cal_q = None, []    # /cal: list of events, or None = calendar not configured (503)
        self.cal_err = None                # /cal: (status, body) to answer instead, e.g. (502, 'Calendar: unauthorized')
    def save_meta(self, k, body):
        try: obj = json.loads(body or '')
        except Exception: obj = None
        obj = obj if isinstance(obj, dict) else {}
        meta = {'savedAt': obj.get('savedAt') or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        if isinstance(obj.get('hub'), dict): meta['hub'] = obj['hub']
        self.meta[k] = meta
    def handle(self, route):
        rq = route.request
        if self.offline: return route.abort('internetdisconnected')
        path = urllib.parse.urlparse(rq.url).path
        if rq.method == 'OPTIONS': return route.fulfill(status=204, headers={**CORS, 'Access-Control-Allow-Headers': '*'})
        ok = rq.headers.get('x-secret') == KEY
        self.log.append((rq.method, path, 200 if ok else 401))
        if not ok: return route.fulfill(status=401, body='Unauthorized', headers=CORS)
        if path.startswith('/data/'):
            k = path[6:]
            if rq.method == 'POST':
                if self.max_body and len(rq.post_data or '') > self.max_body:
                    return route.fulfill(status=413, body='Too large', headers=CORS)
                self.store[k] = rq.post_data
                self.save_meta(k, rq.post_data)
                return route.fulfill(status=200, body='OK', headers=CORS)
            return route.fulfill(status=200, body=self.store.get(k, '{}'), headers=JSONH)
        if path == '/hub': return route.fulfill(status=200, body=json.dumps(self.meta), headers=JSONH)
        if path in ('/ath', '/history'):                            # LUKAS: { ticker: response } set by the test
            t = urllib.parse.parse_qs(urllib.parse.urlparse(rq.url).query).get('ticker', [''])[0]
            src = self.ath if path == '/ath' else self.hist
            if t in src: return route.fulfill(status=200, body=json.dumps({'ticker': t, **src[t]}), headers=JSONH)
            return route.fulfill(status=502, body='Upstream', headers=CORS)
        if path == '/cal':                                          # Google Calendar "Fire" via the Apps Script bridge
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(rq.url).query).items()}
            self.cal_q.append(q)
            if self.cal_err: return route.fulfill(status=self.cal_err[0], body=self.cal_err[1], headers=CORS)
            if self.cal is None: return route.fulfill(status=503, body='Calendar not configured', headers=CORS)
            st, en = int(q['start']), int(q['end'])
            evs = [e for e in self.cal if e['e'] > st and e['s'] < en]
            return route.fulfill(status=200, body=json.dumps({'v': 1, 'at': int(time.time() * 1000), 'events': evs}), headers=JSONH)
        return route.fulfill(status=200, body='{}', headers=JSONH)   # /price etc.
    def posted(self, k): return json.loads(self.store[k]) if k in self.store else None
    def keys(self, method): return {p[6:] for m, p, _ in self.log if m == method and p.startswith('/data/')}


class FakeDrive:
    def __init__(self): self.files, self.expired, self.writes = {}, False, []
    def handle(self, route):
        rq, u = route.request, route.request.url
        if self.expired: return route.fulfill(status=401, body='{"error":{"code":401}}', headers=JSONH)
        if '/drive/v3/files?q=' in u:
            name = urllib.parse.unquote(u).split('name="')[1].split('"')[0]
            hits = [{'id': i, 'name': f['name']} for i, f in self.files.items() if f['name'] == name]
            return route.fulfill(status=200, body=json.dumps({'files': hits}), headers=JSONH)
        if '/upload/drive/v3/files' in u:
            parts = (rq.post_data_buffer or b'').decode('utf-8', 'ignore').split('\r\n\r\n')
            meta = json.loads(parts[1].split('\r\n--')[0]); content = parts[2].split('\r\n--')[0]
            fid = u.split('/files/')[1].split('?')[0] if '/files/' in u else 'F%d' % len(self.files)
            self.files[fid] = {'name': meta['name'], 'content': content}; self.writes.append(rq.method)
            return route.fulfill(status=200, body=json.dumps({'id': fid}), headers=JSONH)
        if 'alt=media' in u:
            return route.fulfill(status=200, body=self.files[u.split('/files/')[1].split('?')[0]]['content'], headers=JSONH)
        return route.fulfill(status=404, body='{}', headers=JSONH)


def new_context(browser, worker, drive=None, secret=KEY, google_stub=False):
    ctx = browser.new_context()
    chart = chart_js(); leaflet = leaflet_dir()
    net = {'offline': False}
    def handler(route):
        u = route.request.url
        host = urllib.parse.urlparse(u).hostname or ''
        if net['offline'] and not u.startswith('file:'): return route.abort('internetdisconnected')
        if u.startswith('file:') or host in ('127.0.0.1', 'localhost'): return route.continue_()
        if host == WORKER_HOST: return worker.handle(route)          # never the real Worker
        if host in ('cdnjs.cloudflare.com', 'cdn.jsdelivr.net') and 'chart' in u.lower():
            return route.fulfill(path=chart, content_type='application/javascript', headers=CORS)
        if host == 'cdnjs.cloudflare.com' and '/leaflet/' in u:
            css = u.endswith('.css')
            return route.fulfill(path=os.path.join(leaflet, 'leaflet.css' if css else 'leaflet.js'),
                                 content_type='text/css' if css else 'application/javascript', headers=CORS)
        if host == 'www.googleapis.com' and drive: return drive.handle(route)
        if host == 'accounts.google.com': return route.fulfill(status=200, body='', content_type='application/javascript')
        return route.fulfill(status=200, body='{}', headers=JSONH)   # fonts, FX rates, prices, proxies
    ctx.route('**/*', handler)
    init = f"localStorage.setItem('lifehub_sync_secret', {json.dumps(secret)});"
    if google_stub:
        init += "window.google={accounts:{oauth2:{initTokenClient:o=>({requestAccessToken:()=>setTimeout(()=>o.callback({access_token:'TOK'}),5)})}}};"
    ctx.add_init_script(init)
    ctx.go_offline = lambda on: (net.__setitem__('offline', on), ctx.set_offline(on))
    return ctx

def open_page(ctx, url):
    pg = ctx.new_page(); errs = []
    pg.dialog_answer = 'dismiss'                     # tests may switch to 'accept'
    pg.on('pageerror', lambda e: errs.append(str(e)[:160]))
    pg.on('dialog', lambda d: d.accept() if pg.dialog_answer == 'accept' else d.dismiss())
    pg.goto(url if '://' in url else 'file://' + os.path.join(ROOT, url))
    return pg, errs

def drive_status(pg):
    return pg.evaluate("ids => { for (const i of ids) { const e = document.getElementById(i); if (e && e.textContent.trim()) return e.textContent.trim(); } return ''; }", DRIVE_STATUS_IDS)


class Server:
    """Serves a temporary COPY of the repo (tests may modify files) on 127.0.0.1."""
    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix='lifehub-')
        shutil.copytree(ROOT, self.dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns('.git', '.cache', 'node_modules'))
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a): pass
        h = functools.partial(Quiet, directory=self.dir)
        self.httpd = socketserver.ThreadingTCPServer(('127.0.0.1', 0), h)
        self.base = 'http://127.0.0.1:%d/' % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self
    def write(self, name, text): open(os.path.join(self.dir, name), 'w').write(text)
    def __exit__(self, *a):
        self.httpd.shutdown(); shutil.rmtree(self.dir, ignore_errors=True)


# ───────────────────────── tests ─────────────────────────
TESTS = []
def test(fn): TESTS.append(fn); return fn

@test
def static_checks(b):
    for f in PAGES:
        s = read(f)
        assert s.count('<head>\n<script src="lib/pwa.js"></script>') == 1, f'{f}: lib/pwa.js must be the first thing in <head>'
        if 'LifeSync.' in s:
            assert 'lib/sync-auth.js' in s and 'lib/sync.js' in s, f'{f}: uses LifeSync without lib/sync-auth.js + lib/sync.js'
        if 'LifeDrive.' in s:
            assert 'lib/drive.js' in s, f'{f}: uses LifeDrive without lib/drive.js'
    for p in PAGES + glob.glob(os.path.join(ROOT, 'lib', '*.js')) + ['sw.js', 'worker/widgets-sync.js']:
        s = open(os.path.join(ROOT, p), encoding='utf-8').read()
        assert 'widget-sync-secret-2024' not in s, f'{p}: old sync secret present'
        assert not re.search(r"""['"]X-Secret['"]\s*:\s*['"][^'"]+['"]""", s), f'{p}: hard-coded X-Secret value'
    sw = read('sw.js')
    assert 'networkFirst(req)' in sw, 'sw.js: same-origin files must stay network-first'

@test
def pages_load_without_errors(b):
    bad = {}
    for f in PAGES:
        ctx = new_context(b, FakeWorker())
        pg, errs = open_page(ctx, f); pg.wait_for_timeout(700)
        if errs: bad[f] = errs
        ctx.close()
    assert not bad, bad

@test
def cloud_sync_load_and_save(b):
    for f, w in widget_info().items():
        if not w['key']: continue
        worker = FakeWorker(); ctx = new_context(b, worker)
        pg, errs = open_page(ctx, f)
        assert wait_until(pg, lambda: w['key'] in worker.keys('GET')), f'{f}: no GET /data/{w["key"]} on load'
        if f in SAVE_BY_CLICK: pg.click(SAVE_BY_CLICK[f])
        else: pg.evaluate('cloudSave()')
        assert wait_until(pg, lambda: w['key'] in worker.keys('POST'), 6), f'{f}: no POST /data/{w["key"]} after save'
        other = ((worker.keys('GET') - CROSS_READS.get(f, set())) | worker.keys('POST')) - {w['key']}
        assert not other, f'{f}: touched other cloud keys {other}'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def hub_reads_every_widget_key(b):
    expected = {w['key'] for w in widget_info().values() if w['key']} - NO_TILE
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: expected <= worker.keys('GET')), f'Hub did not read: {expected - worker.keys("GET")}'
    assert not errs, errs
    ctx.close()

@test
def wrong_key_fails_safely_and_keeps_edits(b):
    for f, w in widget_info().items():
        if not w['key']: continue
        worker = FakeWorker(); ctx = new_context(b, worker, secret='WRONG')
        ctx.add_init_script(f"localStorage.setItem('lifesync_synced_{w['key']}', 'synced-before')")   # device synced earlier
        pg, errs = open_page(ctx, f); pg.wait_for_timeout(400)
        if f in SAVE_BY_CLICK: pg.click(SAVE_BY_CLICK[f])
        else: pg.evaluate('cloudSave()')
        assert wait_until(pg, lambda: pg.evaluate(f"localStorage.getItem('lifesync_pending_{w['key']}') !== null"), 6), \
            f'{f}: rejected save was not kept as pending'
        assert worker.store == {}, f'{f}: something was stored with a wrong key'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def no_write_when_opening_without_edits(b):
    for f, w in widget_info().items():
        if not w['key']: continue
        worker = FakeWorker(); ctx = new_context(b, worker)              # 1st session: get a realistic payload
        pg, _ = open_page(ctx, f); pg.wait_for_timeout(400)
        if f in SAVE_BY_CLICK: pg.click(SAVE_BY_CLICK[f])
        else: pg.evaluate('cloudSave()')
        assert wait_until(pg, lambda: w['key'] in worker.store, 6), f'{f}: could not seed cloud data'
        seed = worker.store[w['key']]; ctx.close()
        worker = FakeWorker(); worker.store[w['key']] = seed              # another device opens it, touches nothing
        ctx = new_context(b, worker)
        pg, errs = open_page(ctx, f); pg.wait_for_timeout(6000)
        writes = [p for m, p, _ in worker.log if m == 'POST']
        assert not writes, f'{f}: wrote {len(writes)}× just by opening'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def stale_device_cannot_overwrite_newer_cloud(b):
    # Over http: under file:// Chromium sometimes hides a write made just before a reload (the pending copy)
    with Server() as srv:
        worker = FakeWorker(); ctx = new_context(b, worker)
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); pg.wait_for_timeout(400)
        pg.evaluate("S.pea = 50; draw(); cloudSave()")                       # this device syncs PEA 50
        assert wait_until(pg, lambda: 'fire-sim' in worker.store)
        newer = json.loads(worker.store['fire-sim']); newer['S']['pea'] = 200; newer['scenarios'][newer['activeScenario']]['snap']['S']['pea'] = 200
        worker.store['fire-sim'] = json.dumps(newer)                           # another device saves PEA 200
        worker.offline = True; pg.reload(); pg.wait_for_timeout(4500)          # open offline, no edits
        assert pg.evaluate("localStorage.getItem('lifesync_pending_fire-sim')") is None, 'opening offline queued an old copy'
        worker.offline = False; pg.reload(); pg.wait_for_timeout(4500)
        assert json.loads(worker.store['fire-sim'])['S']['pea'] == 200, 'older device overwrote newer cloud data'
        assert pg.evaluate('S.pea') == 200, 'device did not pick up the newer cloud data'
        worker.offline = True; pg.evaluate("S.pea = 77; draw(); cloudSave()"); pg.wait_for_timeout(500)   # real offline edit
        worker.offline = False; pg.reload(); pg.wait_for_timeout(4500)
        assert json.loads(worker.store['fire-sim'])['S']['pea'] == 77, 'a real offline edit was lost'
        assert not errs, errs
        ctx.close()

@test
def drive_backup_save_overwrite_load(b):
    for f, w in widget_info().items():
        if not w['drive']: continue
        drive = FakeDrive(); ctx = new_context(b, FakeWorker(), drive=drive, google_stub=True)
        pg, errs = open_page(ctx, f); pg.wait_for_timeout(400)
        def do(kind):
            fn = w[kind]
            if fn and pg.evaluate(f'typeof {fn} === "function"'): pg.evaluate(f'{fn}()')
            else: pg.click('#drivesavebtn' if kind == 'save' else '#driveloadbtn')
        def status_has(txt): return wait_until(pg, lambda: txt in drive_status(pg), 4)
        do('load'); assert status_has('No file'), f'{f}: load without file → {drive_status(pg)!r}'
        do('save'); assert status_has('Saved'), f'{f}: first save → {drive_status(pg)!r}'
        pg.wait_for_timeout(150); do('save'); pg.wait_for_timeout(300)
        do('load'); assert status_has('Loaded'), f'{f}: load → {drive_status(pg)!r}'
        drive.expired = True; do('save'); assert status_has('Session expired'), f'{f}: expiry → {drive_status(pg)!r}'
        assert drive.writes == ['POST', 'PATCH'], f'{f}: writes {drive.writes} (expected create then overwrite)'
        assert [x['name'] for x in drive.files.values()] == [w['drive']], f'{f}: wrong Drive filename'
        assert all(isinstance(json.loads(x['content']), dict) for x in drive.files.values()), f'{f}: Drive file is not JSON'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def sync_offline_edits_are_never_lost(b):
    with Server() as srv:
        worker = FakeWorker(); worker.store['fire-sim'] = '{"v":"CLOUD-OLD"}'
        ctx = new_context(b, worker)
        pg, errs = open_page(ctx, srv.base + 'README.md')
        pg.add_script_tag(url='/lib/sync-auth.js'); pg.add_script_tag(url='/lib/sync.js')
        C = "LifeSync.cloud('fire-sim')"
        pend = lambda: pg.evaluate("localStorage.getItem('lifesync_pending_fire-sim')")
        posts = lambda: sum(1 for m, _, _ in worker.log if m == 'POST')
        assert pg.evaluate(f"{C}.get().then(d=>d.v)") == 'CLOUD-OLD'          # this device has synced once
        worker.offline = True
        assert pg.evaluate(f"{C}.put({{v:'OFFLINE'}}).then(()=>'ok',()=>'threw')") == 'threw'
        assert pend() == '{"v":"OFFLINE"}', 'failed upload not kept'
        assert pg.evaluate(f"{C}.get().then(()=>'ok',()=>'threw')") == 'threw', 'get while offline must not return cloud data'
        worker.offline = False
        assert pg.evaluate(f"{C}.get().then(d=>d.v)") == 'OFFLINE', 'get after reconnect must return the local edit'
        assert worker.store['fire-sim'] == '{"v":"OFFLINE"}' and pend() is None, 'pending edit not pushed'
        worker.offline = True; pg.evaluate(f"{C}.put({{v:'A'}}).catch(()=>0)"); worker.offline = False
        pg.evaluate(f"Promise.all([LifeSync.flushPending(), {C}.put({{v:'B'}})])")
        assert worker.store['fire-sim'] == '{"v":"B"}' and pend() is None, f'out-of-order upload: {worker.store}'
        n = posts()
        pg.evaluate(f"{C}.put({{v:'B'}})")
        pg.evaluate(f"{C}.put({{v:'B', savedAt: new Date().toISOString()}})")
        assert posts() == n, 'unchanged content (only a timestamp differs) must not be uploaded'
        pg.evaluate(f"{C}.put({{v:'C'}})")
        assert posts() == n + 1 and worker.store['fire-sim'] == '{"v":"C"}', 'a real change must be uploaded'
        assert not errs, errs
        ctx.close()

@test
def sync_size_warning(b):
    with Server() as srv:
        worker = FakeWorker(); worker.max_body = 1000
        worker.store['big-read'] = json.dumps({'x': 'y' * 900})
        ctx = new_context(b, worker)
        pg, errs = open_page(ctx, srv.base + 'README.md')
        pg.add_script_tag(url='/lib/sync-auth.js'); pg.add_script_tag(url='/lib/sync.js')
        pg.evaluate("LifeSync.LIMIT = 1000")
        banner = lambda: pg.evaluate("[...document.querySelectorAll('.lifesync-size-warning')].map(e => e.textContent)")
        pg.evaluate("LifeSync.cloud('small').put({x: 'y'.repeat(500)})")
        assert banner() == [], f'warned below 70%: {banner()}'
        pg.evaluate("LifeSync.cloud('growing').put({x: 'y'.repeat(780)})")
        assert len(banner()) == 1 and 'Still syncing' in banner()[0] and 'growing' in banner()[0], f'no early warning: {banner()}'
        assert 'growing' in worker.store, 'a save between 70% and 100% must still go through'
        pg.evaluate("LifeSync.cloud('too-big').get().then(() => LifeSync.cloud('too-big').put({x: 'y'.repeat(1200)})).catch(() => 0)")
        assert any('NOT syncing' in t and 'too-big' in t for t in banner()), f'no warning when refused: {banner()}'
        pg.evaluate("LifeSync.tryGet('big-read')")
        assert any('big-read' in t for t in banner()), 'large data on load (e.g. Hub) must warn too'
        assert not errs, errs
        ctx.close()

@test
def offline_mode_service_worker(b):
    with Server() as srv:
        srv.write('zz_page.html', '<title>v1</title><script src="lib/pwa.js"></script>')
        ctx = new_context(b, FakeWorker())
        pg, errs = open_page(ctx, srv.base + 'index.html')
        pg.evaluate('navigator.serviceWorker.ready.then(() => 1)'); pg.reload()
        assert wait_until(pg, lambda: pg.evaluate('!!navigator.serviceWorker.controller')), 'service worker not controlling the page'
        for f in ('FIRE_SIM.html', 'XPENSES_CALCULATOR.html', 'zz_page.html'): pg.goto(srv.base + f); pg.wait_for_timeout(600)
        ctx.go_offline(True)
        pg.goto(srv.base + 'FIRE_SIM.html'); pg.wait_for_timeout(800)
        assert pg.evaluate("typeof Chart === 'function' && typeof draw === 'function' && !!document.querySelector('canvas')"), 'FIRE Sim not usable offline'
        pg.goto(srv.base + 'zz_never_opened.html')
        assert 'Offline' in (pg.evaluate("document.querySelector('h1')?.textContent") or ''), 'missing offline fallback page'
        ctx.go_offline(False)
        srv.write('zz_page.html', '<title>v2</title><script src="lib/pwa.js"></script>')
        pg.goto(srv.base + 'zz_page.html')
        assert pg.title() == 'v2', 'a new deploy is hidden behind the cache'
        pg.dialog_answer = 'accept'
        pg.goto(srv.base + 'index.html?nosw'); pg.wait_for_timeout(1200)
        assert pg.evaluate('navigator.serviceWorker.getRegistrations().then(r => r.length)') == 0, '?nosw did not unregister'
        assert pg.evaluate('caches.keys().then(k => k.length)') == 0, '?nosw did not clear caches'
        pg.goto(srv.base + 'FIRE_SIM.html'); pg.wait_for_timeout(800)
        assert pg.evaluate('navigator.serviceWorker.getRegistrations().then(r => r.length)') == 0, 'offline mode came back after ?nosw'
        pg.goto(srv.base + 'index.html?sw'); pg.wait_for_timeout(1200)
        assert wait_until(pg, lambda: pg.evaluate('navigator.serviceWorker.getRegistrations().then(r => r.length)') == 1), '?sw did not re-enable'
        assert not [e for e in errs if 'zz_' not in e], errs
        ctx.close()

@test
def xpenses_calculator_rules(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'XPENSES_CALCULATOR.html'); pg.wait_for_timeout(500)
    ev = pg.evaluate
    approx = lambda a, e, what: abs(a - e) < 1e-6 or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
    for tab in ('now', 'fire'):
        ev("tab => switchTab(tab)", tab)
        # Own inputs: every line and sub-line gets a distinct value (lines are discovered from the layout)
        ev("""tab => { const s = states[tab]; let i = 0;
            SECTIONS.forEach(sec => layout[sec].forEach(l => { s[l.id] = 100 + 10 * i++; (l.subs || []).forEach(x => { s[x.id] = 7 + 3 * i++; }); }));
            Object.assign(s, { sharedAcc: 1000, salary: 2000, tickets: 200, mel: 41 });
            layout.shared.concat(layout.personal).forEach(l => { if (l.subs) openLines.add(l.id); });
            render(tab); }""", tab)
        r = ev("""tab => {
            const s = states[tab], d = derived(s), g = id => document.getElementById(tab + '-' + id).textContent;
            const val = l => (l.subs && l.subs.length ? l.subs.reduce((t, x) => t + s[x.id], 0) : s[l.id]) / (l.yearly ? 12 : 1);
            return { s, d, shared: layout.shared.map(val), personal: layout.personal.map(val),
              halves: layout.shared.map(l => [g('amt-' + l.id), fmtSmart(val(l) / 2)]),
              sums: layout.shared.concat(layout.personal).filter(l => l.subs && l.subs.length).map(l => ({ id: l.id,
                shown: g('sv-' + l.id), want: fmt(l.subs.reduce((t, x) => t + s[x.id], 0)), buttons: document.querySelectorAll('#' + tab + '-spin-' + l.id + ' button').length })),
              donut: charts[tab].data.datasets[0].data.reduce((a, b) => a + b, 0),
              show: { gross: g('m-gross'), left: g('m-leftover'), pool: g('sa-total'), half: g('half-shared'), pers: g('total-personal') },
              fmt: { gross: fmt(d.gross), left: fmt(d.leftover), pool: fmt(d.sharedPool), half: fmtSmart(d.sharedTotal / 2), pers: fmt(d.personalMonthly) } }; }""", tab)
        d, s = r['d'], r['s']
        approx(d['sharedTotal'], sum(r['shared']), f'[{tab}] shared total = lines (sub-line sums, yearly / 12)')
        approx(d['gross'], sum(r['shared']) / 2 + sum(r['personal']), f'[{tab}] Your expenses = half of shared + personal')
        approx(d['income'], s['salary'] + s['tickets'] + s['mel'], f'[{tab}] income counts the partner (Mel) once')
        approx(d['leftover'], d['income'] - d['gross'], f'[{tab}] left = income − expenses')
        approx(d['sharedPool'], 2 * s['sharedAcc'], f'[{tab}] Revolut pot = 2 × each contribution')
        approx(r['donut'], d['gross'], f'[{tab}] donut adds up to Your expenses')
        assert r['show'] == r['fmt'], f'[{tab}] displayed totals {r["show"]} ≠ {r["fmt"]}'
        assert all(a == b for a, b in r['halves']), f'[{tab}] "Your half" column wrong: {r["halves"]}'
        assert r['sums'] and all(x['shown'] == x['want'] and x['buttons'] == 0 for x in r['sums']), f'[{tab}] sub-line sums wrong: {r["sums"]}'
        # Steppers: a shared line or sub-line costs you half its step, a personal one its full step
        for sec, factor in (('shared', 0.5), ('personal', 1)):
            for pick in ("l => !l.subs && !l.yearly", "l => l.subs && l.subs.length"):
                target = ev(f"sec => {{ const l = layout[sec].find({pick}); return l ? (l.subs ? l.subs[0].id : l.id) : null; }}", sec)
                if not target: continue
                v0 = ev("([tab, id]) => states[tab][id]", [tab, target]); lb = ev("tab => derived(states[tab]).leftover", tab)
                pg.locator(f"#{tab}-spin-{target} button").last.click()
                stp = ev("([tab, id]) => states[tab][id]", [tab, target]) - v0
                assert stp == ev("v => stepFor(v, 1)", v0) and stp > 0, (sec, target, stp)
                approx(lb - ev("tab => derived(states[tab]).leftover", tab), stp * factor, f'[{tab}] {sec} {target} stepper effect')
        # Mel must not change expenses
        before = ev("tab => derived(states[tab]).gross", tab)
        ev("tab => { states[tab].mel += 100; render(tab); }", tab)
        approx(ev("tab => derived(states[tab]).gross", tab), before, f'[{tab}] partner contribution must not change expenses')
        # Weekly hint = monthly × 12 / 52 on weekly lines (and their open sub-lines); none on the others
        wk = ev("""tab => { const s = states[tab], out = [];
            layout.shared.concat(layout.personal).forEach(l => {
              const raw = l.subs && l.subs.length ? l.subs.reduce((t, x) => t + s[x.id], 0) : s[l.id];
              if (!l.yearly) out.push([document.getElementById(tab + '-note-' + l.id).textContent, l.weekly ? fmtWeek(raw) : '']);
              (l.subs || []).forEach(x => out.push([document.getElementById(tab + '-note-' + x.id).textContent, l.weekly && !l.yearly ? fmtWeek(s[x.id]) : '']));
            }); return out; }""", tab)
        assert all(a == b for a, b in wk), f'[{tab}] weekly hints wrong: {[x for x in wk if x[0] != x[1]][:3]}'
        approx(ev("() => weekly(260)"), 60, 'weekly = monthly × 12 / 52')
        # Both boxes collapse and expand
        for box in ('shared', 'personal'):
            first_row = f"#{tab}-box-{box} .erow:not(.erow-head):not(.erow-total) >> nth=0"
            assert pg.locator(first_row).is_visible()
            pg.locator(f"#{tab}-box-{box} .box-title").click(position={'x': 5, 'y': 5})
            assert not pg.locator(first_row).is_visible(), f'[{tab}] {box} box did not collapse'
            pg.locator(f"#{tab}-box-{box} .box-title").click(position={'x': 5, 'y': 5})
            assert pg.locator(first_row).is_visible(), f'[{tab}] {box} box did not expand'
    assert not errs, errs
    ctx.close()

@test
def xpenses_edit_lines(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSES_CALCULATOR.html'); wait_until(pg, lambda: 'xpenses-calculator' in worker.keys('GET')); pg.wait_for_timeout(300)
    ev = pg.evaluate
    P = '#pane-now '
    gross = lambda: ev("() => [derived(states.now).gross, derived(states.fire).gross]")
    pg.click(P + '#now-personal-edit')
    first = ev("() => layout.personal[0]")
    # Rename (applies to both tabs), without moving any number
    g0 = gross()
    pg.fill(P + f'input[data-act="rename"][data-id="{first["id"]}"]', 'Assurance habitation'); pg.press(P + f'input[data-act="rename"][data-id="{first["id"]}"]', 'Tab')
    assert ev("() => layout.personal[0].label") == 'Assurance habitation' and gross() == g0
    # Reorder
    pg.click(P + f'button[data-act="down"][data-id="{first["id"]}"]')
    assert ev("() => layout.personal[1].id") == first['id']
    # A first sub-line keeps the line's amount (totals unchanged); a second starts at 0
    plain = ev("() => layout.personal.find(l => !l.subs && !l.yearly && states.now[l.id] > 0).id")
    pg.click(P + f'button[data-act="addsub"][data-id="{plain}"]')
    assert gross() == g0 and len(ev(f"() => layout.personal.find(l => l.id === '{plain}').subs")) == 1
    pg.click(P + f'.ed-addsub[data-id="{plain}"]')
    subs = ev(f"() => layout.personal.find(l => l.id === '{plain}').subs")
    assert len(subs) == 2 and gross() == g0 and ev(f"() => [states.now['{subs[1]['id']}'], states.fire['{subs[1]['id']}']]") == [0, 0]
    # Options: yearly divides by 12
    pg.click(P + f'button[data-act="opts"][data-id="{plain}"]')
    pg.check(P + f'input[data-act="yearly"][data-id="{plain}"]')
    assert ev(f"() => layout.personal.find(l => l.id === '{plain}').yearly") is True and gross()[0] < g0[0]
    pg.uncheck(P + f'input[data-act="yearly"][data-id="{plain}"]'); assert gross() == g0
    # Delete a line, then Undo
    n = ev("() => layout.personal.length"); victim = ev("() => layout.personal[2].id")
    pg.click(P + f'button[data-act="del"][data-id="{victim}"]')
    assert ev("() => layout.personal.length") == n - 1 and gross() != g0
    pg.click('#undo-btn')
    assert ev("() => layout.personal.length") == n and ev("() => layout.personal[2].id") == victim and gross() == g0
    # Add a line: present in both tabs at 0
    pg.click(P + '.ed-addline[data-sec="personal"]')
    nid = ev("() => layout.personal[layout.personal.length - 1].id")
    assert ev(f"() => [states.now['{nid}'], states.fire['{nid}']]") == [0, 0] and gross() == g0
    pg.click(P + '#now-personal-edit')   # Done
    assert pg.is_visible(f'#now-spin-{nid}') and ev("() => switchTab('fire')") is None and pg.is_visible(f'#fire-spin-{nid}')
    # On/off switch: an optional line switched off counts nowhere, only in that tab
    ev("() => { switchTab('now'); const l = layout.shared[0]; l.optional = true; render('now'); render('fire'); }")
    sid = ev("() => layout.shared[0].id")
    g1 = gross(); m = ev("() => lineAmount(states.now, layout.shared[0]) / (layout.shared[0].yearly ? 12 : 1)")
    pg.uncheck(f'#pane-now input[data-act="onoff"][data-id="{sid}"]')
    g2 = gross()
    assert abs((g1[0] - g2[0]) - m / 2) < 1e-6 and g2[1] == g1[1], (g1, g2, m)
    assert abs(ev("() => charts.now.data.datasets[0].data.reduce((a, b) => a + b, 0)") - g2[0]) < 1e-6, 'donut must follow the switch'
    pg.check(f'#pane-now input[data-act="onoff"][data-id="{sid}"]'); assert gross() == g1
    # The layout travels with the data (cloud)
    ev("cloudPush()"); assert wait_until(pg, lambda: (worker.posted('xpenses-calculator') or {}).get('layout', {}).get('personal', [{}])[1].get('label') == 'Assurance habitation', 6)
    # Labels are text, never HTML
    ev("() => { layout.shared[0].label = '<b>x</b>'; render('now'); }")
    assert not pg.query_selector('#now-box-shared .ename b')
    assert not errs, errs
    ctx.close()

@test
def xpenses_old_save_migrates(b):
    # A save from before editable lines (Breakdown in "your part", linked lines already synced)
    old_now = {'salary': 2000, 'tickets': 0, 'mel': 0, 'sharedAcc': 500, 'rent': 1000, 'sharedBar': 2 * (10 + 20 + 30),
               'trkBar': 10, 'trkBarBouffe': 20, 'trkApero': 30, 'lunch': 15, 'trkSaumon': 5, 'trkLegumes': 10, 'trkMercadoExtras': 99}
    payload = json.dumps({'now': old_now, 'fire': dict(old_now)})
    ctx = new_context(b, FakeWorker()); ctx.add_init_script("localStorage.setItem('xpenses_calculator_v1', %s)" % json.dumps(payload))
    pg, errs = open_page(ctx, 'XPENSES_CALCULATOR.html'); pg.wait_for_timeout(500)
    r = pg.evaluate("""() => ({ bar: states.now.trkBar, apero: states.now.trkApero, saumon: states.now.trkSaumon, rent: states.now.rent,
                             barLine: lineAmount(states.now, layout.shared.find(l => l.id === 'sharedBar')),
                             lunch: lineAmount(states.now, layout.personal.find(l => l.id === 'lunch')) })""")
    assert (r['bar'], r['apero'], r['saumon'], r['rent']) == (20, 60, 5, 1000), r
    assert r['barLine'] == old_now['sharedBar'] and r['lunch'] == old_now['lunch'], f'totals changed by the migration: {r}'
    assert pg.evaluate("() => layout.shared.find(l => l.id === 'sharedExtras').optional") is True
    assert not errs, errs
    ctx.close()

@test
def kals_balance_rules(b):
    worker = FakeWorker()
    worker.store['kalstrack'] = json.dumps({'settings': {'budget': 2000}, 'days': {'kals_day_2026-01-05': {'meals': [{'kcal': 1}]}}})   # old KALS format
    ctx = new_context(b, worker)
    ctx.add_init_script("localStorage.setItem('kals_day_2026-01-05', '{}'); localStorage.setItem('kals_settings', '{}');")
    pg, errs = open_page(ctx, 'kals_track.html'); wait_until(pg, lambda: 'kalstrack' in worker.keys('GET')); pg.wait_for_timeout(500)
    ev = pg.evaluate
    # Old day-by-day data is ignored (fresh start), its local keys removed, and nothing is written just by opening
    assert ev("Object.keys(state.weeks).length") == 0, 'old KALS cloud data must not be loaded'
    assert ev("Object.keys(localStorage).filter(k => k.startsWith('kals_') && !k.startsWith('kals_balance')).length") == 0, 'old kals_ keys not removed'
    assert not [1 for m, p, _ in worker.log if m == 'POST'], 'opening must not overwrite the cloud'
    near = lambda a, e, what: abs(a - e) < 1e-6 or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
    # Saved 5 % / 7 % strengths (old defaults) become 4,5 % / 6,5 % once; a later choice is kept
    m = ev("() => [normalize({ v: 2, settings: { abvB: 5, abvF: 7 }, weeks: {} }).settings, normalize({ v: 2, settings: { abvB: 5, abvF: 7, abvV: 2 }, weeks: {} }).settings]")
    assert (m[0]['abvB'], m[0]['abvF'], m[1]['abvB'], m[1]['abvF']) == (4.5, 6.5, 5, 7), m
    # Beer: verres standard = ml × %alc × 0.789 / 10 g
    std = ev("beerStats({bd: 2, fp: 2, bb: 1}, {abvB: 4, abvF: 8}).std")
    near(std, (2 * 250 * 0.04 + 2 * 500 * 0.08 + 330 * 0.04) * 0.789 / 10, 'standard drinks')
    # Wine / champagne / cocktail add to the alcohol (verres std) but not to the beer count or litres
    o = ev("() => { const a = beerStats({bd: 1}, {abvB: 5, abvF: 7}), b = beerStats({bd: 1, wn: 2, ch: 1, ck: 1}, {abvB: 5, abvF: 7}); return { a, b, extra: OTHER_DRINKS }; }")
    want = sum(n * d['ml'] * d['abv'] / 100 * 0.789 / 10 for n, d in zip((2, 1, 1), o['extra']))
    near(o['b']['std'] - o['a']['std'], want, 'other drinks in verres std')
    assert (o['b']['count'], o['b']['litres'], o['b']['others']) == (o['a']['count'], o['a']['litres'], 4), o
    # Maintenance = mean kcal − weight slope (kg/day) × 7700; needs 2 weeks with kcal
    st = {'v': 2, 'settings': {'defLo': 100, 'defHi': 400, 'protKg': 2},
          'weeks': {'2026-03-02': {'w': {'2026-03-02': 80.0, '2026-03-05': 79.7}, 'kcal': 2400, 'prot': 150},
                    '2026-03-09': {'w': {'2026-03-09': 79.3, '2026-03-12': 79.0}, 'kcal': 2600, 'prot': 100}}}
    c = ev("s => { const c = compute(s, []); return c.weeks.map(w => ({maint: w.maint, lo: w.zoneLo, hi: w.zoneHi, status: w.status, pt: w.protTarget, trend: w.trend})); }", st)
    assert c[0]['maint'] is None, 'one week of kcal is not enough for maintenance'
    near(c[1]['maint'], 2500 + 0.1 * 7700, 'maintenance'); near(c[1]['lo'], c[1]['maint'] - 400, 'zone bottom'); near(c[1]['hi'], c[1]['maint'] - 100, 'zone top')
    assert c[1]['status'] == 'below', c[1]
    near(c[1]['pt'], 2 * c[1]['trend'], 'protein target = g/kg × trend weight')
    # Verdict: falling waist → on track; rising waist → warning; < 4 check-ins → waiting
    def verdict(waists):
        ws = {}
        for i, wa in enumerate(waists):
            mon = ev("i => addDays('2026-03-02', 7 * i)", i)
            ws[mon] = {'w': {mon: 80.0}, 'waist': wa}
        return ev("s => compute(s, []).verdict.code", {'v': 2, 'settings': {}, 'weeks': ws})
    assert verdict([90, 89.7, 89.4, 89.1]) == 'good'
    assert verdict([90, 90.3, 90.6, 90.9]) == 'warn'
    assert verdict([90, 89.5, 89]) == 'wait'
    # Check-in form: European input parsed, saved for the chosen week, pushed to the cloud
    pg.click('#btn-open-checkin'); mon = ev('ciMon')
    pg.fill('#ci-days input >> nth=0', '74,4'); pg.fill('#ci-days input >> nth=3', '74.0')
    pg.fill('#ci-kcal', '2.350'); pg.fill('#ci-prot', '128'); pg.fill('#ci-steps', '8.900'); pg.fill('#ci-rhr', '57'); pg.fill('#ci-sleep', '6h52')
    pg.click('#ci-beer button[data-k="fp"][data-s="1"]'); pg.click('#ci-beer button[data-k="fp"][data-s="1"]'); pg.click('#ci-beer button[data-k="bd"][data-s="1"]')
    pg.fill('#ci-waist', '86,5'); pg.click('#waist-minus')
    pg.click('#btn-save')
    e = ev("m => state.weeks[m]", mon)
    assert e['w'] == {mon: 74.4, ev("m => addDays(m, 3)", mon): 74} and e['kcal'] == 2350 and e['steps'] == 8900 and e['sleep'] == 412, e
    assert e['beer'] == {'fp': 2, 'bd': 1} and e['waist'] == 86, e
    assert wait_until(pg, lambda: (worker.posted('kalstrack') or {}).get('weeks', {}).get(mon), 6), 'check-in not synced'
    # Edit the last check-in: it reopens with its saved values, and a correction replaces it
    assert pg.is_visible('#btn-edit-last')
    pg.click('#btn-edit-last')
    assert ev('ciMon') == mon and pg.input_value('#ci-kcal') == '2.350' and pg.input_value('#ci-sleep') == '6h52', 'saved week not reloaded'
    pg.click('#ci-beer button[data-k="bb"][data-s="1"]'); pg.click('#ci-beer button[data-k="wn"][data-s="1"]'); pg.click('#btn-save')
    e2 = ev("m => state.weeks[m]", mon)
    assert e2['beer'] == {'fp': 2, 'bd': 1, 'bb': 1, 'wn': 1} and e2['kcal'] == 2350 and e2['w'] == e['w'], e2
    assert not errs, errs
    ctx.close()

@test
def workout_rings_rules(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'workout_dashboard.html'); pg.wait_for_timeout(500)
    parse = lambda lines: pg.evaluate("t => parseWorkoutText(t, '2026-10-20', 'Home')", "\n".join(lines))
    lines = ["* 12 PU RG", "* 10 PU Wide RG", "* 10 DOM RG", "* 8 DOM Austr RG", "* 6 BIC RG", "* 8 DIP RG",
             "* 5 DOM RG x3", "* 30s HOLD RG", "* 1m HOLD RG x2", "* 1m30s HOLD RG", "* 20 DOM", "* 15 PU"]
    r = parse(lines); s = r['session']
    plain = parse([l.replace(' RG', '') for l in lines if 'HOLD' not in l])['session']
    for k in ('pu', 'dom', 'dip', 'dwp', 'dad', 'dbc'):
        assert s[k] == plain[k], f'RG must not change {k}: {s[k]} vs {plain[k]}'
    got = (s.get('rpu'), s.get('rdom'), s.get('rdip'), s.get('rhold'))
    assert got == (22, 39, 8, 240), f'rings tallies wrong: {got}'
    assert r['unrecognized'] == [], f"RG lines flagged as unrecognized: {r['unrecognized']}"
    assert not any(k in plain for k in ('rpu', 'rdom', 'rdip', 'rhold')), 'sessions without rings must not store rings fields'
    pg.evaluate("s => { sessions = [s, {...s, d: '2026-10-21'}]; rebuildMonthly(); }", s)
    m = pg.evaluate("monthly[monthly.length - 1]")
    got = (m['rg_pu'], m['rg_dom'], m['rg_dip'], m['rg_hold'])
    assert got == (44, 78, 16, 480), f'monthly rings totals wrong: {got}'
    assert not errs, errs
    ctx.close()

@test
def workout_new_exercises(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'workout_dashboard.html'); pg.wait_for_timeout(500)
    parse = lambda lines: pg.evaluate("t => parseWorkoutText(t, '2026-12-16', 'Home')", "\n".join(lines))
    # a real session (calendar notes, 16 Dec 2026): totals line says 178 PU, 110 Dom, 50 Calf Raise, 40 Glute Bridge, 30s Hang
    day = ["5h21 (7h03 Very good sl no pipi, Burger - wedges, ZERO pola)", "* 15m Warm up", "* 16 Knee Panth PU BLOCS",
           "* 18 Row Red", "* 12 Bulg Sq each", "* X2", "* 18 PU BLOCS x2", "* 25 Calf Raise x2", "* 15 Panth PU x2",
           "* 20 Glute Bridge x2", "* 5 Sq + Crawl Down + 6 SpiderM PU + Crawl Up x5", "* 10 Neutr Dom x5",
           "* 5 Sq + Crawl Down + 6 SpiderM PU + Crawl Up x5", "* 15 Bic x4", "* 12 Dip x5", "* 20 PU BLOCS",
           "* 30s Hang", "* 2m Stretch", "FITBIT: Av HR: 91, Max HR: 125, 634 kal"]
    r = parse(day); x = r['session']
    got = (x['pu'], x['dom'], x['sq'], x.get('dsm'), x.get('gb'), x.get('calf'), x.get('hang'))
    assert got == (178, 110, 74, 60, 40, 50, 30), f'16 Dec parse wrong ("each" counted once): {got}'
    assert r['unrecognized'] == [], r['unrecognized']
    hang = lambda line: (lambda q: (q.get('hang'), q.get('rhold')))(parse(["* " + line])['session'])
    cases = {"20s Hang/Hold x2": (40, None), "30s Hang (aka hold)": (30, None), "1m30s HOLD RG": (90, 90),
             "30 Hang": (30, None), "30 HOLD RG": (30, 30), "30s Dip Hold RG": (None, 30), "10 Hang Knee Up": (None, None),
             "10 Scalp Pull, hang, stretch": (None, None), "30s Sq Hold Down": (None, None), "1m Sit hold": (None, None)}
    for line, want in cases.items():
        assert hang(line) == want, f'{line}: {hang(line)} != {want}'
    # monthly totals and the one-time backfill (only sessions without any of the new fields)
    pg.evaluate("""s => { const base = {...s}; ['dsm','gb','calf','hang'].forEach(k => delete base[k]);
        sessions = [{...base, d: '2026-12-16', sq: 98}, {...base, d: '2026-12-18', gb: 7, sq: 80}]; backfillExtras(); }""", x)
    got = pg.evaluate("sessions.map(s => [s.gb, s.calf, s.dsm, s.hang, s.sq])")
    assert got == [[40, 50, 60, 30, 74], [7, None, None, None, 80]], f'backfill wrong: {got}'
    m = pg.evaluate("monthly[monthly.length - 1]")
    assert (m['gb'], m['calf'], m['pu_spider'], m['hang'], m['sq']) == (47, 50, 60, 30, 154), m
    assert m['pu_plain'] == 2 * 178 - 60, 'spider PU must not also count as regular'
    assert pg.evaluate("backfillExtras()") is False, 'backfill must run once'
    got = pg.evaluate("""() => { const keep = sessions; sessions = ['2019-02-13','2019-02-13','2019-02-15','2019-02-15'].map(d => ({d, pu: 0}));
        backfillExtras(); const r = sessions.map(s => s.calf || 0); sessions = keep; rebuildMonthly(); return r; }""")
    assert got == [150, 0, 0, 200], f'two workouts on one day: backfill must go to the right session: {got}'
    pg.evaluate("rebuildAll(); showTab('exercises')")
    assert pg.locator('#ringsTabs .tab-btn').count() == 4 and pg.locator('#ringsHoldChart').count() == 0
    pg.click('#ringsTabs .tab-btn[data-key="rg_hold"]'); pg.click('#otherTabs .tab-btn[data-key="hang"]')
    assert pg.evaluate("charts.otherChart.data.datasets[0].data.at(-1)") == 0.5
    assert 'Spider-Man' in pg.evaluate("charts.puPieChart.data.labels")
    pie = pg.evaluate("(c => Object.fromEntries(c.data.labels.map((l, i) => [l, c.data.datasets[0].data[i]])))(charts.puPieChart)")
    assert pie['Plain PU'] == 2 * 178 - 60 and pie['Spider-Man'] == 60, f'push-up mix must not count variants twice: {pie}'
    dpie = pg.evaluate("(c => Object.fromEntries(c.data.labels.map((l, i) => [l, c.data.datasets[0].data[i]])))(charts.domPieChart)")
    assert sum(dpie.values()) == 2 * 110, f'pull-up mix slices must add up to the pull-ups: {dpie}'
    assert not errs, errs
    ctx.close()

@test
def workout_edit_last(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'workout_dashboard.html'); pg.wait_for_timeout(500)
    ev = pg.evaluate
    ev("""() => { const p = t => parseWorkoutText(t, '', 'Home').session;
        sessions = [{...p('* 20 PU'), d: '2026-10-01', loc: 'Home'}, {...p('* 30 PU\\n* 10 DOM'), d: '2026-10-05', loc: 'Home'}];
        rebuildMonthly(); rebuildAll(); showTab('lastworkout'); }""")
    pg.click('#tab-lastworkout button:has-text("Edit")'); pg.wait_for_timeout(300)
    assert pg.is_visible('#tab-overview') and pg.is_visible('#addText'), 'Edit must open the Add Workout form'
    assert pg.input_value('#addDate') == '2026-10-05'
    # date-only correction: empty text keeps the exercises, moves the session
    pg.fill('#addDate', '2026-10-04'); pg.click('button:has-text("Parse")'); pg.click('#confirmBtn'); pg.wait_for_timeout(200)
    got = ev("sessions.map(s => [s.d, s.pu||0, s.dom||0])")
    assert got == [['2026-10-01', 20, 0], ['2026-10-04', 30, 10]], f'date-only edit wrong: {got}'
    ev("closeModal()")
    # full edit with new text replaces the edited session, no duplicate
    pg.click('.nav-btn:has-text("Last Workout")'); pg.click('#tab-lastworkout button:has-text("Edit")'); pg.wait_for_timeout(300)
    ev("document.getElementById('addText').innerText = '* 50 PU'")
    pg.click('button:has-text("Parse")'); pg.click('#confirmBtn'); pg.wait_for_timeout(200)
    got = ev("sessions.map(s => [s.d, s.pu||0])")
    assert got == [['2026-10-01', 20], ['2026-10-04', 50]], f'text edit wrong: {got}'
    assert ev("editingDate") is None
    assert not errs, errs
    ctx.close()

@test
def fire_sim_rules(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    ev = pg.evaluate
    ev("for (let i = 1; i <= RET_N; i++) { S['pea-r'+i] = 5; S['cto-r'+i] = 5; } S['cto-sync'] = 0; draw();")
    assert abs(ev("cagr('pea')") - 0.05) < 1e-9, 'equal periods must give that same CAGR'
    ev("for (let i = 1; i <= RET_N; i++) S['pea-r'+i] = i; draw();")
    m = ev("[rateFor('pea',0), rateFor('pea',4), rateFor('pea',5), rateFor('pea',39), rateFor('pea',40), rateFor('pea',43)]")
    assert m == [0.01, 0.01, 0.02, 0.08, 0.09, 0.09], f'year → period mapping wrong: {m}'
    ev("for (let i = 1; i <= RET_N; i++) S['pea-r'+i] = 5; S.startAge = 46; draw();")
    base, base_age = ev("cagr('pea')"), ev("shadowRun(0)")
    ev("S['pea-r1'] = -3; S['pea-r2'] = -3; draw();")
    crash, crash_age = ev("cagr('pea')"), ev("shadowRun(0)")
    assert crash < base, 'a crash period must lower the CAGR'
    assert (crash_age or 999) <= (base_age or 999), f'an early crash must not make capital last longer ({crash_age} vs {base_age})'
    ev("S['cto-sync'] = 1; draw();")
    assert ev("cagr('cto') === cagr('pea')"), 'CTO = PEA switch not applied'
    assert not errs, errs
    ctx.close()
    # Old saves with a single rate are migrated (local storage + old Today scenario, copied into every tab)
    ctx = new_context(b, FakeWorker())
    ctx.add_init_script("""localStorage.setItem('fire-sim-v1', JSON.stringify({ S: { pea: 100, 'pea-r': 6, cto: 45, 'cto-r': 4 } }));""")
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    r = pg.evaluate("[S['pea-r1'], S['pea-r9'], S['cto-r5'], 'pea-r' in S, scenarios[2].snap.S['pea-r4']]")
    assert r == [6, 6, 4, False, 6], f'old single-rate save not migrated: {r}'
    assert not errs, errs
    ctx.close()
    ctx = new_context(b, FakeWorker())
    ctx.add_init_script("""localStorage.setItem('fire-sim-v1', JSON.stringify({ S: { pea: 100, 'pea-r': 6, cto: 45, 'cto-r': 4 },
        scenarios: [{ name: 'old', snap: { S: { pea: 90, 'pea-r': 3, 'cto-r': 2 } }, meta: '' }, null, null] }));""")
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    r = pg.evaluate("[S['pea-r1'], S['cto-r5'], 'pea-r' in S, scenarios[1].snap.S['pea-r4'], scenarios[2].snap.S.pea]")
    assert r == [3, 2, False, 3, 90], f'old single-rate scenario not migrated: {r}'
    assert not errs, errs
    ctx.close()


# ── Bici: GPX import, explored squares, summary ──
import math, html, base64
BZ = 16                                                                 # Bici explorer square = zoom-16 map tile
def zt(lat, lng):
    n = 1 << BZ; r = math.radians(lat)
    return ((lng + 180) / 360 * n, (1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)
def zt_lng(x): return x / (1 << BZ) * 360 - 180
def zt_lat(y): return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / (1 << BZ)))))
def squares_of(pts):
    """Independent reference: walk each straight segment in 1 m steps, collect the explorer squares."""
    out = set()
    for (a, b) in zip(pts, pts[1:]):
        steps = max(1, int(hav_km(a, b) * 1000))
        for k in range(steps + 1):
            x, y = zt(a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
            out.add('%d,%d' % (math.floor(x), math.floor(y)))
    return out
def hav_km(a, b):
    la1, la2, dl = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1, math.sqrt(h)))
def gpx(pts, name='', t0=None):
    rows = []
    for i, (la, lo) in enumerate(pts):
        t = '' if t0 is None else '<time>%s</time>' % (t0 + datetime.timedelta(minutes=10 * i)).strftime('%Y-%m-%dT%H:%M:%SZ')
        rows.append('<trkpt lat="%.6f" lon="%.6f"><ele>170</ele>%s</trkpt>' % (la, lo, t))
    return ('<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="komoot" xmlns="http://www.topografix.com/GPX/1/1">'
            '<metadata><name>meta</name></metadata><trk><name>%s</name><trkseg>%s</trkseg></trk></gpx>' % (html.escape(name), ''.join(rows)))

@test
def bici_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'bici.html'); wait_until(pg, lambda: 'bici' in worker.keys('GET')); pg.wait_for_timeout(300)
    ev = pg.evaluate
    assert ev('!!map'), 'map did not start with Leaflet available'
    # Ride 1: a zig-zag through a 3×3 block of squares (centres of the squares), with times and a name
    x0, y0 = 33728, 23500                                              # squares near Lyon
    assert ev("Z") == BZ
    c = lambda x, y: (zt_lat(y + 0.5), zt_lng(x + 0.5))
    r1 = [c(x0, y0), c(x0 + 2, y0), c(x0 + 2, y0 + 1), c(x0, y0 + 1), c(x0, y0 + 2), c(x0 + 2, y0 + 2)]
    t0 = datetime.datetime(2026, 5, 3, 8, 30)
    id1 = ev("t => importGpxText(t).id", gpx(r1, 'Saône & <i>parks</i>', t0))
    ride = ev("id => state.rides.find(r => r.id === id)", id1)
    assert ride['title'] == 'Saône & <i>parks</i>', ride['title']
    assert ride['date'] == ev("localDate(new Date('2026-05-03T08:30:00Z'))") and ride['start'] == ev("localTime(new Date('2026-05-03T08:30:00Z'))") \
        and ride['end'] == ev("localTime(new Date('2026-05-03T09:20:00Z'))"), ride
    km = sum(hav_km(a, b2) for a, b2 in zip(r1, r1[1:]))
    assert abs(ride['km'] - km) <= 0.06, (ride['km'], km)
    got = set(ev("id => [...routeTiles(state.rides.find(r => r.id === id).tr)]", id1))
    assert got == squares_of(r1) and len(got) == 9, (sorted(got), sorted(squares_of(r1)))
    assert ev("state.settings.home") == [round(r1[0][0], 3), round(r1[0][1], 3)], 'home must default to the first ride start (rounded)'
    # Duplicate import is ignored
    assert ev("t => importGpxText(t)", gpx(r1, 'again', t0)) is None, 'same route on the same day must not be imported twice'
    # Ride 2 (later): a diagonal that clips a square corner, partly over ride 1 → only its new squares count
    r2 = [c(x0 + 2, y0 + 2), (zt_lat(y0 + 3.009), zt_lng(x0 + 4.98))]
    id2 = ev("t => importGpxText(t).id", gpx(r2, '', datetime.datetime(2026, 6, 1, 7, 0)))
    s2 = squares_of(r2)
    assert set(ev("id => [...routeTiles(state.rides.find(r => r.id === id).tr)]", id2)) == s2, 'corner-clipped square missed'
    # Ride 3: no times (planned route) → dated today, no start/end; earlier ride dates keep "new squares" chronological
    r3 = [c(x0 - 3, y0), c(x0 - 1, y0)]
    id3 = ev("t => importGpxText(t).id", gpx(r3))
    assert ev("id => { const r = state.rides.find(x => x.id === id); return [r.date, r.start, r.end] }", id3) == [ev('todayStr()'), '', '']
    C = ev("(() => { const c = compute(state); return { sq: c.sq, max: c.max.n, per: c.per, far: c.farKm, mins: c.mins } })()")
    allsq = squares_of(r1) | s2 | squares_of(r3)
    assert C['sq'] == len(allsq), (C['sq'], len(allsq))
    assert C['per'][id1]['newSq'] == 9 and C['per'][id2]['newSq'] == len(s2 - squares_of(r1)) and C['per'][id3]['newSq'] == len(squares_of(r3) - squares_of(r1) - s2), C['per']
    assert C['max'] == 3, C['max']
    # Each new ride gets the least used palette colour; distance total and average per ride
    cols = ev("COLORS")
    assert [ev("id => state.rides.find(r => r.id === id).color", i) for i in (id1, id2, id3)] == cols[:3]
    K = ev("(() => { const c = compute(state); return [c.km, c.avgKm, state.rides.map(r => r.km)] })()")
    assert abs(K[0] - sum(K[2])) < 1e-9 and abs(K[1] - sum(K[2]) / 3) < 1e-9, K
    assert ev("pickColor([{ color: COLORS[0] }, { color: COLORS[1] }, { color: COLORS[0] }])") == cols[2]
    assert ev("pickColor(COLORS.map(c => ({ color: c })).concat([{ color: COLORS[0] }]))") == cols[1]
    # Direction arrows: one every step along the route, first at half a step, pointing the way the ride went
    lat, lng = 45.75, 4.85
    dlng = 1000 / (111320 * math.cos(math.radians(lat))); dlat = 1000 / 111320
    for pts, deg in (([[lat, lng], [lat, lng + dlng]], 90), ([[lat, lng], [lat + dlat, lng]], 0),
                     ([[lat, lng + dlng], [lat, lng]], 270), ([[lat + dlat, lng], [lat, lng]], 180)):
        A = ev("p => arrowsAlong(p, 100)", pts)
        assert len(A) == 10 and all(abs(((a['deg'] - deg + 180) % 360) - 180) < 0.5 for a in A), (deg, A[:2])
        first = hav_km(pts[0], (A[0]['lat'], A[0]['lng'])) * 1000
        assert abs(first - 50) < 1, first
    A = ev("p => arrowsAlong(p, 300)", [[lat, lng], [lat, lng + dlng / 2], [lat + dlat / 2, lng + dlng / 2]])   # east 500 m then north 500 m
    assert [round(a['deg']) % 360 for a in A] == [90, 90, 0], A
    ev("renderAll(true)")
    assert ev("arrowsLayer.getLayers().length") > 0, 'no arrows drawn on the map'
    assert C['mins'] == 50 + 10, C['mins']
    home = ev("state.settings.home"); far = max(hav_km(home, p) for p in r1 + r2 + r3)
    assert abs(C['far'] - far) < 0.01, (C['far'], far)
    # Fog: explored square is clear, unexplored is fogged (zoom 14 and zoom 12)
    alpha = "([x, y, z]) => drawFogTile({ x, y, z }).getContext('2d').getImageData(128, 128, 1, 1).data[3]"
    pg.evaluate("renderAll()")
    assert ev(alpha, [x0 + 1, y0 + 1, BZ]) == 0 and ev(alpha, [x0 + 40, y0 + 40, BZ]) > 0, 'fog at the square zoom'
    # zoomed out: one map tile holds k×k squares; the explored square's pixel is clear, a neighbour far off is fogged
    px = "([x, y, d, ox]) => { const k = 1 << d, cs = 256 / k; return drawFogTile({ x: x >> d, y: y >> d, z: Z - d }).getContext('2d').getImageData(Math.floor(((x % k) + 0.5) * cs) + ox, Math.floor(((y % k) + 0.5) * cs), 1, 1).data[3] }"
    for d in (2, 6):
        assert ev(px, [x0 + 1, y0 + 1, d, 0]) == 0, ('explored square fogged when zoomed out', d)
    assert ev(px, [x0 + 40, y0 + 40, 2, 0]) > 0
    # Hand-drawn ride through map taps
    ev("setMode('draw')")
    for la, lo in (c(x0 + 10, y0 + 10), c(x0 + 11, y0 + 10)):
        ev("([la, lo]) => onMapClick({ latlng: { lat: la, lng: lo } })", [la, lo])
    ev("finishDraw()")
    assert ev("state.rides.length") == 4 and ev("state.rides[3].src") == 'drawn' and ev("document.getElementById('sheet').classList.contains('open')")
    # Escaped in the list, synced to the cloud with a small summary
    assert not pg.query_selector('#rides i'), 'ride title must be escaped in the list'
    # Colour picked in the ride sheet
    ev("id => openRide(id)", id2)
    pg.click('#f-colors .sw[data-c="%s"]' % cols[6])
    assert ev("id => state.rides.find(r => r.id === id).color", id2) == cols[6] and pg.locator('#f-colors .sw.on').get_attribute('data-c') == cols[6]
    pg.click('#sheet-done')
    ev("scheduleCloudsave()")
    assert wait_until(pg, lambda: len((worker.posted('bici') or {}).get('rides', [])) == 4, 6), 'rides not synced'
    h = worker.posted('bici')['hub']
    assert (h['n'], h['yN'], h['sq'], h['msq'], h['lt']) == (4, ev("compute(state).yN"), len(allsq) + 2, 3, ''), h
    assert h['y'] == datetime.date.today().isoformat()[:4]
    # Loading keeps valid rides, drops broken ones, ignores unknown keys
    n = ev("normalize({ v: 1, extra: 1, settings: { home: [1, 2], x: 1 }, rides: [state.rides[0], { id: 'bad' }, null, { ...state.rides[1], tags: ['park', 'nope'] }] })")
    assert len(n['rides']) == 2 and n['settings'] == {'home': [1, 2]} and n['rides'][1]['tags'] == ['park'], n
    assert ev("normalize({ weeks: {} })") is None
    assert not errs, errs
    ctx.close()


def encode_poly(pts):
    out, pa, pb = '', 0, 0
    for la, lo in pts:
        a, b2 = round(la * 1e5), round(lo * 1e5)
        for v in (a - pa, b2 - pb):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20: out += chr((0x20 | (v & 0x1f)) + 63); v >>= 5
            out += chr(v + 63)
        pa, pb = a, b2
    return out

@test
def bici_import_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    x0, y0 = 33728, 23500
    c = lambda x, y: (zt_lat(y + 0.5), zt_lng(x + 0.5))
    # An older save with plans and places loads: rides kept, plans and places dropped
    old = {'v': 1, 'settings': {'home': [45.75, 4.85]}, 'plans': [{'id': 'p1', 'date': '2026-11-07', 'title': 'Plan', 'tr': '', 'km': 0, 'cps': []}],
           'rides': [{'id': 'r1', 'date': '2026-11-09', 'start': '14:00', 'end': '16:10', 'title': 'Ride 1', 'note': '', 'thought': '', 'tags': ['river'],
                      'tr': encode_poly([c(x0, y0 + 5), c(x0 + 1, y0 + 5)]), 'km': 1.7, 'src': 'gpx', 'cps': [{'name': 'Hôtel-Dieu', 'lat': 45.7593, 'lng': 4.8402}]},
                     {'id': 'r2', 'date': '2026-11-10', 'start': '', 'end': '', 'title': 'As planned', 'note': '', 'thought': '', 'tags': [],
                      'tr': encode_poly([c(x0, y0 + 8), c(x0 + 1, y0 + 8)]), 'km': 1.7, 'src': 'plan'}]}
    worker.store['bici'] = json.dumps(old)                                   # what the old version saved in the cloud
    pg, errs = open_page(ctx, 'bici.html'); wait_until(pg, lambda: 'bici' in worker.keys('GET'))
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("state.rides.length") == 2, 3), 'old cloud save not loaded'
    st = ev("state")
    assert 'plans' not in st and [r['id'] for r in st['rides']] == ['r1', 'r2'] and all('cps' not in r for r in st['rides']), st
    assert st['rides'][1]['src'] == 'plan' and st['rides'][0]['tags'] == ['river'] and pg.locator('#rides .ride').count() == 2
    cols = ev("COLORS")
    assert [r['color'] for r in st['rides']] == cols[:2], 'rides saved before colours get one, oldest first'
    n = ev("d => normalize(d)", {**old, 'rides': [{**old['rides'][0], 'color': 'red'}, {**old['rides'][1], 'color': '#ABCDEF'}]})
    assert n['rides'][1]['color'] == '#abcdef' and n['rides'][0]['color'] == cols[0], 'invalid colour replaced, valid kept'
    # Import from the UI: no question, the ride is added and opened, nothing asked to Wikipedia
    calls = []; ctx.route('https://fr.wikipedia.org/**', lambda r: (calls.append(r.request.url), r.abort()))
    route = [c(x0, y0), c(x0 + 2, y0), c(x0 + 2, y0 + 1)]
    with pg.expect_file_chooser() as fc: pg.click('#btn-import')
    fc.value.set_files(files=[{'name': 'tour.gpx', 'mimeType': 'application/octet-stream', 'buffer': gpx(route, 'Afternoon', datetime.datetime(2026, 11, 10, 13, 0)).encode()}])
    assert wait_until(pg, lambda: ev("state.rides.length") == 3, 3), 'ride not imported'
    assert pg.is_visible('#sheet') and ev("state.rides[2].title") == 'Afternoon'
    assert ev("compute(state).sq") == len(squares_of(route) | squares_of([c(x0, y0 + 5), c(x0 + 1, y0 + 5)]) | squares_of([c(x0, y0 + 8), c(x0 + 1, y0 + 8)]))
    # Same file again: not duplicated
    pg.click('#sheet-done')
    with pg.expect_file_chooser() as fc: pg.click('#btn-import')
    fc.value.set_files(files=[{'name': 'tour.gpx', 'mimeType': 'application/octet-stream', 'buffer': gpx(route, 'Afternoon', datetime.datetime(2026, 11, 10, 13, 0)).encode()}])
    pg.wait_for_timeout(300)
    assert ev("state.rides.length") == 3
    # Nothing left of plans or places in the page
    for sel in ('#ask', '#psheet', '#tab-plans', '#card-next', '#f-cps', '#btn-locate', '#join-banner'):
        assert not pg.query_selector(sel), sel
    assert ev("typeof findPlaces === 'undefined' && typeof importPlanGpx === 'undefined'") and not calls
    assert 'plans' not in ev("cloudPayload()")
    assert not errs, errs
    ctx.close()


def gpx_timed(rows, name=''):
    """rows = [(lat, lng, datetime)]"""
    pts = ''.join('<trkpt lat="%.6f" lon="%.6f"><time>%s</time></trkpt>' % (la, lo, t.strftime('%Y-%m-%dT%H:%M:%S.000Z')) for la, lo, t in rows)
    return ('<?xml version="1.0"?><gpx version="1.1" creator="https://www.komoot.de" xmlns="http://www.topografix.com/GPX/1/1">'
            '<trk><name>%s</name><trkseg>%s</trkseg></trk></gpx>' % (html.escape(name), pts))

@test
def bici_time_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'bici.html'); wait_until(pg, lambda: 'bici' in worker.keys('GET')); pg.wait_for_timeout(200)
    ev = pg.evaluate
    # 30 min riding at 15 km/h east, a 9 min stop (GPS jitter of a few metres), 20 min more: elapsed 59 min, in motion 50 min
    lat, lng, t = 45.75, 4.85, datetime.datetime(2026, 11, 19, 13, 0)
    step_lng = (15000 / 60) / (111320 * math.cos(math.radians(lat)))      # metres per minute → degrees of longitude
    rows = [(lat, lng, t)]
    for i in range(1, 31): rows.append((lat, lng + step_lng * i, t + datetime.timedelta(minutes=i)))
    x = lng + step_lng * 30
    for j in range(1, 10): rows.append((lat + (2 if j % 2 else -2) / 111320, x, t + datetime.timedelta(minutes=30 + j)))
    for i in range(1, 21): rows.append((lat, x + step_lng * i, t + datetime.timedelta(minutes=39 + i)))
    rid = ev("t => importGpxText(t).id", gpx_timed(rows, 'Stops'))
    R = ev("id => state.rides.find(r => r.id === id)", rid)
    assert R['move'] == 50 and ev("id => rideMinutes(state.rides.find(r => r.id === id))", rid) == 59, R
    ev("renderAll()")
    assert '0h50' in pg.inner_text('#rides .ride') and '0h59' not in pg.inner_text('#rides .ride')
    ev("id => openRide(id)", rid)
    kp = pg.evaluate("[...document.querySelectorAll('#f-info .kpi')].map(k => [k.querySelector('span').textContent, k.querySelector('b').textContent])")
    assert ['Riding', '0h50'] in kp and ['Outside', '0h59'] in kp and kp[0][0] == 'Distance', kp
    pg.click('#sheet-done')
    # No times in the file (planned route, hand-drawn…): no riding time; Left/Back typed by hand are used instead
    rid2 = ev("t => importGpxText(t).id", gpx([(45.70, 4.80), (45.71, 4.81)], 'no times'))
    assert 'move' not in ev("id => state.rides.find(r => r.id === id)", rid2)
    ev("id => { const r = state.rides.find(x => x.id === id); r.start = '10:00'; r.end = '11:30'; }", rid2)
    assert ev("id => rideMoving(state.rides.find(r => r.id === id))", rid2) == 90
    C = ev("(() => { const c = compute(state); return [c.moving, c.avgMoving] })()")
    assert C == [140, 70], C
    # A ride saved before riding time existed gets it by importing the same GPX again (no duplicate)
    ev("id => { delete state.rides.find(r => r.id === id).move }", rid)
    n = ev("state.rides.length")
    with pg.expect_file_chooser() as fc: pg.click('#btn-import')
    fc.value.set_files(files=[{'name': 's.gpx', 'mimeType': 'application/octet-stream', 'buffer': gpx_timed(rows, 'Stops').encode()}])
    assert wait_until(pg, lambda: ev("id => state.rides.find(r => r.id === id).move", rid) == 50, 3)
    assert ev("state.rides.length") == n and 'riding time added' in pg.inner_text('#toast')
    # Replacing the route takes the new file's riding time; loading validates it
    ev("([id, t]) => importGpxText(t, id)", [rid, gpx_timed(rows[:31], 'first half')])
    assert ev("id => state.rides.find(r => r.id === id).move", rid) == 30
    bad = ev("r => normalize({ v: 1, rides: [{ ...r, move: -5 }, { ...r, id: 'x2', move: 12.5 }, { ...r, id: 'x3', move: 75 }] }).rides.map(r => r.move ?? null)", R)
    assert bad == [None, None, 75], bad
    assert not errs, errs
    ctx.close()


@test
def bici_ui_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'bici.html'); wait_until(pg, lambda: 'bici' in worker.keys('GET')); pg.wait_for_timeout(200)
    ev = pg.evaluate
    # Calendar grid: from the Monday of the first ride's week to the end of the month (≥ 8 weeks, ending on a Sunday);
    # rolling 26 weeks once the first ride is older than that
    rng = "([dates, today]) => { const r = heatRange(dates.map(d => ({ date: d })), new Date(today + 'T12:00:00')); return [localDate(r.start), localDate(r.last), r.rolling] }"
    assert ev(rng, [['2026-11-03', '2026-11-09'], '2026-11-12']) == ['2026-11-02', '2026-12-27', False]
    assert ev(rng, [['2026-11-03'], '2027-01-20']) == ['2026-11-02', '2027-01-31', False]       # end of month beyond 8 weeks
    assert ev(rng, [[], '2026-11-12']) == ['2026-11-09', '2027-01-03', False]
    assert ev(rng, [['2025-01-10'], '2026-11-12']) == ['2026-05-18', '2026-12-06', True]          # 26 weeks back; 30 Nov (Mon) → Sun 6 Dec
    today = datetime.date.today()
    d1, d2 = today - datetime.timedelta(days=9), today - datetime.timedelta(days=2)
    for d in (d1, d2):
        ev("t => importGpxText(t)", gpx([(45.75, 4.85), (45.76, 4.86)], 'r', datetime.datetime(d.year, d.month, d.day, 10, 0)))
    ev("renderAll()")
    cells = pg.locator('#heat i')
    first_mon = d1 - datetime.timedelta(days=d1.weekday())
    assert cells.count() % 7 == 0 and cells.count() >= 56 and cells.first.get_attribute('title').startswith(first_mon.isoformat())
    assert pg.locator('#heat i.l1').count() == 2 and pg.locator('#heat i.fut').count() > 0
    assert pg.text_content('#heat-title').startswith('Since') and '2 rides' in pg.inner_text('#heat-foot')
    # New tags are toggled like the others and kept on load
    rid = ev("state.rides[0].id"); ev("id => openRide(id)", rid)
    for t in ('lunch', 'tunnel', 'short', 'long'):
        pg.click('#f-tags .chip[data-t="%s"]' % t)
    assert ev("id => state.rides.find(r => r.id === id).tags", rid) == ['lunch', 'tunnel', 'short', 'long']
    assert ev("r => normalize({ v: 1, rides: [r] }).rides[0].tags", ev("id => state.rides.find(r => r.id === id)", rid)) == ['lunch', 'tunnel', 'short', 'long']
    pg.click('#sheet-done')
    # Bottom sheet on the phone: drag the grip down → small (map visible), tap → full, drag up from small → middle
    pg.set_viewport_size({'width': 411, 'height': 784}); pg.wait_for_timeout(200)
    ev("id => openRide(id)", rid); pg.wait_for_timeout(300)
    H = lambda: pg.evaluate("document.getElementById('sheet').getBoundingClientRect().height")
    full = H(); assert abs(full - 784 * 0.78) < 3, full
    grip = lambda: (lambda g: (g['x'] + g['width'] / 2, g['y'] + g['height'] / 2))(pg.locator('#sheet-grip').bounding_box())
    gx, gy = grip()
    pg.mouse.move(gx, gy); pg.mouse.down(); pg.mouse.move(gx, gy + 250, steps=5); pg.mouse.move(gx, gy + 600, steps=5); pg.mouse.up()
    assert wait_until(pg, lambda: H() < 90, 2), H()
    assert pg.is_visible('#sheet-done') and wait_until(pg, lambda: ev("window.scrollY") <= 1, 2)
    gx, gy = grip(); pg.mouse.click(gx, gy)
    assert wait_until(pg, lambda: abs(H() - full) < 3, 2), H()
    gx, gy = grip(); pg.mouse.move(gx, gy); pg.mouse.down(); pg.mouse.move(gx, gy + 600, steps=5); pg.mouse.up()
    assert wait_until(pg, lambda: H() < 90, 2), H()
    pg.wait_for_timeout(300)
    gx, gy = grip(); pg.mouse.move(gx, gy); pg.mouse.down(); pg.mouse.move(gx, gy - 290, steps=8); pg.mouse.up()
    assert wait_until(pg, lambda: abs(H() - round(784 * 0.45)) < 3, 2), H()
    pg.click('#sheet-done'); ev("id => openRide(id)", rid); pg.wait_for_timeout(300)
    assert abs(H() - full) < 3, 'a ride always opens at full height'
    # Wide screen: side drawer, no grip
    pg.set_viewport_size({'width': 1070, 'height': 596}); pg.wait_for_timeout(200)
    assert not pg.is_visible('#sheet-grip')
    assert not errs, errs
    ctx.close()


@test
def bici_photo_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'bici.html'); wait_until(pg, lambda: 'bici' in worker.keys('GET')); pg.wait_for_timeout(200)
    ev = pg.evaluate
    route = [(45.75, 4.85), (45.76, 4.86)]
    rid = ev("t => importGpxText(t).id", gpx(route, 'Park', datetime.datetime(2026, 11, 10, 13, 0)))
    ev("renderAll()"); ev("id => openRide(id)", rid)
    assert not pg.is_visible('#f-photo') and not pg.is_visible('#f-photo-del')
    # A 2400×1600 picture (PNG) as if taken by the phone
    png = ev("""() => { const c = document.createElement('canvas'); c.width = 2400; c.height = 1600; const g = c.getContext('2d');
        g.fillStyle = '#2a7'; g.fillRect(0, 0, 2400, 1600); g.fillStyle = '#e53'; g.fillRect(0, 0, 1200, 800); return c.toDataURL('image/png').split(',')[1] }""")
    pic = {'name': 'park.png', 'mimeType': 'image/png', 'buffer': base64.b64decode(png)}
    # Offline: nothing is saved, the ride stays without photo
    worker.offline = True
    with pg.expect_file_chooser() as fc: pg.click('#f-photo-add')
    fc.value.set_files(files=[pic])
    assert wait_until(pg, lambda: 'not saved' in pg.inner_text('#toast'), 15), 'no error when offline'
    assert not ev("id => state.rides.find(r => r.id === id).photo", rid) and 'bici-ph-' + rid not in worker.store
    worker.offline = False
    # Online: full photo in its own key (JPEG ≤ 1280 px, aspect kept), thumb in the ride, main payload stays small
    with pg.expect_file_chooser() as fc: pg.click('#f-photo-add')
    fc.value.set_files(files=[pic])
    key = 'bici-ph-' + rid
    assert wait_until(pg, lambda: key in worker.store, 15), 'photo not uploaded'
    img = json.loads(worker.store[key])['img']
    assert img.startswith('data:image/jpeg;base64,') and len(img) < 800000, len(img)
    assert ev("async u => { const i = new Image(); i.src = u; await i.decode(); return [i.naturalWidth, i.naturalHeight] }", img) == [1280, 853]
    R = ev("id => state.rides.find(r => r.id === id)", rid)
    assert R['photo'] is True and R['thumb'].startswith('data:image/jpeg;base64,') and len(R['thumb']) < 30000, len(R.get('thumb', ''))
    assert wait_until(pg, lambda: pg.get_attribute('#f-photo', 'src') == img, 5) and pg.is_visible('#f-photo') and pg.is_visible('#f-photo-del')
    assert pg.locator('#rides .ride-thumb').count() == 1
    ev("scheduleCloudsave()")
    assert wait_until(pg, lambda: (worker.posted('bici') or {}).get('rides', [{}])[0].get('photo') is True, 6)
    assert len(worker.store['bici']) < 60000 and 'img' not in worker.posted('bici')['rides'][0], 'full photo must not be in the main payload'
    # Another device: the list shows the thumb, the sheet loads the full photo from the cloud
    ctx.close()
    ctx2 = new_context(b, worker); pg2, errs2 = open_page(ctx2, 'bici.html')
    assert wait_until(pg2, lambda: pg2.evaluate("state.rides.length") == 1, 5)
    assert pg2.locator('#rides .ride-thumb').count() == 1
    pg2.click('#rides .ride')
    assert wait_until(pg2, lambda: pg2.get_attribute('#f-photo', 'src') == img, 5), 'full photo not loaded on the other device'
    # Remove: cloud key emptied, ride forgets it
    pg2.dialog_answer = 'accept'; pg2.click('#f-photo-del'); pg2.dialog_answer = 'dismiss'
    assert wait_until(pg2, lambda: worker.store.get(key) == '{}', 5) and not pg2.evaluate("state.rides[0].photo") and not pg2.evaluate("state.rides[0].thumb")
    assert not pg2.is_visible('#f-photo') and pg2.locator('#rides .ride-thumb').count() == 0
    # Deleting a ride with a photo also empties its photo key
    with pg2.expect_file_chooser() as fc: pg2.click('#f-photo-add')
    fc.value.set_files(files=[pic])
    assert wait_until(pg2, lambda: worker.store.get(key, '{}') != '{}', 15)
    pg2.dialog_answer = 'accept'; pg2.click('#f-delete'); pg2.dialog_answer = 'dismiss'
    assert wait_until(pg2, lambda: worker.store.get(key) == '{}', 5) and pg2.evaluate("state.rides.length") == 0
    # Loading: bad thumbs dropped, photo flag kept only when true
    n = pg2.evaluate("r => normalize({ v: 1, rides: [r] }).rides[0]", {**R, 'thumb': 'javascript:alert(1)', 'photo': 'yes'})
    assert 'thumb' not in n and 'photo' not in n, n
    assert not errs and not errs2, (errs, errs2)
    ctx2.close()


# ── Hub summaries (ROADMAP step 1) ──
import datetime
@test
def docs_rules(b):
    # Docs live in Do it! (notes.html, Docs tab) since Dec 2026, still in cloud key 'docs'
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'notes.html'); wait_until(pg, lambda: 'docs' in worker.keys('GET')); pg.wait_for_timeout(200)
    assert pg.is_hidden('#docs') and pg.is_visible('#postits-area') and pg.is_visible('#week'), 'To Do tab first: post-its, week, notes'
    assert not pg.query_selector('#docs-jump'), 'no Docs button next to GD Save/Load: Docs is a tab'
    pg.click('#tab-docs')
    assert pg.is_visible('#docs') and pg.is_hidden('#postits-area') and pg.is_hidden('#week') and pg.is_hidden('.editor-area'), 'Docs tab = links only'
    def add(url, title='', typ=None, note=''):
        pg.click('#docs-add'); pg.fill('#docs-url', url); pg.fill('#docs-title', title); pg.fill('#docs-note', note)
        if typ: pg.click(f'#docs-types [data-type="{typ}"]')
        pg.click('#docs-form .save')
    add('javascript:alert(1)', 'Bad')                                         # never a clickable script link
    assert not pg.is_hidden('#docs-editor') and pg.evaluate('DOCS.files().length') == 0, 'invalid link accepted'
    pg.click('#docs-cancel')
    add('docs.google.com/spreadsheets/d/abc', 'Budget <b>2027</b>')           # no scheme → https, type guessed
    add('https://claude.ai/artifact/123', 'FIRE plan', 'doc', 'Notes <i>x</i>')
    add('https://example.org/report.PDF?x=1')                                  # empty title → site name
    f = pg.evaluate('DOCS.files()')
    assert [x['type'] for x in f] == ['pdf', 'doc', 'sheet'], f                # newest first
    assert f[2]['url'] == 'https://docs.google.com/spreadsheets/d/abc' and f[0]['title'] == 'example.org', f
    assert not pg.query_selector('.ftitle b') and not pg.query_selector('.fnote i'), 'titles and notes must be escaped'
    links = pg.evaluate("[...document.querySelectorAll('.file-main')].map(a => [a.getAttribute('href'), a.target, a.rel])")
    assert links[1] == ['https://claude.ai/artifact/123', '_blank', 'noopener noreferrer'], links
    pg.click('[data-filter="sheet"]'); assert pg.evaluate("document.querySelectorAll('.file').length") == 1
    pg.click('[data-filter="all"]'); pg.fill('#docs-search', 'fire'); assert pg.evaluate("document.querySelectorAll('.file').length") == 1
    pg.fill('#docs-search', '')
    pg.click(f'[data-edit="{f[1]["id"]}"]'); pg.fill('#docs-title', 'FIRE plan v2'); pg.click('#docs-types [data-type="sheet"]'); pg.click('#docs-form .save')
    pg.click(f'[data-edit="{f[0]["id"]}"]'); pg.click('#docs-del')
    assert wait_until(pg, lambda: len((worker.posted('docs') or {}).get('files', [])) == 2, 6), 'not synced'
    p = worker.posted('docs')
    assert [x['title'] for x in p['files']] == ['FIRE plan v2', 'Budget <b>2027</b>'], p['files']
    assert {k: p['hub'][k] for k in ('n', 'd', 's')} == {'n': 2, 'd': 0, 's': 2}, p['hub']
    assert p['hub']['lt'] == 'FIRE plan v2', p['hub']
    assert 'doit-lcc' not in worker.store, 'a Docs edit must not save the post-its'
    # Another device loads it; bad entries and unknown keys from the cloud are dropped, not fatal
    bad = dict(p, extra=1, files=p['files'] + [{'id': 'x', 'url': 'javascript:1'}, {'title': 'no id', 'url': 'https://a.b'}])
    worker.store['docs'] = json.dumps(bad)
    ctx2 = new_context(b, worker); pg2, errs2 = open_page(ctx2, 'notes.html')
    assert wait_until(pg2, lambda: pg2.evaluate("document.querySelectorAll('.file').length") == 2), 'cloud data not shown'
    assert not errs and not errs2, (errs, errs2)
    ctx.close(); ctx2.close()

@test
def docs_drive_backup_and_redirect(b):
    # Do it!'s Drive backup carries Docs; an older backup without `docs` leaves Docs untouched
    drive = FakeDrive(); worker = FakeWorker(); ctx = new_context(b, worker, drive=drive, google_stub=True)
    files = [{'id': 'a1', 'title': 'PEA <b>plan</b>', 'url': 'https://claude.ai/x', 'type': 'doc', 'note': '', 'added': '2026-12-01'}]
    ctx.add_init_script("localStorage.setItem('docs_v1', %s);" % json.dumps(json.dumps({'v': 1, 'files': files})))
    pg, errs = open_page(ctx, 'notes.html'); wait_until(pg, lambda: 'docs' in worker.keys('GET')); pg.wait_for_timeout(300)
    pg.click('#tab-docs')
    assert pg.evaluate("document.querySelectorAll('.file').length") == 1, 'local Docs not shown'
    pg.evaluate('gdriveSave()'); assert wait_until(pg, lambda: drive.files, 4), 'no Drive file'
    fid, f = next(iter(drive.files.items()))
    saved = json.loads(f['content'])
    assert f['name'] == 'doit_lcc_data.json' and saved['docs']['files'][0]['title'] == 'PEA <b>plan</b>', saved.get('docs')
    pg.evaluate("document.querySelector('[data-edit=\"a1\"]').click()"); pg.click('#docs-del')   # delete it, then restore from Drive
    assert pg.evaluate('DOCS.files().length') == 0
    pg.evaluate('gdriveLoad()'); assert wait_until(pg, lambda: pg.evaluate('DOCS.files().length') == 1, 4), 'Docs not restored from Drive'
    assert wait_until(pg, lambda: len((worker.posted('docs') or {}).get('files', [])) == 1, 6), 'restored Docs not synced'
    old = dict(saved); del old['docs']; drive.files[fid]['content'] = json.dumps(old)
    pg.evaluate("document.querySelector('[data-edit=\"a1\"]').click()"); pg.click('#docs-del')
    pg.evaluate('gdriveLoad()'); pg.wait_for_timeout(600)
    assert pg.evaluate('DOCS.files().length') == 0, 'old backup without docs must not touch Docs'
    # let the waiting save finish: one sent while closing would bypass the mocked network
    assert wait_until(pg, lambda: (worker.posted('docs') or {}).get('files') == [], 6), 'delete not synced'
    assert not errs, errs
    ctx.close()
    # docs.html (old links, shortcuts) lands on the Docs tab of Do it!; To Do is the default again on the next plain open
    with Server() as srv:
        ctx = new_context(b, FakeWorker()); pg, errs = open_page(ctx, srv.base + 'docs.html')
        assert wait_until(pg, lambda: pg.url.endswith('notes.html#docs')), pg.url
        assert wait_until(pg, lambda: pg.is_visible('#docs') and pg.is_hidden('#postits-area')), 'docs.html must open the Docs tab'
        pg.click('#tab-main'); assert pg.is_visible('#postits-area') and pg.url.endswith('notes.html'), pg.url
        # a Docs edit made just before leaving for the Hub still reaches the cloud (two onLeave handlers on this page)
        worker = FakeWorker(); ctx2 = new_context(b, worker); pg2, errs2 = open_page(ctx2, srv.base + 'notes.html')
        assert wait_until(pg2, lambda: 'docs' in worker.keys('GET')); pg2.wait_for_timeout(300)
        pg2.evaluate('DOCS.scheduleSave()')
        assert pg2.evaluate("localStorage.getItem('lifesync_pending_docs')") is not None, 'Docs edit not kept as pending at once'
        pg2.wait_for_timeout(300); pg2.goto(srv.base + 'index.html')
        assert wait_until(pg2, lambda: 'docs' in worker.keys('POST'), 5), 'Docs edit lost when leaving before the save delay'
        assert not errs and not errs2, (errs, errs2)
        ctx.close(); ctx2.close()

@test
def doit_postits_rules(b):
    # Old save (no order/titles): Week shown (has items), Later hidden; items without ids get one
    old = {'postits': {'today': {'items': [{'text': 'A', 'done': False}], 'color': 'pink'},
                       'week': {'items': [{'text': 'W', 'done': False}], 'hidden': False},
                       'later': {'items': [], 'hidden': True}, 'junk': 5}, 'notes': [], 'extra': 1}
    worker = FakeWorker(); ctx = new_context(b, worker)
    ctx.add_init_script("localStorage.setItem('doit_lcc_v1', %s);" % json.dumps(json.dumps(old)))
    pg, errs = open_page(ctx, 'notes.html'); wait_until(pg, lambda: 'doit-lcc' in worker.keys('GET')); pg.wait_for_timeout(200)
    titles = lambda: pg.evaluate("[...document.querySelectorAll('.postit-title')].map(t => t.textContent)")
    assert titles() == ['Today', 'Week'] and pg.evaluate('state.order') == ['today', 'week'], titles()
    assert pg.evaluate("state.postits.today.color") == 'pink' and pg.evaluate("state.postits.today.items[0].id"), 'old data not kept'
    # Rename: Enter saves, Esc cancels, empty keeps the old title; header still collapses
    pg.click('.postit[data-id="week"] .postit-title'); pg.keyboard.type('FIRE <b>docs</b>'); pg.keyboard.press('Enter')
    assert titles()[1] == 'FIRE <b>docs</b>' and not pg.query_selector('.postit-title b'), titles()
    pg.click('.postit[data-id="today"] .postit-title'); pg.keyboard.type('nope'); pg.keyboard.press('Escape')
    pg.click('.postit[data-id="today"] .postit-title'); pg.keyboard.press('Backspace'); pg.keyboard.press('Enter')
    assert titles()[0] == 'Today' and not pg.evaluate('state.postits.today.collapsed'), titles()
    # Add up to MAX_POSTITS; the new one opens its title for renaming; button gone at the max
    pg.click('#postit-new'); pg.keyboard.type('PEA'); pg.keyboard.press('Enter')
    assert titles() == ['Today', 'FIRE <b>docs</b>', 'PEA'], titles()
    while pg.query_selector('#postit-new'): pg.click('#postit-new'); pg.keyboard.press('Escape')
    mx = pg.evaluate('MAX_POSTITS'); assert len(titles()) == mx, titles()
    # Delete (empty → no confirm) brings the button back; Today can't be deleted
    assert not pg.query_selector('.postit[data-id="today"] .postit-delete-btn')
    pg.click('.postit:last-of-type .postit-delete-btn')
    assert len(titles()) == mx - 1 and pg.query_selector('#postit-new'), titles()
    pg.evaluate('cloudSave()')
    assert wait_until(pg, lambda: (worker.posted('doit-lcc') or {}).get('order') and len(worker.posted('doit-lcc')['order']) == mx - 1, 6), 'not synced'
    p = worker.posted('doit-lcc')
    assert p['postits'][p['order'][2]]['title'] == 'PEA' and 'later' not in p['postits'], p['order']
    assert (p['hub']['tT'], p['hub']['tW'], p['hub']['week']) == ('Today', 'FIRE <b>docs</b>', ['W']), p['hub']
    # Another device gets the same post-its from the cloud (bad order entries dropped)
    worker.store['doit-lcc'] = json.dumps(dict(p, order=p['order'] + ['ghost', 7]))
    ctx2 = new_context(b, worker); pg2, errs2 = open_page(ctx2, 'notes.html')
    assert wait_until(pg2, lambda: pg2.evaluate("document.querySelectorAll('.postit').length") == mx - 1), 'cloud post-its not shown'
    assert pg2.evaluate("document.querySelectorAll('.postit-title')[2].textContent") == 'PEA'
    assert not errs and not errs2, (errs, errs2)
    ctx.close(); ctx2.close()

def local_ms(dt): return int(time.mktime(dt.timetuple()) * 1000)
def this_monday():
    import datetime
    d = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return d - datetime.timedelta(days=d.weekday())
def cal_ev(t, day, h1, m1, h2, m2, **kw):
    import datetime
    mon = this_monday()
    s = mon + datetime.timedelta(days=day, hours=h1, minutes=m1); e = mon + datetime.timedelta(days=day, hours=h2, minutes=m2)
    return {'id': '%s-%d' % (t, day), 't': t, 's': local_ms(s), 'e': local_ms(e), **kw}

@test
def doit_week_calendar_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'notes.html'); pg.wait_for_timeout(200)
    r = pg.evaluate("""() => {
      const F = FireCal, at = (d, h, m = 0) => new Date(2026, 11, 21 + d, h, m).getTime();   // Mon 21 Dec 2026 + d
      const ev = (t, d, h1, h2, m2 = 0) => ({ id: t + d, t, s: at(d, h1), e: at(d, h2, m2) });
      const evs = [ev('Bici Saône', 0, 10, 13), ev('la bici corta', 2, 9, 10), ev('Drums', 1, 18, 19, 30),
                   { id: 'x', t: 'Late chess', s: at(6, 23), e: at(7, 1) }, ev('Chess', 9, 19, 21)];
      const w = F.weekWindow(at(2, 15));
      const names = 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon'.split(' ');
      const many = F.colors(names.map((t, i) => ({ t, s: i, e: i + 1 })));
      const col = F.colors(evs);
      return {
        win: [w.start === at(0, 0), w.end === new Date(2027, 0, 18).getTime()],
        kw: [F.keyword('Bici Saône'), F.keyword('la bici corta'), F.keyword('ÉTUDE fiscale'), F.label('bici corta'), F.label('Bici Saône')],
        same: col.bici === col.bici && F.colors(evs.slice(0, 2)).bici.bg === F.colors(evs.slice(1, 2)).bici.bg,
        distinct: new Set(Object.values(many).map(c => c.bg)).size,
        hours: F.hours(evs, at(0, 0), at(7, 0)).map(h => [h.label, h.min]),
        next: F.upcoming(evs, at(1, 18, 45), 2).map(e => e.t),
        fmt: [F.fmtHours(90), F.fmtHours(120), F.fmtHours(20), F.fmtTime(at(0, 9, 5))],
      };
    }""")
    assert r['win'] == [True, True], 'window = Monday 00:00 → +4 weeks'
    assert r['kw'] == ['bici', 'bici', 'etude', 'Bici', 'Bici'], r['kw']
    assert r['same'], 'a keyword keeps its colour when other activities are added'
    assert r['distinct'] == 20, f'20 different keywords → 20 different colours: {r["distinct"]}'
    assert r['hours'] == [['Bici', 240], ['Drums', 90], ['Late', 60]], f'per keyword, cut at the week edge: {r["hours"]}'
    assert r['next'] == ['Drums', 'la bici corta'], f'one in progress counts first: {r["next"]}'
    assert r['fmt'] == ['1,5 h', '2 h', '0,3 h', '09:05'], r['fmt']
    assert not errs, errs
    ctx.close()

@test
def doit_week_view(b):
    worker = FakeWorker()
    worker.cal = [cal_ev('Bici Saône', 0, 10, 0, 13, 0), cal_ev('Drums <b>x</b>', 1, 18, 0, 19, 30, d='Line1<br>Line <b>2</b> &amp; more', l='Studio'),
                  cal_ev('bici corta', 3, 9, 0, 10, 0), cal_ev('Overlap A', 4, 10, 0, 12, 0), cal_ev('Overlap B', 4, 11, 0, 12, 0),
                  cal_ev('Chess', 9, 19, 0, 21, 0)]
    with Server() as srv:
        ctx = new_context(b, worker)
        pg = ctx.new_page(); pg.set_viewport_size({'width': 1070, 'height': 596}); errs = []
        pg.on('pageerror', lambda e: errs.append(str(e)[:160]))
        pg.goto(srv.base + 'notes.html')
        assert wait_until(pg, lambda: pg.evaluate("document.querySelectorAll('.wk-ev').length") == 5), pg.evaluate("document.getElementById('wk-body').innerText")
        assert pg.evaluate("(p => document.getElementById('week').getBoundingClientRect().top >= p.getBoundingClientRect().bottom)(document.getElementById('postits-area'))"), 'week under the post-its'
        bg = pg.evaluate("Object.fromEntries([...document.querySelectorAll('.wk-ev')].map(e => [e.title, e.style.background]))")
        assert bg['Bici Saône'] == bg['bici corta'] != bg['Drums <b>x</b>'], f'colour by first word: {bg}'
        assert not pg.query_selector('.wk-ev b b'), 'titles must be escaped'
        hrs = pg.evaluate("document.getElementById('wk-hours').innerText")
        assert 'Bici 4 h' in hrs and 'Drums 1,5 h' in hrs and 'Overlap 3 h' in hrs and 'Total 8,5 h' in hrs, hrs
        ov = pg.evaluate("[...document.querySelectorAll('.wk-ev')].filter(e => e.title.startsWith('Overlap')).map(e => [e.getBoundingClientRect().left, e.getBoundingClientRect().width])")
        assert ov[0][0] != ov[1][0] and abs(ov[0][1] - ov[1][1]) < 2, f'overlapping events side by side: {ov}'
        h = pg.evaluate("document.querySelector('.wk-grid').getBoundingClientRect().height")
        assert h <= 596 - 160, f'tablet: the week grid fits on screen once scrolled to ({h})'
        pg.click('.wk-ev[title="Drums <b>x</b>"]')
        assert pg.evaluate("document.querySelector('.wk-sheet h3').textContent") == 'Drums <b>x</b>'
        assert pg.evaluate("document.querySelector('.wk-sheet .desc').textContent") == 'Line1\nLine 2 & more'
        assert 'Studio' in pg.evaluate("document.querySelector('.wk-sheet .loc').textContent")
        pg.keyboard.press('Escape'); assert pg.evaluate("document.getElementById('wk-overlay').hidden")
        pg.click('.wk-tab[data-i="1"]')
        assert pg.evaluate("[...document.querySelectorAll('.wk-ev')].map(e => e.title)") == ['Chess']
        n = len(worker.cal_q); pg.click('#wk-refresh')
        assert wait_until(pg, lambda: len(worker.cal_q) > n and worker.cal_q[-1].get('fresh') == '1'), '↻ must skip the cache'
        # Phone = agenda list, no grid
        pg2 = ctx.new_page(); pg2.set_viewport_size({'width': 411, 'height': 784}); pg2.on('pageerror', lambda e: errs.append(str(e)[:160]))
        pg2.goto(srv.base + 'notes.html')
        assert wait_until(pg2, lambda: pg2.evaluate("document.querySelectorAll('.wk-row').length") == 5), 'phone list'
        assert not pg2.query_selector('.wk-grid') and pg2.is_visible('#postits-area')
        assert 'doit-lcc' not in worker.keys('POST') and 'docs' not in worker.keys('POST'), 'viewing the week never saves'
        ctx.close()
        # Calendar not configured yet: a clear message, no error
        w2 = FakeWorker(); ctx2 = new_context(b, w2); pg3, errs3 = open_page(ctx2, 'notes.html')
        assert wait_until(pg3, lambda: 'not connected' in pg3.evaluate("document.getElementById('wk-body').innerText")), pg3.evaluate("document.getElementById('wk-body').innerText")
        err = lambda: pg3.evaluate("(e => e.hidden ? '' : e.textContent)(document.getElementById('wk-err'))")
        assert 'CAL_URL / CAL_TOKEN' in err(), err()
        # The exact reason and what to check, for each kind of failure; it clears once the calendar answers
        for st, body, want in [(502, 'Calendar: unauthorized', 'TOKEN written in the Apps Script'),
                               (502, 'Calendar: calendar not found', 'CALENDAR_ID'),
                               (502, 'Calendar: Apps Script answered a web page, not data (…)', 'access Anyone'),
                               (404, 'Not found', 'latest worker/widgets-sync.js'),
                               (500, '<b>boom</b>', 'HTTP 500: <b>boom</b>')]:
            w2.cal_err = (st, body); pg3.click('#wk-refresh')
            assert wait_until(pg3, lambda: want in err()), (st, body, err())
        assert not pg3.query_selector('#wk-err b'), 'error text must not be HTML'
        w2.cal_err = None; w2.cal = []; pg3.click('#wk-refresh')
        assert wait_until(pg3, lambda: err() == '' and 'Nothing planned' in pg3.evaluate("document.getElementById('wk-body').innerText")), err()
        assert not errs and not errs3, (errs, errs3)
        ctx2.close()

@test
def docs_videos_and_links(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    seen = []
    def oembed(route):                                                        # YouTube oEmbed (added after the catch-all → wins)
        seen.append(route.request.url)
        route.fulfill(status=200, body=json.dumps({'title': 'How <b>index</b> funds work', 'author_name': 'Money Channel'}), headers=JSONH)
    ctx.route('https://www.youtube.com/oembed**', oembed)
    pg, errs = open_page(ctx, 'notes.html'); wait_until(pg, lambda: 'docs' in worker.keys('GET')); pg.wait_for_timeout(200)
    pg.click('#tab-docs')
    ids = pg.evaluate("""['https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1', 'youtu.be/dQw4w9WgXcQ?si=x', 'https://m.youtube.com/shorts/dQw4w9WgXcQ',
                         'https://www.youtube.com/embed/dQw4w9WgXcQ', 'https://www.youtube.com/@chan', 'https://evil.com/watch?v=dQw4w9WgXcQ'].map(DOCS.ytId)""")
    assert ids == ['dQw4w9WgXcQ'] * 4 + [None, None], ids
    pg.click('#docs-add'); pg.fill('#docs-url', 'youtu.be/dQw4w9WgXcQ')            # type guessed, title + channel filled in
    assert wait_until(pg, lambda: pg.input_value('#docs-title') == 'How <b>index</b> funds work'), 'title not filled from oEmbed'
    assert pg.evaluate("DOCS.formType()") == 'video'
    pg.click('#docs-form .save')
    pg.click('#docs-add'); pg.fill('#docs-url', 'https://www.bogleheads.org/wiki/Three-fund_portfolio'); pg.fill('#docs-title', 'Three-fund')
    pg.click('#docs-form .save')                                              # any link → Link type with the site's favicon
    f = pg.evaluate('DOCS.files()')
    assert [(x['type'], x.get('by')) for x in f] == [('other', None), ('video', 'Money Channel')], f
    imgs = pg.evaluate("[...document.querySelectorAll('.file-main img')].map(i => i.getAttribute('src'))")
    assert any('bogleheads.org' in u and 'favicons' in u for u in imgs), imgs
    assert 'https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg' in imgs, imgs
    assert not pg.query_selector('.ftitle b'), 'video title must be escaped'
    assert 'Money Channel' in pg.evaluate("document.querySelectorAll('.fmeta')[1].textContent")
    pg.fill('#docs-search', 'money'); assert pg.evaluate("document.querySelectorAll('.file').length") == 1, 'search must include the channel'
    pg.fill('#docs-search', '')
    pg.click(f'[data-edit="{f[1]["id"]}"]'); pg.fill('#docs-title', 'My title'); pg.click('#docs-types [data-type="doc"]'); pg.click('#docs-form .save')
    assert 'by' not in pg.evaluate('DOCS.files()')[1], 'channel kept on a non-video'
    assert wait_until(pg, lambda: len((worker.posted('docs') or {}).get('files', [])) == 2, 6), 'not synced'
    assert not errs, errs
    ctx.close()

def periods_now():
    t = datetime.date.today(); mon = t - datetime.timedelta(days=t.weekday())
    return dict(today=t.isoformat(), week=mon.isoformat(), month=t.isoformat()[:7], year=t.isoformat()[:4])

def stats_text(pg, key): return pg.evaluate("id => document.getElementById(id).textContent", 'stats-' + key)

@test
def widgets_send_small_hub_summary(b):
    """Every widget's cloud save carries a `hub` object that fits Cloudflare's 1 KB metadata, without timestamps."""
    for f, w in widget_info().items():
        if not w['key'] or w['key'] == 'lukas-flow': continue      # LUKAS: only with live prices (own test)
        worker = FakeWorker(); ctx = new_context(b, worker)
        pg, errs = open_page(ctx, f)
        wait_until(pg, lambda: w['key'] in worker.keys('GET'))
        if f in SAVE_BY_CLICK: pg.click(SAVE_BY_CLICK[f])
        else: pg.evaluate('cloudSave()')
        assert wait_until(pg, lambda: w['key'] in worker.store, 6), f'{f}: no save'
        hub = worker.posted(w['key']).get('hub')
        assert isinstance(hub, dict), f'{f}: payload has no hub summary'
        size = len(json.dumps({'savedAt': '2026-10-20T10:00:00.000Z', 'hub': hub}, ensure_ascii=False, separators=(',', ':')).encode())
        assert size <= 1000, f'{f}: summary too big for KV metadata ({size} B)'
        assert not re.search(r'savedAt|updatedAt|exportedAt|"at"', json.dumps(hub)), f'{f}: timestamp inside hub breaks the unchanged-save check'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def hub_summary_values(b):
    P = periods_now()
    def saved(f, init, key, save='cloudSave()'):
        worker = FakeWorker(); ctx = new_context(b, worker); ctx.add_init_script(init)
        pg, errs = open_page(ctx, f); wait_until(pg, lambda: key in worker.keys('GET')); pg.wait_for_timeout(300)
        pg.evaluate(save)
        assert wait_until(pg, lambda: key in worker.store, 6), f'{f}: no save'
        assert not errs, f'{f}: {errs}'
        h = worker.posted(key)['hub']; ctx.close(); return h
    # Do it!: open items only, long text cut, everything escaped later by the Hub
    long = 'x' * 80
    h = saved('notes.html', "localStorage.setItem('doit_lcc_v1', JSON.stringify({postits:{today:{items:[{text:'A',done:false},{text:'B',done:true},{text:'%s',done:false}]},week:{items:[]},later:{items:[]}},notes:[]}));" % long, 'doit-lcc')
    assert h['nToday'] == 2 and h['today'][0] == 'A' and len(h['today'][1]) == 40 and h['week'] == [], h
    many = json.dumps([{'text': 'é' * 60 + str(i), 'done': False} for i in range(10)])
    h = saved('notes.html', "localStorage.setItem('doit_lcc_v1', JSON.stringify({postits:{today:{items:%s},week:{items:%s},later:{items:[]}},notes:[]}));" % (many, many), 'doit-lcc')
    assert len(json.dumps(h, ensure_ascii=False, separators=(',', ':')).encode()) <= 800 and h['nToday'] == 10, 'Do it! summary not trimmed to fit'
    # Xpenser: totals anchored to this week / month / year
    rows = [(P['today'], 10.5), (P['month'] + '-01', 100), (P['year'] + '-01-01', 1000), ('2001-01-01', 5)]
    data = {}
    for k, a in rows: data.setdefault(k, []).append({'amt': str(a)})   # dates may coincide (1st of the month / year)
    other_m = P['year'] + ('-02' if P['month'][5:] == '01' else '-01')
    cf = {P['month']: {'salary': 2000, 'partner': '500'}, other_m: {'salary': 1000, 'extra2': 50}, '2001-01': {'salary': 999}}
    h = saved('XPENSE_TRACKER.html', "localStorage.setItem('depenses_data_v1', %s); localStorage.setItem('depenses_cashflow_v1', %s);" % (json.dumps(json.dumps(data)), json.dumps(json.dumps(cf))), 'xpenser')
    assert (h['w'], h['m'], h['y'], h['mInc'], h['yInc']) == (P['week'], P['month'], P['year'], 2500, 3550), h
    assert h['mT'] == sum(a for k, a in rows if k.startswith(P['month'] + '-')) and h['yT'] == sum(a for k, a in rows if k.startswith(P['year'] + '-')), h
    # Workout: month count anchored, last session, best kcal
    h = saved('workout_dashboard.html', "localStorage.setItem('workout_insights_v3', JSON.stringify({sessions:[{d:'2026-01-02',dur:30,kcal:700},{d:'2026-03-04',dur:45,kcal:300}],monthly:[{month:'%s',sessions:7}],ts:Date.now()}));" % P['month'], 'workout')
    assert (h['m'], h['mN'], h['last'], h['dur'], h['best']) == (P['month'], 7, '2026-03-04', 45, 700), h
    # Kals: latest check-in week, last waist, trend weight; nothing for an empty state
    weeks = {'2026-01-05': {'w': {'2026-01-05': 80}, 'waist': 90}, '2026-01-12': {'w': {'2026-01-13': 80}, 'kcal': 2000}}
    h = saved('kals_track.html', "localStorage.setItem('kals_balance_v1', %s);" % json.dumps(json.dumps({'v': 2, 'settings': {}, 'weeks': weeks})), 'kalstrack')
    assert (h['wk'], h['wa'], h['tw'], h['v']) == ('2026-01-12', 90, 80, 'wait') and 'mt' not in h, h
    assert saved('kals_track.html', '', 'kalstrack') == {}, 'empty Kals must send an empty summary'

@test
def fire_sim_rules(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    ev = pg.evaluate
    near = lambda a, e, what: abs(a - e) < 1e-6 * max(1, abs(e)) or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
    def setup(extra, p2s, p2i, cols=()):
        ev("""([x, p2s, p2i, cols]) => { Object.assign(S, x); ensureAllP2();
              for (let a = S.startAge + 1; a <= 59; a++) { S['p2s_' + a] = p2s; S['p2i_' + a] = p2i; }
              COL_ENTRIES.forEach(e => { document.getElementById('cb-' + e.id).checked = cols.includes(e.id); }); draw(); }""", [extra, p2s, p2i, list(cols)])
    base = {'pea': 120, 'cto': 40, 'av': 20, 'liv': 30, 'cash': 25, 'salary': 3000, 'lock': 2, 'infl': 3,
            'partner1': 150, 'spend2': 1900, 'side2': 300, 'partner2': 100, 'spend3': 1700, 'side3': 0, 'partner3': 0, 'retraite': 900,
            'are2': 1500, 'areM': 12, 'areDelay': 0, 'pensionAge': 65, 'per': 0, 'pee': 0}
    # One engine: break-even search, summary and table agree
    setup(base, 1800, 400)
    r = ev("() => ({ shadow: shadowRun(0), last: simulate().lastsUntil, shown: document.getElementById('m-age').textContent })")
    assert r['shadow'] == r['last'] and r['shown'] == (str(r['last']) if r['last'] else 'Past 89'), r
    # Income grows with inflation like spending (amounts are in today's euros)
    rows = ev("() => allRows.map(x => ({ age: x.age, phase: x.phase, inflow: x.inflow, spend: x.spend, y: x.year - 1 }))")
    for x in rows:
        idx = 1.03 ** x['y']
        if x['phase'] == 2: near(x['inflow'], (400 + 150) * 12 * idx, f"P2 income at {x['age']}")
        if x['phase'] == 4: near(x['inflow'], (0 + 0 + 900) * 12 * idx, f"P4 income at {x['age']}")
    # Cash + Livrets run out while PEA/AV/CTO are locked: the lock is broken for what is missing
    # (flagged), spending is never dropped, and 'capital lasts' is the real depletion
    setup({**base, 'cash': 1, 'liv': 0, 'lock': 5, 'infl': 0}, 2500, 0)
    r = ev("""() => { const s = simulate(); return { last: s.lastsUntil, dep: s.depleteAge, early: s.earlyYears, sa: S.startAge,
             uncovered: s.rows.filter(x => x.shortfall > 0).map(x => x.total), shown: document.getElementById('m-short').textContent }; }""")
    assert r['early'] and r['early'][0]['age'] <= r['sa'] + 4 and r['shown'] != 'None', r
    assert r['last'] is None or r['last'] >= r['dep'] - 1, r
    assert all(t == 0 for t in r['uncovered']), f'spending left unpaid while capital remains: {r}'
    # Colombian assets are not locked: they pay before PEA/AV/CTO unlock
    setup({**base, 'cash': 0, 'liv': 0, 'lock': 10, 'infl': 0, 'cop1': 500}, 2500, 0, cols=('cop1',))
    srcs = ev("() => allRows[1].sources.map(s => s.label)")
    assert 'Fondo' in srcs and not ev("() => allRows[1].shortfall"), srcs
    # Withdrawal tax: gross-up so the net covers the need; tax = drawn × gain share × rate
    for rate in (0.186, 0.314):
        d = ev("r => drawFrom(1000, 10000, 4000, r)", rate)
        near(d['netReceived'], 1000, 'net covers the need'); near(d['taxPaid'], d['drawn'] * 0.6 * rate, 'tax on the gain share')
        near(d['newBasis'], 4000 - d['drawn'] * 0.4, 'basis reduced by the principal part')
    assert ev("() => [TAX.pea, TAX.cto, TAX.per, TAX.av, TAX.avYoung]") == [0.186, 0.314, 0.314, 0.18, 0.30], 'tax rates 2026'
    # Old saves load with identical results: ARE 6 × full + 6 × half, no latent gains, no PER, pension at 65
    m = ev("() => migrateState({ pea: 90, cto: 30, salary: 3000 })")
    assert (m['are2'], m['areM'], m['areDelay'], m['pea-basis'], m['cto-basis'], m['per'], m['pensionAge']) == (1500, 12, 0, 90, 30, 0, 65), m
    # ARE: month k of the entitlement is paid in month delay + k; months 1–6 at the first amount
    ev("() => Object.assign(S, { salary: 2700, are2: 2450, areM: 18, areDelay: 5 })")
    y0, y1, y2 = ev("() => [areInYear(0), areInYear(1), areInYear(2)]")
    assert (y0, y1, y2) == (6 * 2700 + 2450, 11 * 2450, 0), (y0, y1, y2)
    # Latent gains: only the share above what was paid in is taxed
    setup({**base, 'pea': 0, 'av': 0, 'liv': 0, 'cash': 0, 'lock': 0, 'infl': 0, 'cto': 100, 'cto-basis': 40, 'per': 0, 'salary': 0, 'are2': 0}, 2000, 0)
    r = ev("() => { const x = allRows[0]; return { tax: x.taxPaid, drawn: x.sources.reduce((t, s) => t + s.amount, 0), r: rateFor('cto', 0) }; }")
    near(r['tax'], r['drawn'] * (1 - 40 / (100 * (1 + r['r']) ** 0.5)) * 0.314, 'CTO tax on the gain share (drawn mid-year)')
    # PER: never drawn before the pension age, drawn after; phases follow the pension age
    setup({**base, 'pea': 0, 'cto': 0, 'av': 0, 'liv': 0, 'cash': 50, 'lock': 0, 'infl': 0, 'per': 100, 'pensionAge': 64, 'retraite': 500}, 2000, 0)
    rows = ev("() => allRows.map(x => ({ age: x.age, phase: x.phase, per: x.sources.some(s => s.label.startsWith('PER')), short: x.shortfall, inflow: x.inflow }))")
    assert not any(x['per'] for x in rows if x['age'] < 64) and any(x['per'] for x in rows if x['age'] >= 64), rows
    assert [x['phase'] for x in rows if x['age'] in (63, 64)] == [3, 4] and next(x for x in rows if x['age'] == 64)['inflow'] == 500 * 12 + 0, rows
    assert ev("() => simulate().lastsUntil") < 64, 'without accessible money before the pension age the plan must fail then, PER untouched'
    # Mid-year withdrawals: balance_end = (balance_start × √(1+r) − withdrawal) × √(1+r)
    zero = {k: 0 for k in ('pea', 'cto', 'av', 'cash', 'per', 'cop1', 'salary', 'are2', 'infl', 'lock', 'partner1')}
    setup({**base, **zero, 'liv': 100, 'liv-r': 4}, 1000, 0)
    near(ev("() => allRows[0].total"), (100000 * 1.04 ** 0.5 - 12000) * 1.04 ** 0.5, 'mid-year withdrawal')
    # Colombian assets in euros grow by (1 + COP return) / (1 + peso depreciation)
    setup({**base, **zero, 'liv': 0, 'cop1': 500, 'cop1-r': 5, 'cop-depr': 3, 'cop1-edo': 0}, 0, 0, cols=('cop1',))
    near(ev("() => allRows[0].total"), ev("() => 500e6 / COP_EUR") * 1.05 / 1.03, 'peso depreciation')
    # Edo's interest: fixed COP amount into the Fondo each year (mid-year, at the mid-year rate). Edo card on = he repays
    # at 'until': interest stops and the loan (flat) moves into the Fondo; off = never repaid: interest for the whole
    # horizon. Nothing Colombian counts when the Fondo is excluded
    calm = {**base, **zero, 'liv': 0, 'spend2': 0, 'spend3': 0, 'cop1': 100, 'cop1-r': 0, 'cop4': 30, 'cop4-r': 0,
            'cop1-edo': 600, 'startAge': 46, 'cop1-edo-age': 49}
    fondo = lambda: ev("() => simulate().hist.col.cop1.map(v => v === null ? null : v * 1000 * COP_EUR / 1e6)")   # COP millions
    edo   = lambda: ev("() => simulate().hist.col.cop4.map(v => v === null ? null : v * 1000 * COP_EUR / 1e6)")
    close = lambda a, e, what: abs(a - e) <= 0.5e3 * ev("COP_EUR") / 1e6 or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
    setup({**calm, 'cop-depr': 0}, 0, 0, cols=('cop1',))
    f = fondo()
    for y in range(20): close(f[y], 100 + 7.2 * (y + 1), f'Edo not repaid: interest every year, year {y}')
    setup({**calm, 'cop-depr': 3}, 0, 0, cols=('cop1',))
    near(ev("() => allRows[0].total"), ev("() => 107.2e6 / (COP_EUR * 1.03)"), 'Edo interest in euros at the mid-year rate')
    setup({**calm, 'cop-depr': 0}, 0, 0, cols=('cop1', 'cop4'))
    f, d = fondo(), edo()
    close(d[2], 30, 'Edo loan flat until repaid'); close(d[3], 0, 'Edo loan repaid at the until age')
    close(f[2], 121.6, 'Fondo before repayment'); close(f[3], 151.6, 'Edo loan moves into the Fondo')
    setup({**calm, 'cop-depr': 0}, 0, 0, cols=('cop4',))
    assert ev("() => simulate().hist.col.cop1[3]") is None, 'Fondo excluded: no interest anywhere'
    assert ev("() => simulate().hist.col.cop4[0]") is None and ev("() => simulate().initTotal") == ev("() => (S.pea+S.pee+S.av+S.cto+S.liv+S.cash+S.per)*1000"), 'Fondo excluded: the loan is not counted'
    # The Fondo card's 'in N years' boxes follow the same rules as the projection
    setup({**calm, 'cop1-r': 5, 'cop-depr': 0}, 0, 0, cols=('cop1', 'cop4'))
    close(ev("() => colCopAt('cop1', 10)"), fondo()[9], 'Fondo card projection = simulation')
    assert ev("() => [colCopAt('cop4', 3), colCopAt('cop4', 4)]") == [30, 0]
    setup({**calm, 'cop1-r': 5, 'cop-depr': 0}, 0, 0, cols=('cop1',))
    close(ev("() => colCopAt('cop1', 10)"), fondo()[9], 'Fondo card projection = simulation, Edo not repaid')
    m = ev("() => [migrateState({}), migrateState({ 'cop1-edo': 300, 'cop1-edo-age': 55, 'cop4-r': 2 })]")
    assert [m[0][k] for k in ('cop1-edo', 'cop1-edo-age', 'cop4-r')] == [450, 60, 0] and m[1]['cop4-r'] == 2 and m[1]['cop1-edo'] == 300, m
    assert '1,5%/month' in ev("() => (Object.assign(S, { cop4: 30, 'cop1-edo': 450 }), draw(true), document.getElementById('edo-note-fondo').textContent)")
    # 'PEA+AV+CTO at lock-lift' = their balance when the lock lifts: start of age startAge+lock (end of the year before)
    setup({**base, 'lock': 3}, 1800, 400)
    r = ev("() => { const s = simulate(), h = s.hist, y = S.lock - 1; return [s.atLock / 1000, h.pea[y] + h.av[y] + h.cto[y]]; }")
    assert abs(r[0] - r[1]) <= 2, r
    setup({**base, 'lock': 0}, 1800, 400)
    assert ev("() => simulate().atLock") == ev("() => (S.pea + S.av + S.cto) * 1000"), 'lock 0: balances at departure'
    assert not errs, errs
    ctx.close()

@test
def fire_pee_rules(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    ev = pg.evaluate
    near = lambda a, e, what: abs(a - e) < 1e-6 * max(1, abs(e)) or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
    def run(x):
        return ev("""x => { Object.assign(S, { per: 0, av: 0, cash: 0, salary: 0, are2: 0, partner1: 0, infl: 0 }, x); ensureAllP2();
                 for (let a = S.startAge + 1; a <= 59; a++) { S['p2s_' + a] = 2500; S['p2i_' + a] = 0; }
                 COL_ENTRIES.forEach(e => { document.getElementById('cb-' + e.id).checked = false; }); draw(true);
                 const s = simulate(); return s.rows.map((r, i) => ({ src: r.sources.map(q => q.label), tax: r.taxPaid, amt: r.sources,
                   pee: s.hist.pee[i], pea: s.hist.pea[i], cto: s.hist.cto[i], liv: s.hist.liv[i] })); }""", x)
    # Order after the lock: Livrets → CTO → PEE → PEA; PEA untouched while the PEE has money
    rows = run({'lock': 0, 'liv': 20, 'cto': 30, 'pee': 60, 'pea': 100})
    seq = [l for r in rows for l in r['src']]
    first = {k: seq.index(k) for k in ('Livrets', 'CTO', 'PEE', 'PEA')}
    assert first['Livrets'] < first['CTO'] < first['PEE'] < first['PEA'], seq[:12]
    for r in rows:
        if 'PEA' in r['src']: assert r['pee'] == 0 and 'CTO' not in r['src'][r['src'].index('PEA'):], r
    # During the lock the PEE pays (before the locked CTO), never flagged early
    rows = run({'lock': 5, 'liv': 0, 'cto': 30, 'pee': 60, 'pea': 100})
    assert rows[0]['src'] == ['PEE'] and not any('(early)' in l and l.startswith('PEE') for r in rows for l in r['src']), rows[:3]
    # Tax = PEA rule: 18.6 % on the gain share only (paid in 40 of a 100 balance, drawn mid-year)
    rows = run({'lock': 0, 'liv': 0, 'cto': 0, 'pee': 100, 'pee-basis': 40, 'pea': 0})
    g = ev("rateFor('pea', 0)"); drawn = rows[0]['amt'][0]['amount']
    near(rows[0]['tax'], drawn * (1 - 40 / (100 * (1 + g) ** 0.5)) * 0.186, 'PEE tax on the gain share')
    # Same equity return as the PEA (nothing drawn: balances grow alike)
    rows = run({'lock': 0, 'liv': 200, 'liv-r': 0, 'cto': 0, 'pee': 100, 'pea': 100})
    assert rows[0]['pee'] == rows[0]['pea'], rows[0]
    # Saves without the PEE load the default balance; PEE 0 adds nothing
    m = ev("() => migrateState({ pea: 90 })"); assert (m['pee'], m['pee-basis']) == (95, 60), m
    assert not errs, errs
    ctx.close()

@test
def fire_open_never_pushes_stale_copy(b):
    # Regression (Nov 2026): on open, an automatic save whose content differed from the last sync (a migrateState
    # upgrade, e.g. the PEE default) was queued as an unsent edit and pushed over newer cloud data.
    W = FakeWorker()
    lap, ph = new_context(b, W), new_context(b, W)
    def openp(ctx):
        pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(1200); return pg, errs
    pg, errs = openp(lap); pg.evaluate("S.pea = 100; draw(); cloudSave()"); pg.wait_for_timeout(600); assert not errs, errs; pg.close()
    pg, _ = openp(ph); assert pg.evaluate('S.pea') == 100; pg.close()
    # Laptop switches to the RCC tab and edits the PEA there (tabs save on every edit)
    pg, _ = openp(lap); pg.evaluate("switchScenTab(1); S.pea = 150; draw(); cloudSave()"); pg.wait_for_timeout(800); pg.close()
    assert W.posted('fire-sim')['S']['pea'] == 150
    # Phone's local copy now differs from its last sync without being an edit (as after an upgrade)
    pg, _ = openp(ph)
    pg.evaluate("() => { const k = LS_KEY, d = JSON.parse(localStorage.getItem(k)); delete d.S.pee; d.S.liv = 7; localStorage.setItem(k, JSON.stringify(d)); }")
    pg.close()
    pg, errs = openp(ph); pg.wait_for_timeout(800)
    assert pg.evaluate('[S.pea, activeScenario, scenarios[1].snap.S.pea, scenarios[0].snap.S.pea]') == [150, 1, 150, 100], 'phone must show the laptop edit in its tab'
    assert W.posted('fire-sim')['S']['pea'] == 150, 'opening the phone must not overwrite the cloud'
    assert not errs, errs; pg.close()
    pg, _ = openp(lap); assert pg.evaluate('S.pea') == 150; pg.close()
    # An edit made while the cloud is unreachable at open is kept and uploaded once back online
    W.offline = True
    pg, _ = open_page(ph, 'FIRE_SIM.html'); pg.wait_for_timeout(400)
    pg.evaluate("S.pea = 175; draw()"); wait_until(pg, lambda: pg.evaluate("cloudReady"), 20)
    assert W.posted('fire-sim')['S']['pea'] == 150
    W.offline = False; pg.evaluate("LifeSync.flushPending()"); wait_until(pg, lambda: W.posted('fire-sim')['S']['pea'] == 175, 10)
    pg.close(); lap.close(); ph.close()

@test
def fire_tabs_are_independent(b):
    # Tabs Today / RCC / RC (Dec 2026): one click switches, each tab keeps its own values, nothing to save by hand
    W = FakeWorker()
    with Server() as srv:
        ctx = new_context(b, W)
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); wait_until(pg, lambda: pg.evaluate('cloudReady')); pg.wait_for_timeout(200)
        ev = pg.evaluate
        assert ev("scenarios.map(s => s.name)") == ['Today', 'RCC', 'RC'] and ev('activeScenario') == 0
        ev("S.pea = 111; S.p2s_50 = 2000; document.getElementById('cb-cop1').checked = false; draw()")
        pg.click('#scen-tab-1'); pg.wait_for_timeout(100)
        assert ev('activeScenario') == 1 and ev("document.getElementById('scen-tab-1').classList.contains('active')")
        ev("S.pea = 122; S.startAge = 50; S.p2s_50 = 2500; document.getElementById('cb-cop1').checked = true; draw()")
        pg.click('#scen-tab-2'); pg.wait_for_timeout(100)
        ev("S.pea = 133; draw()")
        pg.click('#scen-tab-0'); pg.wait_for_timeout(100)
        r = ev("[S.pea, S.startAge, S.p2s_50, document.getElementById('cb-cop1').checked]")
        assert r == [111, 46, 2000, False], f'Today tab changed by the other tabs: {r}'
        pg.click('#scen-tab-1'); pg.wait_for_timeout(100)
        r = ev("[S.pea, S.startAge, S.p2s_50, document.getElementById('cb-cop1').checked, document.getElementById('ph1-label').textContent]")
        assert r[:4] == [122, 50, 2500, True] and '50' in r[4], f'RCC tab not restored: {r}'
        ev("cloudSave()"); wait_until(pg, lambda: (W.posted('fire-sim') or {}).get('activeScenario') == 1, 6)
        d = W.posted('fire-sim')
        assert [t['snap']['S']['pea'] for t in d['scenarios']] == [111, 122, 133] and d['tabs'] == 1, d['scenarios']
        assert d['hub']['scen'] == 'RCC' and d['S']['pea'] == 122, 'Hub must show the last active tab'
        assert not errs, errs
        pg.close()
        # Reopen: last active tab and every tab's values come back
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); wait_until(pg, lambda: pg.evaluate('cloudReady')); pg.wait_for_timeout(200)
        assert pg.evaluate("[activeScenario, S.pea, scenarios[0].snap.S.pea, scenarios[2].snap.S.pea]") == [1, 122, 111, 133]
        assert not errs, errs
        ctx.close()
    # Pre-tabs saves: Today's values go into all three tabs (on-screen values when Today was active)
    def opened(saved):
        ctx = new_context(b, FakeWorker())
        ctx.add_init_script("localStorage.setItem('fire-sim-v1', %s);" % json.dumps(json.dumps(saved)))
        pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
        r = pg.evaluate("[activeScenario, S.pea, ...scenarios.map(s => s.snap.S.pea), ...scenarios.map(s => s.name)]")
        assert not errs, errs; ctx.close(); return r
    old = [{'name': 'Today', 'snap': {'S': {'pea': 90}}, 'meta': 'x'}, {'name': 'RCC', 'snap': {'S': {'pea': 50}}, 'meta': 'y'}, None]
    assert opened({'S': {'pea': 70}, 'scenarios': old, 'activeScenario': 1}) == [0, 90, 90, 90, 90, 'Today', 'RCC', 'RC']
    assert opened({'S': {'pea': 70}, 'scenarios': old, 'activeScenario': 0}) == [0, 70, 70, 70, 70, 'Today', 'RCC', 'RC']
    # A tabs save re-saved by a page still on the old code (no `tabs` flag, no `meta`) keeps its tabs
    tabs = [{'name': n, 'snap': {'S': {'pea': v}}} for n, v in (('Today', 1), ('RCC', 2), ('RC', 3))]
    assert opened({'S': {'pea': 3}, 'scenarios': tabs, 'activeScenario': 2})[:5] == [2, 3, 1, 2, 3]

@test
def fire_monte_carlo(b):
    # Monte Carlo (Dec 2026): 1.000 futures through the same simulate(), random yearly returns, fixed seed
    with Server() as srv:
        ctx = new_context(b, FakeWorker())
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); wait_until(pg, lambda: pg.evaluate('cloudReady')); pg.wait_for_timeout(200)
        ev = pg.evaluate
        ev("Object.assign(S, {pea:120, cto:60, liv:30, cash:20, startAge:48, spend2:2100, cop1:200, 'cop1-r':6, 'cop-depr':2}); document.getElementById('cb-cop1').checked = true; draw(true)")
        # Neutral shocks = the fixed-return projection, rule for rule
        neutral = "{ eq: Array(HORIZON).fill(1), av: Array(HORIZON).fill(1), fondo: Array(HORIZON).fill(1), fx: Array(HORIZON).fill(1), infl: Array(HORIZON).fill(0) }"
        same = ev(f"""(() => {{ const a = simulate(null, {neutral}), b = simulate();
            const close = (x, y) => Math.abs(x - y) <= 1e-6 * Math.max(1, Math.abs(y));
            return a.lastsUntil === b.lastsUntil && a.earlyYears.length === b.earlyYears.length
                && a.rows.every((r, i) => close(r.total, b.rows[i].total) && close(r.spend, b.rows[i].spend) && close(r.taxPaid, b.rows[i].taxPaid)); }})()""")
        assert same, 'neutral shocks must match the projection'
        # No volatility: every future is the fixed-return one
        ev("['eq','av','fondo','fx','infl'].forEach(k => S['mc-' + k] = 0)")
        m = ev("runMonteCarlo()"); det = ev("simulate().lastsUntil")
        exp = 1 if det is None or det > m['target'] else 0
        assert m['success'] == exp and m['p50'] == m['p10'] and (det is None or m['p50'] == det), (m, det)
        # Shocks move the result the right way (stocks, Fondo, peso, inflation)
        late = lambda sh: ev(f"(() => {{ const sh = {neutral}; {sh}; const l = simulate(null, sh).lastsUntil; return l === null ? 999 : l; }})()")
        base = late('')
        assert late("sh.eq = sh.eq.map(() => 0.85)") < base < late("sh.eq = sh.eq.map(() => 1.1)"), 'stock shocks'
        assert late("sh.infl = sh.infl.map(() => 0.02)") < base, 'higher inflation must shorten the money'
        fondo = lambda sh: ev(f"(() => {{ const sh = {neutral}; {sh}; return simulate(null, sh).hist.col.cop1[5]; }})()")
        assert fondo("sh.fondo = sh.fondo.map(() => 0.9)") < fondo('') < fondo("sh.fondo = sh.fondo.map(() => 1.1)"), 'Fondo shocks'
        assert fondo("sh.fx = sh.fx.map(() => 1.1)") < fondo(''), 'a weaker peso lowers the Fondo in euros'
        # Real volatility: a spread, same seed = same result, success follows the target age
        ev("Object.assign(S, {'mc-eq':16, 'mc-av':4, 'mc-fondo':8, 'mc-fx':10, 'mc-infl':1, 'mc-target':80})")
        a, a2 = ev("runMonteCarlo()"), ev("runMonteCarlo()")
        assert a == a2 and a['p10'] < a['p50'] and 0 < a['success'] < 1, a
        assert ev("(S['mc-target'] = 70, runMonteCarlo().success)") >= a['success'] >= ev("(S['mc-target'] = 89, runMonteCarlo().success)")
        # Settings and figures are both per tab (owner, 2026-12-23; settings were shared before)
        other = ev("scenarios[1].snap.S['mc-target']")
        ev("S['mc-target'] = 75; S.pea = 111; draw(true)")
        pg.click('#scen-tab-1'); pg.wait_for_timeout(100)
        assert ev("[S['mc-target'], S['mc-eq'], S.pea !== 111]") == [other, 16, True] and other != 75, 'nothing crosses tabs'
        ev("step('mc-eq', 2)"); pg.click('#scen-tab-0'); pg.wait_for_timeout(100)
        assert ev("[S['mc-target'], S['mc-eq'], S.pea]") == [75, 16, 111]
        assert ev("scenarios.map(t => t.snap.S['mc-eq'])") == [16, 18, 16]
        # Panel shows the result
        assert wait_until(pg, lambda: '%' in (ev("document.getElementById('mc-success')?.textContent") or ''))
        assert ev("migrateState({})['mc-target']") == 80
        assert not errs, errs
        ctx.close()

@test
def fire_apartment_live_in(b):
    # Apartment (Dec 2026), per tab: Excluded / Sell (switch, capital as before) / Live in it (not capital; from the
    # move-in age the monthly spending drops by rent − costs, in today's euros, growing with inflation)
    with Server() as srv:
        ctx = new_context(b, FakeWorker())
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); wait_until(pg, lambda: pg.evaluate('cloudReady')); pg.wait_for_timeout(200)
        ev = pg.evaluate
        ev("Object.assign(S, {pea:150, cto:60, liv:30, cash:20, startAge:46, infl:2, spend2:2000, spend3:1800, 'cop3-age':55, 'cop3-rent':700, 'cop3-cost':500}); draw(true)")
        ev("if (document.getElementById('col-body').classList.contains('hidden')) toggleSection('col')")
        pg.click('#apt-m0'); off = ev("simulate()")
        pg.click('#apt-m2')
        assert ev("[S['cop3-live'], document.getElementById('cb-cop3').checked, document.getElementById('apt-live').hidden]") == [1, False, False]
        live = ev("simulate()"); save = ev("700 - 500e3 / COP_EUR")
        for r0, r1 in zip(off['rows'], live['rows']):
            y = r0['year'] - 1
            exp = 0 if r0['age'] < 55 else min(save * 12 * 1.02 ** y, r0['spend'])
            assert abs((r0['spend'] - r1['spend']) - exp) < 0.01, (r0['age'], r0['spend'], r1['spend'], exp)
            assert r1['home'] == (r0['age'] >= 55)
        assert live['rows'][0]['initTotal'] == off['rows'][0]['initTotal'], 'living in it: the apartment is not capital'
        assert (live['lastsUntil'] or 999) >= (off['lastsUntil'] or 999)
        # Spending sections show it in the phase of the move-in age (display only), with the effective spend
        note = lambda ph: ev(f"document.getElementById('apt-note-{ph}').textContent")
        ev("Object.assign(S, {'cop3-age': 62, pensionAge: 64}); draw(true)")
        n3, n4, eff = note('ph3'), note('ph4'), ev("fmt(Math.max(0, S.spend2 - aptSaveAt(62)))")
        assert n3.startswith('🏠') and 'from 62' in n3 and f'effective €{eff}' in n3, n3
        assert 'since 62' in n4 and '🏠' in ev("document.getElementById('mg-ph4-sum').textContent"), n4
        assert 'from 62' not in ev("document.getElementById('ph2-container').textContent")
        ev("S['cop3-age'] = 55; draw(true)")
        assert 'from 55' in ev("document.getElementById('ph2-container').textContent") and 'since 55' in note('ph3')
        ev("S['cop3-age'] = 70; draw(true)")
        assert note('ph3') == '' and 'from 70' in note('ph4')
        ev("S['cop3-age'] = 55; draw(true)")
        # Sell = the switch: capital (counted when the Fondo is included, it goes into it at the sale age), no saving
        ev("document.getElementById('cb-cop1').checked = true"); pg.click('#apt-m1')
        assert ev("document.getElementById('apt-note-ph3').textContent + document.getElementById('apt-note-ph4').textContent") == ''
        sell = ev("simulate()")
        assert ev("[S['cop3-live'], document.getElementById('cb-cop3').checked]") == [0, True]
        assert sell['rows'][0]['initTotal'] - off['rows'][0]['initTotal'] > ev("S.cop3 * 1e6 / COP_EUR") - 1 and not any(r['home'] for r in sell['rows'])
        ev("document.getElementById('cb-cop1').checked = false; draw(true)")
        # Per tab: Today = Live in it, RCC = Sell
        pg.click('#apt-m2'); pg.click('#scen-tab-1'); pg.click('#apt-m1'); pg.click('#scen-tab-0')
        assert ev("[S['cop3-live'], document.getElementById('cb-cop3').checked]") == [1, False]
        pg.click('#scen-tab-1')
        assert ev("[S['cop3-live'], document.getElementById('cb-cop3').checked]") == [0, True]
        assert '🏠' in ev("(switchScenTab(0), document.getElementById('table-body')?.innerHTML || document.body.innerHTML)")
        assert ev("migrateState({})['cop3-live']") == 0
        assert not errs, errs
        ctx.close()

@test
def fire_fondo_feeds(b):
    # Dec 2026: Edo's loan, the apartment sale and the herencia move into the Fondo at their age when the Fondo and
    # the asset are ticked (counted, not spendable before); with the Fondo excluded nothing Colombian is counted
    with Server() as srv:
        ctx = new_context(b, FakeWorker())
        pg, errs = open_page(ctx, srv.base + 'FIRE_SIM.html'); wait_until(pg, lambda: pg.evaluate('cloudReady')); pg.wait_for_timeout(200)
        ev = pg.evaluate
        tick = lambda *ids: ev("(ids => { ['cop1','cop2','cop4'].forEach(i => document.getElementById('cb-' + i).checked = ids.includes(i)); setAptMode(ids.includes('cop3') ? 1 : 0); })(%s)" % json.dumps(list(ids)))
        cop = lambda id: ev("id => simulate().hist.col[id].map(v => v === null ? null : v * 1000 * COP_EUR / 1e6)", id)   # COP millions
        close = lambda a, e, what: abs(a - e) <= 0.5e3 * ev("COP_EUR") / 1e6 or (_ for _ in ()).throw(AssertionError(f'{what}: {a} ≠ {e}'))
        # Transfers: no returns, no peso move, plenty of cash so nothing Colombian is spent
        ev("""Object.assign(S, {startAge:46, cash:3000, 'cop-depr':0, cop1:100, 'cop1-r':0, 'cop1-edo':0, cop2:300, 'cop2-r':0, 'cop2-age':50,
               cop3:150, 'cop3-r':0, 'cop3-sell-age':52, cop4:30, 'cop4-r':0, 'cop1-edo-age':54})""")
        tick('cop1', 'cop2', 'cop3', 'cop4')
        f, h, a, e = cop('cop1'), cop('cop2'), cop('cop3'), cop('cop4')
        for y in range(12):
            age = 46 + y
            close(f[y], 100 + 300 * (age >= 50) + 150 * (age >= 52) + 30 * (age >= 54), f'Fondo at {age}')
        close(h[3], 300, 'herencia before 50'); close(h[4], 0, 'herencia moved at 50')
        close(a[5], 150, 'apartment before 52'); close(a[6], 0, 'apartment sold at 52')
        close(e[8], 0, 'Edo repaid at 54')
        # Card boxes follow the same rules; the Fondo card lists what is coming in
        ev("Object.assign(S, {'cop1-r':5, 'cop2-r':3}); draw(true)")
        close(ev("colCopAt('cop1', 10)"), cop('cop1')[9], 'Fondo card = simulation')
        assert ev("colCopAt('cop2', 5)") == 0 and ev("colCopAt('cop2', 4)") > 300
        txt = ev("document.getElementById('fondo-in').textContent")
        assert all(w in txt for w in ('Herencia at 50', 'Apartment at 52', 'Edo at 54')), txt
        # Fondo excluded: nothing Colombian is counted (warning on the card, no list on the Fondo card)
        tick('cop2', 'cop3', 'cop4'); ev("draw(true)")
        assert ev("document.getElementById('feed-note-cop2').classList.contains('warn')") and ev("document.getElementById('fondo-in').textContent") == ''
        assert ev("(() => { const h = simulate().hist.col; return [h.cop2[0], h.cop3[0], h.cop4[0]]; })()") == [None, None, None]
        assert ev("simulate().initTotal") == ev("(S.pea+S.pee+S.av+S.cto+S.liv+S.cash+S.per)*1000")
        assert ev("[hubSummary().co, document.getElementById('col-badge-header').textContent]") == [0, '0 / 4 in totals']
        assert ev("colCopAt('cop2', 10)") > 300, 'the card still shows the asset itself'
        # Pending money is not spendable: short on cash, the herencia only helps from its age when it feeds the Fondo
        ev("Object.assign(S, {cash:0, liv:0, pea:0, cto:0, av:0, pee:0, per:0, cop1:10, 'cop2-age':60, spend2:2500, spend3:2500}); draw(true)")
        tick('cop1', 'cop2'); on = ev("simulate().lastsUntil")
        tick('cop1'); off = ev("simulate().lastsUntil")
        assert on is not None and off is not None and on <= 60 and on == off, (on, off)   # it arrives too late to help
        # Only the Fondo is ever drawn: Edo, apartment and herencia only feed it
        tick('cop1', 'cop2', 'cop3', 'cop4'); ev("Object.assign(S, {cop1:10, 'cop2-age':50, 'cop3-sell-age':50, 'cop1-edo-age':50})")
        labels = ev("[...new Set(simulate().rows.flatMap(r => r.sources.map(s => s.label)))]")
        assert 'Fondo' in labels and not any(l in labels for l in ('Edo', 'Apartment', 'Herencia')), labels
        # UI: Sell shows its age; Edo's age is on the Edo card; migration
        ev("setAptMode(1)")
        assert ev("[document.getElementById('apt-sell').hidden, !!document.querySelector('#card-cop4 #cop1-edo-age-v')]") == [False, True]
        m = ev("migrateState({})")
        assert m['cop2-age'] == 60 and m['cop3-sell-age'] == 60
        assert not errs, errs
        ctx.close()

@test
def fire_draw_ages(b):
    # Each account shows the age it is first drawn and the age it is first empty, from the table's own sources
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(400)
    ev = pg.evaluate
    keys = {'bk-cash': 'cash', 'bk-liv': 'liv', 'bk-cto': 'cto', 'bk-pee': 'pee', 'bk-pea': 'pea', 'bk-av': 'av', 'bk-per': 'per', 'bk-col1': 'cop1'}
    def check(setup):
        ev(setup)
        r = ev("""(() => { const s = simulate(); return { rows: s.rows.map(x => [x.age, x.sources.map(o => [o.cls, o.label])]),
                    hist: s.hist, txt: Object.fromEntries(['cash','liv','cto','pee','pea','av','per','cop1'].map(k => [k, document.getElementById('da-' + k).textContent])) }; })()""")
        sa = r['rows'][0][0]
        for cls, k in keys.items():
            drawn = [age for age, src in r['rows'] if any(c == cls for c, _ in src)]
            h = r['hist']['col']['cop1'] if k == 'cop1' else r['hist'][k]
            txt = r['txt'][k]
            if not drawn:
                assert txt == '' or txt.startswith('Not drawn'), (k, txt); continue
            empty = next((a for a in drawn if not (h[a - sa] or 0) > 0), None)
            if empty is None: assert f'€{h[drawn[-1] - sa]}K left' in txt.replace('\u202f', ''), (k, txt)
            elif empty == drawn[0]: assert f'emptied at {empty}' in txt, (k, txt)
            else: assert f'from {drawn[0]} · empty at {empty}' in txt, (k, txt)
            early = [age for age, src in r['rows'] if any(c == cls and l.endswith('(early)') for c, l in src)]
            assert ('🔒 early' in txt) == bool(early), (k, txt, early)
        return r['txt']
    check("Object.assign(S, {spend2: 2200, spend3: 2200, per: 40}); for (let a = 47; a < 60; a++) S['p2s_'+a] = 2200; document.getElementById('cb-cop1').checked = true; draw(true)")
    t = check("Object.assign(S, {cash: 5, liv: 5, pee: 0, cop1: 20, lock: 6}); draw(true)")
    assert '🔒 early' in t['pea'] and 'after that only what flows in' in t['cop1'], t   # Edo's interest keeps coming
    t = check("Object.assign(S, {cash: 30, liv: 37, pee: 95, spend2: 1500, spend3: 1500}); for (let a = 47; a < 60; a++) S['p2s_'+a] = 1500; draw(true)")
    assert t['cop1'].startswith('Not drawn') and 'left at' in t['per'], t
    ev("document.getElementById('cb-cop1').checked = false; draw(true)")
    assert ev("document.getElementById('da-cop1').textContent") == '', 'Fondo excluded: no line'
    assert not errs, errs
    ctx.close()

@test
def fire_phase_capital(b):
    # Each phase header shows the table's 'Total capital' when the phase starts (future €) and in today's euros
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(400)
    ev = pg.evaluate
    ev("Object.assign(S, {startAge:47, pensionAge:67, infl:2, pea:150, cto:60, liv:30, cash:20, spend2:1800, spend3:1800}); draw(true)")
    txt = lambda ph: ev(f"document.getElementById('cap-{ph}').textContent")
    exp = lambda age: ev(f"""(() => {{ const y = {age} - S.startAge, v = y === 0 ? allRows[0].initTotal : allRows[y-1].total;
        return [fmtK(v), fmtK(v / Math.pow(1 + S.infl/100, y))]; }})()""")
    assert txt('ph1') == f"💰 {exp(47)[0]} at start", txt('ph1')
    for ph, age in (('ph2', 48), ('ph3', 60), ('ph4', 67)):
        v, today = exp(age)
        assert txt(ph) == f"💰 {v} at start (≈ {today} today)", (ph, txt(ph), v, today)
    assert ev("allRows[59 - 47].age") == 59
    ev("S.pensionAge = 60; draw(true)")
    assert txt('ph3') == '' and txt('ph4').startswith('💰')
    ev("Object.assign(S, {pensionAge:67, spend2:9000, spend3:9000}); draw(true)")
    l = ev("simulate().lastsUntil")
    assert l is not None and l <= 67 and txt('ph4') == f"💰 €0 · ran out at {l}", (l, txt('ph4'))
    assert ev("document.getElementById('ph1-label').textContent").startswith('Phase 1')
    assert not errs, errs
    ctx.close()

@test
def fire_type_and_hold(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(600)
    def typ(key, text, finish='Enter'):
        pg.click('#' + key + '-v'); pg.wait_for_selector('#' + key + '-v input')
        pg.fill('#' + key + '-v input', text); pg.keyboard.press(finish); pg.wait_for_timeout(100)
        return pg.evaluate(f"S['{key}']")
    for t, v in (('1,75', 1.75), ('2.450', 2450), ('2 450 €', 2450), ('−3%', -3), ('1.75', 1.75)):
        got = pg.evaluate("t => parseTyped(t)", t); assert got == v, (t, got)
    assert pg.evaluate("Number.isNaN(parseTyped('abc'))")
    assert typ('pea', '137') == 137
    assert typ('infl', '2,4') == 2.4                      # comma decimal, 0.25 grid not forced
    assert typ('spend3', '2.150') == 2150                 # European thousands
    hi = pg.evaluate("LIM.pea[1]"); got = typ("pea", "999999"); assert got == hi, (got, hi, pg.evaluate("S.pea"))   # clamped to the limit
    assert typ('lock', '2,6') == 3                        # integer step → whole number
    before = pg.evaluate("S.pea"); assert typ('pea', '12', 'Escape') == before   # Esc cancels
    assert typ('pea', 'abc') == before                    # junk is ignored
    assert pg.evaluate("document.getElementById('pea-v').textContent") == pg.evaluate("fmtLabel('pea', S.pea)")
    # Tab saves and opens the next value
    typ('pea', '120', 'Tab'); assert pg.evaluate("S.pea") == 120
    assert pg.evaluate("!!document.querySelector('#pea-basis-v input')"); pg.keyboard.press('Escape')
    # The edit is saved like a stepper edit
    assert json.loads(pg.evaluate("localStorage.getItem(LS_KEY)"))['S']['pea'] == 120
    # Press and hold: repeats, and the release adds no extra step
    pg.evaluate("S.pea = 100; draw(true)")
    btn = pg.locator("#pea-v + button"); box = btn.bounding_box()
    pg.mouse.move(box['x'] + 5, box['y'] + 5); pg.mouse.down(); pg.wait_for_timeout(950); pg.mouse.up(); pg.wait_for_timeout(250)
    held = pg.evaluate("S.pea"); assert held >= 115, held
    pg.wait_for_timeout(300); assert pg.evaluate("S.pea") == held, 'repeat must stop on release'
    pg.click("#pea-v + button"); assert pg.evaluate("S.pea") == held + 5, 'a plain tap is one step'
    # Desktop: nothing collapsed, group headers inert
    pg.evaluate("mgToggle('lock')")
    assert pg.evaluate("document.querySelectorAll('.mg.m-closed').length") == 0
    assert pg.is_visible('#lock-v') and pg.is_visible('#fr-body')
    assert not errs, errs; ctx.close()
    # Phone: groups start closed with their value, one open at a time
    ctx = new_context(b, FakeWorker()); pg = ctx.new_page(); errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.set_viewport_size({'width': 411, 'height': 784}); pg.goto('file://' + os.path.join(ROOT, 'FIRE_SIM.html')); pg.wait_for_timeout(600)
    assert not pg.is_visible('#lock-v') and not pg.is_visible('#fr-body')
    assert pg.text_content('#mg-lock-sum') == pg.evaluate("fmtLabel('lock', S.lock)")
    pg.click('#mg-lock .mg-head'); assert pg.is_visible('#lock-v')
    pg.click('#mg-ph4 .mg-head'); assert pg.is_visible('#spend3-v') and not pg.is_visible('#lock-v')
    pg.click('.fr-header'); assert pg.is_visible('#pea-v') and not pg.is_visible('#spend3-v')
    note = pg.locator('#fr-body .m-note').first; assert not note.is_visible()
    pg.locator('#fr-body .m-info').first.click(); assert note.is_visible()
    assert typ('pea', '88') == 88
    assert not errs, errs; ctx.close()

@test
def fire_typing_survives_redraw(b):
    # Regression (Dec 2026): cloud data (or the live rate) arriving while a Phase 2 value was half typed saved the
    # half ("21" → clamped to 500) and uploaded it. The text must stay open, unsaved, until the owner finishes.
    W = FakeWorker(); W.store['fire-sim'] = json.dumps({'S': {'pea': 111, 'p2s_50': 1950, 'p2i_50': 200}, 'colChecks': {}, 'scenarios': [], 'activeScenario': 0})
    ctx = new_context(b, W); hold = []
    ctx.route('**/' + WORKER_HOST + '/data/fire-sim', lambda r: hold.append(r) if r.request.method == 'GET' and not W.offline else W.handle(r))
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); assert wait_until(pg, lambda: hold); pg.wait_for_timeout(300)
    pg.evaluate("togglePh2()"); pg.click('#p2s_50-v'); pg.keyboard.type('21')
    before = pg.evaluate("S.p2s_50"); W.handle(hold[0])
    assert wait_until(pg, lambda: pg.evaluate("S.pea") == 111), 'cloud data not loaded'
    assert pg.evaluate("S.p2s_50") == 1950 != before, 'half-typed value was saved'
    assert pg.evaluate("document.activeElement.value") == '21', 'text being typed was lost'
    pg.keyboard.type('00'); pg.keyboard.press('Enter'); pg.wait_for_timeout(100)
    assert pg.evaluate("[S.p2s_50, document.getElementById('p2s_50-v').textContent]") == [2100, '2.100']
    assert wait_until(pg, lambda: W.posted('fire-sim')['S']['p2s_50'] == 2100, 8) and W.posted('fire-sim')['S']['pea'] == 111
    # Same in the return-by-period rows; Esc after a redraw still cancels
    pg.evaluate("toggleRet('pea')"); pg.click('#pea-r2-v'); pg.keyboard.type('7'); pg.evaluate("draw(true)")
    assert pg.evaluate("document.activeElement.value") == '7' and pg.evaluate("S['pea-r2']") == 5
    pg.keyboard.press('Escape'); assert pg.evaluate("[S['pea-r2'], document.getElementById('pea-r2-v').textContent]") == [5, '5%']
    assert not errs, errs; ctx.close()

@test
def fire_display_rules(b):
    ctx = new_context(b, FakeWorker())
    ctx.add_init_script("localStorage.setItem('fire-sim-cop-eur-rate', JSON.stringify({ rate: 4300, savedAt: '2026-12-20T10:00:00Z' }));")
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); ev = pg.evaluate
    # The last rate kept on the device is used without waiting for the live one (mock answers without a rate)
    assert ev("COP_EUR") == 4300 and '4.300' in ev("document.getElementById('cop-rate-display').textContent")
    # A typed value over / under the limit is cut with a message, never silently
    ev("setTyped('cash', LIM.cash[1] + 50, 5)"); toast = ev("document.getElementById('save-toast').textContent")
    assert ev("S.cash === LIM.cash[1]") and toast.startswith('Maximum is'), toast
    ev("setTyped('cash', 30, 5)"); assert ev("document.getElementById('save-toast').textContent").startswith('Saved')
    # Ages after the last simulated one are never claimed (Monte Carlo and break-even)
    ev("Object.assign(S, { startAge: 46, 'mc-target': 95 }); draw(true); renderMonteCarlo(runMonteCarlo())")
    end = ev("S.startAge + HORIZON - 1"); mc = ev("document.getElementById('mc-results').textContent")
    assert f'Success to age {end}' in mc and '95' not in mc.split('%')[0], mc
    ages = ev("[...document.querySelectorAll('#be-results .be-result-age')].map(e => parseInt(e.textContent.replace('Age ', '')))")
    assert max(ages) <= end and ages[:3] == [75, 80, 85], ages
    # 'Capital lasts' is as pessimistic as the worse of fixed returns and Monte Carlo; the % is next to it
    ev("S['mc-target'] = 80; draw(true)")
    paint = lambda last, ok: ev("([l, s]) => { lastsAge = l; mcLast = { success: s, target: 80, end: 89 }; paintLasts(); return ['sh-age', 'm-age'].map(i => document.getElementById(i).style.color); }", [last, ok])
    g, w, d = ('var(--color-text-%s)' % c for c in ('success', 'warning', 'danger'))
    assert paint(85, .9) == [g, g] and paint(85, .55) == [d, d] and paint(75, .9) == [w, w] and paint(65, .9) == [d, d] and paint(None, .75) == [w, w]
    assert '75%' in ev("document.getElementById('sh-age').textContent")
    # Table tabs follow the pension age; a negative return shows its sign; European numbers
    ev("S.pensionAge = 65; for (let i = 1; i <= RET_N; i++) { S['pea-r'+i] = -3; S['cto-r'+i] = -3; } S['liv-r'] = 1.75; S.liv = S.av = S.per = 0; draw(true)")
    assert ev("['tab-p3', 'tab-p4'].map(i => document.getElementById(i).textContent)") == ['Phase 3 (60–64)', 'Phase 4 (65+)']
    assert ev("document.getElementById('m-passive').textContent").startswith('−€')
    assert ev("[fmt(1024), fmtLabel('liv-r', 1.75), fmtLabel('pea-r1', -2.5)]") == ['1.024', '1,75%', '−2,5%']
    assert not errs, errs; ctx.close()
    # Phone: nothing in the break-even panel sticks out
    ctx = new_context(b, FakeWorker()); pg = ctx.new_page(); pg.set_viewport_size({'width': 411, 'height': 784})
    pg.goto('file://' + os.path.join(ROOT, 'FIRE_SIM.html')); pg.wait_for_timeout(500)
    assert pg.evaluate("[...document.querySelectorAll('#be-results .be-result-card')].every(c => c.getBoundingClientRect().right <= document.querySelector('.be-panel').getBoundingClientRect().right)")
    ctx.close()

@test
def fire_works_without_chart_library(b):
    ctx = new_context(b, FakeWorker()); ctx.route('**/cdnjs.cloudflare.com/**', lambda r: r.abort())
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    pg.evaluate("S.pea = 100; step('pea', 5)")
    assert json.loads(pg.evaluate("localStorage.getItem(LS_KEY)"))['S']['pea'] == 105, 'edit not saved without Chart.js'
    assert pg.evaluate("document.querySelectorAll('#bd-body tr').length") == 44 and pg.is_visible('#chart-missing')
    assert wait_until(pg, lambda: pg.query_selector('#mc-success')) and not errs, errs
    ctx.close()

@test
def fire_av_and_per_tax(b):
    # AV: 30% on gains before the contract is 8 years old (age S['av-8age']), 18% from that age. PER: 31.4% on gains.
    ctx = new_context(b, FakeWorker()); pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500); ev = pg.evaluate
    ev("""() => { Object.assign(S, { startAge: 46, pea: 0, cto: 0, pee: 0, liv: 0, cash: 0, per: 0, av: 300, 'av-r': 6, 'av-8age': 50, areM: 0, lock: 0,
        infl: 0, partner1: 0, pensionAge: 62, 'per-r': 6 }); ensureAllP2(); applyColChecks({});
        getP2Ages().forEach(a => { S['p2s_' + a] = 1000; S['p2i_' + a] = 0; }); draw(true); }""")
    bal = basis = 300000.0; h = 1.06 ** 0.5
    for age, tax in ev("simulate().rows.slice(0, 8).map(r => [r.age, r.taxPaid])"):
        bal *= h; gain = 1 - basis / bal; rate = 0.30 if age < 50 else 0.18
        gross = 12000 / (1 - rate * gain); want = gross * gain * rate
        assert abs(tax - want) < 0.01, (age, tax, want)
        basis -= gross * (1 - gain); bal = (bal - gross) * h
    ev("Object.assign(S, { av: 0, cash: 192, per: 100, spend2: 1000, side2: 0, spend3: 1000, side3: 0, partner2: 0, partner3: 0, retraite: 0 }); draw(true)")
    rows = ev("simulate().rows.map(r => [r.age, r.taxPaid])")     # cash pays 46–61 exactly, the PER from 62
    assert all(t == 0 for a, t in rows if a < 62), rows[:17]
    gain = 1 - 1 / 1.06 ** 16.5; want = 12000 / (1 - 0.314 * gain) * gain * 0.314
    assert abs(dict(map(tuple, rows))[62] - want) < 0.01, (dict(map(tuple, rows))[62], want)
    assert ev("migrateState({})['av-8age']") == 54, 'saves from before get the owner age'
    assert not errs, errs; ctx.close()

@test
def fire_break_even_uses_real_years(b):
    # Regression (Dec 2026): the cards compared averages, so income earned late could show 'covered' for an age the money
    # did not reach. Card and 'Capital lasts' must always agree, and the amount shown must be the smallest that works.
    ctx = new_context(b, FakeWorker()); pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500)
    bad, seen = pg.evaluate("""() => { applyColChecks({}); Object.assign(S, { startAge: 46, 'av-8age': 46 }); ensureAllP2(); const A = getP2Ages(), bad = [], seen = {};
      for (const spend of [1500, 1800, 2200]) for (const n of [2, 4, 7]) for (const v of [0, 700, 1500]) for (const late of [true, false]) {
        A.forEach((a, i) => { S['p2s_' + a] = spend; S['p2i_' + a] = (late ? i >= A.length - n : i < n) ? v : 0; }); S.spend2 = S.spend3 = spend;
        const own = A.map(a => S['p2i_' + a]), last = () => { const l = simulate().lastsUntil; return l === null ? 999 : l; };
        const withExtra = x => { A.forEach((a, i) => S['p2i_' + a] = Math.max(0, own[i] + x)); const l = last(); A.forEach((a, i) => S['p2i_' + a] = own[i]); return l; };
        for (const t of [75, 80, 85]) {
          const q = findBreakEven(t), covered = last() > t;
          let good = q.ok === covered;
          if (q.amount !== null) good = good && (q.ok ? withExtra(-q.amount) > t && withExtra(-q.amount - 11) <= t : withExtra(q.amount) > t && withExtra(q.amount - 11) <= t);
          else good = good && (q.ok ? withExtra(-1e6) > t : withExtra(10000) <= t);
          const kind = (q.ok ? 'ok' : 'short') + (q.amount === null ? '-null' : ''); seen[kind] = (seen[kind] || 0) + 1;
          if (!good) bad.push([spend, n, v, late, t, q, last()]);
        } }
      return [bad, seen]; }""")
    assert not bad, bad[:5]
    assert seen.get('ok', 0) > 5 and seen.get('short', 0) > 5 and seen.get('ok-null', 0) > 5, seen
    pg.evaluate("draw(true)"); assert pg.evaluate("document.querySelectorAll('#be-results .be-result-card').length") == 4
    assert not errs, errs; ctx.close()

@test
def fire_chart_per_tab(b):
    # The chart shows the open tab only: accounts stacked + total, in today's (default) or future euros, choice kept per tab
    ctx = new_context(b, FakeWorker()); pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(600); ev = pg.evaluate
    if not ev("typeof Chart !== 'undefined'"): raise AssertionError('Chart.js not served by the test cache')
    get = lambda: ev("({ labels: chart.data.labels, ds: chart.data.datasets.map(d => [d.label, d.data]), marks: chartMarks.map(m => [m.age, m.text]) })")
    ev("Object.assign(S, { startAge: 47, pensionAge: 67, infl: 3 }); applyColChecks({ cop1: true, cop2: true, cop3: true, cop4: true }); draw(true)")
    assert ev("S['chart-fut']") == 0 and ev("document.getElementById('chart-e0').classList.contains('on')"), "today's euros by default"
    sim = ev("(() => { const s = simulate(); return { init: s.initTotal, tot: s.rows.map(r => r.total), last: s.lastsUntil }; })()")
    future = [v / 1000 for v in [sim['init']] + sim['tot']]
    def check(c, factor):
        d = dict(c['ds']); assert c['labels'][0] == 'Age 47' and len(c['labels']) == 45 and all(len(v) == 45 for v in d.values())
        for i, v in enumerate(future):
            assert abs(d['Total'][i] - v / factor ** i) < 1e-6, (i, d['Total'][i])
            parts = sum(x[i] for k, x in d.items() if k != 'Total')
            assert abs(parts - d['Total'][i]) <= 6, f'stack ≠ total at point {i}: {parts} vs {d["Total"][i]}'
    check(get(), 1.03)
    # Colombia: only 'Fondo' and 'Pending → Fondo'; each asset joins the Fondo at its own age, the total never moves
    ev("Object.assign(S, { 'cop1-edo-age': 55, 'cop3-sell-age': 60, 'cop2-age': 64, 'chart-fut': 1 }); draw(true)")
    c = dict(get()['ds']); assert [k for k in c if '🇨🇴' in k] == ['🇨🇴 Fondo', '🇨🇴 Pending → Fondo'], list(c)
    h = ev("simulate().hist.col"); val = lambda k, i: h[k][i - 1] or 0
    for age in range(48, 92):
        i = age - 47; wait = sum(val(k, i) for k, a in (('cop4', 55), ('cop3', 60), ('cop2', 64)) if age < a)
        assert abs(c['🇨🇴 Pending → Fondo'][i] - wait) < 1e-9, (age, c['🇨🇴 Pending → Fondo'][i], wait)
        assert abs(c['🇨🇴 Fondo'][i] - (sum(val(k, i) for k in ('cop1', 'cop2', 'cop3', 'cop4')) - wait)) < 1e-9, age
    assert c['🇨🇴 Pending → Fondo'][63 - 47] > 0 == c['🇨🇴 Pending → Fondo'][64 - 47]
    ev("applyColChecks({ cop1: true, cop2: false, cop3: false, cop4: false }); draw(true)")
    assert [k for k in dict(get()['ds']) if '🇨🇴' in k] == ['🇨🇴 Fondo'], 'nothing pending: no band'
    ev("Object.assign(S, { 'cop1-edo-age': 60, 'cop2-age': 60, 'chart-fut': 0 }); applyColChecks({ cop2: true, cop3: true, cop4: true }); draw(true)")
    # The point at 60 is the capital shown in the Phase 3 header (≈ today's euros)
    cap = ev("document.getElementById('cap-ph3').textContent"); at60 = dict(get()['ds'])['Total'][13]
    assert f'{round(at60)}K' in cap.replace('.', ''), (cap, at60)
    pg.click('#chart-e1'); check(get(), 1.0); assert ev("S['chart-fut']") == 1
    # Nothing crosses tabs: the other tab keeps its own choice, figures and marks
    pg.click('#scen-tab-1'); pg.wait_for_timeout(100)
    assert ev("S['chart-fut']") == 0 and get()['marks'][1][0] == ev("S.pensionAge") != 67
    assert abs(dict(get()['ds'])['Total'][0] - ev("simulate().initTotal") / 1000) < 1e-6
    pg.click('#scen-tab-0'); pg.wait_for_timeout(100); check(get(), 1.0)
    # 'Runs out' mark = 'Capital lasts', only when it happens
    ev("applyColChecks({ cop1: false, cop2: false, cop3: false, cop4: false }); S.spend2 = S.spend3 = 3000; draw(true)")
    last = ev("simulate().lastsUntil"); assert last and [last, f'{last} · Runs out'] in get()['marks']
    ev("S.spend2 = S.spend3 = 500; S.pea = 500; draw(true)"); assert ev("simulate().lastsUntil") is None and len(get()['marks']) == 2
    assert ev("migrateState({})['chart-fut']") == 0
    assert not errs, errs; ctx.close()

@test
def fire_early_edit_keeps_newer_cloud_data(b):
    # Regression (Dec 2026): an edit made before the cloud answered uploaded this device's whole (older) copy and wiped
    # newer changes from another device. Only what was edited here may go on top of the cloud's copy.
    W = FakeWorker()
    with Server() as srv:
        lap, tab = new_context(b, W), new_context(b, W)
        def openp(ctx, wait=True):
            pg = ctx.new_page(); errs = []; pg.on('pageerror', lambda e: errs.append(str(e))); pg.goto(srv.base + 'FIRE_SIM.html')
            if wait: assert wait_until(pg, lambda: pg.evaluate('cloudReady'))
            return pg, errs
        pg, _ = openp(lap); pg.evaluate("S.pea = 100; S.cto = 20; S.liv = 5; draw(); cloudSave()"); assert wait_until(pg, lambda: W.posted('fire-sim'))
        t, _ = openp(tab); t.wait_for_timeout(200); assert t.evaluate("S.cto") == 20; t.close()   # the tablet has this copy
        # Meanwhile the laptop changes Today and RCC
        pg.evaluate("S.cto = 77; S.p2s_50 = 2345; draw(); switchScenTab(1); S.pea = 150; draw(); cloudSave()")
        assert wait_until(pg, lambda: W.posted('fire-sim')['scenarios'][1]['snap']['S']['pea'] == 150); pg.close()
        # The tablet opens with a slow cloud and is edited first: Livrets, departure age and a Colombian switch in Today
        hold = []
        tab.route('**/' + WORKER_HOST + '/data/fire-sim', lambda r: hold.append(r) if r.request.method == 'GET' else W.handle(r))
        t, errs = openp(tab, wait=False); assert wait_until(t, lambda: hold)
        t.evaluate("S.liv = 9; draw(); step('startAge', 1); applyColChecks({ cop1: true }); draw()")
        assert t.evaluate("[S.cto, editedBeforeCloud, cloudReady]") == [20, True, False]
        [W.handle(r) for r in hold]; hold.clear()
        assert wait_until(t, lambda: t.evaluate("cloudReady && S.cto === 77")), 'newer cloud value lost on screen'
        assert t.evaluate("[S.liv, S.startAge, colOn('cop1'), S.p2s_50, activeScenario]") == [9, 47, True, 2345, 0]
        assert wait_until(t, lambda: W.posted('fire-sim')['S'].get('liv') == 9, 10)
        c = W.posted('fire-sim'); today, rcc = c['scenarios'][0]['snap'], c['scenarios'][1]['snap']
        assert [today['S'][k] for k in ('cto', 'liv', 'startAge', 'p2s_50')] == [77, 9, 47, 2345] and today['colChecks']['cop1'], today
        assert rcc['S']['pea'] == 150 and rcc['S']['liv'] != 9, 'the other tab must keep the cloud version'
        assert not errs, errs
        # An early edit in RCC only touches RCC, and the page stays on that tab
        t.close(); t, errs = openp(tab, wait=False); assert wait_until(t, lambda: hold)
        t.evaluate("switchScenTab(1); S.av = 33; draw()"); [W.handle(r) for r in hold]
        assert wait_until(t, lambda: W.posted('fire-sim')['scenarios'][1]['snap']['S']['av'] == 33, 10)
        c = W.posted('fire-sim'); assert c['activeScenario'] == 1 and c['scenarios'][1]['snap']['S']['pea'] == 150
        assert c['scenarios'][0]['snap']['S']['cto'] == 77 and c['scenarios'][0]['snap']['S']['av'] != 33
        assert not errs, errs; lap.close(); tab.close()

@test
def fire_summary_net_burn_and_wording(b):
    ctx = new_context(b, FakeWorker()); pg, errs = open_page(ctx, 'FIRE_SIM.html'); pg.wait_for_timeout(500); ev = pg.evaluate
    num = lambda i: float(ev("i => document.getElementById(i).textContent", i).replace('.', '').replace('−', '-').replace('€', '').replace('/mo', '').replace('+', ''))
    # Net burn of phases 3 and 4 = spending − income − real return on the French capital LEFT when the phase starts
    ev("""() => { Object.assign(S, { startAge: 50, pensionAge: 64, infl: 2, cto: 0, pee: 0, av: 0, liv: 0, cash: 0, per: 0, pea: 300, 'pea-basis': 300, areM: 0, lock: 2,
        partner1: 0, partner2: 0, partner3: 0, spend2: 1500, side2: 100, spend3: 1500, side3: 0, retraite: 600 });
        for (let i = 1; i <= RET_N; i++) S['pea-r' + i] = 5; ensureAllP2(); applyColChecks({}); getP2Ages().forEach(a => { S['p2s_' + a] = 1200; S['p2i_' + a] = 0; }); draw(true); }""")
    rows = ev("simulate().rows.map(r => r.total)")
    for id_, age, spend, inc in (('m-burn2', 60, 1500, 100), ('m-burn3', 64, 1500, 600)):
        cap = rows[age - 50 - 1] / 1.02 ** (age - 50)
        assert abs(num(id_) - (spend - inc - cap * 0.03 / 12)) <= 3, (id_, num(id_), spend - inc - cap * 0.03 / 12)
        assert f'{round(cap / 1000)}K left at {age}' in ev("i => document.getElementById(i + '-cap').textContent", id_)
    # 'Money runs out at X' = first year not fully paid; the last paid one is X − 1
    last = ev("simulate().lastsUntil"); assert last and ev("document.getElementById('m-age').textContent") == str(last)
    assert ev("document.getElementById('m-age-paid').textContent") == f'Last year fully paid: {last - 1}'
    assert ev(f"(a => {{ const r = simulate().rows; return [r[a - 50].shortfall > 1, r[a - 51].shortfall] }})({last})") == [True, 0]
    ev("S.pea = 0; draw(true)"); assert ev("document.getElementById('m-age-paid').textContent") == 'Not even the first year is fully paid'
    ev("S.pea = 500; S.spend2 = S.spend3 = 500; draw(true)"); assert ev("document.getElementById('m-age-paid').textContent") == ''
    # Order during the lock is explained; no pension age before the legal one
    assert 'before 52' in ev("document.getElementById('order-note').textContent")
    ev("S.lock = 0; draw(true)"); assert 'While locked' not in ev("document.getElementById('order-note').textContent")
    ev("setTyped('pensionAge', 62, 1)"); assert ev("S.pensionAge") == 64
    assert not errs, errs; ctx.close()

@test
def fire_live_cop_rate(b):
    ctx = new_context(b, FakeWorker())
    pg = ctx.new_page(); errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.route('**/api.frankfurter.dev/**', lambda r: r.fulfill(status=200, body='{"date":"2026-10-22","base":"EUR","quote":"COP","rate":4321.5}', headers=JSONH))
    pg.goto('file://' + os.path.join(ROOT, 'FIRE_SIM.html'))
    assert wait_until(pg, lambda: pg.evaluate('COP_EUR') == 4321.5), 'live COP rate (Frankfurter v2) not applied'
    assert 'fallback' not in pg.evaluate("document.getElementById('cop-rate-display').textContent")
    assert not errs, errs
    ctx.close()

@test
def fire_summary_matches_widget(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'FIRE_SIM.html'); wait_until(pg, lambda: 'fire-sim' in worker.keys('GET')); pg.wait_for_timeout(300)
    pg.evaluate("COP_EUR = 5000; Object.assign(S, {pea:100,pee:0,av:10,cto:20,liv:5,cash:1,cop1:50,cop2:0,cop3:100,cop4:0}); document.getElementById('cb-cop1').checked = true; document.getElementById('cb-cop3').checked = false; cloudSave();")
    assert wait_until(pg, lambda: 'fire-sim' in worker.store, 6)
    h = worker.posted('fire-sim')['hub']
    assert (h['fr'], h['co'], h['total']) == (136000, 10000, 146000), f'FIRE summary must use live rate and only ticked assets: {h}'
    assert not errs, errs
    ctx.close()

def seed_hub(worker, P):
    """Summaries for every widget, as the Worker would return them from /hub."""
    at = '2026-10-20T08:00:00Z'
    hubs = {
        'doit-lcc': {'nToday': 2, 'nWeek': 0, 'today': ['<b>bold</b> & co', 'Call bank'], 'week': []},
        'xpenser': {'w': P['week'], 'wT': 42.5, 'm': P['month'], 'mT': 900, 'mInc': 1000, 'y': P['year'], 'yT': 9000, 'yInc': 7500},
        'xpenses-calculator': {'now': {'leftover': 850, 'net': 3075, 'income': 0}, 'fire': {'leftover': -120, 'net': 2410, 'income': 0}},
        'weekplanner': {'week': 1, 'hours': 4.5, 'free': 3},
        'fire-sim': {'total': 216667, 'fr': 150000, 'co': 66667, 'scen': 'Plan <A>'},
        'workout': {'m': P['month'], 'mN': 5, 'best': 520, 'last': '2026-10-18', 'dur': 45},
        'kalstrack': {'wk': '2026-10-12', 'v': 'good', 'vt': 'On <track>', 'tw': 74.2, 'wa': 86, 'mt': 2540},
        'bici': {'n': 9, 'y': P['year'], 'yN': 4, 'sq': 57, 'msq': 3, 'last': '2026-10-18', 'lt': 'Saône <b>banks</b>', 'fk': 12.3},
        'lukas-flow': {'v': 123456, 'gl': -5432, 'glp': -4.2},
        'docs': {'n': 7, 'd': 3, 's': 2, 'la': '2026-10-19', 'lt': 'Budget <i>2027</i>'},
    }
    worker.meta = {k: {'savedAt': at, 'hub': h} for k, h in hubs.items()}

@test
def hub_renders_from_summaries_only(b):
    P = periods_now(); worker = FakeWorker(); seed_hub(worker, P)
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: '850' in stats_text(pg, 'calc')), 'Hub did not render summaries'
    pg.wait_for_timeout(300)
    assert worker.keys('GET') - {'water'} == set(), f'Hub fetched full payloads although summaries exist: {worker.keys("GET")}'   # water = the Hub's own data
    t = {k: stats_text(pg, k) for k in ('notes', 'tracker', 'calc', 'fire', 'workout', 'kals', 'lukas', 'bici')}
    assert '<b>bold</b> & co' in t['notes'] and not pg.query_selector('#stats-notes b'), 'Do it! text must be escaped'
    assert '43' in t['tracker'], t['tracker']
    assert '90%' in t['tracker'], t['tracker']
    calc = t['calc'].replace('\u202f', ' ').replace('\xa0', ' ')
    assert all(x in calc for x in ('850 €', '-120 €', '3 075 €', '2 410 €')), f'Calculator tile: left and expenses for now and FIRE: {calc}'
    tr = t['tracker'].replace('\u202f', ' ').replace('\xa0', ' ')
    assert '100 €' in tr and '−1 500 €' in tr, f'saved = income − expenses (month +100, year −1 500): {tr}'
    assert not pg.query_selector('.tile-planner'), 'Week Plan tile retired (Dec 2026): the week lives in Do it!'
    assert 'Plan <A>' in t['fire'] and not pg.query_selector('#stats-fire a'), t['fire']
    assert '5 sessions' in t['workout'] and '520 kcal' in t['workout'], t['workout']
    assert 'On <track>' in t['kals'] and '74,2 kg' in t['kals'] and '86,0 cm' in t['kals'] and '2.540 kcal' in t['kals'], t['kals']
    assert not pg.query_selector('#stats-kals track'), 'Kals verdict must be escaped'
    assert '-4.2%' in t['lukas'], t['lukas']
    assert '4 rides' in t['bici'] and '57 squares' in t['bici'] and '3×3' in t['bici'] and 'Saône <b>banks</b>' in t['bici'], t['bici']
    assert not pg.query_selector('#stats-bici b'), 'Bici ride title must be escaped'
    foot = pg.evaluate("document.getElementById('footer-notes').textContent")
    assert 'doc' not in foot and not pg.query_selector('.tile-docs'), f'Docs: no count on the Do it! tile (Dec 2026), no tile of its own: {foot}'
    foot = pg.evaluate("document.getElementById('footer-tracker').textContent")
    assert foot.startswith('Last logged'), f'footer must come from the cloud save time: {foot!r}'
    assert not errs, errs
    ctx.close()

@test
def hub_old_periods_and_old_kals_summary(b):
    P = periods_now(); worker = FakeWorker(); seed_hub(worker, P)
    worker.meta['kalstrack']['hub'] = {'budget': 2000, 'd': '2026-01-05', 'c': 900, 'b': 200, 'w': 1500}   # old day-by-day KALS
    worker.meta['xpenser']['hub'].update(w='2000-01-03', m='2000-01', y='2000')
    worker.meta['workout']['hub']['m'] = '2000-01'
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: 'weekly check-in' in stats_text(pg, 'kals')), f'old Kals summary must show the start message: {stats_text(pg, "kals")}'
    tr = stats_text(pg, 'tracker').replace(' ', ' ').replace('\xa0', ' ')
    assert tr.count('0 €') == 3 and '%' not in tr and tr.count('—') == 2, f'old-period totals must count as 0, saved as —: {tr}'
    assert '0 sessions' in stats_text(pg, 'workout')
    assert not errs, errs
    ctx.close()

@test
def xpenser_exceptional_what_if(b):
    """Exceptional = in-memory 'what if': real totals untouched; while the viewed year has marks, two boxes
    next to Monthly Total show month and year minus exceptional entries. Tablet/desktop mark via a mode
    button, phone via a switch in the entry modal; never saved."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    pg.set_viewport_size({'width': 1070, 'height': 596})
    assert wait_until(pg, lambda: ev("excReady"))
    today = ev("(() => { const n = new Date(); return getDateKey(n.getFullYear(), n.getMonth(), n.getDate()); })()")
    other = today[:4] + ('-02-10' if today[5:7] == '01' else '-01-10')      # same year, another month
    ev("""([k, o]) => { data[k] = [{cat: 'Food', amt: '40', method: settings.methods[0].id},
                               {cat: 'Fridge', amt: '512.5', method: settings.methods[0].id}];
                    data[o] = [{cat: 'Trip', amt: '300', method: settings.methods[0].id}];
                    saveToStorage(); renderMonth(); updateHeaderTotals(); }""", [today, other])
    T = lambda sel: pg.inner_text(sel).replace('\u202f', ' ').replace('\xa0', ' ')
    num = lambda sel: float(T(sel).replace(' ', '').replace('€', '').replace(',', '.'))
    badge = T('#month-total-badge'); hdr = T('#hsg-main')
    month_real = num('#month-total-badge')
    year_real = ev("p => sumPrefix(p)", today[:5])
    assert month_real == 552.5 and not pg.is_visible('#exc-boxes')
    # Tablet header: no decimals (fits); month badge keeps them
    assert ',' not in T('#hdr-year-total') and ',' in badge
    # Mark mode: a tap toggles the entry instead of editing it
    pg.click('#exc-mode-btn')
    fridge = pg.locator('#entry-%s-1' % today)
    fridge.click()
    assert 'exc' in fridge.get_attribute('class')
    assert pg.is_visible('#exc-boxes')
    assert num('#exc-month-val') == 40 and T('#exc-month-sub') == '−512,50 € exc.'
    assert abs(num('#exc-year-val') - (year_real - 512.5)) < 0.01 and T('#exc-year-sub') == '−512,50 € exc.'
    assert T('#month-total-badge') == badge and T('#hsg-main') == hdr, 'real totals and header never change'
    assert ev("document.activeElement.tagName") != 'INPUT', 'mark mode must not start editing'
    pg.locator('#entry-%s-0' % today).click(); pg.locator('#entry-%s-0' % today).click()   # mark + unmark Food
    assert T('#exc-month-sub') == '−512,50 € exc.'
    pg.click('#exc-mode-btn')                       # Done: taps edit again
    pg.locator('#entry-%s-0 .entry-cat' % today).click()
    assert ev("document.activeElement.classList.contains('entry-cat')")
    # Editing a marked entry's amount keeps the mark; sums follow
    pg.fill('#entry-%s-1 .entry-amt' % today, '600')
    assert num('#exc-month-val') == 40 and T('#exc-month-sub') == '−600 € exc.'
    # Another month of the same year: mark there too → year sums both, month box shows that month only
    pg.evaluate("o => { currentMonth = parseInt(o.slice(5, 7)) - 1; renderMonth(); }", other)
    assert pg.is_visible('#exc-boxes') and T('#exc-month-sub') == 'none this month'
    pg.click('#exc-mode-btn'); pg.locator('#entry-%s-0' % other).dispatch_event('click'); pg.click('#exc-mode-btn')   # its week may be collapsed
    assert num('#exc-month-val') == 0 and T('#exc-month-sub') == '−300 € exc.'
    assert T('#exc-year-sub') == '−900 € exc.' and abs(num('#exc-year-val') - (year_real + 87.5 - 900)) < 0.01
    # A month of another year without marks: no boxes
    ev("currentYear -= 1; renderMonth();"); assert not pg.is_visible('#exc-boxes')
    ev("currentYear += 1; currentMonth = new Date().getMonth(); renderMonth();")
    assert pg.is_visible('#exc-boxes')
    # Never saved: localStorage and cloud carry only cat/amt/method
    ev("saveToStorage()"); pg.wait_for_timeout(600)   # saveToStorage writes after a 400 ms debounce
    stored = json.loads(ev("localStorage.getItem('depenses_data_v1')"))
    assert all(set(e) <= {'cat', 'amt', 'method'} for k in (today, other) for e in stored[k]), stored
    # ✕ clears every mark
    pg.click('#exc-boxes .exc-clear')
    assert not pg.is_visible('#exc-boxes')
    # Phone: switch in the entry modal; no mode button; boxes on their own row
    pg.set_viewport_size({'width': 411, 'height': 784}); pg.wait_for_timeout(200)
    assert not pg.is_visible('#exc-mode-btn')
    assert ',' in T('#hdr-year-total'), 'phone header keeps decimals'
    pg.locator('#entry-%s-1 .entry-view' % today).click()
    assert pg.is_visible('#entry-modal') and 'on' not in pg.get_attribute('#xm-switch', 'class')
    pg.click('#xm-exc'); pg.click('.xm-ok')
    assert T('#exc-month-sub') == '−600 € exc.' and pg.locator('#entry-%s-1 .ev-exc' % today).count() == 1
    bx, mb = pg.locator('#exc-boxes').bounding_box(), pg.locator('#month-total-badge').bounding_box()
    assert bx['y'] > mb['y'] + mb['height'] and bx['width'] > 350, 'phone: boxes on a full-width row below'
    pg.locator('#entry-%s-1 .entry-view' % today).click()
    assert 'on' in pg.get_attribute('#xm-switch', 'class'), 'modal shows the mark'
    pg.click('#xm-exc'); pg.click('.xm-ok')
    assert not pg.is_visible('#exc-boxes')
    pg.locator('#entry-%s-1 .entry-view' % today).click(); pg.click('#xm-exc'); pg.click('.xm-ok')
    assert pg.is_visible('#exc-boxes')
    # Leaving the page forgets everything
    pg.reload(); assert wait_until(pg, lambda: ev("excReady"))
    assert not pg.is_visible('#exc-boxes')
    assert all('Fridge' not in json.dumps(v) or '"exc' not in json.dumps(v) for v in worker.store.values())
    assert not errs, errs
    ctx.close()

@test
def xpenser_exceptional_typed_row(b):
    """An entry typed into a row that was drawn empty (no re-render since) can be marked Exceptional;
    clearing it again makes it unmarkable."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    pg.set_viewport_size({'width': 1070, 'height': 596})
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("excReady"))
    key = ev("""() => { const n = new Date(), k = getDateKey(n.getFullYear(), n.getMonth(), 1);
        data = {}; data[k] = [{cat: '', amt: '', method: settings.methods[0].id}]; weeksAllOpen = true; renderMonth(); return k; }""")
    row = '.entry-row[data-key="%s"]' % key
    assert ev("s => document.querySelector(s).classList.contains('entry-empty')", row)
    pg.fill(row + ' .entry-cat', 'Lunch'); pg.fill(row + ' .entry-amt', '12')
    pg.click('#exc-mode-btn')
    pg.click(row, force=True)
    assert ev("excl.size") == 1 and ev("s => document.querySelector(s).classList.contains('exc')", row)
    pg.click(row, force=True); pg.click('#exc-mode-btn')        # unmark, leave the mode
    pg.fill(row + ' .entry-cat', ''); pg.fill(row + ' .entry-amt', '')
    assert ev("s => document.querySelector(s).classList.contains('entry-empty')", row)
    assert not errs, errs
    ctx.close()

@test
def xpenser_month_by_payment_method(b):
    """Monthly Total lists the viewed month by payment method (Settings order, rounded €);
    a method no longer in Settings goes to 'Other'; unused methods show 0 € greyed; real figures only."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("excReady"))
    ev("""() => {
        settings.methods = [{id: 'a', name: 'A', abbr: 'AA', color: '#5b9ef0'}, {id: 'b', name: 'B', abbr: 'BB', color: '#5cb88a'},
                            {id: 'c', name: 'C', abbr: 'CC', color: '#a07ce0'}];
        const n = new Date(), mk = d => getDateKey(n.getFullYear(), n.getMonth(), d);
        const other = getDateKey(n.getFullYear(), (n.getMonth() + 1) % 12, 3);
        data = {};
        data[mk(1)] = [{cat: 'x', amt: '100.4', method: 'a'}, {cat: 'y', amt: '20.2', method: 'b'}];
        data[mk(2)] = [{cat: 'z', amt: '1000', method: 'a'}, {cat: 'old', amt: '7.5', method: 'gone'}];
        data[other] = [{cat: 'w', amt: '999', method: 'c'}];
        renderMonth(); }""")
    rows = ev("""[...document.querySelectorAll('#mt-methods .mt-m')].map(r => [r.children[0].textContent.replace('● ', ''),
               r.children[1].textContent.replace(/[\u202f\xa0 ]/g, ''), r.classList.contains('zero')])""")
    assert rows == [['AA', '1100€', False], ['BB', '20€', False], ['CC', '0€', True], ['Other', '8€', False]], rows
    total = float(pg.inner_text('#month-total-badge').replace('\u202f', '').replace('\xa0', '').replace(' ', '').replace('€', '').replace(',', '.'))
    assert abs(total - (100.4 + 20.2 + 1000 + 7.5)) < 0.01
    exact = ev("monthByMethod().reduce((t, r) => t + r.v, 0)")
    assert abs(exact - total) < 0.01, 'split sums to the month total'
    ev("excl.add(Object.values(data)[0][0]); updateMonthTotal()")      # exceptional marks don't change it
    assert ev("monthByMethod()[0].v") == 1100.4
    assert not errs, errs
    ctx.close()

@test
def xpenser_solo_joint_subtotals(b):
    """Monthly Total splits the methods: paid alone (left, 'Solo' subtotal) and joint (name joint/conjunta or
    abbreviation starting with J, right, 'Joint' subtotal); subtotals sum exact amounts then round; no joint method = no split."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("excReady"))
    ev("""() => {
        settings.methods = [{id: 'a', name: 'Alpha', abbr: 'AA', color: '#5b9ef0'}, {id: 'j', name: 'Shared', abbr: 'JX', color: '#a07ce0'},
                            {id: 'b', name: 'Beta', abbr: 'BB', color: '#5cb88a'}, {id: 'k', name: 'Cuenta conjunta', abbr: 'CK', color: '#f0c060'}];
        const n = new Date(), mk = d => getDateKey(n.getFullYear(), n.getMonth(), d);
        data = {};
        data[mk(1)] = [{cat: 'x', amt: '10.4', method: 'a'}, {cat: 'y', amt: '20.4', method: 'b'}, {cat: 'z', amt: '30.3', method: 'j'}];
        data[mk(2)] = [{cat: 'w', amt: '5.3', method: 'k'}, {cat: 'old', amt: '1.4', method: 'gone'}];
        renderMonth(); }""")
    grp = ev("""sel => [...document.querySelectorAll(sel + ' .mt-m')].map(r => r.children[0].textContent.replace('● ', ''))""", '#mt-methods .mt-solo')
    assert grp == ['AA', 'BB', 'Other'], grp
    grp = ev("""sel => [...document.querySelectorAll(sel + ' .mt-m')].map(r => r.children[0].textContent.replace('● ', ''))""", '#mt-methods .mt-joint')
    assert grp == ['JX', 'CK'], grp
    tot = lambda i: ev("id => document.querySelector('#' + id + ' .mt-m-v').textContent.replace(/[\\u202f\\xa0 ]/g, '')", i)
    assert tot('mt-solo-tot') == '32€', tot('mt-solo-tot')     # 10.4 + 20.4 + 1.4 = 32.2 (rounded rows would give 31)
    assert tot('mt-joint-tot') == '36€', tot('mt-joint-tot')   # 30.3 + 5.3 = 35.6
    ev("settings.methods = settings.methods.filter(m => m.id === 'a' || m.id === 'b'); renderMonth()")
    assert ev("!document.getElementById('mt-methods').classList.contains('split') && !document.querySelector('.mt-tot')")
    assert not errs, errs
    ctx.close()

@test
def xpenser_years_totals(b):
    """Years section: per-year income (cashflow), expenses, net, savings rate; All years = sums; previous
    calendar year picked for the header; months without income counted from the first month with data
    up to the last finished month."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("excReady"))
    st = ev("""() => {
        data = { '2025-11-10': [{cat: 'a', amt: '100', method: 'm1'}], '2025-12-05': [{cat: 'b', amt: '50.5', method: 'm1'}],
                 '2026-03-01': [{cat: 'c', amt: '200', method: 'm1'}], '2026-12-31': [{cat: 'd', amt: '300', method: 'm1'}],
                 '2027-01-01': [{cat: 'e', amt: '40', method: 'm1'}], '2027-01-02': [{cat: '', amt: '', method: 'm1'}] };
        cfData = { '2025-11': {salary: 1000}, '2025-12': {salary: 1000, extra: 20.4}, '2027-01': {salary: 500} };
        for (let m = 1; m <= 12; m++) if (m !== 5 && m !== 8) cfData['2026-' + String(m).padStart(2, '0')] = {salary: 2000, partner: m === 2 ? 100 : 0};
        renderMonth();
        return yearsStats(new Date(2027, 0, 2)); }""")
    r = {x['y']: x for x in st['rows']}
    assert list(r) == ['2025', '2026', '2027'], list(r)
    assert abs(r['2025']['inc'] - 2020.4) < 1e-6 and abs(r['2025']['exp'] - 150.5) < 1e-6 and r['2025']['rate'] == 93 and r['2025']['missing'] == 0
    assert r['2026']['inc'] == 20100 and r['2026']['exp'] == 500 and r['2026']['net'] == 19600 and r['2026']['rate'] == 98
    assert r['2026']['missing'] == 2, r['2026']                 # May and August without income
    assert r['2027']['ytd'] and r['2027']['missing'] == 0       # January not finished yet: not counted
    assert abs(st['all']['net'] - 21929.9) < 1e-6 and st['all']['rate'] == 97
    assert st['prev']['y'] == '2026'
    st = ev("yearsStats(new Date(2026, 5, 15))")                # mid-2026: Jan–May finished, May missing
    assert {x['y']: x for x in st['rows']}['2026']['missing'] == 1 and st['prev']['y'] == '2025'
    # Table (built when the section opens): one row per year + All years, rounded, signed net
    pg.click('#years-hdr')
    cells = ev("""() => [...document.querySelectorAll('#years-table tbody tr')].map(tr =>
        [...tr.children].map(td => td.textContent.replace(/[\\u202f\\xa0 ]/g, '')))""")
    assert [c[0][:4] for c in cells] == ['2025', '2026', '2027', 'Ally'], cells
    assert cells[-1][1:] == ['22620€', '691€', '+21930€', '97%'], cells[-1]
    assert cells[1][1:] == ['20100€', '500€', '+19600€', '98%'], cells[1]
    # Live: a new expense updates the open table
    ev("data['2026-12-31'].push({cat: 'f', amt: '100', method: 'm1'}); updateMonthTotal()")
    assert ev("document.querySelector('#years-table tr[data-y=\"2026\"] td:nth-child(4)').textContent.replace(/[\\u202f\\xa0 ]/g, '')") == '+19500€'
    assert not errs, errs
    ctx.close()

@test
def xpenser_recurring_keywords(b):
    """Recurring: entries grouped by first word (case/accents ignored, leading articles skipped); a keyword
    needs ≥ 2 entries in the viewed month; top 8 by total get a card, the rest is 'Others' (cards + Others =
    month total); delta vs the previous month up to the same day (whole month for past months)."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("excReady"))
    assert ev("[rcKeyword('Mercado Carrefour'), rcKeyword('mércado lidl'), rcKeyword('Le Bistrot'), rcKeyword('  '), rcKeyword('Lunch'), rcKeyword('Resto Pizza')]") \
        == ['mercado', 'mercado', 'bistrot', '', 'lunch', 'resto']
    ev("""() => {
        currentYear = 2025; currentMonth = 5;                 // June 2025 (a past month: whole-month comparison)
        const m = 'm2'; data = {
          '2025-06-02': [{cat: 'Mercado Carrefour', amt: '50', method: m}, {cat: 'Lunch Pret', amt: '12', method: m}],
          '2025-06-09': [{cat: 'mercado Lidl', amt: '30', method: m}, {cat: 'Lunch', amt: '10', method: m},
                         {cat: 'Resto Pizza', amt: '60', method: m}, {cat: 'Resto', amt: '40', method: m}],
          '2025-06-15': [{cat: 'Factura EDF', amt: '70', method: m}, {cat: 'Factura Netflix', amt: '15', method: m},
                         {cat: 'Amazon cable', amt: '9', method: m}, {cat: 'Amazon libro', amt: '11', method: m},
                         {cat: 'Bar Florian', amt: '8', method: m}, {cat: 'bar', amt: '6', method: m},
                         {cat: 'Uber', amt: '5', method: m}, {cat: 'uber', amt: '4', method: m},
                         {cat: 'Concierto', amt: '300', method: m}, {cat: '', amt: '3', method: m},
                         {cat: 'Tren Lyon', amt: '3', method: m}, {cat: 'tren', amt: '3', method: m},
                         {cat: 'Cafe', amt: '2', method: m}, {cat: 'Café', amt: '2', method: m}],
          '2025-05-03': [{cat: 'Mercado', amt: '100', method: m}, {cat: 'Resto', amt: '100', method: m}],
          '2025-05-30': [{cat: 'Factura', amt: '85', method: m}],
        };
        renderMonth(); }""")
    r = ev("rcCompute()")
    keys = [g['key'] for g in r['top']]
    assert keys == ['resto', 'factura', 'mercado', 'lunch', 'amazon', 'bar', 'uber', 'tren'], keys   # Cafe (4) is 9th; Concierto once
    assert round(r['top'][0]['total'], 2) == 100 and r['top'][0]['n'] == 2
    assert round(r['others'], 2) == 307 and r['othersN'] == 4, (r['others'], r['othersN'])   # cafe×2 + concierto + unnamed
    assert abs(sum(g['total'] for g in r['top']) + r['others'] - r['total']) < 0.01
    prev = {g['key']: g['prev'] for g in r['top']}
    assert prev['mercado'] == 100 and prev['resto'] == 100 and prev['factura'] == 85 and prev['lunch'] == 0
    cards = pg.locator('#rc-body .rc-card')
    assert cards.count() == 8 and pg.is_visible('#rc-body')
    first = cards.nth(0).text_content().replace('\u202f', ' ').replace('\xa0', ' ')
    assert ev("rcCompute().top[0].label") == 'Resto' and '100 €' in first and '×2' in first and '= vs may.' in first, first
    merc = pg.locator('#rc-body .rc-card[data-key="mercado"]').inner_text()
    assert '↓ −20 € vs may.' in merc, merc
    assert 'Others: 307 € in 4 entries' in pg.inner_text('#rc-body').replace('\u202f', ' ').replace('\xa0', ' ')
    # Biggest single expense of the month, rent excluded, next to Others
    ev("data['2025-06-01'] = [{cat: 'Loyer', amt: '900', method: 'm2'}, {cat: 'loyer parking', amt: '950', method: 'm2'}, {cat: 'Factura EDF', amt: '400', method: 'm2'}]; renderMonth()")
    assert ev("rcBiggest()") == {'cat': 'Concierto', 'amt': 300}
    foot = pg.inner_text('#rc-body .rc-others').replace('\u202f', ' ').replace('\xa0', ' ')
    assert 'Biggest: Concierto 300 €' in foot and 'Others:' in foot, foot
    # Current month: the previous month only counts up to today's day number
    ev("""() => {
        const n = new Date(); currentYear = n.getFullYear(); currentMonth = n.getMonth();
        const pY = currentMonth ? currentYear : currentYear - 1, pM = currentMonth ? currentMonth - 1 : 11;
        const m = 'm2', day = n.getDate();
        data = {};
        data[getDateKey(currentYear, currentMonth, 1)] = [{cat: 'Lunch', amt: '10', method: m}, {cat: 'Lunch', amt: '10', method: m}];
        data[getDateKey(pY, pM, 1)] = [{cat: 'Lunch', amt: '7', method: m}];
        if (day < 28) data[getDateKey(pY, pM, 28)] = [{cat: 'Lunch', amt: '500', method: m}];
        renderMonth(); }""")
    assert ev("rcCompute().top[0].prev") == 7, 'previous month capped at the same day'
    # Collapsible, open by default
    pg.click('#rc-hdr'); assert not pg.is_visible('#rc-body'); pg.click('#rc-hdr'); assert pg.is_visible('#rc-body')
    assert not errs, errs
    ctx.close()

@test
def xpenser_all_weeks_toggle(b):
    """'All weeks' expands/collapses every week of the month and stays on across month changes."""
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'XPENSE_TRACKER.html')
    ev = pg.evaluate
    for w, h in ((1070, 596), (411, 784)):
        pg.set_viewport_size({'width': w, 'height': h}); pg.wait_for_timeout(100)
        assert pg.is_visible('#weeks-all-btn'), w
    opened = lambda: ev("[...document.querySelectorAll('.week-body')].map(b => b.classList.contains('open'))")
    assert not all(opened())
    pg.click('#weeks-all-btn'); assert all(opened())
    ev("changeMonth(-1)"); assert all(opened()), 'stays on in another month'
    ev("changeMonth(-1)"); assert all(opened())
    pg.click('#weeks-all-btn'); assert not any(opened())
    ev("changeMonth(2)"); assert opened().count(True) == 1, 'back to default: current week open'
    assert not errs, errs
    ctx.close()

@test
def hub_tracker_summary_without_year_income(b):
    P = periods_now(); worker = FakeWorker(); seed_hub(worker, P)
    del worker.meta['xpenser']['hub']['yInc']   # saved before yInc existed
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: '90%' in stats_text(pg, 'tracker'))
    tr = stats_text(pg, 'tracker').replace('\u202f', ' ').replace('\xa0', ' ')
    assert '100 €' in tr and tr.count('—') == 1, f'month saved shown, year saved must be — without yInc: {tr}'
    assert not errs, errs
    ctx.close()

@test
def hub_doit_tile_next_activities(b):
    P = periods_now(); worker = FakeWorker(); seed_hub(worker, P)
    worker.meta['doit-lcc']['hub'].update({'nToday': 5, 'today': ['T1', 'T2', 'T3', 'T4', 'T5'], 'nWeek': 4, 'week': ['W1', 'W2', 'W3', 'W4']})
    now = int(time.time() * 1000); H = 3600000
    worker.cal = [{'id': 'o', 't': 'Old', 's': now - 3 * H, 'e': now - 2 * H}, {'id': 'w', 't': 'Walk <i>x</i>', 's': now - H // 6, 'e': now + H // 3},
                  {'id': 'd', 't': 'Drums', 's': now + 2 * H, 'e': now + 3 * H}, {'id': 'b', 't': 'Bici', 's': now + 26 * H, 'e': now + 28 * H},
                  {'id': 'c', 't': 'Chess', 's': now + 50 * H, 'e': now + 52 * H}]
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    rows = lambda: pg.evaluate("[...document.querySelectorAll('#footer-notes .dn-row')].map(r => [...r.children].map(c => c.textContent).join(' '))")
    assert wait_until(pg, lambda: len(rows()) == 3), rows()
    r = rows()
    assert r[0].startswith('Now') and 'Walk <i>x</i>' in r[0] and 'Drums' in r[1] and 'Bici' in r[2] and not any('Chess' in x or 'Old' in x for x in r), r
    n = pg.evaluate("Math.max(...[...document.querySelectorAll('#stats-notes .doit-col')].map(c => c.querySelectorAll('.doit-item').length))")
    assert n == 3 and 'T4' not in stats_text(pg, 'notes') and 'W4' not in stats_text(pg, 'notes'), f'3 items per post-it on the tile: {n}'
    assert not pg.query_selector('#footer-notes .dn-chip i'), 'activity titles must be escaped'
    assert 'doc' not in pg.evaluate("document.getElementById('footer-notes').textContent")
    assert 'doit-lcc' not in worker.keys('GET'), 'the tile still paints from the summary'
    # Not configured: nothing shown, no error
    w2 = FakeWorker(); seed_hub(w2, P); ctx2 = new_context(b, w2); pg2, errs2 = open_page(ctx2, 'index.html')
    assert wait_until(pg2, lambda: w2.cal_q) and pg2.wait_for_timeout(300) is None
    assert not pg2.query_selector('#footer-notes .dn-row'), 'no activities without a calendar'
    assert not errs and not errs2, (errs, errs2)
    ctx.close(); ctx2.close()

@test
def hub_falls_back_per_widget(b):
    P = periods_now(); worker = FakeWorker(); seed_hub(worker, P)
    del worker.meta['kalstrack']; worker.meta['weekplanner'] = {'savedAt': '2026-10-20T08:00:00Z'}   # saved before summaries existed
    worker.store['kalstrack'] = json.dumps({'v': 2, 'settings': {}, 'weeks': {}, 'hub': {'wk': '2026-10-12', 'v': 'wait', 'vt': 'Collecting data', 'mt': 2700}})
    worker.store['weekplanner'] = json.dumps({'curWeek': 0, 'weekPlaces': [{'a': {'d': 0, 'dur': 3}}], 'acts': [], 'weekNotes': []})
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: '2.700 kcal' in stats_text(pg, 'kals')), stats_text(pg, 'kals')
    pg.wait_for_timeout(300)
    assert worker.keys('GET') - {'water'} == {'kalstrack'}, f'retired Week Plan must not be fetched: {worker.keys("GET")}'
    assert not errs, errs
    ctx.close()

@test
def lukas_hub_saves_on_100_eur_or_daily(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'lukas_analyzer.html'); wait_until(pg, lambda: 'lukas-flow' in worker.keys('GET')); pg.wait_for_timeout(500)
    ev = pg.evaluate
    posts = lambda: len([1 for m, p, _ in worker.log if m == 'POST' and p == '/data/lukas-flow'])
    ev("localStorage.setItem('lukas_hub_last', JSON.stringify({v:10000, gl:500, glp:5, at: Date.now()}))")
    ev("pricedSnap = {totalValue: 10099.4, totalGL: 520, totalGLPct: 5.2}; maybeHubSave()")
    pg.wait_for_timeout(3600)
    assert posts() == 0, 'a move under €100 within 24 h must not save'
    ev("pricedSnap = {totalValue: 9900, totalGL: 400, totalGLPct: 4}; maybeHubSave()")
    assert wait_until(pg, lambda: posts() == 1, 6), 'a €100 move must save'
    assert worker.posted('lukas-flow')['hub'] == {'v': 9900, 'gl': 400, 'glp': 4}, worker.posted('lukas-flow')
    ev("localStorage.setItem('lukas_hub_last', JSON.stringify({v:9900, gl:400, glp:4, at: Date.now() - 25*3600*1000}))")
    ev("pricedSnap = {totalValue: 9910, totalGL: 410, totalGLPct: 4.1}; maybeHubSave()")
    assert wait_until(pg, lambda: posts() == 2, 6), 'after 24 h any change must save'
    ev("pricedSnap = null; localStorage.setItem('lukas_hub_last', JSON.stringify({v:1, gl:2, glp:3, at: 0}))")
    ev("updateCash(12345)")     # manual edit before prices loaded: keeps the last summary, never a partial one
    assert wait_until(pg, lambda: posts() == 3, 6), 'manual edit must save'
    assert worker.posted('lukas-flow')['hub'] == {'v': 1, 'gl': 2, 'glp': 3}, worker.posted('lukas-flow')
    assert not errs, errs
    ctx.close()

@test
def lukas_ath_zone_and_action_rules(b):
    # Pure rules (own inputs: monthly spend €2.500 → target 60k, min 30k, emergency 15k, quarter 7.5k)
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'lukas_analyzer.html'); ev = pg.evaluate
    zones = ev("[0, -0.05, -0.0501, -0.15, -0.1501, -0.30, -0.3001, -0.6].map(athZone)")
    assert zones == ['HIGH', 'HIGH', 'DIP', 'DIP', 'BEAR', 'BEAR', 'CRASH', 'CRASH'], zones
    act = lambda z, c: ev(f"cushionAction('{z}', {c}, 2500)")
    a = act('HIGH', 50000);  assert a['sell'] == 10000 and '€10.000' in a['text'] and '€60.000' in a['text'], a
    a = act('HIGH', 60000);  assert a['sell'] == 0 and a['text'] == 'Nada que vender', a
    a = act('HIGH', 59999.4); assert a['sell'] == 1, a
    a = act('DIP', 20000);   assert a['sell'] == 10000 and '€30.000' in a['text'], a
    a = act('DIP', 30000);   assert a['sell'] == 0 and a['text'] == 'No vender, vivir del colchón', a
    a = act('BEAR', 14999);  assert a['sell'] == 7500 and 'este trimestre' in a['text'], a
    a = act('BEAR', 15000);  assert a['sell'] == 0 and a['text'] == 'No vender', a
    a = act('CRASH', 1000);  assert a['sell'] == 7500 and a['text'].startswith('Usar BBVA primero') and '€7.500' in a['text'], a
    a = act('CRASH', 15000); assert a['sell'] == 0 and a['text'] == 'No vender', a
    # Check days: first Euronext trading day of Jan/Apr/Jul/Oct (weekends, 1 Jan, Good Friday, Easter Monday closed)
    checks = {'2026-12-03': '2027-01-04', '2027-01-04': '2027-01-04', '2027-01-05': '2027-04-01',
              '2024-03-15': '2024-04-02', '2028-06-20': '2028-07-03', '2028-07-04': '2028-10-02', '2026-03-31': '2026-04-01'}
    got = {d: ev(f"nextCheckDay('{d}')") for d in checks}
    assert got == checks, got
    ctx.close()

    # Widget: ATH from /ath, zone from the confirmed close, cushion = Livret A + LDDS + AV, all synced
    worker = FakeWorker()
    worker.store['lukas-flow'] = json.dumps({'livret_value_A': 10000, 'livret_value_LDDS': 5000, 'fe_value_AV': 3000,
                                             'cushion_monthly': 2500, 'manual_values': {}})
    worker.ath = {'WPEA.PA': {'currency': 'EUR', 'ath': 10, 'athDate': '2026-01-05', 'close': 9.2, 'closeDate': '2026-12-02'},
                  'AAPL': {'currency': 'USD', 'ath': 260, 'athDate': '2026-10-01', 'close': 234, 'closeDate': '2026-12-02'}}
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'lukas_analyzer.html'); ev = pg.evaluate
    txt = lambda i: ev(f"(document.getElementById('{i}')||{{}}).textContent||''")
    assert wait_until(pg, lambda: txt('athZoneBadge') == 'DIP'), txt('athZoneBox')
    assert '−8,00 %' in txt('athDD'), txt('athDD')
    assert '€18.000' in txt('athCushion'), txt('athCushion')                           # 10k + 5k + 3k, cash excluded
    assert txt('athAction') == 'Vender €12.000 para volver a €30.000', txt('athAction')
    assert '−10,00 %' in ev("document.querySelector('[data-ticker=AAPL]').textContent"), 'info rows use their own ATH'
    assert wait_until(pg, lambda: (worker.posted('lukas-flow') or {}).get('ath', {}).get('WPEA.PA', {}).get('v') == 10, 6), worker.posted('lukas-flow')
    assert worker.posted('lukas-flow')['cushion_monthly'] == 2500
    hub = worker.posted('lukas-flow')['hub']
    assert {k: hub.get(k) for k in ('z', 'dd', 'cd', 'cu', 'mo')} == {'z': 'DIP', 'dd': -8, 'cd': '2026-12-02', 'cu': 18000, 'mo': 2500}, hub
    assert hub['chk'] == ev("nextCheckDay(parisToday())") and len(json.dumps(hub)) < 800, hub

    # The 4 zones and their actions on the page (forced values)
    for close, zone, action in ((9.6, 'HIGH', 'Vender €42.000 para volver a €60.000'), (9.2, 'DIP', 'Vender €12.000 para volver a €30.000'),
                                (7.5, 'BEAR', 'No vender'), (6.5, 'CRASH', 'No vender')):
        ev(f"ATH['WPEA.PA'].c = {close}; renderAthPanel()")
        assert txt('athZoneBadge') == zone and txt('athAction') == action, (close, txt('athZoneBadge'), txt('athAction'))
    ev("LIVRETS[0].value = 1000; LIVRETS[1].value = 0; FONDS_EUROS[0].value = 0; ATH['WPEA.PA'].c = 6.5; renderAthPanel()")
    assert txt('athAction') == 'Usar BBVA primero, luego vender €7.500', txt('athAction')
    ev("setCushionMonthly(2000)")                                                       # thresholds follow the spend
    assert txt('athAction') == 'Usar BBVA primero, luego vender €6.000', txt('athAction')

    # ATH only goes up: a lower ATH from the history or another device never lowers it; a higher close raises it
    ev("ATH['WPEA.PA'] = {v: 10, d: '2026-01-05', c: 9.2, cd: '2026-12-02', cur: 'EUR'}")
    ev("applyAth({ticker:'WPEA.PA', ath: 9.5, athDate:'2025-01-01', close: 9.3, closeDate:'2026-12-03'})")
    assert ev("ATH['WPEA.PA']") == {'v': 10, 'd': '2026-01-05', 'c': 9.3, 'cd': '2026-12-03', 'cur': 'EUR'}, ev("ATH['WPEA.PA']")
    ev("applyAth({ticker:'WPEA.PA', ath: 10, athDate:'2026-01-05', close: 10.4, closeDate:'2026-12-04'})")
    assert ev("[ATH['WPEA.PA'].v, ATH['WPEA.PA'].d]") == [10.4, '2026-12-04']
    ev("mergeAthState({'WPEA.PA': {v: 11, d: '2026-12-05', c: 10.9, cd: '2026-12-05'}}, '')")
    assert ev("ATH['WPEA.PA'].v") == 11, 'higher ATH from another device must be kept'
    ev("mergeAthState({'WPEA.PA': {v: 9, d: '2025-01-01', c: 8, cd: '2026-11-01'}}, '')")
    assert ev("[ATH['WPEA.PA'].v, ATH['WPEA.PA'].cd]") == [11, '2026-12-05'], 'older/lower copy must not win'

    # Recalcular: replaces the saved ATH with the history's, and that reset wins on other devices
    n = len([1 for m, p, _ in worker.log if m == 'POST'])
    pg.click('#athRecalcBtn')
    assert wait_until(pg, lambda: ev("ATH['WPEA.PA'].v") == 10 and ev("athResetAt") != '')
    assert wait_until(pg, lambda: (worker.posted('lukas-flow') or {}).get('ath', {}).get('WPEA.PA', {}).get('v') == 10
                                  and worker.posted('lukas-flow').get('ath_reset_at'), 6), worker.posted('lukas-flow')
    ev("mergeAthState({'WPEA.PA': {v: 7, d: '2020-01-01', c: 6, cd: '2026-12-01'}}, '2099-01-01T00:00:00Z')")
    assert ev("ATH['WPEA.PA'].v") == 7, 'a newer reset from another device replaces the ATHs'
    assert not errs, errs
    ctx.close()

@test
def lukas_card_taxes_match_tax_panel(b):
    ctx = new_context(b, FakeWorker())
    pg, errs = open_page(ctx, 'lukas_analyzer.html'); ev = pg.evaluate
    # Rule: tax on gains only, a losing position does not offset a winning one
    t = ev("() => accountTaxes([{account: 'CTO', glEur: 1000}, {account: 'CTO', glEur: -400}, {account: 'PERE', glEur: 100}, {account: 'AV', glEur: 0}], 30)")
    assert t['CTO']['gain'] == 1000 and abs(t['CTO']['tax'] - 1000 * t['CTO']['rate']) < 1e-9, t
    assert abs(t['PERE']['rate'] - ev("TAX_RULES.PERE.rate(30)")) < 1e-9 and t['AV']['tax'] == 0 and t['PEA']['tax'] == 0, t
    # Cards = panel, before and after changing the IR bracket
    cards = lambda: ev("Object.fromEntries([...document.querySelectorAll('.account-card')].map(c => [c.querySelector('.account-label').textContent, c.querySelector('.card-tax').textContent]))")
    panel = lambda: ev("Object.fromEntries([...document.querySelectorAll('#taxTableBody tr')].filter(r => TAXED_ACCOUNTS.includes(r.cells[0].textContent)).map(r => [r.cells[0].textContent, [r.querySelector('.tax-rate-badge').textContent, r.cells[3].textContent]]))")
    seen = []
    for ir in ('11', '45'):
        pg.select_option('#taxBracket', ir)
        c, p = cards(), panel()
        assert len(c) == 8 and p, (c, p)
        for acc, (rate, amount) in p.items():
            assert c[acc] == f'Tax {rate} · {amount}', (acc, c[acc], rate, amount)
        assert c['Livret'] == c['Cash'] == 'Tax 0%', c
        assert ev("document.getElementById('kpiTotalTax').textContent").endswith(' · ' + ev("document.getElementById('taxTotal').textContent"))
        seen.append(c['PERE'])
    assert seen[0] != seen[1], 'the bracket changes PERE'
    # Order: totals, account cards, ATH section
    assert ev("[...document.querySelectorAll('.kpis, #accountsRow, #athPanel')].map(e => e.id || e.className)") == ['kpis', 'accountsRow', 'athPanel']
    assert not errs, errs
    ctx.close()

@test
def lukas_chart_returns_net_of_flows_and_history(b):
    worker = FakeWorker()
    worker.hist = {'WPEA.PA': {'currency': 'EUR', 'd': ['2026-12-01', '2026-12-02', '2026-12-03'], 'c': [10, 11, 12]}}
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'lukas_analyzer.html'); ev = pg.evaluate
    near = lambda a, b: abs(a - b) < 1e-9
    # Performance net of money in/out: price move, deposit, sale into the cushion, spending from the cushion
    hist = [['2026-12-04', 10000, 8000, {'A': [100, 10]}, 1],      # value 11 000
            ['2026-12-05', 10000, 8000, {'A': [100, 11]}, 2],      # +100 from the price
            ['2026-12-06', 15000, 13000, {'A': [100, 11]}, 3],     # +5 000 deposit: not a return
            ['2026-12-07', 15600, 13600, {'A': [50, 12]}, 4],      # +100 from the price, then 50 sold @ 12 into the safe side
            ['2026-12-08', 13600, 11600, {'A': [50, 12]}, 5]]      # -2 000 spent from the cushion: not a return
    r = ev("h => pfReturns(h)", hist)
    want = [0, 11100 / 11000 - 1, 11100 / 11000 - 1, (11100 / 11000) * (16200 / 16100) - 1, (11100 / 11000) * (16200 / 16100) - 1]
    assert [x['d'] for x in r] == [h[0] for h in hist] and all(near(x['cum'], w) for x, w in zip(r, want)), r
    dd = ev("drawdownSeries([10, 12, 9, 12.6, 6.3])")
    assert all(near(a, b) for a, b in zip(dd, [0, 0, -0.25, 0, -0.5])), dd
    # Aligned data: the portfolio line starts on the WPEA line at its first day, then moves by its own return
    D = ev("() => athChartData({d: ['2026-12-01', '2026-12-02', '2026-12-03'], c: [10, 11, 12]},"
           " [['2026-12-02', 1000, 0, {A: [100, 100]}, 1], ['2026-12-04', 1000, 0, {A: [100, 101]}, 2]])")
    assert D['labels'] == ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04'], D['labels']
    assert [None if v is None else round(v, 6) for v in D['wpea']] == [0, 10, 20, None], D['wpea']
    assert D['port'][0] is None and near(D['port'][1], 10) and D['port'][2] is None, D['port']
    assert near(D['port'][3], (1.1 * (1 + 100 / 11000) - 1) * 100), D['port']
    assert near(D['own'][3], 100 / 11000 * 100) and D['dd'][:3] == [0, 0, 0] and D['dd'][3] is None, D
    # Periods: start date, both lines at 0 % at the period start, drawdown still from the full-history maximum
    starts = {r: ev(f"rangeStart('{r}', '2026-05-31')") for r in ('1M', '3M', '1A', 'MAX')}
    assert starts == {'1M': '2026-04-30', '3M': '2026-02-28', '1A': '2025-05-31', 'MAX': ''}, starts
    W = ev("() => athChartData({d: ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05'], c: [10, 12, 9, 11, 12]},"
           " [['2026-12-02', 0, 0, {A: [1, 100]}, 1], ['2026-12-04', 0, 0, {A: [1, 100]}, 2], ['2026-12-05', 0, 0, {A: [1, 110]}, 3]], '2026-12-03')")
    assert W['labels'] == ['2026-12-03', '2026-12-04', '2026-12-05'] and W['wpea'][0] == 0 and near(W['wpea'][2], (12 / 9 - 1) * 100), W
    assert near(W['dd'][0], -25), W['dd']                                        # 9 vs the 12 before the period
    assert W['port'][0] is None and near(W['port'][1], (11 / 9 - 1) * 100) and near(W['own'][2], 10), W   # chain restarts in the period
    assert ev("ATH_RANGE") == '1M', 'default period is 1 month'
    pg.click('#athRange button[data-r="1A"]')
    assert ev("[ATH_RANGE, localStorage.getItem('lukas_ath_range'), document.querySelector('#athRange .on').dataset.r]") == ['1A', '1A', '1A']
    ev("setAthRange('MAX')")
    # History from the Worker draws the charts; a priced render records today's snapshot, which syncs
    assert wait_until(pg, lambda: ev("window._cAthMain && window._cAthMain.data.labels.length") == 3), ev("WPEA_HIST")
    assert ev("window._cAthDD.options.scales.y.min") <= -20
    ev("() => { LIVRETS[0].value = 7000; LIVRETS[1].value = 2000; FONDS_EUROS[0].value = 1000; CASH = 500;"
       " recordPfDay([{ticker: 'WPEA.PA', shares: 100, value: 650}, {ticker: 'X', shares: 0, value: 0}]); debouncedCloudSave(); }")
    today = ev("parisToday()")
    e = ev("PF_HIST[PF_HIST.length - 1]")
    assert e[:4] == [today, 10500, 10000, {'WPEA.PA': [100, 6.5]}], e
    assert wait_until(pg, lambda: ((worker.posted('lukas-flow') or {}).get('pf_hist') or [[None]])[-1][0] == today, 6), worker.posted('lukas-flow')
    # Cached per day only once complete: a partial history is asked for again the same day
    for partial, closes in ((True, [10, 11, 13]), (False, [10, 11, 14]), (False, [10, 11, 15])):
        worker.hist['WPEA.PA'].update(c=closes, partial=partial)
        ev("() => fetchHistory()")
    assert ev("WPEA_HIST.c[2]") == 14, ev("WPEA_HIST")
    # Merge across devices: union by date, the newer write of a day wins
    ev("() => { PF_HIST = [['2026-12-01', 1, 1, {}, 50], ['2026-12-02', 2, 2, {}, 10]];"
       " mergePfHist([['2026-12-01', 9, 9, {}, 40], ['2026-12-02', 8, 8, {}, 60], ['2026-12-03', 7, 7, {}, 5], ['bad']]); }")
    assert ev("PF_HIST.map(e => [e[0], e[1]])") == [['2026-12-01', 1], ['2026-12-02', 8], ['2026-12-03', 7]], ev("PF_HIST")
    assert not errs, errs
    ctx.close()

@test
def hub_lukas_zone_cushion_and_check_pill(b):
    P = periods_now()
    for zone_hub, check in (({'z': 'BEAR', 'dd': -17.5, 'cd': '2026-12-02', 'cu': 20000, 'mo': 2500, 'chk': P['today']}, True),
                            ({'z': 'HIGH', 'dd': -1.77, 'cd': '2026-12-02', 'cu': 60000, 'mo': 2500, 'chk': '2099-01-02'}, False),
                            ({}, False)):                                                   # old summary: no zone block
        worker = FakeWorker(); seed_hub(worker, P)
        worker.meta['lukas-flow']['hub'].update(zone_hub)
        ctx = new_context(b, worker)
        pg, errs = open_page(ctx, 'index.html')
        assert wait_until(pg, lambda: '-4.2%' in stats_text(pg, 'lukas')), stats_text(pg, 'lukas')
        t = stats_text(pg, 'lukas').replace('\u202f', ' ').replace('\xa0', ' ')
        pill = pg.query_selector('.tile-lukas #lukas-check')
        if not zone_hub:
            assert 'Zona' not in t and not pill, t
        else:
            dd = ('−' if zone_hub['dd'] < 0 else '') + ('%.2f' % abs(zone_hub['dd'])).replace('.', ',') + ' %'
            assert f"{zone_hub['z']} {dd}" in t and '2 dic' in t, t
            years = ('%.1f' % (zone_hub['cu'] / 30000)).replace('.', ',') + ' años'                 # cushion / (12 × monthly)
            assert f"{zone_hub['cu']:,} €".replace(',', ' ') in t and years in t, t
            colors = pg.evaluate("[...document.querySelectorAll('#stats-lukas .stat-pair span[style]')].map(e => getComputedStyle(e).color)")
            want = {'BEAR': 'rgb(249, 115, 22)', 'HIGH': 'rgb(34, 197, 94)'}[zone_hub['z']]
            cush = {20000: 'rgb(249, 115, 22)', 60000: 'rgb(34, 197, 94)'}[zone_hub['cu']]   # below min (30k) = orange, at target (60k) = green
            assert colors == [want, cush], colors
            assert bool(pill) == check, 'pill only on the check day'
        assert not errs, errs
        ctx.close()


# ── Hub layout: order, pins, More, drag (ROADMAP step 3) ──
ORDER_JS = "[...document.querySelectorAll('#tiles .tile')].map(e => e.dataset.id)"
def seed_ordered(worker, P, layout=None, layout_at='2026-10-20T08:00:00Z'):
    seed_hub(worker, P)
    order = ['kalstrack', 'xpenser', 'workout', 'lukas-flow', 'fire-sim', 'xpenses-calculator', 'weekplanner', 'doit-lcc', 'bici']
    for i, k in enumerate(order): worker.meta[k]['savedAt'] = '2026-10-20T%02d:00:00Z' % (12 - i)
    worker.meta['docs']['savedAt'] = '2026-10-20T13:00:00Z'                 # newest save, yet no Docs tile (inside Do it!)
    if layout is not None: worker.meta['hub-layout'] = {'savedAt': layout_at, 'hub': layout}

@test
def hub_order_pins_and_more(b):
    P = periods_now(); worker = FakeWorker(); seed_ordered(worker, P, {'pins': ['calc', 'notes', 'docs', 'planner'], 'more': ['kals', 'strat']})   # 'docs', 'planner': retired ids in an old layout
    del worker.meta['kalstrack']['hub']                                     # More tile without summary
    worker.store['kalstrack'] = json.dumps({'v': 2, 'settings': {}, 'weeks': {}, 'hub': {'wk': '2026-10-12', 'v': 'wait', 'vt': 'Collecting data', 'mt': 2700}})
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    expect = ['calc', 'notes', 'tracker', 'workout', 'lukas', 'fire', 'bici']
    assert wait_until(pg, lambda: pg.evaluate(ORDER_JS) == expect), f'order: {pg.evaluate(ORDER_JS)}'
    assert pg.evaluate("document.querySelector('#more-count').textContent") == '2'
    assert not pg.query_selector('#more-tiles .tile'), 'More must start collapsed'
    assert 'kalstrack' not in worker.keys('GET'), 'collapsed More tile must not be fetched'
    pg.click('#more-head')
    assert wait_until(pg, lambda: '2.700 kcal' in (pg.evaluate("document.getElementById('stats-kals')?.textContent") or '')), 'More tile not loaded on expand'
    assert 'kalstrack' in worker.keys('GET')
    assert pg.evaluate("[...document.querySelectorAll('#more-tiles .tile')].map(e => e.dataset.id)") == ['kals', 'strat']
    assert pg.url.endswith('index.html'), 'More toggle must not navigate'
    assert not errs, errs
    ctx.close()

@test
def hub_pin_tap_never_opens_widget(b):
    P = periods_now(); worker = FakeWorker(); seed_ordered(worker, P)
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: pg.evaluate(ORDER_JS)[0] == 'kals')
    pg.click('.tile-fire .tile-pin')
    pg.wait_for_timeout(200)
    assert pg.url.endswith('index.html'), f'pin tap navigated to {pg.url}'
    assert pg.evaluate(ORDER_JS)[0] == 'fire', 'pinned tile must go on top immediately'
    assert wait_until(pg, lambda: 'hub-layout' in worker.store, 4), 'layout not synced'
    assert worker.posted('hub-layout')['hub'] == {'pins': ['fire'], 'more': []}
    pg.click('.tile-fire .tile-pin')
    assert wait_until(pg, lambda: worker.posted('hub-layout')['hub']['pins'] == [], 4), 'unpin not synced'
    assert pg.evaluate(ORDER_JS)[0] == 'kals'
    writes = [1 for m, p, _ in worker.log if m == 'POST' and p == '/data/hub-layout']
    assert len(writes) == 2, f'expected one write per change, got {len(writes)}'
    assert not errs, errs
    ctx.close()

def long_drag(pg, src_sel, to):
    pg.evaluate("s => document.querySelector(s).scrollIntoView({block: 'center'})", src_sel); pg.wait_for_timeout(100)
    bx = pg.query_selector(src_sel).bounding_box()
    pg.mouse.move(bx['x'] + 40, bx['y'] + 40); pg.mouse.down(); pg.wait_for_timeout(650)
    pg.mouse.move(bx['x'] + 80, bx['y'] + 60, steps=4)
    to(); pg.mouse.up(); pg.wait_for_timeout(300)

@test
def hub_long_press_drag(b):
    P = periods_now(); worker = FakeWorker(); seed_ordered(worker, P, {'pins': ['notes'], 'more': []})
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html'); pg.set_viewport_size({'width': 1070, 'height': 596})
    assert wait_until(pg, lambda: pg.evaluate(ORDER_JS)[0] == 'notes')
    # Workout → right half of the pinned Do it! → pinned after it
    def onto_notes_right():
        r = pg.query_selector('.tile-notes').bounding_box()
        pg.mouse.move(r['x'] + r['width'] * 0.8, r['y'] + r['height'] / 2, steps=8)
    long_drag(pg, '.tile-workout', onto_notes_right)
    assert pg.evaluate(ORDER_JS)[:2] == ['notes', 'workout'], pg.evaluate(ORDER_JS)
    assert pg.url.endswith('index.html'), 'drag opened the widget'
    # Kals → hold at the bottom edge (auto-scroll) → drop on More
    def to_more():
        for _ in range(40):
            pg.mouse.move(500, 590); pg.wait_for_timeout(50)
            r = pg.evaluate("(() => { const b = document.getElementById('more').getBoundingClientRect(); return b.top < innerHeight - 10 ? [b.left, b.top] : null; })()")
            if r: break
        assert r, 'auto-scroll did not reach the More drop zone'
        # The page keeps auto-scrolling while the finger is near the bottom edge, so follow the zone
        # until it is under the pointer (highlighted) — as a person would — then drop.
        for _ in range(40):
            box = pg.evaluate("(() => { const b = document.getElementById('more').getBoundingClientRect(); return [b.left + 40, Math.min(b.top + 20, innerHeight - 5)]; })()")
            pg.mouse.move(box[0], box[1], steps=2); pg.wait_for_timeout(80)
            if pg.evaluate("document.getElementById('more').classList.contains('drop-more')"):
                pg.wait_for_timeout(150)
                if pg.evaluate("document.getElementById('more').classList.contains('drop-more')"): break
        assert pg.evaluate("document.getElementById('more').classList.contains('drop-more')"), 'More drop zone never highlighted'
    long_drag(pg, '.tile-kals', to_more)
    assert 'kals' not in pg.evaluate(ORDER_JS) and pg.evaluate("document.querySelector('#more-count').textContent") == '1', \
        f'Kals not moved to More: {pg.evaluate(ORDER_JS)}'
    # Workout → onto an unpinned tile → unpinned (back to automatic order)
    def onto_unpinned():
        r = pg.query_selector('.tile-fire').bounding_box()
        pg.mouse.move(r['x'] + 40, r['y'] + 40, steps=8)
    long_drag(pg, '.tile-workout', onto_unpinned)
    assert pg.evaluate(ORDER_JS)[0] == 'notes' and pg.evaluate(ORDER_JS).index('workout') > 1
    assert wait_until(pg, lambda: worker.posted('hub-layout') and worker.posted('hub-layout')['hub'] == {'pins': ['notes'], 'more': ['kals']}, 4), worker.posted('hub-layout')
    # A short tap still opens the widget
    pg.evaluate("document.querySelector('.tile-fire').scrollIntoView({block: 'center'})")
    pg.click('.tile-fire .tile-name'); pg.wait_for_url('**/FIRE_SIM.html', timeout=4000)
    assert not errs, errs
    ctx.close()

@test
def hub_layout_newest_copy_wins(b):
    P = periods_now()
    for local_at, cloud_at, want in (('2026-10-20T09:00:00Z', '2026-10-20T08:00:00Z', ['tracker']),
                                     ('2026-10-20T07:00:00Z', '2026-10-20T08:00:00Z', ['lukas'])):
        worker = FakeWorker(); seed_ordered(worker, P, {'pins': ['lukas'], 'more': []}, cloud_at)
        ctx = new_context(b, worker)
        ctx.add_init_script("localStorage.setItem('lifehub_layout', JSON.stringify({pins:['tracker'],more:[],at:'%s'}))" % local_at)
        pg, errs = open_page(ctx, 'index.html')
        assert wait_until(pg, lambda: pg.evaluate(ORDER_JS)[:1] == want), f'{local_at} vs {cloud_at}: {pg.evaluate(ORDER_JS)}'
        pg.wait_for_timeout(300)
        assert pg.evaluate(ORDER_JS)[:1] == want
        assert not errs, errs
        ctx.close()


# ── Leaving a widget right after an edit (bug 2026-10-21: edit not in the Hub / lost on reopen) ──
DEBOUNCED = {'notes.html': "scheduleCfSave()", 'XPENSES_CALCULATOR.html': "cloudSave()", 'FIRE_SIM.html': "cloudSaveDebounced()",
             'workout_dashboard.html': "cloudSave()", 'kals_track.html': "scheduleCloudsave()", 'bici.html': "scheduleCloudsave()",
             'lukas_analyzer.html': "debouncedCloudSave()", 'WEEK_PLANNER.html': "#clearbtn"}

# Over http like the real site: under file:// Chromium sometimes does not show the next page a
# localStorage write made just before navigating (measured ~1/30), which made these tests flaky.
@test
def edit_then_leave_at_once_reaches_cloud(b):
    keys = {f: w['key'] for f, w in widget_info().items()}
    assert set(DEBOUNCED) | {'XPENSE_TRACKER.html'} == {f for f, k in keys.items() if k}, 'new widget with cloud sync: add it to DEBOUNCED'
    with Server() as srv:
      for f, trig in DEBOUNCED.items():
        worker = FakeWorker(); ctx = new_context(b, worker)
        pg, errs = open_page(ctx, srv.base + f)
        assert wait_until(pg, lambda: keys[f] in worker.keys('GET')), f'{f}: no load'
        pg.wait_for_timeout(300)
        if trig.startswith('#'): pg.click(trig)
        else: pg.evaluate(trig)                                   # a save is now waiting ~3 s
        assert pg.evaluate(f"localStorage.getItem('lifesync_pending_{keys[f]}')") is not None, f'{f}: edit not kept as pending at once'
        pg.wait_for_timeout(300)
        pg.goto(srv.base + 'index.html')                          # the owner taps the Hub icon
        assert wait_until(pg, lambda: keys[f] in worker.keys('POST'), 5), f'{f}: edit lost when leaving before the save delay'
        assert not errs, f'{f}: {errs}'
        ctx.close()

@test
def edit_left_offline_is_kept_and_pushed(b):
  with Server() as srv:
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, srv.base + 'XPENSES_CALCULATOR.html'); wait_until(pg, lambda: 'xpenses-calculator' in worker.keys('GET'))
    pg.evaluate("states.now.salary = 1000; saveLocal('now'); render('now')")
    assert wait_until(pg, lambda: (worker.posted('xpenses-calculator') or {}).get('now', {}).get('salary') == 1000, 6)
    pg.evaluate("states.now.salary = 7777; saveLocal('now'); render('now')")
    worker.offline = True                                        # the request made while leaving never arrives
    pg.click('a.home-link'); pg.wait_for_url('**/index.html'); pg.wait_for_timeout(800)
    # The tile shows this device's newer summary (salary 7777), not the synced one (salary 1000) — no reliance on defaults
    local = pg.evaluate("LifeSync.localHub('xpenses-calculator').hub.now.leftover")
    assert local != worker.posted('xpenses-calculator')['hub']['now']['leftover'], 'local summary is not the newer edit'
    assert pg.evaluate("v => fmt(v)", local) in stats_text(pg, 'calc'), \
        'Hub must show the unsynced edit from this device'
    worker.offline = False
    pg.goto(srv.base + 'XPENSES_CALCULATOR.html'); pg.wait_for_timeout(1500)
    assert pg.evaluate("states.now.salary") == 7777, 'reopening the widget loaded the older cloud copy over the edit'
    assert worker.posted('xpenses-calculator')['now']['salary'] == 7777, 'edit not pushed after reconnect'
    assert not errs, errs
    ctx.close()

@test
def hub_prefers_newer_summary_of_this_device(b):
    P = periods_now()
    for local_at, want, other in (('2026-10-20T09:00:00Z', '999', '111'), ('2026-10-20T07:00:00Z', '111', '999')):
        worker = FakeWorker(); seed_hub(worker, P)
        worker.meta['xpenses-calculator'] = {'savedAt': '2026-10-20T08:00:00Z', 'hub': {'now': {'leftover': 111}, 'fire': {'leftover': 0}}}
        ctx = new_context(b, worker)
        ctx.add_init_script("localStorage.setItem('lifesync_hub_xpenses-calculator', JSON.stringify({savedAt:'%s', hub:{now:{leftover:999},fire:{leftover:0}}}))" % local_at)
        pg, errs = open_page(ctx, 'index.html')
        assert wait_until(pg, lambda: not pg.query_selector('.tile.loading') and want in stats_text(pg, 'calc')), f'{local_at}: {stats_text(pg, "calc")}'
        pg.wait_for_timeout(300)
        assert want in stats_text(pg, 'calc') and other not in stats_text(pg, 'calc'), stats_text(pg, 'calc')
        assert not errs, errs
        ctx.close()


# ───────────────────────── runner ─────────────────────────
def water_today(offset=0):
    """Water day key (04:00 Paris cut) for today + offset days, computed outside the page."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    return ((datetime.now(ZoneInfo('Europe/Paris')) - timedelta(hours=4)).date() + timedelta(days=offset)).isoformat()

@test
def hub_water_rules(b):
    worker = FakeWorker(); ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html'); pg.wait_for_timeout(400)
    ev = pg.evaluate
    # a day runs 04:00 → 04:00 Paris time (UTC+1 in winter, UTC+2 in summer)
    assert ev("LifeWater.dayKey(Date.UTC(2026, 11, 17, 2, 59))") == '2026-12-16'
    assert ev("LifeWater.dayKey(Date.UTC(2026, 11, 17, 3, 0))") == '2026-12-17'
    assert ev("LifeWater.dayKey(Date.UTC(2026, 6, 10, 1, 59))") == '2026-07-09'
    assert ev("LifeWater.dayKey(Date.UTC(2026, 6, 10, 2, 0))") == '2026-07-10'
    today, y, d2, d10 = water_today(), water_today(-1), water_today(-2), water_today(-10)
    assert ev("LifeWater.dayKey()") == today
    tot = lambda k=today: ev("k => LifeWater.total(k)", k)
    # header +250: taps in a row are one burst, Undo removes all of it
    for _ in range(3): pg.click('#w-plus')
    assert tot() == 750, tot()
    assert '+750 ml' in ev("document.querySelector('.w-toast').textContent")
    assert ev("document.getElementById('w-ptot').textContent") == '0,75'
    pg.click('.w-toast button')
    assert tot() == 0, 'Undo must remove the whole burst'
    # sheet: +1 L, −250, and −250 never below 0
    pg.click('#w-pill')
    pg.click('.w-btns [data-ml="1000"]'); pg.click('.w-btns [data-ml="-250"]')
    assert tot() == 750, tot()
    for _ in range(5): pg.click('.w-btns [data-ml="-250"]')
    assert tot() == 0, tot()
    # one goal (no per-day control); a new goal keeps past days with water at their old goal
    ev("k => LifeWater.add(2500, k)", y)
    g0 = ev("LifeWater.state().goal")
    assert not pg.query_selector('.w-sheet [data-g]'), 'per-day goal control is gone'
    pg.click('.w-foot [data-dg="1"]')
    assert ev("LifeWater.state().goal") == g0 + 250
    assert ev("k => LifeWater.goalOf(k)", y) == g0, 'past day with water must keep its goal'
    assert ev("k => LifeWater.goalOf(k)", d2) == g0 + 250 and ev("k => LifeWater.goalOf(k)", today) == g0 + 250, 'empty days and today follow the goal'
    pg.click('.w-foot [data-dg="-1"]')
    assert ev("LifeWater.state().goal") == g0
    # v 1 day goals (set by hand) are dropped on load; v 2 ones (frozen goals) are kept
    assert ev("LifeWater.normalize({ v: 1, days: { '2026-01-01': { c: { a: [1, 1] }, g: [2500, 5] } } }).days['2026-01-01'].g") is None
    assert ev("LifeWater.normalize({ v: 2, days: { '2026-01-01': { c: { a: [1, 1] }, g: [2500, 5] } } }).days['2026-01-01'].g") == [2500, 5]
    # past day: tap its bar, the buttons work on that day
    pg.click(f'.w-bar[data-k="{d2}"]'); pg.click('.w-btns [data-ml="500"]')
    assert tot(d2) == 500 and tot() == 0, (tot(d2), tot())
    assert ev("document.getElementById('w-day').textContent") != 'Today'
    # averages: days before today with water only; goal reached over the 7 bars
    ev("k => LifeWater.add(3000, k)", d10)
    ev("k => LifeWater.add(500, k)", y)                                  # y: 3000 = its goal
    pg.click(f'.w-bar[data-k="{y}"]')
    assert ev("LifeWater.avg(7)") == {'ml': 1750, 'days': 2}, ev("LifeWater.avg(7)")
    assert ev("LifeWater.avg(30)") == {'ml': 6500 / 3, 'days': 3}, ev("LifeWater.avg(30)")
    a7 = ev("document.getElementById('w-a7').textContent")
    assert '1,75' in a7 and '2 d' in a7, a7
    assert ev("document.getElementById('w-hit').textContent") == '1 / 7'
    # synced: one counter per device and day
    dev = ev("LifeWater.device()")
    assert wait_until(pg, lambda: (worker.posted('water') or {}).get('days', {}).get(d10)), 'water not synced'
    days = worker.posted('water')['days']
    assert days[y]['c'][dev][0] == 3000 and days[y]['g'][0] == g0 and days[d2]['c'][dev][0] == 500, days
    assert worker.posted('water')['v'] == 2
    pg.keyboard.press('Escape')
    assert ev("document.querySelector('.w-ov').hidden")
    assert not errs, errs
    ctx.close()

@test
def hub_water_merges_devices(b):
    today, y = water_today(), water_today(-1)
    worker = FakeWorker()
    worker.store['water'] = json.dumps({'v': 1, 'goal': 3000, 'gt': 0, 'days': {
        today: {'c': {'other': [500, 2_000_000_000_000]}},
        y: {'c': {'other': [1000, 10], 'mine01': [250, 5]}}}})
    local = {'v': 1, 'goal': 3000, 'gt': 0, 'days': {
        today: {'c': {'mine01': [250, 1_000_000_000_000]}},
        y: {'c': {'other': [400, 5], 'mine01': [300, 20]}}}}             # older copy of the other device, newer own counter
    ctx = new_context(b, worker)
    ctx.add_init_script("localStorage.setItem('water_dev', 'mine01'); localStorage.setItem('water_v1', %s)" % json.dumps(json.dumps(local)))
    pg, errs = open_page(ctx, 'index.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("k => LifeWater.total(k)", today) == 750), ev("k => LifeWater.total(k)", today)
    assert ev("k => LifeWater.total(k)", y) == 1300, 'per device and day the newer counter wins'
    assert wait_until(pg, lambda: (worker.posted('water') or {}).get('days', {}).get(today, {}).get('c', {}).get('mine01')), 'merged copy not uploaded'
    up = worker.posted('water')['days']
    assert up[today]['c']['other'][0] == 500 and up[y]['c']['other'][0] == 1000 and up[y]['c']['mine01'][0] == 300, up
    assert not errs, errs
    ctx.close()
    seed = worker.store['water']                                           # a fresh device only reads
    worker = FakeWorker(); worker.store['water'] = seed
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'index.html')
    assert wait_until(pg, lambda: pg.evaluate("k => LifeWater.total(k)", today) == 750)
    pg.wait_for_timeout(2500)
    assert 'water' not in worker.keys('POST'), 'opening the Hub without taps must not write water'
    assert not errs, errs
    ctx.close()

@test
def kals_water_section(b):
    from datetime import date, timedelta
    T = water_today(); t = date.fromisoformat(T)
    k = lambda n: (t - timedelta(days=n)).isoformat()
    ml = {k(0): 5000, k(1): 3000, k(2): 2000, k(20): 1000}             # today must never count
    mon20 = (t - timedelta(days=20 + (t - timedelta(days=20)).weekday())).isoformat()
    worker = FakeWorker()
    worker.store['kalstrack'] = json.dumps({'v': 2, 'settings': {}, 'weeks': {mon20: {'w': {mon20: 75}, 'kcal': 2200}}})
    worker.store['workout'] = json.dumps({'sessions': [{'d': k(1), 'pu': 10}]})
    worker.store['water'] = json.dumps({'v': 1, 'goal': 3000, 'gt': 0, 'days': {d: {'c': {'aaa': [v, 1]}} for d, v in ml.items()}})
    ctx = new_context(b, worker)
    pg, errs = open_page(ctx, 'kals_track.html')
    ev = pg.evaluate
    assert wait_until(pg, lambda: ev("waterState !== null && document.getElementById('wa-train').textContent !== '—'")), 'water section not rendered'
    st = ev("waterStats(waterState, workoutSessions, LifeWater.dayKey())")
    assert len(st['weeks']) == 12 and st['weeks'][-1]['mon'] == (t - timedelta(days=t.weekday())).isoformat(), st['weeks'][-1]
    assert st['train'] == {'ml': 3000, 'days': 1, 'goal': 3000}, st['train']
    assert st['rest']['ml'] == 1500 and st['rest']['days'] == 2, st['rest']
    m1 = t.replace(day=1)
    inm = [v for d, v in ml.items() if m1.isoformat() <= d < T]
    assert st['month']['days'] == len(inm) and st['elapsed'] == (t - m1).days, st['month']
    assert st['month']['ml'] == (sum(inm) / len(inm) if inm else None), st['month']
    wk = [st['weeks'][i] for i in range(12) if st['weeks'][i]['days']]
    assert sum(w['days'] for w in wk) == 3, 'today and empty days are left out'
    assert ev("document.getElementById('wa-train').textContent") == '3,0 L'
    # check-in line for the week of k(20): read-only, 1 of 7 days, 1,0 L, goal not reached
    pg.click('#btn-edit-last')
    assert wait_until(pg, lambda: 'From Water' in ev("document.getElementById('ci-water').textContent"))
    line = ev("document.getElementById('ci-water').textContent")
    assert line == 'From Water: 1,0 L/day · 1 of 7 days logged · goal reached 0 / 7', line
    pg.wait_for_timeout(500)
    assert 'water' not in worker.keys('POST'), 'Kals must never write water'
    assert not errs, errs
    ctx.close()

def main():
    only = sys.argv[1] if len(sys.argv) > 1 else ''
    chart_js()
    failed = 0
    t0 = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for t in TESTS:
            if only and only not in t.__name__: continue
            s = time.time()
            try:
                t(browser); print(f'  ✓ {t.__name__}  ({time.time() - s:.1f}s)')
            except Exception as e:
                failed += 1
                msg = str(e) or e.__class__.__name__
                print(f'  ✗ {t.__name__}\n      {msg}')
                if not isinstance(e, AssertionError): traceback.print_exc(limit=3)
        browser.close()
    if not only or 'worker' in only:
        r = subprocess.run(['node', os.path.join(ROOT, 'tests', 'worker.test.mjs')])
        failed += r.returncode != 0
    print(f"\n{'FAILED' if failed else 'ALL PASSED'} — {failed} failing, {time.time() - t0:.0f}s")
    sys.exit(1 if failed else 0)

if __name__ == '__main__':
    main()
