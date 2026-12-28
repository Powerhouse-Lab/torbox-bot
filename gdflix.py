"""GDFlix file-link resolver for TorBox WebDL.

GDFlix mints a short-lived download URL from the file page. The important
current route is POST /mfile/<id> with action=instant (the visible Quick DL
button), not POSTing action=instant to the public /file/<id> page.
"""
import asyncio
import json
import logging
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlsplit, urlunsplit

from curl_cffi import requests


log = logging.getLogger(__name__)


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




class _Frames(HTMLParser):
    """Collect embedded iframe/embed URLs used by GDFlix mirror buttons."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("iframe", "embed"):
            values = dict(attrs)
            src = (values.get("src") or values.get("data-src") or "").strip()
            if src:
                self.items.append(src)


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


def _page_key(html, page_url=None):
    """Find the GDFlix action key in page scripts or encrypted-link query.

    GDFlix also publishes file links with ?e=<encryption-key>; its own
    domain updates describe this value as the API/encryption key.
    """
    found = _KEY_RE.search(html or "")
    if found:
        return found.group(1)
    found = re.search(r"""["']key["']\s*[,=:]\s*["']([A-Fa-f0-9]{16,})["']""", html or "", re.I)
    if found:
        return found.group(1)
    if page_url:
        values = parse_qs(urlparse(page_url).query).get("e") or []
        if values:
            candidate = str(values[0]).strip()
            if 8 <= len(candidate) <= 256 and re.fullmatch(r"[A-Za-z0-9._~-]+", candidate):
                return candidate
    return None




def _button_links(html, page_url):
    """Return actionable GDFlix buttons as absolute (label, URL) pairs."""
    parser = _Anchors()
    parser.feed(html or "")
    found = []
    for item in parser.items:
        href = (item["attrs"].get("href") or "").strip()
        label = item.get("label", "")
        classes = (item["attrs"].get("class") or "").lower()
        if not href or href.startswith(("javascript:", "#")):
            continue
        if "btn" not in classes and not re.search(r"quick|instant|cloud|download", label, re.I):
            continue
        found.append((label, urljoin(page_url, href)))
    return found


def _probe_direct_without_session(url, progress=None):
    """Verify a candidate works without GDFlix cookies or a Referer header.

    This approximates what TorBox can fetch: a normal public GET to the final URL.
    Redirects are followed here so we submit the final destination to TorBox.
    """
    probe = requests.Session(impersonate="chrome")
    try:
        response = probe.get(
            url,
            headers={
                "User-Agent": _HEADERS["User-Agent"],
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Range": "bytes=0-65535",
            },
            timeout=60,
            allow_redirects=True,
            stream=True,
        )
        try:
            if response.status_code not in (200, 206):
                return None
            content_type = (response.headers.get("content-type") or "").lower()
            if any(t in content_type for t in ("text/html", "text/plain", "application/json")):
                return None
            iterator = response.iter_content(65536)
            first = next(iterator, b"")
            if not first:
                return None
            if first.lstrip().lower().startswith((b"<!doctype html", b"<html", b"{")):
                return None
            final_url = str(response.url)
            if progress:
                progress("Verified a public file URL (no browser session needed).")
            return final_url
        finally:
            response.close()
    except Exception:
        return None
    finally:
        probe.close()


