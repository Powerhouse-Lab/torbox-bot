"""Google Drive. Tokens are JSON, never pickle: loading a user's pickle can run code."""

import asyncio
import json
from os import path
from re import search

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from store import DATA

TOKEN_URI = "https://oauth2.googleapis.com/token"


def token_path(uid, admin):
    own = f"{DATA}/tokens/{uid}.json"
    if path.exists(own):
        return own
    if admin and path.exists(f"{DATA}/token.json"):
        return f"{DATA}/token.json"
    return None


def clean_token(raw):
    """Keep only the fields needed. The token URL is fixed, not taken from the file."""
    info = json.loads(raw)
    return json.dumps({k: str(info[k]) for k in ("refresh_token", "client_id", "client_secret")})


def credentials(file):
    with open(file) as f:
        info = json.load(f)
    creds = Credentials(
        None, refresh_token=info["refresh_token"], client_id=info["client_id"],
        client_secret=info["client_secret"], token_uri=TOKEN_URI,
    )
    creds.refresh(Request())
    return creds


def _service(file):
    return build("drive", "v3", credentials=credentials(file), cache_discovery=False)


def folder_id(value):
    """Accept a folder ID, a folder link, or a value wrapped in quotes."""
    value = value.strip().strip("\"'")
    found = search(r"(?:folders/|[?&]id=)([A-Za-z0-9_-]+)", value)
    return found.group(1) if found else value


def check(file, folder):
    drive = _service(file)
    user = drive.about().get(fields="user").execute()["user"]["emailAddress"]
    if not folder:
        return f"Drive works: {user}, uploads go to My Drive"
    info = drive.files().get(
        fileId=folder, fields="name,capabilities(canAddChildren)", supportsAllDrives=True
    ).execute()
    if not info["capabilities"]["canAddChildren"]:
        raise RuntimeError(f"{user} cannot add files to folder {info['name']}")
    return f"Drive works: {user}, folder {info['name']}"


def move(file, file_id, folder):
    files = _service(file).files()
    old = files.get(fileId=file_id, fields="parents", supportsAllDrives=True).execute()
    files.update(
        fileId=file_id, addParents=folder, removeParents=",".join(old.get("parents", [])),
        supportsAllDrives=True,
    ).execute()


def make_public(file, file_id):
    """Anyone with the link can view."""
    _service(file).permissions().create(
        fileId=file_id, body={"role": "reader", "type": "anyone"}, supportsAllDrives=True
    ).execute()


def make_folder(file, name, parent):
    body = {"name": str(name), "mimeType": "application/vnd.google-apps.folder"}
    if parent:
        body["parents"] = [parent]
    files = _service(file).files()
    return files.create(body=body, fields="id", supportsAllDrives=True).execute()["id"]


def reason(res):
    try:
        return f"{res.status_code}: {res.json()['error']['message']}"
    except (ValueError, KeyError, TypeError):
        return str(res.status_code)


def free_space(file):
    """Free bytes, or None when the account has no limit."""
    quota = _service(file).about().get(fields="storageQuota").execute()["storageQuota"]
    if "limit" not in quota:
        return None
    return int(quota["limit"]) - int(quota.get("usage", 0))


def delete(file, file_id):
    try:
        _service(file).files().delete(fileId=file_id, supportsAllDrives=True).execute()
    except HttpError as e:
        if e.resp.status != 404:
            raise


CHUNK = 16 * 1024 * 1024  # held in memory, must be a multiple of 256 KiB
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


async def stream_upload(token_file, url, name, size, folder, progress):
    """Copy url into Drive with a resumable upload. Returns the new file id."""
    creds = await asyncio.to_thread(credentials, token_file)

    async def auth():
        if not creds.valid:
            await asyncio.to_thread(creds.refresh, Request())
        return {"Authorization": f"Bearer {creds.token}"}

    async with httpx.AsyncClient(timeout=300) as client:
        body = {"name": name, **({"parents": [folder]} if folder else {})}
        res = await client.post(
            UPLOAD, params={"uploadType": "resumable", "supportsAllDrives": "true"},
            headers={**await auth(), "X-Upload-Content-Length": str(size)}, json=body,
        )
        if res.status_code != 200:
            raise RuntimeError(f"Drive refused the upload ({reason(res)})")
        session = res.headers["Location"]
        sent, buffer = 0, bytearray()

        async def put(data):
            span = f"{sent}-{sent + len(data) - 1}" if data else "*"
            res = await client.put(
                session, content=bytes(data),
                headers={**await auth(), "Content-Range": f"bytes {span}/{size}"},
            )
            if res.status_code in (200, 201):
                return size, res.json()["id"]
            if res.status_code != 308:
                raise RuntimeError(f"Drive upload error ({reason(res)})")
            got = res.headers.get("Range")
            return int(got.split("-")[1]) + 1 if got else 0, None

        async with client.stream("GET", url, follow_redirects=True) as source:
            if source.status_code != 200:
                raise RuntimeError(f"TorBox download error ({source.status_code})")
            async for piece in source.aiter_bytes(1024 * 1024):
                buffer += piece
                while len(buffer) >= CHUNK and sent + CHUNK < size:
                    accepted, _ = await put(buffer[:CHUNK])
                    if accepted <= sent:
                        raise RuntimeError("Drive upload stalled")
                    del buffer[: accepted - sent]
                    sent = accepted
                    await progress(sent)
        if sent + len(buffer) != size:
            raise RuntimeError("Download ended early")
        while True:
            accepted, file_id = await put(buffer)
            if file_id:
                return file_id
            if accepted <= sent:
                raise RuntimeError("Drive upload stalled")
            del buffer[: accepted - sent]
            sent = accepted
