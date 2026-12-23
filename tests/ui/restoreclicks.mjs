// 1.3.0: click matrix for the two new buttons (Dựng lại nguồn…, Failback…) against a REAL migui and a REAL state
// directory. Unlike clickmatrix.mjs this drives the live stack: it changes the source cloud. Run it on a lab only.
//
//   node tests/ui/restoreclicks.mjs --url http://127.0.0.1:8787/ --user U --password P --cdp 9223 --out DIR \
//        --ident rsa-vm --ssh "ssh -i key.txt root@HOST"
//
// --ssh is how the script deletes the source VM between cases (the engine must refuse while it is still there).
import fs from 'node:fs/promises';
import { execFile } from 'node:child_process';

const arg = Object.fromEntries(process.argv.slice(2).flatMap((x, i, a) => x.startsWith('--') ? [[x.slice(2), a[i + 1]]] : []));
if (!arg.url || !arg.user || !arg.password || !arg.out || !arg.ident) {
  throw Error('Use --url URL --user USER --password PASSWORD --out DIR --ident IDENT [--cdp PORT] [--ssh CMD]');
}
const cdpBase = `http://127.0.0.1:${arg.cdp || 9223}`;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (s) => JSON.stringify(s);
const rows = [];
let ws, seq = 0, pass = 0, fail = 0;
const pending = new Map();
await fs.mkdir(arg.out, { recursive: true });

function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq, t = setTimeout(() => { pending.delete(id); reject(Error('CDP timeout ' + method)); }, 60000);
    pending.set(id, { resolve, reject, t });
    ws.send(JSON.stringify({ id, method, params }));
  });
}
async function ev(expr) {
  const x = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
  if (x.exceptionDetails) throw Error(x.exceptionDetails.exception?.description || x.exceptionDetails.text);
  return x.result.value;
}
async function wait(expr, ms = 60000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (await ev(expr)) return true; await sleep(200); }
  throw Error(`wait timed out (${ms} ms): ${expr}`);
}
async function shot(name) {
  const r = await send('Page.captureScreenshot', { format: 'png' });
  await fs.writeFile(`${arg.out}/${name}.png`, Buffer.from(r.data, 'base64'));
  return `${name}.png`;
}
function sh(cmd) {
  return new Promise((resolve) => execFile('bash', ['-lc', cmd], { maxBuffer: 1 << 24 },
    (e, out, err) => resolve((out || '') + (err || ''))));
}
// A button of the history row whose text holds <ident>, found by its label.
const rowBtn = (ident, label) => `(()=>{for(const tr of document.querySelectorAll('#hist-rows tr')){` +
  `if(!tr.textContent.includes(${q(ident)}))continue;` +
  `for(const b of tr.querySelectorAll('button'))if(b.textContent.trim().startsWith(${q(label)}))return b;}return null})()`;
async function clickRowBtn(ident, label) {
  await wait(`${rowBtn(ident, label)}!==null`, 30000);
  return ev(`(()=>{const b=${rowBtn(ident, label)};b.scrollIntoView({block:'center'});b.click();return true})()`);
}
const only = arg.only ? new Set(arg.only.split(',')) : null;  // --only U10,U11,… : run a subset of the matrix
async function test(id, what, expected, fn) {
  if (only && !only.has(id) && !only.has(id.split('-')[0])) return;
  let ok = false, detail = '', png = '';
  try { [ok, detail] = await fn(); } catch (e) { ok = false; detail = String(e.message || e).slice(0, 300); }
  try { png = await shot(id); } catch { /* a screenshot is evidence, never the verdict */ }
  rows.push({ id, what, expected, ok, detail, png });
  if (ok) pass++; else fail++;
  console.log(`${ok ? 'PASS' : 'FAIL'} ${id} ${what}${detail ? ' :: ' + detail : ''}`);
}
const dialogText = `(document.getElementById('action-dialog').open?document.getElementById('action-dialog').textContent:'')`;
const flashText = `document.getElementById('flash').textContent`;
async function closeDialogIfOpen() {
  if (await ev(`document.getElementById('action-dialog').open`)) {
    await ev(`document.getElementById('dialog-close').click()`);
    await wait(`!document.getElementById('action-dialog').open`, 10000);
  }
}
async function openHistory() {
  await ev(`location.hash='#history'`);
  await wait(`!document.getElementById('screen-history').classList.contains('hidden')`, 20000);
  await ev(`document.getElementById('hist-refresh').click()`);
  await sleep(2500);
}

