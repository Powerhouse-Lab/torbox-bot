"""Send a video from a URL to a Telegram chat without saving it to disk."""

import asyncio
from io import BytesIO
from math import ceil
from mimetypes import guess_type

import httpx
from pyrogram import raw

PART = 512 * 1024
LIMIT = 2000 * 1024 * 1024  # largest file a bot can send
BIG = 10 * 1024 * 1024
CONNECTIONS = 4
SENDERS = 16


async def send(app, chat, url, name, size, caption, progress, meta=None):
    if not 0 < size <= LIMIT:
        raise ValueError("Telegram bots can send files up to 2 GB. Use the Stream button.")
    file_id, total, big = app.rnd_id(), ceil(size / PART), size > BIG
    queue, failures = asyncio.Queue(SENDERS * 2), []
    dc_id = await app.storage.dc_id()
    sessions, workers = [], []

    async def sender(session):
        while (call := await queue.get()) is not None:
            if failures:
                continue  # keep emptying the queue so the reader never blocks
            try:
                await session.invoke(call)
            except Exception as e:
                failures.append(e)

    def part(index, chunk):
        if big:
            return raw.functions.upload.SaveBigFilePart(
                file_id=file_id, file_part=index, file_total_parts=total, bytes=chunk
            )
        return raw.functions.upload.SaveFilePart(file_id=file_id, file_part=index, bytes=chunk)

    try:
        # several connections upload in parallel while the download continues
        for _ in range(CONNECTIONS):
            sessions.append(await app.get_session(dc_id, is_media=True, temporary=True))
        workers = [asyncio.create_task(sender(sessions[n % CONNECTIONS])) for n in range(SENDERS)]
        buffer, index, got = bytearray(), 0, 0
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
            async with client.stream("GET", url) as source:
                if source.status_code != 200:
                    raise RuntimeError(f"TorBox download error ({source.status_code})")
                async for piece in source.aiter_bytes(PART):
                    buffer += piece
                    got += len(piece)
                    while len(buffer) >= PART:
                        await queue.put(part(index, bytes(buffer[:PART])))
                        del buffer[:PART]
                        index += 1
                        if failures:
                            raise failures[0]
                        await progress(min(index * PART, size))
        if got != size:
            raise RuntimeError("Download ended early")
        if buffer:
            await queue.put(part(index, bytes(buffer)))
    finally:
        for _ in workers:
            await queue.put(None)
        await asyncio.gather(*workers)
        for session in sessions:
            await session.stop()
    if failures:
        raise failures[0]

    if big:
        uploaded = raw.types.InputFileBig(id=file_id, parts=total, name=name)
    else:
        uploaded = raw.types.InputFile(id=file_id, parts=total, name=name, md5_checksum="")
    meta = meta or {}
    thumb = None
    if meta.get("thumb"):
        image = BytesIO(meta["thumb"])
        image.name = "thumb.jpg"
        thumb = await app.save_file(image)
    attributes = [raw.types.DocumentAttributeFilename(file_name=name)]
    if name.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".wmv", ".flv")):
        attributes.insert(0, raw.types.DocumentAttributeVideo(
            duration=meta.get("duration", 0), w=meta.get("width", 0),
            h=meta.get("height", 0), supports_streaming=True,
        ))
    media = raw.types.InputMediaUploadedDocument(
        file=uploaded,
        thumb=thumb,
        mime_type=guess_type(name)[0] or "application/octet-stream",
        attributes=attributes,
    )
    await app.invoke(raw.functions.messages.SendMedia(
        peer=await app.resolve_peer(chat), media=media,
        message=caption, random_id=app.rnd_id(),
    ))
