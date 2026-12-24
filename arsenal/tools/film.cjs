// SPDX-License-Identifier: GPL-3.0-or-later
// film.cjs <x_ite dist> <shot.json> <out.mp4>: film an X3D scene frame by frame, at any quality, on any machine.
//
// X_ITE is given a clock that only moves when a frame has been taken, so a slow renderer still yields smooth motion and
// every TimeSensor starts at the first frame. Frames go to ffmpeg through a pipe; nothing is written in between.
//
// shot.json: { scene, seconds, fps=30, width=1280, height=720, background=[r,g,b],
//   camera: [{ at: 0..1, eye: [x,y,z], look: [x,y,z], fov: 0.8 }, ...]   smooth through every key (Catmull-Rom)
//   dress: extra X3D for this shot only, such as lights, Fog or Background (it is bound before the scene's own)
//   title: { text, sub, from, to }, warmup: seconds of scene time before the first frame }
const { chromium } = require('playwright');
const { spawn } = require('child_process');
const http = require('http'), fs = require('fs'), path = require('path');

const [dist, shotFile, out] = process.argv.slice(2);
const shot = { fps: 30, width: 1280, height: 720, warmup: 0, ...JSON.parse(fs.readFileSync(shotFile, 'utf8')) };
// Every TimeSensor that names no start is given this one, far ahead of loading. The film leaps there for its first frame.
const EPOCH = 1.8e12, FIRST = 1e8;
const wound = (x3d) => x3d.replace(/<TimeSensor\b(?![^>]*\b(?:startTime|USE)=)/g, `$& startTime='${(EPOCH + FIRST) / 1000}'`);
const scene = path.resolve(path.dirname(shotFile), shot.scene), TYPES = {
  '.js': 'text/javascript', '.css': 'text/css', '.x3d': 'model/x3d+xml', '.glb': 'model/gltf-binary', '.png': 'image/png', '.jpg': 'image/jpeg', '.mp4': 'video/mp4' };
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
const page = `<!doctype html><meta charset=utf-8><link rel=stylesheet href=/x_ite/x_ite.css>
<style>html,body{margin:0;background:#000;overflow:hidden}x3d-canvas{width:${shot.width}px;height:${shot.height}px;display:block}
#t{position:absolute;left:5%;bottom:9%;color:#fff;font:700 ${shot.height * 0.062}px/1.1 Inter,system-ui,sans-serif;opacity:0;text-shadow:0 1px 14px #0009}
#t small{display:block;font-weight:400;font-size:.46em;margin-top:.45em;opacity:.85}</style>
<x3d-canvas id=c src="/scene/${esc(path.basename(scene))}" contextMenu=false notifications=false splashScreen=false timings=false></x3d-canvas>
<div id=t>${esc(shot.title?.text)}<small>${esc(shot.title?.sub)}</small></div><script src=/x_ite/x_ite.min.js></script>`;

