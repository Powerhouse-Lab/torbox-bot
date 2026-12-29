from base64 import b32decode
from hashlib import md5
from re import search
from urllib.parse import urlparse

import httpx

BASE = "https://api.torbox.app/v1/api"
# kind: (path, label, id name in requestdl, control path, id name in control, upload type)
KINDS = {
    "t": ("torrents", "Torrent", "torrent_id", "torrents/controltorrent", "torrent_id", "torrent"),
    "u": ("usenet", "Usenet", "usenet_id", "usenet/controlusenetdownload", "usenet_id", "usenet"),
    "w": ("webdl", "Web", "web_id", "webdl/controlwebdownload", "webdl_id", "webdownload"),
}
CREATE = {"t": "torrents/createtorrent", "u": "usenet/createusenetdownload", "w": "webdl/createwebdownload"}


class TorBoxError(Exception):
    pass


_shared = None


def _client():
    global _shared
    if _shared is None or _shared.is_closed:
        _shared = httpx.AsyncClient(timeout=60)
    return _shared


async def api(key, method, path, **kwargs):
    try:
        res = await _client().request(
            method, f"{BASE}/{path}", headers={"Authorization": f"Bearer {key}"}, **kwargs
        )
        body = res.json()
    except (httpx.HTTPError, ValueError) as e:
        # the exception text can hold a URL with the key, so only its type is shown
        raise TorBoxError(f"TorBox request failed ({type(e).__name__})") from None
    if res.status_code >= 400 or not body.get("success"):
        raise TorBoxError(f"TorBox: {body.get('detail') or body.get('error') or res.status_code}")
    return body.get("data")


async def items(key, kind):
    data = await api(key, "GET", f"{KINDS[kind][0]}/mylist", params={"bypass_cache": "true"})
    return data if isinstance(data, list) else [data] if data else []


async def item(key, kind, item_id):
    try:
        data = await api(
            key, "GET", f"{KINDS[kind][0]}/mylist",
            params={"bypass_cache": "true", "id": item_id},
        )
    except TorBoxError:
        data = await items(key, kind)
    found = data if isinstance(data, list) else [data] if data else []
    return next((i for i in found if int(i["id"]) == item_id), None)


def ready(it):
    return bool(it.get("files") and (it.get("download_finished") or it.get("download_present")))


async def link(key, kind, item_id, file_id=None):
    path, _, id_name, *_ = KINDS[kind]
    params = {"token": key, id_name: item_id}
    params.update({"zip_link": "true"} if file_id is None else {"file_id": file_id})
    return await api(key, "GET", f"{path}/requestdl", params=params)


async def control(key, kind, item_id, operation):
    _, _, _, path, id_name, _ = KINDS[kind]
    await api(key, "POST", path, json={id_name: item_id, "operation": operation})


def source_id(text):
    """A stable id for duplicate checks: the infohash of a magnet, else a hash of the link."""
    found = search(r"btih:([A-Za-z0-9]+)", text)
    if not found:
        return md5(text.encode()).hexdigest()
    value = found.group(1)
    if len(value) == 32:
        value = b32decode(value.upper()).hex()
    return value.lower()


async def add(key, kind, field, value):
    # TorBox WebDL links use x-www-form-urlencoded. Torrent and Usenet
    # endpoints require multipart/form-data for both file and link/magnet fields.
    raw = value[1] if isinstance(value, tuple) else value
    if field == "file":
        request_data = {"files": {field: value}}
    elif kind in ("t", "u"):
        request_data = {"files": {field: (None, raw)}}
    else:
        request_data = {"data": {field: raw}}
    data = await api(key, "POST", CREATE[kind], **request_data) or {}
    item_id = (
        data.get("torrent_id") or data.get("usenetdownload_id")
        or data.get("webdownload_id") or data.get("id")
    )
    if not item_id:
        raise TorBoxError("TorBox gave no item id. It may be queued: check your TorBox dashboard.")
    return int(item_id)

async def hoster_list(key):
    """Fetch TorBox's current WebDL hoster allowlist once for a fallback run."""
    records = await api(key, "GET", "webdl/hosters")
    if isinstance(records, dict):
        records = records.get("hosters") or records.get("data") or []
    return records if isinstance(records, list) else []


def find_hoster(records, url):
    """Return the matching TorBox hoster record from a previously fetched list."""
    host = (urlparse(str(url)).hostname or "").lower().rstrip(".")
    if not host:
        return None
    for record in records:
        if not isinstance(record, dict):
            continue
        domains = record.get("domains") or []
        if isinstance(domains, str):
            domains = [domains]
        for domain in domains:
            domain = str(domain).lower().strip().lstrip(".").rstrip(".")
            if domain and (host == domain or host.endswith("." + domain)):
                return record
        pattern = record.get("regex")
        if pattern:
            patterns = pattern if isinstance(pattern, list) else [pattern]
            for expression in patterns:
                try:
                    if search(str(expression), host, flags=__import__("re").I):
                        return record
                except Exception:
                    continue
    return None


async def hoster_for(key, url):
    """Return the current TorBox hoster record matching a URL, if any."""
    return find_hoster(await hoster_list(key), url)
