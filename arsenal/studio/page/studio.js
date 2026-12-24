// SPDX-License-Identifier: GPL-3.0-or-later
// The Studio page: a node editor that sends every edit to Blender and draws only what Blender says is there.
const $ = (id) => document.getElementById(id);
const make = (tag, props = {}, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };
const fmt = (v) => typeof v === 'number' ? (Math.abs(v) >= 1000 ? Math.round(v).toLocaleString('en') : +v.toFixed(3)).toString() : Array.isArray(v) ? v.map(fmt).join(', ') : String(v);
const HUE = { GEOMETRY: '--geometry', VALUE: '--number', INT: '--integer', VECTOR: '--vector', ROTATION: '--vector', RGBA: '--color', BOOLEAN: '--boolean', MATERIAL: '--material' };
const hue = (type) => `var(${HUE[type] || '--other'})`;
const S = { graph: { nodes: [], links: [], params: [] }, moved: {}, view: { x: 40, y: 60, k: 0.7 }, picked: null, busy: null, author: 'builder', fitted: false, known: new Set(), probes: [], hit: {} };
let owner = sessionStorage.getItem('studio-owner') || '';

function toast(text) { const t = $('toast'); t.textContent = text; t.classList.add('up'); clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove('up'), 5200); }
async function post(path, body = {}) {
  const r = await fetch(path, { method: 'POST', headers: { 'content-type': 'application/json', 'x-owner': owner }, body: JSON.stringify(body) }).catch(() => null);
  if (!r) return toast('The Studio is not answering. Is it still running?'), null;
  const v = await r.json();
  if (r.status === 403 && !post.asked) { post.asked = true; signIn(() => post(path, body)); return null; }
  if (!r.ok) { toast(v.error); return null; }
  return v;
}
function signIn(then) {                                       // the owner's token, kept for this tab only
  const f = make('form', { id: 'finder' }), i = make('input', { type: 'password', placeholder: 'Owner token', autocomplete: 'off' });
  f.append(i); $('bench').append(f); i.focus();
  f.onsubmit = (e) => { e.preventDefault(); owner = i.value; sessionStorage.setItem('studio-owner', owner); f.remove(); then(); };
  i.onblur = () => f.remove();
}
const edit = (ops, say) => { S.author = 'person'; return post('/api/ops', { ops, say }); };