// --- connect and log in --------------------------------------------------------------------------------------------
const target = await (await fetch(cdpBase + '/json/new?about:blank', { method: 'PUT' })).json();
ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.addEventListener('open', res, { once: true }); ws.addEventListener('error', rej, { once: true }); });
ws.addEventListener('message', (m) => {
  const msg = JSON.parse(m.data);
  const p = pending.get(msg.id);
  if (!p) return;
  clearTimeout(p.t); pending.delete(msg.id);
  msg.error ? p.reject(Error(msg.error.message)) : p.resolve(msg.result);
});
await send('Page.enable'); await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1500, height: 1100, deviceScaleFactor: 1, mobile: false });
await send('Page.navigate', { url: arg.url });
await wait(`!!document.getElementById('login-form')`, 30000);
if (await ev(`!document.getElementById('nav').classList.contains('hidden')`)) {
  await ev(`document.getElementById('logout').click()`);
  await wait(`!document.getElementById('screen-login').classList.contains('hidden')`);
}
await ev(`(()=>{document.getElementById('login-user').value=${q(arg.user)};document.getElementById('login-password').value=${q(arg.password)};document.getElementById('login-form').requestSubmit();return true})()`);
await wait(`!document.getElementById('nav').classList.contains('hidden')`, 30000);
await openHistory();

// --- the matrix ----------------------------------------------------------------------------------------------------
await test('U1-BUTTONS-PRESENT', 'Lịch sử: hàng state ngoài UI có đủ 3 nút',
  'Rollback…, Dựng lại nguồn…, Failback… đều hiện trên hàng của VM', async () => {
    const labels = await ev(`(()=>{for(const tr of document.querySelectorAll('#hist-rows tr')){if(!tr.textContent.includes(${q(arg.ident)}))continue;return [...tr.querySelectorAll('button')].map(b=>b.textContent.trim())}return []})()`);
    return [labels.length === 3 && labels.some((l) => l.startsWith('Dựng lại nguồn')) && labels.some((l) => l.startsWith('Failback')),
      'nút: ' + labels.join(' | ')];
  });

await test('U2-RESTORE-REFUSED-SOURCE-ALIVE', 'Bấm "Dựng lại nguồn…" khi VM nguồn VẪN còn',
  'Engine từ chối (R2), hiện câu từ chối, KHÔNG mở hộp thoại', async () => {
    await ev(`${flashText}=''`);
    await clickRowBtn(arg.ident, 'Dựng lại nguồn');
    await wait(`${flashText}.trim()!==''`, 60000);
    const msg = await ev(flashText);
    const opened = await ev(`document.getElementById('action-dialog').open`);
    // The engine's own refusal, whichever check fires first (the restored VM holds the volumes: R4 before R2).
    return [!opened && /restore-source/.test(msg) && /in use|still there/i.test(msg), msg.slice(0, 220)];
  });

await test('U3-FAILBACK-REFUSED-SOURCE-ALIVE', 'Bấm "Failback…" khi VM nguồn VẪN còn',
  'Engine từ chối, không mở hộp thoại', async () => {
    await ev(`${flashText}=''`);
    await clickRowBtn(arg.ident, 'Failback');
    await wait(`${flashText}.trim()!==''`, 60000);
    const msg = await ev(flashText);
    return [!await ev(`document.getElementById('action-dialog').open`) && msg.trim() !== '', msg.slice(0, 220)];
  });

if (arg.ssh && (!only || only.has('U4'))) {
  console.log('--- deleting the source VM so the next cases are the real thing ---');
  console.log(await sh(`${arg.ssh} "export PATH=/opt/mig-venv/bin:\\$PATH; . /opt/mig/src/public-openrc.sh >/dev/null 2>&1; openstack server unlock ${arg.ident} 2>/dev/null; openstack server delete --wait ${arg.ident} && echo DELETED"`));
  await openHistory();
}

await test('U4-FAILBACK-REFUSED-VOLUMES-PRESENT', 'Bấm "Failback…" khi nguồn mất nhưng volume còn đủ',
  'Engine chỉ sang restore-source, không mở hộp thoại', async () => {
    await ev(`${flashText}=''`);
    await clickRowBtn(arg.ident, 'Failback');
    await wait(`${flashText}.trim()!==''`, 60000);
    const msg = await ev(flashText);
    return [!await ev(`document.getElementById('action-dialog').open`) && /restore-source/.test(msg), msg.slice(0, 220)];
  });

