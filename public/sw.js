// Lets the dashboard be installed, and open to a clear message when there is no connection.
// Always asks the network first, so updates show at once. Nothing from /api is ever saved on the device.
const CACHE = "back-it-up-1";
const SHELL = ["/", "/style.css", "/app.js", "/qr.js", "/fox.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener("push", (event) => {
  let m = {};
  try { m = event.data.json(); } catch { /* show the plain title */ }
  event.waitUntil(self.registration.showNotification(m.title || "SmartFox Den", {
    body: m.body || "", icon: "/icons/app-192.png", badge: "/icons/badge-96.png", tag: m.tag, renotify: Boolean(m.tag), data: { pc: m.pc },
  }));
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const pc = event.notification.data?.pc;
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(async (pages) => {
    if (!pages.length) return self.clients.openWindow(pc ? "/#pc=" + pc : "/");
    if (pc) pages[0].postMessage({ pc });
    return pages[0].focus();
  }));
});
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin || !SHELL.includes(url.pathname)) return;
  event.respondWith(fetch(event.request).then((response) => {
    if (response.ok) {
      const copy = response.clone();
      event.waitUntil(caches.open(CACHE).then((cache) => cache.put(url.pathname, copy)));
    }
    return response;
  }).catch(async () => (await caches.match(url.pathname)) ?? Response.error()));
});