// ---- the graph ----------------------------------------------------------------------------------------------------------
const place = (n) => S.moved[n.id] || layout(n);
const W = 190, ROW = 20, HEAD = 28;
let slots = {};
function layout(n) { return slots[n.id] || [n.at[0], n.at[1]]; }
function arrange() {                                          // columns come from Blender; rows stack by real node height
  slots = {}; const cols = {};
  for (const n of S.graph.nodes) (cols[n.at[0]] ||= []).push(n);
  Object.keys(cols).map(Number).sort((a, b) => a - b).forEach((c, i) => {
    cols[c].sort((a, b) => a.at[1] - b.at[1]);
    const tall = (n) => HEAD + ROW * (n.in.length + n.out.length) + 26;
    let y = -cols[c].reduce((s, n) => s + tall(n), 0) / 2;
    for (const n of cols[c]) { slots[n.id] = [i * 250, y]; y += tall(n); }
  });
}
function pin(n, side, id) {
  const [x, y] = place(n), at = n[side].findIndex((s) => s.id === id);
  return [x + (side === 'out' ? W : 0), y + HEAD + ROW * ((side === 'out' ? 0 : n.out.length) + at) + ROW / 2];
}
const curve = ([ax, ay], [bx, by]) => { const d = Math.max(40, Math.abs(bx - ax) * 0.45); return `M${ax},${ay}C${ax + d},${ay} ${bx - d},${by} ${bx},${by}`; };
function wires(extra = '') {
  const by = Object.fromEntries(S.graph.nodes.map((n) => [n.id, n]));
  $('wires').innerHTML = S.graph.links.map(([a, o, b, i]) => {
    const s = by[a]?.out.find((x) => x.id === o); if (!s || !by[b]?.in.some((x) => x.id === i)) return '';
    return `<path d="${curve(pin(by[a], 'out', o), pin(by[b], 'in', i))}" stroke="${hue(s.type)}" opacity="${S.picked && a !== S.picked && b !== S.picked ? 0.25 : 0.85}"/>`;
  }).join('') + extra;
}
function moveView() { const { x, y, k } = S.view; $('paper').style.transform = `translate(${x}px,${y}px) scale(${k})`; $('bench').style.backgroundPosition = `${x}px ${y}px`; }
function fit(only, least = 0) {                               // the whole graph, or just some nodes at a readable size
  const all = S.graph.nodes.filter((n) => !only || only.has(n.id)).map((n) => [...place(n), n]); if (!all.length) return;
  const x0 = Math.min(...all.map((a) => a[0])), y0 = Math.min(...all.map((a) => a[1])), x1 = Math.max(...all.map((a) => a[0] + W)), y1 = Math.max(...all.map((a) => a[1] + HEAD + ROW * (a[2].in.length + a[2].out.length)));
  const r = $('bench').getBoundingClientRect(), k = Math.max(least, Math.min(1, (r.width - 50) / (x1 - x0), (r.height - 90) / (y1 - y0)));
  S.view = { k, x: (r.width - (x1 - x0) * k) / 2 - x0 * k, y: (r.height - 40 - (y1 - y0) * k) / 2 - y0 * k }; moveView();
}
function row(n, s, side) {
  const e = make('div', { className: `row ${side}` }), d = make('i', { className: 'dot', title: `${s.name} (${s.type.toLowerCase()})` });
  d.style.background = hue(s.type); Object.assign(d.dataset, { node: n.id, socket: s.id, side, type: s.type });
  e.append(d, make('span', { textContent: s.name }));
  if (side === 'in' && !s.linked && s.value !== null && n.id !== 'out') {
    const b = make('button', { type: 'button', textContent: fmt(s.value), title: 'Change this value' });
    b.onclick = () => change(b, n, s); e.append(b);
  }
  return e;
}
function change(b, n, s) {
  const i = make('input', { value: Array.isArray(s.value) ? s.value.join(', ') : s.value }); i.style.cssText = 'width:90px;height:16px;font-size:11.5px;padding:0 4px';
  b.replaceWith(i); i.focus(); i.select();
  let done = false;
  const send = async (keep) => {
    if (done) return; done = true;
    if (!keep) return draw();
    const t = i.value.trim(), v = typeof s.value === 'boolean' ? /^(1|true|yes|on)$/i.test(t) : typeof s.value === 'string' ? t : Array.isArray(s.value) ? t.split(/[\s,]+/).map(Number) : Number(t);
    if (!await edit([{ op: 'set', id: n.id, in: { [index(n, s)]: v } }], `Set ${s.name} on ${n.id}`)) draw();
  };
  i.onkeydown = (e) => { e.stopPropagation(); if (e.key === 'Enter') send(true); if (e.key === 'Escape') send(false); }; i.onblur = () => send(false);
}
const index = (n, s, side = 'in') => n[side].filter((x) => x.name === s.name).length > 1 ? String(n[side].indexOf(s)) : s.name;
function draw() {
  const g = S.graph, box = $('nodes'); box.textContent = '';
  for (const n of g.nodes) {
    const e = make('div', { className: 'node' + (n.id === S.picked ? ' picked' : '') }), [x, y] = place(n);
    if (S.fitted && !S.known.has(n.id)) e.classList.add(`new-${S.author}`);
    e.style.transform = `translate(${x}px,${y}px)`; e.dataset.id = n.id;
    const kind = n.props.operation ? n.props.operation.toLowerCase().replaceAll('_', ' ') : n.label;
    e.append(make('header', {}, n.id === 'in' ? 'Parameters' : n.id === 'out' ? 'Result' : n.id, make('small', { textContent: ['in', 'out', kind.toLowerCase()].includes(n.id) ? '' : kind })));
    for (const s of n.out) e.append(row(n, s, 'out')); for (const s of n.in) e.append(row(n, s, 'in'));
    box.append(e);
  }
  S.known = new Set(g.nodes.map((n) => n.id)); S.fitted = true; wires();
}
const paperPoint = (e) => { const r = $('bench').getBoundingClientRect(); return [(e.clientX - r.left - S.view.x) / S.view.k, (e.clientY - r.top - S.view.y) / S.view.k]; };
$('bench').addEventListener('pointerdown', (e) => {
  if (e.target.closest('button, input, form')) return;
  const dot = e.target.closest('.dot'), node = e.target.closest('.node'), start = [e.clientX, e.clientY];
  $('bench').setPointerCapture(e.pointerId);
  let move, up = () => {};
  if (dot) {
    const n = S.graph.nodes.find((x) => x.id === dot.dataset.node), side = dot.dataset.side, s = n[side].find((x) => x.id === dot.dataset.socket), a = pin(n, side, s.id);
    move = (ev) => { const p = paperPoint(ev); wires(`<path class="live" d="${side === 'out' ? curve(a, p) : curve(p, a)}" stroke="${hue(s.type)}"/>`); };
    up = (ev) => {
      wires(); const t = document.elementFromPoint(ev.clientX, ev.clientY)?.closest?.('.dot');
      if (t && t.dataset.side !== side) {
        const m = S.graph.nodes.find((x) => x.id === t.dataset.node), q = m[t.dataset.side].find((x) => x.id === t.dataset.socket);
        const [from, to] = side === 'out' ? [[n, s], [m, q]] : [[m, q], [n, s]];
        edit([{ op: 'link', from: `${from[0].id}.${index(...from, 'out')}`, to: `${to[0].id}.${index(...to)}` }], `Wired ${from[0].id} to ${to[0].id}`);
      } else if (!t && side === 'in' && s.linked) edit([{ op: 'unlink', to: `${n.id}.${index(n, s)}` }], `Unwired ${s.name} on ${n.id}`);
    };
  } else if (node) {
    const n = S.graph.nodes.find((x) => x.id === node.dataset.id), [x, y] = place(n);
    S.picked = n.id; document.querySelectorAll('.node').forEach((d) => d.classList.toggle('picked', d === node)); wires();
    move = (ev) => { S.moved[n.id] = [x + (ev.clientX - start[0]) / S.view.k, y + (ev.clientY - start[1]) / S.view.k]; node.style.transform = `translate(${S.moved[n.id].map((v) => v + 'px')})`; wires(); };
  } else {
    const { x, y } = S.view; $('bench').classList.add('pan');
    if (S.picked) { S.picked = null; document.querySelector('.picked')?.classList.remove('picked'); wires(); }
    move = (ev) => { S.view.x = x + ev.clientX - start[0]; S.view.y = y + ev.clientY - start[1]; moveView(); };
  }
  const end = (ev) => { $('bench').removeEventListener('pointermove', move); $('bench').removeEventListener('pointerup', end); $('bench').removeEventListener('pointercancel', end); $('bench').classList.remove('pan'); up(ev); };
  $('bench').addEventListener('pointermove', move); $('bench').addEventListener('pointerup', end); $('bench').addEventListener('pointercancel', end);
});
$('bench').addEventListener('wheel', (e) => {
  if (e.target.closest('form')) return; e.preventDefault();
  const r = $('bench').getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top, k = Math.min(1.6, Math.max(0.08, S.view.k * Math.exp(-e.deltaY * 0.0014)));
  S.view.x = mx - (mx - S.view.x) * k / S.view.k; S.view.y = my - (my - S.view.y) * k / S.view.k; S.view.k = k; moveView();
}, { passive: false });
$('fit').onclick = () => { S.moved = {}; arrange(); draw(); fit(); };
function follow(ids) { $('paper').classList.add('glide'); fit(ids.size ? ids : null, 0.5); setTimeout(() => $('paper').classList.remove('glide'), 900); }
addEventListener('keydown', (e) => {
  if (e.target.closest('input')) return;
  if ((e.key === 'Delete' || e.key === 'x') && S.picked && !['in', 'out'].includes(S.picked)) { edit([{ op: 'remove', id: S.picked }], `Removed ${S.picked}`); S.picked = null; }
  if (e.shiftKey && e.key.toLowerCase() === 'a') { e.preventDefault(); finder(); }
  if (e.key === 'Home') $('fit').click();
});

