"""HTTP relay for TorBox links and on-demand GDFlix pack ZIP archives."""

import asyncio
import logging
import queue
import re
import threading
from urllib.parse import quote
from zipfile import ZIP_STORED

import httpx
from aiohttp import web
from zipstream import ZipStream

log = logging.getLogger("web")
COPY = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")


def _safe_name(value):
    name = str(value or "file").replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\\x00-\\x1f]', "_", name).strip(" .")
    return name[:180] or "file"


def _zip_chunks(files):
    """Build ZIP bytes lazily; each remote member is streamed, never saved to disk."""
    def generate():
        timeout = httpx.Timeout(300.0, connect=30.0)
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            archive = ZipStream(compress_type=ZIP_STORED)
            used = set()
            for entry in files:
                url = entry.get("url")
                if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                    raise ValueError("Invalid source URL in pack ZIP")
                name = _safe_name(entry.get("name"))
                stem, dot, suffix = name.rpartition(".")
                base = stem if dot else name
                ext = f".{suffix}" if dot else ""
                candidate = name
                index = 2
                while candidate.casefold() in used:
                    candidate = f"{base} ({index}){ext}"
                    index += 1
                used.add(candidate.casefold())

                def remote(url=url):
                    with client.stream(
                        "GET", url, headers={"Accept-Encoding": "identity"}
                    ) as source:
                        source.raise_for_status()
                        for chunk in source.iter_bytes(256 * 1024):
                            if chunk:
                                yield chunk

                archive.add(remote(), candidate)
            yield from archive

    return generate()


async def _stream_zip(request, files, name):
    filename = _safe_name(name)
    if not filename.lower().endswith(".zip"):
        filename += ".zip"
    headers = {
        "Content-Type": "application/zip",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "Accept-Ranges": "none",
    }
    if request.method == "HEAD":
        return web.Response(status=200, headers=headers)

    response = web.StreamResponse(status=200, headers=headers)
    await response.prepare(request)
    channel = queue.Queue(maxsize=4)
    stop = threading.Event()
    sentinel = object()

    def push(value):
        while not stop.is_set():
            try:
                channel.put(value, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def produce():
        try:
            for chunk in _zip_chunks(files):
                if not push((None, chunk)):
                    return
        except Exception as exc:
            push((exc, None))
        finally:
            push((None, sentinel))

    thread = threading.Thread(target=produce, daemon=True)
    thread.start()
    try:
        while True:
            error, chunk = await asyncio.to_thread(channel.get)
            if chunk is sentinel:
                break
            if error:
                raise error
            await response.write(chunk)
        await response.write_eof()
    except Exception as exc:
        log.warning("pack ZIP relay failed: %s", type(exc).__name__)
        response.force_close()
    finally:
        stop.set()
    return response


async def start(port, resolve, resolve_zip=None):
    client = httpx.AsyncClient(timeout=300, follow_redirects=True)

    async def handle(request):
        try:
            found = await resolve(request.match_info["code"])
            if not found:
                return web.Response(status=410, text="This link has expired.")
            url, filename = found
            headers = {"Accept-Encoding": "identity"}
            if "Range" in request.headers:
                headers["Range"] = request.headers["Range"]
            async with client.stream("GET", url, headers=headers) as source:
                out = web.StreamResponse(status=source.status_code)
                for header in COPY:
                    if header in source.headers:
                        out.headers[header] = source.headers[header]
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
        except Exception as exc:
            log.warning("relay failed: %s", type(exc).__name__)
            return web.Response(status=502, text="Download failed. Try again.")

    server = web.Application()
    if resolve_zip:
        async def pack_zip(request):
            try:
                found = await resolve_zip(request.match_info["code"])
                if not found:
                    return web.Response(status=410, text="This pack ZIP link has expired.")
                files, name = found
                return await _stream_zip(request, files, name)
            except Exception as exc:
                log.warning("pack ZIP request failed: %s", type(exc).__name__)
                return web.Response(status=502, text="Could not prepare this pack ZIP.")

        server.router.add_route("GET", "/packs/{code}.zip", pack_zip)
        server.router.add_route("HEAD", "/packs/{code}.zip", pack_zip)
    server.router.add_get("/{code}", handle)
    runner = web.AppRunner(server, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
