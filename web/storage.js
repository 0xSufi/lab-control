/* LAB//CONTROL — storage: physical drives and their health, volumes, and live per-device I/O. */
'use strict';

const IOHIST = {};                     // host -> dev -> [{r,w,ut}]
function trackIo(host, d) {
  const H = IOHIST[host] = IOHIST[host] || {};
  for (const [dev, v] of Object.entries(d.io || {})) { if (!v.disk) continue; (H[dev] = H[dev] || []).push([v.r, v.w, v.ut]); if (H[dev].length > 90) H[dev].shift(); }
}
const drivesOf = hid => S.hosts[hid]?.inv?.storage?.drives || [];
const tb = n => n >= 1e12 ? (n / 1e12).toFixed(n >= 1e13 ? 0 : 1) + ' TB' : Math.round(n / 1e9) + ' GB';
const hoursAge = h => h == null ? '—' : h >= 8760 ? (h / 8760).toFixed(1) + ' y' : Math.round(h / 24) + ' d';
function driveLink(d) {
  const sm = d.smart || {};
  if (d.link) { const lo = d.link_max && (d.link.gts < d.link_max.gts || d.link.x < d.link_max.x); return { text: `PCIe ${d.link.gen} ×${d.link.x}`, sub: lo ? `drive supports ${d.link_max.gen} ×${d.link_max.x}` : '', low: lo }; }
  if (sm.sata_cur) { const lo = sm.sata_max && parseFloat(sm.sata_cur) < parseFloat(sm.sata_max); return { text: `SATA ${sm.sata_cur.replace(' Gb/s', 'G')}`, sub: lo ? `drive supports ${sm.sata_max.replace(' Gb/s', 'G')}` : '', low: lo }; }
  return { text: (d.tran || '—').toUpperCase(), sub: '', low: false };
}
function driveHealth(d) {
  const sm = d.smart || {};
  if (sm.standby && sm.passed == null) return ['ASLEEP', 'c-dim'];
  if (sm.passed == null) return ['NO DATA', 'c-dim'];
  if (sm.passed === false || sm.crit > 0) return ['FAILING', 'c-crit'];
  if (sm.pending || sm.uncorrect || sm.realloc || sm.media_err || (sm.wear || 0) >= 90) return ['WATCH', 'c-warn'];
  return ['HEALTHY', 'c-ok'];
}
/* Which physical drive backs a filesystem source such as /dev/nvme0n1p2. */
function backingDrive(hid, src) {
  const n = (src || '').replace('/dev/', '');
  return drivesOf(hid).find(d => d.name === n || (d.parts || []).some(p => p.name === n)) || null;
}
function driveVerdicts(hid, d) {
  const sm = d.smart || {}, t = (S.disktests || {})[hid + ':' + d.name], v = [], L = driveLink(d);
  const sect = [sm.pending ? `${sm.pending} sectors pending reallocation` : '', sm.uncorrect ? `${sm.uncorrect} uncorrectable` : '', sm.realloc ? `${sm.realloc} reallocated` : '', sm.media_err ? `${sm.media_err} media errors` : ''].filter(Boolean);
  if (sm.passed === false) v.push(['warn', 'FAILING', 'SMART reports this drive as failing. Replace it.']);
  if (sect.length) v.push(['warn', 'SURFACE', `${sect.join(', ')}. The drive has met unreadable sectors — keep a second copy of what is on it and watch whether the count grows.`]);
  if ((sm.wear || 0) >= 80) v.push(['warn', 'WEAR', `${sm.wear}% of rated write endurance used.`]);
  if (sm.crc) v.push(['info', 'CABLE', `${sm.crc.toLocaleString()} interface CRC errors${sm.downshift ? ` and ${sm.downshift} link downshifts` : ''} over its life — that is the SATA cable or port, not the drive's media.`]);
  if (L.low) v.push([d.rota ? 'info' : 'warn', 'LINK', d.link ? `Running at ${L.text}; ${L.sub}. The slot or its lane sharing limits it.` : `Link is ${L.text}; ${L.sub}.${d.rota ? ' No practical loss for a hard disk, which tops out below 300 MB/s.' : ' That caps an SSD at about 280 MB/s.'}`]);
  if (t?.ok) {
    const peers = []; for (const hc of S.cfg.hosts) for (const o of drivesOf(hc.id)) { const pt = (S.disktests || {})[hc.id + ':' + o.name]; if (o.model === d.model && pt?.ok && !(hc.id === hid && o.name === d.name)) peers.push([pt.seq, hc.callsign]); }
    const best = peers.sort((a, b) => b[0] - a[0])[0];
    if (best && t.seq < best[0] * .5) v.push(['info', 'SLOW', `Read ${Math.round(t.seq)} MB/s; the same model reads ${Math.round(best[0])} MB/s on ${best[1]}. A full or busy flash drive does this.`]);
  }
  if ((sm.hours || 0) >= 30000) v.push(['info', 'AGE', `${sm.hours.toLocaleString()} power-on hours (${(sm.hours / 8760).toFixed(1)} years).`]);
  return v;
}

