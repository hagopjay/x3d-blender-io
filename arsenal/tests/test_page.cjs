// SPDX-License-Identifier: GPL-3.0-or-later
// test_page.cjs <studio url> <screenshot folder>: a person at the bench, in a real browser
const { chromium } = require('playwright'); const assert = require('assert');
const [url, out] = process.argv.slice(2);
(async () => {
  const b = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  const p = await b.newPage({ viewport: { width: 1400, height: 860 } }); const errors = []; p.on('pageerror', (e) => errors.push(e.message));
  await p.goto(url); await p.waitForSelector('.node');
  const revision = async () => +(await p.textContent('#counts')).match(/revision (\d+)/)[1];
  const after = async (n) => p.waitForFunction((n) => +document.getElementById('counts').textContent.match(/revision (\d+)/)[1] >= n, n, { timeout: 6000 });
  for (const [words, pick] of [['ico sphere', 'Ico Sphere'], ['grid mesh', 'Grid'], ['instance on points', 'Instance on Points']]) {
    const n = await revision(); await p.click('#add'); await p.fill('#find', words);
    await p.click(`#found button:text-matches("^${pick}")`); await after(n + 1);
  }
  await p.click('#fit');
  const dot = (node, side, name) => p.locator(`.node[data-id="${node}"] .row.${side}`, { has: p.locator('span', { hasText: new RegExp(`^${name}$`) }) }).locator('.dot').first();
  const drag = async (a, z) => { const n = await revision(), [u, v] = [await a.boundingBox(), await z.boundingBox()]; await p.mouse.move(u.x + u.width / 2, u.y + u.height / 2); await p.mouse.down(); await p.mouse.move(v.x, v.y, { steps: 6 }); await p.mouse.move(v.x + v.width / 2, v.y + v.height / 2); await p.mouse.up(); await after(n + 1).catch(async (e) => { await p.screenshot({ path: out + '/fail.png' }); console.error(await p.textContent('#toast')); throw e; }); };
  await drag(dot('grid', 'out', 'Mesh'), dot('instance on points', 'in', 'Points'));
  await drag(dot('instance on points', 'in', 'Instance'), dot('ico sphere', 'out', 'Mesh'));       // backwards works too
  await drag(dot('instance on points', 'out', 'Instances'), dot('out', 'in', 'Geometry'));
  await p.waitForFunction(() => /^9 instances/.test(document.getElementById('shown').textContent), null, { timeout: 6000 });
  const n = await revision(); await p.locator('.node[data-id="ico sphere"] .row.in button').first().click(); await p.keyboard.type('0.2'); await p.keyboard.press('Enter'); await after(n + 1);
  await p.locator('.node[data-id="grid"] header').click(); await p.keyboard.press('Delete'); await after(n + 2);
  await p.waitForFunction(() => document.getElementById('shown').textContent.startsWith('Nothing'), null, { timeout: 6000 });
  const bad = await revision(); await p.click('#attack'); await p.waitForFunction(() => /Broke|Survived|fail/.test(document.getElementById('feed').textContent), null, { timeout: 20000 });
  await p.screenshot({ path: out + '/bench.png' });
  assert.equal(await revision(), bad); assert.deepEqual(errors, []);
  await p.setViewportSize({ width: 390, height: 844 }); await p.waitForTimeout(400); await p.screenshot({ path: out + '/phone.png' });
  assert.ok(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no sideways scroll on a phone');
  console.log('page: added 3 nodes, wired 3, edited, removed, attacked; no errors'); await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
