#!/usr/bin/env node
// Regenerates the README screenshots from a running console.
//   node docs/shots.mjs [http://127.0.0.1:7700] [name ...]
// Needs Node 22+ and Google Chrome. It only opens views and never submits an order.
import { spawn } from 'node:child_process';
import { writeFileSync, mkdtempSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const args = process.argv.slice(2);
const URL_ = args[0]?.startsWith('http') ? args.shift() : 'http://127.0.0.1:7700';
const OUT = join(dirname(fileURLToPath(import.meta.url)), 'screenshots');
const W = 1920, H = 1080, PORT = 9333;
const sleep = ms => new Promise(r => setTimeout(r, ms));
mkdirSync(OUT, { recursive: true });

const chrome = spawn(process.env.CHROME || 'google-chrome', ['--headless=new', `--remote-debugging-port=${PORT}`,
  `--user-data-dir=${mkdtempSync(join(tmpdir(), 'labshot-'))}`, `--window-size=${W},${H}`, '--hide-scrollbars', '--no-first-run',
  '--disable-gpu', '--force-device-scale-factor=1', 'about:blank'], { stdio: 'ignore' });
let tab;
for (let i = 0; i < 60 && !tab; i++) {
  try { tab = (await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()).find(t => t.type === 'page'); } catch { await sleep(250); }
}
if (!tab) { chrome.kill(); throw new Error('Chrome did not start'); }
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
let seq = 0; const pending = new Map(); const errors = [];
ws.onmessage = e => {
  const m = JSON.parse(e.data);
  if (m.id && pending.has(m.id)) { const [res, rej] = pending.get(m.id); pending.delete(m.id); m.error ? rej(new Error(m.error.message)) : res(m.result); }
  else if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text);
};
const send = (method, params = {}) => new Promise((res, rej) => { pending.set(++seq, [res, rej]); ws.send(JSON.stringify({ id: seq, method, params })); });
const js = async expr => {
  const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
  return r.result.value;
};
await send('Page.enable'); await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: W, height: H, deviceScaleFactor: 1, mobile: false });
await send('Page.navigate', { url: URL_ });
await sleep(8000);                                   // boot animation, first telemetry, sparkline history

// Each view: a snippet that opens it. Everything but the wall is cropped to its panel.
const views = {
  'overview': null,
  'deploy-order': `(()=>{const m=S.models.find(m=>m.runtimes[0]==='llamacpp')||S.models.find(m=>m.runtimes.length);
                    const h=Object.keys(S.hosts).find(h=>S.hosts[h].online&&gpuList(h).length&&!m.loc[h])||Object.keys(S.hosts)[0];
                    openOrder({mode:'deploy',host:h,model:m});})()`,
  'engine': `(()=>{for(const h of Object.keys(S.hosts)){const d=(S.hosts[h].slow?.deps||[]).find(d=>d.state==='online');if(d)return openDep(h,d.spec.id);}})()`,
  'node': `openHost(Object.keys(S.hosts).sort((a,b)=>(S.hosts[b].slow?.disks||[]).length-(S.hosts[a].slow?.disks||[]).length)[0],'overview')`,
  'compute-fleet': `(async()=>{openCompute('fleet');await new Promise(r=>setTimeout(r,600));document.querySelector('.modal [data-win="1h"]')?.click();})()`,
  'compute-tasks': `openCompute('tasks')`,
  'storage-drives': `openStorage('drives')`,
  'storage-io': `openStorage('io')`,
  'network-interfaces': `openNet('links')`,
  'network-matrix': `openNet('matrix')`,
  'balancer': `openNet('balancer')`,
};
for (const [name, open] of Object.entries(views)) {
  if (args.length && !args.includes(name)) continue;
  await js(`(()=>{while(STACK.length)closeModal();})()`);
  await sleep(300);
  let clip;
  if (open) {
    await js(open);
    await sleep(3500);
    const r = await js(`(()=>{const m=document.querySelector('.modal');if(!m)return null;const b=m.getBoundingClientRect();
      const body=m.querySelector('.pb, pre, .log');return [b.left,b.top,b.width,b.height];})()`);
    if (!r) { console.log('skip', name, '— nothing to show'); continue; }
    const pad = 14, x = Math.max(r[0] - pad, 0), y = Math.max(r[1] - pad, 0);
    clip = { x, y, width: Math.min(r[2] + 2 * pad, W - x), height: Math.min(r[3] + 2 * pad, H - y), scale: 1 };
  }
  const shot = await send('Page.captureScreenshot', { format: 'png', ...(clip ? { clip } : {}) });
  writeFileSync(join(OUT, name + '.png'), Buffer.from(shot.data, 'base64'));
  console.log('wrote', name + '.png', clip ? `${Math.round(clip.width)}×${Math.round(clip.height)}` : `${W}×${H}`);
}
await js(`(()=>{while(STACK.length)closeModal();})()`);
if (errors.length) console.log('page errors:', errors);
try { await send('Browser.close'); } catch { }
chrome.kill();