function driveTable(hid, compact) {
  const ds = drivesOf(hid), io = S.hosts[hid]?.slow?.io || {}, T = S.disktests || {};
  if (!ds.length) return '<div class="empty">NO DRIVE DATA YET</div>';
  const busy = Object.values(S.tasks).some(t => t.kind === 'disk' && t.status === 'running' && t.host === hid);
  const rows = ds.map(d => {
    const sm = d.smart || {}, L = driveLink(d), H = driveHealth(d), t = T[hid + ':' + d.name], live = io[d.name] || {};
    const temp = live.temp ?? sm.temp, hotT = d.rota ? 50 : 70;
    const mounts = (d.mounts.length ? d.mounts : (d.parts || []).flatMap(p => p.mounts)).filter(x => !x.startsWith('/boot'));
    return `<tr><td><b>${esc(d.name)}</b><div><span class="tag ${d.kind === 'HDD' ? 'ext' : d.kind === 'NVMe SSD' ? 'llamacpp' : 'strata'}" style="border-style:solid">${esc(d.kind)}</span></div></td>
      <td class="wrap">${esc(d.model || '—')}<div class="c-dim">${[sm.rpm ? sm.rpm + ' rpm' : '', d.fw ? 'fw ' + esc(d.fw) : '', d.serial ? 's/n …' + esc(d.serial.slice(-6)) : ''].filter(Boolean).join(' · ')}</div></td>
      <td>${tb(d.size)}</td><td><span class="${L.low && !d.rota ? 'c-warn' : ''}">${esc(L.text)}</span>${L.sub ? `<div class="c-dim">${esc(L.sub)}</div>` : ''}</td>
      <td><b class="${H[1]}">${H[0]}</b>${sm.standby ? '<div class="c-dim">spun down</div>' : ''}</td>
      <td class="${temp >= hotT ? 'c-warn' : ''}">${temp != null ? temp + '°C' : '—'}</td>
      <td>${sm.wear != null ? `<div class="row" style="height:auto"><div class="meter ${sm.wear >= 80 ? 'hot' : sm.wear >= 50 ? 'warm' : 'cool'}" style="max-width:54px"><i style="width:${clamp(sm.wear, 2, 100)}%"></i></div><span>${sm.wear}%</span></div>` : '<span class="c-dim">—</span>'}</td>
      ${compact ? '' : `<td>${hoursAge(sm.hours)}<div class="c-dim">${sm.cycles != null ? sm.cycles + ' cycles' : ''}</div></td><td>${sm.written ? tb(sm.written) : '<span class="c-dim">—</span>'}</td>`}
      <td class="bm" data-dt="${hid}:${d.name}" title="${t?.ok ? `measured ${dur(now() - t.ts)} ago — click to measure again` : t ? esc(t.err || '') : 'click to measure (read-only, about 5 s)'}">${t?.ok ? `<b>${Math.round(t.seq).toLocaleString()}</b> <span class="c-dim">MB/s</span>` : t ? '<span class="c-crit">failed</span>' : '<span class="c-dim">measure ▸</span>'}</td>
      <td>${t?.ok && t.iops ? `<b>${t.iops.toLocaleString()}</b> <span class="c-dim">IOPS</span><div class="c-dim">${(t.lat_us / 1000).toFixed(2)} ms avg</div>` : '<span class="c-dim">—</span>'}</td>
      ${compact ? '' : `<td class="wrap sel">${mounts.map(esc).join('<br>') || '<span class="c-dim">not mounted</span>'}</td>`}</tr>`;
  }).join('');
  const v = ds.flatMap(d => driveVerdicts(hid, d).map(x => `<div class="vd ${x[0]}"><span class="tg">${x[1]}</span><span><b>${esc(d.name)}</b> — ${esc(x[2])}</span></div>`)).join('');
  const head = compact
    ? `<table class="t nt cp"><tr><th>DRIVE</th><th>MODEL</th><th>SIZE</th><th>INTERFACE</th><th>HEALTH</th><th>TEMP</th><th>LIFE USED</th><th>SEQ READ</th><th>RANDOM 4K</th></tr>`
    : `<table class="t nt fx"><tr><th style="width:7%">DRIVE</th><th style="width:18%">MODEL</th><th style="width:5%">SIZE</th><th style="width:10%">INTERFACE</th><th style="width:7%">HEALTH</th><th style="width:4%">TEMP</th><th style="width:8%">LIFE USED</th><th style="width:6%">POWERED</th><th style="width:6%">WRITTEN</th><th style="width:8%">SEQ READ</th><th style="width:9%">RANDOM 4K</th><th style="width:12%">MOUNTED AT</th></tr>`;
  return `${head}${rows}</table>${busy ? '<div class="vd info"><span class="tg">TESTING</span><span>a read test is running on this node…</span></div>' : ''}${v}`;
}

