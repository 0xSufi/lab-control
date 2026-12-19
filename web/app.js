'use strict';
/* LAB//CONTROL — front end.  Vanilla JS, no build step. */

const S = {
  cfg: null, hosts: {}, models: [], tasks: {}, events: [], alerts: [], schemas: {},
  q: '', rt: 'all', drag: null, token: localStorage.getItem('labctlToken') || '',
};
const BAY = {};               // host id -> { el, r: {refs} }
const RT_LABEL = { llamacpp: 'LLAMA.CPP', ds4: 'DS4', strata: 'STRATA', jev: 'JEV', ollama: 'OLLAMA', vllm: 'VLLM' };
const HIST = 300;

/* ───────────── utils ───────────── */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
function bytes(n, d = 1) {
  if (n == null || isNaN(n)) return '—';
  const u = ['B', 'K', 'M', 'G', 'T']; let i = 0;
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(n >= 100 ? 0 : d)) + u[i];
}
const gib = (n, d = 1) => (n / 2 ** 30).toFixed(d);
const mibG = (m, d = 1) => (m / 1024).toFixed(d);
function dur(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return `${d}d${String(h).padStart(2, '0')}h`;
  if (h) return `${h}h${String(m).padStart(2, '0')}m`;
  if (m) return `${m}m${String(s % 60).padStart(2, '0')}s`;
  return `${s}s`;
}
const hms = ts => new Date(ts * 1000).toISOString().slice(11, 19);
const hostCfg = id => S.cfg.hosts.find(h => h.id === id) || { id, label: id, callsign: id };
const now = () => Date.now() / 1000;

