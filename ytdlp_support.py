"""Public-media downloader wrapper using yt-dlp.

Downloads one public URL into a caller-provided temporary directory. No browser
cookies or credentials are loaded. The caller is responsible for deleting the
temporary directory after sending the resulting file.
"""

import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse

from yt_dlp import YoutubeDL


MAX_BYTES = 2000 * 1024 * 1024


def validate_public_url(url):
    """Reject non-HTTP URLs and destinations resolving to private IP space."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Send a public http(s) video or media URL.")
    host = parsed.hostname.rstrip(".").lower()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded usernames or passwords are not supported.")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("Local/private network URLs are not allowed.")
    try:
        address = ipaddress.ip_address(host)
        addresses = [address]
    except ValueError:
        try:
            addresses = [
                ipaddress.ip_address(row[4][0])
                for row in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            ]
        except OSError:
            raise ValueError("The media host could not be resolved.") from None
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("The media URL must point to a public internet host.")


def download(url, folder, progress_hook):
    """Download a single media item; return (MP4 path, safe metadata)."""
    validate_public_url(url)
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    options = {
        "format": "bv*+ba/b",
        "outtmpl": str(root / "%(title).120s [%(id)s].%(ext)s"),
        "noplaylist": True,
        "max_downloads": 1,
        "max_filesize": MAX_BYTES,
        # Keep merged source streams in MKV, then convert the final file to MP4.
        # This also handles single-file WebM downloads via the same converter.
        "merge_output_format": "mkv",
        "postprocessors": [
            {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"},
        ],
        "restrictfilenames": True,
        "windowsfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "overwrites": True,
        "continuedl": True,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "socket_timeout": 25,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [progress_hook],
    }

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp did not return media information.")
        if info.get("_type") == "playlist" or info.get("entries"):
            entries = [entry for entry in (info.get("entries") or []) if entry]
            if len(entries) != 1:
                raise ValueError("Playlist downloads are disabled. Send one video URL.")
            info = entries[0]

        paths = []
        for key in ("filepath", "_filename"):
            value = info.get(key)
            if value:
                paths.append(Path(value))
        requested = info.get("requested_downloads") or []
        for item in requested:
            if isinstance(item, dict) and item.get("filepath"):
                paths.append(Path(item["filepath"]))
        try:
            paths.append(Path(ydl.prepare_filename(info)))
        except Exception:
            pass

    # Do not accidentally return the original WebM/MKV source stream when
    # yt-dlp also reports intermediate download paths.
    found = []
    for path in paths:
        if path.suffix.lower() == ".mp4" and path.is_file() and path.stat().st_size > 0 and path not in found:
            found.append(path)

    if not found:
        found = [
            path for path in root.iterdir()
            if path.is_file() and path.suffix.lower() == ".mp4" and path.stat().st_size > 0
        ]
    if not found:
        raise RuntimeError("yt-dlp finished but no MP4 file was created. Check that FFmpeg is installed and the media can be converted.")

    path = max(found, key=lambda item: item.stat().st_size)
    file_size = path.stat().st_size
    if file_size > MAX_BYTES:
        raise ValueError("The downloaded MP4 is over Telegram's 2 GB upload limit.")
    return path, {
        "title": str(info.get("title") or path.stem)[:180],
        "duration": int(info.get("duration") or 0),
        "extractor": str(info.get("extractor") or "yt-dlp")[:60],
        "size": file_size,
    }
