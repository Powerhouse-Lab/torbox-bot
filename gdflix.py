"""GDFlix file-link resolver for TorBox WebDL.

GDFlix mints a short-lived download URL from the file page. The important
current route is POST /mfile/<id> with action=instant (the visible Quick DL
button), not POSTing action=instant to the public /file/<id> page.
"""
import asyncio
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

from curl_cffi import requests


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) "
        "Gecko/20100101 Firefox/132.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}
_KEY_RE = re.compile(
    r"""formData\.append\(\s*["']key["']\s*,\s*["']([A-Fa-f0-9]{16,})["']""",
    re.I,
)


class GDFlixError(ValueError):
    """A GDFlix page could not be converted into a usable download URL."""


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            self.current = {"attrs": dict(attrs), "text": []}

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"].append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self.current is not None:
            self.current["label"] = " ".join(" ".join(self.current["text"]).split())
            self.items.append(self.current)
            self.current = None


def is_gdflix_url(value):
    try:
        parsed = urlparse(str(value))
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and (
            host.startswith("gdflix.") or ".gdflix." in host or host.startswith("gdlink.") or ".gdlink." in host
        )
    except Exception:
        return False


def _page_key(html):
    found = _KEY_RE.search(html or "")
    if found:
        return found.group(1)
    found = re.search(r"""["']key["']\s*[,=:]\s*["']([A-Fa-f0-9]{16,})["']""", html or "", re.I)
    return found.group(1) if found else None


def _response_json(response):
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        try:
            data = json.loads(response.text or "")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _mint(session, page_url, html, key, actions=("instant", "quick", "direct", "original")):
    """Try the current GDFlix mint actions; return the first URL it creates."""
    host = urlparse(page_url).hostname
    if not host or not key:
        return None
    parts = urlsplit(page_url)
    path = parts.path
    mfile_path = path.replace("/file/", "/mfile/", 1) if "/file/" in path else path
    mfile_url = urlunsplit((parts.scheme, parts.netloc, mfile_path, parts.query, ""))

    for action in actions:
        target = mfile_url if action in ("instant", "quick") else page_url
        try:
            response = session.post(
                target,
                headers={
                    **_HEADERS,
                    "x-token": host,
                    "Referer": page_url,
                    "Accept": "*/*",
                    "X-Requested-With": "XMLHttpRequest",
                },
                data={"action": action, "key": key, "action_token": ""},
                timeout=45,
            )
            payload = _response_json(response)
        except Exception:
            continue

        if payload.get("error"):
            continue
        candidate = (
            payload.get("url")
            or payload.get("visit_url")
            or payload.get("download_url")
        )
        if isinstance(candidate, str):
            candidate = candidate.replace("\\/", "/").strip()
            if candidate.startswith(("https://", "http://")):
                return candidate
    return None


def _cloud_link(html, page_url):
    parser = _Anchors()
    try:
        parser.feed(html or "")
    except Exception:
        return None
    for item in parser.items:
        attrs = item["attrs"]
        href = (attrs.get("href") or "").strip()
        label = item.get("label", "").lower()
        if not href or href.startswith(("javascript:", "#")):
            continue
        absolute = urljoin(page_url, href)
        if "/cloud/" in absolute.lower() or (
            "cloud" in label and ("quick" in label or "fast" in label)
        ):
            return absolute
    return None


def _cloud_fallback(session, file_url, html, key):
    """Fallback for pages that expose a Fast Cloud/Cloud action."""
    cloud_url = _cloud_link(html, file_url)
    if not cloud_url:
        return None
    try:
        page = session.get(
            cloud_url,
            headers={**_HEADERS, "Referer": file_url},
            timeout=45,
            allow_redirects=True,
        )
        if page.status_code >= 400:
            return None
        cloud_key = _page_key(page.text) or key
        host = urlparse(page.url).hostname
        if not host or not cloud_key:
            return None
        response = session.post(
            page.url,
            headers={
                **_HEADERS,
                "x-token": host,
                "Referer": page.url,
                "Accept": "*/*",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={"action": "cloud", "key": cloud_key, "action_token": ""},
            timeout=45,
        )
        payload = _response_json(response)
        task = payload.get("url") or payload.get("task_url")
        if payload.get("error") or not isinstance(task, str) or not task:
            return None
        task_url = urljoin(page.url, task)
        poll_url = task_url + ("&" if "?" in task_url else "?") + "xhr=1"
        deadline = __import__("time").monotonic() + 240
        redirect = None
        while __import__("time").monotonic() < deadline:
            try:
                status = session.get(
                    poll_url,
                    headers={
                        **_HEADERS,
                        "X-Requested-With": "XMLHttpRequest",
                        "Accept": "application/json",
                        "Referer": task_url,
                    },
                    timeout=30,
                )
                state = _response_json(status)
                redirect = state.get("redirect")
                if redirect:
                    break
                if state.get("error"):
                    return None
            except Exception:
                pass
            __import__("time").sleep(5)
        if not redirect:
            return None
        result_page = session.get(
            urljoin(page.url, redirect),
            headers={**_HEADERS, "Referer": task_url},
            timeout=45,
            allow_redirects=True,
        )
        if result_page.status_code >= 400:
            return None
        result_key = _page_key(result_page.text) or cloud_key
        minted = _mint(session, result_page.url, result_page.text, result_key, ("quick", "instant"))
        if minted:
            return minted

        parser = _Anchors()
        parser.feed(result_page.text or "")
        for item in parser.items:
            href = (item["attrs"].get("href") or "").strip()
            label = item.get("label", "").lower()
            if not href or href.startswith(("javascript:", "#")):
                continue
            candidate = urljoin(result_page.url, href)
            host = (urlparse(candidate).hostname or "").lower()
            if "download" in label and host and host != (urlparse(result_page.url).hostname or "").lower():
                return candidate
    except Exception:
        return None
    return None


def _resolve_sync(url):
    if not is_gdflix_url(url):
        raise GDFlixError("Please send a valid GDFlix file link.")
    session = requests.Session(impersonate="chrome")
    try:
        response = session.get(
            url,
            headers=_HEADERS,
            timeout=60,
            allow_redirects=True,
        )
        if response.status_code >= 400:
            raise GDFlixError(f"GDFlix file page returned HTTP {response.status_code}.")
        page_url, html = response.url, response.text or ""
        key = _page_key(html)
        if not key:
            lower = html.lower()
            if "no longer available" in lower or "file has been deleted" in lower:
                raise GDFlixError("This GDFlix file is unavailable or has been deleted.")
            if "cf-chl-" in lower or "cloudflare" in lower and "challenge" in lower:
                raise GDFlixError("GDFlix blocked the server request with a browser challenge.")
            raise GDFlixError("Could not find the GDFlix download key on the file page.")

        direct = _mint(session, page_url, html, key)
        if not direct:
            direct = _cloud_fallback(session, page_url, html, key)
        if not direct:
            raise GDFlixError(
                "GDFlix did not provide a Quick DL or Fast Cloud download URL. "
                "The file may not have an available download route."
            )
        return direct
    except GDFlixError:
        raise
    except Exception as exc:
        raise GDFlixError(f"GDFlix resolution failed ({type(exc).__name__}).") from None
    finally:
        session.close()


async def resolve(url):
    """Resolve a GDFlix page without blocking the Telegram bot's event loop."""
    return await asyncio.to_thread(_resolve_sync, url)
