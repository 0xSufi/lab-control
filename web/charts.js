/* LAB//CONTROL — time-series chart: stacked areas or lines, legend, end labels, crosshair + tooltip. */
'use strict';

/* Categorical identity colours for nodes (fixed order, never cycled). Validated for the dark
   panel surface: lightness band, chroma floor, CVD separation, contrast >= 3:1. */
const NODE_COLORS = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'];
const nodeColor = hid => NODE_COLORS[Math.max(0, S.cfg.hosts.findIndex(h => h.id === hid)) % NODE_COLORS.length];
const SURF = '#0a100e', INK = '#cfe0d8', DIM = '#7d9188', GRID = 'rgba(43,66,58,.55)';

function niceMax(v) {
  if (!(v > 0)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v))), m = v / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p;
}
const fmtNum = v => v == null ? '—' : Math.abs(v) >= 1000 ? (v / 1000).toFixed(1) + 'K' : Math.abs(v) >= 100 ? v.toFixed(0) : Math.abs(v) >= 10 ? v.toFixed(1) : v.toFixed(2);

/* timeChart(host element) -> { update({ x:[epoch s], series:[{name,color,data:[]}], stacked, unit, fmt, max, live }) } */
function timeChart(el) {
  if (el._chart) return el._chart;
  el.classList.add('chart');
  el.innerHTML = '<div class="lg"></div><div class="cw"><canvas></canvas><div class="tip"></div></div>';
  const lg = el.firstChild, cw = el.lastChild, cv = cw.firstChild, tip = cw.lastChild;
  let o = null, hover = null, geo = null;
  const M = { l: 40, r: 58, t: 6, b: 17 };

  function draw() {
    if (!o) return;
    const f = fitCanvas(cv); if (!f) return;
    const { g, w, h } = f, n = o.x.length, pw = w - M.l - M.r, ph = h - M.t - M.b;
    const fmt = o.fmt || fmtNum, S_ = o.series;
    // cumulative tops
    const tops = S_.map(() => new Array(n).fill(0));
    let peak = 0;
    for (let i = 0; i < n; i++) {
      let acc = 0;
      S_.forEach((s, k) => { const v = s.data[i] || 0; if (o.stacked) { acc += v; tops[k][i] = acc; } else { tops[k][i] = v; } peak = Math.max(peak, o.stacked ? acc : v); });
    }
    const max = o.max || niceMax(peak * 1.08);
    const X = i => M.l + (n > 1 ? i * pw / (n - 1) : pw), Y = v => M.t + ph - clamp(v / max, 0, 1) * ph;
    geo = { X, n, pw, tops, max, w, h };
    g.font = '9.5px "Share Tech Mono", monospace'; g.textBaseline = 'middle';
    // grid + y labels (recessive)
    for (let k = 0; k <= 3; k++) {
      const v = max * k / 3, y = Math.round(Y(v)) + .5;
      g.strokeStyle = GRID; g.lineWidth = 1; g.beginPath(); g.moveTo(M.l, y); g.lineTo(M.l + pw, y); g.stroke();
      g.fillStyle = DIM; g.textAlign = 'right'; g.fillText(fmt(v), M.l - 6, y);
    }
    // x labels on round steps: minutes back for a live window, clock time otherwise
    g.textBaseline = 'alphabetic';
    if (n > 1) {
      const t0 = o.x[0], t1 = o.x[n - 1], span = t1 - t0, step = [60, 300, 900, 1800, 3600, 7200, 10800, 21600].find(s => span / s <= 6) || 43200;
      const XT = t => M.l + (t - t0) / span * pw, ticks = [];
      if (o.live) for (let t = t1; t >= t0 - 1; t -= step) ticks.push([t, t === t1 ? 'now' : '−' + (step < 3600 ? Math.round((t1 - t) / 60) + ' min' : Math.round((t1 - t) / 3600) + ' h')]);
      else { const off = new Date().getTimezoneOffset() * 60; for (let t = Math.ceil((t0 - off) / step) * step + off; t <= t1; t += step) ticks.push([t, new Date(t * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })]); }
      for (const [t, lab] of ticks) {
        const x = XT(Math.max(t, t0)); g.fillStyle = DIM;
        g.textAlign = x > M.l + pw - 14 ? 'right' : x < M.l + 14 ? 'left' : 'center'; g.fillText(lab, x, h - 3);
      }
    }
    if (n < 2) { g.fillStyle = DIM; g.textAlign = 'center'; g.fillText('collecting samples…', M.l + pw / 2, M.t + ph / 2); return; }
    if (o.stacked) {
      let i0 = 0; while (i0 < n - 1 && S_.every(s => s.data[i0] == null)) i0++;      // nothing recorded yet: leave it empty, not a ramp from zero
      for (let k = S_.length - 1; k >= 0; k--) {
        g.beginPath(); g.moveTo(X(i0), Y(tops[k][i0]));
        for (let i = i0 + 1; i < n; i++) g.lineTo(X(i), Y(tops[k][i]));
        for (let i = n - 1; i >= i0; i--) g.lineTo(X(i), Y(k ? tops[k - 1][i] : 0));
        g.closePath(); g.globalAlpha = .82; g.fillStyle = S_[k].color; g.fill(); g.globalAlpha = 1;
      }
      for (let k = 0; k < S_.length; k++) {          // 2px surface gap between bands
        g.beginPath(); g.moveTo(X(i0), Y(tops[k][i0])); for (let i = i0 + 1; i < n; i++) g.lineTo(X(i), Y(tops[k][i]));
        g.strokeStyle = SURF; g.lineWidth = 2; g.lineJoin = 'round'; g.stroke();
      }
    } else {
      S_.forEach((s, k) => {
        g.beginPath(); let pen = false;
        for (let i = 0; i < n; i++) { if (s.data[i] == null) { pen = false; continue; } pen ? g.lineTo(X(i), Y(tops[k][i])) : g.moveTo(X(i), Y(tops[k][i])); pen = true; }
        g.strokeStyle = s.color; g.lineWidth = 2; g.lineJoin = 'round'; g.stroke();
      });
    }
    // direct end labels (<= 4 series), pushed apart so they never collide
    if (S_.length <= 4) {
      const labs = S_.map((s, k) => {
        const top = tops[k][n - 1], bot = o.stacked && k ? tops[k - 1][n - 1] : 0;
        if (s.data[n - 1] == null || (o.stacked && Y(bot) - Y(top) < 3)) return null;
        return { y: o.stacked ? (Y(top) + Y(bot)) / 2 : Y(top), s };
      }).filter(Boolean).sort((a, b) => a.y - b.y);
      for (let i = 1; i < labs.length; i++) if (labs[i].y - labs[i - 1].y < 11) labs[i].y = labs[i - 1].y + 11;
      for (let i = labs.length - 1; i >= 0; i--) { const lim = M.t + ph - (labs.length - 1 - i) * 11; if (labs[i].y > lim) labs[i].y = lim; }
      g.textAlign = 'left'; g.textBaseline = 'middle';
      for (const l of labs) {
        g.fillStyle = l.s.color; g.fillRect(M.l + pw + 5, l.y - 1, 7, 2);
        g.fillStyle = INK; g.fillText(l.s.short || l.s.name, M.l + pw + 15, l.y);
      }
    }
    // crosshair
    if (hover != null && hover < n) {
      const x = Math.round(X(hover)) + .5;
      g.strokeStyle = 'rgba(207,224,216,.55)'; g.lineWidth = 1; g.beginPath(); g.moveTo(x, M.t); g.lineTo(x, M.t + ph); g.stroke();
      S_.forEach((s, k) => { if (s.data[hover] == null) return; g.beginPath(); g.arc(X(hover), Y(tops[k][hover]), 4, 0, 6.3); g.fillStyle = s.color; g.fill(); g.strokeStyle = SURF; g.lineWidth = 2; g.stroke(); });
    }
  }

  function showTip(ev) {
    if (!geo || geo.n < 2) return;
    const r = cv.getBoundingClientRect(), px = ev.clientX - r.left;
    hover = clamp(Math.round((px - M.l) / geo.pw * (geo.n - 1)), 0, geo.n - 1);
    const fmt = o.fmt || fmtNum, t = o.x[hover];
    tip.textContent = '';
    const head = document.createElement('div'); head.className = 'th';
    head.textContent = new Date(t * 1000).toLocaleTimeString('en-GB') + (o.live ? '  ·  ' + (o.x[geo.n - 1] - t < 1 ? 'now' : dur(o.x[geo.n - 1] - t) + ' ago') : '');
    tip.appendChild(head);
    let tot = 0;
    for (const s of [...o.series].reverse()) {
      const row = document.createElement('div'); row.className = 'tr';
      const key = document.createElement('i'); key.style.background = s.color;
      const val = document.createElement('b'); val.textContent = s.data[hover] == null ? 'n/a' : fmt(s.data[hover]) + (o.unit ? ' ' + o.unit : '');
      const nm = document.createElement('span'); nm.textContent = s.name;
      row.append(key, val, nm); tip.appendChild(row); tot += s.data[hover] || 0;
    }
    if (o.stacked && o.series.length > 1 && o.series.some(s => s.data[hover] != null)) {
      const row = document.createElement('div'); row.className = 'tr tot';
      const val = document.createElement('b'); val.textContent = fmt(tot) + (o.unit ? ' ' + o.unit : '');
      const nm = document.createElement('span'); nm.textContent = 'total';
      row.append(document.createElement('i'), val, nm); tip.appendChild(row);
    }
    tip.style.display = 'block';
    const x = geo.X(hover), tw = tip.offsetWidth;
    tip.style.left = (x + 12 + tw > geo.w ? x - tw - 12 : x + 12) + 'px';
    draw();
  }
  cv.addEventListener('pointermove', showTip);
  cv.addEventListener('pointerleave', () => { hover = null; tip.style.display = 'none'; draw(); });

  function legend() {
    const fmt = o.fmt || fmtNum, n = o.x.length;
    if (o.series.length < 2) { lg.style.display = 'none'; return; }
    lg.style.display = '';
    if (lg.children.length !== o.series.length) {
      lg.textContent = '';
      for (const s of o.series) { const e = document.createElement('span'); e.className = 'le'; const k = document.createElement('i'); k.className = o.stacked ? 'box' : 'ln'; const t = document.createElement('span'); const v = document.createElement('b'); e.append(k, t, v); lg.appendChild(e); }
    }
    o.series.forEach((s, k) => {
      const e = lg.children[k]; e.children[0].style.background = s.color; e.children[1].textContent = s.name;
      const v = n ? s.data[n - 1] : null; e.children[2].textContent = s.na ? 'no sensor' : v == null ? '—' : fmt(v) + (o.unit ? ' ' + o.unit : '');
    });
  }
  const api_ = { update(opts) { o = opts; legend(); draw(); }, redraw: draw };
  el._chart = api_;
  return api_;
}

/* Align per-node samples onto one time grid. rows(hid) -> [[ts, ...]]; pick(row) -> number|null. */
function alignSeries(grid, rows, pick, tol) {
  const out = new Array(grid.length).fill(null);
  let j = 0;
  for (let i = 0; i < grid.length; i++) {
    while (j < rows.length - 1 && rows[j + 1][0] <= grid[i]) j++;
    const r = rows[j];
    if (r && Math.abs(r[0] - grid[i]) <= tol) out[i] = pick(r);
  }
  return out;
}

/* Carry the last reading across short gaps (a restarted agent, a late sample) so a stack does not notch to zero. */
function ffill(a, max) {
  let last = null, age = 0;
  return a.map(v => { if (v != null) { last = v; age = 0; return v; } return last != null && ++age <= max ? last : null; });
}
