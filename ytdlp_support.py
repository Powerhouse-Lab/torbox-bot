""""Public-media downloader wrapper using yt-dlp.

Downloads one public URL into a caller-provided temporary directory. No browser
cookies or credentials are loaded. Non-MP4 video files are explicitly converted
to H.264/AAC MP4 with FFmpeg before they are returned to the Telegram uploader.
"""

import ipaddress
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from yt_dlp import YoutubeDL


MAX_BYTES = 2000 * 1024 * 1024
MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".avi", ".ts", ".3gp",
}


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
                for row in socket.getaddrinfo(
                    host,
                    parsed.port or (443 if parsed.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
            ]
        except OSError:
            raise ValueError("The media host could not be resolved.") from None
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("The media URL must point to a public internet host.")


def _make_mp4(source):
    """Return an MP4 path, transcoding non-MP4 video with FFmpeg if needed."""
    source = Path(source)
    if source.suffix.lower() == ".mp4":
        return source

    output = source.with_suffix(".mp4")
    try:
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", str(source),
                "-map", "0:v:0",
                "-map", "0:a:0?",
                "-sn", "-dn",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(output),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        raise RuntimeError("FFmpeg is missing. Rebuild the bot container to install it.") from None
    except subprocess.CalledProcessError as exc:
        output.unlink(missing_ok=True)
        detail = (exc.stderr or "").strip().splitlines()
        detail = detail[-1][:240] if detail else "FFmpeg conversion failed."
        raise RuntimeError(f"Could not convert this video to MP4: {detail}") from None

    if not output.is_file() or output.stat().st_size <= 0:
        output.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg did not create a valid MP4 file.")
    return output


def download(url, folder, progress_hook):
    """Download one public media item; return (MP4 path, safe metadata)."""
    validate_public_url(url)
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    options = {
        "format": "bv*+ba/b",
        "outtmpl": str(root / "%(title).120s [%(id)s].%(ext)s"),
        "noplaylist": True,
        "max_downloads": 1,
        "max_filesize": MAX_BYTES,
        # MKV is a safe intermediate container for mixed video/audio codecs.
        # The final container is produced explicitly by _make_mp4 below.
        "merge_output_format": "mkv",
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

    candidates = [
        path for path in root.rglob("*")
        if path.is_file()
        and path.suffix.lower() in MEDIA_EXTENSIONS
        and path.stat().st_size > 0
        and not path.name.endswith((".part", ".ytdl"))
    ]
    if not candidates:
        raise RuntimeError("yt-dlp finished but no video file was created.")

    # yt-dlp's merge output is the largest final media file in this isolated
    # temporary folder; downloaded fragments are removed by yt-dlp after merge.
    source = max(candidates, key=lambda item: item.stat().st_size)
    path = _make_mp4(source)
    file_size = path.stat().st_size
    if file_size > MAX_BYTES:
        raise ValueError("The downloaded MP4 is over Telegram's 2 GB upload limit.")
    if path.suffix.lower() != ".mp4":
        raise RuntimeError("Refusing to upload: the final file is not MP4.")

    return path, {
        "title": str(info.get("title") or path.stem)[:180],
        "duration": int(info.get("duration") or 0),
        "extractor": str(info.get("extractor") or "yt-dlp")[:60],
        "size": file_size,
    }
