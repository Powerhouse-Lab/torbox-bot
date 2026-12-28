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




class _PackPage(HTMLParser):
    """Collect the pack title and links to its individual GDFlix file pages."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.heading_parts = []
        self.links = []
        self._capture = None
        self._anchor = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("title", "h3"):
            self._capture = tag
        elif tag == "a":
            self._anchor = {"href": dict(attrs).get("href", ""), "text": []}

    def handle_data(self, data):
        if self._capture == "title":
            self.title_parts.append(data)
        elif self._capture == "h3":
            self.heading_parts.append(data)
        if self._anchor is not None:
            self._anchor["text"].append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a" and self._anchor is not None:
            self._anchor["label"] = " ".join(" ".join(self._anchor["text"]).split())
            self.links.append(self._anchor)
            self._anchor = None
        elif tag == self._capture:
            self._capture = None


def _progress_bridge(loop, callback):
    """Allow synchronous resolver threads to publish progress to the async bot."""
    def notify(message):
        if not callback:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(callback(message), loop)
            future.result(timeout=20)
        except Exception:
            pass
    return notify


def _pack_members_sync(url, progress=None):
    session = requests.Session(impersonate="chrome")
    try:
        if progress:
            progress("Loading the GDFlix pack page…")
        response = session.get(
            url, headers=_HEADERS, timeout=60, allow_redirects=True
        )
        if response.status_code >= 400:
            raise GDFlixError(f"GDFlix pack page returned HTTP {response.status_code}.")
        html = response.text or ""
        if "just a moment" in html.lower() and "cloudflare" in html.lower():
            raise GDFlixError("GDFlix blocked the pack request with a browser challenge.")

        page = _PackPage()
        page.feed(html)
        page_url = str(response.url)
        title = " ".join(" ".join(page.heading_parts).split())
        if not title:
            title = " ".join(" ".join(page.title_parts).split())
        title = re.sub(r"^GDFlix\s*\|\s*", "", title, flags=re.I).strip() or "GDFlix Pack"

        members, seen = [], set()
        for anchor in page.links:
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            member_url = urljoin(page_url, href)
            parsed = urlparse(member_url)
            if "/file/" not in parsed.path.lower() or not is_gdflix_url(member_url):
                continue
            member_url = member_url.split("#", 1)[0]
            if member_url in seen:
                continue
            seen.add(member_url)
            label = anchor.get("label") or ""
            size_match = re.search(r"\[([^\]]+)\]\s*$", label)
            name = re.sub(r"\s*\[[^\]]+\]\s*$", "", label).strip()
            if not name:
                name = parsed.path.rstrip("/").split("/")[-1] or f"file-{len(members) + 1}"
            members.append({
                "name": name,
                "size": size_match.group(1) if size_match else "",
                "url": member_url,
            })

        if not members:
            raise GDFlixError("No individual file links were found on this GDFlix pack page.")
        if progress:
            progress(f"Found {len(members)} file(s) in “{title}”.")
        return title, members
    except GDFlixError:
        raise
    except Exception as exc:
        raise GDFlixError(f"GDFlix pack lookup failed ({type(exc).__name__}).") from None
    finally:
        session.close()


async def list_pack(url, progress=None):
    """Return the pack title and its individual file-page links."""
    loop = asyncio.get_running_loop()
    notify = _progress_bridge(loop, progress)
    return await asyncio.to_thread(_pack_members_sync, url, notify)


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


def _cloud_fallback(session, file_url, html, key, progress=None):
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
        last_state = None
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
                state_text = str(state.get("percent") or state.get("status") or "waiting")
                if progress and state_text != last_state:
                    progress(f"Fast Cloud is preparing the download ({state_text})…")
                    last_state = state_text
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


def _resolve_sync(url, progress=None):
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
        if progress:
            progress("GDFlix file page opened. Checking available download options…")
        key = _page_key(html)
        if not key:
            lower = html.lower()
            if "no longer available" in lower or "file has been deleted" in lower:
                raise GDFlixError("This GDFlix file is unavailable or has been deleted.")
            if "cf-chl-" in lower or "cloudflare" in lower and "challenge" in lower:
                raise GDFlixError("GDFlix blocked the server request with a browser challenge.")
            raise GDFlixError("Could not find the GDFlix download key on the file page.")

        if progress:
            progress("Trying Quick DL…")
        direct = _mint(session, page_url, html, key)
        if not direct:
            if progress:
                progress("Quick DL was unavailable. Trying Fast Cloud…")
            direct = _cloud_fallback(session, page_url, html, key, progress)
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


async def resolve(url, progress=None):
    """Resolve a GDFlix file page and report stages without blocking the bot."""
    loop = asyncio.get_running_loop()
    notify = _progress_bridge(loop, progress)
    return await asyncio.to_thread(_resolve_sync, url, notify)
