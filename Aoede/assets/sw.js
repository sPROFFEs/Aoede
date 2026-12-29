/**
 * sw.js — Aoede Service Worker
 *
 * Full offline application shell and caching coordinator.
 *  - Precaches the versioned application shell (HTML, CSS, JS, icons, manifest).
 *  - Serves navigation fallback when offline so Aoede launches instantly in airplane mode.
 *  - Leaves audio streams and large downloads to IndexedDB storage.
 *  - Cleans up stale shell caches on version upgrades.
 */

const CACHE = 'aoede-shell-v39';
const VICE_VIDEO = '/assets/video/vice-sunset.mp4';
const REVALIDATE_AFTER_MS = 24 * 60 * 60 * 1000; // 24h
const EVICT_AFTER_MS = 7 * 24 * 60 * 60 * 1000; // 7d

const PRECACHE_ASSETS = [
  '/assets/css/theme_glass.css',
  '/assets/css/theme_vitrine.css',
  '/assets/css/theme_vice.css',
  '/assets/css/theme_cyberpunk.css',
  '/assets/img/vice-palms.svg',
  VICE_VIDEO,
  '/assets/fonts/vice-display.ttf',
  '/assets/css/ui_experience.css',
  '/assets/js/ui_icons.js',
  '/assets/js/modules/appearance.js',
  '/portal',
  '/assets/site.webmanifest',
  '/assets/favicon.ico',
  '/assets/favicon-16x16.png',
  '/assets/favicon-32x32.png',
  '/assets/apple-touch-icon.png',
  '/assets/android-chrome-192x192.png',
  '/assets/android-chrome-512x512.png',
  '/assets/app-icon-maskable-1024.png',
  '/assets/vendor/lucide.min.js',
  '/assets/vendor/htmx.min.js',
  '/assets/img/default_cover.png',
  '/assets/img/navidrome.png',
  '/assets/img/fav.webp',
  '/assets/img/last.webp',
  '/assets/img/repeat.webp',
  '/assets/img/rediscovery.webp',
  '/assets/img/top.webp',
  '/assets/img/deep.webp',
  '/assets/css/style.css',
  '/assets/css/ui_tokens.css',
  '/assets/css/ui_sidebar.css',
  '/assets/css/ui_header.css',
  '/assets/css/ui_home.css',
  '/assets/css/ui_party.css',
  '/assets/css/ui_components.css',
  '/assets/css/ui_player.css',
  '/assets/css/ui_mobile.css',
  '/assets/css/ui_motion.css',
  '/assets/css/mobile_fixes.css',
  '/assets/css/mobile_shell.css',
  '/assets/css/admin_system.css',
  '/assets/css/admin_downloads.css',
  '/assets/js/main.js',
  '/assets/js/devices.js',
  '/assets/js/modules/about.js',
  '/assets/js/modules/client_updates.js',
  '/assets/js/modules/admin.js',
  '/assets/js/modules/admin_downloads.js',
  '/assets/js/modules/admin_system.js',
  '/assets/js/modules/api.js',
  '/assets/js/modules/audio_engine.js',
  '/assets/js/modules/collections.js',
  '/assets/js/modules/downloads.js',
  '/assets/js/modules/favorites.js',
  '/assets/js/modules/library.js',
  '/assets/js/modules/lyrics.js',
  '/assets/js/modules/offline_store.js',
  '/assets/js/modules/party.js',
  '/assets/js/modules/player.js',
  '/assets/js/modules/playlists.js',
  '/assets/js/modules/queue.js',
  '/assets/js/modules/radio.js',
  '/assets/js/modules/search.js',
  '/assets/js/modules/state.js',
  '/assets/js/modules/sync.js',
  '/assets/js/modules/system_monitor.js',
  '/assets/js/modules/ui.js',
  '/assets/js/modules/update_progress.js',
  '/assets/js/modules/views.js'
];

function _shouldRevalidate(response) {
  const dateHeader = response.headers.get('date');
  if (!dateHeader) return false;
  const parsed = Date.parse(dateHeader);
  if (Number.isNaN(parsed)) return false;
  return Date.now() - parsed >= REVALIDATE_AFTER_MS;
}

async function wallpaperRange(request, range) {
  const cached = await caches.match(VICE_VIDEO);
  if (!cached) return fetch(request);
  const bytes = await cached.arrayBuffer();
  const size = bytes.byteLength;
  const match = /^bytes=(\d+)-(\d*)$/.exec(range);
  const start = match ? Number(match[1]) : size;
  const end = match?.[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
  if (start >= size || end < start) {
    return new Response(null, { status: 416, headers: { 'Content-Range': `bytes */${size}` } });
  }
  return new Response(bytes.slice(start, end + 1), {
    status: 206,
    headers: {
      'Content-Type': 'video/mp4',
      'Accept-Ranges': 'bytes',
      'Content-Range': `bytes ${start}-${end}/${size}`,
      'Content-Length': String(end - start + 1)
    }
  });
}

// ── Install ────────────────────────────────────────────────────────────────
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then(async (cache) => {
        // Bound concurrent requests on first launch, especially over a tunnel.
        const queue = PRECACHE_ASSETS.values();
        async function populate() {
          for (const url of queue) {
            try {
              const res = await fetch(url, { credentials: 'same-origin' });
              if (res.ok && !res.redirected && res.status !== 206) await cache.put(url, res);
            } catch {
              // An unavailable optional asset must not prevent offline launch.
            }
          }
        }
        await Promise.all(Array.from({ length: 6 }, populate));
      })
      .then(() => self.skipWaiting())
  );
});

