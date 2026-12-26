"""Video details and thumbnails with ffmpeg, read straight from the URL."""

import asyncio
import json


async def _run(*args):
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 90)
    finally:
        if proc.returncode is None:
            proc.kill()
    return out


async def probe(url):
    """duration, width, height, audio and subtitle languages. Empty values if unknown."""
    info = {"duration": 0, "width": 0, "height": 0, "audio": [], "subs": []}
    try:
        data = json.loads(await _run(
            "ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", url
        ))
        info["duration"] = int(float(data["format"].get("duration") or 0))
        for s in data.get("streams", []):
            lang = s.get("tags", {}).get("language", "unknown")
            if s.get("codec_type") == "video" and not info["width"]:
                info["width"], info["height"] = s.get("width", 0), s.get("height", 0)
            elif s.get("codec_type") == "audio":
                info["audio"].append(lang)
            elif s.get("codec_type") == "subtitle":
                info["subs"].append(lang)
    except Exception:
        pass  # details are a bonus: never block a transfer
    return info


async def thumbnail(url, duration):
    """A small JPEG as bytes, or b""."""
    try:
        return await _run(
            "ffmpeg", "-v", "error", "-ss", str(min(duration // 10, 120)), "-i", url,
            "-frames:v", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
            "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
        )
    except Exception:
        return b""
