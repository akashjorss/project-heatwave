// Render video/scenes/index.html frame by frame through headless Chrome (DevTools protocol, no npm deps).
// Usage: node video/render.mjs <page-url> <ffmpeg> <out.mp4> [--fps 30] [--voice out/voice.wav] [--stills 1.5,6,12 --stills-dir dir]
import { spawn } from 'node:child_process';
import { mkdirSync, writeFileSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const [url, ffmpegPath, out, ...rest] = process.argv.slice(2);
const opt = k => { const i = rest.indexOf('--' + k); return i >= 0 ? rest[i + 1] : undefined; };
const fps = Number(opt('fps') || 30), voice = opt('voice'), stills = opt('stills'), stillsDir = opt('stills-dir') || '.';
const port = 9300 + Math.floor(Math.random() * 400);

const chrome = spawn('google-chrome', ['--headless=new', '--disable-gpu', '--allow-file-access-from-files', '--hide-scrollbars', '--mute-audio',
  `--remote-debugging-port=${port}`, `--user-data-dir=${mkdtempSync(join(tmpdir(), 'hw-chrome-'))}`,
  '--window-size=1920,1080', '--force-device-scale-factor=1', 'about:blank'], { stdio: 'ignore' });
process.on('exit', () => chrome.kill()); // also on a failure, so no browser is left behind
const sleep = ms => new Promise(r => setTimeout(r, ms));
let target;
for (let i = 0; i < 100 && !target; i++) {
  try { target = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find(t => t.type === 'page'); } catch { await sleep(100); }
}
if (!target) throw new Error('Chrome did not start');
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener('open', r, { once: true }));
let id = 0; const pending = new Map(), events = [];
ws.addEventListener('message', e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(m.error.message)) : p.res(m.result); } else if (m.method) events.push(m.method); });
const send = (method, params = {}) => new Promise((res, rej) => { pending.set(++id, { res, rej }); ws.send(JSON.stringify({ id, method, params })); });
const evaluate = async expr => { const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }); if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + ' ' + (r.exceptionDetails.exception?.description || '')); return r.result.value; };

await send('Page.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false });
await send('Page.navigate', { url });
for (let i = 0; i < 300 && !events.includes('Page.loadEventFired'); i++) await sleep(100);
await evaluate("Promise.race([window.ready, new Promise((_, r) => setTimeout(() => r(new Error('page not ready after 60 s')), 60000))])");
const total = await evaluate('window.TOTAL');
const shot = async (t, format = 'jpeg') => { await evaluate(`seek(${t})`); return Buffer.from((await send('Page.captureScreenshot', { format, quality: 92 })).data, 'base64'); };

if (stills) {
  mkdirSync(stillsDir, { recursive: true });
  for (const t of stills.split(',').map(Number)) writeFileSync(join(stillsDir, `t${t.toFixed(1)}.png`), await shot(t, 'png'));
  console.log('stills written to', stillsDir);
} else {
  const args = ['-y', '-loglevel', 'error', '-f', 'image2pipe', '-framerate', String(fps), '-c:v', 'mjpeg', '-i', '-'];
  if (voice) args.push('-i', voice, '-c:a', 'aac', '-b:a', '160k', '-ar', '48000');
  args.push('-vf', 'scale=in_range=pc:out_range=tv,format=yuv420p', '-color_range', 'tv', '-c:v', 'libx264', '-crf', '20', '-preset', 'medium', '-movflags', '+faststart', '-shortest', out);
  const ff = spawn(ffmpegPath, args, { stdio: ['pipe', 'inherit', 'inherit'] });
  const n = Math.round(total * fps);
  for (let i = 0; i < n; i++) {
    const buf = await shot(i / fps);
    if (!ff.stdin.write(buf)) await new Promise(r => ff.stdin.once('drain', r));
    if (i % (fps * 10) === 0) console.log(`frame ${i}/${n}`);
  }
  ff.stdin.end();
  await new Promise(r => ff.on('close', r));
  console.log('wrote', out, `${n} frames, ${total.toFixed(1)} s`);
}
ws.close(); chrome.kill();
