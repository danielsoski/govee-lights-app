// Exercise the page's capability checks and settings switch using lightweight DOM stubs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const slice = (a, b) => html.slice(html.indexOf(a), html.indexOf(b, html.indexOf(a)));
const unsupported = 'This functionality is not supported by the currently selected backend.';
const elements = new Map(), posts = [], toasts = [];
const node = () => ({
  disabled: false, hidden: false, inert: false, textContent: '',
  classList: {toggle() {}},
});
const tile = settings => ({...node(), dataset: {look: JSON.stringify(settings)}, closest: () => null});
const staticLook = tile({effect: 'pattern', animation: {frames: []}}), animation = tile({effect: 'custom', animation: {}});
const dynamicEffect = {...node(), dataset: {e: 'wave'}}, solidEffect = {...node(), dataset: {e: 'solid'}};
const ui = {
  state: {
    backend: {streaming: true, explicit_apply: false, assistant: true, scenes: true},
    unsupported,
    lights: {a: {effect: 'pattern', capabilities: {per_bulb: true, lighting: true, effects: ['solid', 'pattern', 'paint']}}},
  },
  light: 'a', lead: () => 'a', ids: () => Object.keys(ui.state.lights), cur: () => ui.state.lights.a,
  $: id => { if (!elements.has(id)) elements.set(id, node()); return elements.get(id); },
  document: {querySelectorAll: selector => selector.startsWith('#groups') ? [staticLook, animation] : [dynamicEffect, solidEffect]},
  where: () => 'String lights',
  post: async (path, body) => {
    posts.push({path, body});
    if (path === '/api/backend') {
      const enabled = body.enabled;
      ui.state.backend = {streaming: !enabled, explicit_apply: enabled, assistant: !enabled, scenes: !enabled};
    }
    return {ok: true};
  },
  toast: text => toasts.push(text),
};
vm.createContext(ui);
for (const [a, b] of [['const selectedLights =', 'const nameOf ='], ['const set =', 'const undo ='],
                      ['function syncLookTiles()', 'function syncControls()']]) vm.runInContext(slice(a, b), ui);
const run = code => vm.runInContext(code, ui);
const $ = ui.$;

(async () => {
  assert.match(html, /for="extraDim"[^\n]+<\/label>\s*<label class="setrow" for="nativeStatic"/);
  assert.match(html, /Native Static LAN Control \(Experimental\)<small>Set persistent static lighting patterns without continuous streaming. Real-time features are unavailable.<\/small>/);
  assert.match(html, /id="tryUntested" onchange="post\('\/api\/untested',/);
  assert.doesNotMatch(html, /id="nativeUntested"/);
  assert.match(html, /\.tile:disabled[^{}]*\{ opacity:\.4/);
  assert.match(html, /id="nativeApply" onclick="applyPattern\(\)">Apply/);
  run('syncBackend(); syncLookTiles()');
  assert.equal($('tryUntested').disabled, false);
  assert.equal(animation.disabled, false);
  const input = $('nativeStatic');
  input.checked = true;
  const switching = ui.changeBackend(input);
  assert.equal(input.disabled, true);
  await switching;
  assert.equal(input.disabled, false);
  run('syncBackend(); syncLookTiles()');
  assert.equal($('tryUntested').disabled, false);
  assert.equal($('wUntested').disabled, false);
  for (const id of ['askText', 'reloadScenes']) assert.equal($(id).disabled, true);
  for (const id of ['effectsBackendNote', 'themesBackendNote', 'scenesBackendNote']) {
    assert.equal($(id).hidden, false);
    assert.equal($(id).textContent, unsupported);
  }
  assert.equal($('chips').inert, true);
  assert.equal(animation.hidden, false);
  assert.equal(animation.disabled, true);
  assert.equal(dynamicEffect.disabled, true);
  assert.equal(staticLook.disabled, false);
  assert.equal(solidEffect.disabled, false);
  const status = () => run(`{ const here = selectedLights(), lighting = canLight();
    ${slice('  const transmission =', "  $('chips').hidden")}
  }`);
  ui.state.lights.a.transmission = 'sent';
  status();
  assert.equal($('nativeStatus').textContent, 'Command Sent.');
  ui.state.lights.b = {...ui.state.lights.a, on: true, transmission: 'off_error'};
  ui.state.lights.a.on = false;
  ui.light = 'all';
  status();
  assert.equal($('nativeStatus').textContent, 'Power off failed. Use the power toggle to retry.');
  assert.equal(run('powerOn()'), true);
  ui.light = 'a';
  assert.equal(run('powerOn()'), false);
  delete ui.state.lights.b;
  run("set({effect:'wave'}, 'Animated')");
  assert.deepEqual(toasts, [unsupported]);
  assert.equal(posts.length, 1);
  await run("set({effect:'pattern'}, 'Alternate', true)");
  assert.equal(posts.at(-1).body.complete, true);
  await ui.applyPattern();
  assert.equal(posts.at(-1).path, '/api/apply');
  input.checked = false;
  await ui.changeBackend(input);
  run('syncBackend(); syncLookTiles()');
  assert.equal(animation.disabled, false);
  assert.equal(dynamicEffect.disabled, false);
  assert.equal($('tryUntested').disabled, false);
  assert.equal($('effectsBackendNote').hidden, true);
  await run("set({effect:'wave'}, 'Animated')");
  assert.equal(posts.at(-1).path, '/api/set');
  console.log('Native static LAN: settings switch, capability-gated controls, full Apply, recall and streaming restoration passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