// ---- adding nodes ---------------------------------------------------------------------------------------------------------
function finder() { $('finder').hidden = false; $('find').value = ''; $('found').textContent = ''; $('find').focus(); }
$('add').onclick = finder;
$('find').oninput = async () => {
  const q = $('find').value.trim(); if (q.length < 2) return;
  const r = await (await fetch('/api/catalogue?q=' + encodeURIComponent(q))).json(); if (q !== $('find').value.trim()) return;
  $('found').replaceChildren(...Object.entries(r).map(([type, c]) => {
    const b = make('button', { type: 'button', textContent: c.label }, ); b.append(make('small', { textContent: c.does }));
    b.onclick = () => {
      let id = c.label.toLowerCase().replaceAll('.', '').slice(0, 28), i = 2; const used = new Set(S.graph.nodes.map((n) => n.id)), base = id;
      while (used.has(id)) id = `${base} ${i++}`;
      const r = $('bench').getBoundingClientRect(); S.moved[id] = [(r.width / 2 - S.view.x) / S.view.k, (r.height / 2 - S.view.y) / S.view.k];
      $('finder').hidden = true; edit([{ op: 'add', id, type }], `Added ${c.label}`);
    };
    return make('li', {}, b);
  }));
};
$('finder').onsubmit = (e) => { e.preventDefault(); $('found').querySelector('button')?.click(); };
$('find').onkeydown = (e) => { if (e.key === 'Escape') $('finder').hidden = true; };

