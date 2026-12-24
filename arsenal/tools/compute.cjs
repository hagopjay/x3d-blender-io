// SPDX-License-Identifier: GPL-3.0-or-later
// compute.cjs <shader.wgsl> <points.f32> <seconds> <answers.f32>: run a shader from x3d_arsenal.gpu.wgsl over a file of points.
// It drives WebGPU in headless Chromium on a software adapter, so it runs on a machine with no graphics card.
const { chromium } = require('playwright');
const fs = require('fs'), http = require('http');
const [shader, points, seconds, out] = process.argv.slice(2);

const work = async ({ code, seconds }) => {
  const input = new Float32Array(await (await fetch('/points')).arrayBuffer()), count = input.length / 3;
  const adapter = await navigator.gpu?.requestAdapter();
  if (!adapter) return 'this browser has no WebGPU adapter';
  const device = await adapter.requestDevice(), use = GPUBufferUsage;
  const buffer = (size, usage, data) => { const b = device.createBuffer({ size, usage }); if (data) device.queue.writeBuffer(b, 0, data); return b; };
  const module = device.createShaderModule({ code });
  const errors = (await module.getCompilationInfo()).messages.filter((m) => m.type === 'error');
  if (errors.length) return errors.slice(0, 3).map((m) => `line ${m.lineNum}: ${m.message}`).join('\n');
  const pipeline = await device.createComputePipelineAsync({ layout: 'auto', compute: { module, entryPoint: 'main' } });
  const bytes = input.byteLength, answers = buffer(bytes, use.STORAGE | use.COPY_SRC), read = buffer(bytes, use.MAP_READ | use.COPY_DST);
  const bound = [buffer(bytes, use.STORAGE | use.COPY_DST, input), answers, buffer(16, use.UNIFORM | use.COPY_DST, new Float32Array([seconds, count, 0, 0]))];
  const layout = pipeline.getBindGroupLayout(0);
  const encoder = device.createCommandEncoder(), pass = encoder.beginComputePass();
  pass.setPipeline(pipeline);
  // an automatic layout leaves out a binding that the graph never reads, such as the points of a constant field
  const entries = bound.map((b, i) => ({ binding: i, resource: { buffer: b } })).filter((e) => e.binding || /\bP\[/.test(code));
  pass.setBindGroup(0, device.createBindGroup({ layout, entries }));
  pass.dispatchWorkgroups(Math.ceil(count / 256));
  pass.end();
  encoder.copyBufferToBuffer(answers, 0, read, 0, bytes);
  device.queue.submit([encoder.finish()]);
  await read.mapAsync(GPUMapMode.READ);
  await fetch('/answers', { method: 'POST', body: read.getMappedRange().slice(0) });
  return '';
};

(async () => {
  const server = http.createServer((q, r) => {
    if (q.url === '/answers') { const f = fs.createWriteStream(out); q.pipe(f); f.on('finish', () => r.end()); return; }
    r.writeHead(200, { 'content-type': q.url === '/points' ? 'application/octet-stream' : 'text/html' });
    r.end(q.url === '/points' ? fs.readFileSync(points) : '<title>compute</title>');
  });
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  const browser = await chromium.launch({ args: ['--enable-unsafe-webgpu', '--enable-features=Vulkan,WebGPU', '--use-angle=vulkan',
    '--use-vulkan=swiftshader', '--disable-vulkan-surface', '--ignore-gpu-blocklist'] });
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const trouble = await page.evaluate(work, { code: fs.readFileSync(shader, 'utf8'), seconds: +seconds });
  await browser.close(); server.close();
  if (trouble) { console.error(trouble); process.exit(1); }
})().catch((e) => { console.error(e.message); process.exit(1); });