def _instant_direct(session, instant_url, referer, progress=None):
    """Unwrap the Instant DL button's redirect/JS bounce to its actual file URL."""
    response = session.get(
        instant_url,
        headers={**_HEADERS, "Referer": referer},
        timeout=60,
        allow_redirects=False,
    )
    candidate = ""
    location = response.headers.get("Location", "")
    if location:
        absolute = urljoin(str(response.url), location)
        query = parse_qs(urlparse(absolute).query)
        candidate = (query.get("url") or query.get("link") or [""])[0]
        if not candidate and any(
            host in absolute.lower()
            for host in ("googleusercontent.com", "storage.googleapis", "workers.dev")
        ):
            candidate = absolute
        candidate = unquote(candidate) if candidate else ""

    body = response.text or ""
    if not candidate:
        match = re.search(
            r"""window\.location\.href\s*=\s*["']([^"']+)["']""",
            body,
            re.I,
        )
        if match:
            hop_url = urljoin(str(response.url), match.group(1))
            hop = session.get(
                hop_url,
                headers={**_HEADERS, "Referer": str(response.url)},
                timeout=60,
                allow_redirects=True,
            )
            hop_type = (hop.headers.get("content-type") or "").lower()
            if "text/html" not in hop_type:
                candidate = str(hop.url)
            else:
                for label, href in _button_links(hop.text, str(hop.url)):
                    if any(host in href.lower() for host in (
                        "googleusercontent.com", "storage.googleapis", "workers.dev"
                    )):
                        candidate = href
                        break

    if not candidate:
        match = re.search(
            r"""https?://[^\s"'<>]*(?:video-downloads\.googleusercontent\.com|storage\.googleapis\.com)[^\s"'<>]+""",
            body,
            re.I,
        )
        if match:
            candidate = match.group(0)

    if not candidate:
        return None
    candidate = urljoin(str(response.url), candidate)
    if progress:
        progress("Checking the Quick DL destination…")
    return _probe_direct_without_session(candidate, progress)


def _cloud_result_direct(session, result_page, task_url, progress=None):
    """Resolve a final Fast Cloud page to an anonymous, direct file URL."""
    for label, href in _button_links(result_page.text, str(result_page.url)):
        if not re.search(r"download|instant|quick|file|server", label, re.I):
            continue
        if progress:
            progress("Checking a Fast Cloud download server…")
        direct = _probe_direct_without_session(href, progress)
        if direct:
            return direct
    # Some GDFlix cloud pages embed the public CDN URL in page scripts.
    for pattern in (
        r"""https?://[^\s"'<>]*video-downloads\.googleusercontent\.com[^\s"'<>]+""",
        r"""https?://[^\s"'<>]*storage\.googleapis\.com[^\s"'<>]+""",
    ):
        match = re.search(pattern, result_page.text or "", re.I)
        if match:
            direct = _probe_direct_without_session(match.group(0), progress)
            if direct:
                return direct
    return None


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
        # visit_url is commonly an intermediate page, not a direct file URL.
        candidate = payload.get("url") or payload.get("download_url")
        if isinstance(candidate, str):
            candidate = candidate.replace("\\/", "/").strip()
            candidate = urljoin(page_url, candidate)
            if candidate.startswith(("https://", "http://")):
                checked = _probe_direct_without_session(candidate)
                if checked:
                    return checked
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