// ---- parameters -----------------------------------------------------------------------------------------------------------
let wanted = {}, sending = false;
async function sendValues() {                                 // one request in flight; the latest position of every slider wins
  if (sending) return; sending = true;
  while (Object.keys(wanted).length) { const v = wanted; wanted = {}; S.author = 'person'; await post('/api/values', { values: v }); }
  sending = false;
}
function params() {
  if (document.activeElement?.closest?.('#params') && sending) return;
  $('params').replaceChildren(...S.graph.params.filter((p) => p.min !== null).map((p) => {
    const i = make('input', { type: 'range', min: p.min, max: p.max, step: p.type === 'INT' ? 1 : (p.max - p.min) / 400, value: p.value, id: 'p-' + p.name }), o = make('output', { textContent: fmt(p.value) });
    i.oninput = () => { o.textContent = fmt(+i.value); }; i.onchange = () => { wanted[p.name] = +i.value; sendValues(); };
    return make('div', { className: 'param' + (S.hit[p.name] !== undefined ? ' hit' : '') }, make('label', { textContent: p.name, htmlFor: i.id }), i, o);
  }));
  if (!S.graph.params.length) $('params').append(make('p', { className: 'hint', textContent: 'Choose a mission above, or add nodes by hand. Controls appear here.' }));
}

// ---- the referee ------------------------------------------------------------------------------------------------------------
function contract(rows) {
  $('contract').tBodies[0].replaceChildren(...rows.map((r) => {
    const t = make('tr', { className: r.ok === undefined ? 'wait' : r.ok ? '' : 'bad' }), v = Array.isArray(r.value) ? (Array.isArray(r.value[0]) ? 'max ' + fmt(Math.max(...r.value.flat().map(Math.abs))) : r.value.map(fmt).join(' to ')) : r.value === true ? 'yes' : r.value === false ? 'no' : r.value == null ? 'not yet' : fmt(r.value);
    t.append(make('td', { textContent: r.says[0].toUpperCase() + r.says.slice(1) }), make('td', { textContent: v })); return t;
  }));
}
function hunt() {
  const c = $('hunt'), r = c.getBoundingClientRect(), k = devicePixelRatio || 1; c.width = r.width * k; c.height = 120 * k;
  const g = c.getContext('2d'); g.scale(k, k); const css = getComputedStyle(document.documentElement), zero = 62, n = Math.max(24, S.probes.length);
  g.strokeStyle = css.getPropertyValue('--soft'); g.setLineDash([3, 4]); g.beginPath(); g.moveTo(0, zero); g.lineTo(r.width, zero); g.stroke();
  S.probes.forEach((p, i) => {
    const y = zero - 52 * Math.tanh(p.margin * 4); g.fillStyle = css.getPropertyValue(p.margin < 0 ? '--saboteur' : '--ok'); g.beginPath(); g.arc(8 + i * (r.width - 16) / (n - 1), y, p.source === 'model' ? 5 : 3.2, 0, 7); g.fill();
  });
}

