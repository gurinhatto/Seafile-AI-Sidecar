// OrangeDrive admin: the service worker that makes the console installable.
// It keeps a copy of the page's own files (never the API, never tokens or data), always asks the
// server first so a new version shows at once, and falls back to the copy only when the Pi
// cannot be reached, so the console opens and says so instead of the browser's error page.
const CACHE = "orangedrive-admin-v1";
const SHELL = ["./", "admin.js", "admin.css", "manifest.webmanifest", "favicon.png", "icon-192.png", "icon-512.png",
  "icon-maskable-512.png", "apple-touch-icon.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k.startsWith("orangedrive-admin-") && k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  const scope = new URL(self.registration.scope);
  // Only GETs of the console's own files; API calls (/memories/v1/...) go straight to the network.
  if (req.method !== "GET" || url.origin !== scope.origin || !url.pathname.startsWith(scope.pathname)) return;
  const page = req.mode === "navigate";
  e.respondWith((async () => {
    try {
      const res = await fetch(req);
      if (res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(page ? "./" : req, copy));
      }
      return res;
    } catch (err) {
      const hit = await caches.match(page ? new URL("./", scope).href : req);
      if (hit) return hit;
      throw err;
    }
  })());
});