def _cloud_fallback(session, file_url, html, key, progress=None, diagnostics=None):
    """Fallback for pages that expose a Fast Cloud/Cloud action."""
    cloud_url = _cloud_link(html, file_url)
    if not cloud_url:
        if diagnostics is not None:
            diagnostics.append("No Fast Cloud button was found on the GDFlix file page.")
        return None
    try:
        if progress:
            progress("Opening the Fast Cloud page…")
        page = session.get(
            cloud_url,
            headers={**_HEADERS, "Referer": file_url},
            timeout=45,
            allow_redirects=True,
        )
        if page.status_code >= 400:
            if diagnostics is not None:
                diagnostics.append(f"Fast Cloud page returned HTTP {page.status_code}.")
            return None
        cloud_key = _page_key(page.text, page.url) or key
        host = urlparse(page.url).hostname
        if not host or not cloud_key:
            if diagnostics is not None:
                diagnostics.append("Fast Cloud page did not contain a usable download key.")
            return None
        if progress:
            progress("Requesting a Fast Cloud preparation task…")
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
        if response.status_code >= 400 or payload.get("error") or not isinstance(task, str) or not task:
            reason = payload.get("error") or payload.get("message") or f"HTTP {response.status_code}; no task URL"
            if diagnostics is not None:
                diagnostics.append(f"Fast Cloud task request failed: {str(reason)[:180]}")
            return None
        if progress:
            progress("Fast Cloud task created. Waiting for its result…")
        task_url = urljoin(page.url, task)
        poll_url = task_url + ("&" if "?" in task_url else "?") + "xhr=1"
        deadline = __import__("time").monotonic() + 240
        redirect = None
        last_state = None
        poll_count = 0
        last_http = None
        last_error = None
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
                poll_count += 1
                last_http = status.status_code
                state = _response_json(status)
                redirect = state.get("redirect")
                if redirect:
                    break
                if state.get("error"):
                    last_error = str(state.get("error"))[:180]
                    if diagnostics is not None:
                        diagnostics.append(f"Fast Cloud task reported an error: {last_error}")
                    return None
                state_text = str(state.get("percent") or state.get("status") or "waiting")
                if progress and state_text != last_state:
                    progress(f"Fast Cloud is preparing the download ({state_text})…")
                    last_state = state_text
            except Exception as exc:
                last_error = type(exc).__name__
                if diagnostics is not None:
                    diagnostics.append(f"Fast Cloud poll request failed: {last_error}")
            __import__("time").sleep(5)
        if not redirect:
            detail = f"Fast Cloud timed out after {poll_count} polls (last HTTP {last_http or 'unknown'})."
            if last_error:
                detail += f" Last poll issue: {last_error}."
            if diagnostics is not None:
                diagnostics.append(detail)
            log.warning("%s", detail)
            return None
        if progress:
            progress("Fast Cloud is ready. Opening its result page…")
        result_page = session.get(
            urljoin(page.url, redirect),
            headers={**_HEADERS, "Referer": task_url},
            timeout=45,
            allow_redirects=True,
        )
        if result_page.status_code >= 400:
            if diagnostics is not None:
                diagnostics.append(f"Fast Cloud result page returned HTTP {result_page.status_code}.")
            return None
        if progress:
            progress("Inspecting the Fast Cloud result for a public file URL…")
        # The cloud page's actual download buttons point to file hosts.
        direct = _cloud_result_direct(session, result_page, task_url, progress)
        if direct:
            return direct

        result_key = _page_key(result_page.text, result_page.url) or cloud_key
        minted = _mint(session, result_page.url, result_page.text, result_key, ("quick", "instant"))
        if minted:
            return minted
        if diagnostics is not None:
            diagnostics.append("Fast Cloud completed, but its result did not expose an anonymous direct-file URL.")
    except Exception as exc:
        detail = f"Fast Cloud resolver raised {type(exc).__name__}."
        log.exception("GDFlix Fast Cloud resolver failed")
        if diagnostics is not None:
            diagnostics.append(detail)
    return None


def _pixeldrain_urls(value):
    """Normalize PixelDrain share/API links to provider and direct-file URLs."""
    raw = unquote(unquote(str(value or "").strip()))
    # GDFlix sometimes nests the provider URL in a redirect query parameter.
    embedded = re.search(
        r"""https?://(?:www\.)?(?:pixeldrain\.com|pixeldrain\.net|pixeldrain\.nl|pixeldrain\.biz|pixeldrain\.tech|pixeldrain\.dev|pixeldra\.in)/[^\s"'<>]+""",
        raw, re.I,
    )
    if embedded:
        raw = embedded.group(0).rstrip(".,);]")

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    valid_hosts = {
        "pixeldrain.com", "pixeldrain.net", "pixeldrain.nl",
        "pixeldrain.biz", "pixeldrain.tech", "pixeldrain.dev",
        "pixeldra.in",
    }
    if host not in valid_hosts:
        return None

    path = parsed.path.rstrip("/")
    file_match = re.search(
        r"/(?:api/)?(?:file|u|d)/([A-Za-z0-9_-]+)(?:/|$)", path, re.I
    )
    list_match = re.search(
        r"/(?:api/)?(?:list|l)/([A-Za-z0-9_-]+)(?:/zip)?(?:/|$)", path, re.I
    )
    if file_match:
        file_id = file_match.group(1)
        return {
            "share": f"https://pixeldrain.com/u/{file_id}",
            "direct": f"https://pixeldrain.com/api/file/{file_id}?download",
        }
    if list_match:
        list_id = list_match.group(1)
        return {
            "share": f"https://pixeldrain.com/l/{list_id}",
            "direct": f"https://pixeldrain.com/api/list/{list_id}/zip",
        }

    query = parse_qs(parsed.query)
    for name in ("file_id", "id", "file"):
        values = query.get(name) or []
        if values and re.fullmatch(r"[A-Za-z0-9_-]+", str(values[0])):
            file_id = str(values[0])
            return {
                "share": f"https://pixeldrain.com/u/{file_id}",
                "direct": f"https://pixeldrain.com/api/file/{file_id}?download",
            }
    return None


