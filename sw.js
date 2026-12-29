/* 圏外でもアプリを開けるようにする。アプリ本体は「通信優先・だめなら保存版」、地図画像は「保存版優先」 */
const APP = 'nirin-app-1', TILES = 'nirin-tiles';
const SHELL = ['./', './manifest.webmanifest', './icons/icon-192.png', './icons/icon-512.png', './vendor/leaflet/leaflet.css', './vendor/leaflet/leaflet.js'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(APP).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys()
    .then((ks) => Promise.all(ks.filter((k) => k.startsWith('nirin-app-') && k !== APP).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

async function page(req, wait) {
  const cache = await caches.open(APP);
  const net = fetch(req).then(async (r) => { if (r.ok) await cache.put('./', r.clone()); return r; });
  wait(net.catch(() => {}));
  const saved = await cache.match('./');
  if (!saved) return net;
  // 電波が弱いときは4秒で保存版に切り替える（新しい版は裏で保存され、次回から使われる）
  return Promise.race([net, new Promise((r) => setTimeout(r, 4000))]).then((r) => (r && r.ok ? r : saved), () => saved);
}
self.addEventListener('fetch', (e) => {
  const q = e.request, u = new URL(q.url);
  if (q.method !== 'GET') return;
  if (q.mode === 'navigate') { if (u.origin === location.origin) e.respondWith(page(q, (p) => e.waitUntil(p))); return; }
  if (u.origin === location.origin) { e.respondWith(caches.open(APP).then((c) => c.match(q)).then((r) => r || fetch(q))); return; }
  if (u.hostname === 'cyberjapandata.gsi.go.jp') e.respondWith(caches.open(TILES).then((c) => c.match(q.url, { ignoreVary: true })).then((r) => r || fetch(q)));
});
