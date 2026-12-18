/* LAB//CONTROL — network capability views and the central load balancer. Loaded before app.js. */
'use strict';

const spd = mb => !mb ? '—' : mb >= 1000 ? (mb / 1000) + 'G' : mb + 'M';
const maxOf = a => (a && a.length ? Math.max(...a) : 0);
const netOf = hid => S.hosts[hid]?.inv?.net || { ifaces: [] };
function wiredIf(hid) {
  const n = netOf(hid).ifaces;
  return n.find(i => i.default && i.kind === 'ethernet') || n.find(i => i.kind === 'ethernet' && i.state === 'up' && i.speed) || null;
}
/* What the LAN core offers: the fastest mode any switch port advertises to a node. */
function coreSpeed() { let m = 0; for (const hc of S.cfg.hosts) m = Math.max(m, maxOf(wiredIf(hc.id)?.partner)); return m; }
function linkVerdict(i) {
  if (!i || i.kind !== 'ethernet' || i.state !== 'up' || !i.speed) return null;
  const cap = maxOf(i.supported), far = maxOf(i.partner);
  if (i.speed < 1000) return { cls: 'warn', tag: 'DEGRADED', msg: far && cap && far < cap
    ? `Negotiated ${spd(i.speed)}. The far end offers ${spd(far)} at most while this NIC can do ${spd(cap)} — a Fast-Ethernet switch port, or a cable with only two working pairs.`
    : `Negotiated only ${spd(i.speed)}.` };
  if (cap && i.speed < cap) return { cls: 'info', tag: 'HEADROOM', msg: `NIC can do ${spd(cap)}; ${far && far <= i.speed ? `the switch port tops out at ${spd(far)}` : `the link negotiated ${spd(i.speed)}`}. A faster switch port would unlock ${(cap / i.speed).toFixed(cap % i.speed ? 1 : 0)}× throughput.` };
  return { cls: 'ok', tag: 'AT NIC LIMIT', msg: `Running at this adapter's maximum (${spd(cap || i.speed)}).` };
}
const band = f => !f ? '' : f < 3000 ? '2.4 GHz' : f < 5925 ? '5 GHz' : '6 GHz';
const WOL = { g: ['ARMED', 'c-ok'], d: ['OFF', 'c-warn'] };

