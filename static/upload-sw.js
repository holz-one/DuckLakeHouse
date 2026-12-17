// Takes files from Android's Share menu, and keeps them in the phone until the page has uploaded them.
const SHELL = 'upload-shell', SHARED = 'upload-shared';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

async function keepShared(request) {
    try {
        const files = (await request.formData()).getAll('files').filter(f => f instanceof File);
        const cache = await caches.open(SHARED);
        for (const file of files) {
            await cache.put(`/upload/shared/${crypto.randomUUID()}`, new Response(file, {
                headers: { 'X-Name': encodeURIComponent(file.name), 'X-Modified': String(file.lastModified) }
            }));
        }
        return Response.redirect('/upload?share=ok', 303);
    } catch {
        return Response.redirect('/upload?share=failed', 303);
    }
}

async function page(request) {
    const cache = await caches.open(SHELL);
    try {
        const answer = await fetch(request);
        if (answer.ok) await cache.put('/upload', answer.clone());
        return answer;
    } catch {
        return await cache.match('/upload') || Response.error();  // opens without a connection, too
    }
}

self.addEventListener('fetch', event => {
    const url = new URL(event.request.url);
    if (url.origin !== location.origin) return;
    if (url.pathname === '/upload/share' && event.request.method === 'POST') event.respondWith(keepShared(event.request));
    else if (url.pathname === '/upload' && event.request.method === 'GET') event.respondWith(page(event.request));
});
