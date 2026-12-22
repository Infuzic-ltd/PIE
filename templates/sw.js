self.addEventListener('push', function (event) {
  let data = { title: 'PIE Real Estate', body: 'You have a new notification.', url: '/' };
  try { data = Object.assign(data, JSON.parse(event.data.text())); } catch (e) {}

  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/static/website/images/pie-app-192.png',
      badge: '/static/website/images/favicon-32.png',
      data: { url: data.url },
      requireInteraction: true,
    })
  );
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  const target = event.notification.data && event.notification.data.url ? event.notification.data.url : '/';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
      for (const c of list) {
        if (c.url === target && 'focus' in c) return c.focus();
      }
      if (clients.openWindow) return clients.openWindow(target);
    })
  );
});

// Installed-app support: pages always come from the network (no stale CRM data);
// when there is no connection, show a friendly offline screen instead of the browser's error page.
const OFFLINE_PAGE = '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
  + '<title>Offline — PIE CRM</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1b3e;color:#dfe6f3;font-family:system-ui,sans-serif;text-align:center;padding:24px}'
  + 'img{height:96px;margin-bottom:22px}h1{font-size:20px;color:#fff;margin:0 0 8px}p{margin:0 0 22px;color:#9aa6bf}'
  + 'button{border:0;border-radius:10px;padding:12px 22px;background:#f89e0f;color:#1a1204;font-weight:700;font-size:15px}</style></head>'
  + '<body><div><img src="/static/website/images/pie-logo-light.svg" alt="PIE Real Estate &amp; Marketing">'
  + '<h1>You\'re offline</h1><p>Check your internet connection, then try again.</p>'
  + '<button onclick="location.reload()">Try again</button></div></body></html>';

self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) { event.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function (event) {
  if (event.request.mode !== 'navigate') return;
  event.respondWith(fetch(event.request).catch(function () {
    return new Response(OFFLINE_PAGE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
  }));
});
