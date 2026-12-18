/* LAB//CONTROL — fleet compute: aggregate CPU load and power over time, and every running task in the lab. */
'use strict';

const PHIST = {};                      // "host:pid" -> recent CPU% samples
function trackProcs(host, d) {
  const seen = new Set();
  for (const p of d.procs || []) { const k = host + ':' + p.pid; seen.add(k); (PHIST[k] = PHIST[k] || []).push(p.cpu); if (PHIST[k].length > 45) PHIST[k].shift(); }
  for (const k of Object.keys(PHIST)) if (k.startsWith(host + ':') && !seen.has(k)) delete PHIST[k];
}
const gpuW = f => (f?.gpus || []).reduce((a, g) => a + (g.pw || 0), 0);
function fleetNow() {
  const o = { thr: 0, busy: 0, load: 0, cpw: 0, gpw: 0, run: 0, blk: 0, ctx: 0, nosensor: [], hot: null };
  for (const hc of S.cfg.hosts) {
    const h = S.hosts[hc.id]; if (!h?.online || !h.fast) continue;
    const f = h.fast, t = h.inv?.threads || f.cores?.length || 0;
    o.thr += t; o.busy += f.cpu * t / 100; o.load += f.load?.[0] || 0; o.gpw += gpuW(f);
    if (f.cpw != null) o.cpw += f.cpw; else o.nosensor.push(hc.callsign || hc.id);
    o.run += f.run || 0; o.blk += f.blk || 0; o.ctx += f.ctx || 0;
    if (f.temp != null && (!o.hot || f.temp > o.hot[1])) o.hot = [hc.callsign || hc.id, f.temp];
  }
  return o;
}
function procContext(hid, p) {
  const sl = S.hosts[hid]?.slow || {};
  if (p.grp?.startsWith('docker:')) { const c = (sl.docker || []).find(c => c.id === p.grp.slice(7)); return ['CONTAINER', c ? c.name : p.grp.slice(7)]; }
  if (p.grp?.startsWith('unit:')) { const u = p.grp.slice(5); const d = (sl.deps || []).find(d => 'labctl-' + d.spec.id === u); return d ? ['ENGINE', d.spec.name] : ['SERVICE', u]; }
  return p.grp === 'session' ? ['SESSION', p.user || ''] : ['', ''];
}