await test('U5-RESTORE-DIALOG-OPENS', 'Bấm "Dựng lại nguồn…" khi nguồn mất, volume còn',
  'Hộp thoại mở, liệt kê volume + port + nguồn gốc thứ tự NIC, nói rõ đích không bị đụng', async () => {
    await clickRowBtn(arg.ident, 'Dựng lại nguồn');
    await wait(`document.getElementById('action-dialog').open`, 60000);
    const t = await ev(dialogText);
    return [/KHÔNG bị đọc hay đụng tới/.test(t) && /thứ tự NIC đọc từ/.test(t), t.replace(/\s+/g, ' ').slice(0, 300)];
  });

await test('U5b-CUTOVER-TIME', 'Dòng "Cutover:" trong hộp thoại',
  'Hiển thị đúng thời điểm t-stop (trong vòng 24 h), không phải rác do sai kiểu dữ liệu', async () => {
    const t = await ev(dialogText);
    const m = /Cutover:\s*(\d{2})\/(\d{2})\s+(\d{2}):(\d{2})/.exec(t);
    if (!m) return [false, 'không tìm thấy dòng Cutover: ' + t.replace(/\s+/g, ' ').slice(0, 120)];
    const now = new Date();
    const shown = new Date(now.getFullYear(), Number(m[2]) - 1, Number(m[1]), Number(m[3]), Number(m[4]));
    const off = Math.abs(shown - now) / 3600000;
    return [off < 24, `hiện "${m[0]}", lệch ${off.toFixed(1)} h so với bây giờ`];
  });

await test('U6-ACCEPT-LOCKED', 'Chưa tick và chưa gõ tên', 'Nút chạy bị khóa', async () => {
  const d = await ev(`document.getElementById('dialog-accept').disabled`);
  return [d === true, 'disabled=' + d];
});

await test('U7-WRONG-NAME', 'Tick ack nhưng gõ sai tên', 'Nút chạy vẫn khóa', async () => {
  await ev(`(()=>{const d=document.getElementById('action-dialog');d.querySelector('input[type=checkbox]').click();const t=d.querySelector('input[type=text]');t.value='khong-phai-ten';t.dispatchEvent(new Event('input',{bubbles:true}));return true})()`);
  await sleep(400);
  return [await ev(`document.getElementById('dialog-accept').disabled`) === true, 'disabled sau khi gõ sai'];
});

await test('U8-RIGHT-NAME-UNLOCKS', 'Gõ đúng tên', 'Nút chạy mở khóa', async () => {
  await ev(`(()=>{const t=document.getElementById('action-dialog').querySelector('input[type=text]');t.value=${q(arg.ident)};t.dispatchEvent(new Event('input',{bubbles:true}));return true})()`);
  await sleep(400);
  return [await ev(`document.getElementById('dialog-accept').disabled`) === false, 'đã mở khóa'];
});

await test('U9-RUN-RESTORE', 'Bấm nút chạy trong hộp thoại', 'Job chạy và kết thúc OK, VM nguồn ACTIVE lại', async () => {
  await ev(`document.getElementById('dialog-accept').click()`);
  await wait(`!document.getElementById('screen-running').classList.contains('hidden')`, 60000);
  await shot('U9-running');
  await wait(`/(OK|FAIL|CANCELLED)/.test(document.getElementById('st-res').textContent)`, 600000);
  const state = await ev(`document.getElementById('st-res').textContent`);
  const log = await ev(`document.getElementById('run-log').textContent`);
  return [state.trim() === 'OK' && /restored and ACTIVE/.test(log), 'state=' + state.trim()];
});

await closeDialogIfOpen();