const server = http.createServer((q, r) => {
  const u = decodeURIComponent(new URL(q.url, 'http://x').pathname);
  if (u === '/') { r.writeHead(200, { 'content-type': 'text/html' }); return r.end(page); }
  const [root, rest] = u.startsWith('/x_ite/') ? [path.resolve(dist), u.slice(7)] : [path.dirname(scene), u.replace(/^\/scene\//, '')];
  const file = path.resolve(root, rest);
  if (!file.startsWith(root + path.sep) || !fs.existsSync(file)) { r.writeHead(404); return r.end(); }
  if (file === scene) {
    const sky = shot.background ? `<Background skyColor='${shot.background.join(' ')}'/>` : '';
    const eye = shot.camera ? "<Viewpoint DEF='FilmCamera'/>" : '';
    r.writeHead(200, { 'content-type': TYPES['.x3d'] });
    return r.end(wound(fs.readFileSync(file, 'utf8')).replace(/<Scene\b[^>]*>/, (m) => m + eye + sky + (shot.dress ?? '')));
  }
  if (file.endsWith('.x3d')) { r.writeHead(200, { 'content-type': TYPES['.x3d'] }); return r.end(wound(fs.readFileSync(file, 'utf8'))); }
  r.writeHead(200, { 'content-type': TYPES[path.extname(file)] || 'application/octet-stream' });
  fs.createReadStream(file).pipe(r);
});

const catmull = (a, b, c, d, t) => 0.5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t * t + (3 * b - a - 3 * c + d) * t * t * t);
function camera(at) {
  const k = shot.camera, i = Math.max(0, k.findLastIndex((p) => p.at <= at)), j = Math.min(i + 1, k.length - 1);
  const t = j === i ? 0 : Math.min(1, (at - k[i].at) / (k[j].at - k[i].at));
  const mix = (f) => k[i][f].map((_, n) => catmull(k[Math.max(i - 1, 0)][f][n], k[i][f][n], k[j][f][n], k[Math.min(j + 1, k.length - 1)][f][n], t));
  const fov = (p) => p.fov ?? 0.8;
  return { eye: mix('eye'), look: mix('look'), fov: fov(k[i]) + (fov(k[j]) - fov(k[i])) * t };
}

(async () => {
  await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
  const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--hide-scrollbars'] });
  const p = await browser.newPage({ viewport: { width: shot.width, height: shot.height } });
  await p.addInitScript((epoch) => {
    const raf = window.requestAnimationFrame.bind(window);
    let now = 1000, queue = [], held = false;
    window.requestAnimationFrame = (f) => queue.push(f);
    window.cancelAnimationFrame = (id) => { queue[id - 1] = null; };
    performance.now = () => now;
    Date.now = () => epoch + now;
    const run = () => { const q = queue; queue = []; for (const f of q) if (f) f(now); };
    const pump = (t) => { if (!held) { now = Math.max(now, t); run(); raf(pump); } };      // real time until the scene is up
    raf(pump);
    window.film = { hold: () => { held = true; }, step: (ms) => { now += ms; run(); }, leap: (to) => { now = to; run(); now += 1; run(); } };
  }, EPOCH);
  p.on('pageerror', (e) => console.error('page:', String(e).slice(0, 300)));
  await p.goto(`http://127.0.0.1:${server.address().port}/`);
  await p.waitForFunction(() => { try { const b = X3D.getBrowser(document.getElementById('c')); return b.currentScene.rootNodes.length > 0; } catch { return false; } }, null, { timeout: 120000 });
  await p.waitForTimeout(shot.settle ?? 2500);                     // components and textures arrive over real time
  const title = { from: 0.08, to: 0.9, ...shot.title }, take = (at, ms) => p.evaluate(({ at, ms, cam, title }) => {
    if (cam) {
      const b = X3D.getBrowser(document.getElementById('c')), v = b.currentScene.getNamedNode('FilmCamera');
      const sub = (a, c) => a.map((x, n) => x - c[n]), unit = (a) => { const l = Math.hypot(...a) || 1; return a.map((x) => x / l); };
      const cross = (a, c) => [a[1] * c[2] - a[2] * c[1], a[2] * c[0] - a[0] * c[2], a[0] * c[1] - a[1] * c[0]];
      const z = unit(sub(cam.eye, cam.look)), x = unit(cross([0, 1, 0], z)), y = cross(z, x);
      const w = Math.acos(Math.max(-1, Math.min(1, (x[0] + y[1] + z[2] - 1) / 2)));
      const axis = unit([y[2] - z[1], z[0] - x[2], x[1] - y[0]]);
      v.position = new X3D.SFVec3f(...cam.eye);
      v.orientation = w < 1e-6 ? new X3D.SFRotation(0, 0, 1, 0) : new X3D.SFRotation(...axis, w);
      v.fieldOfView = cam.fov;
    }
    const fade = (e0, e1, x) => { const t = Math.max(0, Math.min(1, (x - e0) / (e1 - e0))); return t * t * (3 - 2 * t); };
    document.getElementById('t').style.opacity = document.getElementById('t').textContent ? fade(title.from, title.from + 0.08, at) * (1 - fade(title.to - 0.08, title.to, at)) : 0;
    film.step(ms);
  }, { at, ms, cam: shot.camera && camera(at), title });
  await p.evaluate(() => film.hold());
  for (let i = 0; i < 4; i++) { await take(0, 40); await p.screenshot({ type: 'jpeg', quality: 10 }); }     // unseen takes: camera and shaders settle
  const phase = await p.evaluate(({ warmup, first, epoch }) => {
    const seen = new Set(), clocks = [], visit = (n) => {
      if (!n || seen.has(n)) return;
      seen.add(n);
      if (n.getNodeTypeName() === 'TimeSensor') clocks.push(n);
      for (const d of n.getFieldDefinitions()) {
        if (d.accessType !== X3D.X3DConstants.initializeOnly && d.accessType !== X3D.X3DConstants.inputOutput) continue;
        if (d.dataType === X3D.X3DConstants.SFNode) visit(n[d.name]);
        else if (d.dataType === X3D.X3DConstants.MFNode) for (const c of n[d.name]) visit(c);
      }
    };
    for (const n of X3D.getBrowser(document.getElementById('c')).currentScene.rootNodes) visit(n);
    film.leap(first);
    for (const c of clocks) if (Math.abs(c.startTime - epoch / 1000 - first / 1000) < 1) c.startTime = Date.now() / 1000;      // X_ITE looks again only when it is told
    for (let i = 0; i < 3; i++) film.step(20);                     // a few pictures for the start to travel down the routes
    for (let t = 0; t < warmup * 1000; t += 40) film.step(40);
    return clocks.map((c) => [c.getNodeName(), c.isActive, +(c.fraction_changed * c.cycleInterval).toFixed(3)]);
  }, { warmup: shot.warmup, first: FIRST, epoch: EPOCH });
  const ffmpeg = spawn('ffmpeg', ['-y', '-loglevel', 'error', '-f', 'image2pipe', '-c:v', 'mjpeg', '-framerate', String(shot.fps), '-i', '-',
    '-c:v', 'libx264', '-preset', 'fast', '-crf', '16', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', out], { stdio: ['pipe', 'inherit', 'inherit'] });
  const began = process.hrtime.bigint();
  const frames = Math.round(shot.seconds * shot.fps);
  let slowest = 0, last = began;
  for (let i = 0; i < frames; i++) {
    await take(i / Math.max(frames - 1, 1), i ? 1000 / shot.fps : 0);
    const jpeg = await p.screenshot({ type: 'jpeg', quality: 95 });
    const t = process.hrtime.bigint();
    [slowest, last] = [Math.max(slowest, Number(t - last) / 1e6), t];
    if (!ffmpeg.stdin.write(jpeg)) await new Promise((ok) => ffmpeg.stdin.once('drain', ok));
  }
  ffmpeg.stdin.end();
  const code = await new Promise((ok) => ffmpeg.on('close', ok));
  await browser.close();
  server.close();
  console.log(JSON.stringify({ out, frames, clocks_at_first_frame: phase, ms_per_frame: Number(process.hrtime.bigint() - began) / 1e6 / frames | 0, slowest_ms: slowest | 0, seconds: frames / shot.fps, ok: code === 0 }));
  process.exit(code);
})();