function ifaceTable(hid, compact) {
  const net = netOf(hid), live = S.hosts[hid]?.slow?.nets || {};
  if (!net.ifaces.length) return '<div class="empty">NO INTERFACE DATA YET</div>';
  const rows = net.ifaces.map(i => {
    const l = live[i.name] || {}, errs = (l.rxe || 0) + (l.txe || 0), drops = (l.rxd || 0) + (l.txd || 0), eth = i.kind === 'ethernet';
    let link;
    if (eth) link = i.state === 'up' && i.speed ? `<b class="${i.speed < 1000 ? 'c-warn' : 'c-ok'}">${spd(i.speed)}</b> <span class="c-dim">${esc(i.duplex || '')}${i.autoneg === 'on' ? ' · auto' : ''}</span>` : (i.ips.length ? '<span class="c-dim">up · speed n/a</span>' : '<span class="c-dim">NO CARRIER</span>');
    else if (i.kind === 'wifi') link = i.state === 'up' ? `<b class="c-ok">${i.txrate ? Math.round(i.txrate) + 'M' : 'up'}</b> <span class="c-dim">${esc(band(i.freq))}${i.signal ? ` · ${i.signal} dBm` : ''}${i.wifigen && !compact ? ` · ${esc(i.wifigen)} link` : ''}</span>` : '<span class="c-dim">NOT ASSOCIATED</span>';
    else link = `<span class="${i.state === 'up' ? 'c-ok' : 'c-dim'}">${esc(i.state)}</span>`;
    const w = WOL[i.wol], wol = eth && w ? `<span class="${w[1]}">${w[0]}</span>` : '<span class="c-dim">—</span>';
    const sub = [i.driver ? 'driver ' + esc(i.driver) : '', !compact && i.port ? esc(i.port) : '', compact && i.mtu ? 'MTU ' + i.mtu : '', compact && eth && w ? 'wake-on-LAN ' + w[0].toLowerCase() : '', compact && l.rx != null && (errs || drops) ? `${errs} errors · ${drops} drops` : ''].filter(Boolean).join(' · ');
    return `<tr class="${i.state !== 'up' && !i.ips.length ? 'off' : ''}"><td><b>${esc(i.name)}</b>${i.default ? ' <span class="c-amb" title="default route">★</span>' : ''}<div class="c-dim">${esc(i.kind)}</div></td>
      <td class="wrap">${esc(i.model || '—')}${sub ? `<div class="c-dim">${sub}</div>` : ''}</td>
      <td>${link}</td><td>${eth ? spd(maxOf(i.supported)) : '—'}</td><td>${eth ? spd(maxOf(i.partner)) : '—'}</td>${compact ? '' : `<td>${i.mtu || '—'}</td>`}
      <td class="sel">${i.ips.map(esc).join('<br>') || '<span class="c-dim">—</span>'}${i.mac ? `<div class="c-dim">${esc(i.mac)}</div>` : ''}</td>
      <td class="r">${l.rx != null ? `↓${bytes(l.rx)}/s<br>↑${bytes(l.tx)}/s` : '—'}</td>
      ${compact ? '' : `<td class="r ${errs ? 'c-warn' : 'c-dim'}">${l.rx != null ? `${errs} · ${drops}` : '—'}</td><td style="padding-left:14px">${wol}</td>`}</tr>`;
  }).join('');
  const v = net.ifaces.map(i => [i, linkVerdict(i)]).filter(x => x[1]).map(([i, d]) => `<div class="vd ${d.cls}"><span class="tg">${d.tag}</span><span><b>${esc(i.name)}</b> — ${esc(d.msg)}</span></div>`).join('');
  const head = compact
    ? `<table class="t nt cp"><tr><th>INTERFACE</th><th>ADAPTER</th><th>LINK</th><th>NIC MAX</th><th>FAR END</th><th>ADDRESS</th><th class="r">TRAFFIC</th></tr>`
    : `<table class="t nt fx"><tr><th style="width:11%">INTERFACE</th><th style="width:25%">ADAPTER</th><th style="width:17%">LINK</th><th style="width:6%">NIC MAX</th><th style="width:6%">FAR END</th><th style="width:5%">MTU</th><th style="width:12%">ADDRESS</th><th class="r" style="width:7%">TRAFFIC</th><th class="r" style="width:6%">ERR · DROP</th><th style="width:5%;padding-left:14px">WAKE</th></tr>`;
  return `${head}${rows}</table>${v}`;
}

