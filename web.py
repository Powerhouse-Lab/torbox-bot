"""Relay for download links, so TorBox URLs (which hold the API key) never leave the server."""

import logging
from urllib.parse import quote

import httpx
from aiohttp import web

log = logging.getLogger("web")
COPY = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")


async def start(port, resolve):
    client = httpx.AsyncClient(timeout=300, follow_redirects=True)

    async def handle(request):
        try:
            found = await resolve(request.match_info["code"])
            if not found:
                return web.Response(status=410, text="This link has expired.")
            url, filename = found
            headers = {"Accept-Encoding": "identity"}
            if "Range" in request.headers:  # seeking and resuming
                headers["Range"] = request.headers["Range"]
            async with client.stream("GET", url, headers=headers) as source:
                out = web.StreamResponse(status=source.status_code)
                for name in COPY:
                    if name in source.headers:
                        out.headers[name] = source.headers[name]
                # the short link has no file name, so send it here
                out.headers["Content-Disposition"] = (
                    f"attachment; filename*=UTF-8''{quote(filename or 'file', safe='')}"
                )
                await out.prepare(request)
                if request.method != "HEAD":
                    async for chunk in source.aiter_raw(256 * 1024):
                        await out.write(chunk)
                return out
        except ConnectionError:
            raise
        except Exception as e:  # never log the message: it can hold the URL
            log.warning("relay: %s", type(e).__name__)
            return web.Response(status=502, text="Download failed. Try again.")

    server = web.Application()
    server.router.add_get("/{code}", handle)
    runner = web.AppRunner(server, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