// ---- the log ----------------------------------------------------------------------------------------------------------------
const settle = (o) => Object.entries(o).map(([k, v]) => `${k} = ${fmt(v)}`).join(', ');
const by = (a) => a.startsWith('script') ? 'scripted' : a.startsWith('search') ? 'automatic search' : a === 'person' ? 'you' : a.split('/').pop();
const TELL = {
  mission: (d) => ['', d.goal, d.live ? 'Seats: Nemotron models' : 'Seats are scripted: no NVIDIA key is set'],
  stage: (d) => null,
  built: (d) => [d.author === 'person' ? 'person' : 'builder', d.say, `${d.ops.length} operation${d.ops.length > 1 ? 's' : ''}, ${by(d.author)}`],
  refused: (d) => ['', 'Blender refused an edit', d.why], rejected: (d) => ['', `The ${d.role} model's reply was sent back`, d.why.join('; ')],
  suspects: (d) => ['saboteur', d.say, by(d.author)],
  broken: (d) => ['saboteur', `Broke it with ${settle(d.changed)}`, `Rule: ${d.rule.says}. Measured ${fmt(Array.isArray(d.rule.value) ? d.rule.value.flat() : d.rule.value)}. ${Object.entries(d.edge).map(([k, e]) => `${k} was safe up to ${fmt(e.safe)}`).join(', ')}`],
  survived: (d) => ['good', `Survived ${d.probes} attacks`, `saboteur: ${by(d.author)}`],
  measured: (d) => { const bad = d.rows.filter((r) => !r.ok); return bad.length ? ['', 'The referee says the shipped settings fail', bad.map((r) => `${r.says}: ${fmt(r.value)}`).join('; ')] : null; },
  fallback: (d) => ['', `The ${d.seat} seat fell back to its script`, d.why], eye: (d) => ['', d.say, `Art director, ${d.score}/10`],
  delivered: (d) => ['good', `Exported ${d.receipt.instances.toLocaleString('en')} instances to X3D`, `${d.receipt.tiles} streamed tiles, ${(d.receipt.bytes / 1e6).toFixed(1)} MB, provenance ${d.provenance.status}`],
};
function tell(r, old) {
  const d = r.data;
  if (r.kind === 'mission') { $('feed').textContent = ''; S.probes = []; contract(d.contract); }
  if (r.kind === 'built') { S.author = d.author === 'person' ? 'person' : 'builder'; S.hit = {}; }
  if (r.kind === 'measured') { const now = Object.fromEntries(d.rows.map((x) => [x.says, x])); const cells = [...$('contract').rows].length; contract(cells && S.contract ? S.contract.map((c) => now[c.says.replace(' as shipped', '')] ? { ...now[c.says.replace(' as shipped', '')], says: c.says } : c) : d.rows); }
  if (r.kind === 'mission') S.contract = d.contract;
  if (r.kind === 'measured') { S.probes = []; if (!old) hunt(); }
  if (r.kind === 'probe') { S.probes.push(d); if (!old) hunt(); }
  if (r.kind === 'broken') { S.hit = d.changed; params(); }
  if (d.score && typeof d.score === 'object') { $('sBuilder').textContent = d.score.builder; $('sSaboteur').textContent = d.score.saboteur; }
  const t = TELL[r.kind]?.(d); if (!t) return;
  const li = make('li', { className: t[0], textContent: t[1] }); if (t[2]) li.append(make('small', { textContent: t[2] }));
  $('feed').append(li); $('feed').scrollTop = 1e9;
}

// ---- the world, in X_ITE ------------------------------------------------------------------------------------------------------
let browser, stage;
async function world(local) {
  const base = local ? '/x_ite/' : 'https://cdn.jsdelivr.net/npm/x_ite@16.9.3/dist/';
  document.head.append(make('link', { rel: 'stylesheet', href: base + 'x_ite.css' }));
  await new Promise((ok, no) => document.head.append(make('script', { src: base + 'x_ite.min.js', onload: ok, onerror: no })));
  const c = document.createElement('x3d-canvas'); for (const [k, v] of Object.entries({ splashScreen: 'false', notifications: 'false', contextMenu: 'false' })) c.setAttribute(k, v);
  $('view').append(c); browser = X3D.getBrowser(c);
  stage = await browser.createX3DFromString(`<X3D profile='Immersive' version='4.0'><Scene>
    <NavigationInfo DEF='Nav' type='"EXAMINE" "FLY" "ANY"' headlight='false'/><Background skyColor='0.012 0.018 0.04'/>
    <DirectionalLight direction='-0.45 -0.75 -0.5' color='1 0.95 0.88' intensity='1.1'/><DirectionalLight direction='0.6 -0.25 0.7' color='0.55 0.7 1' intensity='0.45'/>
    <Viewpoint DEF='Eye' position='0 8 20' farDistance='60000'/><Group DEF='World'/></Scene></X3D>`);
  await browser.replaceWorld(stage);
  if (S.preview) show(S.preview);
}
function show(p) {
  S.preview = p; $('shown').textContent = p.total ? (p.shown < p.total ? `Showing ${p.shown.toLocaleString('en')} of ${p.total.toLocaleString('en')} instances` : `${p.total.toLocaleString('en')} instances`) : p.files.length ? 'One mesh' : 'Nothing on the bench yet';
  if (!stage) return;
  const group = stage.getNamedNode('World'), before = [...group.children], fresh = p.files.map((f) => { const n = stage.createNode('Inline'); n.url = new X3D.MFString(new URL(f, location).href); return n; });
  group.children = new X3D.MFNode(...before, ...fresh);       // the old world stays up until the new one has had time to arrive
  clearTimeout(show.t); show.t = setTimeout(() => { group.children = new X3D.MFNode(...fresh); }, fresh.length ? 700 : 0);
  if (p.camera && show.at !== p.camera.eye.join()) {
    show.at = p.camera.eye.join(); const v = stage.getNamedNode('Eye'), eye = new X3D.SFVec3f(...p.camera.eye), look = new X3D.SFVec3f(...p.camera.look), z = eye.subtract(look).normalize(), x = new X3D.SFVec3f(0, 1, 0).cross(z).normalize(), y = z.cross(x);
    const m = new X3D.SFMatrix4f(x.x, x.y, x.z, 0, y.x, y.y, y.z, 0, z.x, z.y, z.z, 0, 0, 0, 0, 1), r = new X3D.SFRotation(), t = new X3D.SFVec3f(), s = new X3D.SFVec3f(); m.getTransform(t, r, s);
    v.position = eye; v.orientation = r; v.fieldOfView = p.camera.fov || 0.8; v.centerOfRotation = look; v.set_bind = true; stage.getNamedNode('Nav').speed = eye.subtract(look).length() / 6;
  }
}