/* ───────────── topology ───────────── */
function buildTopo() {
  const hs = S.cfg.hosts, n = hs.length, W = 320, H = 166, cx = W / 2, cy = H / 2;
  const pos = hs.map((h, i) => {
    if (n === 4) return [[56, 26], [264, 26], [56, 140], [264, 140]][i];
    const a = -Math.PI / 2 + i * 2 * Math.PI / n; return [cx + Math.cos(a) * 112, cy + Math.sin(a) * 57];
  });
  $('#toposvg').innerHTML = hs.map((h, i) => `<line class="tl" x1="${pos[i][0]}" y1="${pos[i][1]}" x2="${cx}" y2="${cy}"/><line class="tf" id="tf-${h.id}" x1="${pos[i][0]}" y1="${pos[i][1]}" x2="${cx}" y2="${cy}"/>
      <text id="tr-${h.id}" x="${(pos[i][0] * .42 + cx * .58)}" y="${(pos[i][1] * .42 + cy * .58) + (pos[i][1] < cy ? -5 : 11)}" text-anchor="${pos[i][0] < cx ? 'end' : 'start'}" style="font:8px var(--f-mono);fill:var(--dim)"></text>`).join('')
    + `<g class="tn tsw" data-act="net" data-tab="links" style="cursor:pointer"><rect x="${cx - 44}" y="${cy - 15}" width="88" height="30"/><text x="${cx}" y="${cy - 2}">LAN CORE</text><text class="s" id="tcore" x="${cx}" y="${cy + 10}"></text></g>`
    + hs.map((h, i) => `<g class="tn" id="tn-${h.id}" data-act="host" data-host="${h.id}" data-tab="net" style="cursor:pointer"><rect x="${pos[i][0] - 52}" y="${pos[i][1] - 22}" width="104" height="44"/>
      <text x="${pos[i][0]}" y="${pos[i][1] - 9}">${esc(h.callsign || h.id)}</text><text class="s" id="ts-${h.id}" x="${pos[i][0]}" y="${pos[i][1] + 3}"></text><text class="s" id="tk-${h.id}" x="${pos[i][0]}" y="${pos[i][1] + 15}"></text></g>`).join('');
}
function updateTopo() {
  const core = coreSpeed(); let gw = '';
  for (const hc of S.cfg.hosts) {
    const h = S.hosts[hc.id], n = $('#tn-' + hc.id), f = $('#tf-' + hc.id); if (!n) continue;
    const on = h?.online; n.classList.toggle('on', !!on); n.classList.toggle('off', !on);
    const w = wiredIf(hc.id) || {}, cap = maxOf(w.supported), deg = w.speed && w.speed < 1000;
    gw = gw || netOf(hc.id).gw || '';
    f.classList.toggle('off', !on); f.classList.toggle('deg', !!deg);
    const bps = on && h.fast ? h.fast.rx + h.fast.tx : 0;
    f.style.setProperty('--spd', clamp(4.2 - Math.log10(bps + 10) * .62, .3, 4).toFixed(2) + 's');
    const eng = (h?.slow?.deps || []).filter(d => d.state === 'online').length + (on ? externals(hc.id).filter(s => s.health === 'up').length : 0);
    $('#ts-' + hc.id).innerHTML = on ? `${esc(hc.addr?.split('.').slice(-1)[0] ? '.' + hc.addr.split('.').slice(-1)[0] : '')} · <tspan class="${eng ? 'e' : ''}">${eng} ENG</tspan>` : 'NO SIGNAL';
    const rtt = h?.slow?.rtt?._gw?.avg;
    const k = $('#tk-' + hc.id);
    k.textContent = on && w.speed ? `${spd(w.speed)}${cap && cap !== w.speed ? ' of ' + spd(cap) : ''}${rtt != null ? ' · ' + rtt.toFixed(1) + 'ms' : ''}` : '';
    k.style.fill = deg ? 'var(--orange)' : (cap > w.speed ? 'var(--cyan)' : '');
    $('#tr-' + hc.id).textContent = on ? `${bytes(bps)}/s` : '';
  }
  const c = $('#tcore'); if (c) c.textContent = `${gw ? 'GW .' + gw.split('.').pop() : 'NO GATEWAY'}${core ? ' · ' + spd(core) : ''}`;
  const s = $('#toposub'); if (s && gw) s.textContent = `LAN ${gw.split('.').slice(0, 3).join('.')}.0/24`;
}

