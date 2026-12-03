const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync('static/js/addons.js', 'utf8');

function page(saved = new Map(), checked = [true, true], succeeds = true, blockStorage = false, href = 'http://localhost:5001/browse?page=4&q=test') {
  const events = {};
  const documentEvents = {};
  const document = { activeElement: null, addEventListener: (name, fn) => { documentEvents[name] = fn; } };
  const control = (value, index, action) => ({
    value, checked: checked[index], defaultChecked: checked[index], disabled: false,
    dataset: action ? { addonSelect: action } : {}, listeners: {},
    addEventListener(name, fn) { this.listeners[name] = fn; },
    focus() { document.activeElement = this; },
  });
  const boxes = [control('first', 0), control('second', 1)];
  const actions = [control('', 0, 'all'), control('', 1, 'none')];
  const summary = control('summary', 0);
  const list = { scrollTop: 0 };
  const status = { textContent: '' };
  let open = false;
  const config = {
    get open() { return open; },
    set open(value) { open = value; if (events.toggle) events.toggle(); },
    querySelectorAll(selector) { return selector.includes('enabled_addon') ? boxes : actions; },
    querySelector(selector) { return selector === '#addon-status' ? status : selector === '.addon-list' ? list : summary; },
    contains(target) { return [this, summary, ...boxes, ...actions].includes(target); },
    addEventListener(name, fn) { events[name] = fn; },
  };
  document.querySelector = () => config;
  let destination;
  let enabled;
  const storage = {
    getItem(key) { if (blockStorage) throw new Error('blocked'); return saved.get(key) || null; },
    setItem(key, value) { if (blockStorage) throw new Error('blocked'); saved.set(key, value); },
    removeItem(key) { saved.delete(key); },
  };
  const context = {
    document, sessionStorage: storage, URL,
    window: { location: { href, replace(url) { destination = url; } } },
    fetch: async (_url, options) => { enabled = JSON.parse(options.body).enabled; return { ok: succeeds }; },
  };
  vm.runInNewContext(source, context);
  return { config, boxes, actions, summary, list, status, document, documentEvents, events, saved,
    get destination() { return destination; }, get enabled() { return enabled; } };
}

(async () => {
  const first = page();
  first.config.open = true;
  first.list.scrollTop = 220;
  first.boxes[0].focus();
  first.boxes[0].checked = false;
  await first.boxes[0].listeners.change();
  assert.equal(first.config.open, true);
  assert.deepEqual(first.enabled, ['second']);
  assert.equal(new URL(first.destination).searchParams.has('page'), false);
  assert.equal(new URL(first.destination).searchParams.get('q'), 'test');

  const refreshed = page(first.saved, [false, true]);
  assert.equal(refreshed.config.open, true);
  assert.equal(refreshed.list.scrollTop, 220);
  assert.equal(refreshed.document.activeElement, refreshed.boxes[0]);
  assert.equal(refreshed.boxes[0].checked, false);
  refreshed.documentEvents.click({ target: {} });
  assert.equal(page(refreshed.saved).config.open, false);

  refreshed.config.open = true;
  refreshed.events.keydown({ key: 'Escape' });
  assert.equal(refreshed.config.open, false);
  assert.equal(refreshed.document.activeElement, refreshed.summary);

  const failed = page(new Map(), [true, false], false);
  failed.config.open = true;
  failed.boxes[0].checked = false;
  await failed.boxes[0].listeners.change();
  assert.equal(failed.config.open, true);
  assert.equal(failed.boxes[0].checked, true);
  assert.equal(failed.boxes[0].disabled, false);
  assert.equal(failed.destination, undefined);

  const restricted = page(new Map(), [true, true], true, true);
  restricted.config.open = true;
  await restricted.boxes[0].listeners.change();
  assert.ok(restricted.destination);
  const dictionary = page(new Map(), [true, true], true, false,
    'http://localhost:5001/dictionary?tab=moves&scope=all&q=burn&page=5');
  dictionary.config.open = true;
  await dictionary.boxes[0].listeners.change();
  const dictionaryURL = new URL(dictionary.destination);
  assert.equal(dictionaryURL.searchParams.has('page'), false);
  assert.equal(dictionaryURL.searchParams.get('tab'), 'moves');
  assert.equal(dictionaryURL.searchParams.get('scope'), 'all');
  assert.equal(dictionaryURL.searchParams.get('q'), 'burn');
  assert.equal(dictionary.config.open, true);
  console.log('Addon panel stays open, restores scroll/focus, and handles closing and save failures.');
})().catch(error => { console.error(error); process.exitCode = 1; });