// ---- the stream -----------------------------------------------------------------------------------------------------------------
function heard(m) {
  if (m.kind === 'run') { $('feed').textContent = ''; $('files').hidden = $('photo').hidden = true; S.moved = {}; S.fitted = false; S.known = new Set(); S.probes = []; S.hit = {}; $('sBuilder').textContent = $('sSaboteur').textContent = '0'; hunt();
    $('seats').textContent = m.live ? `Live: ${m.seats.builder.split('/').pop()} builds, ${m.seats.saboteur.split('/').pop()} attacks` : 'Scripted seats: set NVIDIA_API_KEY to bring in the Nemotrons. The saboteur\'s search is real either way.'; }
  if (m.kind === 'graph') { const old = new Set(S.graph.nodes.map((n) => n.id)), fresh = new Set(m.graph.nodes.map((n) => n.id).filter((id) => !old.has(id)));
    S.graph = m.graph; arrange(); draw(); params(); if (S.busy === 'play' && fresh.size) follow(fresh); else if (S.busy !== 'play' && (!old.size || fresh.size > 2)) fit(); const nodes = m.graph.nodes.length - 2; $('counts').textContent = `${nodes} node${nodes === 1 ? '' : 's'}, ${m.graph.links.length} wire${m.graph.links.length === 1 ? '' : 's'}, revision ${m.graph.revision}`; }
  if (m.kind === 'preview') show(m);
  if (m.kind === 'ledger') tell(m.row, m.old);
  if (m.kind === 'busy') { S.busy = m.job; for (const b of document.querySelectorAll('#missions button, #attack, #ask button')) b.disabled = !!m.job; $('stop').hidden = m.job !== 'play'; if (!m.job && S.was === 'play') { $('paper').classList.add('glide'); fit(); setTimeout(() => $('paper').classList.remove('glide'), 900); } S.was = m.job; }
  if (m.kind === 'trouble') toast(m.why);
  if (m.kind === 'photo') { $('photo').hidden = false; $('photo').href = m.url; $('photo').firstElementChild.src = m.url + '?' + Date.now(); }
  if (m.kind === 'receipt') { Object.assign($('files'), { hidden: false, href: m.run + 'receipt.json', target: '_blank', title: m.digest }); }
}
const state = await (await fetch('/api/state')).json();
$('missions').replaceChildren(...state.missions.map((m) => { const b = make('button', { textContent: m.title, title: m.goal }); b.onclick = () => { document.querySelectorAll('#missions button').forEach((x) => x.setAttribute('aria-pressed', x === b)); post('/api/play', { mission: m.id }); }; return b; }));
$('attack').onclick = () => post('/api/attack'); $('stop').onclick = () => post('/api/stop');
$('ask').hidden = !state.live; $('ask').onsubmit = (e) => { e.preventDefault(); if ($('words').value.trim()) post('/api/ask', { words: $('words').value }); $('words').value = ''; };
(function listen() { const s = new EventSource('/events'); s.onmessage = (e) => heard(JSON.parse(e.data)); s.onerror = () => { if (s.readyState === 2) setTimeout(listen, 2000); }; })();
addEventListener('resize', () => { hunt(); fit(); });
world(state.x_ite).catch(() => { $('shown').textContent = 'The X3D viewer could not be loaded'; });
