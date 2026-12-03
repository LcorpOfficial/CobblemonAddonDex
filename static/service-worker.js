// Personalized HTML, search results and pack assets must always use the
// current selection cookie. Cache only versioned, selection-independent files.
const version = new URL(self.location.href).searchParams.get('v') || 'dev';
const cacheName = `addon-dex-static-${version}`;
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys
    .filter(key => key.startsWith('addon-dex-static-') && key !== cacheName)
    .map(key => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin ||
      !url.pathname.startsWith('/static/') || !url.searchParams.has('v')) return;
  event.respondWith(caches.open(cacheName).then(async cache => {
    const hit = await cache.match(event.request);
    if (hit) return hit;
    const response = await fetch(event.request);
    if (response.ok) await cache.put(event.request, response.clone());
    return response;
  }));
});