// --- failback: the source VM and one of its volumes are gone ---------------------------------------------------
if (arg.ssh && (!only || only.has('U11'))) {
  console.log('--- deleting the restored VM, one source volume, and stopping the destination VM ---');
  const rc = `export PATH=/opt/mig-venv/bin:\\$PATH; . /opt/mig/src/public-openrc.sh >/dev/null 2>&1;`;
  // the data volume (not the root one), read from the VM itself: after a failback the volume has a new name
  const vid = (await sh(`${arg.ssh} "${rc} openstack server show ${arg.ident} -f json -c volumes_attached | /opt/mig-venv/bin/python -c \\"import json,sys;print(json.load(sys.stdin)['volumes_attached'][-1]['id'])\\""`)).trim().split('\n').pop().trim();
  console.log('data volume: ' + vid);
  console.log(await sh(`${arg.ssh} "${rc} openstack server delete --wait ${arg.ident} && echo VM-DELETED"`));
  await sleep(10);
  console.log(await sh(`${arg.ssh} "${rc} openstack volume delete ${vid} && echo VOL-DELETED"`));
  console.log(await sh(`${arg.ssh} "export PATH=/opt/mig-venv/bin:\\$PATH; . /opt/mig/dst/public-openrc.sh >/dev/null 2>&1; openstack server stop ${arg.ident} 2>/dev/null; sleep 12; openstack server show ${arg.ident} -c status -f value"`));
  await openHistory();
}

await test('U10-RESTORE-REFUSED-VOLUME-GONE', 'Bấm "Dựng lại nguồn…" khi một volume nguồn đã mất',
  'Engine từ chối và chỉ sang failback', async () => {
    await ev(`${flashText}=''`);
    await clickRowBtn(arg.ident, 'Dựng lại nguồn');
    await wait(`${flashText}.trim()!==''`, 60000);
    const msg = await ev(flashText);
    return [!await ev(`document.getElementById('action-dialog').open`) && /failback/.test(msg), msg.slice(0, 220)];
  });

await test('U11-FAILBACK-DIALOG', 'Bấm "Failback…" khi volume đã mất',
  'Hộp thoại mở, liệt kê volume tạo lại, cảnh báo hai thời điểm, nêu trạng thái VM đích', async () => {
    await clickRowBtn(arg.ident, 'Failback');
    await wait(`document.getElementById('action-dialog').open`, 60000);
    const t = await ev(dialogText);
    return [/đã mất, tạo lại và copy từ đích/.test(t) && /SHUTOFF/.test(t) && /hai thời điểm/.test(t),
      t.replace(/\s+/g, ' ').slice(0, 320)];
  });

await test('U12-FAILBACK-ACCEPT-GATE', 'Khóa/mở nút chạy của hộp thoại failback',
  'Khóa khi chưa tick + chưa gõ; mở khi tick và gõ đúng tên', async () => {
    const locked = await ev(`document.getElementById('dialog-accept').disabled`);
    await ev(`(()=>{const d=document.getElementById('action-dialog');d.querySelector('input[type=checkbox]').click();const t=d.querySelector('input[type=text]');t.value=${q(arg.ident)};t.dispatchEvent(new Event('input',{bubbles:true}));return true})()`);
    await sleep(400);
    const open = await ev(`document.getElementById('dialog-accept').disabled`);
    return [locked === true && open === false, `trước=${locked}, sau=${open}`];
  });

await test('U13-RUN-FAILBACK', 'Bấm nút chạy failback',
  'Job chạy, copy ngược + verify, kết thúc OK và VM nguồn ACTIVE lại', async () => {
    await ev(`document.getElementById('dialog-accept').click()`);
    await wait(`!document.getElementById('screen-running').classList.contains('hidden')`, 60000);
    await shot('U13-running');
    await wait(`/(OK|FAIL|CANCELLED)/.test(document.getElementById('st-res').textContent)`, 1800000);
    const state = await ev(`document.getElementById('st-res').textContent`);
    const log = await ev(`document.getElementById('run-log').textContent`);
    return [state.trim() === 'OK' && /restored and ACTIVE/.test(log), 'state=' + state.trim()];
  });

await closeDialogIfOpen();

// --- report --------------------------------------------------------------------------------------------------------
const md = ['# Click matrix: restore-source / failback trên UI thật', '',
  `Chạy ${new Date().toISOString()} · ${arg.url} · ident ${arg.ident}`, '',
  '| # | Case | Mong đợi | Kết quả | Ghi nhận | Ảnh |', '|---|---|---|---|---|---|',
  ...rows.map((r) => `| ${r.id} | ${r.what} | ${r.expected} | ${r.ok ? 'PASS' : 'FAIL'} | ${String(r.detail).replace(/\|/g, '/').replace(/\n/g, ' ')} | ${r.png} |`),
  '', `**TOTAL pass=${pass} fail=${fail}**`, ''].join('\n');
await fs.writeFile(`${arg.out}/REPORT.md`, md);
console.log(`\nTOTAL pass=${pass} fail=${fail}  (report: ${arg.out}/REPORT.md)`);
process.exit(fail ? 1 : 0);