function volumeTable(hid) {
  const h = S.hosts[hid] || {}, sl = h.slow || {}, io = sl.io || {}, T = S.disktests || {}, hc = hostCfg(hid);
  const vols = (sl.disks || []).filter(d => !d.remote);
  if (!vols.length) return '<div class="empty">NO VOLUME DATA YET</div>';
  const notes = [];
  const rows = vols.map(v => {
    const p = 100 * (1 - v.free / Math.max(v.total, 1)), d = backingDrive(hid, v.src), part = (v.src || '').replace('/dev/', ''), a = io[part] || io[d?.name] || {};
    const t = d && T[hid + ':' + d.name], ip = v.inodes ? 100 * (1 - v.ifree / v.inodes) : null;
    const tags = [hc.model_dir && hc.model_dir.startsWith(v.mnt) && (v.mnt !== '/' || !vols.some(o => o.mnt !== '/' && hc.model_dir.startsWith(o.mnt))) ? 'MODELS' : '', v.mnt === '/' ? 'SYSTEM' : '', v.ro ? 'READ-ONLY' : ''].filter(Boolean);
    if (v.mnt !== '/' && v.reserved >= 10 * 2 ** 30 && p >= 90) notes.push(`<b>${esc(v.mnt)}</b> ${bytes(v.reserved, 0)}`);
    return `<tr><td class="sel"><b>${esc(v.mnt)}</b> ${tags.map(x => `<span class="tag ext" style="border-style:solid${x === 'MODELS' ? ';color:var(--amber)' : ''}">${x}</span>`).join(' ')}</td>
      <td>${esc(v.fs)} <span class="c-dim">${esc(v.opts || '')}</span></td><td>${d ? `${esc(d.name)} <span class="c-dim">${esc(d.kind)}</span>` : `<span class="c-dim">${esc(v.dev)}</span>`}</td>
      <td class="r">${bytes(v.total, 0)}</td><td><div class="row" style="height:auto"><div class="meter ${p >= 95 ? 'hot' : p >= 88 ? 'warm' : 'cool'}"><i style="width:${p}%"></i></div><span>${p.toFixed(0)}%</span></div></td>
      <td class="r ${v.free < 25 * 2 ** 30 ? 'c-warn' : ''}">${bytes(v.free, 0)}</td><td class="r c-dim">${v.reserved ? bytes(v.reserved, 0) : '—'}</td><td class="r ${ip >= 90 ? 'c-warn' : 'c-dim'}">${ip != null ? ip.toFixed(0) + '%' : '—'}</td>
      <td class="r">${a.r != null ? `↓${bytes(a.r)}/s ↑${bytes(a.w)}/s` : '—'}</td><td class="r">${t?.ok ? eta(80, t.seq * 8) : '<span class="c-dim">—</span>'}</td></tr>`;
  }).join('');
  return `<table class="t fx"><tr><th style="width:23%">MOUNT</th><th style="width:13%">FILESYSTEM</th><th style="width:13%">DRIVE</th><th class="r" style="width:6%">SIZE</th><th style="width:14%">USED</th><th class="r" style="width:6%">FREE</th><th class="r" style="width:6%">RESERVED</th><th class="r" style="width:5%">INODES</th><th class="r" style="width:9%">READ ↓ WRITE ↑</th><th class="r" style="width:5%" title="time to read an 80 GB model from this volume at its measured sequential speed">80 GB LOAD</th></tr>${rows}</table>${notes.length ? `<div class="vd info"><span class="tg">RESERVED</span><span>${notes.join(' · ')} held back for root — the ext4 default of 5%. On a data volume that reserve can be lowered with <span class="c-amb">tune2fs -m</span> to return most of it.</span></div>` : ''}`;
}

