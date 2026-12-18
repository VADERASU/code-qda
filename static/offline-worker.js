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

// Figures a chapter saved for offline reading (offline-store.js names the
// caches). The network still answers first, so a recropped figure shows at
// once, and its answer keeps the saved copy current.
async function openFigure(event, cacheName) {
  const {request} = event;
  const saved = await caches.match(request, {cacheName});
  if (!saved) return fetch(request);
  // Wait 8 seconds for an answer, not for the whole image: aborting later
  // would cut off a large figure arriving over a slow connection.
  const answer = new AbortController();
  const timer = setTimeout(() => answer.abort(), 8000);
  try {
    const response = await fetch(request, {signal: answer.signal});
    clearTimeout(timer);
    if (response.status === 200) {
      const copy = response.clone();
      event.waitUntil(caches.has(cacheName).then(async kept => {
        // Signing out deletes the cache: do not bring it back.
        if (kept) await (await caches.open(cacheName)).put(request, copy);
      }).catch(() => {}));
    }
    if (response.status < 500) return response;
  } catch {
    // Offline, or a connection that stopped answering.
  }
  return saved;
}

self.addEventListener('fetch', event => {
  const {request} = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (request.mode === 'navigate'
      && (url.pathname === '/' || /^\/p\/[a-z0-9-]+\/(?:index\.html)?$/.test(url.pathname))) {
    event.respondWith(openPage(request));
  } else if (/^\/p\/[a-z0-9-]+\/api\/figure$/.test(url.pathname)) {
    event.respondWith(openFigure(event, 'qda-figures-' + url.pathname.split('/')[2]));
  } else if (ASSETS.includes(url.pathname) && url.pathname.startsWith('/static/')) {
    event.respondWith(caches.open(CACHE).then(async cache =>
      await cache.match(url.pathname) || fetch(request)));
  }
});