async function api(path, body, method) {
  const opt = { method: method || (body ? 'POST' : 'GET'), headers: { 'X-Labctl': '1' } };
  if (S.token) opt.headers['X-Labctl-Token'] = S.token;
  if (body) { opt.body = JSON.stringify(body); opt.headers['Content-Type'] = 'application/json'; }
  const r = await fetch(path, opt);
  if (r.status === 401) {
    const t = prompt('LAB//CONTROL access token'); if (t) { S.token = t; localStorage.setItem('labctlToken', t); return api(path, body, method); }
  }
  let j = {};
  try { j = await r.json(); } catch (e) { /* non-json */ }
  if (!r.ok || j.error) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
const tokq = (sep = '&') => S.token ? `${sep}token=${encodeURIComponent(S.token)}` : '';
function toast(msg, kind = '') {
  const t = document.createElement('div');
  t.className = 'toast ' + kind; t.textContent = msg;
  $('#toasts').appendChild(t);
  setTimeout(() => { t.style.transition = 'opacity .4s'; t.style.opacity = 0; setTimeout(() => t.remove(), 400); }, kind === 'err' ? 7000 : 3500);
}
const act = async (p, label) => { try { const r = await p; if (label) toast(label, 'ok'); return r; } catch (e) { toast(e.message, 'err'); throw e; } };

/* ───────────── canvas helpers ───────────── */
function fitCanvas(c) {
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if (!w || !h) return null;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  const g = c.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  return { g, w, h };
}
function spark(c, series, o = {}) {
  const f = fitCanvas(c); if (!f) return;
  const { g, w, h } = f; const n = o.n || 120;
  let max = o.max;
  if (!max) { max = 1; for (const s of series) for (const v of s.d.slice(-n)) if (v > max) max = v; max *= 1.15; }
  g.strokeStyle = 'rgba(43,66,58,.55)'; g.lineWidth = 1; g.beginPath(); g.moveTo(0, h - .5); g.lineTo(w, h - .5); g.stroke();
  for (const s of series) {
    const d = s.d.slice(-n); if (d.length < 2) continue;
    const x = i => w - (d.length - 1 - i) * (w / (n - 1));
    const y = v => h - 1 - clamp((v || 0) / max, 0, 1) * (h - 3);
    g.beginPath(); d.forEach((v, i) => i ? g.lineTo(x(i), y(v)) : g.moveTo(x(i), y(v)));
    g.strokeStyle = s.c; g.lineWidth = 1.3; g.shadowColor = s.c; g.shadowBlur = 4; g.stroke(); g.shadowBlur = 0;
    if (s.fill) { g.lineTo(w, h); g.lineTo(x(0), h); g.closePath(); const gr = g.createLinearGradient(0, 0, 0, h); gr.addColorStop(0, s.fill); gr.addColorStop(1, 'transparent'); g.fillStyle = gr; g.fill(); }
  }
}
function heat(u) {
  u = clamp(u / 100, 0, 1);
  if (u < .5) { const t = u / .5; return `rgb(${Math.round(14 + t * 150)},${Math.round(26 + t * 78)},${Math.round(22 - t * 22)})`; }
  const t = (u - .5) / .5; return `rgb(${Math.round(164 + t * 91)},${Math.round(104 + t * 112)},${Math.round(t * 120)})`;
}
function coreGrid(c, cores) {
  const f = fitCanvas(c); if (!f || !cores.length) return;
  const { g, w, h } = f; const n = cores.length;
  const rows = n > 64 ? 4 : n > 16 ? 2 : 1, cols = Math.ceil(n / rows);
  const cw = w / cols, ch = h / rows;
  cores.forEach((u, i) => { g.fillStyle = heat(u); g.fillRect(Math.floor((i % cols) * cw) + 1, Math.floor(Math.floor(i / cols) * ch) + 1, Math.ceil(cw) - 1, Math.ceil(ch) - 1); });
}

/* ───────────── derived data ───────────── */
function gpuList(hid) { return (S.hosts[hid]?.fast?.gpus) || []; }
function hostGpuFree(hid, sel) {
  // MiB of accelerator memory available on selected GPUs (unified memory → system available)
  const h = S.hosts[hid]; const gs = gpuList(hid); let free = 0, unified = false;
  for (const g of gs) {
    if (sel && !sel.includes(g.i)) continue;
    if (g.mt == null) { unified = true; free += (h.fast?.mem?.avail || 0) / 2 ** 20; }
    else free += Math.max(0, g.mt - (g.mu || 0));
  }
  return { free, unified, n: gs.length };
}
function fitFor(model, hid, sel, streaming) {
  const h = S.hosts[hid];
  if (!h || !h.online) return { cls: 'na', label: 'OFFLINE' };
  const need = model.size / 2 ** 20 * 1.06;
  const { free, n } = hostGpuFree(hid, sel);
  const ram = (h.fast?.mem?.avail || 0) / 2 ** 20;
  if (streaming) return { cls: 'ok', label: 'SSD STREAMING', need, free };
  if (!n || (sel && !sel.length)) return ram > need ? { cls: 'tight', label: 'CPU ONLY', need, free: ram } : { cls: 'no', label: 'EXCEEDS RAM', need, free: ram };
  if (need <= free * .97) return { cls: 'ok', label: 'FITS', need, free };
  if (need <= free * 1.08) return { cls: 'tight', label: 'TIGHT', need, free };
  return { cls: 'no', label: 'EXCEEDS VRAM', need, free };
}
function usedPorts(hid) {
  const sl = S.hosts[hid]?.slow; const set = new Set(Object.keys(sl?.ports || {}).map(Number));
  for (const d of sl?.deps || []) set.add(d.spec.port);
  for (const t of Object.values(S.tasks)) if (t.status === 'running' && t.host === hid && t.meta?.port) set.add(t.meta.port);
  return set;
}
function freePort(hid, start) { const u = usedPorts(hid); let p = start; while (u.has(p)) p++; return p; }
function findDep(hid, id) { return (S.hosts[hid]?.slow?.deps || []).find(d => d.spec.id === id); }
function modelByKey(k) { return S.models.find(m => m.key === k); }
function externals(hid) {
  const sv = S.hosts[hid]?.slow?.serving || []; const pids = new Set(sv.map(s => s.pid));
  return sv.filter(s => !pids.has(s.ppid) && s.rt !== 'strata-engine');
}

/* ───────────── header / fleet ───────────── */
function renderFleet() {
  const ids = S.cfg.hosts.map(h => h.id);
  let on = 0, ng = 0, vu = 0, vt = 0, gu = 0, pw = 0, mu = 0, mt = 0, eng = 0, engAll = 0;
  for (const id of ids) {
    const h = S.hosts[id]; if (!h) continue;
    if (h.online) on++;
    if (!h.online || !h.fast) continue;
    mt += h.fast.mem.total; mu += h.fast.mem.total - h.fast.mem.avail;
    for (const g of h.fast.gpus) { ng++; gu += g.u || 0; pw += g.pw || 0; if (g.mt != null) { vt += g.mt; vu += g.mu || 0; } }
    for (const d of h.slow?.deps || []) { engAll++; if (d.state === 'online') eng++; }
    for (const s of externals(id)) { engAll++; if (s.health === 'up') eng++; }
  }
  const crit = S.alerts.filter(a => a.level === 'crit').length;
  let thr = 0, busy = 0, cpw = 0;
  for (const id of ids) { const h = S.hosts[id]; if (!h?.online || !h.fast) continue; const t = h.inv?.threads || h.fast.cores.length; thr += t; busy += h.fast.cpu * t / 100; cpw += h.fast.cpw || 0; }
  const tiles = [
    ['NODES', `${on}<small>/ ${ids.length} online</small>`, on / Math.max(ids.length, 1), on === ids.length ? 'ok' : 'alert', 'compute:fleet'],
    ['CPU', `${busy.toFixed(0)}<small>/ ${thr}<span class="wideonly"> thr</span></small>`, thr ? busy / thr : 0, '', 'compute:fleet'],
    ['GPU LOAD', `${ng ? Math.round(gu / ng) : 0}<small>%<span class="wideonly"> · ${ng} GPU</span></small>`, ng ? gu / ng / 100 : 0, '', 'compute:fleet'],
    ['VRAM', `${mibG(vu, vu >= 10240 ? 0 : 1)}<small>/ ${mibG(vt, 0)} G</small>`, vt ? vu / vt : 0, '', 'compute:tasks'],
    ['MEMORY', `${gib(mu, 0)}<small>/ ${gib(mt, 0)}<span class="wideonly"> G</span></small>`, mt ? mu / mt : 0, '', 'compute:tasks'],
    ['POWER', `${Math.round(pw + cpw)}<small>W</small>`, clamp((pw + cpw) / 2200, 0, 1), '', 'compute:fleet'],
    ['ENGINES', `${eng}<small>/ ${engAll} up</small>`, engAll ? eng / engAll : 0, eng ? 'ok' : '', 'net:balancer'],
    ['ALERTS', `${S.alerts.length}<small>${crit ? crit + ' CRIT' : 'active'}</small>`, null, crit ? 'alert' : (S.alerts.length ? '' : 'ok')],
  ];
  const el = $('#fleet');
  if (el.children.length !== tiles.length) el.innerHTML = tiles.map(() => `<div class="stat"><div class="k"></div><div class="v"></div><div class="bar"><i></i></div></div>`).join('');
  tiles.forEach((t, i) => {
    const d = el.children[i]; d.className = 'stat ' + (t[3] || '') + (t[4] ? ' link' : '');
    if (t[4]) { d.dataset.act = t[4].split(':')[0]; d.dataset.tab = t[4].split(':')[1]; }
    d.children[0].textContent = t[0];
    if (d.children[1].innerHTML !== t[1]) d.children[1].innerHTML = t[1];
    d.children[2].style.display = t[2] == null ? 'none' : '';
    d.children[2].firstChild.style.width = (t[2] || 0) * 100 + '%';
  });
}
function tickClock() {
  const d = new Date();
  $('#clk').textContent = d.toLocaleTimeString('en-GB');
  $('#clkd').textContent = d.toLocaleDateString('en-GB', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' }).toUpperCase() + ' · ' + hms(now()) + 'Z';
}

/* ───────────── armory ───────────── */
function pipLabel(h) { const c = h.callsign || h.id; const m = c.match(/^([A-Za-z])[A-Za-z]*\D*(\d+)$/); return m ? (m[1] + String(+m[2])).toUpperCase() : c.slice(0, 2).toUpperCase(); }
function renderArmory() {
  const chips = [['all', 'ALL'], ['llamacpp', 'LLAMA.CPP'], ['ds4', 'DS4'], ['strata', 'STRATA'], ['jev', 'JEV']];
  $('#rtchips').innerHTML = chips.map(([k, l]) => `<button class="chip ${S.rt === k ? 'on' : ''}" data-rt="${k}" data-act="rt">${l}</button>`).join('');
  const ql = S.q.toLowerCase();
  const hosts = S.cfg.hosts;
  const vis = S.models.filter(m => (!ql || (m.name + ' ' + (m.meta.title || '') + ' ' + m.quant + ' ' + (m.meta.arch || '')).toLowerCase().includes(ql)));
  const main = vis.filter(m => m.role === 'model' && (S.rt === 'all' || m.runtimes.includes(S.rt)));
  const aux = vis.filter(m => m.role !== 'model');
  const card = m => {
    const rt = m.runtimes[0];
    const pips = hosts.map(h => `<span class="pip ${m.loc[h.id] ? 'on' : ''}" title="${esc(h.label)}${m.loc[h.id] ? ': ' + esc(m.loc[h.id].path) : ' — not present'}">${esc(pipLabel(h))}</span>`).join('');
    const bits = [];
    if (m.meta.params) bits.push(esc(m.meta.params));
    if (m.quant) bits.push(esc(m.quant));
    if (m.meta.ctx || m.ctx) bits.push('ctx ' + bytes(+(m.meta.ctx || m.ctx), 0).replace('.0', ''));
    if (m.nparts > 1) bits.push(m.nparts + ' parts');
    if (m.kind === 'jev') { bits.push('System One classifier'); if (m.meta.agree) bits.push('agreement ' + (+m.meta.agree).toFixed(2)); }
    const isAux = m.role !== 'model';
    return `<div class="mcard ${isAux ? 'aux' : ''}" style="--rt:var(--rt-${rt || 'x'})" ${isAux ? '' : `data-drag="model" data-key="${esc(m.key)}"`} title="${esc(m.meta.title || m.name)}">
      ${isAux ? '' : '<span class="grip"></span>'}
      <div class="n">${esc(m.name)}</div>
      <div class="m"><b>${bytes(m.size)}</b>${bits.map(b => `<span>${b}</span>`).join('')}</div>
      <div class="m">${rt ? `<span class="tag ${rt}">${RT_LABEL[rt]}</span>` : `<span class="tag ext">${esc(m.role.toUpperCase())}</span>`}<span class="pips">${pips}</span></div>
    </div>`;
  };
  $('#armory').innerHTML = (main.length ? main.map(card).join('') : `<div class="empty" style="margin:10px">NO WEIGHTS MATCH</div>`)
    + (aux.length ? `<div class="sect">SUPPORT FILES</div>` + aux.map(card).join('') : '');
  const tot = S.models.filter(m => m.role === 'model');
  $('#armcount').textContent = `${tot.length} MODELS · ${bytes(S.models.reduce((a, m) => a + m.size * Object.keys(m.loc).length, 0), 0)} ON DISK`;
}

/* ───────────── bays ───────────── */
function buildBays() {
  const root = $('#bays'); root.innerHTML = '';
  for (const hc of S.cfg.hosts) {
    const el = document.createElement('section');
    el.className = 'panel bay droppable'; el.id = 'bay-' + hc.id; el.dataset.drop = 'host'; el.dataset.host = hc.id;
    root.appendChild(el); BAY[hc.id] = { el, r: {}, sig: '' };
    buildBay(hc.id);
  }
}
function buildBay(hid) {
  const hc = hostCfg(hid), h = S.hosts[hid] || {}, inv = h.inv, b = BAY[hid];
  const gs = gpuList(hid);
  const sig = JSON.stringify([!!inv, inv?.cpu, gs.map(g => g.name), h.online]);
  if (sig === b.sig) return; b.sig = sig;
  const spec = inv ? [`<b>${esc(hc.role || '')}</b>`, esc(inv.cpu.replace(/ \d+-Core Processor/, '').replace('AMD ', '')) + (inv.sockets > 1 ? ` ×${inv.sockets}` : ''),
    `${inv.cores}C/${inv.threads}T`, `${gib(h.fast?.mem?.total || 0, 0)}G RAM`, esc(inv.os.replace(' LTS', '')), esc(inv.arch)].join(' · ') : 'AWAITING UPLINK…';
  b.el.classList.toggle('offline', !h.online);
  b.el.innerHTML = `
    <div class="fit"></div>
    <div class="bh"><span class="led pulse"></span><span class="cs">${esc(hc.callsign || hid)}</span><span class="nm">${esc(hc.label || hid)}</span>
      <span class="meta">${hc.addr_cfg && hc.addr !== hc.addr_cfg ? `<span class="c-amb" title="Found at a new address — lab.json says ${esc(hc.addr_cfg)}${hc.route ? '; ssh now goes to ' + esc(hc.route) : ''}">${esc(hc.addr)} ⇄</span>` : esc(hc.addr || '')}${hc.local ? ' · LOCAL' : ''} · UP <b data-r="up">—</b> · LOAD <b data-r="load">—</b></span>
      <button class="icon" data-act="host-shell" data-host="${hid}" title="Shell on ${esc(hid)}">&gt;_</button>
      <button class="icon" data-act="host" data-host="${hid}" title="Node detail">≡</button></div>
    <div class="spec">${spec}</div>
    <div class="hw"><div>
        <div class="row"><span class="k">CPU</span><canvas class="spark" data-r="cpuspark"></canvas><span class="v" data-r="cpu">—</span></div>
        <canvas class="cores" data-r="cores"></canvas>
        <div class="row"><span class="k">MEM</span><div class="meter seg"><i data-r="membar"></i></div><span class="v" data-r="mem">—</span></div>
        <div class="row"><span class="k">NET</span><canvas class="spark" data-r="netspark"></canvas><span class="v" data-r="net">—</span></div>
        <div class="row"><span class="k">I/O</span><canvas class="spark" data-r="iospark"></canvas><span class="v" data-r="io">—</span></div>
        <div class="disks" data-r="disks"></div>
      </div><div data-r="gpus">${gs.length ? gs.map(g => `
        <div class="gpu" data-drop="gpu" data-host="${hid}" data-gpu="${g.i}">
          <div class="gh"><span class="gi">GPU${g.i}</span><span class="gn">${esc(g.name)}</span><span class="gs" data-r="g${g.i}s"></span></div>
          <div class="gb"><svg class="ring" viewBox="0 0 44 44"><circle class="trk" cx="22" cy="22" r="18" fill="none" stroke-width="4"/>
              <circle class="val" data-r="g${g.i}ring" cx="22" cy="22" r="18" fill="none" stroke-width="4" stroke-dasharray="113.1" stroke-dashoffset="113.1" transform="rotate(-90 22 22)"/>
              <text x="22" y="26.5" text-anchor="middle" data-r="g${g.i}u">0</text></svg>
            <div><div class="row"><span class="k">${g.mt == null ? 'UMA' : 'VRAM'}</span><div class="meter seg cy"><i data-r="g${g.i}bar"></i></div><span class="v" data-r="g${g.i}mem">—</span></div>
              <div class="row"><span class="k">UTIL</span><canvas class="spark" data-r="g${g.i}spark"></canvas></div>
              <div class="row"><span class="k">PWR</span><div class="meter"><i data-r="g${g.i}pbar"></i></div><span class="v" data-r="g${g.i}clk"></span></div></div></div>
          <div class="procs" data-r="g${g.i}procs"></div>
        </div>`).join('') : `<div class="empty">${h.online ? 'NO ACCELERATOR' : 'NO SIGNAL'}</div>`}</div></div>
    <div class="serving" data-r="serving"></div>`;
  b.r = {}; $$('[data-r]', b.el).forEach(e => b.r[e.dataset.r] = e);
  updateFast(hid); updateSlow(hid);
}
function updateFast(hid) {
  const h = S.hosts[hid], b = BAY[hid]; if (!h || !b || !h.fast) return;
  const f = h.fast, r = b.r, hist = h.hist;
  if (!r.cpu) return;
  r.cpu.innerHTML = `${f.cpu.toFixed(0)}%${f.temp ? ` <small>${Math.round(f.temp)}°C</small>` : ''}${f.cpw != null ? ` <small>${Math.round(f.cpw)}W</small>` : ''}`;
  r.load.textContent = (f.load[0] ?? 0).toFixed(2);
  r.up.textContent = h.inv ? dur(now() - h.inv.boot) : '—';
  spark(r.cpuspark, [{ d: hist.map(x => x[1]), c: '#ffb000', fill: 'rgba(255,176,0,.22)' }], { max: 100 });
  coreGrid(r.cores, f.cores);
  const mp = 100 * (1 - f.mem.avail / Math.max(f.mem.total, 1));
  r.membar.style.width = mp + '%'; r.membar.parentNode.className = 'meter seg ' + (mp > 92 ? 'hot' : mp > 80 ? 'warm' : '');
  r.mem.innerHTML = `${gib(f.mem.total - f.mem.avail, 0)}<small>/${gib(f.mem.total, 0)}G</small>`;
  r.net.innerHTML = `<small>↓</small>${bytes(f.rx)} <small>↑</small>${bytes(f.tx)}`;
  spark(r.netspark, [{ d: hist.map(x => x[3]), c: '#3dff9e' }, { d: hist.map(x => x[4]), c: '#59d4ff' }]);
  if (r.io) { r.io.innerHTML = `<small>R</small>${bytes(f.ior)} <small>W</small>${bytes(f.iow)}`; spark(r.iospark, [{ d: hist.map(x => x[10]), c: '#3dff9e' }, { d: hist.map(x => x[11]), c: '#ffb000' }]); }
  f.gpus.forEach((g, k) => {
    const i = g.i; if (!r[`g${i}u`]) return;
    const u = g.u || 0;
    r[`g${i}u`].textContent = Math.round(u);
    r[`g${i}ring`].style.strokeDashoffset = 113.1 * (1 - u / 100);
    const hot = (g.temp || 0) >= 80;
    r[`g${i}s`].innerHTML = `<b class="${hot ? 'hot' : ''}">${g.temp ?? '—'}°C</b>${g.fan != null ? ` · FAN <b>${Math.round(g.fan)}%</b>` : ''}${g.clk ? `<span class="wideonly"> · ${Math.round(g.clk)}MHz</span>` : ''}`;
    let used, tot;
    if (g.mt == null) { tot = f.mem.total / 2 ** 20; used = (f.mem.total - f.mem.avail) / 2 ** 20; } else { tot = g.mt; used = g.mu || 0; }
    const p = 100 * used / Math.max(tot, 1);
    r[`g${i}bar`].style.width = p + '%'; r[`g${i}bar`].parentNode.className = 'meter seg ' + (p > 93 ? 'hot' : 'cy');
    r[`g${i}mem`].innerHTML = `${mibG(used)}<small>/${mibG(tot, 0)}G</small>`;
    const cap = g.pl || (g.mt == null ? 140 : 350), pp = clamp(100 * (g.pw || 0) / cap, 0, 100);
    r[`g${i}pbar`].style.width = pp + '%'; r[`g${i}pbar`].parentNode.className = 'meter ' + (pp > 92 ? 'hot' : pp > 70 ? 'warm' : '');
    r[`g${i}clk`].innerHTML = `${g.pw != null ? Math.round(g.pw) : '—'}<small>${g.pl ? '/' + Math.round(g.pl) : ''}W</small>`;
    spark(r[`g${i}spark`], [{ d: hist.map(x => (x[7] || [])[k]), c: '#59d4ff', fill: 'rgba(89,212,255,.2)' }], { max: 100 });
  });
}
function depCard(hid, d) {
  const s = d.spec, st = d.state, on = st === 'online' || st === 'loading';
  return `<div class="dep s-${st}" style="--rt:var(--rt-${s.runtime})" data-drag="dep" data-act="dep" data-host="${hid}" data-id="${esc(s.id)}" title="${esc(s.cmd || '')}">
    <div class="d1"><span class="led"></span><span class="n">${esc(s.name)}</span><span class="tag ${s.runtime}">${RT_LABEL[s.runtime] || s.runtime}</span></div>
    <div class="d2"><span class="st">${d.crashloop ? 'CRASH-LOOP' : st.toUpperCase()}</span><b>:${s.port}</b>${d.vram ? `<span>${mibG(d.vram)}G</span>` : (d.rss ? `<span>${bytes(d.rss)}</span>` : '')}${d.since && st === 'online' ? `<span>${dur(now() - d.since)}</span>` : ''}${d.gpus?.length ? `<span>G${d.gpus.join(',')}</span>` : ''}
      <span class="acts"><button data-act="dep-toggle" data-host="${hid}" data-id="${esc(s.id)}" title="${on ? 'Stop' : 'Start'}">${on ? '■' : '▶'}</button><button data-act="dep-restart" data-host="${hid}" data-id="${esc(s.id)}" title="Restart">↻</button></span></div>
    ${st === 'loading' || st === 'stopping' ? '<div class="loadbar"></div>' : ''}</div>`;
}
function extCard(hid, s) {
  const st = s.health === 'up' ? 'online' : s.health === 'loading' ? 'loading' : 'stopped';
  const nm = s.alias || (s.served || []).slice(0, 2).join(' + ') || (s.model || '').split('/').pop() || s.rt;
  return `<div class="dep ext s-${st}" style="--rt:var(--rt-${s.rt})" data-act="ext" data-host="${hid}" data-pid="${s.pid}" title="${esc(s.cmd)}">
    <div class="d1"><span class="led"></span><span class="n">${esc(nm)}</span><span class="tag ext">${esc(RT_LABEL[s.rt] || s.rt)}</span></div>
    <div class="d2"><span class="st">EXTERNAL</span><b>${s.port ? ':' + s.port : ''}</b><span>${esc(s.unit || 'pid ' + s.pid)}</span>${s.vram ? `<span>${mibG(s.vram)}G</span>` : ''}</div></div>`;
}
function updateSlow(hid) {
  const h = S.hosts[hid], b = BAY[hid]; if (!h || !b || !b.r.serving) return;
  const sl = h.slow || {}, r = b.r;
  // disks
  const ds = (sl.disks || []).filter(d => !d.remote).sort((a, c) => (a.free / a.total) - (c.free / c.total));
  r.disks.innerHTML = ds.slice(0, 3).map(d => {
    const p = 100 * (1 - d.free / Math.max(d.total, 1));
    return `<div class="row" data-act="host" data-host="${hid}" data-tab="disk" style="cursor:pointer" title="${esc(d.dev)} · ${esc(d.fs)} — click for drives and I/O"><span class="k">${esc(d.mnt)}</span><div class="meter ${p >= 95 ? 'hot' : p >= 88 ? 'warm' : 'cool'}"><i style="width:${p}%"></i></div><span class="v">${bytes(d.free, 0)} free</span></div>`;
  }).join('') + (ds.length > 3 ? `<div class="more" data-act="host" data-host="${hid}" data-tab="disk">+ ${ds.length - 3} more volumes</div>` : '');
  // gpu processes
  for (const g of gpuList(hid)) {
    const el = r[`g${g.i}procs`]; if (!el) continue;
    const apps = (sl.gpu_apps || []).filter(a => a.gpu === g.i).sort((a, c) => c.mem - a.mem);
    el.innerHTML = apps.length ? apps.slice(0, 4).map(a => `<b>${esc(a.name)}</b> ${a.mem >= 1024 ? mibG(a.mem) + 'G' : Math.round(a.mem) + 'M'}`).join(' · ') : 'no compute processes';
    el.title = apps.map(a => `${a.name} [${a.pid}] ${Math.round(a.mem)} MiB`).join('\n');
  }
  // serving
  const deps = sl.deps || [], ext = externals(hid);
  const pending = Object.values(S.tasks).filter(t => t.status === 'running' && t.host === hid && ['deploy', 'migrate'].includes(t.kind) && !deps.some(d => d.spec.id === t.meta?.dep));
  r.serving.innerHTML = `<div class="lbl">SERVING BAY — ${deps.length + ext.length} ENGINE${deps.length + ext.length === 1 ? '' : 'S'}</div><div class="slots">`
    + deps.map(d => depCard(hid, d)).join('') + ext.map(s => extCard(hid, s)).join('')
    + pending.map(t => `<div class="dep s-loading" data-act="task" data-id="${t.id}"><div class="d1"><span class="led"></span><span class="n">${esc(t.title)}</span></div><div class="d2"><span class="st">INBOUND</span><span>${esc(t.step || '')}</span></div><div class="loadbar"></div></div>`).join('')
    + `</div>` + (!deps.length && !ext.length && !pending.length ? `<div class="empty">${h.online ? 'BAY EMPTY — DROP A MODEL HERE TO SERVE' : 'NODE OFFLINE'}</div>` : '');
}

/* ───────────── topology ───────────── */
/* ───────────── right column ───────────── */
function renderTasks() {
  const ts = Object.values(S.tasks).sort((a, b) => b.started - a.started);
  const run = ts.filter(t => t.status === 'running').length;
  $('#opcount').textContent = run ? `${run} ACTIVE` : (ts.length ? `${ts.length} LOGGED` : 'IDLE');
  $('#tasks').innerHTML = ts.length ? ts.slice(0, 14).map(t => {
    const ind = t.status === 'running' && t.progress == null;
    return `<div class="task ${t.status}" data-act="task" data-id="${t.id}">
      <div class="t1"><span class="n">${esc(t.title)}</span><span class="stt">${t.status === 'running' ? (t.progress != null ? Math.round(t.progress * 100) + '%' : 'ACTIVE') : t.status.toUpperCase()}</span></div>
      <div class="t2">${esc(t.status === 'failed' ? t.detail : (t.detail && t.status === 'running' ? t.detail : t.step) || '')}</div>
      <div class="pbar ${ind ? 'ind' : ''}"><i style="width:${t.status === 'running' ? (t.progress ?? 0) * 100 : 100}%"></i></div></div>`;
  }).join('') : `<div class="empty" style="margin:8px;border:0">NO OPERATIONS</div>`;
}
function renderAlerts() {
  const al = [...S.alerts].sort((a, b) => (a.level === 'crit' ? 0 : 1) - (b.level === 'crit' ? 0 : 1));
  $('#alcount').textContent = al.length ? `${al.filter(a => a.level === 'crit').length} CRIT · ${al.filter(a => a.level !== 'crit').length} WARN` : 'ALL CLEAR';
  $('#alerts').innerHTML = al.length ? al.map(a => `<div class="alertrow ${a.level}"><span class="lv">${a.level === 'crit' ? 'CRIT' : 'WARN'}</span><span class="h">${esc(a.host ? hostCfg(a.host).callsign || a.host : 'LAB')}</span><span>${esc(a.msg)}</span></div>`).join('')
    : `<div class="empty" style="margin:8px;border:0;color:var(--green)">ALL SYSTEMS NOMINAL</div>`;
  const crit = al.filter(a => a.level === 'crit');
  $('#footlab').className = 'lab ' + (crit.length ? 'crit' : ''); $('#footlab').textContent = crit.length ? 'ATTENTION' : 'STATUS';
  const items = al.length ? al.map(a => `<span class="${a.level}">▲ ${esc(a.host ? hostCfg(a.host).callsign || a.host : 'LAB')} · ${esc(a.msg)}</span>`) : ['<span class="okk">● ALL SYSTEMS NOMINAL</span>'];
  const hostBits = S.cfg.hosts.map(hc => { const h = S.hosts[hc.id]; return h?.online && h.fast ? `<span>◆ ${esc(hc.callsign)} CPU ${h.fast.cpu.toFixed(0)}% · MEM ${gib(h.fast.mem.total - h.fast.mem.avail, 0)}G · ${h.fast.gpus.map(g => `GPU${g.i} ${g.u ?? 0}% ${g.temp ?? '—'}°C`).join(' ')}</span>` : `<span class="crit">◆ ${esc(hc.callsign)} OFFLINE</span>`; });
  const html = items.concat(hostBits).join('');
  const el = $('#tickin'); if (el.dataset.sig !== String(al.length) + al.map(a => a.id).join()) { el.dataset.sig = String(al.length) + al.map(a => a.id).join(); el.innerHTML = html; el.style.animationDuration = Math.max(40, html.length / 28) + 's'; }
}
function renderEvents() {
  $('#events').innerHTML = S.events.slice(-80).reverse().map(e => `<div class="ev ${e.level}"><span class="ts">${hms(e.ts)}</span><span class="msg">${e.host ? `<span class="h">${esc(hostCfg(e.host).callsign || e.host)}</span>` : ''}${esc(e.msg)}</span></div>`).join('');
}

/* ───────────── overlays ───────────── */
const STACK = [];
function openModal(html, { cls = '', right = false, onclose } = {}) {
  const v = document.createElement('div'); v.className = 'veil' + (right ? ' right' : '');
  v.innerHTML = `<section class="panel modal ${cls}">${html}</section>`;
  v.addEventListener('mousedown', e => { if (e.target === v) closeModal(v); });
  $('#overlays').appendChild(v);
  const m = { v, el: v.firstChild, onclose, refresh: null };
  STACK.push(m); return m;
}
function closeModal(v) {
  const i = v ? STACK.findIndex(m => m.v === v) : STACK.length - 1; if (i < 0) return;
  const m = STACK.splice(i, 1)[0]; try { m.onclose && m.onclose(); } catch (e) { /* */ } m.v.remove();
}
function confirmBox(title, msg, okLabel, { danger = false, type = null } = {}) {
  return new Promise(res => {
    const m = openModal(`<div class="ph"><span class="tab">${esc(title)}</span><button class="x" data-x>✕</button></div>
      <div class="pb"><div style="font-size:13px;line-height:1.5">${msg}</div>${type ? `<div class="fld" style="margin-top:12px"><label>TYPE <span class="c-amb">${esc(type)}</span> TO CONFIRM</label><input class="inp" data-t autocomplete="off" spellcheck="false"></div>` : ''}</div>
      <div class="mf"><span class="sp"></span><button class="btn ghost" data-x>ABORT</button><button class="btn ${danger ? 'red' : 'go'}" data-ok ${type ? 'disabled' : ''}>${esc(okLabel)}</button></div>`, { cls: '', onclose: () => res(false) });
    m.el.style.width = 'min(520px,92vw)';
    if (type) { const i = $('[data-t]', m.el); i.focus(); i.oninput = () => $('[data-ok]', m.el).disabled = i.value !== type; }
    $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
    $('[data-ok]', m.el).onclick = () => { m.onclose = null; closeModal(m.v); res(true); };
  });
}

/* ───────────── deploy order ───────────── */
function openOrder(o) {
  // o: {mode:'deploy'|'edit'|'migrate', host, model?, dep?, from?, gpu?}
  const F = { mode: o.mode, host: o.host, from: o.from };
  const tgt = S.hosts[o.host], gs = gpuList(o.host);
  if (o.dep) {
    const s = o.dep.spec;
    Object.assign(F, { id: s.id, name: s.name, runtime: s.runtime, model: { ...s.model }, port: s.port, bind: s.bind, opts: { ...s.opts }, extra: s.extra || '',
      env: Object.entries(s.env || {}).map(([k, v]) => `${k}=${v}`).join('\n'), autostart: !!s.autostart, restart: s.restart !== false,
      gpus: o.gpu != null ? [o.gpu] : (o.mode === 'migrate' || !s.gpus ? gs.map(g => g.i) : s.gpus.filter(i => gs.some(g => g.i === i))) });
    const cm = S.models.find(m => m.key === s.model.key) || S.models.find(m => Object.entries(m.loc).some(([h, l]) => h === (o.from || o.host) && l.path === s.model.path));
    F.cat = cm; if (cm) { F.model.key = cm.key; F.model.size = cm.size; }
    if (o.mode === 'migrate') F.port = usedPorts(o.host).has(s.port) ? freePort(o.host, s.port) : s.port;
  } else {
    const m = o.model; F.cat = m;
    const rt = m.runtimes[0];
    Object.assign(F, { name: m.name.replace(/\.gguf$/i, '').slice(0, 48), runtime: rt, model: { key: m.key, name: m.name, path: (m.loc[o.host] || Object.values(m.loc)[0]).path, size: m.size },
      bind: '0.0.0.0', opts: {}, extra: '', env: '', autostart: false, restart: true, gpus: o.gpu != null ? [o.gpu] : gs.map(g => g.i) });
    F.port = freePort(o.host, S.schemas[rt].port);
  }
  const defaults = rt => {
    const d = {}; for (const f of S.schemas[rt].fields) d[f.k] = f.default;
    const m = F.cat;
    if (rt === 'llamacpp' && m?.meta?.ctx && m.meta.ctx < 8192) d.ctx = m.meta.ctx;
    if (rt === 'ds4' && m) {
      const ram = (tgt?.fast?.mem?.total || 0);
      if (m.size > ram * .8) d.ssd_streaming = true;
      if (/mtp/i.test(m.meta.title || '')) d.mtp = true;
    }
    return d;
  };
  F.opts = { ...defaults(F.runtime), ...F.opts };
  const title = { deploy: 'DEPLOY ORDER', edit: 'RECONFIGURE ENGINE', migrate: 'MIGRATION ORDER' }[F.mode];
  const m = openModal('', { cls: 'wide' });
  let pvTimer = null;
  const hc = hostCfg(o.host);

  const visionOpts = (k) => {
    const out = [`<option value="">— none —</option>`];
    for (const v of S.models.filter(x => x.role === 'vision')) {
      const here = v.loc[o.host];
      const src = here ? o.host : Object.keys(v.loc)[0];
      const p = (here || v.loc[src]).path;
      out.push(`<option value="${esc(p)}" data-h="${esc(src)}" ${F.opts[k] === p ? 'selected' : ''}>${esc(v.name)} · ${bytes(v.size)}${here ? '' : ' · transfer from ' + esc(src)}</option>`);
    }
    if (F.opts[k] && !out.some(x => x.includes(`value="${esc(F.opts[k])}"`))) out.push(`<option value="${esc(F.opts[k])}" selected>${esc(F.opts[k])}</option>`);
    return out.join('');
  };
  const field = f => {
    const v = F.opts[f.k];
    if (f.type === 'bool') return `<label class="chk"><input type="checkbox" data-o="${f.k}" ${v ? 'checked' : ''}>${esc(f.label)}</label>`;
    if (f.type === 'enum') return `<div class="fld"><label>${esc(f.label)}</label><select class="inp" data-o="${f.k}">${f.options.map(x => `<option ${x === v ? 'selected' : ''}>${x}</option>`).join('')}</select></div>`;
    if (f.type === 'vision') return `<div class="fld"><label>${esc(f.label)}</label><select class="inp" data-o="${f.k}" data-vision>${visionOpts(f.k)}</select></div>`;
    return `<div class="fld"><label>${esc(f.label)}</label><input class="inp" data-o="${f.k}" ${f.type === 'int' ? `type="number" min="${f.min ?? ''}" max="${f.max ?? ''}"` : ''} value="${esc(v)}"></div>`;
  };
  function render() {
    const sch = S.schemas[F.runtime];
    const rts = F.mode === 'deploy' ? F.cat.runtimes : [F.runtime];
    const srcLbl = F.mode === 'migrate' ? hostCfg(F.from).label : (F.cat ? Object.keys(F.cat.loc).map(h => hostCfg(h).callsign).join(' · ') : '—');
    const ints = sch.fields.filter(f => f.type !== 'bool'), bools = sch.fields.filter(f => f.type === 'bool');
    m.el.innerHTML = `<div class="ph"><span class="tab">${title}</span><span class="sub">${esc(F.id || 'NEW ENGINE')}</span><button class="x" data-x>✕</button></div>
    <div class="pb">
      <div class="order"><div class="box"><div class="k">${F.mode === 'migrate' ? 'FROM NODE' : 'PAYLOAD'}</div><div class="v">${esc(F.mode === 'migrate' ? hostCfg(F.from).label : F.model.name)}</div>
          <div class="s">${[F.mode === 'migrate' ? 'ENGINE ' + esc(F.name) : '', F.model.size ? bytes(F.model.size) : '', F.mode === 'migrate' ? '' : 'HELD BY ' + esc(srcLbl)].filter(Boolean).join(' · ')}</div></div>
        <div class="arr">▶</div>
        <div class="box"><div class="k">TARGET NODE</div><div class="v">${esc(hc.callsign)} · ${esc(hc.label)}</div><div class="s">${esc(hc.addr || '')} · ${esc(tgt?.inv?.cpu || '')}</div></div></div>
      <div data-notes></div>
      <div class="hsep">ACCELERATORS</div>
      <div class="gsel">${gs.map(g => { const fr = g.mt == null ? (tgt.fast.mem.avail / 2 ** 30).toFixed(0) + 'G UNIFIED FREE' : mibG(Math.max(0, g.mt - (g.mu || 0))) + 'G FREE / ' + mibG(g.mt, 0) + 'G';
        return `<div class="gchip ${F.gpus.includes(g.i) ? 'on' : ''}" data-g="${g.i}"><div class="a">GPU${g.i} · ${esc(g.name)}</div><div class="b">${fr} · ${g.u ?? 0}% BUSY</div></div>`; }).join('')}
        <div class="gchip ${F.gpus.length ? '' : 'on'}" data-g="cpu"><div class="a">CPU ONLY</div><div class="b">${gib(tgt?.fast?.mem?.avail || 0, 0)}G RAM FREE</div></div></div>
      <div data-fit></div>
      <div class="hsep">ENGINE</div>
      <div class="grid3">
        <div class="fld"><label>RUNTIME</label><select class="inp" data-f="runtime" ${rts.length < 2 ? 'disabled' : ''}>${rts.map(r => `<option value="${r}" ${r === F.runtime ? 'selected' : ''}>${esc(S.schemas[r].label)}</option>`).join('')}</select></div>
        <div class="fld"><label>ENGINE NAME</label><input class="inp" data-f="name" value="${esc(F.name)}" spellcheck="false"></div>
        <div class="fld"><label>PORT</label><input class="inp" data-f="port" type="number" min="1024" max="65535" value="${F.port}"></div>
        <div class="fld"><label>EXPOSURE</label><select class="inp" data-f="bind"><option value="0.0.0.0" ${F.bind === '0.0.0.0' ? 'selected' : ''}>LAN · 0.0.0.0</option><option value="127.0.0.1" ${F.bind === '127.0.0.1' ? 'selected' : ''}>LOOPBACK ONLY · 127.0.0.1</option></select></div>
        ${ints.map(field).join('')}
      </div>
      <div class="grid3" style="margin-top:10px">${bools.map(field).join('')}
        <label class="chk"><input type="checkbox" data-f="restart" ${F.restart ? 'checked' : ''}>AUTO-RESTART ON FAILURE</label>
        <label class="chk"><input type="checkbox" data-f="autostart" ${F.autostart ? 'checked' : ''}>START ON NODE BOOT</label>
        ${F.mode === 'migrate' ? `<label class="chk"><input type="checkbox" data-f="stop_first" ${F.stop_first ? 'checked' : ''}>STOP SOURCE BEFORE START</label>` : ''}
      </div>
      <div class="grid2" style="margin-top:10px">
        <div class="fld"><label>EXTRA ARGUMENTS</label><input class="inp" data-f="extra" value="${esc(F.extra)}" placeholder="--flag value" spellcheck="false"></div>
        <div class="fld"><label>ENVIRONMENT (KEY=VALUE per line)</label><textarea class="inp" data-f="env" rows="1" spellcheck="false" style="min-height:31px">${esc(F.env)}</textarea></div>
      </div>
      <div class="hsep">LAUNCH COMMAND</div><div class="cmd" data-cmd>…</div>
    </div>
    <div class="mf"><span class="c-dim" style="font-size:11px">unit labctl-${esc(F.id || '<id>')}.service · systemd --user on ${esc(o.host)}</span><span class="sp"></span>
      <button class="btn ghost" data-x>ABORT</button>
      ${F.mode === 'edit' ? '<button class="btn" data-go="save">SAVE ONLY</button>' : ''}
      <button class="btn go" data-go="run">${{ deploy: 'EXECUTE DEPLOY', edit: 'APPLY + RESTART', migrate: 'EXECUTE MIGRATION' }[F.mode]}</button></div>`;
    $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
    $$('[data-g]', m.el).forEach(c => c.onclick = () => {
      if (c.dataset.g === 'cpu') F.gpus = []; else { const i = +c.dataset.g; F.gpus = F.gpus.includes(i) ? F.gpus.filter(x => x !== i) : [...F.gpus, i].sort(); }
      render();
    });
    $$('[data-go]', m.el).forEach(b => b.onclick = () => submit(b.dataset.go));
    fit(); preview();
  }
  function fit() {
    const el = $('[data-fit]', m.el); if (!el) return;
    if (!F.model.size) { el.innerHTML = ''; return; }
    const f = fitFor({ size: F.model.size }, o.host, F.gpus, F.runtime === 'ds4' && F.opts.ssd_streaming);
    const p = clamp(100 * f.need / Math.max(f.free, 1), 0, 100);
    el.innerHTML = `<div class="row" style="margin-top:8px;height:22px"><span class="k" style="width:auto">MEMORY FIT</span><div class="meter seg ${f.cls === 'ok' ? 'cool' : f.cls === 'tight' ? 'warm' : 'hot'}"><i style="width:${p}%"></i></div>
      <span class="v">${mibG(f.need)}G needed · ${mibG(f.free || 0)}G free · <span class="${f.cls === 'ok' ? 'c-ok' : f.cls === 'tight' ? 'c-amb' : 'c-crit'}">${f.label}</span></span></div>`;
  }
  function payload() {
    const env = {}; for (const l of (F.env || '').split('\n')) { const i = l.indexOf('='); if (i > 0) env[l.slice(0, i).trim()] = l.slice(i + 1).trim(); }
    return { host: o.host, id: F.id, name: F.name, runtime: F.runtime, model: F.model, port: +F.port, bind: F.bind, gpus: F.gpus, opts: F.opts, extra: F.extra, env, autostart: F.autostart, restart: F.restart };
  }
  function preview() {
    clearTimeout(pvTimer);
    pvTimer = setTimeout(async () => {
      try {
        const r = await api('/api/preview', payload());
        const c = $('[data-cmd]', m.el); if (!c) return;
        c.textContent = (Object.entries(r.env || {}).map(([k, v]) => `${k}=${v}`).join(' ') + ' ' + r.cmd).trim();
        F.blocked = r.notes.some(n => n.level === 'crit');
        $('[data-notes]', m.el).innerHTML = r.notes.map(n => `<div class="note ${n.level === 'crit' ? 'crit' : ''}">${n.level === 'crit' ? '✖ ' : '▸ '}${esc(n.msg)}${n.size && n.src ? ` — est. ${dur(n.size / ((Math.min(linkSpeed(n.src), linkSpeed(o.host)) || 1000) * 1e6 / 8 * .9))} over the lab link` : ''}</div>`).join('');
        $$('[data-go]', m.el).forEach(b => b.disabled = F.blocked);
      } catch (e) { const c = $('[data-cmd]', m.el); if (c) c.textContent = '⚠ ' + e.message; }
    }, 220);
  }
  m.el.addEventListener('input', e => {
    const t = e.target;
    if (t.dataset.f) {
      const k = t.dataset.f; F[k] = t.type === 'checkbox' ? t.checked : t.value;
      if (k === 'runtime') { F.opts = defaults(F.runtime); F.port = freePort(o.host, S.schemas[F.runtime].port); render(); return; }
    } else if (t.dataset.o) {
      const k = t.dataset.o; F.opts[k] = t.type === 'checkbox' ? t.checked : t.type === 'number' ? +t.value : t.value;
      if (t.dataset.vision !== undefined) { const h = t.selectedOptions[0]?.dataset.h; if (h && h !== o.host) F.opts[k + '_host'] = h; else delete F.opts[k + '_host']; }
      fit();
    }
    preview();
  });
  async function submit(kind) {
    const p = payload();
    try {
      if (F.mode === 'deploy') await api('/api/deploy', { ...p, start: true });
      else if (F.mode === 'edit') await api('/api/deployment', { host: o.host, id: F.id, action: 'update', spec: p, apply: kind === 'run' });
      else await api('/api/migrate', { from: F.from, to: o.host, id: F.id, port: p.port, bind: p.bind, gpus: p.gpus, opts: p.opts, extra: p.extra, env: p.env, autostart: p.autostart, restart: p.restart, stop_first: !!F.stop_first });
      toast(`${title} ACCEPTED — ${F.name} → ${hc.callsign}`, 'ok'); closeModal(m.v);
    } catch (e) { toast(e.message, 'err'); }
  }
  render();
}
function linkSpeed(hid) { const i = (S.hosts[hid]?.inv?.ifaces || []).find(i => !i.wifi); return i?.speed || 1000; }

/* ───────────── deployment drawer ───────────── */
function streamInto(pre, url, { max = 1500 } = {}) {
  const es = new EventSource(url);
  let pend = [], raf = 0;
  const flush = () => {
    raf = 0; const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.appendChild(document.createTextNode(pend.join('\n') + '\n')); pend = [];
    while (pre.childNodes.length > max) pre.removeChild(pre.firstChild);
    if (stick) pre.scrollTop = pre.scrollHeight;
  };
  es.onmessage = e => { try { pend.push(JSON.parse(e.data)); } catch (x) { pend.push(e.data); } if (!raf) raf = requestAnimationFrame(flush); };
  es.addEventListener('end', () => es.close());
  es.onerror = () => { /* auto-retry */ };
  return () => es.close();
}
function openDep(hid, id) {
  let stop = null, tab = 'log';
  const m = openModal('', { cls: 'drawer', right: true, onclose: () => stop && stop() });
  const hc = hostCfg(hid);
  function head() {
    const d = findDep(hid, id);
    if (!d) return `<div class="ph"><span class="tab">ENGINE</span><button class="x" data-x>✕</button></div><div class="pb"><div class="empty">ENGINE NO LONGER PRESENT ON ${esc(hc.callsign)}</div></div>`;
    const s = d.spec, on = ['online', 'loading'].includes(d.state);
    const cls = { online: 'c-ok', loading: 'c-amb', failed: 'c-crit', stopped: 'c-dim', stopping: 'c-amb' }[d.state];
    const url = `http://${s.bind === '127.0.0.1' ? '127.0.0.1' : hc.addr}:${s.port}/v1`;
    return `<div class="ph"><span class="tab">ENGINE</span><span class="sub">${esc(hc.callsign)} · ${esc(s.id)}</span><button class="x" data-x>✕</button></div>
      <div style="padding:12px 14px;border-bottom:1px solid var(--line);flex:none">
        <div style="display:flex;align-items:center;gap:10px"><span class="bigstate ${cls}">${d.state.toUpperCase()}</span>
          <div style="font:700 17px/1.1 var(--f-ui);letter-spacing:.06em;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(s.name)}</div><span class="tag ${s.runtime}">${RT_LABEL[s.runtime]}</span></div>
        <div class="kv" style="margin-top:10px"><span class="k">ENDPOINT</span><span class="v c-cy">${esc(url)}${s.bind === '127.0.0.1' ? ' <span class="c-dim">(loopback)</span>' : ''}</span>
          <span class="k">SERVING</span><span class="v">${esc((d.served || []).join(', ') || '—')}</span>
          <span class="k">RESOURCES</span><span class="v">${d.vram ? mibG(d.vram) + 'G VRAM · ' : ''}${bytes(d.rss)} RSS${d.gpus?.length ? ' · GPU ' + d.gpus.join(',') : ''}${d.pid ? ' · PID ' + d.pid : ''}${d.restarts ? ` · <span class="c-warn">${d.restarts} restarts</span>` : ''}</span>
          <span class="k">UPTIME</span><span class="v">${d.since ? dur(now() - d.since) : '—'}${d.enabled ? ' · <span class="c-ok">STARTS ON BOOT</span>' : ''}</span></div>
        <div style="display:flex;gap:6px;margin-top:11px;flex-wrap:wrap">
          ${on ? `<button class="btn red sm" data-a="stop">■ STOP</button>` : `<button class="btn green sm" data-a="start">▶ START</button>`}
          <button class="btn sm" data-a="restart">↻ RESTART</button><button class="btn sm" data-a="edit">⚙ RECONFIGURE</button>
          <button class="btn ghost sm" data-a="${d.enabled ? 'disable' : 'enable'}">${d.enabled ? 'DISABLE BOOT START' : 'ENABLE BOOT START'}</button>
          <span style="flex:1"></span><button class="btn red sm" data-a="remove">✕ DECOMMISSION</button></div></div>
      <div class="tabs"><button data-tab="log" class="${tab === 'log' ? 'on' : ''}">CONSOLE</button><button data-tab="chat" class="${tab === 'chat' ? 'on' : ''}">TEST LINK</button><button data-tab="spec" class="${tab === 'spec' ? 'on' : ''}">SPEC</button></div>
      <div class="pb" data-body style="display:flex;flex-direction:column"></div>`;
  }
  function body() {
    const d = findDep(hid, id), el = $('[data-body]', m.el); if (!el || !d) return;
    if (stop) { stop(); stop = null; }
    if (tab === 'log') {
      el.innerHTML = `<pre class="term" style="flex:1;margin:0" data-log></pre>`;
      stop = streamInto($('[data-log]', el), `/api/logs?host=${hid}&id=${encodeURIComponent(id)}&n=300${tokq()}`);
    } else if (tab === 'spec') {
      el.innerHTML = `<div class="hsep">LAUNCH COMMAND</div><div class="cmd">${esc(d.spec.cmd || '')}</div><div class="hsep">SPEC</div><pre class="term sel" style="margin:0">${esc(JSON.stringify(d.spec, null, 2))}</pre>`;
    } else if (d.spec.runtime === 'jev') {
      el.innerHTML = `<div class="term" style="flex:1" data-out><span class="d">// ask ${esc(d.spec.name)} on ${esc(hc.callsign)}:${d.spec.port} a yes/no question about a piece of text (POST /v1/systemone)</span>\n</div>
        <div style="display:flex;flex-direction:column;gap:6px;margin-top:8px"><input class="inp" data-st placeholder="STATE — the text to judge" value="I was charged twice this month. Get me a human." spellcheck="false">
          <div style="display:flex;gap:6px"><input class="inp" data-q placeholder="QUESTION" value="Is the customer asking for a human?" spellcheck="false"><button class="btn go" data-send>ASK</button></div></div>`;
      const out = $('[data-out]', el);
      const ask = async () => {
        const state = $('[data-st]', el).value.trim(), qn = $('[data-q]', el).value.trim(); if (!state || !qn) return;
        out.insertAdjacentHTML('beforeend', `<span class="c">&gt; ${esc(qn)}</span>\n<span class="d">  on: ${esc(state.slice(0, 200))}</span>\n`);
        const t0 = performance.now();
        try {
          const r = await fetch('/api/chat', { method: 'POST', headers: { 'X-Labctl': '1', 'Content-Type': 'application/json', ...(S.token ? { 'X-Labctl-Token': S.token } : {}) },
            body: JSON.stringify({ host: hid, port: d.spec.port, route: 'systemone', api_key: (d.spec.opts?.api_keys || '').split(',')[0].trim(),
              body: { model: (d.served || [])[0] || 'jev-latest', state, questions: { answer: { type: 'noul', instructions: qn } } } }) });
          const raw = await r.text(), ms = Math.round(performance.now() - t0); let jr = null; try { jr = JSON.parse(raw); } catch (x) { /* not JSON */ }
          const a = jr?.answers?.answer;
          if (a) {
            const line = document.createElement('span'); line.textContent = Object.entries(a).map(([k, v]) => `${k} ${typeof v === 'number' ? v : JSON.stringify(v)}`).join('   ');
            out.appendChild(line);
            out.insertAdjacentHTML('beforeend', `\n<span class="d">// ${esc(jr.model || '')} · ${ms} ms${jr.usage ? ` · ${jr.usage.input_tokens} in / ${jr.usage.output_tokens} out tokens` : ''}</span>\n`);
          } else out.insertAdjacentHTML('beforeend', `<span class="e">${esc(raw.trim().slice(0, 600) || 'no response — engine not reachable')}</span>\n`);
        } catch (e) { out.insertAdjacentHTML('beforeend', `<span class="e">${esc(e.message)}</span>\n`); }
        out.scrollTop = out.scrollHeight;
      };
      $('[data-send]', el).onclick = ask; $('[data-q]', el).onkeydown = e => { if (e.key === 'Enter') ask(); };
    } else {
      el.innerHTML = `<div class="term" style="flex:1" data-out><span class="d">// send a prompt straight to ${esc(d.spec.name)} on ${esc(hc.callsign)}:${d.spec.port}</span>\n</div>
        <div style="display:flex;gap:6px;margin-top:8px"><input class="inp" data-p placeholder="TRANSMIT PROMPT…" value="Report status in one sentence." spellcheck="false"><input class="inp" data-n type="number" value="128" style="width:84px" title="max tokens"><button class="btn go" data-send>SEND</button></div>`;
      const out = $('[data-out]', el), inp = $('[data-p]', el);
      const send = async () => {
        const prompt = inp.value.trim(); if (!prompt) return;
        out.insertAdjacentHTML('beforeend', `<span class="c">&gt; ${esc(prompt)}</span>\n`);
        const span = document.createElement('span'); out.appendChild(span);
        const t0 = performance.now(); let n = 0, tfirst = 0, buf = '', usage = null, raw = '';
        try {
          const r = await fetch('/api/chat', { method: 'POST', headers: { 'X-Labctl': '1', 'Content-Type': 'application/json', ...(S.token ? { 'X-Labctl-Token': S.token } : {}) },
            body: JSON.stringify({ host: hid, port: d.spec.port, api_key: d.spec.opts?.api_key || '', body: { model: (d.served || [])[0] || d.spec.name, messages: [{ role: 'user', content: prompt }], max_tokens: +$('[data-n]', el).value || 128, stream: true, stream_options: { include_usage: true } } }) });
          const rd = r.body.getReader(), dec = new TextDecoder();
          for (;;) {
            const { value, done } = await rd.read(); if (done) break;
            const chunk = dec.decode(value, { stream: true }); buf += chunk; raw += chunk;
            const lines = buf.split('\n'); buf = lines.pop();
            for (const l of lines) {
              if (!l.startsWith('data:')) continue;
              const p = l.slice(5).trim(); if (p === '[DONE]') continue;
              try { const j = JSON.parse(p); const dl = j.choices?.[0]?.delta || {}; const tx = (dl.reasoning_content || '') + (dl.content || '');
                if (tx) { if (!tfirst) tfirst = performance.now(); n++; span.textContent += tx; out.scrollTop = out.scrollHeight; }
                if (j.usage) usage = j.usage; if (j.error) span.insertAdjacentHTML('beforeend', `<span class="e">${esc(JSON.stringify(j.error))}</span>`); } catch (x) { /* partial */ }
            }
          }
          const dt = (performance.now() - (tfirst || t0)) / 1000, tok = usage?.completion_tokens || n;
          if (!n && raw.trim()) span.insertAdjacentHTML('beforeend', `<span class="e">${esc(raw.slice(0, 600))}</span>`);
          if (!n && !raw.trim()) span.insertAdjacentHTML('beforeend', `<span class="e">no response — engine not reachable</span>`);
          out.insertAdjacentHTML('beforeend', `\n<span class="d">// ${tok} tokens · ${(tok / Math.max(dt, .001)).toFixed(1)} tok/s · first token ${tfirst ? ((tfirst - t0) / 1000).toFixed(2) + 's' : '—'}</span>\n`);
        } catch (e) { out.insertAdjacentHTML('beforeend', `<span class="e">${esc(e.message)}</span>\n`); }
        out.scrollTop = out.scrollHeight;
      };
      $('[data-send]', el).onclick = send; inp.onkeydown = e => { if (e.key === 'Enter') send(); };
    }
  }
  function render(full = true) {
    if (!full) { // refresh header only, keep body (log stream / chat)
      const bodyEl = $('[data-body]', m.el); const tmp = document.createElement('div'); tmp.innerHTML = head();
      if (!bodyEl || !$('[data-body]', tmp)) { m.el.innerHTML = tmp.innerHTML; wire(); return; }
      $('[data-body]', tmp).replaceWith(bodyEl); m.el.replaceChildren(...tmp.childNodes); wire(); return;
    }
    m.el.innerHTML = head(); wire(); body();
  }
  function wire() {
    $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
    $$('[data-tab]', m.el).forEach(b => b.onclick = () => { tab = b.dataset.tab; render(); });
    $$('[data-a]', m.el).forEach(b => b.onclick = async () => {
      const a = b.dataset.a, d = findDep(hid, id);
      if (a === 'edit') { closeModal(m.v); return openOrder({ mode: 'edit', host: hid, dep: d }); }
      if (a === 'remove' && !await confirmBox('DECOMMISSION', `Stop and remove <b class="c-amb">${esc(d.spec.name)}</b> from ${esc(hc.label)}?<br><span class="c-dim">The unit, spec and log are deleted. Model weights stay on disk.</span>`, 'DECOMMISSION', { danger: true })) return;
      b.disabled = true;
      try { await api('/api/deployment', { host: hid, id, action: a }); toast(`${a.toUpperCase()} → ${d.spec.name}`, 'ok'); if (a === 'remove') closeModal(m.v); } catch (e) { toast(e.message, 'err'); b.disabled = false; }
    });
  }
  m.refresh = () => render(false);
  render();
}

/* ───────────── external engine ───────────── */
function openExt(hid, pid) {
  const s = (S.hosts[hid]?.slow?.serving || []).find(x => x.pid === pid); if (!s) return;
  const hc = hostCfg(hid); let stop = null;
  const kids = (S.hosts[hid].slow.serving || []).filter(x => x.ppid === pid);
  const m = openModal(`<div class="ph"><span class="tab">EXTERNAL ENGINE</span><span class="sub">${esc(hc.callsign)} · NOT MANAGED BY LAB//CONTROL</span><button class="x" data-x>✕</button></div>
    <div class="pb" style="display:flex;flex-direction:column">
      <div class="kv"><span class="k">RUNTIME</span><span class="v">${esc(RT_LABEL[s.rt] || s.rt)}</span><span class="k">ENDPOINT</span><span class="v c-cy">http://${s.bind === '127.0.0.1' ? '127.0.0.1' : esc(hc.addr)}:${s.port ?? '?'}/v1 <span class="c-dim">${s.health === 'up' ? '· healthy' : '· ' + esc(s.health)}</span></span>
        <span class="k">SERVING</span><span class="v">${esc((s.served || []).join(', ') || s.model || '—')}</span>
        <span class="k">OWNER</span><span class="v">${s.unit ? esc(s.unit) + ` <span class="c-dim">(systemd ${esc(s.scope)})</span>` : 'bare process'} · PID ${s.pid}${kids.length ? ` · ${kids.length} worker${kids.length > 1 ? 's' : ''}` : ''}</span>
        <span class="k">MEMORY</span><span class="v">${bytes(s.rss)} RSS${s.vram ? ' · ' + mibG(s.vram) + 'G VRAM' : ''} · up ${dur(now() - s.start)}</span></div>
      <div class="hsep">COMMAND</div><div class="cmd">${esc(s.cmd)}</div>
      ${s.unit ? `<div class="hsep">JOURNAL</div><pre class="term" style="flex:1;margin:0;min-height:200px" data-log></pre>` : ''}</div>
    <div class="mf"><span class="c-dim" style="font-size:11px">started outside this console — control is limited to its service / process</span><span class="sp"></span>
      ${s.unit ? `<button class="btn sm" data-a="restart">↻ RESTART UNIT</button>` : ''}<button class="btn red sm" data-a="stop">■ STOP</button></div>`, { onclose: () => stop && stop() });
  if (s.unit) stop = streamInto($('[data-log]', m.el), `/api/unitlog?host=${hid}&unit=${encodeURIComponent(s.unit)}&scope=${s.scope}${tokq()}`);
  $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
  $$('[data-a]', m.el).forEach(b => b.onclick = async () => {
    const a = b.dataset.a;
    if (!await confirmBox(a.toUpperCase() + ' EXTERNAL ENGINE', `${a === 'stop' ? 'Stop' : 'Restart'} <b class="c-amb">${esc(s.unit || 'PID ' + s.pid)}</b> on ${esc(hc.label)}?<br><span class="c-dim">This engine was not started by LAB//CONTROL; clients using it will be interrupted.</span>`, a.toUpperCase(), { danger: true })) return;
    try { await api('/api/serving', { host: hid, action: a, unit: s.unit, scope: s.scope, pid: s.pid }); toast(`${a.toUpperCase()} sent`, 'ok'); closeModal(m.v); } catch (e) { toast(e.message, 'err'); }
  });
}

/* ───────────── host drawer ───────────── */
function openHost(hid, tab = 'overview') {
  const hc = hostCfg(hid); let stop = null;
  const m = openModal('', { cls: 'drawer', right: true, onclose: () => stop && stop() });
  const tabs = [['overview', 'OVERVIEW'], ['gpu', 'GPUS'], ['net', 'NETWORK'], ['disk', 'STORAGE'], ['proc', 'PROCESSES'], ['ctr', 'CONTAINERS'], ['rt', 'RUNTIMES'], ['power', 'POWER']];
  function body() {
    const h = S.hosts[hid] || {}, inv = h.inv || {}, f = h.fast || {}, sl = h.slow || {};
    if (tab === 'overview') {
      const ifs = (inv.ifaces || []).map(i => `${esc(i.name)} ${esc(i.ip)} <span class="c-dim">${esc(i.mac)}</span> ${i.wifi ? 'wifi' : (i.speed >= 1000 ? `<span class="c-ok">${i.speed / 1000}G</span>` : `<span class="c-warn">${i.speed}M ⚠</span>`)}`).join('<br>');
      return `<div class="kv"><span class="k">HOSTNAME</span><span class="v">${esc(inv.hostname)} <span class="c-dim">${esc(hc.ssh || 'local')}</span></span>
        <span class="k">PLATFORM</span><span class="v">${esc(inv.product)} · ${esc(inv.os)} · ${esc(inv.kernel)} · ${esc(inv.arch)}</span>
        <span class="k">PROCESSOR</span><span class="v">${esc(inv.cpu)}${inv.sockets > 1 ? ` × ${inv.sockets}` : ''} · ${inv.cores} cores / ${inv.threads} threads${f.temp ? ` · ${f.temp}°C` : ''}</span>
        <span class="k">MEMORY</span><span class="v">${f.mem ? `${gib(f.mem.total - f.mem.avail)}G used / ${gib(f.mem.total)}G · ${gib(f.mem.cache)}G cache · swap ${gib(f.mem.swt - f.mem.swf)}/${gib(f.mem.swt)}G` : '—'}</span>
        <span class="k">LOAD</span><span class="v">${(f.load || []).join(' · ')} · ${sl.users ?? 0} sessions · up ${inv.boot ? dur(now() - inv.boot) : '—'}</span>
        <span class="k">NETWORK</span><span class="v">${ifs || '—'}</span>
        <span class="k">DISK I/O</span><span class="v">read ${bytes(f.ior)}/s · write ${bytes(f.iow)}/s</span>
        <span class="k">PRIVILEGE</span><span class="v">${inv.sudo ? '<span class="c-ok">passwordless sudo</span>' : '<span class="c-warn">no passwordless sudo — power / GPU cap / system units unavailable</span>'}</span></div>
        <div class="hsep">VOLUMES</div><table class="t"><tr><th>MOUNT</th><th>DEVICE</th><th>FS</th><th class="r">SIZE</th><th class="r">FREE</th><th style="width:34%">USAGE</th></tr>
        ${(sl.disks || []).map(d => { const p = 100 * (1 - d.free / Math.max(d.total, 1)); return `<tr><td>${esc(d.mnt)}</td><td class="c-dim">${esc(d.dev)}</td><td class="c-dim">${esc(d.fs)}</td><td class="r">${bytes(d.total, 0)}</td><td class="r">${bytes(d.free, 0)}</td><td><div class="row"><div class="meter ${p >= 95 ? 'hot' : p >= 88 ? 'warm' : 'cool'}"><i style="width:${p}%"></i></div><span class="v">${p.toFixed(0)}%</span></div></td></tr>`; }).join('')}</table>`;
    }
    if (tab === 'net') {
      const net = inv.net || {}, rtt = sl.rtt || {};
      const paths = Object.entries(rtt).map(([p, r]) => { const t = (S.nettests || {})[hid + '>' + p], tb = (S.nettests || {})[p + '>' + hid];
        return `<tr><td><b>${p === '_gw' ? 'GATEWAY' : esc(hostCfg(p).callsign || p)}</b></td><td class="c-dim sel">${esc(r.addr)}</td><td class="r">${r.avg != null ? r.avg.toFixed(2) + ' ms' : '<span class="c-crit">unreachable</span>'}</td><td class="r c-dim">${r.min ?? '—'} / ${r.max ?? '—'}</td><td class="r c-dim">${r.jit ?? '—'}</td><td class="r ${r.loss ? 'c-warn' : 'c-dim'}">${r.loss}%</td><td class="r">${t?.ok ? Math.round(t.mbps) + ' Mb/s' : '—'}</td><td class="r">${tb?.ok ? Math.round(tb.mbps) + ' Mb/s' : '—'}</td></tr>`; }).join('');
      return `<div class="kv"><span class="k">DEFAULT ROUTE</span><span class="v sel">${net.gw ? `via ${esc(net.gw)} on ${esc(net.gwdev)}` : '—'}</span><span class="k">TRAFFIC NOW</span><span class="v">↓ ${bytes(f.rx)}/s · ↑ ${bytes(f.tx)}/s</span></div>
        <div class="hsep">INTERFACES</div>${ifaceTable(hid, true)}
        <div class="hsep">PATHS FROM THIS NODE</div><table class="t"><tr><th>TO</th><th>ADDRESS</th><th class="r">RTT</th><th class="r">MIN / MAX</th><th class="r">JITTER</th><th class="r">LOSS</th><th class="r">SEND</th><th class="r">RECEIVE</th></tr>${paths || '<tr><td colspan="8" class="c-dim">measuring…</td></tr>'}</table>
        <div style="margin-top:12px"><button class="btn sm" data-act="net" data-tab="matrix">OPEN LINK MATRIX</button></div>`;
    }
    if (tab === 'disk') {
      const p = sl.psi || {}, top = sl.iotop || [];
      return `<div class="kv"><span class="k">THROUGHPUT NOW</span><span class="v">read ${bytes(f.ior)}/s · write ${bytes(f.iow)}/s</span>
          <span class="k">I/O STALL</span><span class="v ${p.full10 >= 25 ? 'c-warn' : ''}">${p.full10 != null ? `${p.full10.toFixed(0)}% of the last 10 s · ${p.full60.toFixed(0)}% of the last minute` : '—'} <span class="c-dim">time tasks spent blocked on disk</span></span></div>
        <div class="hsep">DRIVES</div>${driveTable(hid, true)}
        <div class="hsep">DEVICE ACTIVITY</div>${ioRows(hid, true)}
        <div class="iotop"><span class="c-dim">BUSIEST TASKS</span>${top.length ? top.map(t => `<span><b>${esc(t.name)}</b> ↓${bytes(t.r)}/s ↑${bytes(t.w)}/s</span>`).join('') : '<span class="c-dim">none above 4 KB/s</span>'}</div>
        <div style="margin-top:12px;display:flex;gap:8px"><button class="btn sm" data-act="storage" data-tab="drives">OPEN STORAGE DECK</button><button class="btn sm ghost" data-act="storage" data-tab="volumes">VOLUMES</button></div>`;
    }
    if (tab === 'gpu') {
      return (f.gpus || []).map(g => `<div class="hsep">GPU${g.i} · ${esc(g.name)}</div>
        <div class="kv"><span class="k">UTILISATION</span><span class="v">${g.u ?? '—'}% · ${g.clk ?? '—'} MHz</span><span class="k">MEMORY</span><span class="v">${g.mt == null ? 'unified with system memory' : `${mibG(g.mu)}G / ${mibG(g.mt)}G`}</span>
        <span class="k">THERMAL</span><span class="v">${g.temp ?? '—'}°C${g.fan != null ? ` · fan ${g.fan}%` : ''}</span><span class="k">POWER</span><span class="v">${g.pw ?? '—'} W${g.pl ? ` / cap ${g.pl} W` : ''}</span>
        <span class="k">UUID</span><span class="v c-dim">${esc(g.uuid)}</span></div>
        ${g.pl && inv.sudo ? `<div style="display:flex;gap:8px;align-items:center;margin-top:10px"><span class="k" style="font:600 9.5px var(--f-ui);letter-spacing:.16em;color:var(--dim)">POWER CAP</span><input type="range" min="100" max="${Math.round(Math.max(g.pl, 450))}" step="10" value="${Math.round(g.pl)}" data-pl="${g.i}" style="flex:1;accent-color:#ffb000"><span data-plv="${g.i}" style="width:54px;text-align:right">${Math.round(g.pl)} W</span><button class="btn sm" data-plset="${g.i}">SET</button></div>` : ''}
        <table class="t" style="margin-top:8px"><tr><th>PROCESS</th><th class="r">PID</th><th class="r">VRAM</th></tr>${(sl.gpu_apps || []).filter(a => a.gpu === g.i).map(a => `<tr><td>${esc(a.name)}</td><td class="r c-dim">${a.pid}</td><td class="r">${Math.round(a.mem)} MiB</td></tr>`).join('') || '<tr><td colspan="3" class="c-dim">no compute processes</td></tr>'}</table>`).join('') || '<div class="empty">NO ACCELERATOR ON THIS NODE</div>';
    }
    if (tab === 'proc') {
      return `<table class="t"><tr><th>PROCESS</th><th class="r">PID</th><th>OWNER</th><th class="r">CPU%</th><th class="r">THR</th><th class="r">RSS</th><th>COMMAND</th></tr>
        ${(sl.procs || []).map(p => `<tr><td>${esc(p.name)}</td><td class="r c-dim">${p.pid}</td><td class="c-dim">${esc(p.user || '')}</td><td class="r ${p.cpu > 100 ? 'c-amb' : ''}">${p.cpu.toFixed(0)}</td><td class="r c-dim">${p.thr ?? ''}</td><td class="r">${bytes(p.rss)}</td><td class="c-dim" title="${esc(p.cmd)}">${esc(p.cmd)}</td></tr>`).join('')}</table>
        <div style="margin-top:10px"><button class="btn sm" data-act="compute" data-tab="tasks">ALL TASKS ACROSS THE LAB</button></div>
        <div class="c-dim" style="font-size:10.5px;margin-top:8px">processes above 3% CPU or 400 MB resident · refreshed every 4 s</div>`;
    }
    if (tab === 'ctr') {
      const cs = sl.docker || [];
      return cs.length ? `<table class="t"><tr><th>CONTAINER</th><th>IMAGE</th><th>STATUS</th><th class="r">CONTROL</th></tr>
        ${cs.map(c => { const bad = /restarting|unhealthy/i.test(c.status) || c.state === 'restarting'; const up = c.state === 'running';
        return `<tr><td class="${bad ? 'c-warn' : up ? '' : 'c-dim'}">${esc(c.name)}</td><td class="c-dim">${esc(c.image)}</td><td class="${bad ? 'c-warn' : up ? 'c-ok' : 'c-dim'}">${esc(c.status)}</td>
          <td class="r" style="white-space:nowrap">${up || bad ? `<button class="btn sm ghost" data-c="restart" data-n="${esc(c.name)}">↻</button> <button class="btn sm red" data-c="stop" data-n="${esc(c.name)}">■</button>` : `<button class="btn sm green" data-c="start" data-n="${esc(c.name)}">▶</button>`} <button class="btn sm ghost" data-clog="${esc(c.name)}">LOG</button></td></tr>`; }).join('')}</table>
        <pre class="term" data-clogout style="display:none;margin-top:10px;max-height:300px"></pre>` : '<div class="empty">NO CONTAINERS</div>';
    }
    if (tab === 'rt') {
      const r = inv.runtimes || {}, l = r.llamacpp || {}, d = r.ds4 || {}, st = r.strata || {}, jv = r.jev || {};
      const repo = (S.cfg.ds4_repo || '').replace('https://github.com/', '');
      return `<div class="hsep">LLAMA.CPP</div><div class="kv"><span class="k">STATUS</span><span class="v">${l.installed ? `<span class="c-ok">INSTALLED</span> · build ${esc(l.version)}` : '<span class="c-warn">NOT INSTALLED</span> — build it below, or point llama_bins at an existing build in CONFIG'}</span>${l.installed ? `<span class="k">BINARY</span><span class="v c-dim">${esc(l.bin)}${/\.labctl|labctl\/runtimes/.test(l.bin) ? ' <span class="c-ok">· built for this node</span>' : ' <span class="c-warn">· external build (not verified for this CPU/GPU)</span>'}</span>` : ''}</div>
        <div style="margin-top:10px"><button class="btn" data-llama>⚒ BUILD llama.cpp FOR THIS NODE</button></div>
        <div class="hsep">DS4 · ${esc(repo)}</div><div class="kv"><span class="k">STATUS</span><span class="v">${d.fork ? `<span class="c-ok">FORK BUILD ACTIVE</span> · ${esc(d.rev)}` : d.installed ? `<span class="c-warn">UPSTREAM BUILD</span> ${esc(d.rev)} — not the ${esc(repo)} fork` : '<span class="c-warn">NOT INSTALLED</span>'}</span>
          ${d.dir ? `<span class="k">ACTIVE DIR</span><span class="v c-dim">${esc(d.dir)}</span>` : ''}<span class="k">TOOLCHAIN</span><span class="v">${inv.nvcc ? '<span class="c-ok">nvcc present</span> — builds locally' : '<span class="c-warn">no nvcc</span> — a build is transplanted from a same-architecture node'}</span></div>
        <table class="t" style="margin-top:8px"><tr><th>CHECKOUT</th><th>REV</th><th>DATE</th><th>ORIGIN</th><th>BUILT</th></tr>${(d.builds || []).map(b => `<tr><td>${esc(b.dir)}</td><td class="${b.fork ? 'c-ok' : ''}">${esc(b.rev)}</td><td class="c-dim">${esc(b.date)}</td><td class="c-dim">${esc((b.remote || '').replace(/^.*github\.com[:/]/, '').replace(/\.git$/, ''))}</td><td>${b.built ? '<span class="c-ok">YES</span>' : '<span class="c-dim">NO</span>'}</td></tr>`).join('') || '<tr><td colspan="5" class="c-dim">no checkouts found</td></tr>'}</table>
        <div style="margin-top:10px"><button class="btn" data-ds4>${d.fork ? '↻ PULL + REBUILD' : '⬇ INSTALL'} ${esc(repo)}@${esc(S.cfg.ds4_branch || 'main')}</button></div>
        <div class="hsep">STRATA</div><div class="kv"><span class="k">STATUS</span><span class="v">${st.installed ? `<span class="c-ok">INSTALLED</span> · terminal ${esc(st.version)} · engine ${esc(st.engine)}` : '<span class="c-dim">NOT INSTALLED</span> — install with the Strata installer on this node, then rescan'}</span>
          ${st.installed ? `<span class="k">ROOT</span><span class="v c-dim">${esc(st.root)}</span><span class="k">PROFILES</span><span class="v">${(st.configs || []).map(c => esc(c.name)).join(', ') || '—'}</span>` : ''}</div>
        <div class="hsep">JEV · SYSTEM ONE</div><div class="kv"><span class="k">STATUS</span><span class="v">${jv.installed ? `<span class="c-ok">INSTALLED</span>${jv.rev ? ' · ' + esc(jv.rev) : ''} · PyTorch ${esc(jv.torch || '?')}${jv.cuda === false ? ' <span class="c-warn">· CPU only on this node</span>' : ''}` : (jv.checkouts || []).length ? '<span class="c-warn">CHECKOUT WITHOUT ENVIRONMENT</span> — install to build it' : '<span class="c-dim">NOT INSTALLED</span> — install copies the package, backbone and checkpoints from a node that has them, then builds the Python environment here'}</span>
          ${jv.dir ? `<span class="k">CHECKOUT</span><span class="v c-dim">${esc(jv.dir)}${jv.managed ? '' : ' <span class="c-ok">· your own checkout</span>'}</span>` : ''}
          ${jv.installed ? `<span class="k">CHECKPOINTS</span><span class="v">${S.models.filter(x => x.kind === 'jev' && x.loc[hid]).map(x => esc(x.name)).join(', ') || '—'}</span>` : ''}</div>
        ${jv.installed ? '' : `<div style="margin-top:10px"><button class="btn" data-jev>⬇ INSTALL Jev ON THIS NODE</button></div>`}
        <div class="hsep">OTHER</div><div class="kv"><span class="k">DOCKER</span><span class="v">${r.docker?.installed ? 'present' : '—'}</span><span class="k">OLLAMA</span><span class="v">${r.ollama?.installed ? 'present (not managed)' : '—'}</span></div>`;
    }
    if (tab === 'power') {
      return `<div class="note warn">Power actions take effect immediately and interrupt every workload on ${esc(hc.label)}${hc.local ? ' — <b>this is the machine running LAB//CONTROL</b>' : ''}.</div>
        <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap"><button class="btn red" data-pw="reboot" ${inv.sudo ? '' : 'disabled'}>↻ REBOOT NODE</button><button class="btn red" data-pw="poweroff" ${inv.sudo ? '' : 'disabled'}>⏻ POWER OFF</button><button class="btn" data-wake ${h.mac ? '' : 'disabled'}>⚡ WAKE-ON-LAN</button><button class="btn ghost" data-rescan>↻ RESCAN NODE</button></div>
        <div class="kv" style="margin-top:14px"><span class="k">WOL MAC</span><span class="v">${esc(h.mac || 'not recorded yet')}</span><span class="k">LINK</span><span class="v">${h.online ? '<span class="c-ok">UPLINK ESTABLISHED</span> since ' + hms(h.since) + 'Z' : '<span class="c-crit">NO SIGNAL</span> ' + esc(h.err || '')}</span></div>`;
    }
    return '';
  }
  function render() {
    const h = S.hosts[hid] || {};
    const pb = $('.pb', m.el), sc = pb ? pb.scrollTop : 0;
    if (pb && tab === 'ctr' && $('[data-clogout]', m.el)?.style.display === 'block') return;   // don't clobber a live container log
    if (pb && document.activeElement && pb.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;
    m.el.innerHTML = `<div class="ph"><span class="tab">${esc(hc.callsign)}</span><span class="sub">${esc(hc.label)} · ${esc(hc.addr || '')} · ${h.online ? 'ONLINE' : 'OFFLINE'}</span><button class="x" data-x>✕</button></div>
      <div class="tabs">${tabs.map(([k, l]) => `<button data-tab="${k}" class="${k === tab ? 'on' : ''}">${l}</button>`).join('')}</div><div class="pb">${body()}</div>`;
    $('.pb', m.el).scrollTop = sc;
    $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
    $$('[data-tab]', m.el).forEach(b => b.onclick = () => { tab = b.dataset.tab; if (stop) { stop(); stop = null; } m.el.innerHTML = ''; render(); });
    $$('[data-c]', m.el).forEach(b => b.onclick = async () => {
      if (b.dataset.c !== 'start' && !await confirmBox('CONTAINER ' + b.dataset.c.toUpperCase(), `${b.dataset.c === 'stop' ? 'Stop' : 'Restart'} container <b class="c-amb">${esc(b.dataset.n)}</b> on ${esc(hc.label)}?`, b.dataset.c.toUpperCase(), { danger: true })) return;
      act(api('/api/docker', { host: hid, name: b.dataset.n, action: b.dataset.c }), `${b.dataset.c.toUpperCase()} → ${b.dataset.n}`);
    });
    $$('[data-clog]', m.el).forEach(b => b.onclick = () => { const o = $('[data-clogout]', m.el); o.style.display = 'block'; o.textContent = ''; if (stop) stop(); stop = streamInto(o, `/api/dockerlog?host=${hid}&name=${encodeURIComponent(b.dataset.clog)}${tokq()}`); });
    $$('[data-pl]', m.el).forEach(i => i.oninput = () => $(`[data-plv="${i.dataset.pl}"]`, m.el).textContent = i.value + ' W');
    $$('[data-plset]', m.el).forEach(b => b.onclick = () => act(api('/api/gpu', { host: hid, index: +b.dataset.plset, power_limit: +$(`[data-pl="${b.dataset.plset}"]`, m.el).value }), 'GPU power cap updated'));
    const ll = $('[data-llama]', m.el); if (ll) ll.onclick = () => act(api('/api/runtime', { host: hid, runtime: 'llamacpp', action: 'install' }), 'llama.cpp build queued — see OPERATIONS');
    const jb = $('[data-jev]', m.el); if (jb) jb.onclick = () => act(api('/api/runtime', { host: hid, runtime: 'jev', action: 'install' }), 'Jev install queued — see OPERATIONS');
    const d4 = $('[data-ds4]', m.el); if (d4) d4.onclick = () => act(api('/api/runtime', { host: hid, runtime: 'ds4', action: 'install' }), 'ds4 install queued — see OPERATIONS');
    $$('[data-pw]', m.el).forEach(b => b.onclick = async () => {
      if (!await confirmBox('POWER ' + b.dataset.pw.toUpperCase(), `Issue <b class="c-crit">${b.dataset.pw.toUpperCase()}</b> to ${esc(hc.label)}? All engines, containers and sessions on the node will be terminated.`, b.dataset.pw.toUpperCase(), { danger: true, type: hid })) return;
      act(api('/api/power', { host: hid, action: b.dataset.pw, confirm: hid }), `${b.dataset.pw.toUpperCase()} issued to ${hc.callsign}`);
    });
    const wk = $('[data-wake]', m.el); if (wk) wk.onclick = () => act(api('/api/wake', { host: hid }), 'magic packet sent');
    const rs = $('[data-rescan]', m.el); if (rs) rs.onclick = () => act(api('/api/rescan', { host: hid }), 'rescan started');
    bindDriveTests(m.el); drawIoSparks(m.el);
  }
  m.refresh = render; render();
}

/* ───────────── terminal ───────────── */
const TERM = { host: null, hist: JSON.parse(localStorage.getItem('labctlHist') || '[]'), out: '' };
function openTerminal(hid) {
  if (hid) TERM.host = hid; if (!TERM.host) TERM.host = S.cfg.hosts[0].id;
  let hi = TERM.hist.length;
  const m = openModal(`<div class="ph"><span class="tab">REMOTE SHELL</span><span class="sub">NON-INTERACTIVE · bash on target node</span><button class="x" data-x>✕</button></div>
    <div class="chips" data-hosts></div>
    <div class="pb" style="display:flex;flex-direction:column"><div class="term" style="flex:1;min-height:340px" data-out></div>
      <div style="display:flex;gap:6px;margin-top:8px;align-items:center"><span class="c-amb" data-ps style="white-space:nowrap;flex:none"></span><input class="inp" data-cmd spellcheck="false" autocomplete="off" placeholder="command…"><button class="btn go" data-run>RUN</button></div></div>`, { cls: 'wide' });
  const out = $('[data-out]', m.el), inp = $('[data-cmd]', m.el);
  out.innerHTML = TERM.out || '<span class="d">// commands run through SSH as your lab user. ALL = fan out to every node.</span>\n';
  const chips = () => { $('[data-hosts]', m.el).innerHTML = S.cfg.hosts.map(h => `<button class="chip ${TERM.host === h.id ? 'on' : ''}" data-h="${h.id}">${esc(h.callsign)} ${esc(h.id)}</button>`).join('') + `<button class="chip ${TERM.host === '*' ? 'on' : ''}" data-h="*">ALL NODES</button>`;
    $$('[data-h]', m.el).forEach(b => b.onclick = () => { TERM.host = b.dataset.h; chips(); inp.focus(); }); $('[data-ps]', m.el).textContent = (TERM.host === '*' ? 'all' : TERM.host) + ' $'; };
  chips(); inp.focus(); out.scrollTop = out.scrollHeight;
  const run = async () => {
    const cmd = inp.value.trim(); if (!cmd) return;
    TERM.hist = TERM.hist.filter(x => x !== cmd).concat(cmd).slice(-80); localStorage.setItem('labctlHist', JSON.stringify(TERM.hist)); hi = TERM.hist.length; inp.value = '';
    const targets = TERM.host === '*' ? S.cfg.hosts.map(h => h.id) : [TERM.host];
    await Promise.all(targets.map(async h => {
      const id = 'x' + Math.random().toString(36).slice(2);
      out.insertAdjacentHTML('beforeend', `<span class="c">${esc(h)} $ ${esc(cmd)}</span>\n<span id="${id}"><span class="d">…</span>\n</span>`); out.scrollTop = out.scrollHeight;
      let html;
      try { const r = await api('/api/exec', { host: h, cmd, timeout: 120 }); html = esc(r.out) + (r.err ? `<span class="e">${esc(r.err)}</span>` : '') + (r.rc ? `<span class="e">[exit ${r.rc}]</span>\n` : ''); }
      catch (e) { html = `<span class="e">${esc(e.message)}</span>\n`; }
      const el = document.getElementById(id); if (el) el.innerHTML = html;
    }));
    TERM.out = out.innerHTML.slice(-60000); out.scrollTop = out.scrollHeight;
  };
  $('[data-run]', m.el).onclick = run;
  inp.onkeydown = e => {
    if (e.key === 'Enter') run();
    else if (e.key === 'ArrowUp') { hi = Math.max(0, hi - 1); inp.value = TERM.hist[hi] || ''; e.preventDefault(); }
    else if (e.key === 'ArrowDown') { hi = Math.min(TERM.hist.length, hi + 1); inp.value = TERM.hist[hi] || ''; e.preventDefault(); }
  };
  $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
}

/* ───────────── config / task modals ───────────── */
async function openConfig() {
  let c; try { c = await api('/api/config'); } catch (e) { return toast(e.message, 'err'); }
  const m = openModal(`<div class="ph"><span class="tab">LAB CONFIGURATION</span><span class="sub">${esc(c.path)}</span><button class="x" data-x>✕</button></div>
    <div class="pb"><div class="note">Nodes, SSH targets, model directories and runtime locations. Per-node keys override <b>defaults</b>. Saving restarts the collectors and rescans every node.</div>
      <textarea class="inp sel" data-j spellcheck="false" style="height:56vh;margin-top:10px;font-size:12px;white-space:pre;user-select:text">${esc(JSON.stringify(c.config, null, 2))}</textarea><div data-err class="c-crit" style="font-size:11px;margin-top:6px"></div></div>
    <div class="mf"><span class="sp"></span><button class="btn ghost" data-x>CLOSE</button><button class="btn go" data-save>SAVE + RELOAD</button></div>`, { cls: 'wide' });
  $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
  $('[data-save]', m.el).onclick = async () => {
    let j; try { j = JSON.parse($('[data-j]', m.el).value); } catch (e) { $('[data-err]', m.el).textContent = 'JSON: ' + e.message; return; }
    try { await api('/api/config', { config: j }); toast('configuration saved', 'ok'); closeModal(m.v); } catch (e) { $('[data-err]', m.el).textContent = e.message; }
  };
}
function openTask(id) {
  let timer = null;
  const m = openModal(`<div class="ph"><span class="tab">OPERATION</span><span class="sub" data-sub></span><button class="x" data-x>✕</button></div>
    <div class="pb" style="display:flex;flex-direction:column"><div data-h></div><pre class="term" style="flex:1;margin:8px 0 0;min-height:320px;max-height:60vh" data-log></pre></div>
    <div class="mf"><span class="sp"></span><button class="btn red sm" data-cancel>ABORT OPERATION</button><button class="btn ghost" data-x>CLOSE</button></div>`, { cls: 'wide', onclose: () => clearInterval(timer) });
  $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
  $('[data-cancel]', m.el).onclick = () => act(api('/api/task/cancel', { id }), 'abort requested');
  const load = async () => {
    let t; try { t = await api('/api/task?id=' + id); } catch (e) { clearInterval(timer); return; }
    $('[data-sub]', m.el).textContent = `${t.kind.toUpperCase()} · ${t.status.toUpperCase()} · ${dur((t.ended || now()) - t.started)}`;
    $('[data-h]', m.el).innerHTML = `<div style="font:700 15px var(--f-ui);letter-spacing:.06em">${esc(t.title)}</div><div class="c-dim" style="font-size:11.5px;margin-top:4px">${esc(t.step)}${t.detail ? ' — ' + esc(t.detail) : ''}</div>
      <div class="task ${t.status}" style="padding:6px 0 0;border:0"><div class="pbar ${t.status === 'running' && t.progress == null ? 'ind' : ''}"><i style="width:${t.status === 'running' ? (t.progress ?? 0) * 100 : 100}%"></i></div></div>`;
    const pre = $('[data-log]', m.el), stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.textContent = t.log.join('\n'); if (stick) pre.scrollTop = pre.scrollHeight;
    $('[data-cancel]', m.el).style.display = t.status === 'running' ? '' : 'none';
    if (t.status !== 'running') clearInterval(timer);
  };
  load(); timer = setInterval(load, 1000);
}

/* ───────────── drag & drop (pointer based) ───────────── */
let suppressClick = false;
document.addEventListener('pointerdown', e => {
  if (e.button !== 0) return;
  const src = e.target.closest('[data-drag]'); if (!src || e.target.closest('button')) return;
  const x0 = e.clientX, y0 = e.clientY; let started = false, ghost = null, over = null;
  const info = src.dataset.drag === 'model' ? { type: 'model', model: modelByKey(src.dataset.key) } : { type: 'dep', host: src.dataset.host, id: src.dataset.id, dep: findDep(src.dataset.host, src.dataset.id) };
  if ((info.type === 'model' && !info.model) || (info.type === 'dep' && !info.dep)) return;
  const size = info.type === 'model' ? info.model.size : (modelByKey(info.dep.spec.model.key)?.size || info.dep.spec.model.size || 0);
  const rt = info.type === 'model' ? info.model.runtimes[0] : info.dep.spec.runtime;
  const begin = () => {
    started = true; S.drag = info; document.body.classList.add('dragging');
    ghost = src.cloneNode(true); ghost.classList.add('dragghost'); ghost.removeAttribute('data-drag'); document.body.appendChild(ghost);
    for (const hc of S.cfg.hosts) {
      const b = BAY[hc.id]; if (!b) continue;
      const h = S.hosts[hc.id]; let f;
      const same = info.type === 'dep' && info.host === hc.id;
      const strataBound = rt === 'strata' && !(info.type === 'model' ? info.model.loc[hc.id] : same);
      if (!h?.online) f = { cls: 'na', label: 'OFFLINE' };
      else if (strataBound) f = { cls: 'na', label: 'STRATA PROFILE NOT ON NODE' };
      else if (same) f = { cls: 'na', label: gpuList(hc.id).length > 1 ? 'DROP ON A GPU TO RE-PIN' : 'CURRENT NODE' };
      else { f = size ? fitFor({ size }, hc.id) : { cls: 'ok', label: 'READY' }; if (info.type === 'model' && !info.model.loc[hc.id]) f.label += ' · TRANSFER ' + bytes(size); }
      const fe = $('.fit', b.el); fe.className = 'fit ' + f.cls; fe.textContent = f.label;
      b.el.classList.toggle('nodrop', !h?.online || strataBound);
    }
  };
  const move = ev => {
    if (!started) { if (Math.hypot(ev.clientX - x0, ev.clientY - y0) < 6) return; begin(); }
    ghost.style.left = ev.clientX + 12 + 'px'; ghost.style.top = ev.clientY + 10 + 'px';
    const el = document.elementFromPoint(ev.clientX, ev.clientY);
    const gpu = el?.closest('[data-drop="gpu"]'), bay = el?.closest('[data-drop="host"]');
    const tgt = bay && !bay.classList.contains('nodrop') ? { bay, gpu } : null;
    $$('.over').forEach(x => x.classList.remove('over'));
    if (tgt) { tgt.bay.classList.add('over'); if (tgt.gpu) tgt.gpu.classList.add('over'); }
    over = tgt;
  };
  const up = () => {
    document.removeEventListener('pointermove', move); document.removeEventListener('pointerup', up); document.removeEventListener('pointercancel', up);
    if (!started) return;
    suppressClick = true; setTimeout(() => suppressClick = false, 50);
    ghost.remove(); document.body.classList.remove('dragging'); S.drag = null;
    $$('.over').forEach(x => x.classList.remove('over')); $$('.nodrop').forEach(x => x.classList.remove('nodrop'));
    if (!over) return;
    const hid = over.bay.dataset.host, gpu = over.gpu ? +over.gpu.dataset.gpu : null;
    if (info.type === 'model') openOrder({ mode: 'deploy', host: hid, model: info.model, gpu });
    else if (info.host === hid) { if (gpu != null) openOrder({ mode: 'edit', host: hid, dep: info.dep, gpu }); }
    else openOrder({ mode: 'migrate', host: hid, from: info.host, dep: info.dep, gpu });
  };
  document.addEventListener('pointermove', move); document.addEventListener('pointerup', up); document.addEventListener('pointercancel', up);
});

/* ───────────── click actions ───────────── */
const ACT = {
  rt: el => { S.rt = el.dataset.rt; renderArmory(); },
  host: el => openHost(el.dataset.host, el.dataset.tab || 'overview'),
  net: el => openNet(el.dataset.tab || 'links'),
  compute: el => openCompute(el.dataset.tab || 'fleet'),
  storage: el => openStorage(el.dataset.tab || 'drives'),
  copy: el => navigator.clipboard?.writeText(el.dataset.copy || '').then(() => toast('copied ' + el.dataset.copy, 'ok'), () => toast('clipboard unavailable', 'err')),
  'host-shell': el => openTerminal(el.dataset.host),
  terminal: () => openTerminal(),
  config: () => openConfig(),
  rescan: () => act(api('/api/rescan', {}), 'rescanning all nodes'),
  'clear-tasks': () => api('/api/task/clear', {}).then(() => { for (const k of Object.keys(S.tasks)) if (S.tasks[k].status !== 'running') delete S.tasks[k]; renderTasks(); }),
  task: el => openTask(el.dataset.id),
  dep: el => openDep(el.dataset.host, el.dataset.id),
  ext: el => openExt(el.dataset.host, +el.dataset.pid),
  'dep-toggle': async el => {
    const d = findDep(el.dataset.host, el.dataset.id); if (!d) return;
    const a = ['online', 'loading'].includes(d.state) ? 'stop' : 'start';
    if (a === 'stop' && !await confirmBox('STOP ENGINE', `Stop <b class="c-amb">${esc(d.spec.name)}</b> on ${esc(hostCfg(el.dataset.host).label)}?`, 'STOP', { danger: true })) return;
    act(api('/api/deployment', { host: el.dataset.host, id: el.dataset.id, action: a }), `${a.toUpperCase()} → ${d.spec.name}`);
  },
  'dep-restart': el => act(api('/api/deployment', { host: el.dataset.host, id: el.dataset.id, action: 'restart' }), 'RESTART sent'),
};
document.addEventListener('click', e => {
  if (suppressClick) return;
  const el = e.target.closest('[data-act]'); if (!el) return;
  const fn = ACT[el.dataset.act]; if (fn) { e.stopPropagation(); fn(el, e); }
});
document.addEventListener('keydown', e => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName);
  if (e.key === 'Escape') { if (STACK.length) closeModal(); else if (typing) document.activeElement.blur(); }
  else if (!typing && !STACK.length && e.key === '/') { e.preventDefault(); $('#q').focus(); }
  else if (!typing && !STACK.length && e.key === '`') { e.preventDefault(); openTerminal(); }
});
$('#q').addEventListener('input', e => { S.q = e.target.value; renderArmory(); });

/* ───────────── live stream ───────────── */
function refreshOpen() { for (const m of STACK) if (m.refresh) try { m.refresh(); } catch (e) { console.error(e); } }
function connect() {
  const es = new EventSource('/api/stream' + tokq('?'));
  es.addEventListener('fast', e => {
    const { host, d } = JSON.parse(e.data), h = S.hosts[host]; if (!h) return;
    h.fast = d; h.online = true;
    const gp = d.gpus.reduce((a, g) => a + (g.pw || 0), 0);
    h.hist.push([Math.round(d.ts), d.cpu, 100 * (1 - d.mem.avail / Math.max(d.mem.total, 1)), d.rx, d.tx, d.temp, gp, d.gpus.map(g => g.u), d.gpus.map(g => g.mt ? 100 * g.mu / g.mt : null), d.gpus.map(g => g.temp), d.ior, d.iow, d.cpw, d.load?.[0]]);
    if (h.hist.length > HIST) h.hist.shift();
    buildBay(host); updateFast(host);
  });
  es.addEventListener('slow', e => { const { host, d } = JSON.parse(e.data); if (!S.hosts[host]) return; S.hosts[host].slow = d; trackProcs(host, d); trackIo(host, d); updateSlow(host); refreshOpen(); });
  es.addEventListener('inv', e => { const { host, d, models } = JSON.parse(e.data); if (!S.hosts[host]) return; S.hosts[host].inv = d; S.models = models; BAY[host].sig = ''; buildBay(host); renderArmory(); });
  es.addEventListener('host', e => { const { host, online, err } = JSON.parse(e.data); if (!S.hosts[host]) return; S.hosts[host].online = online; S.hosts[host].err = err || ''; if (online) S.hosts[host].since = now(); BAY[host].sig = ''; buildBay(host); });
  es.addEventListener('task', e => { const t = JSON.parse(e.data); const prev = S.tasks[t.id]; S.tasks[t.id] = t; renderTasks(); if (t.kind === 'net' || t.kind === 'disk') refreshOpen(); if (!prev || prev.status !== t.status) { if (t.host && BAY[t.host]) updateSlow(t.host); if (prev && t.status === 'failed') toast(`${t.title} — ${t.detail}`, 'err'); if (prev && t.status === 'done') toast(`${t.title} — complete`, 'ok'); } });
  es.addEventListener('tasks', e => { S.tasks = {}; for (const t of JSON.parse(e.data)) S.tasks[t.id] = t; renderTasks(); });
  es.addEventListener('event', e => { S.events.push(JSON.parse(e.data)); if (S.events.length > 300) S.events.shift(); renderEvents(); });
  es.addEventListener('alerts', e => { S.alerts = JSON.parse(e.data); renderAlerts(); });
  es.addEventListener('gw', e => { S.gw = JSON.parse(e.data); renderGw(); refreshOpen(); });
  es.addEventListener('net', e => { S.nettests = JSON.parse(e.data).tests; refreshOpen(); });
  es.addEventListener('disktest', e => { S.disktests = JSON.parse(e.data).tests; refreshOpen(); });
  es.addEventListener('trend', e => { const { host, pt } = JSON.parse(e.data), h = S.hosts[host]; if (!h) return; (h.trend = h.trend || []).push(pt); if (h.trend.length > 720) h.trend.shift(); });
  es.addEventListener('reload', () => boot(true));
  es.onerror = () => { $('#brandsub').textContent = 'CONTROL LINK LOST — RETRYING'; $('#brandsub').style.color = 'var(--red)'; };
  es.onopen = () => { $('#brandsub').textContent = (S.cfg?.name || 'LAB') + ' · NETWORK OPERATIONS'; $('#brandsub').style.color = ''; };
  S.es = es;
}
function staleCheck() {
  for (const hc of S.cfg.hosts) {
    const h = S.hosts[hc.id]; if (!h) continue;
    const stale = h.fast && now() - h.fast.ts > 15;
    if (h.online && stale) { h.online = false; BAY[hc.id].sig = ''; buildBay(hc.id); }
  }
}

/* ───────────── boot ───────────── */
async function boot(reload) {
  const log = $('#bootlog'), bar = $('#bootbar');
  const say = s => { if (!reload) log.textContent += s + '\n'; };
  if (!reload) { say('> LINKING CONTROL DECK…'); requestAnimationFrame(() => bar.style.width = '35%'); }
  let st;
  try { st = await api('/api/state'); } catch (e) { say('! ' + e.message); setTimeout(() => boot(reload), 2500); return; }
  Object.assign(S, { cfg: st.cfg, hosts: st.hosts, models: st.models, schemas: st.schemas, events: st.events, alerts: st.alerts, gw: st.gw, nettests: st.nettests || {}, disktests: st.disktests || {} });
  S.tasks = {}; for (const t of st.tasks) S.tasks[t.id] = t;
  if (!reload) {
    bar.style.width = '100%';
    for (const hc of st.cfg.hosts) say(`> ${(hc.callsign || hc.id).padEnd(7)} ${(hc.addr || '').padEnd(15)} ${st.hosts[hc.id]?.online ? 'UPLINK ESTABLISHED' : 'NO SIGNAL'}`);
    say(`> ${st.models.filter(m => m.role === 'model').length} MODELS INDEXED · INTERFACE READY`);
  }
  document.title = `LAB//CONTROL — ${st.cfg.name || 'Network Operations'}`;
  for (const k of Object.keys(BAY)) delete BAY[k];
  buildBays(); buildTopo(); renderArmory(); renderFleet(); renderTasks(); renderAlerts(); renderEvents(); updateTopo(); renderGw(); tickClock();
  if (S.es) S.es.close(); connect();
  if (!reload) {
    setInterval(() => { renderFleet(); updateTopo(); tickClock(); staleCheck(); }, 1000);
    window.addEventListener('resize', () => { for (const hc of S.cfg.hosts) updateFast(hc.id); });
    setTimeout(() => $('#boot').classList.add('gone'), 900);
    $('#boot').onclick = () => $('#boot').classList.add('gone');
  }
}
boot();