def _alternate_provider_directs(session, html, page_url, progress=None):
    """Try public PixelDrain, GoFile and Telegram routes exposed by GDFlix.

    PixelDrain share/API routes are normalized for TorBox's native hoster.
    Public Telegram message links are passed to TorBox's Telegram resolver.
    Login-only routes are reported as session-dependent.
    """
    candidates, diagnostics, seen = [], [], set()
    anchors = _Anchors()
    frames = _Frames()
    try:
        anchors.feed(html or "")
        frames.feed(html or "")
    except Exception:
        pass

    links = []
    for item in anchors.items:
        links.append((item.get("label", ""), item["attrs"].get("href", "")))
    links.extend(("Embedded mirror", src) for src in frames.items)

    # GDFlix occasionally places provider URLs in inline JavaScript or
    # JSON-encoded attributes instead of normal anchor hrefs.
    for variant in (
        html or "",
        (html or "").replace(r"\\/", "/"),
        unquote(html or ""),
        unquote(unquote(html or "")),
    ):
        for match in re.findall(
            r"""https?://[^\\s"'<>]*(?:gofile\\.io|pixeldrain\\.com|pixeldrain\\.net|pixeldrain\\.nl|pixeldrain\\.biz|pixeldrain\\.tech|pixeldrain\\.dev|pixeldra\\.in)[^\\s"'<>]*""",
            variant, re.I,
        ):
            links.append(("Embedded provider URL", match.rstrip(".,);]}")))

    for label, href in links:
        href = (href or "").strip()
        if not href or href.startswith(("javascript:", "#")):
            continue
        absolute = urljoin(page_url, href)
        parsed = urlparse(absolute)
        host = (parsed.hostname or "").lower()
        probe_text = f"{label} {absolute}".lower()

        if "login" in probe_text and ("download" in probe_text or "gdflix" in host):
            diagnostics.append("Login to DL requires a GDFlix browser/account session; it is not an anonymous direct URL.")
            if progress:
                progress("Login to DL needs a GDFlix browser session; checking the public mirrors instead.")
            continue

        if "telegram" in probe_text or host in ("t.me", "telegram.me") or host.endswith(".t.me"):
            # TorBox's WebDL supports public Telegram message links. They are
            # not raw file URLs, so let TorBox's own Telegram resolver handle them.
            message_path = parsed.path.strip("/")
            if re.fullmatch(r"(?:s/)?[A-Za-z0-9_]+/\d+", message_path) or re.fullmatch(r"c/\d+/\d+", message_path):
                if absolute not in seen:
                    seen.add(absolute)
                    candidates.append({"method": "Telegram File", "url": absolute})
                    if progress:
                        progress("Found a Telegram message link; checking TorBox's Telegram support…")
            else:
                diagnostics.append("Telegram button did not contain a public message link with a message ID.")
            continue

        if "pixeldrain" in probe_text or any(
            host == domain or host.endswith("." + domain)
            for domain in ("pixeldrain.com", "pixeldrain.net", "pixeldrain.nl",
                           "pixeldrain.biz", "pixeldrain.tech", "pixeldrain.dev", "pixeldra.in")
        ):
            normalized = _pixeldrain_urls(absolute)
            if not normalized and is_gdflix_url(absolute):
                # Only follow a same-provider GDFlix wrapper; do not let a
                # third-party page direct the bot's server to arbitrary hosts.
                try:
                    mirror_response = session.get(
                        absolute, headers={**_HEADERS, "Referer": page_url},
                        timeout=30, allow_redirects=True, stream=True,
                    )
                    try:
                        normalized = (
                            _pixeldrain_urls(str(mirror_response.url))
                            or _pixeldrain_urls(mirror_response.text or "")
                        )
                    finally:
                        mirror_response.close()
                except Exception:
                    normalized = None
            if not normalized:
                safe_path = urlparse(absolute).path[:120]
                diagnostics.append(
                    f"PixelDrain mirror URL format was not recognized (path: {safe_path or '/'})."
                )
                continue

            # Keep the standard share link as a candidate for TorBox's own
            # PixelDrain integration, even if anonymous hotlink probing is blocked.
            for candidate_url, method in (
                (normalized["share"], "PixelDrain"),
                (normalized["direct"], "PixelDrain direct API"),
            ):
                if candidate_url not in seen:
                    seen.add(candidate_url)
                    candidates.append({"method": method, "url": candidate_url})
            if progress:
                progress("PixelDrain link recognized; checking its direct API endpoint…")
            direct = _probe_direct_without_session(normalized["direct"], progress)
            if not direct:
                diagnostics.append(
                    "PixelDrain direct endpoint did not allow anonymous probing; TorBox's native PixelDrain resolver will still be tried."
                )
            continue

        if "gofile" in probe_text or host.endswith("gofile.io"):
            # Keep the share page as a candidate for TorBox's native GoFile
            # resolver. Our anonymous probe may fail even when TorBox can fetch it.
            if host == "gofile.io" or host.endswith(".gofile.io"):
                if absolute not in seen:
                    seen.add(absolute)
                    candidates.append({"method": "GoFile share", "url": absolute})
            if progress:
                progress("Checking the GoFile mirror and its direct download route…")
            try:
                mirror_page = session.get(
                    absolute, headers={**_HEADERS, "Referer": page_url},
                    timeout=40, allow_redirects=True,
                )
                if mirror_page.status_code >= 400:
                    diagnostics.append(f"GoFile mirror page returned HTTP {mirror_page.status_code}.")
                    continue

                direct_matches = re.findall(
                    r"""https?://[A-Za-z0-9.-]*gofile\.io/download/web/[A-Za-z0-9-]+/[^"'\s<>]+""",
                    mirror_page.text or "", re.I,
                )
                provider_anchors = _Anchors()
                provider_anchors.feed(mirror_page.text or "")
                gofile_pages = []
                for item in provider_anchors.items:
                    candidate = urljoin(str(mirror_page.url), item["attrs"].get("href", ""))
                    if re.search(r"gofile\.io/download/web/", candidate, re.I):
                        direct_matches.append(candidate)
                    elif re.search(r"(?:www\.)?gofile\.io/d/", candidate, re.I):
                        gofile_pages.append(candidate)

                # GDFlix sometimes sends the GoFile button through a mirror
                # aggregator first; follow its GoFile share page as well.
                for gofile_page_url in gofile_pages[:4]:
                    try:
                        gofile_page = session.get(
                            gofile_page_url, headers={**_HEADERS, "Referer": str(mirror_page.url)},
                            timeout=30, allow_redirects=True,
                        )
                        if gofile_page.status_code < 400:
                            direct_matches.extend(re.findall(
                                r"""https?://[A-Za-z0-9.-]*gofile\.io/download/web/[A-Za-z0-9-]+/[^"'\s<>]+""",
                                gofile_page.text or "", re.I,
                            ))
                    except Exception:
                        continue

                for candidate in direct_matches:
                    candidate = candidate.rstrip(".,);]")
                    if candidate in seen:
                        continue
                    seen.add(candidate)
                    direct = _probe_direct_without_session(candidate, progress)
                    if direct:
                        candidates.append({"method": "GoFile", "url": direct})
                        break
                    # Keep a genuine GoFile direct endpoint for TorBox to test
                    # even if this VPS cannot probe it anonymously.
                    candidate_host = (urlparse(candidate).hostname or "").lower()
                    if (candidate_host == "gofile.io" or candidate_host.endswith(".gofile.io")) and candidate not in seen:
                        seen.add(candidate)
                        candidates.append({"method": "GoFile direct", "url": candidate})
                else:
                    diagnostics.append(
                        "GoFile mirror did not expose an anonymous direct URL. Its download server may require an accountToken cookie, which TorBox WebDL cannot send."
                    )
            except Exception as exc:
                diagnostics.append(f"GoFile mirror check failed ({type(exc).__name__}).")
            continue

    # Stable de-duplication while preserving GDFlix page order.
    unique, found = [], set()
    for item in candidates:
        if item["url"] not in found:
            found.add(item["url"])
            unique.append(item)
    return unique, diagnostics


