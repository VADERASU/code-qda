// The server supplies the cache version and the list of public page assets.
// A new version takes over as soon as its files are cached. Waiting for every
// tab to close would keep reloads on the previous version's cached files.
self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(ASSETS))
    .then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(Promise.all([
    self.clients.claim(),
    caches.keys().then(keys => Promise.all(keys
      .filter(key => key.startsWith('qda-shell-') && key !== CACHE)
      .map(key => caches.delete(key))))
  ]));
});

async function openPage(request) {
  try {
    const response = await fetch(request, {signal: AbortSignal.timeout(8000)});
    if (response.status < 500) return response;
  } catch {
    // A dropped connection can leave the browser reporting that it is online.
  }
  const cache = await caches.open(CACHE);
  return await cache.match('/offline-shell') || Response.error();
}

self.addEventListener('fetch', event => {
  const {request} = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (request.mode === 'navigate'
      && (url.pathname === '/' || /^\/p\/[a-z0-9-]+\/(?:index\.html)?$/.test(url.pathname))) {
    event.respondWith(openPage(request));
  } else if (ASSETS.includes(url.pathname) && url.pathname.startsWith('/static/')) {
    event.respondWith(caches.open(CACHE).then(async cache =>
      await cache.match(url.pathname) || fetch(request)));
  }
});
