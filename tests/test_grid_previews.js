const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync('static/js/app.js', 'utf8');
const helper = source.slice(source.indexOf('function setupGridModelPreviews'),
  source.indexOf('function setupModelViewers'));

function grid(count = 5, observerSupported = true) {
  let observer;
  let peak = 0;
  const loading = new Set();
  const windowEvents = {};
  const viewers = Array.from({ length: count }, (_, index) => ({
    dataset: { modelSrc: `/model-${index}.gltf` }, isConnected: true, listeners: {},
    clientWidth: 220, clientHeight: 128,
    bounds: { top: 10000, bottom: 10200 },
    addEventListener(name, callback) { this.listeners[name] = callback; },
    getAttribute(name) { return name === 'alt' ? `Pokemon ${index}` : undefined; },
    setAttribute(name, value) {
      if (name === 'src') {
        this.src = value;
        loading.add(this);
        peak = Math.max(peak, loading.size);
      }
    },
    getBoundingClientRect() { return this.bounds; },
    toDataURL() { return `data:image/png;base64,preview-${index}`; },
    replaceWith(image) { this.image = image; this.isConnected = false; loading.delete(this); },
  }));
  const context = {
    document: { createElement: () => ({ dataset: {} }) },
    window: {
      innerHeight: 800,
      requestAnimationFrame(callback) { callback(); return 1; },
      addEventListener(name, callback) { windowEvents[name] = callback; },
    },
    fallbackModelViewerToPoster(viewer) { viewer.replaceWith({ fallback: true }); },
  };
  if (observerSupported) {
    context.window.IntersectionObserver = class {
      constructor(callback) { this.callback = callback; this.observed = new Set(); observer = this; }
      observe(viewer) { this.observed.add(viewer); }
      unobserve(viewer) { this.observed.delete(viewer); }
    };
  }
  vm.runInNewContext(helper, context);
  context.setupGridModelPreviews(viewers);
  return {
    viewers, loading, windowEvents, get peak() { return peak; },
    get observed() { return observer.observed; },
    visible(entries) { observer.callback(entries.map(([target, isIntersecting]) => ({ target, isIntersecting }))); },
  };
}

(async () => {
  const first = grid();
  assert.equal(first.loading.size, 0, 'Models must not load before they reach the viewport');
  first.visible(first.viewers.map((viewer) => [viewer, true]));
  assert.equal(first.loading.size, 2);
  first.visible([[first.viewers[2], false]]); // Scroll past an item still in the queue.
  await first.viewers[0].listeners['model-preview-ready']();
  assert.equal(first.viewers[0].image.src, 'data:image/png;base64,preview-0');
  assert.equal(first.viewers[0].image.alt, 'Pokemon 0');
  assert.equal(first.viewers[0].image.width, 220);
  assert.equal(first.viewers[0].image.height, 128);
  assert.equal(first.viewers[0].image.dataset.modelPreview, '/model-0.gltf');
  assert.equal(first.viewers[2].src, undefined);
  assert.equal(first.viewers[3].src, '/model-3.gltf');
  await first.viewers[1].listeners['model-preview-ready']();
  assert.equal(first.viewers[4].src, '/model-4.gltf');
  await first.viewers[3].listeners['model-preview-ready']();
  await first.viewers[4].listeners['model-preview-ready']();
  first.visible([[first.viewers[2], true]]);
  first.viewers[2].listeners.error();
  assert.equal(first.viewers[2].image.fallback, true);
  assert.equal(first.loading.size, 0);
  assert.equal(first.observed.size, 0);
  assert.equal(first.peak, 2);

  const failedSnapshot = grid(3);
  failedSnapshot.visible(failedSnapshot.viewers.map((viewer) => [viewer, true]));
  failedSnapshot.viewers[0].toDataURL = () => { throw new Error('context lost'); };
  await failedSnapshot.viewers[0].listeners['model-preview-ready']();
  assert.equal(failedSnapshot.viewers[0].image.fallback, true);
  assert.equal(failedSnapshot.viewers[2].src, '/model-2.gltf');
  assert.equal(failedSnapshot.peak, 2);

  const legacy = grid(4, false);
  assert.equal(legacy.loading.size, 0);
  legacy.viewers.forEach((viewer) => { viewer.bounds = { top: 20, bottom: 200 }; });
  legacy.windowEvents.scroll();
  assert.equal(legacy.loading.size, 2);
  await legacy.viewers[0].listeners['model-preview-ready']();
  assert.equal(legacy.viewers[2].src, '/model-2.gltf');
  assert.equal(legacy.peak, 2);
  console.log('Grid previews load only near the viewport, cap concurrency at two, release viewers, and recover from errors.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