/* ───────────── balancer panel (right column) ───────────── */
function beState(b) { return b.usable ? 'on' : b.disabled ? 'drain' : 'bad'; }
function renderGw() {
  const g = S.gw, el = $('#gwbody'); if (!g || !el) return;
  $('#gwsub').textContent = !g.enabled ? 'OFFLINE' : g.listen_err ? 'LISTEN ERROR' : `${g.bind === 'lan' ? 'LAN' : 'LOCAL ONLY'} · ${g.strategy.replace('_', ' ').toUpperCase()}`;
  if (!el.firstChild) el.innerHTML = `<div class="gwurl"><i class="lampd" data-l></i><span class="u" data-u></span><button class="icon" data-act="copy" title="Copy endpoint">⧉</button></div>
    <div class="gwstats"><div><b data-s0></b><small>REQ / MIN</small></div><div><b data-s1></b><small>IN FLIGHT</small></div><div><b data-s2></b><small>ENGINES</small></div><div><b data-s3></b><small>TOK / MIN</small></div></div>
    <canvas class="gwspark"></canvas><div data-p></div>`;
  $('[data-l]', el).className = 'lampd ' + (!g.enabled ? '' : g.listen_err ? 'err' : 'on');
  $('[data-u]', el).textContent = g.enabled ? g.url : 'balancer offline';
  $('[data-act=copy]', el).dataset.copy = g.url;
  $('[data-s0]', el).textContent = g.rpm; $('[data-s1]', el).textContent = g.inflight;
  $('[data-s2]', el).innerHTML = `${g.live}<small style="font-size:10px;color:var(--dim)">/${g.engines}</small>`;
  $('[data-s3]', el).textContent = g.tpm >= 1000 ? (g.tpm / 1000).toFixed(1) + 'K' : g.tpm;
  spark($('canvas', el), [{ d: g.series, c: '#59d4ff', fill: 'rgba(89,212,255,.22)' }], { n: 60 });
  const pools = g.pools.slice(0, 4);
  $('[data-p]', el).innerHTML = (pools.map(p => `<div class="gwpool"><span class="n ${p.live ? '' : 'c-dim'}">${esc(p.model)}</span><span class="pips">${p.backends.map(b =>
    `<span class="pip ${beState(b)}" title="${esc(hostCfg(b.host).label)} :${b.port}${b.why ? ' — ' + esc(b.why) : ''}">${esc(pipLabel(hostCfg(b.host)))}</span>`).join('')}</span></div>`).join('')
    + (g.pools.length > 4 ? `<div class="gwpool c-dim">+ ${g.pools.length - 4} more pools</div>` : '')) || `<div class="gwpool c-dim">NO ENGINES SERVING — drop a model on a node</div>`;
}