function openCompute(tab = 'fleet') {
  let win = 'live', node = 'all', group = false, sortk = 'cpu', timer = null;
  const m = openModal('', { cls: 'wide xwide', onclose: () => clearInterval(timer) });
  const tabs = [['fleet', 'FLEET LOAD & POWER'], ['tasks', 'RUNNING TASKS']];
  const hs = () => S.cfg.hosts;
  const lab = h => h.callsign || h.id;

  function series(pick, pickTrend) {
    let grid, tol, rowsOf;
    if (win === 'live') {
      const end = Math.max(0, ...hs().map(h => { const r = S.hosts[h.id]?.hist; return r?.length ? r[r.length - 1][0] : 0; }));
      grid = Array.from({ length: 300 }, (_, i) => end - 299 + i); tol = 3; rowsOf = h => S.hosts[h.id]?.hist || [];
    } else {
      const mins = win === '1h' ? 60 : 720;
      const end = Math.max(0, ...hs().map(h => { const r = S.hosts[h.id]?.trend; return r?.length ? r[r.length - 1][0] : 0; }));
      const have = Math.max(2, ...hs().map(h => (S.hosts[h.id]?.trend || []).filter(r => r[0] > end - mins * 60).length));
      const len = Math.min(mins, have);
      grid = Array.from({ length: len }, (_, i) => end - (len - 1 - i) * 60); tol = 50; rowsOf = h => S.hosts[h.id]?.trend || [];
    }
    return { x: grid, series: hs().map(h => ({ name: lab(h), color: nodeColor(h.id), data: ffill(alignSeries(grid, rowsOf(h), r => (win === 'live' ? pick : pickTrend)(r, h), tol), win === 'live' ? 12 : 3) })) };
  }

  function fleetUpdate() {
    const f = fleetNow(), tot = f.cpw + f.gpw;
    const tile = (k, v, sub = '', c = '') => `<div><small>${k}</small><b class="${c}">${v}</b>${sub ? `<span class="c-dim" style="font-size:10.5px">${sub}</span>` : ''}</div>`;
    $('[data-tiles]', m.el).innerHTML =
      tile('CPU THREADS BUSY', `${f.busy.toFixed(1)} <span class="c-dim" style="font-size:11px">/ ${f.thr}</span>`, `${f.thr ? (100 * f.busy / f.thr).toFixed(0) : 0}% of the lab`)
      + tile('LOAD AVERAGE', f.load.toFixed(1), `${f.run} runnable · ${f.blk} blocked on I/O`)
      + tile('CPU POWER', `${Math.round(f.cpw)} W`, f.nosensor.length ? `no sensor on ${f.nosensor.join(', ')}` : 'all packages')
      + tile('GPU POWER', `${Math.round(f.gpw)} W`)
      + tile('COMPUTE TOTAL', `${Math.round(tot)} W`, `≈ ${(tot * 24 / 1000).toFixed(1)} kWh / day at this draw`, 'c-amb')
      + tile('HOTTEST CPU', f.hot ? `${Math.round(f.hot[1])}°C` : '—', f.hot ? f.hot[0] : '')
      + tile('CONTEXT SWITCHES', fmtNum(f.ctx) + '/s');
    const thr = h => S.hosts[h.id]?.inv?.threads || 0;
    const live = win === 'live';
    const cpu = series((r, h) => r[1] * thr(h) / 100, (r, h) => r[1] == null ? null : r[1] * (r[8] || thr(h)) / 100);
    timeChart($('[data-ch=cpu]', m.el)).update({ ...cpu, stacked: true, unit: 'threads', live, fmt: v => v >= 100 ? v.toFixed(0) : v.toFixed(1) });
    const cpw = series(r => r[12], r => r[2]);
    cpw.series.forEach((s, i) => { s.na = S.hosts[hs()[i].id]?.fast?.cpw == null; });
    timeChart($('[data-ch=cpw]', m.el)).update({ ...cpw, stacked: true, unit: 'W', live, fmt: v => v.toFixed(0) });
    const gpw = series(r => r[6], r => r[3]);
    timeChart($('[data-ch=gpw]', m.el)).update({ ...gpw, stacked: true, unit: 'W', live, fmt: v => v.toFixed(0) });
    const ld = series(r => r[13], r => r[4]);
    timeChart($('[data-ch=load]', m.el)).update({ ...ld, stacked: false, unit: '', live, fmt: v => v >= 10 ? v.toFixed(0) : v.toFixed(1) });
    $('[data-thr]', m.el).textContent = `of ${f.thr}`;
    const kept = Math.max(0, ...hs().map(h => (S.hosts[h.id]?.trend || []).length));
    $('[data-winnote]', m.el).textContent = live ? 'one sample a second' : `one-minute averages kept by the console · ${kept < 60 ? kept + ' min' : (kept / 60).toFixed(1) + ' h'} recorded so far (12 h kept)`;
    $('[data-nodes]', m.el).innerHTML = `<table class="t fx"><tr><th style="width:9%">NODE</th><th style="width:19%">PROCESSOR</th><th style="width:17%">THREADS BUSY</th><th style="width:11%">LOAD 1 · 5 · 15</th><th style="width:11%">CLOCK avg / peak</th><th style="width:11%">GOVERNOR</th><th class="r" style="width:5%">TEMP</th><th class="r" style="width:9%">CPU POWER</th><th class="r" style="width:8%">GPU POWER</th></tr>
      ${hs().map(hc => { const h = S.hosts[hc.id] || {}, fa = h.fast, inv = h.inv || {}, ci = inv.cpuinfo || {};
        if (!h.online || !fa) return `<tr class="off"><td><b>${esc(lab(hc))}</b></td><td colspan="8" class="c-crit">NO SIGNAL</td></tr>`;
        const t = inv.threads || fa.cores.length, busy = fa.cpu * t / 100;
        return `<tr><td><i class="sw" style="background:${nodeColor(hc.id)}"></i><b>${esc(lab(hc))}</b></td><td title="${esc(inv.cpu)}">${esc((inv.cpu || '').replace(/ \d+-Core Processor/, '').replace('AMD ', ''))}${inv.sockets > 1 ? ' ×' + inv.sockets : ''} <span class="c-dim">${inv.cores}C/${t}T</span></td>
          <td><div class="row" style="height:auto"><div class="meter ${fa.cpu > 90 ? 'hot' : fa.cpu > 70 ? 'warm' : ''}"><i style="width:${fa.cpu}%"></i></div><span style="white-space:nowrap">${busy.toFixed(1)} / ${t} <span class="c-dim">${fa.cpu.toFixed(0)}%</span></span></div></td>
          <td>${(fa.load || []).map(x => x.toFixed(1)).join(' · ')}${fa.run != null ? ` <span class="c-dim">${fa.run} run</span>` : ''}</td>
          <td>${fa.freq ? `${(fa.freq / 1000).toFixed(2)} / ${(fa.fmx / 1000).toFixed(2)} GHz` : '—'}</td>
          <td>${esc(ci.gov || '—')}${ci.epp ? ` <span class="c-dim">${esc(ci.epp.replace('_', ' '))}</span>` : ''}</td>
          <td class="r ${fa.temp >= 90 ? 'c-warn' : ''}">${fa.temp != null ? Math.round(fa.temp) + '°C' : '—'}</td>
          <td class="r">${fa.cpw != null ? `${Math.round(fa.cpw)} W${fa.cpk?.length > 1 ? ` <span class="c-dim">${fa.cpk.map(x => Math.round(x)).join('+')}</span>` : ''}` : '<span class="c-dim" title="this platform exposes no CPU power counter">no sensor</span>'}</td>
          <td class="r">${fa.gpus.length ? Math.round(gpuW(fa)) + ' W' : '—'}</td></tr>`; }).join('')}</table>`;
  }

  function tasksHtml() {
    const rows = [];
    for (const hc of hs()) {
      if (node !== 'all' && node !== hc.id) continue;
      const h = S.hosts[hc.id]; if (!h?.online) continue;
      const gm = {}; for (const a of h.slow?.gpu_apps || []) gm[a.pid] = (gm[a.pid] || 0) + a.mem;
      for (const p of h.slow?.procs || []) rows.push({ ...p, host: hc.id, gmem: gm[p.pid] || 0, ctx: procContext(hc.id, p) });
    }
    const ops = Object.values(S.tasks).filter(t => t.status === 'running');
    const shares = hs().filter(hc => node === 'all' || node === hc.id).map(hc => {
      const h = S.hosts[hc.id]; if (!h?.online || !h.fast) return '';
      const t = h.inv?.threads || 1, ps = [...(h.slow?.procs || [])].sort((a, b) => b.cpu - a.cpu), top = ps.slice(0, 6).filter(p => p.cpu >= t * .4);
      const used = h.fast.cpu * t / 100, named = top.reduce((a, p) => a + p.cpu / 100, 0), other = Math.max(0, used - named);
      const seg = (w, cls, label, tip) => w > .15 ? `<div class="sg ${cls}" style="width:${clamp(w, 0, 100)}%;--c:${nodeColor(hc.id)}" title="${esc(tip)}"><span>${esc(label)}</span></div>` : '';
      return `<div class="share"><span class="sn"><i class="sw" style="background:${nodeColor(hc.id)}"></i>${esc(lab(hc))}</span><div class="sb">${top.map((p, i) => seg(100 * p.cpu / 100 / t, i % 2 ? 'b' : 'a', p.name, `${p.name} [${p.pid}] — ${(p.cpu / 100).toFixed(1)} threads`)).join('')}${seg(100 * other / t, 'o', 'other', `everything else — ${other.toFixed(1)} threads`)}</div><span class="sv">${used.toFixed(1)} / ${t}</span></div>`;
    }).join('');
    let table;
    if (group) {
      const g = {};
      for (const r of rows) { const k = r.name; const e = g[k] = g[k] || { name: k, n: 0, cpu: 0, rss: 0, gmem: 0, thr: 0, hosts: new Set() }; e.n++; e.cpu += r.cpu; e.rss += r.rss; e.gmem += r.gmem; e.thr += r.thr || 0; e.hosts.add(r.host); }
      const list = Object.values(g).sort((a, b) => sortk === 'mem' ? b.rss - a.rss : b.cpu - a.cpu), mx = Math.max(1, ...list.map(e => e.cpu));
      table = `<table class="t fx"><tr><th style="width:24%">WORKLOAD</th><th style="width:22%">NODES</th><th class="r" style="width:8%">INSTANCES</th><th style="width:24%">CPU — threads in use</th><th class="r" style="width:8%">THREADS</th><th class="r" style="width:7%">MEMORY</th><th class="r" style="width:7%">GPU MEM</th></tr>
        ${list.map(e => `<tr><td><b>${esc(e.name)}</b></td><td>${[...e.hosts].map(hid => `<span class="ntag"><i class="sw" style="background:${nodeColor(hid)}"></i>${esc(lab(hostCfg(hid)))}</span>`).join(' ')}</td><td class="r">${e.n}</td>
          <td><div class="row" style="height:auto"><div class="meter"><i style="width:${100 * e.cpu / mx}%"></i></div><span>${(e.cpu / 100).toFixed(1)}</span></div></td><td class="r c-dim">${e.thr}</td><td class="r">${bytes(e.rss)}</td><td class="r">${e.gmem ? mibG(e.gmem) + 'G' : '—'}</td></tr>`).join('')}</table>`;
    } else {
      rows.sort((a, b) => sortk === 'mem' ? b.rss - a.rss : b.cpu - a.cpu);
      const mx = Math.max(100, ...rows.map(r => r.cpu));
      table = `<table class="t fx"><tr><th style="width:8%">NODE</th><th style="width:27%">TASK</th><th style="width:7%">OWNER</th><th style="width:15%">RUNS IN</th><th style="width:15%">CPU — threads in use</th><th style="width:9%">LAST 3 MIN</th><th class="r" style="width:5%">THR</th><th class="r" style="width:6%">MEMORY</th><th class="r" style="width:5%">GPU</th><th class="r" style="width:7%">RUNNING</th></tr>
        ${rows.slice(0, 60).map(r => `<tr><td><i class="sw" style="background:${nodeColor(r.host)}"></i><b>${esc(lab(hostCfg(r.host)))}</b></td>
          <td title="${esc(r.cmd)}"><b>${esc(r.name)}</b> <span class="c-dim">${r.pid}</span><div class="c-dim" style="overflow:hidden;text-overflow:ellipsis">${esc(r.cmd)}</div></td>
          <td class="${r.user === 'root' ? 'c-amb' : 'c-dim'}">${esc(r.user || '—')}</td><td>${r.ctx[0] ? `<span class="tag ext" style="border-style:solid">${r.ctx[0]}</span> <span title="${esc(r.ctx[1])}">${esc(r.ctx[1])}</span>` : '<span class="c-dim">—</span>'}</td>
          <td><div class="row" style="height:auto"><div class="meter ${r.cpu > 800 ? 'warm' : ''}"><i style="width:${100 * r.cpu / mx}%"></i></div><span>${(r.cpu / 100).toFixed(1)}</span></div></td>
          <td><canvas class="psp" data-k="${r.host}:${r.pid}"></canvas></td><td class="r c-dim">${r.thr ?? '—'}</td><td class="r">${bytes(r.rss)}</td><td class="r">${r.gmem ? mibG(r.gmem) + 'G' : '—'}</td><td class="r c-dim">${r.start ? dur(now() - r.start) : '—'}</td></tr>`).join('') || '<tr><td colspan="10" class="c-dim">nothing above 3% CPU or 400 MB</td></tr>'}</table>`;
    }
    return `<div class="netbar" style="flex-wrap:wrap"><div style="display:flex;gap:4px">${[['all', 'ALL NODES'], ...hs().map(h => [h.id, lab(h)])].map(([k, l]) => `<button class="chip ${node === k ? 'on' : ''}" data-node="${k}">${esc(l)}</button>`).join('')}</div>
        <div style="display:flex;gap:4px"><button class="chip ${group ? '' : 'on'}" data-grp="0">EVERY TASK</button><button class="chip ${group ? 'on' : ''}" data-grp="1">BY WORKLOAD</button></div>
        <div style="display:flex;gap:4px"><button class="chip ${sortk === 'cpu' ? 'on' : ''}" data-sort="cpu">SORT: CPU</button><button class="chip ${sortk === 'mem' ? 'on' : ''}" data-sort="mem">SORT: MEMORY</button></div>
        <span class="c-dim" style="flex:1;text-align:right;font-size:10.5px">tasks above 3% of one thread or 400 MB · refreshed every 4 s</span></div>
      ${ops.length ? `<div class="hsep">CONSOLE OPERATIONS</div>${ops.map(t => `<div class="vd info" data-act="task" data-id="${t.id}" style="cursor:pointer"><span class="tg">${t.progress != null ? Math.round(t.progress * 100) + '%' : 'ACTIVE'}</span><span><b>${esc(t.title)}</b> — ${esc(t.detail || t.step || '')}</span></div>`).join('')}` : ''}
      <div class="hsep">WHERE THE CPU GOES <span class="c-dim" style="letter-spacing:.1em">— bar width is the node's whole thread count</span></div>${shares}
      <div class="hsep">${group ? 'WORKLOADS' : 'TASKS'} · ${group ? '' : rows.length + ' across '}${node === 'all' ? 'the lab' : esc(lab(hostCfg(node)))}</div>${table}`;
  }

  function render(full) {
    if (!m.el.firstChild || full) {
      m.el.innerHTML = `<div class="ph"><span class="tab">COMPUTE</span><span class="sub">AGGREGATE LOAD · POWER · RUNNING TASKS</span><button class="x" data-x>✕</button></div>
        <div class="tabs">${tabs.map(([k, l]) => `<button data-tab="${k}" class="${k === tab ? 'on' : ''}">${l}</button>`).join('')}</div>
        <div class="pb" style="min-height:min(620px,74vh)">${tab === 'fleet' ? `<div class="netsum" data-tiles></div>
          <div class="netbar"><div style="display:flex;gap:4px">${[['live', 'LIVE · 5 MIN'], ['1h', '1 HOUR'], ['12h', '12 HOURS']].map(([k, l]) => `<button class="chip ${win === k ? 'on' : ''}" data-win="${k}">${l}</button>`).join('')}</div>
            <span class="c-dim" style="font-size:10.5px" data-winnote></span></div>
          <div class="cgrid"><div class="cc"><div class="ct">CPU — THREADS BUSY <small data-thr></small></div><div data-ch="cpu"></div></div>
            <div class="cc"><div class="ct">CPU PACKAGE POWER <small>watts</small></div><div data-ch="cpw"></div></div>
            <div class="cc"><div class="ct">LOAD AVERAGE <small>1 min, per node</small></div><div data-ch="load"></div></div>
            <div class="cc"><div class="ct">GPU POWER <small>watts</small></div><div data-ch="gpw"></div></div></div>
          <div class="hsep">NODES — CURRENT VALUES</div><div data-nodes></div>` : '<div data-tasks></div>'}</div>`;
      $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
      $$('[data-tab]', m.el).forEach(b => b.onclick = () => { tab = b.dataset.tab; render(true); });
      $$('[data-win]', m.el).forEach(b => b.onclick = () => { win = b.dataset.win; render(true); });
    }
    if (tab === 'fleet') return fleetUpdate();
    const box = $('[data-tasks]', m.el), sc = $('.pb', m.el).scrollTop;
    box.innerHTML = tasksHtml(); $('.pb', m.el).scrollTop = sc;
    $$('[data-node]', box).forEach(b => b.onclick = () => { node = b.dataset.node; render(); });
    $$('[data-grp]', box).forEach(b => b.onclick = () => { group = b.dataset.grp === '1'; render(); });
    $$('[data-sort]', box).forEach(b => b.onclick = () => { sortk = b.dataset.sort; render(); });
    $$('canvas.psp', box).forEach(c => spark(c, [{ d: PHIST[c.dataset.k] || [], c: nodeColor(c.dataset.k.split(':')[0]), fill: 'rgba(125,145,136,.18)' }], { n: 45 }));
  }
  m.refresh = () => { if (tab === 'tasks') render(); };
  timer = setInterval(() => { if (tab === 'fleet' && STACK[STACK.length - 1] === m) fleetUpdate(); }, 1000);
  render(true);
  return m;
}