function ioRows(hid, compact) {
  const sl = S.hosts[hid]?.slow || {}, io = sl.io || {};
  const devs = drivesOf(hid).map(d => [d, io[d.name]]).filter(x => x[1]);
  if (!devs.length) return '<div class="empty">NO I/O DATA YET</div>';
  const W = compact ? [19, 17, 12, 11, 11, 11, 19] : [15, 16, 21, 9, 9, 10, 11, 6];
  return `<table class="t fx"><tr><th style="width:${W[0]}%">DEVICE</th><th style="width:${W[1]}%">BUSY</th><th style="width:${W[2]}%">${compact ? 'LAST 6 MIN' : 'LAST 6 MIN — read · write'}</th><th class="r" style="width:${W[3]}%">READ</th><th class="r" style="width:${W[4]}%">WRITE</th><th class="r" style="width:${W[5]}%">IOPS r · w</th><th class="r" style="width:${W[6]}%">WAIT r · w</th>${compact ? '' : `<th class="r" style="width:${W[7]}%">QUEUE</th>`}</tr>
    ${devs.map(([d, v]) => `<tr><td><b>${esc(d.name)}</b> <span class="c-dim">${esc(compact ? d.kind.replace(' SSD', '') : d.kind)}</span></td>
      <td><div class="row" style="height:auto"><div class="meter ${v.ut > 90 ? 'hot' : v.ut > 60 ? 'warm' : 'cy'}"><i style="width:${v.ut}%"></i></div><span>${v.ut.toFixed(0)}%</span></div></td>
      <td><canvas class="psp" data-io="${hid}:${d.name}"></canvas></td><td class="r">${bytes(v.r)}/s</td><td class="r">${bytes(v.w)}/s</td><td class="r">${Math.round(v.ri)} · ${Math.round(v.wi)}</td>
      <td class="r ${Math.max(v.ra, v.wa) > 50 ? 'c-warn' : ''}">${v.ra.toFixed(v.ra >= 100 ? 0 : 1)} · ${v.wa.toFixed(v.wa >= 100 ? 0 : 1)} ms</td>${compact ? '' : `<td class="r c-dim">${v.q.toFixed(1)}</td>`}</tr>`).join('')}</table>`;
}
function drawIoSparks(root) {
  $$('canvas[data-io]', root).forEach(c => { const [h, dev] = c.dataset.io.split(':'), d = (IOHIST[h] || {})[dev] || [];
    spark(c, [{ d: d.map(x => x[0]), c: '#338ced' }, { d: d.map(x => x[1]), c: '#e76624' }], { n: 90 }); });
}