/* ───────────── network deck ───────────── */
const NETUI = { test: {} };
function eta(gb, mbps) { const s = gb * 8000 / mbps; return s < 90 ? Math.round(s) + ' s' : s < 5400 ? Math.round(s / 60) + ' min' : (s / 3600).toFixed(1) + ' h'; }
function openNet(tab = 'links') {
  const m = openModal('', { cls: 'wide xwide' });
  const tabs = [['links', 'INTERFACES'], ['matrix', 'LINK MATRIX'], ['balancer', 'LOAD BALANCER']];
  const hs = () => S.cfg.hosts;

  function links() {
    const core = coreSpeed(), gw = hs().map(h => netOf(h.id).gw).find(Boolean) || '—';
    const head = hs().map(hc => { const w = wiredIf(hc.id); return w && maxOf(w.supported) > w.speed && w.speed >= 1000 ? `${hc.callsign} (${spd(maxOf(w.supported))} NIC)` : null; }).filter(Boolean);
    const deg = hs().map(hc => { const w = wiredIf(hc.id); return w && w.speed && w.speed < 1000 ? `${hc.callsign} (${spd(w.speed)})` : null; }).filter(Boolean);
    return `<div class="netsum"><div><small>GATEWAY</small><b class="sel">${esc(gw)}</b></div><div><small>LAN CORE OFFERS</small><b>${core ? spd(core) + 'bE' : '—'}</b></div>
        <div><small>NODES LINKED</small><b>${hs().filter(h => wiredIf(h.id)?.speed).length} / ${hs().length}</b></div>
        <div><small>BELOW GIGABIT</small><b class="${deg.length ? 'c-warn' : 'c-ok'}">${deg.join(', ') || 'none'}</b></div>
        <div><small>FASTER THAN THE CORE</small><b class="${head.length ? 'c-cy' : ''}">${head.join(', ') || 'none'}</b></div></div>`
      + hs().map(hc => `<div class="hsep">${esc(hc.callsign)} · ${esc(hc.label)}${S.hosts[hc.id]?.online ? '' : ' — <span class="c-crit">OFFLINE</span>'}</div>${ifaceTable(hc.id)}`).join('');
  }

  function matrix() {
    const ids = hs().map(h => h.id), T = S.nettests || {};
    const running = Object.values(S.tasks).find(t => t.kind === 'net' && t.status === 'running');
    const best = Math.max(1, ...Object.values(T).filter(t => t.ok).map(t => t.mbps));
    const cell = (a, b) => {
      if (a === b) return `<td class="mxself">—</td>`;
      const t = T[`${a}>${b}`], r = S.hosts[a]?.slow?.rtt?.[b];
      const cls = !t ? 'na' : !t.ok ? 'fail' : t.mbps < 500 ? 'warn' : '';
      return `<td class="mxc ${cls}" data-pair="${a}>${b}" title="${t?.ok ? `${bytes(t.bytes)} in ${t.secs}s · ${t.retrans ?? '?'} TCP retransmits · tested ${dur(now() - t.ts)} ago — click to re-test` : t ? esc(t.err || '') : 'not measured — click to test'}">
        <div class="mb">${t?.ok ? Math.round(t.mbps) : t ? 'FAIL' : '···'}<small>${t?.ok ? 'Mb/s' : ''}</small></div>
        <div class="ms">${r ? (r.avg != null ? `${r.avg.toFixed(2)} ms${r.loss ? ` · ${r.loss}% loss` : ''}` : `<span class="c-crit">unreachable</span>`) : 'rtt —'}${t?.ok ? ` · ${t.retrans || 0} retx` : ''}</div>
        <div class="bar"><i style="width:${t?.ok ? clamp(100 * t.mbps / best, 2, 100) : 0}%"></i></div></td>`;
    };
    const ok = Object.values(T).filter(t => t.ok).map(t => t.mbps), fast = Math.max(0, ...ok), slow = Math.min(...(ok.length ? ok : [0]));
    return `<div class="netbar"><div class="c-dim" style="flex:1;font-size:11.5px;line-height:1.5">Measured TCP throughput, memory to memory, <b class="c-amb">row → column</b>, with live round-trip time under it. Latency refreshes every 15 s; throughput is measured on demand because each path is saturated for 3 s.</div>
        <button class="btn ${running ? '' : 'go'}" data-runall ${running ? 'disabled' : ''}>${running ? `TESTING… ${Math.round((running.progress || 0) * 100)}%` : 'MEASURE ALL PATHS'}</button></div>
      <table class="mx"><tr><th>FROM ╲ TO</th>${ids.map(i => `<th>${esc(hostCfg(i).callsign)}<small>${spd(wiredIf(i)?.speed)} link</small></th>`).join('')}<th>GATEWAY<small>rtt only</small></th></tr>
      ${ids.map(a => `<tr><th class="rowh">${esc(hostCfg(a).callsign)}<small>${esc(hostCfg(a).label)}</small></th>${ids.map(b => cell(a, b)).join('')}${(() => { const r = S.hosts[a]?.slow?.rtt?._gw; return `<td class="mxc gwc"><div class="mb" style="font-size:16px">${r?.avg != null ? r.avg.toFixed(2) : '—'}<small>ms</small></div><div class="ms">${r ? `jitter ${r.jit ?? '—'} · ${r.loss}% loss` : ''}</div></td>`; })()}</tr>`).join('')}</table>
      ${ok.length ? `<div class="vd ${slow < 500 ? 'warn' : 'ok'}" style="margin-top:10px"><span class="tg">WEIGHT TRANSFER</span><span>An 80 GB model moves in about <b>${eta(80, fast)}</b> over the fastest path (${Math.round(fast)} Mb/s)${slow < fast * .8 ? ` and <b>${eta(80, slow)}</b> over the slowest (${Math.round(slow)} Mb/s)` : ''}.</span></div>` : ''}`;
  }

  function balancer() {
    const g = S.gw || { pools: [], recent: [], total: {}, strategies: {} };
    const stat = (k, v, c = '') => `<div><small>${k}</small><b class="${c}">${v}</b></div>`;
    const pools = g.pools.map(p => {
      const tr = NETUI.test[p.model];
      return `<div class="hsep pool"><span>POOL · <span class="pn">${esc(p.model)}</span></span><span class="${p.live ? 'c-ok' : 'c-crit'}">${p.live} / ${p.backends.length} LIVE</span>
          <button class="btn sm" data-gtest="${esc(p.model)}" ${p.live ? '' : 'disabled'}>${tr === 'run' ? 'SENDING…' : 'SEND TEST REQUEST'}</button></div>
        ${tr && tr !== 'run' ? `<div class="vd ${tr.ok ? 'ok' : 'warn'}"><span class="tg">${tr.ok ? 'ROUTED' : 'FAILED'}</span><span>${tr.ok ? `→ <b>${esc(hostCfg(tr.node).callsign || tr.node)}</b> (${esc(tr.engine)}) in ${tr.ms} ms · “${esc((tr.text || '').trim().slice(0, 140))}”` : esc(tr.error || 'HTTP ' + tr.status)}</span></div>` : ''}
        <table class="t fx"><tr><th style="width:11%">NODE</th><th style="width:25%">ENGINE</th><th style="width:20%">STATE</th><th style="width:11%">LOAD</th><th class="r" style="width:7%">REQUESTS</th><th class="r" style="width:6%">ERRORS</th><th class="r" style="width:8%">FIRST BYTE</th><th class="r" style="width:6%">TOK/S</th><th class="r" style="width:8%">ROUTING</th></tr>
        ${p.backends.map(b => `<tr><td><b>${esc(hostCfg(b.host).callsign || b.host)}</b> <span class="c-dim">:${b.port}</span></td>
          <td>${esc(b.name || '')} <span class="tag ${b.managed ? esc(b.rt) : 'ext'}">${esc(RT_LABEL[b.rt] || b.rt)}${b.managed ? '' : ' · EXT'}</span></td>
          <td class="${b.usable ? 'c-ok' : b.disabled ? 'c-dim' : 'c-warn'}" title="${esc(b.why || '')}" >${b.usable ? 'IN ROTATION' : esc((b.why || b.state).toUpperCase())}</td>
          <td><div class="row" style="height:auto"><div class="meter cy" style="max-width:70px"><i style="width:${clamp(100 * b.inflight / Math.max(b.slots, 1), 0, 100)}%"></i></div><span>${b.inflight}/${b.slots}</span></div></td>
          <td class="r">${b.req}</td><td class="r ${b.err ? 'c-warn' : 'c-dim'}">${b.err}</td><td class="r">${b.ttfb != null ? b.ttfb + ' ms' : '—'}</td><td class="r">${b.tps ?? '—'}</td>
          <td class="r"><button class="btn sm ${b.disabled ? 'green' : 'ghost'}" data-drain="${esc(b.id)}" data-off="${b.disabled ? '' : '1'}">${b.disabled ? 'RESTORE' : 'DRAIN'}</button></td></tr>`).join('')}</table>`;
    }).join('') || `<div class="empty" style="margin-top:10px">NO ENGINES SERVING — every engine you deploy joins the balancer automatically</div>`;
    const rec = (g.recent || []).slice(-14).reverse();
    return `<div class="netsum"><div style="flex:2"><small>ENDPOINT — OPENAI-COMPATIBLE</small><b class="c-amb sel" style="font-size:16px">${g.enabled ? esc(g.url) : 'OFFLINE'}</b>
          <span class="c-dim" style="font-size:10.5px">${g.listen_err ? `<span class="c-crit">cannot listen on ${esc(g.listen_err)}</span>` : 'listening on ' + (g.listen || []).map(esc).join(' , ')}${g.key ? ' · API key required' : ' · no API key'}</span></div>
        ${stat('REQ / MIN', g.rpm ?? 0)}${stat('IN FLIGHT', g.inflight ?? 0)}${stat('ENGINES', `${g.live ?? 0} / ${g.engines ?? 0}`)}${stat('TOTAL', g.total.req ?? 0)}${stat('ERRORS', g.total.err ?? 0, g.total.err ? 'c-warn' : '')}${stat('FAILOVERS', g.total.retries ?? 0)}</div>
      <div class="netbar" style="align-items:flex-end;flex-wrap:wrap">
        <div class="fld" style="flex:2;min-width:260px"><label>STRATEGY</label><select class="inp" data-gs>${Object.entries(g.strategies || {}).map(([k, v]) => `<option value="${k}" ${k === g.strategy ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select></div>
        <div class="fld"><label>REACHABLE FROM</label><div style="display:flex;gap:4px"><button class="chip ${g.bind === 'lan' ? 'on' : ''}" data-gb="lan">LAN</button><button class="chip ${g.bind === 'local' ? 'on' : ''}" data-gb="local">THIS MACHINE ONLY</button></div></div>
        <div class="fld" style="flex:1;min-width:190px"><label>API KEY ${g.key ? '<span class="c-ok">SET</span>' : '<span class="c-dim">NONE</span>'}</label><div style="display:flex;gap:4px"><input class="inp" data-gk type="text" style="-webkit-text-security:disc" placeholder="${g.key ? 'replace key…' : 'optional bearer key'}" autocomplete="off"><button class="btn sm" data-gkset>SET</button>${g.key ? '<button class="btn sm ghost" data-gkclr>CLEAR</button>' : ''}</div></div>
        <button class="btn ${g.enabled ? 'red' : 'green'}" data-gen>${g.enabled ? 'TAKE OFFLINE' : 'BRING ONLINE'}</button></div>
      ${pools}
      <div class="hsep">RECENT REQUESTS</div>
      ${rec.length ? `<table class="t"><tr><th>TIME</th><th>CLIENT</th><th>MODEL</th><th>ROUTED TO</th><th class="r">STATUS</th><th class="r">TOTAL</th><th class="r">FIRST BYTE</th><th class="r">TOKENS</th><th class="r">TOK/S</th></tr>
        ${rec.map(r => `<tr><td class="c-dim">${hms(r.ts)}</td><td>${esc(r.client)}</td><td>${esc(r.model || '—')}${r.stream ? ' <span class="c-dim">stream</span>' : ''}</td><td>${r.host ? `<b>${esc(hostCfg(r.host).callsign || r.host)}</b>${r.tries > 1 ? ` <span class="c-warn">after ${r.tries - 1} failover${r.tries > 2 ? 's' : ''}</span>` : ''}` : '<span class="c-dim">—</span>'}</td>
          <td class="r ${r.status >= 400 || !r.status ? 'c-warn' : 'c-ok'}" title="${esc(r.err || '')}">${r.status || 'ERR'}</td><td class="r">${r.ms} ms</td><td class="r">${r.ttfb != null ? r.ttfb + ' ms' : '—'}</td><td class="r">${r.tokens || '—'}</td><td class="r">${r.tps ?? '—'}</td></tr>`).join('')}</table>` : '<div class="empty">NO REQUESTS YET</div>'}
      <div class="hsep">CONNECT A CLIENT</div>
      <pre class="term sel" style="max-height:none">export OPENAI_BASE_URL=${esc(g.url)}
export OPENAI_API_KEY=${g.key ? '&lt;your balancer key&gt;' : 'unused'}

curl ${esc(g.url)}/chat/completions -H 'Content-Type: application/json' \\
  -d '{"model": "${esc((g.pools.find(p => p.live) || g.pools[0] || { model: 'MODEL' }).model)}", "messages": [{"role": "user", "content": "hello"}]}'

<span class="d"># the response headers X-Labctl-Node / X-Labctl-Engine name the engine that answered</span></pre>`;
  }

  function render() {
    const ae = document.activeElement;
    if (m.el.firstChild && m.el.contains(ae) && /INPUT|SELECT/.test(ae.tagName)) return;      // do not redraw under the operator's cursor
    const sc = $('.pb', m.el)?.scrollTop || 0;
    m.el.innerHTML = `<div class="ph"><span class="tab">NETWORK</span><span class="sub">LINK CAPABILITY · PATH QUALITY · REQUEST ROUTING</span><button class="x" data-x>✕</button></div>
      <div class="tabs">${tabs.map(([k, l]) => `<button data-tab="${k}" class="${k === tab ? 'on' : ''}">${l}</button>`).join('')}</div>
      <div class="pb" style="min-height:min(560px,70vh)">${tab === 'links' ? links() : tab === 'matrix' ? matrix() : balancer()}</div>`;
    $('.pb', m.el).scrollTop = sc;
    $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
    $$('[data-tab]', m.el).forEach(b => b.onclick = () => { tab = b.dataset.tab; m.el.innerHTML = ''; render(); });
    const ra = $('[data-runall]', m.el); if (ra) ra.onclick = () => act(api('/api/nettest', { secs: 3 }), 'link test started').then(render, () => {});
    $$('[data-pair]', m.el).forEach(c => c.onclick = () => { const [src, dst] = c.dataset.pair.split('>'); act(api('/api/nettest', { src, dst, both: true }), `testing ${hostCfg(src).callsign} ⇄ ${hostCfg(dst).callsign}`).catch(() => {}); });
    const post = (b, label) => act(api('/api/gateway', b), label).then(r => { S.gw = r.gw; renderGw(); document.activeElement?.blur(); render(); }, () => {});
    const gs = $('[data-gs]', m.el); if (gs) gs.onchange = () => post({ strategy: gs.value }, 'strategy updated');
    $$('[data-gb]', m.el).forEach(b => b.onclick = () => post({ bind: b.dataset.gb }, b.dataset.gb === 'lan' ? 'balancer reachable from the LAN' : 'balancer restricted to this machine'));
    const ge = $('[data-gen]', m.el); if (ge) ge.onclick = async () => {
      const on = !S.gw.enabled;
      if (!on && !await confirmBox('TAKE BALANCER OFFLINE', 'Clients using the central endpoint will be refused. Engines keep running and stay reachable on their own ports.', 'TAKE OFFLINE', { danger: true })) return;
      post({ enabled: on }, on ? 'balancer online' : 'balancer offline');
    };
    const ks = $('[data-gkset]', m.el); if (ks) ks.onclick = () => { const v = $('[data-gk]', m.el).value.trim(); if (!v) return toast('enter a key first', 'err'); $('[data-gk]', m.el).value = ''; post({ key: v }, 'API key set'); };
    const kc = $('[data-gkclr]', m.el); if (kc) kc.onclick = () => post({ key: '' }, 'API key cleared');
    $$('[data-drain]', m.el).forEach(b => b.onclick = () => post({ backend: b.dataset.drain, disabled: !!b.dataset.off }, b.dataset.off ? 'engine drained from rotation' : 'engine restored'));
    $$('[data-gtest]', m.el).forEach(b => b.onclick = async () => {
      const model = b.dataset.gtest; NETUI.test[model] = 'run'; render();
      try { NETUI.test[model] = await api('/api/gateway/test', { model }); } catch (e) { NETUI.test[model] = { ok: false, error: e.message }; }
      render();
    });
  }
  m.refresh = render; render();
  return m;
}
