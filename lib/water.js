/*
 * Life Hub — water tracker: a pill in the Hub header (+250 button) and a sheet with
 * the day's total, +250 / +500 / +1 L / −250, per-day goal, 7 days, averages.
 * The UI mounts only where the page has <div id="water"> (the Hub). Kals loads this file too,
 * read-only, for normalize/merge/totalIn/goalIn (its Water section): without the slot nothing
 * is mounted, loaded or saved.
 *
 * Cloud key 'water', localStorage 'water_v1':
 *   { v: 1, goal, gt, days: { 'YYYY-MM-DD': { c: { <device id>: [ml, t] }, g?: [goal ml, t] } } }
 * - A day runs 04:00 → 04:00 Paris time (dayKey).
 * - Each device only writes its own counter per day (c[<device>]), so two copies merge
 *   without losing taps: per day and device keep the newer [ml, t]; day goals (g) and the
 *   default goal (goal, gt) likewise. Day total = sum of the counters, never below 0.
 * - Day goal = g if set, else the default goal. Changing the default first freezes it into
 *   past days that have water and no goal of their own, so their "goal reached" never moves.
 * - Averages leave out today (not over) and days with nothing logged.
 */
(function () {
  const LS = 'water_v1', DEV_LS = 'water_dev';
  const CUT_H = 4, DEF_GOAL = 3000, STEP = 250, GOAL_MIN = 500, GOAL_MAX = 6000;
  const BURST_MS = 1500, TOAST_MS = 4000, SAVE_MS = 1500, STALE_MS = 60000;
  const CLOUD = LifeSync.cloud('water');

  // ── data ──────────────────────────────────────────────────────
  const isGoal = v => Number.isFinite(v) && v >= GOAL_MIN && v <= GOAL_MAX;
  const isPair = p => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]);

  function normalize(o) {
    const s = { v: 1, goal: DEF_GOAL, gt: 0, days: {} };
    if (!o || typeof o !== 'object') return s;
    if (isGoal(o.goal)) s.goal = o.goal;
    if (Number.isFinite(o.gt)) s.gt = o.gt;
    const days = o.days && typeof o.days === 'object' ? o.days : {};
    Object.keys(days).forEach(k => {
      const d = days[k];
      if (!/^\d{4}-\d{2}-\d{2}$/.test(k) || !d || typeof d !== 'object') return;
      const e = { c: {} }, c = d.c && typeof d.c === 'object' ? d.c : {};
      Object.keys(c).forEach(id => { if (isPair(c[id])) e.c[id] = [Math.round(c[id][0]), c[id][1]]; });
      if (isPair(d.g) && isGoal(d.g[0])) e.g = [d.g[0], d.g[1]];
      if (Object.keys(e.c).length || e.g) s.days[k] = e;
    });
    return s;
  }

  const newer = (x, y) => !x ? y : !y ? x : (y[1] > x[1] ? y : x);
  function merge(a, b) {
    const s = { v: 1, goal: b.gt > a.gt ? b.goal : a.goal, gt: Math.max(a.gt, b.gt), days: {} };
    new Set([...Object.keys(a.days), ...Object.keys(b.days)]).forEach(k => {
      const da = a.days[k] || { c: {} }, db = b.days[k] || { c: {} }, e = { c: {} };
      new Set([...Object.keys(da.c), ...Object.keys(db.c)]).forEach(id => { e.c[id] = newer(da.c[id], db.c[id]); });
      const g = newer(da.g, db.g);
      if (g) e.g = g;
      s.days[k] = e;
    });
    return s;
  }
  function canon(o) {
    if (Array.isArray(o)) return '[' + o.map(canon).join(',') + ']';
    if (o && typeof o === 'object') return '{' + Object.keys(o).sort().map(k => JSON.stringify(k) + ':' + canon(o[k])).join(',') + '}';
    return JSON.stringify(o);
  }

  function dayKey(ms) {
    return new Date((ms === undefined ? Date.now() : ms) - CUT_H * 3600000).toLocaleDateString('sv-SE', { timeZone: 'Europe/Paris' });
  }
  function shift(k, n) {
    const [y, m, d] = k.split('-').map(Number);
    return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
  }

  function devId() {
    let d = null;
    try { d = localStorage.getItem(DEV_LS); } catch (_) {}
    if (!/^[a-z0-9]{4,12}$/.test(d || '')) {
      d = Math.random().toString(36).slice(2, 8).padEnd(6, '0');
      try { localStorage.setItem(DEV_LS, d); } catch (_) {}
    }
    return d;
  }
  const DEV = devId();

  let state = normalize((() => { try { return JSON.parse(localStorage.getItem(LS)); } catch (_) { return null; } })());
  let lastT = 0;
  const stamp = () => (lastT = Math.max(Date.now(), lastT + 1));

  const totalIn = (s, k) => { const d = s.days[k]; return d ? Math.max(0, Object.values(d.c).reduce((a, p) => a + p[0], 0)) : 0; };
  const goalIn = (s, k) => s.days[k]?.g?.[0] ?? s.goal;
  const total = k => totalIn(state, k);
  const goalOf = k => goalIn(state, k);
  const day = k => (state.days[k] = state.days[k] || { c: {} });

  function add(ml, k) {
    k = k || dayKey();
    if (ml < 0) ml = -Math.min(-ml, total(k));
    if (!ml) return 0;
    const d = day(k), own = d.c[DEV] || [0, 0];
    d.c[DEV] = [own[0] + ml, stamp()];
    commit();
    return ml;
  }
  const clampGoal = v => Math.min(GOAL_MAX, Math.max(GOAL_MIN, Math.round(v / STEP) * STEP));
  function setDayGoal(k, v) {
    v = clampGoal(v);
    if (v === goalOf(k)) return;
    day(k).g = [v, stamp()];
    commit();
  }
  function setDefaultGoal(v) {
    v = clampGoal(v);
    if (v === state.goal) return;
    const today = dayKey();
    Object.keys(state.days).forEach(k => {                    // past days keep the goal they had
      const d = state.days[k];
      if (k < today && !d.g && total(k) > 0) d.g = [state.goal, stamp()];
    });
    state.goal = v; state.gt = stamp();
    commit();
  }

  // averages over the n days before today that have water
  function avg(n) {
    const today = dayKey(); let sum = 0, cnt = 0;
    for (let i = 1; i <= n; i++) { const t = total(shift(today, -i)); if (t > 0) { sum += t; cnt++; } }
    return { ml: cnt ? sum / cnt : null, days: cnt };
  }
  function week() {
    const today = dayKey();
    return [6, 5, 4, 3, 2, 1, 0].map(i => { const k = shift(today, -i); return { k, ml: total(k), goal: goalOf(k) }; });
  }

  // ── sync ──────────────────────────────────────────────────────
  let timer = null, loading = null, loadedAt = 0;
  const payload = () => ({ v: 1, savedAt: new Date().toISOString(), goal: state.goal, gt: state.gt, days: state.days });
  function persist() { try { localStorage.setItem(LS, JSON.stringify(state)); } catch (_) {} }
  function save() {
    timer = null;
    CLOUD.put(payload()).catch(e => console.warn('[Water] sync', e));
  }
  function commit() {
    persist(); render();
    CLOUD.stage(payload());                                   // kept as pending right away (Hub icon / app switch)
    clearTimeout(timer); timer = setTimeout(save, SAVE_MS);
    if (Date.now() - loadedAt > STALE_MS) load();             // pick up other devices; merging never drops this tap
  }
  LifeSync.onLeave(() => { if (timer) { clearTimeout(timer); save(); } });

  function load() {
    if (loading) return loading;
    loading = (async () => {
      try {
        const cloud = normalize(await CLOUD.get());
        const m = merge(state, cloud);
        state = m; loadedAt = Date.now(); persist(); render();
        if (canon(m) !== canon(cloud) && !timer) save();     // this device has something the cloud lacks
      } catch (e) { console.warn('[Water] load', e); }
      finally { loading = null; }
    })();
    return loading;
  }

  // ── UI ────────────────────────────────────────────────────────
  const L = ml => (ml / 1000).toLocaleString('fr-FR', { maximumFractionDigits: 2 });
  const amount = ml => (Math.abs(ml) < 1000 ? Math.abs(ml) + ' ml' : L(Math.abs(ml)) + ' L');
  const DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const dow = k => DOW[new Date(k + 'T12:00:00Z').getUTCDay()];
  function dayLabel(k) {
    const today = dayKey();
    if (k === today) return 'Today';
    if (k === shift(today, -1)) return 'Yesterday';
    const [, m, d] = k.split('-').map(Number);
    return dow(k) + ' ' + d + ' ' + MON[m - 1];
  }

  const CSS = `
  :root { --water: #38bdf8; --water-dim: rgba(56,189,248,0.14); --water-line: rgba(56,189,248,0.4); }
  body.light { --water: #0284c7; --water-dim: rgba(2,132,199,0.1); --water-line: rgba(2,132,199,0.35); }
  .water { display: flex; align-items: center; gap: 8px; align-self: center; position: relative; }
  .water button, .w-sheet button, .w-toast button { font-family: 'DM Mono', monospace; cursor: pointer; -webkit-tap-highlight-color: transparent; }
  .w-pill { display: flex; align-items: center; gap: 8px; height: 34px; padding: 0 12px 0 10px; border-radius: 17px;
    background: var(--surface); border: 1px solid var(--border); color: var(--text); font-size: 12px; transition: border-color .2s; }
  .w-pill:hover { border-color: var(--border-hover); }
  .w-pill b { font-weight: 500; }
  .w-pill .w-of { color: var(--muted); }
  .w-pbar { width: 44px; height: 4px; border-radius: 2px; background: var(--border-hover); overflow: hidden; flex-shrink: 0; }
  .w-pbar i { display: block; height: 100%; width: 0; background: var(--water); border-radius: 2px; transition: width .4s; }
  .w-plus { height: 34px; padding: 0 13px; border-radius: 17px; background: var(--water-dim); border: 1px solid var(--water-line);
    color: var(--water); font-size: 12px; font-weight: 500; transition: transform .1s; }
  .w-plus:active { transform: scale(0.94); }
  .w-bottle { position: relative; width: 12px; height: 19px; border: 1.5px solid var(--water); border-radius: 3px 3px 4px 4px; overflow: hidden; flex-shrink: 0; }
  .w-bottle i { position: absolute; left: 0; right: 0; bottom: 0; height: 0; background: var(--water); transition: height .5s; }
  .w-bubble { position: absolute; right: 6px; top: -18px; font: 500 12px 'DM Mono', monospace; color: var(--water); pointer-events: none; opacity: 0; }
  .w-bubble.go { animation: wUp 1.4s forwards; }
  @keyframes wUp { 0% { opacity: 1; transform: translateY(4px); } 100% { opacity: 0; transform: translateY(-14px); } }
  @media (max-width: 600px) {
    header { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; }   /* logo + date stay on row 1 */
    header > .header-meta { grid-column: 2; grid-row: 1; }
    .water { grid-column: 1 / -1; grid-row: 2; margin-top: 18px; }
    .w-pill { flex: 1; }
    .w-pbar { flex: 1; }
  }
  .w-ov { position: fixed; inset: 0; z-index: 900; background: rgba(0,0,0,0.55); display: flex; align-items: center; justify-content: center; padding: 12px; }
  .w-ov[hidden] { display: none; }
  .w-sheet { width: min(520px, 100%); max-height: calc(100vh - 24px); overflow-y: auto; background: var(--bg2); color: var(--text);
    border: 1px solid var(--border-hover); border-radius: 18px; padding: 14px 18px 14px; font-family: 'DM Sans', sans-serif; }
  .w-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
  .w-title { font: 700 15px 'Syne', sans-serif; color: var(--water); }
  .w-day { font: 11px 'DM Mono', monospace; color: var(--muted); letter-spacing: .05em; }
  .w-x { margin-left: auto; width: 32px; height: 32px; border-radius: 10px; border: 1px solid var(--border); background: var(--surface); color: var(--muted); font-size: 14px; }
  .w-main { display: flex; gap: 18px; align-items: center; }
  .w-big { width: 50px; height: 96px; border-width: 2px; border-radius: 9px 9px 12px 12px; }
  .w-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 10px; }
  .w-total { font-family: 'DM Mono', monospace; color: var(--muted); font-size: 12px; }
  .w-total b { font-size: 28px; font-weight: 500; color: var(--text); margin-right: 4px; }
  .w-btns { display: flex; gap: 6px; flex-wrap: wrap; }
  .w-btns button { flex: 1; min-width: 56px; height: 38px; border-radius: 10px; background: var(--water-dim); border: 1px solid var(--water-line); color: var(--water); font-size: 13px; font-weight: 500; }
  .w-btns button.neg { background: var(--surface); border-color: var(--border); color: var(--muted); }
  .w-btns button:active { transform: scale(0.96); }
  .w-step { display: flex; align-items: center; gap: 6px; font: 11px 'DM Mono', monospace; color: var(--muted); }
  .w-step button { width: 28px; height: 28px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); color: var(--text); font-size: 14px; }
  .w-step span { min-width: 44px; text-align: center; color: var(--text); font-size: 12px; }
  .w-bars { display: flex; gap: 6px; margin-top: 14px; }
  .w-bar { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 3px; padding: 4px 0 3px; border-radius: 9px; border: 1px solid transparent; background: none; color: var(--muted); }
  .w-bar.sel { border-color: var(--water-line); background: var(--water-dim); }
  .w-bar .v { font-size: 10px; color: var(--muted); }
  .w-bar .col { position: relative; width: 60%; height: 70px; }
  .w-bar .col i { position: absolute; left: 0; right: 0; bottom: 0; border-radius: 4px 4px 0 0; background: var(--water-line); transition: height .4s; }
  .w-bar.ok .col i { background: var(--water); }
  .w-bar .col u { position: absolute; left: -3px; right: -3px; border-top: 1.5px dashed var(--subtle); }
  .w-bar .d { font-size: 10px; color: var(--subtle); }
  .w-bar.sel .d { color: var(--water); }
  .w-stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 12px; }
  .w-stat { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px; }
  .w-stat .l { font: 9.5px 'DM Mono', monospace; letter-spacing: .08em; text-transform: uppercase; color: var(--subtle); }
  .w-stat .n { font: 500 16px 'DM Mono', monospace; color: var(--text); margin-top: 2px; }
  .w-link { text-decoration: none; border-color: var(--water-line); }
  .w-link .n { color: var(--water); }
  .w-stat .n small { font-size: 10px; color: var(--subtle); font-weight: 400; margin-left: 3px; }
  .w-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border); flex-wrap: wrap; }
  .w-cut { font: 10px 'DM Mono', monospace; color: var(--subtle); }
  .w-toast { position: fixed; left: 50%; bottom: 20px; transform: translateX(-50%); z-index: 950; display: flex; align-items: center; gap: 14px;
    padding: 9px 10px 9px 16px; border-radius: 12px; background: var(--surface); border: 1px solid var(--water-line); color: var(--text);
    font: 12px 'DM Mono', monospace; box-shadow: 0 8px 24px rgba(0,0,0,0.35); }
  .w-toast[hidden] { display: none; }
  .w-toast button { border: 0; background: var(--water-dim); color: var(--water); border-radius: 8px; padding: 6px 10px; font-size: 12px; font-weight: 500; }
  @media (max-width: 600px) {
    .w-ov { align-items: flex-end; padding: 0; }
    .w-sheet { width: 100%; border-radius: 18px 18px 0 0; max-height: 92vh; padding: 14px 14px 18px; }
    .w-main { gap: 14px; }
    .w-toast { bottom: 14px; }
    .w-ov:not([hidden]) ~ .w-toast { top: 14px; bottom: auto; }   /* sheet covers the bottom */
  }`;

  let root, ov, toastEl, sel = null, burst = null, toastT = null;
  const $ = s => ov.querySelector(s);

  function mount() {
    root = document.getElementById('water');
    if (!root) return;
    const st = document.createElement('style'); st.textContent = CSS; document.head.appendChild(st);
    root.innerHTML =
      '<button class="w-pill" id="w-pill" type="button" aria-label="Water today"><span class="w-bottle"><i></i></span>' +
      '<span><b id="w-ptot">0</b> <span class="w-of">/ <span id="w-pgoal">3</span> L</span></span><span class="w-pbar"><i></i></span></button>' +
      '<button class="w-plus" id="w-plus" type="button" aria-label="Add 250 ml">+250</button><span class="w-bubble" id="w-bubble"></span>';
    ov = document.createElement('div'); ov.className = 'w-ov'; ov.hidden = true;
    ov.innerHTML =
      '<div class="w-sheet" role="dialog" aria-modal="true" aria-label="Water">' +
      '<div class="w-head"><span class="w-title">💧 Water</span><span class="w-day" id="w-day"></span>' +
      '<button class="w-x" type="button" aria-label="Close">✕</button></div>' +
      '<div class="w-main"><span class="w-bottle w-big"><i></i></span><div class="w-info">' +
      '<div class="w-total"><b id="w-tot">0</b><span id="w-of"></span></div>' +
      '<div class="w-btns"><button type="button" data-ml="250">+250</button><button type="button" data-ml="500">+500</button>' +
      '<button type="button" data-ml="1000">+1 L</button><button type="button" data-ml="-250" class="neg" aria-label="Remove 250 ml">−250</button></div>' +
      '<div class="w-step">Goal <button type="button" data-g="-1" aria-label="Lower this day\'s goal">−</button><span id="w-dgoal"></span>' +
      '<button type="button" data-g="1" aria-label="Raise this day\'s goal">+</button></div></div></div>' +
      '<div class="w-bars" id="w-bars"></div>' +
      '<div class="w-stats"><div class="w-stat"><div class="l">7-day avg</div><div class="n" id="w-a7"></div></div>' +
      '<div class="w-stat"><div class="l">Goal reached</div><div class="n" id="w-hit"></div></div>' +
      '<a class="w-stat w-link" href="kals_track.html"><div class="l">History</div><div class="n">Kals →</div></a></div>' +
      '<div class="w-foot"><div class="w-step">Default goal <button type="button" data-dg="-1" aria-label="Lower default goal">−</button>' +
      '<span id="w-def"></span><button type="button" data-dg="1" aria-label="Raise default goal">+</button></div>' +
      '<span class="w-cut">Days start at 04:00</span></div></div>';
    document.body.appendChild(ov);
    toastEl = document.createElement('div'); toastEl.className = 'w-toast'; toastEl.hidden = true;
    toastEl.innerHTML = '<span></span><button type="button">Undo</button>';
    document.body.appendChild(toastEl);

    document.getElementById('w-plus').addEventListener('click', () => tap(250, dayKey(), true));
    document.getElementById('w-pill').addEventListener('click', open);
    ov.addEventListener('click', e => {
      const b = e.target.closest('button');
      if (e.target === ov || b?.classList.contains('w-x')) return close();
      if (!b) return;
      if (b.dataset.ml) tap(+b.dataset.ml, sel, false);
      else if (b.dataset.g) setDayGoal(sel, goalOf(sel) + STEP * b.dataset.g);
      else if (b.dataset.dg) setDefaultGoal(state.goal + STEP * b.dataset.dg);
      else if (b.dataset.k) { sel = b.dataset.k; render(); }
    });
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && !ov.hidden) close(); });
    toastEl.querySelector('button').addEventListener('click', undo);
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') { render(); load(); } });
    window.addEventListener('pageshow', e => { if (e.persisted) { render(); load(); } });
    setInterval(render, 60000);                               // 04:00 rolls the day over while the Hub stays open
    render();
    load();
  }

  function tap(ml, k, fromPill) {
    const got = add(ml, k);
    if (got <= 0) { if (got < 0) { burst = null; toast('−' + amount(got) + ' · ' + dayLabel(k), false); } return; }
    if (burst && burst.k === k && Date.now() - burst.at < BURST_MS) burst.ml += got;
    else burst = { k, ml: got };
    burst.at = Date.now();
    if (fromPill) {
      const b = document.getElementById('w-bubble');
      b.textContent = '+' + burst.ml; b.classList.remove('go'); void b.offsetWidth; b.classList.add('go');
    }
    toast('+' + amount(burst.ml) + ' · ' + dayLabel(k), true);
  }
  function undo() {
    if (burst) { add(-burst.ml, burst.k); burst = null; }
    toast('Undone', false);
  }
  function toast(text, canUndo) {
    toastEl.firstChild.textContent = text;
    toastEl.lastChild.hidden = !canUndo;
    toastEl.hidden = false;
    clearTimeout(toastT);
    toastT = setTimeout(() => { toastEl.hidden = true; burst = null; }, TOAST_MS);
  }
  function open() { sel = dayKey(); ov.hidden = false; render(); load(); }
  function close() { ov.hidden = true; }

  function fill(el, ml, goal) { el.style.height = Math.min(100, goal ? ml / goal * 100 : 0) + '%'; }

  function render() {
    if (!root) return;
    const today = dayKey(), t = total(today), g = goalOf(today);
    document.getElementById('w-ptot').textContent = L(t);
    document.getElementById('w-pgoal').textContent = L(g);
    fill(root.querySelector('.w-bottle i'), t, g);
    root.querySelector('.w-pbar i').style.width = Math.min(100, t / g * 100) + '%';
    if (ov.hidden) return;
    if (!sel || sel > today || sel < shift(today, -6)) sel = today;
    const st = total(sel), sg = goalOf(sel);
    $('#w-day').textContent = dayLabel(sel);
    $('#w-tot').textContent = L(st) + ' L';
    $('#w-of').textContent = '/ ' + L(sg) + ' L · ' + Math.round(st / sg * 100) + ' %';
    fill($('.w-big i'), st, sg);
    $('#w-dgoal').textContent = L(sg) + ' L';
    $('#w-def').textContent = L(state.goal) + ' L';
    const wk = week(), top = Math.max(...wk.map(d => Math.max(d.ml, d.goal))) * 1.08;
    $('#w-bars').innerHTML = wk.map(d =>
      `<button type="button" class="w-bar${d.k === sel ? ' sel' : ''}${d.ml >= d.goal ? ' ok' : ''}" data-k="${d.k}" aria-label="${dayLabel(d.k)}: ${L(d.ml)} L">` +
      `<span class="v">${d.ml ? L(d.ml) : '–'}</span><span class="col"><i style="height:${d.ml / top * 100}%"></i>` +
      `<u style="bottom:${d.goal / top * 100}%"></u></span><span class="d">${d.k === today ? 'Today' : dow(d.k)}</span></button>`).join('');
    const a7 = avg(7);
    const avgTxt = a => a.ml === null ? '—' : L(Math.round(a.ml / 10) * 10) + ' L<small>' + a.days + ' d</small>';
    $('#w-a7').innerHTML = avgTxt(a7);
    $('#w-hit').textContent = wk.filter(d => d.ml >= d.goal).length + ' / 7';
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
  else mount();

  // For tests and the console
  window.LifeWater = {
    dayKey, shift, total, goalOf, totalIn, goalIn, add, setDayGoal, setDefaultGoal, avg, week, merge, normalize, load, open, close,
    state: () => state, device: () => DEV,
  };
})();
