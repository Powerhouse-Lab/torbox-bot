"""Three ways to get a TorBox file into Google Drive. Each returns the new Drive file id."""

import asyncio
import json
import os
from re import search
from time import time

import drive
import torbox

METHODS = ("torbox", "rclone", "builtin")


async def via_builtin(job, progress):
    url = await torbox.link(job["key"], job["kind"], job["item_id"], job["file_id"])
    return await drive.stream_upload(
        job["token_file"], url, job["name"], job["size"], job["folder"], progress
    )


async def via_torbox(job, progress):
    """TorBox uploads from its own servers, so this server moves no data."""
    key = job["key"]
    token = (await asyncio.to_thread(drive.credentials, job["token_file"])).token
    before = {j.get("id") for j in await torbox.api(key, "GET", "integration/jobs") or []}
    await torbox.api(key, "POST", "integration/googledrive", json={
        "id": job["item_id"], "file_id": job["file_id"], "zip": False,
        "type": torbox.KINDS[job["kind"]][5], "google_token": token,
    })
    started = moved = time()
    while time() - started < 6 * 3600:
        await asyncio.sleep(5)
        for j in await torbox.api(key, "GET", "integration/jobs") or []:
            if j.get("id") in before or j.get("hash") != job["hash"]:
                continue
            if j.get("file_id") not in (None, job["file_id"]):
                continue
            if j.get("status") == "failed":
                raise RuntimeError(f"TorBox: {j.get('detail')}")
            done = float(j.get("progress") or 0)
            done = done / 100 if done > 1 else done
            if done or j.get("status") == "uploading":
                moved = time()
            if done:
                await progress(int(done * job["size"]))
            if j.get("status") == "completed":
                found = search(
                    r"(?:/file/d/|[?&]id=)([A-Za-z0-9_-]{10,})", str(j.get("download_url"))
                )
                if not found:
                    raise RuntimeError("TorBox gave no Drive file id")
                if job["folder"]:
                    await asyncio.to_thread(
                        drive.move, job["token_file"], found.group(1), job["folder"]
                    )
                return found.group(1)
        if time() - moved > 900:
            break
    raise RuntimeError("TorBox upload did not progress")


def _rclone_env(job):
    with open(job["token_file"]) as f:
        info = json.load(f)
    creds = drive.credentials(job["token_file"])
    token = {
        "access_token": creds.token, "token_type": "Bearer",
        "refresh_token": info["refresh_token"],
        "expiry": creds.expiry.isoformat() + "Z",
    }
    env = {
        **os.environ,
        "RCLONE_CONFIG_GD_TYPE": "drive",
        "RCLONE_CONFIG_GD_CLIENT_ID": info["client_id"],
        "RCLONE_CONFIG_GD_CLIENT_SECRET": info["client_secret"],
        "RCLONE_CONFIG_GD_TOKEN": json.dumps(token),
    }
    if job["folder"]:
        env["RCLONE_CONFIG_GD_ROOT_FOLDER_ID"] = job["folder"]
    return env


async def _rclone(env, *args):
    proc = await asyncio.create_subprocess_exec(
        "rclone", *args, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
    return proc.returncode, out


async def _copy(env, url, target, size_, progress):
    """rclone copyurl, reporting the percentage it prints."""
    proc = await asyncio.create_subprocess_exec(
        "rclone", "copyurl", url, target, "--drive-chunk-size", "64M",
        "--multi-thread-streams", "4", "-v", "--stats", "3s", "--stats-one-line",
        env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async for line in proc.stderr:  # never log these lines: they can hold the URL
            found = search(r"(\d+)%,", line.decode(errors="ignore"))
            if found:
                await progress(size_ * int(found.group(1)) // 100)
        return await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()


async def via_rclone(job, progress):
    url = await torbox.link(job["key"], job["kind"], job["item_id"], job["file_id"])
    env = await asyncio.to_thread(_rclone_env, job)
    name = job["name"].replace("/", "_")
    code, _ = await _rclone(env, "lsjson", "--stat", f"gd:{name}")
    if code == 0:  # never overwrite a file that is already there
        name = f"{int(time())} {name}"
    code = await _copy(env, url, f"gd:{name}", job["size"], progress)
    if code:
        raise RuntimeError(f"rclone failed (code {code})")
    code, out = await _rclone(env, "lsjson", "--stat", f"gd:{name}")
    if code:
        raise RuntimeError("rclone uploaded, but the file id is unknown")
    return json.loads(out)["ID"]


async def upload(job, progress, first, started=lambda method: None):
    """Try the preferred method, then the others."""
    order = [first] + [m for m in ("torbox", "rclone", "builtin") if m != first]
    errors = []
    for method in order:
        started(method)
        try:
            return await globals()[f"via_{method}"](job, progress), method
        except Exception as e:
            errors.append(f"{method}: {type(e).__name__ if method == 'builtin' else e}")
    raise RuntimeError("; ".join(errors))
