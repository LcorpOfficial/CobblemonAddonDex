(() => {
  const config = document.querySelector('#addon-config');
  if (!config) return;
  const boxes = [...config.querySelectorAll('input[name="enabled_addon"]')];
  const actions = [...config.querySelectorAll('[data-addon-select]')];
  const status = config.querySelector('#addon-status');
  const list = config.querySelector('.addon-list');
  const storageKey = 'cobblemon-addon-dex-panel';
  const rememberPanel = () => {
    try {
      if (!config.open) {
        sessionStorage.removeItem(storageKey);
        return;
      }
      const focused = document.activeElement;
      sessionStorage.setItem(storageKey, JSON.stringify({
        scrollTop: list?.scrollTop || 0,
        addon: boxes.includes(focused) ? focused.value : null,
        action: actions.includes(focused) ? focused.dataset.addonSelect : null,
      }));
    } catch { /* Selection changes still work if browser storage is blocked. */ }
  };
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (saved) {
      config.open = true;
      if (list) list.scrollTop = saved.scrollTop || 0;
      const focused = boxes.find(box => box.value === saved.addon) ||
        actions.find(button => button.dataset.addonSelect === saved.action);
      focused?.focus({ preventScroll: true });
    }
  } catch { /* Keep the native details control usable without storage. */ }
  config.addEventListener('toggle', rememberPanel);
  let saving = false;
  async function save() {
    if (saving) return;
    saving = true;
    const enabled = boxes.filter(box => box.checked).map(box => box.value);
    rememberPanel();
    [...boxes, ...actions].forEach(control => { control.disabled = true; });
    status.textContent = 'Updating your dex…';
    try {
      const response = await fetch('/api/addons', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) throw new Error('Your selection could not be saved. Please try again.');
      const location = new URL(window.location.href);
      location.searchParams.delete('addon');
      if (['/browse', '/dictionary'].includes(location.pathname)) location.searchParams.delete('page');
      window.location.replace(location.toString());
    } catch (error) {
      // Restore the server-rendered selection so the UI matches saved state.
      boxes.forEach(box => { box.checked = box.defaultChecked; });
      status.textContent = error.message;
      [...boxes, ...actions].forEach(control => { control.disabled = false; });
      saving = false;
    }
  }
  boxes.forEach(box => box.addEventListener('change', save));
  actions.forEach(button => button.addEventListener('click', () => {
    boxes.forEach(box => { box.checked = button.dataset.addonSelect === 'all'; });
    save();
  }));
  document.addEventListener('click', event => {
    if (!config.contains(event.target)) config.open = false;
  });
  config.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      config.open = false;
      config.querySelector('summary').focus();
    }
  });
})();