// ── Activate ───────────────────────────────────────────────────────────────
async function _evictStaleEntries() {
  const cache = await caches.open(CACHE);
  const requests = await cache.keys();
  await Promise.all(
    requests.map(async (request) => {
      const cached = await cache.match(request);
      const dateHeader = cached && cached.headers.get('date');
      const parsed = dateHeader ? Date.parse(dateHeader) : NaN;
      if (!Number.isNaN(parsed) && Date.now() - parsed >= EVICT_AFTER_MS) {
        await cache.delete(request);
      }
    })
  );
}

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k.startsWith('aoede-shell-') && k !== CACHE).map((k) => caches.delete(k)))
      )
      .then(() => _evictStaleEntries())
      .catch(() => {})
      .then(() => self.clients.claim())
  );
});

// ── Fetch ──────────────────────────────────────────────────────────────────
self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // Cross-origin → browser handles it
  if (url.origin !== self.location.origin) return;

  if (url.pathname === '/logout' || (url.pathname === '/login' && request.method === 'POST')) {
    event.waitUntil(caches.open(CACHE).then((cache) => cache.delete('/portal')));
    return;
  }
  if (request.method !== 'GET') return;

  // Streams and audio downloads should not pollute the shell cache
  if (url.pathname.startsWith('/api/stream/')) return;

  const range = request.headers.get('range');
  if (url.pathname === VICE_VIDEO && range) {
    event.respondWith(wallpaperRange(request, range));
    return;
  }

  // API responses must never be replaced by an HTML shell, including HTMX.
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/admin/api/')) {
    event.respondWith(
      fetch(request).catch(
        () =>
          new Response(JSON.stringify({ offline: true, error: 'Network unavailable (offline mode)' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' }
          })
      )
    );
    return;
  }

  // Only the music shell can fall back to /portal. Never cache admin/login pages.
  if (request.mode === 'navigate') {
    const shellNavigation = ['/', '/portal', '/index.html'].includes(url.pathname);
    const network = async () => {
      // Give the origin time to reply when no offline shell is installed yet.
      if (!shellNavigation || !(await caches.match('/portal'))) return fetch(request);
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 6000);
      try {
        return await fetch(request, { signal: controller.signal });
      } finally {
        clearTimeout(timer);
      }
    };
    event.respondWith(
      network()
        .then(async (response) => {
          const target = response.url && new URL(response.url);
          const reachesPortal = target && target.origin === self.location.origin && target.pathname === '/portal';
          if (shellNavigation && [502, 503, 504, 520, 521, 522, 523, 524, 530].includes(response.status)) {
            return (await caches.match('/portal')) || response;
          }
          if (shellNavigation && response.ok && (!response.redirected || reachesPortal)) {
            const copy = response.clone();
            event.waitUntil(caches.open(CACHE).then((cache) => cache.put('/portal', copy)));
          } else if (
            (url.pathname === '/login' && response.ok) ||
            (shellNavigation && (response.redirected || response.status === 401 || response.status === 403)) ||
            (url.pathname === '/portal' && response.type === 'opaqueredirect')
          ) {
            await caches.open(CACHE).then((cache) => cache.delete('/portal')).catch(() => {});
          }
          return response;
        })
        .catch(async () => {
          const portalShell = shellNavigation && (await caches.match('/portal'));
          if (portalShell) return portalShell;
          return new Response(
            '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Aoede Offline</title></head><body style="background:#121212;color:#fff;font-family:sans-serif;text-align:center;padding:40px;"><h1>Aoede Offline</h1><p>You are offline. Open Aoede while connected to sync the offline app shell.</p></body></html>',
            { status: 503, headers: { 'Content-Type': 'text/html' } }
          );
        })
    );
    return;
  }

  // 2. Static assets (/assets/) → Cache-first with background revalidation
  if (url.pathname.startsWith('/assets/')) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) {
          if (_shouldRevalidate(cached)) {
            event.waitUntil(
              fetch(request)
                .then((res) => {
                  if (res.ok && !res.redirected && res.status !== 206) return caches.open(CACHE).then((c) => c.put(request, res));
                })
                .catch(() => {})
            );
          }
          return cached;
        }

        // Not cached yet: fetch, cache, and return
        return fetch(request)
          .then((res) => {
            if (res.ok && !res.redirected && res.status !== 206) {
              const cacheResponse = res.clone();
              event.waitUntil(
                caches.open(CACHE).then((cache) => cache.put(request, cacheResponse)).catch(() => {})
              );
            }
            return res;
          })
          .catch(async (error) => {
            // Installation precaches canonical URLs; templates request ?v=.
            // Keep versioned assets authoritative online and use the installed
            // shell's copy only when the network is unavailable.
            const installed = await caches.match(url.pathname);
            if (installed) return installed;
            throw error;
          });
      })
    );
    return;
  }
});