function openStorage(tab = 'drives') {
  let timer = null;
  const m = openModal('', { cls: 'wide xwide', onclose: () => clearInterval(timer) });
  const tabs = [['drives', 'DRIVES'], ['volumes', 'VOLUMES'], ['io', 'LIVE I/O']];
  const hs = () => S.cfg.hosts, lab = h => h.callsign || h.id;

  function drives() {
    let n = 0, raw = 0, flash = 0, watch = [], hot = null, worn = null;
    for (const hc of hs()) for (const d of drivesOf(hc.id)) {
      n++; raw += d.size; if (!d.rota) flash++;
      const sm = d.smart || {}, t = S.hosts[hc.id]?.slow?.io?.[d.name]?.temp ?? sm.temp, H = driveHealth(d)[0];
      if (H === 'WATCH' || H === 'FAILING') watch.push(`${lab(hc)} ${d.name}`);
      if (t != null && (!hot || t > hot[0])) hot = [t, `${lab(hc)} ${d.name}`];
      if (sm.wear != null && (!worn || sm.wear > worn[0])) worn = [sm.wear, `${lab(hc)} ${d.name}`];
    }
    const running = Object.values(S.tasks).some(t => t.kind === 'disk' && t.status === 'running');
    const tile = (k, v, sub = '', c = '') => `<div><small>${k}</small><b class="${c}">${v}</b>${sub ? `<span class="c-dim" style="font-size:10.5px">${esc(sub)}</span>` : ''}</div>`;
    return `<div class="netsum">${tile('DRIVES', n, `${flash} flash · ${n - flash} spinning`)}${tile('RAW CAPACITY', tb(raw))}${tile('NEED ATTENTION', watch.length || 'none', watch.join(', '), watch.length ? 'c-warn' : 'c-ok')}
        ${tile('HOTTEST', hot ? hot[0] + '°C' : '—', hot ? hot[1] : '')}${tile('MOST WORN FLASH', worn ? worn[0] + '%' : '—', worn ? worn[1] : '')}</div>
      <div class="netbar"><div class="c-dim" style="flex:1;font-size:11.5px;line-height:1.5">Health comes from SMART, read every 30 minutes without waking sleeping disks. Speeds are measured on demand: 3 s of sequential 1 MiB reads, then 2 s of random 4 KiB reads at queue depth 1, straight from the device, bypassing the page cache. <b class="c-amb">Nothing is written.</b></div>
        <button class="btn ${running ? '' : 'go'}" data-dtall ${running ? 'disabled' : ''}>${running ? 'MEASURING…' : 'MEASURE ALL DRIVES'}</button></div>`
      + hs().map(hc => `<div class="hsep">${esc(lab(hc))} · ${esc(hc.label)}${S.hosts[hc.id]?.inv?.storage && !S.hosts[hc.id].inv.storage.smart ? ' <span class="c-dim">— no SMART access</span>' : ''}</div>${driveTable(hc.id)}`).join('');
  }
  function volumes() {
    let tot = 0, free = 0, full = 0, n = 0;
    for (const hc of hs()) for (const v of (S.hosts[hc.id]?.slow?.disks || []).filter(d => !d.remote)) { n++; tot += v.total; free += v.free; if (1 - v.free / v.total >= .95) full++; }
    const tile = (k, v, sub = '', c = '') => `<div><small>${k}</small><b class="${c}">${v}</b>${sub ? `<span class="c-dim" style="font-size:10.5px">${sub}</span>` : ''}</div>`;
    return `<div class="netsum">${tile('VOLUMES', n)}${tile('FORMATTED CAPACITY', bytes(tot, 0))}${tile('FREE', bytes(free, 0), `${(100 * free / Math.max(tot, 1)).toFixed(0)}% of the lab`)}${tile('95% FULL OR MORE', full || 'none', '', full ? 'c-warn' : 'c-ok')}</div>`
      + hs().map(hc => `<div class="hsep">${esc(lab(hc))} · ${esc(hc.label)}</div>${volumeTable(hc.id)}`).join('');
  }
  function io() {
    return `<div class="cgrid">${hs().map(hc => { const h = S.hosts[hc.id] || {}, p = h.slow?.psi || {}, f = h.fast || {};
      return `<div class="cc"><div class="ct">${esc(lab(hc))} — DISK THROUGHPUT <small>${f.ior != null ? `read ${bytes(f.ior)}/s · write ${bytes(f.iow)}/s` : ''}</small>
        <span class="psi ${p.full10 >= 25 ? 'c-warn' : 'c-dim'}" title="share of the last 10 s in which every runnable task was stalled waiting for disk (kernel pressure-stall information)">STALLED ${p.full10 != null ? p.full10.toFixed(0) + '%' : '—'} <span class="c-dim">· 1 min ${p.full60 != null ? p.full60.toFixed(0) + '%' : '—'}</span></span></div>
        <div data-ioch="${hc.id}"></div></div>`; }).join('')}</div>`
      + hs().map(hc => { const top = S.hosts[hc.id]?.slow?.iotop || [];
        return `<div class="hsep">${esc(lab(hc))} · DEVICES</div>${ioRows(hc.id)}
          <div class="iotop"><span class="c-dim">BUSIEST TASKS</span>${top.length ? top.map(t => `<span><b>${esc(t.name)}</b> <span class="c-dim">${t.pid}</span> ↓${bytes(t.r)}/s ↑${bytes(t.w)}/s</span>`).join('') : '<span class="c-dim">none above 4 KB/s (tasks owned by other users are not visible)</span>'}</div>`; }).join('');
  }
  function ioCharts() {
    for (const hc of hs()) {
      const el = $(`[data-ioch="${hc.id}"]`, m.el); if (!el) continue;
      const rows = S.hosts[hc.id]?.hist || [], end = rows.length ? rows[rows.length - 1][0] : 0;
      const grid = Array.from({ length: 300 }, (_, i) => end - 299 + i);
      timeChart(el).update({ x: grid, live: true, stacked: false, unit: 'MB/s', fmt: v => v >= 100 ? v.toFixed(0) : v.toFixed(1),
        series: [{ name: 'read', color: '#338ced', data: alignSeries(grid, rows, r => (r[10] || 0) / 1e6, 3) }, { name: 'write', color: '#e76624', data: alignSeries(grid, rows, r => (r[11] || 0) / 1e6, 3) }] });
    }
  }
  function render(full) {
    const sc = $('.pb', m.el)?.scrollTop || 0;
    if (tab === 'io' && !full && $('[data-ioch]', m.el)) {      // keep chart elements (and their hover state) alive
      const tmp = document.createElement('div'); tmp.innerHTML = io();
      const cur = $('.pb', m.el);
      $$('.hsep, table.t, .iotop', cur).forEach(e => e.remove());
      $$('.cc .ct', cur).forEach((e, i) => { e.innerHTML = $$('.cc .ct', tmp)[i].innerHTML; });
      [...tmp.children].slice(1).forEach(e => cur.appendChild(e));
    } else {
      m.el.innerHTML = `<div class="ph"><span class="tab">STORAGE</span><span class="sub">DRIVES · HEALTH · VOLUMES · LIVE I/O</span><button class="x" data-x>✕</button></div>
        <div class="tabs">${tabs.map(([k, l]) => `<button data-tab="${k}" class="${k === tab ? 'on' : ''}">${l}</button>`).join('')}</div>
        <div class="pb" style="min-height:min(620px,74vh)">${tab === 'drives' ? drives() : tab === 'volumes' ? volumes() : io()}</div>`;
      $$('[data-x]', m.el).forEach(b => b.onclick = () => closeModal(m.v));
      $$('[data-tab]', m.el).forEach(b => b.onclick = () => { tab = b.dataset.tab; render(true); });
    }
    $('.pb', m.el).scrollTop = sc;
    bindDriveTests(m.el);
    const all = $('[data-dtall]', m.el); if (all) all.onclick = () => act(api('/api/disktest', {}), 'drive tests started on every node').then(() => render(true), () => {});
    if (tab === 'io') { ioCharts(); drawIoSparks(m.el); }
  }
  m.refresh = () => render(false);
  timer = setInterval(() => { if (tab === 'io' && STACK[STACK.length - 1] === m) ioCharts(); }, 1000);
  render(true);
  return m;
}
function bindDriveTests(root) {
  $$('[data-dt]', root).forEach(c => c.onclick = () => { const [host, dev] = c.dataset.dt.split(':'); act(api('/api/disktest', { host, dev }), `measuring ${hostCfg(host).callsign} /dev/${dev}`).catch(() => {}); });
}