def _resolve_sync(url, progress=None, all_candidates=False):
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
        page_url, html = str(response.url), response.text or ""
        if progress:
            progress("GDFlix file page opened. Checking available download buttons…")
        key = _page_key(html, url) or _page_key(html, page_url)
        if not key:
            lower = html.lower()
            if "no longer available" in lower or "file has been deleted" in lower:
                raise GDFlixError("This GDFlix file is unavailable or has been deleted.")
            if "cf-chl-" in lower or ("cloudflare" in lower and "challenge" in lower):
                raise GDFlixError("GDFlix blocked the server request with a browser challenge.")
            raise GDFlixError("Could not find the GDFlix download key on the file page.")

        buttons = _button_links(html, page_url)
        # Prefer the dedicated Instant/Quick button. Do not mistake the cloud
        # button for a direct file URL when the page combines the two labels.
        instant_buttons = [
            href for label, href in buttons
            if re.search(r"instant", label, re.I)
            and "/cloud/" not in href.lower()
        ]
        quick_buttons = [
            href for label, href in buttons
            if re.search(r"quick", label, re.I)
            and "/cloud/" not in href.lower()
        ]
        cloud = _cloud_link(html, page_url)

        candidates = []
        diagnostics = []
        for instant_url in instant_buttons + quick_buttons:
            if progress:
                progress("Following the GDFlix Quick/Instant DL button…")
            try:
                direct = _instant_direct(session, instant_url, page_url, progress)
            except Exception as exc:
                diagnostics.append(f"Quick/Instant DL failed ({type(exc).__name__}).")
                direct = None
            if direct:
                candidates.append({"method": "Quick/Instant DL", "url": direct})
                if not all_candidates:
                    return direct

        if progress:
            progress("Checking Fast Cloud as another download route…")
        if cloud:
            direct = _cloud_fallback(session, page_url, html, key, progress, diagnostics)
            if direct:
                candidates.append({"method": "Fast Cloud", "url": direct})
                if not all_candidates:
                    return direct
        else:
            diagnostics.append("No Fast Cloud button was found on the GDFlix file page.")

        # Keep the POST-based path as a compatibility fallback, but only accept
        # an URL that a fresh client can download without GDFlix cookies/referer.
        direct = _mint(session, page_url, html, key)
        if direct:
            candidates.append({"method": "GDFlix API mint", "url": direct})
            if not all_candidates:
                return direct

        if progress:
            progress("Checking PixelDrain and GoFile mirrors…")
        alternates, alternate_diagnostics = _alternate_provider_directs(
            session, html, page_url, progress
        )
        candidates.extend(alternates)
        diagnostics.extend(alternate_diagnostics)

        # Stable de-duplication. Preserve the first method that found each URL.
        unique, found = [], set()
        for item in candidates:
            if item["url"] not in found:
                found.add(item["url"])
                unique.append(item)
        if unique:
            if all_candidates:
                return {"candidates": unique, "diagnostics": list(dict.fromkeys(diagnostics))}
            return unique[0]["url"]

        detail = " ".join(diagnostics)
        log.warning("GDFlix extraction failed for %s: %s", urlparse(page_url).hostname, detail or "no direct URL")
        message = (
            "GDFlix did not provide a public direct-file URL. "
            "TorBox cannot use an intermediate page or a browser-session-only link."
        )
        if detail:
            message += f" Diagnostic: {detail}"
        raise GDFlixError(message)
    except GDFlixError:
        raise
    except Exception as exc:
        raise GDFlixError(f"GDFlix resolution failed ({type(exc).__name__}).") from None
    finally:
        session.close()


async def resolve(url, progress=None):
    """Resolve the first public direct-file URL without blocking the bot."""
    loop = asyncio.get_running_loop()
    notify = _progress_bridge(loop, progress)
    return await asyncio.to_thread(_resolve_sync, url, notify)


async def resolve_candidates(url, progress=None):
    """Return public direct-file routes plus diagnostics for skipped mirrors."""
    loop = asyncio.get_running_loop()
    notify = _progress_bridge(loop, progress)
    return await asyncio.to_thread(_resolve_sync, url, notify, True)
