const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync('static/js/app.js', 'utf8');
const toggleSource = source.slice(source.indexOf('function setupShinyToggles'),
  source.indexOf('function setupModelViewers'));

function page(disabled = false) {
  const buttonEvents = {};
  const viewerEvents = {};
  const attributes = new Map([['aria-pressed', 'false']]);
  const button = {
    disabled, title: 'Show shiny appearance',
    addEventListener(name, listener) { buttonEvents[name] = listener; },
    setAttribute(name, value) { attributes.set(name, value); },
    closest() { return panel; },
  };
  const viewer = {
    dataset: { regularModelUrl: '/regular.gltf', shinyModelUrl: '/shiny.gltf' },
    addEventListener(name, listener) { viewerEvents[name] = listener; },
    setAttribute(name, value) { this[name] = value; },
    removeAttribute(name) { delete this[name]; },
  };
  const status = { textContent: '' };
  const panel = { querySelector(selector) { return selector === 'model-viewer' ? viewer : status; } };
  const context = {
    document: { querySelectorAll() { return [button]; } },
    primeViewerIdleControls() {}, hideViewerIdleControls() {},
  };
  vm.runInNewContext(toggleSource, context);
  context.setupShinyToggles();
  return { button, viewer, status, attributes, buttonEvents, viewerEvents };
}

const normal = page();
normal.buttonEvents.click();
assert.equal(normal.viewer.src, '/shiny.gltf');
assert.equal(normal.button.disabled, true);
normal.buttonEvents.click(); // An in-flight request cannot be toggled again.
assert.equal(normal.viewer.src, '/shiny.gltf');
normal.viewerEvents.load();
assert.equal(normal.attributes.get('aria-pressed'), 'true');
assert.equal(normal.button.disabled, false);
assert.equal(normal.button.title, 'Show regular appearance');
normal.buttonEvents.click();
assert.equal(normal.viewer.src, '/regular.gltf');
normal.viewerEvents.load();
assert.equal(normal.attributes.get('aria-pressed'), 'false');

const failure = page();
failure.buttonEvents.click();
failure.viewerEvents.error();
assert.equal(failure.viewer.src, '/regular.gltf');
failure.viewerEvents.load();
assert.equal(failure.attributes.get('aria-pressed'), 'false');
assert.equal(failure.button.disabled, false);
assert.match(failure.status.textContent, /restored/);
failure.buttonEvents.click();
failure.viewerEvents.load();
failure.buttonEvents.click();
failure.viewerEvents.error();
assert.equal(failure.viewer.src, '/shiny.gltf');
failure.viewerEvents.load();
assert.equal(failure.attributes.get('aria-pressed'), 'true');

const unavailable = page(true);
assert.equal(unavailable.buttonEvents.click, undefined);
console.log('Shiny toggle switching, loading, fallback, and unavailable-state checks passed.');

(async () => {
  const listeners = new Map();
  let playbackCount = 0;
  const viewer = {
    loaded: true,
    dataset: { modelAim: 'idle', modelPlay: 'play' },
    availableAnimations: ['regular_idle'],
    addEventListener(name, callback, options) { listeners.set(name, { callback, options }); },
  };
  const customElements = { whenDefined: () => Promise.resolve(), get: () => ({}) };
  const context = {
    document: { querySelectorAll: () => [viewer] }, customElements,
    window: { customElements, setTimeout: () => 1, clearTimeout() {} },
    primeViewerIdleControls() {}, configureModelMaterials() {}, setupViewerIdleControls() {},
    getEligibleIdleAnimations: (names) => names,
    pickPreferredAnimation: (names) => names[0],
    applyModelPlayback() { playbackCount++; },
  };
  vm.runInNewContext(source.slice(source.indexOf('function setupModelViewers'),
    source.indexOf('function renderSuggestions')), context);
  context.setupModelViewers();
  await Promise.resolve();
  assert.equal(playbackCount, 1);
  for (const animation of ['shiny_idle', 'regular_idle']) {
    viewer.availableAnimations = [animation];
    const listener = listeners.get('load');
    assert.ok(listener, 'Animation setup must remain attached after every model load');
    if (listener.options?.once) listeners.delete('load');
    listener.callback();
    assert.equal(viewer.animationName, animation);
  }
  assert.equal(playbackCount, 3);
  console.log('Animation controls reinitialize after each regular/shiny model load.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
