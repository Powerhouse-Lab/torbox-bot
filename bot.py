import asyncio
import csv
import json
import logging
import re
from datetime import date, datetime, timezone
from html import escape
from io import BytesIO, StringIO
from os import chmod, environ
from pathlib import Path
from secrets import token_urlsafe
from re import search
from time import time
from urllib.parse import urlparse
from tempfile import TemporaryDirectory

import httpx
from pyrogram import Client, filters, idle
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Markup

import drive
import gdflix
import media
import mirror
import store
import tgvideo
import web
import torbox
import ytdlp_support

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# request URLs can contain the API key
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

OWNER = int(environ.get("OWNER_ID") or 0)
KEY = environ.get("TORBOX_API_KEY", "").strip()
FOLDER = drive.folder_id(environ.get("GDRIVE_ID", ""))
DAILY_LIMIT = int(environ.get("DAILY_LIMIT") or 0)
AUTO_MIRROR = environ.get("AUTO_MIRROR", "1") == "1"
TB_HOURS = float(environ.get("TORBOX_DELETE_HOURS") or 0)
GD_HOURS = float(environ.get("GDRIVE_DELETE_HOURS") or 0)
PAGE = 8
# address of this server, for example http://1.2.3.4:8080
PUBLIC_URL = environ.get("PUBLIC_URL", "").strip().rstrip("/")
LINK_HOURS = float(environ.get("LINK_HOURS") or 3)
METHOD = environ.get("MIRROR_METHOD", "auto").strip().lower()
progress_of = {}  # (uid, ref) -> current Drive mirror state
drive_status_messages = {}  # (uid, ref) -> (chat, message id)
drive_status_updated = {}  # (uid, ref) -> last status edit time
gdflix_route_choices = {}  # short-lived manual GoFile/PixelDrain selections
DRIVE_PUBLIC = environ.get("DRIVE_PUBLIC", "0") == "1"
CARD_HOURS = float(environ.get("CARD_DELETE_HOURS") or 0)
DAILY_GB = float(environ.get("DAILY_GB_LIMIT") or 0)
LOW_GB = float(environ.get("LOW_SPACE_GB") or 5)
running = {}  # transfer row number -> task, so it can be cancelled
pack_running = set()  # GDFlix pack callback ids currently being processed
cdn_cache = {}  # code -> (TorBox url, time fetched)
VIDEO = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".wmv", ".flv")

picked = {}  # (uid, ref) -> file ids chosen in the file picker
app = None


# ---------- users and access ----------
def role(uid):
    if uid == OWNER:
        return "owner"
    row = store.user(uid)
    return row["role"] if row else None


def admin(uid):
    return role(uid) in ("owner", "sudo")


def allowed(uid, chat):
    return bool(role(uid) or role(chat))


def account(uid):
    row = store.user(uid)
    return uid if row and row["key"] else 0


def key_of(acc):
    key = store.user(acc)["key"] if acc else KEY
    if not key:
        raise ValueError("No TorBox API key set")
    return key


def owned(uid, ref):
    acc = account(uid)
    if acc or admin(uid):
        return True
    return bool(store.one("SELECT 1 FROM items WHERE account=0 AND ref=? AND uid=?", ref, uid))


def parse(uid, ref):
    found = search(r"^([tuw]):(\d+)$", ref)
    if not found:
        raise ValueError("Bad item id")
    if not owned(uid, ref):
        raise ValueError("That item is not yours")
    return found.group(1), int(found.group(2))


def size(num):
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.2f} TB"


async def say(chat, text, buttons=None):
    for key in [KEY] + [r["key"] for r in store.all_("SELECT key FROM users")]:
        if key:
            text = text.replace(key, "***")
    return await app.send_message(
        chat, text, reply_markup=buttons, disable_web_page_preview=True
    )


def short(name, length=40):
    """Cut the middle, so the start and the extension stay visible."""
    name = str(name)
    if len(name) <= length:
        return name
    head = length * 2 // 3
    return f"{name[:head]}…{name[-(length - head - 1):]}"


def bar(fraction):
    value = float(fraction or 0)
    if value > 1:
        value /= 100
    done = int(max(0, min(value, 1)) * 10)
    return "▰" * done + "▱" * (10 - done) + f" {done * 10}%"


def eta_label(seconds):
    try:
        seconds = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        return "unknown"
    if not seconds:
        return "unknown"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def download_status_text(item, name=None):
    """Show TorBox state, percentage, byte counts, speed and ETA."""
    progress = float(item.get("progress") or 0)
    if progress > 1:
        progress /= 100
    total = int(item.get("size") or 0)
    try:
        done = int(item.get("downloaded_bytes") or item.get("downloaded") or total * progress)
    except (TypeError, ValueError):
        done = int(total * progress)
    speed = int(item.get("download_speed") or 0)
    eta = item.get("eta")
    state = str(item.get("download_state") or (
        "completed" if item.get("download_finished") or item.get("download_present") else "queued"
    ))
    title = escape(short(name or item.get("name") or "Download", 100))
    percent = max(0, min(100, int(progress * 100)))
    lines = [
        f"⬇️ <b>{title}</b>",
        f"<code>{escape(state)}</code>",
        f"{bar(progress)} · <b>{percent}%</b>",
    ]
    if total:
        lines.append(f"📦 <code>{size(done)} / {size(total)}</code>")
    lines.append(f"⚡ Speed: <code>{size(speed)}/s</code>" if speed else "⚡ Speed: <code>waiting for speed data</code>")
    lines.append(f"⏳ ETA: <code>{eta_label(eta)}</code>")
    return "\n".join(lines)


async def say_lines(chat, lines):
    chunk = ""
    for line in lines:
        if chunk and len(chunk) + len(line) > 3800:
            await say(chat, chunk)
            chunk = ""
        chunk += line + "\n"
    await say(chat, chunk or "Nothing to show.")


# ---------- adding ----------
async def find_duplicate(acc, src):
    """An item already added for the same link that is still on TorBox."""
    for row in store.all_("SELECT DISTINCT ref FROM items WHERE account=? AND src=?", acc, src):
        kind, item_id = row["ref"].split(":")
        if await torbox.item(key_of(acc), kind, int(item_id)):
            return row["ref"]
        store.run("DELETE FROM items WHERE account=? AND ref=?", acc, row["ref"])


async def add_item(uid, chat, kind, field, value, src, mirror, live=None):
    acc, key = account(uid), key_of(account(uid))
    ref = await find_duplicate(acc, src)
    if not ref:
        if not acc and not admin(uid) and DAILY_LIMIT and store.used_today(uid) >= DAILY_LIMIT:
            raise ValueError(f"Daily limit reached ({DAILY_LIMIT})")
        if limited(uid) and used_bytes(uid) >= DAILY_GB * 1024**3:
            raise ValueError(f"Daily size limit reached ({DAILY_GB:g} GB)")
        before = set()
        if not acc and not admin(uid):
            before = {int(i["id"]) for i in await torbox.items(key, kind)}
        item_id = await torbox.add(key, kind, field, value)
        ref = f"{kind}:{item_id}"
        # don't let a user take over something added outside this bot
        known = store.one("SELECT 1 FROM items WHERE account=? AND ref=?", acc, ref)
        if item_id in before and not known and not acc and not admin(uid):
            raise ValueError("Already in the shared account. Ask the owner.")
        store.count_use(uid)
    it = None
    for attempt in range(2):  # cached items are ready within seconds
        it = await torbox.item(key, kind, int(ref.split(":")[1]))
        if it and torbox.ready(it):
            break
        if attempt < 1:
            await asyncio.sleep(1)
    cached = bool(it and torbox.ready(it))
    store.run(
        "INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?)",
        acc, ref, uid, chat, src, time(), int(not cached), int(mirror),
    )
    msg_id = None
    if live:
        msg_id = live[0]
        live[1].append(True)
    if cached:
        await deliver(uid, chat, ref, it, mirror, msg_id)
        return
    if not msg_id:
        msg_id = (await say(chat, "⏳")).id
    await edit(chat, msg_id, download_status_text(it or {}, it.get("name") if it else None))
    store.run("INSERT OR REPLACE INTO notices VALUES(?,?,?)", chat, ref, msg_id)


async def handle_input(message, uid, text, mirror, chat):
    began = time()
    notice = await say(chat, "🔎 <b>Checking your link…</b>")
    used = []

    async def report(status):
        await edit(chat, notice.id, status)

    try:
        await read_input(
            message, uid, text, mirror, chat, (notice.id, used), report
        )
    except Exception as exc:
        used.append(True)
        await edit(chat, notice.id, f"⚠️ <b>Could not process link</b>\n{escape(str(exc) or type(exc).__name__)}")
    finally:
        if not used:
            try:
                await notice.delete()
            except Exception as exc:
                log.info("delete notice: %s", type(exc).__name__)
        log.info("input handled in %.1fs", time() - began)


def fix_link(text):
    """SourceForge file pages become direct download links."""
    found = search(
        r"^https?://(?:www\.)?sourceforge\.net/projects/([^/?#]+)/files/([^?#]+)", text
    )
    if not found:
        return text
    project, file = found.group(1), found.group(2).rstrip("/")
    file = file.removesuffix("/download").rstrip("/")
    if file in ("", "latest"):  # "latest" is not a real path
        return text
    return f"https://downloads.sourceforge.net/project/{project}/{file}"


async def resolve_gdflix_for_torbox(uid, source_url, progress=None):
    """Return public GDFlix routes, with advertised TorBox hosts tried first.

    TorBox documents that its public hoster list is incomplete. Therefore an
    unlisted host must still be attempted; the create-web-download response is
    the final authority on whether TorBox accepts it.
    """
    resolution = await gdflix.resolve_candidates(source_url, progress=progress)
    candidates = resolution.get("candidates", []) if isinstance(resolution, dict) else []
    diagnostics = resolution.get("diagnostics", []) if isinstance(resolution, dict) else []
    if not candidates:
        detail = "; ".join(diagnostics[:4])
        raise gdflix.GDFlixError(
            "GDFlix did not expose a usable public route."
            + (f" Diagnostic: {detail}" if detail else "")
        )

    try:
        records = await torbox.hoster_list(key_of(account(uid)))
    except Exception as exc:
        log.warning("TorBox hoster list unavailable (%s); trying extracted routes anyway", type(exc).__name__)
        records = []

    listed, unlisted = [], []
    for candidate in candidates:
        host = (urlparse(candidate["url"]).hostname or "").lower()
        (listed if torbox.find_hoster(records, candidate["url"]) else unlisted).append(candidate)
    ordered = listed + unlisted
    if progress and unlisted:
        await progress(
            "Trying all extracted routes; TorBox's published hoster list is not exhaustive."
        )
    return ordered


async def add_gdflix_routes(uid, chat, candidates, source_url, mirror, live=None):
    """Try each extracted route with TorBox, including hosts absent from its list."""
    rejected = []
    for candidate in candidates:
        direct_url = candidate["url"]
        method = candidate["method"]
        host = (urlparse(direct_url).hostname or "unknown host").lower()
        try:
            await add_item(
                uid, chat, "w", "link", (None, direct_url),
                torbox.source_id(source_url), mirror, live,
            )
            log.info("TorBox accepted GDFlix route %s at %s", method, host)
            return direct_url
        except torbox.TorBoxError as exc:
            message = str(exc).lower()
            if "unsupported_site" not in message and "not supported" not in message:
                raise
            rejected.append(f"{method} ({host})")
            log.info("TorBox rejected GDFlix route %s at %s as unsupported", method, host)

    attempted = "; ".join(rejected[:8]) or "no routes"
    raise ValueError(
        "TorBox did not accept any extracted GDFlix route. "
        f"Attempted: {attempted}. The hoster list is only a guide; TorBox rejected these submissions."
    )


async def read_input(message, uid, text, mirror, chat, live=None, progress=None):
    original_text = text
    text = fix_link(text)

    async def update(status):
        if progress:
            await progress(status)
        elif live:
            await edit(chat, live[0], status)

    async def gd_progress(stage):
        await update(f"🌐 <b>GDFlix:</b> {escape(stage)}")

    if not message.document and gdflix.is_gdflix_url(text):
        clean_path = text.split("?", 1)[0].lower()
        if "/pack/" in clean_path:
            await update("📦 <b>Reading GDFlix pack contents…</b>")
            title, members = await gdflix.list_pack(text, progress=gd_progress)
            code = token_urlsafe(9)
            store.run(
                "INSERT OR REPLACE INTO gdflix_packs VALUES(?,?,?,?,?,?,?,?)",
                code, uid, chat, original_text, title,
                json.dumps(members, ensure_ascii=False), int(mirror), time() + 1800,
            )
            markup = Markup([
                [Btn(f"📄 Add {len(members)} files separately", callback_data=f"gp|{code}|files")],
                [Btn("📦 Add the whole pack as one ZIP", callback_data=f"gp|{code}|zip")],
                [Btn("✖ Cancel", callback_data=f"gp|{code}|cancel")],
            ])
            prompt = (
                f"📦 <b>GDFlix pack found</b>\n<b>{escape(title)}</b>\n"
                f"Files: <code>{len(members)}</code>\n\n"
                "Choose how to add this pack to TorBox:"
            )
            if live:
                live[1].append(True)
                await edit(chat, live[0], prompt, markup)
            else:
                await say(chat, prompt, markup)
            return

        await update("🌐 <b>Opening GDFlix file page…</b>")
        candidates = await resolve_gdflix_for_torbox(uid, text, progress=gd_progress)
        methods = {str(item.get("method") or "").lower() for item in candidates}
        now = time()
        for expired in [
            key for key, value in gdflix_route_choices.items()
            if value.get("expires", 0) <= now
        ]:
            gdflix_route_choices.pop(expired, None)
        code = token_urlsafe(7)
        gdflix_route_choices[code] = {
            "uid": uid, "chat": chat, "source": original_text,
            "mirror": mirror, "candidates": candidates,
            "expires": now + 1800,
        }
        rows = [[Btn("⚡ Auto (recommended)", callback_data=f"gf|{code}|auto")]]
        if any(name.startswith("gofile") for name in methods):
            rows.append([Btn("🌐 GoFile", callback_data=f"gf|{code}|gofile")])
        if any(name.startswith("pixeldrain") for name in methods):
            rows.append([Btn("📦 PixelDrain", callback_data=f"gf|{code}|pixeldrain")])
        if any(name.startswith("telegram") for name in methods):
            rows.append([Btn("📤 Telegram File", callback_data=f"gf|{code}|telegram")])
        prompt = (
            "✅ <b>GDFlix download routes found</b>\n"
            "Choose a mirror, or let the bot try the best route automatically."
        )
        if live:
            live[1].append(True)
            await edit(chat, live[0], prompt, Markup(rows))
        else:
            await say(chat, prompt, Markup(rows))
        return

    doc = message.document
    if doc:
        name = (doc.file_name or "").lower()
        if doc.file_size > 10 * 1024 * 1024:
            raise ValueError("File too large")
        data = (await message.download(in_memory=True)).getvalue()
        kind = "u" if name.endswith(".nzb") else "t"
        await add_item(uid, chat, kind, "file", (name, data), torbox.source_id(data.hex()), mirror, live)
        return

    await update("📨 <b>Sending link to TorBox…</b>")
    path = text.split("?")[0].lower()
    if text.startswith("magnet:?"):
        await add_item(uid, chat, "t", "magnet", (None, text), torbox.source_id(text), mirror, live)
    elif path.endswith(".torrent"):
        await update("⬇️ <b>Fetching torrent file…</b>")
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            res = await client.get(text)
            res.raise_for_status()
        await add_item(uid, chat, "t", "file", ("file.torrent", res.content), torbox.source_id(text), mirror, live)
    else:
        kind = "u" if path.endswith(".nzb") else "w"
        await add_item(uid, chat, kind, "link", (None, text), torbox.source_id(text), mirror, live)


async def process_gdflix_pack(uid, chat, code, mode, msg_id):
    row = store.one(
        "SELECT * FROM gdflix_packs WHERE code=? AND expires>?", code, time()
    )
    if not row or (row["uid"] != uid and not admin(uid)):
        raise ValueError("This GDFlix pack selection expired. Send the pack link again.")
    if code in pack_running:
        await edit(chat, msg_id, "⏳ <b>This pack is already being processed.</b>")
        return
    if mode == "cancel":
        store.run("DELETE FROM gdflix_packs WHERE code=?", code)
        await edit(chat, msg_id, "✖ GDFlix pack cancelled.")
        return
    if mode not in ("files", "zip"):
        raise ValueError("Unknown GDFlix pack option")

    pack_running.add(code)
    try:
        members = json.loads(row["members"] or "[]")
        title = row["title"] or "GDFlix Pack"
        mirror_too = bool(row["mirror"])
        total = len(members)
        if not total:
            raise ValueError("This GDFlix pack contains no files.")

        async def report(text):
            await edit(chat, msg_id, text)

        if mode == "files":
            added, failed = 0, []
            for index, member in enumerate(members, 1):
                name = str(member.get("name") or f"File {index}")
                async def item_progress(stage, index=index, name=name):
                    await report(
                        f"📄 <b>Adding files separately</b> · <code>{index}/{total}</code>\n"
                        f"<code>{escape(name[:120])}</code>\n{escape(stage)}"
                    )
                try:
                    candidates = await resolve_gdflix_for_torbox(uid, member["url"], progress=item_progress)
                    await item_progress("Trying extracted routes with TorBox…")
                    await add_gdflix_routes(
                        uid, chat, candidates, member["url"], mirror_too
                    )
                    added += 1
                except Exception as exc:
                    detail = str(exc) if isinstance(exc, (gdflix.GDFlixError, torbox.TorBoxError, ValueError)) else type(exc).__name__
                    failed.append(f"{name}: {detail[:140]}")
                await report(
                    f"📄 <b>Adding files separately</b> · <code>{index}/{total}</code>\n"
                    f"✅ Added: <code>{added}</code> · ⚠️ Failed: <code>{len(failed)}</code>"
                )

            store.run("DELETE FROM gdflix_packs WHERE code=?", code)
            summary = (
                f"✅ <b>GDFlix pack finished</b>\n<code>{escape(title)}</code>\n"
                f"Added to TorBox: <code>{added}/{total}</code>"
            )
            if failed:
                summary += "\n\n⚠️ <b>Files not added:</b>\n" + "\n".join(
                    f"• {escape(item[:180])}" for item in failed[:5]
                )
                if len(failed) > 5:
                    summary += f"\n…and {len(failed) - 5} more."
            await report(summary)
            return

        if not PUBLIC_URL:
            raise ValueError(
                "ZIP mode needs PUBLIC_URL in config.env, set to this bot's public http(s) address."
            )

        zip_files, failed = [], []
        for index, member in enumerate(members, 1):
            name = str(member.get("name") or f"File {index}")
            async def zip_progress(stage, index=index, name=name):
                await report(
                    f"📦 <b>Preparing pack ZIP</b> · <code>{index}/{total}</code>\n"
                    f"<code>{escape(name[:120])}</code>\n{escape(stage)}"
                )
            try:
                candidates = await resolve_gdflix_for_torbox(uid, member["url"], progress=zip_progress)
                # The bot server fetches these source links to build the ZIP;
                # TorBox's WebDL hoster list does not govern that server-side fetch.
                direct_url = candidates[0]["url"]
                zip_files.append({"name": name, "url": direct_url})
            except Exception as exc:
                detail = str(exc) if isinstance(exc, (gdflix.GDFlixError, torbox.TorBoxError, ValueError)) else type(exc).__name__
                failed.append(f"{name}: {detail[:140]}")
            await report(
                f"📦 <b>Preparing pack ZIP</b> · <code>{index}/{total}</code>\n"
                f"✅ Ready: <code>{len(zip_files)}</code> · ⚠️ Failed: <code>{len(failed)}</code>"
            )

        if not zip_files:
            raise ValueError("None of the files in this pack could be resolved.")
        zip_code = token_urlsafe(18)
        zip_name = re.sub(r"[\\/:*?<>|]+", "_", title).strip(" .") or "GDFlix Pack"
        store.run(
            "INSERT OR REPLACE INTO gdflix_zips VALUES(?,?,?,?)",
            zip_code, zip_name, json.dumps(zip_files, ensure_ascii=False),
            time() + max(LINK_HOURS, 1) * 3600,
        )
        zip_url = f"{PUBLIC_URL}/packs/{zip_code}.zip"
        await report("📦 <b>ZIP ready.</b> Submitting the archive link to TorBox…")
        await add_gdflix_item(
            uid, chat, zip_url, row["source"] + "#zip", mirror_too,
            (msg_id, [True]),
        )
        store.run("DELETE FROM gdflix_packs WHERE code=?", code)
        if failed:
            await say(
                chat,
                f"⚠️ ZIP contains <code>{len(zip_files)}/{total}</code> files; "
                f"<code>{len(failed)}</code> could not be resolved.",
            )
    finally:
        pack_running.discard(code)




async def add_gdflix_item(uid, chat, direct_url, source_url, mirror, live=None):
    """Add a GDFlix result to TorBox, explaining hoster allowlist failures."""
    try:
        await add_item(
            uid, chat, "w", "link", (None, direct_url),
            torbox.source_id(source_url), mirror, live,
        )
    except torbox.TorBoxError as exc:
        message = str(exc).lower()
        if "not supported" not in message and "unsupported_site" not in message:
            raise
        host = (urlparse(direct_url).hostname or "unknown host").lower()
        try:
            record = await torbox.hoster_for(key_of(account(uid)), direct_url)
        except Exception:
            record = None
        if record:
            label = str(record.get("name") or record.get("host") or host)
            status = str(record.get("status") or "unknown")
            note = str(record.get("note") or "").strip()
            details = f"TorBox host: {label} · status: {status}."
            if note:
                details += f" {note}"
        else:
            details = f"Final download host: {host}. It is not present in TorBox's current hoster list."
        raise ValueError(
            "TorBox does not support the final GDFlix download host. "
            + details
            + " The extractor link may work in a browser, but TorBox cannot fetch this host."
        ) from None


async def extract_gdflix_manifest(chat, text):
    """Resolve multiple GDFlix files/packs and send TXT + CSV manifests."""
    links = [link for link in find_links(text) if gdflix.is_gdflix_url(link)]
    if not links:
        raise ValueError("Send one or more GDFlix /file/ or /pack/ links, or reply to a message containing them.")
    if len(links) > 30:
        raise ValueError("Please send no more than 30 GDFlix links at once.")

    notice = await say(chat, "🔎 <b>Starting GDFlix bulk extraction…</b>")
    members, seen = [], set()
    failures = []
    try:
        for link_index, link in enumerate(links, 1):
            await edit(chat, notice.id, f"📂 <b>Reading link {link_index}/{len(links)}</b>…")
            if "/pack/" in link.split("?", 1)[0].lower():
                try:
                    title, pack_members = await gdflix.list_pack(
                        link,
                        progress=lambda stage: edit(
                            chat, notice.id,
                            f"📂 <b>Reading pack {link_index}/{len(links)}</b>\n{escape(stage)}"
                        ),
                    )
                    for member in pack_members:
                        member_url = member["url"]
                        if member_url not in seen:
                            seen.add(member_url)
                            members.append({
                                "name": member.get("name") or title,
                                "url": member_url,
                                "pack": title,
                            })
                except Exception as exc:
                    failures.append({"name": link, "url": "", "status": "failed", "error": str(exc)[:300]})
            else:
                if link not in seen:
                    seen.add(link)
                    members.append({
                        "name": link.rstrip("/").split("/")[-1],
                        "url": link,
                        "pack": "",
                    })

        if not members:
            raise ValueError("No GDFlix file links were found in the supplied links.")

        if len(members) > 150:
            raise ValueError(f"Found {len(members)} files. Bulk extraction is limited to 150 files per run.")

        results = []
        for index, member in enumerate(members, 1):
            name = str(member["name"] or f"File {index}")
            async def progress(stage, index=index, name=name):
                await edit(
                    chat, notice.id,
                    f"🔗 <b>Extracting {index}/{len(members)}</b>\n"
                    f"<code>{escape(name[:130])}</code>\n{escape(stage)}"
                )
            try:
                direct_url = await gdflix.resolve(member["url"], progress=progress)
                results.append({
                    "name": name,
                    "url": direct_url,
                    "status": "ok",
                    "error": "",
                    "pack": member.get("pack", ""),
                })
            except Exception as exc:
                results.append({
                    "name": name,
                    "url": "",
                    "status": "failed",
                    "error": str(exc)[:300],
                    "pack": member.get("pack", ""),
                })

            success_count = sum(1 for item in results if item["status"] == "ok")
            await edit(
                chat, notice.id,
                f"🔗 <b>Bulk extraction</b> · <code>{index}/{len(members)}</code>\n"
                f"✅ Extracted: <code>{success_count}</code> · "
                f"⚠️ Failed: <code>{len(results) - success_count}</code>"
            )

        results.extend(failures)
        rows = [["name", "url", "status", "error", "pack"]]
        rows.extend([
            [x.get("name", ""), x.get("url", ""), x.get("status", ""),
             x.get("error", ""), x.get("pack", "")]
            for x in results
        ])
        csv_buffer = StringIO()
        writer = csv.writer(csv_buffer)
        writer.writerows(rows)
        txt_lines = [x["url"] for x in results if x["url"]]
        if txt_lines:
            await app.send_document(
                chat,
                document=BytesIO(("\n".join(txt_lines) + "\n").encode("utf-8")),
                file_name="gdflix-links.txt",
                caption="✅ Extracted direct GDFlix links.",
            )
        await app.send_document(
            chat,
            document=BytesIO(csv_buffer.getvalue().encode("utf-8-sig")),
            file_name="gdflix-manifest.csv",
            caption="📑 GDFlix extraction manifest (includes any failures).",
        )
        done = sum(1 for x in results if x["status"] == "ok")
        await edit(
            chat, notice.id,
            f"✅ <b>Extraction complete</b>\n"
            f"Files found: <code>{len(results)}</code>\n"
            f"Direct links: <code>{done}</code>\n"
            f"Failed: <code>{len(results) - done}</code>"
        )
    except Exception as exc:
        await edit(chat, notice.id, f"⚠️ <b>Extraction failed</b>\n{escape(str(exc))}")


# ---------- links, upload, delete ----------
def is_video(name):
    return str(name).lower().endswith(VIDEO)


def info(it, ref, f=None):
    """The text shown above the buttons."""
    name = str((f or it).get("short_name" if f else "name"))
    files = it.get("files") or []
    lines = [f"🎬 <b>{escape(name)}</b>" if is_video(name) else f"📄 <b>{escape(name)}</b>", ""]
    lines.append(f"💾 <b>Size:</b> <code>{size((f or it).get('size'))}</code>")
    if f or len(files) == 1:
        real = str((f or files[0]).get("short_name"))
        if "." in real:
            lines.append(f"🧩 <b>Type:</b> <code>{escape(real.rsplit('.', 1)[1].upper())}</code>")
    else:
        lines.append(f"🗂 <b>Files:</b> <code>{len(files)}</code>")
    quality = search(r"(?i)\b(2160p|1080p|720p|480p)\b", name)
    if quality:
        lines.append(f"📺 <b>Quality:</b> <code>{quality.group(1).lower()}</code>")
    if it.get("download_state"):
        lines.append(f"📡 <b>Download state:</b> <code>{escape(str(it.get('download_state')))}</code>")
    if it.get("download_speed"):
        lines.append(f"⚡ <b>Download speed:</b> <code>{size(it.get('download_speed'))}/s</code>")
    if it.get("eta"):
        lines.append(f"⏳ <b>ETA:</b> <code>{eta_label(it.get('eta'))}</code>")
    if it.get("cached") is not None:
        lines.append(f"🚀 <b>Cached:</b> <code>{'yes' if it.get('cached') else 'no'}</code>")
    lines.append(f"📂 <b>Source:</b> {torbox.KINDS[ref[0]][1]}")
    return "\n".join(lines)


async def buttons(uid, chat, ref, it, f=None, drive_url=None):
    """TorBox link, Drive, and Stream (only when there is a video)."""
    files = it.get("files") or []
    one = f or (files[0] if len(files) == 1 else None)
    drive_url = drive_url or drive_link(uid, ref, card_key(it, f))
    name = str(one.get("short_name")) if one else f"{it.get('name')}.zip"
    url = await public_link(uid, chat, ref, one["id"] if one else None, name)
    row = [Btn("🔗 Direct Link", url=url)] if url else []
    if drive_url:
        row.append(Btn("☁️ GDrive", url=drive_url))
    else:
        row.append(Btn("☁️ GDrive", callback_data=f"m|{ref}|{one['id']}" if one else f"g|{ref}"))
    if one and is_video(one.get("short_name")):
        row.append(Btn("▶️ Stream", callback_data=f"o|{ref}|{one['id']}"))
    elif not one and videos(it):
        row.append(Btn("▶️ Stream", callback_data=f"w|{ref}"))
    rows = [row]
    if one:
        rows.append([Btn("📤 Telegram File", callback_data=f"t|{ref}|{one['id']}")])
    if one and is_video(one.get("short_name")):
        rows.append([Btn("ℹ️ Details", callback_data=f"e|{ref}|{one['id']}")])
    if not f and len(files) > 1:
        rows.append([Btn("📄 Single files", callback_data=f"a|{ref}|0")])
    return Markup(rows)


async def public_link(uid, chat, ref, file_id=None, name="file"):
    """A link that is safe to show here, or None."""
    if PUBLIC_URL:
        code = token_urlsafe(8)  # short, still not guessable
        store.run(
            "INSERT INTO links(code,account,ref,file_id,expires,name) VALUES(?,?,?,?,?,?)",
            code, account(uid), ref, file_id, time() + LINK_HOURS * 3600, name,
        )
        return f"{PUBLIC_URL}/{code}"
    # a raw TorBox link holds the key: only its owner, only in private chat
    if chat == uid and (account(uid) == uid or uid == OWNER):
        kind, item_id = ref.split(":")
        return await torbox.link(key_of(account(uid)), kind, int(item_id), file_id)
    return None


async def resolve(code):
    row = store.one("SELECT * FROM links WHERE code=? AND expires>?", code, time())
    if not row:
        return None
    cached = cdn_cache.get(code)
    if cached and time() - cached[1] < 3600:
        return cached[0], row["name"]
    kind, item_id = row["ref"].split(":")
    url = await torbox.link(key_of(row["account"]), kind, int(item_id), row["file_id"])
    cdn_cache[code] = (url, time())
    return url, row["name"]


async def resolve_pack_zip(code):
    row = store.one(
        "SELECT * FROM gdflix_zips WHERE code=? AND expires>?", code, time()
    )
    if not row:
        return None
    return json.loads(row["files"]), row["name"]


async def deliver(uid, chat, ref, it, mirror_too, msg_id=None):
    """The card with the direct link goes first. Drive runs in the background."""
    if over_limit(uid, ref, it):
        text = f"⚠️ This is over your daily size limit ({DAILY_GB:g} GB)."
        if msg_id:
            await edit(chat, msg_id, text)
        else:
            await say(chat, text)
        return
    await send_links(uid, chat, ref, it, msg_id=msg_id)
    if mirror_too and drive.token_path(uid, admin(uid)):
        try:
            await upload(uid, chat, ref)
        except Exception as e:
            await say(chat, f"⚠️ Drive: {escape(str(e))}")


def card_key(it, f=None):
    """-1 stands for the whole item."""
    return f["id"] if f and len(it.get("files") or []) > 1 else -1


def drive_link(uid, ref, file_id):
    row = store.one(
        "SELECT link FROM done WHERE uid=? AND ref=? AND file_id=? AND expires>?",
        uid, ref, file_id, time(),
    )
    return row["link"] if row else None


async def edit(chat, msg_id, text, markup=None):
    """True if the message could be changed."""
    try:
        await app.edit_message_text(chat, msg_id, text, reply_markup=markup)
        return True
    except Exception as e:
        log.info("edit: %s", type(e).__name__)
        return False


def expire_message(chat, msg_id):
    if CARD_HOURS:
        store.run("INSERT INTO expiring VALUES(?,?,?)", chat, msg_id, time() + CARD_HOURS * 3600)


async def send_links(uid, chat, ref, it, f=None, msg_id=None):
    text, markup = info(it, ref, f), await buttons(uid, chat, ref, it, f)
    if not (msg_id and await edit(chat, msg_id, text, markup)):
        msg_id = (await say(chat, text, markup)).id
    store.run("INSERT INTO cards VALUES(?,?,?,?,?)", chat, msg_id, uid, ref, card_key(it, f))
    expire_message(chat, msg_id)


async def file_list(uid, ref, page):
    it = await video_item(uid, ref)
    files = it["files"]
    page = max(0, min(page, (len(files) - 1) // PAGE))
    rows = [
        [Btn(f"{short(f.get('short_name'), 34)} · {size(f.get('size'))}",
             callback_data=f"c|{ref}|{f['id']}")]
        for f in files[page * PAGE:(page + 1) * PAGE]
    ]
    nav = []
    if page:
        nav.append(Btn("‹ Prev", callback_data=f"a|{ref}|{page - 1}"))
    if (page + 1) * PAGE < len(files):
        nav.append(Btn("Next ›", callback_data=f"a|{ref}|{page + 1}"))
    return f"📄 <b>Choose a file</b> ({len(files)})", Markup(rows + ([nav] if nav else []))


async def file_card(uid, chat, ref, file_id):
    it = await video_item(uid, ref)
    f = next((f for f in it["files"] if f["id"] == file_id), None)
    if not f:
        raise ValueError("File not found")
    await send_links(uid, chat, ref, it, f)


async def stream_options(uid, chat, ref, file_id):
    parse(uid, ref)
    await say(chat, "▶️ <b>Stream</b>", Markup([[
        Btn("📺 Telegram", callback_data=f"t|{ref}|{file_id}"),
        Btn("▶️ Stream", callback_data=f"p|{ref}|{file_id}"),
    ]]))


async def send_m3u(chat, filename, lines):
    playlist = BytesIO("\n".join(["#EXTM3U"] + lines).encode())
    playlist.name = filename
    sent = await app.send_document(
        chat, playlist, file_name=filename, protect_content=True,
        caption=(
            "▶️ Open this file with a video player to watch.\n"
            f"⏳ The link expires after {LINK_HOURS if PUBLIC_URL else 3:g} hours: "
            "it then stops working, so tap Stream again for a new one."
        ),
    )
    if sent:
        expire_message(chat, sent.id)


async def playlist_lines(uid, chat, ref, found):
    names = [" ".join(str(f.get("short_name")).split()) for f in found]
    limit = asyncio.Semaphore(5)  # stay within TorBox rate limits

    async def get(f, name):
        async with limit:
            return await public_link(uid, chat, ref, f["id"], name)

    urls = await asyncio.gather(*(get(f, n) for f, n in zip(found, names)))
    if not all(urls):
        raise ValueError("Streaming here needs PUBLIC_URL. Or use your private chat.")
    return [line for n, u in zip(names, urls) for line in (f"#EXTINF:-1,{n}", u)]


async def stream(uid, chat, ref):
    """One playlist with every video."""
    found = videos(await video_item(uid, ref))[:50]
    if not found:
        raise ValueError("No video files here")
    await send_m3u(chat, "stream.m3u", await playlist_lines(uid, chat, ref, found))


def videos(it):
    found = [f for f in it.get("files") or [] if str(f.get("short_name")).lower().endswith(VIDEO)]
    return sorted(found, key=lambda f: str(f.get("short_name")))


async def video_item(uid, ref):
    kind, item_id = parse(uid, ref)
    it = await torbox.item(key_of(account(uid)), kind, item_id)
    if not it or not torbox.ready(it):
        raise ValueError("Files are not ready")
    return it


async def watch_menu(uid, chat, ref):
    found = videos(await video_item(uid, ref))
    rows = [
        [
            Btn(f"📺 {short(f['short_name'], 22)}", callback_data=f"t|{ref}|{f['id']}"),
            Btn("▶️ Stream", callback_data=f"p|{ref}|{f['id']}"),
        ]
        for f in found[:30]
    ]
    if len(found) > 1:
        rows.insert(0, [Btn("▶️ Stream all", callback_data=f"s|{ref}")])
    await say(
        chat,
        "▶️ <b>Stream</b>\n📺 sends the video here (up to 2 GB)",
        Markup(rows),
    )


async def send_playlist(uid, chat, ref, file_id):
    f = next((f for f in videos(await video_item(uid, ref)) if f["id"] == file_id), None)
    if not f:
        raise ValueError("Video not found")
    lines = await playlist_lines(uid, chat, ref, [f])
    await send_m3u(chat, " ".join(str(f["short_name"]).split()) + ".m3u", lines)


async def queue_telegram_file(uid, chat, ref, file_id):
    """Queue any TorBox file (video, audio, archive or document) for Telegram."""
    it = await video_item(uid, ref)
    f = next((f for f in it["files"] if f["id"] == file_id), None)
    if not f:
        raise ValueError("File not found")
    file_size = int(f.get("size") or 0)
    if file_size <= 0 or file_size > tgvideo.LIMIT:
        raise ValueError("This file is empty or larger than Telegram's 2 GB upload limit.")
    if store.one(
        "SELECT 1 FROM transfers WHERE chat=? AND ref=? AND file_id=? AND dest='tg'",
        chat, ref, file_id,
    ):
        raise ValueError("Already in the queue")
    store.run(
        "INSERT INTO transfers(uid,chat,account,ref,file_id,name,size,dest) "
        "VALUES(?,?,?,?,?,?,?,'tg')",
        uid, chat, account(uid), ref, file_id,
        str(f.get("short_name") or f.get("name") or file_id), file_size,
    )
    await say(chat, f"📤 <b>Queued for Telegram</b>\n{escape(str(f.get('short_name') or f.get('name') or file_id))}\n{size(file_size)}")


async def upload(uid, chat, ref, file_ids=None):
    """Queue files for Drive. file_ids None means every file."""
    kind, item_id = parse(uid, ref)
    token_file = drive.token_path(uid, admin(uid))
    if not token_file:
        raise ValueError("Send me your token.json in private chat first")
    acc = account(uid)
    it = await torbox.item(key_of(acc), kind, item_id)
    if not it or not torbox.ready(it):
        raise ValueError("Files are not ready yet")
    files = [f for f in it["files"] if file_ids is None or f["id"] in file_ids]
    if not files:
        raise ValueError("No files selected")
    total = sum(int(f.get("size") or 0) for f in files)
    free = await asyncio.to_thread(drive.free_space, token_file)
    if free is not None and total > free:
        raise ValueError(f"Not enough Drive space: need {size(total)}, free {size(free)}")
    batch = store.one("SELECT * FROM batches WHERE uid=? AND chat=? AND ref=?", uid, chat, ref)
    if not batch:
        folder = link = ""
        if len(files) > 1:
            parent = FOLDER if token_file.endswith("/token.json") else ""
            folder = await asyncio.to_thread(drive.make_folder, token_file, it["name"], parent)
            link = f"https://drive.google.com/drive/folders/{folder}"
        single = files[0]["id"] if len(files) == 1 and len(it["files"]) > 1 else None
        store.run(
            "INSERT INTO batches VALUES(?,?,?,?,?,0,0,?)", uid, chat, ref, folder, link, single
        )
    added = 0
    for f in files:
        if store.one(
            "SELECT 1 FROM transfers WHERE uid=? AND ref=? AND file_id=? AND dest='drive'",
            uid, ref, f["id"]
        ):
            continue  # already waiting
        store.run(
            "INSERT INTO transfers(uid,chat,account,ref,file_id,name,size) VALUES(?,?,?,?,?,?,?)",
            uid, chat, acc, ref, f["id"],
            str(f.get("short_name") or f.get("name") or f["id"]), int(f.get("size") or 0),
        )
        added += 1
    store.run(
        "UPDATE batches SET total=total+? WHERE uid=? AND chat=? AND ref=?", added, uid, chat, ref
    )
    if added:
        progress_of[uid, ref] = {
            "name": files[0].get("short_name") or it.get("name") or "Drive batch",
            "size": int(total), "done": 0, "method": "queued",
            "began": time(), "queued": added,
        }
    return added


async def delete_item(uid, ref):
    kind, item_id = parse(uid, ref)
    acc = account(uid)
    others = store.one("SELECT 1 FROM items WHERE account=? AND ref=? AND uid!=?", acc, ref, uid)
    if others and not admin(uid):
        store.run("DELETE FROM items WHERE account=? AND ref=? AND uid=?", acc, ref, uid)
        return "Removed from your list (someone else still uses it)."
    await torbox.control(key_of(acc), kind, item_id, "delete")
    store.run("DELETE FROM items WHERE account=? AND ref=?", acc, ref)
    return "Deleted from TorBox."


# ---------- background worker (everything it needs is in the database) ----------
async def check_waiting():
    cache = {}
    for row in store.all_("SELECT * FROM items WHERE waiting=1"):
        try:
            kind, item_id = row["ref"].split(":")
            acc = row["account"]
            if (acc, kind) not in cache:
                cache[acc, kind] = await torbox.items(key_of(acc), kind)
            it = next((i for i in cache[acc, kind] if int(i["id"]) == int(item_id)), None)
            if not it:
                continue
            if not torbox.ready(it):
                note = store.one(
                    "SELECT msg FROM notices WHERE chat=? AND ref=?", row["chat"], row["ref"]
                )
                text = download_status_text(it, it.get("name"))
                if note and shown.get((row["chat"], row["ref"])) != text:
                    shown[row["chat"], row["ref"]] = text
                    await edit(row["chat"], note["msg"], text)
                continue
            where = (acc, row["ref"], row["uid"])
            note = store.one(
                "SELECT msg FROM notices WHERE chat=? AND ref=?", row["chat"], row["ref"]
            )
            await deliver(
                row["uid"], row["chat"], row["ref"], it, row["mirror"], note and note["msg"]
            )
            store.run("DELETE FROM notices WHERE chat=? AND ref=?", row["chat"], row["ref"])
            store.run("UPDATE items SET waiting=0 WHERE account=? AND ref=? AND uid=?", *where)
        except Exception as e:
            log.warning("waiting %s: %s", row["ref"], e)


async def transfer(row):
    """Stream one file from TorBox into Drive. Nothing is written to disk."""
    telegram = row["dest"] == "tg"
    token_file = None if telegram else drive.token_path(row["uid"], admin(row["uid"]))
    if not telegram and not token_file:
        raise ValueError("Drive token is missing")
    verb = "📺 <b>Sending</b>" if telegram else "☁️ <b>Mirroring</b>"
    kind, item_id = row["ref"].split(":")
    title = f"<b>{escape(row['name'])}</b>"
    status = await say(row["chat"], f"{verb}\n\n{title}\n{bar(0)}") if telegram else None
    started = last = time()

    async def progress(done):
        nonlocal last
        now = time()
        elapsed = max(1, now - started)
        speed = done / elapsed
        remaining = max(0, int((row["size"] - done) / speed)) if speed else 0
        percent = int(min(100, done * 100 / (row["size"] or 1)))
        if not telegram:
            key = (row["uid"], row["ref"])
            state = progress_of.get(key)
            if isinstance(state, dict):
                state.update({
                    "name": row["name"], "size": int(row["size"]),
                    "done": int(done), "updated": now,
                })
            target = drive_status_messages.get(key)
            if target and now - drive_status_updated.get(key, 0) >= 5:
                drive_status_updated[key] = now
                try:
                    await edit(target[0], target[1], status_text(state or "Mirroring"))
                except Exception as exc:
                    log.info("Drive status update: %s", type(exc).__name__)
            return
        if now - last < 8 and done < row["size"]:
            return
        last = now
        try:
            await status.edit_text(
                f"{verb}\n\n{title}\n{bar(percent)} · <b>{percent}%</b>\n"
                f"📦 <code>{size(done)} / {size(row['size'])}</code>\n"
                f"⚡ <code>{size(speed)}/s</code> · ⏳ <code>{eta_label(remaining)}</code>"
            )
        except Exception as e:
            log.info("progress: %s", e)

    if telegram:
        url = await torbox.link(key_of(row["account"]), kind, int(item_id), row["file_id"])
        meta = await media.probe(url) if is_video(row["name"]) else {}
        if is_video(row["name"]):
            meta["thumb"] = await media.thumbnail(url, meta["duration"])
        await tgvideo.send(
            app, row["chat"], url, row["name"], row["size"], row["name"], progress, meta
        )
        count_bytes(row["uid"], "telegram", row["size"])
        await status.edit_text(f"✅ <b>Sent</b>\n\n{title}")
        return
    key = (row["uid"], row["chat"], row["ref"])
    batch = store.one("SELECT * FROM batches WHERE uid=? AND chat=? AND ref=?", *key)
    folder = batch["folder"] if batch else ""
    parent = folder or (FOLDER if token_file.endswith("/token.json") else "")
    def started_with(method):
        progress_of[row["uid"], row["ref"]] = {
            "name": row["name"], "size": row["size"], "done": 0,
            "method": method, "began": time(),
        }

    it = await torbox.item(key_of(row["account"]), kind, int(item_id))
    job = {
        "key": key_of(row["account"]), "kind": kind, "item_id": int(item_id),
        "file_id": row["file_id"], "hash": (it or {}).get("hash"), "name": row["name"],
        "size": row["size"], "token_file": token_file, "folder": parent,
    }
    began = time()
    file_id, method = await mirror.upload(job, progress, preferred(), started_with)
    log.info("mirrored with %s at %s/s", method, size(row["size"] / (time() - began or 1)))
    if GD_HOURS and not folder:  # a folder is scheduled as a whole, later
        expire_drive(row["uid"], file_id)
    await share(token_file, file_id)
    count_bytes(row["uid"], "drive", row["size"])
    link = f"https://drive.google.com/file/d/{file_id}/view"
    store.run(
        "UPDATE batches SET ok=ok+1, link=CASE WHEN link='' THEN ? ELSE link END "
        "WHERE uid=? AND chat=? AND ref=?", link, *key,
    )


def preferred():
    if METHOD in mirror.METHODS:
        return METHOD
    row = store.one("SELECT value FROM settings WHERE name='method'")
    return row["value"] if row else "torbox"


def expire_drive(uid, file_id):
    store.run(
        "INSERT OR REPLACE INTO drive_files VALUES(?,?,?)",
        uid, file_id, time() + GD_HOURS * 3600,
    )


async def finish_batch(uid, chat, ref):
    key = (uid, chat, ref)
    batch = store.one("SELECT * FROM batches WHERE uid=? AND chat=? AND ref=?", *key)
    if not batch or store.one(
        "SELECT 1 FROM transfers WHERE uid=? AND chat=? AND ref=? AND dest='drive'", *key
    ):
        return
    store.run("DELETE FROM batches WHERE uid=? AND chat=? AND ref=?", *key)
    link = batch["link"] if batch["ok"] else None
    if not batch["total"]:  # everything was cancelled
        progress_of.pop((uid, ref), None)
        return
    token_file = drive.token_path(uid, admin(uid))
    if batch["folder"] and batch["ok"] and token_file:
        await share(token_file, batch["folder"])
    if GD_HOURS and batch["folder"]:
        expire_drive(uid, batch["folder"])
    progress_of.pop((uid, ref), None)
    status_target = drive_status_messages.get((uid, ref))
    if not link:
        failure_text = "❌ <b>Drive mirror failed</b>\nTap ☁️ GDrive to try again."
        if status_target:
            await edit(status_target[0], status_target[1], failure_text)
        else:
            await say(chat, failure_text)
        return
    try:
        kind, item_id = ref.split(":")
        it = await torbox.item(key_of(account(uid)), kind, int(item_id))
        f = next((f for f in it["files"] if f["id"] == batch["single"]), None)
        whole = bool(f) or batch["total"] >= len(it["files"])
        updated = 0
        if whole and batch["ok"] == batch["total"]:
            file_key = card_key(it, f)
            expires = time() + (GD_HOURS * 3600 if GD_HOURS else 10**10)
            store.run(
                "INSERT OR REPLACE INTO done VALUES(?,?,?,?,?)", uid, ref, file_key, link, expires
            )
            for card in store.all_(
                "SELECT msg FROM cards WHERE chat=? AND uid=? AND ref=? AND file_id=?",
                chat, uid, ref, file_key,
            ):
                try:
                    await app.edit_message_reply_markup(
                        chat, card["msg"], await buttons(uid, chat, ref, it, f)
                    )
                    updated += 1
                except Exception as e:
                    log.info("card update: %s", type(e).__name__)
        if not updated:  # picked files, or the card is gone
            await say(
                chat, f"✅ <b>Mirrored</b> {batch['ok']}/{batch['total']}",
                Markup([[Btn("☁️ Open in Drive", url=link)]]),
            )
        if status_target:
            await edit(
                status_target[0], status_target[1],
                f"✅ <b>Google Drive mirror completed</b>\n"
                f"Files: <code>{batch['ok']}/{batch['total']}</code>",
                Markup([[Btn("☁️ Open in Drive", url=link)]]),
            )
            drive_status_messages.pop((uid, ref), None)
            drive_status_updated.pop((uid, ref), None)
    except Exception as e:
        log.warning("finish: %s", type(e).__name__)
        failure_text = (
            f"✅ <b>Drive upload completed</b>\n"
            f"Files: <code>{batch['ok']}/{batch['total']}</code>\n"
            "The Drive link is ready, but the file card could not be refreshed."
        )
        if status_target:
            await edit(
                status_target[0], status_target[1], failure_text,
                Markup([[Btn("☁️ Open in Drive", url=link)]]),
            )
        else:
            await say(chat, failure_text, Markup([[Btn("☁️ Open in Drive", url=link)]]))


def status_text(state):
    """Readable Google Drive mirror status for a normal chat message."""
    if not isinstance(state, dict):
        return f"☁️ <b>{escape(str(state or 'Waiting to mirror'))}</b>"
    began = float(state.get("began") or time())
    elapsed = max(1, int(time() - began))
    total = int(state.get("size") or 0)
    done = int(state.get("done") or 0)
    speed = done / elapsed if done else 0
    percent = int(min(100, done * 100 / total)) if total else 0
    eta = int((total - done) / speed) if speed > 0 and total > done else 0
    lines = [
        f"☁️ <b>Google Drive mirror</b>",
        f"📄 <b>{escape(short(state.get('name') or 'File', 100))}</b>",
        f"<code>{escape(str(state.get('method') or 'queued'))}</code>",
        f"{bar(percent)} · <b>{percent}%</b>",
    ]
    if total:
        lines.append(f"📦 <code>{size(done)} / {size(total)}</code>")
    lines.append(f"⚡ Speed: <code>{size(speed)}/s</code>" if speed else "⚡ Speed: <code>waiting for transfer</code>")
    lines.append(f"⏳ ETA: <code>{eta_label(eta)}</code>")
    return "\n".join(lines)


async def drive_status_message(uid, chat, ref, text):
    key = (uid, ref)
    target = drive_status_messages.get(key)
    if target and await edit(target[0], target[1], text):
        return target[1]
    message = await say(chat, text)
    drive_status_messages[key] = (chat, message.id)
    drive_status_updated[key] = time()
    return message.id


async def tap_drive(query, uid, chat, ref, file_id):
    """GDrive button starts a mirror and shows progress in the chat, not a popup."""
    await query.answer()
    kind, item_id = parse(uid, ref)
    it = await torbox.item(key_of(account(uid)), kind, item_id)
    if not it or not torbox.ready(it):
        await drive_status_message(uid, chat, ref, "⚠️ <b>Drive mirror unavailable:</b> TorBox files are not ready.")
        return
    f = next((f for f in it["files"] if f["id"] == file_id), None)
    if drive_link(uid, ref, card_key(it, f)):
        await query.message.edit_reply_markup(await buttons(uid, chat, ref, it, f))
        await drive_status_message(uid, chat, ref, "✅ <b>Google Drive copy is ready.</b> Tap the GDrive link on the file card.")
        return
    active = store.one(
        "SELECT 1 FROM transfers WHERE uid=? AND ref=? AND dest='drive'", uid, ref
    )
    if active:
        await drive_status_message(
            uid, chat, ref, status_text(progress_of.get((uid, ref), "Waiting to mirror"))
        )
        return
    await drive_status_message(
        uid, chat, ref, "☁️ <b>Preparing Google Drive mirror…</b>\nChecking Drive space and queue."
    )
    try:
        added = await upload(uid, chat, ref, None if file_id is None else {file_id})
        if not added:
            await drive_status_message(
                uid, chat, ref, status_text(progress_of.get((uid, ref), "Already queued or mirrored"))
            )
        else:
            await drive_status_message(uid, chat, ref, status_text(progress_of.get((uid, ref), "Queued")))
    except Exception as exc:
        await drive_status_message(
            uid, chat, ref, f"❌ <b>Google Drive mirror failed</b>\n{escape(str(exc) or type(exc).__name__)}"
        )


async def speedtest(chat, uid, ref):
    """Upload one file with each method, delete the copies, keep the fastest."""
    if not ref:  # default to the newest item
        row = store.one("SELECT ref FROM items WHERE uid=? ORDER BY created DESC LIMIT 1", uid)
        if not row:
            raise ValueError("Add a file first")
        ref = row["ref"]
    kind, item_id = parse(uid, ref)
    key = key_of(account(uid))
    token_file = drive.token_path(uid, admin(uid))
    it = await torbox.item(key, kind, item_id)
    if not token_file or not it or not torbox.ready(it):
        raise ValueError("Need a Drive token and a ready item")
    files = sorted(it["files"], key=lambda f: int(f.get("size") or 0))
    f = next((f for f in files if int(f.get("size") or 0) >= 100 * 1024 * 1024), files[-1])
    await say(chat, f"⏱ <b>Speed test</b> with {size(f.get('size'))}, three uploads…")
    results, lines = {}, []

    async def quiet(_):
        pass

    for method in mirror.METHODS:
        job = {
            "key": key, "kind": kind, "item_id": item_id, "file_id": f["id"],
            "hash": it.get("hash"), "name": f"speedtest-{method}", "size": int(f["size"]),
            "token_file": token_file,
            "folder": FOLDER if token_file.endswith("/token.json") else "",
        }
        began = time()
        try:
            file_id = await getattr(mirror, f"via_{method}")(job, quiet)
            results[method] = job["size"] / (time() - began or 1)
            lines.append(f"{method}: <code>{size(results[method])}/s</code>")
            await asyncio.to_thread(drive.delete, token_file, file_id)
        except Exception as e:
            lines.append(f"{method}: failed ({escape(type(e).__name__)})")
    if results:
        best = max(results, key=results.get)
        store.run("INSERT OR REPLACE INTO settings VALUES('method', ?)", best)
        lines.append(f"\n✅ Using <b>{best}</b>")
    await say(chat, "\n".join(lines))


async def transfer_next(dest):
    row = store.one("SELECT * FROM transfers WHERE dest=? ORDER BY tries, n LIMIT 1", dest)
    if not row:
        return False
    task = running[row["n"]] = asyncio.create_task(transfer(row))
    try:
        await asyncio.wait({task})
        running.pop(row["n"], None)
        if task.cancelled():
            progress_of.pop((row["uid"], row["ref"]), None)
            return True  # cancel_transfer already removed the row
        task.result()
    except Exception as e:
        log.warning("transfer %s: %s", row["n"], e)
        if row["tries"] < 2:
            store.run("UPDATE transfers SET tries=tries+1 WHERE n=?", row["n"])
            return False
        await say(row["chat"], f"❌ <b>Transfer failed</b>\n{escape(row['name'])}\n<i>{escape(str(e))}</i>")
    running.pop(row["n"], None)
    store.run("DELETE FROM transfers WHERE n=?", row["n"])
    if row["dest"] == "drive":
        await finish_batch(row["uid"], row["chat"], row["ref"])
    return True


async def transfer_worker(dest):
    while True:
        try:
            if await transfer_next(dest):
                continue
        except Exception:
            log.exception("transfer worker")
        await asyncio.sleep(10)


async def cleanup():
    for row in store.all_("SELECT * FROM drive_files WHERE delete_at<=?", time()):
        token_file = drive.token_path(row["uid"], admin(row["uid"]))
        try:
            if not token_file:
                continue
            await asyncio.to_thread(drive.delete, token_file, row["file_id"])
            store.run("DELETE FROM drive_files WHERE file_id=?", row["file_id"])
        except Exception as e:
            log.warning("drive delete %s: %s", row["file_id"], e)
    store.run("DELETE FROM links WHERE expires<?", time())
    store.run("DELETE FROM gdflix_packs WHERE expires<?", time())
    store.run("DELETE FROM gdflix_zips WHERE expires<?", time())
    for row in store.all_("SELECT * FROM expiring WHERE at<=?", time()):
        try:
            await app.delete_messages(row["chat"], row["msg"])
        except Exception as e:
            log.info("expire message: %s", type(e).__name__)
        store.run("DELETE FROM expiring WHERE chat=? AND msg=?", row["chat"], row["msg"])
    if not TB_HOURS:
        return
    old = store.all_(
        "SELECT account, ref FROM items GROUP BY account, ref HAVING MAX(created)<=?",
        time() - TB_HOURS * 3600,
    )
    for row in old:
        acc, ref = row["account"], row["ref"]
        if store.one("SELECT 1 FROM transfers WHERE account=? AND ref=?", acc, ref):
            continue
        if store.one("SELECT 1 FROM items WHERE account=? AND ref=? AND waiting=1", acc, ref):
            continue  # still downloading
        try:
            kind, item_id = ref.split(":")
            if await torbox.item(key_of(acc), kind, int(item_id)):
                await torbox.control(key_of(acc), kind, int(item_id), "delete")
            store.run("DELETE FROM items WHERE account=? AND ref=?", acc, ref)
        except Exception as e:
            log.warning("torbox delete %s: %s", ref, e)


async def worker():
    while True:
        for task in (check_waiting, cleanup):
            try:
                await task()
            except Exception:
                log.exception("worker")
        await asyncio.sleep(5)


# ---------- sharing, limits, stats, status, health ----------
shown = {}  # last progress text per message, to skip identical edits


async def share(token_file, file_id):
    if DRIVE_PUBLIC and token_file.endswith("/token.json"):
        try:
            await asyncio.to_thread(drive.make_public, token_file, file_id)
        except Exception as e:
            log.warning("share: %s", e)


def today():
    return date.today().isoformat()


def limited(uid):
    return bool(DAILY_GB) and not admin(uid) and not account(uid)


def used_bytes(uid):
    return store.one(
        "SELECT COALESCE(SUM(bytes),0) b FROM added WHERE uid=? AND day=?", uid, today()
    )["b"]


def over_limit(uid, ref, it):
    """Record the size once per user and item. True if it does not fit the daily limit."""
    if store.one("SELECT 1 FROM added WHERE uid=? AND ref=?", uid, ref):
        return False
    bytes_ = int(it.get("size") or 0)
    if limited(uid) and used_bytes(uid) + bytes_ > DAILY_GB * 1024**3:
        return True
    store.run("INSERT INTO added VALUES(?,?,?,?)", uid, ref, today(), bytes_)
    return False


def count_bytes(uid, where, bytes_):
    store.run("INSERT INTO traffic VALUES(?,?,?)", uid, where, bytes_)


def stats_text(uid):
    who = "" if admin(uid) else " WHERE uid=?"
    args = () if admin(uid) else (uid,)
    totals = {}
    for r in store.all_(f"SELECT uid, COUNT(*) n, SUM(bytes) b FROM added{who} GROUP BY uid", *args):
        totals[r["uid"]] = {"items": r["n"], "added": r["b"]}
    for r in store.all_(
        f"SELECT uid, kind, SUM(bytes) b FROM traffic{who} GROUP BY uid, kind", *args
    ):
        totals.setdefault(r["uid"], {})[r["kind"]] = r["b"]
    lines = ["📊 <b>Usage</b>"]
    for user, t in totals.items():
        lines.append(
            f"\n<code>{user}</code>: {t.get('items', 0)} items, {size(t.get('added'))}\n"
            f"☁️ {size(t.get('drive'))} · 📺 {size(t.get('telegram'))}"
        )
    return "\n".join(lines) if totals else "No usage yet."


async def status_view(uid):
    lines, rows = ["📋 <b>Status</b>"], []
    waiting = store.all_("SELECT DISTINCT account, ref FROM items WHERE waiting=1")
    for r in waiting:
        if r["account"] != account(uid) or not owned(uid, r["ref"]):
            continue
        kind, item_id = r["ref"].split(":")
        it = await torbox.item(key_of(r["account"]), kind, int(item_id))
        if it:
            lines.append("\n" + download_status_text(it, it.get("name")))
            rows.append([Btn(f"✖ {short(it.get('name'), 30)}", callback_data=f"cd|{r['ref']}")])
    for r in store.all_("SELECT * FROM transfers ORDER BY n"):
        if r["uid"] != uid and not admin(uid):
            continue
        icon = "📺" if r["dest"] == "tg" else "☁️"
        state = "running" if r["n"] in running else "waiting"
        lines.append(f"\n{icon} {escape(short(r['name']))} · {state}")
        rows.append([Btn(f"✖ {icon} {short(r['name'], 30)}", callback_data=f"cn|{r['n']}")])
    if len(lines) == 1:
        lines.append("\nNothing is running.")
    rows.append([Btn("🔄 Refresh", callback_data="st")])
    return "\n".join(lines[:21]), Markup(rows[:20] if len(rows) <= 20 else rows[:19] + rows[-1:])


async def cancel_transfer(uid, number):
    row = store.one("SELECT * FROM transfers WHERE n=?", number)
    if not row:
        return
    if row["uid"] != uid and not admin(uid):
        raise ValueError("That is not yours")
    store.run("DELETE FROM transfers WHERE n=?", number)
    if row["dest"] == "drive":
        store.run(
            "UPDATE batches SET total=total-1 WHERE uid=? AND chat=? AND ref=?",
            row["uid"], row["chat"], row["ref"],
        )
    if number in running:
        running[number].cancel()
    elif row["dest"] == "drive":
        await finish_batch(row["uid"], row["chat"], row["ref"])


async def details(uid, chat, ref, file_id):
    it = await video_item(uid, ref)
    f = next((f for f in it["files"] if f["id"] == file_id), None)
    if not f:
        raise ValueError("File not found")
    kind, item_id = parse(uid, ref)
    m = await media.probe(await torbox.link(key_of(account(uid)), kind, item_id, file_id))
    minutes, seconds = divmod(m["duration"], 60)
    subs = [str(x.get("short_name")) for x in it["files"]
            if str(x.get("short_name")).lower().endswith((".srt", ".ass", ".vtt"))]
    await say(chat, (
        f"ℹ️ <b>{escape(str(f.get('short_name')))}</b>\n\n"
        f"⏱ {minutes}m {seconds}s\n🖥 {m['width']}×{m['height']}\n"
        f"🔊 Audio: {escape(', '.join(m['audio']) or 'unknown')}\n"
        f"💬 Subtitles: {escape(', '.join(m['subs'] + subs[:10]) or 'none found')}"
    ))


async def alert(name, text):
    """Tell the owner, at most once a day for each problem."""
    row = store.one("SELECT value FROM settings WHERE name=?", f"alert-{name}")
    if row and row["value"] == today():
        return
    await say(OWNER, f"🚨 {escape(text)}")
    store.run("INSERT OR REPLACE INTO settings VALUES(?,?)", f"alert-{name}", today())


async def check_health():
    token_file = drive.token_path(OWNER, True)
    if token_file:
        try:
            free = await asyncio.to_thread(drive.free_space, token_file)
            if free is not None and free < LOW_GB * 1024**3:
                await alert("space", f"Google Drive is low on space: {size(free)} free")
        except Exception as e:
            await alert("token", f"Google Drive check failed: {type(e).__name__}. Test /drivetest")
    try:
        data = await torbox.api(KEY, "GET", "user/me")
        expires = data.get("premium_expires_at")
        if expires:
            left = datetime.fromisoformat(expires.replace("Z", "+00:00")) - datetime.now(timezone.utc)
            if left.days <= 5:
                await alert("plan", f"TorBox plan ends in {max(left.days, 0)} day(s)")
    except Exception as e:
        await alert("torbox", f"TorBox check failed: {e}")


async def health_worker():
    while True:
        try:
            await check_health()
        except Exception as e:
            log.warning("health: %s", type(e).__name__)
        await asyncio.sleep(6 * 3600)


# ---------- menus ----------
async def list_menu(uid, page=0):
    key, rows = key_of(account(uid)), []
    lists = await asyncio.gather(*(torbox.items(key, kind) for kind in torbox.KINDS))
    for kind, found in zip(torbox.KINDS, lists):
        for it in found:
            ref = f"{kind}:{it['id']}"
            if owned(uid, ref):
                mark = "✅" if torbox.ready(it) else f"{float(it.get('progress') or 0) * 100:.0f}%"
                rows.append([Btn(f"{mark} {str(it.get('name'))[:45]}", callback_data=f"i|{ref}")])
    if not rows:
        return "No items.", None
    page = max(0, min(page, (len(rows) - 1) // PAGE))
    nav = []
    if page:
        nav.append(Btn("‹ Prev", callback_data=f"l|{page - 1}"))
    if (page + 1) * PAGE < len(rows):
        nav.append(Btn("Next ›", callback_data=f"l|{page + 1}"))
    shown = rows[page * PAGE:(page + 1) * PAGE]
    return f"🗂 <b>Your items</b> ({len(rows)})", Markup(shown + ([nav] if nav else []))


async def item_menu(uid, ref):
    kind, item_id = parse(uid, ref)
    it = await torbox.item(key_of(account(uid)), kind, item_id)
    if not it:
        return "Item no longer exists.", Markup([[Btn("Back", callback_data="l|0")]])
    text = (
        f"<b>{escape(str(it.get('name')))}</b>\n\n"
        f"📂 {torbox.KINDS[kind][1]}\n💾 <code>{size(it.get('size'))}</code>\n"
        f"📊 {bar(it.get('progress'))}\n⚙️ {escape(str(it.get('download_state')))}"
    )
    rows = []
    if torbox.ready(it):
        rows.append([Btn("Links", callback_data=f"k|{ref}"), Btn("Drive (all)", callback_data=f"g|{ref}")])
        rows.append([Btn("Pick files", callback_data=f"f|{ref}|0")])
        if videos(it):
            rows.append([Btn("▶️ Stream", callback_data=f"w|{ref}")])
    rows.append([Btn("Delete", callback_data=f"d|{ref}"), Btn("Refresh", callback_data=f"i|{ref}")])
    rows.append([Btn("Back", callback_data="l|0")])
    return text, Markup(rows)


async def picker(uid, ref, page):
    kind, item_id = parse(uid, ref)
    it = await torbox.item(key_of(account(uid)), kind, item_id)
    if not it or not torbox.ready(it):
        raise ValueError("Files are not ready")
    files, chosen = it["files"], picked.setdefault((uid, ref), set())
    page = max(0, min(page, (len(files) - 1) // PAGE))
    rows = [
        [Btn(
            f"{'☑' if f['id'] in chosen else '☐'} {str(f.get('short_name'))[-40:]} ({size(f.get('size'))})",
            callback_data=f"x|{ref}|{page}|{f['id']}",
        )]
        for f in files[page * PAGE:(page + 1) * PAGE]
    ]
    nav = []
    if page:
        nav.append(Btn("‹ Prev", callback_data=f"f|{ref}|{page - 1}"))
    if (page + 1) * PAGE < len(files):
        nav.append(Btn("Next ›", callback_data=f"f|{ref}|{page + 1}"))
    if nav:
        rows.append(nav)
    total = sum(int(f.get("size") or 0) for f in files if f["id"] in chosen)
    rows.append([Btn(f"Upload {len(chosen)} to Drive", callback_data=f"u|{ref}"), Btn("Back", callback_data=f"i|{ref}")])
    return f"Select files. Chosen: {len(chosen)} ({size(total)})", Markup(rows)


async def on_button(_, query):
    uid, chat = query.from_user.id, query.message.chat.id
    try:
        if not allowed(uid, chat):
            raise ValueError("Not authorized")
        action, *args = query.data.split("|")
        if action == "gp":
            await query.answer("Preparing GDFlix pack…")
            await process_gdflix_pack(uid, chat, args[0], args[1], query.message.id)
            return
        if action == "gf":
            await query.answer("Trying selected GDFlix route…")
            code, choice = args
            selection = gdflix_route_choices.get(code)
            if (
                not selection or selection["uid"] != uid
                or selection.get("expires", 0) <= time()
            ):
                gdflix_route_choices.pop(code, None)
                await edit(chat, query.message.id, "⚠️ This GDFlix route selection expired. Send the file link again.")
                return
            if choice == "auto":
                selected = selection["candidates"]
            else:
                prefix = {"gofile": "gofile", "pixeldrain": "pixeldrain", "telegram": "telegram"}.get(choice)
                selected = [
                    item for item in selection["candidates"]
                    if str(item.get("method") or "").lower().startswith(prefix or "__none__")
                ]
            if not selected:
                await edit(chat, query.message.id, "⚠️ That GDFlix mirror is no longer available. Send the file link again.")
                gdflix_route_choices.pop(code, None)
                return
            gdflix_route_choices.pop(code, None)
            try:
                await add_gdflix_routes(
                    uid, chat, selected, selection["source"], selection["mirror"],
                    (query.message.id, [True]),
                )
            except Exception as exc:
                await edit(chat, query.message.id, f"⚠️ <b>Could not use this route</b>\n{escape(str(exc) or type(exc).__name__)}")
            return
        if action in ("g", "m"):
            file_id = int(args[1]) if action == "m" else None
            await tap_drive(query, uid, chat, args[0], file_id)
            return
        view = None
        if action == "l":
            view = await list_menu(uid, int(args[0]))
        elif action == "i":
            view = await item_menu(uid, args[0])
        elif action == "a":
            view = await file_list(uid, args[0], int(args[1]))
        elif action == "f":
            view = await picker(uid, args[0], int(args[1]))
        elif action == "x":
            ref, page, file_id = args
            parse(uid, ref)
            picked.setdefault((uid, ref), set()).symmetric_difference_update({int(file_id)})
            view = await picker(uid, ref, int(page))
        elif action == "d":
            parse(uid, args[0])
            view = "Delete this from TorBox?", Markup(
                [[Btn("Yes, delete", callback_data=f"y|{args[0]}"), Btn("No", callback_data=f"i|{args[0]}")]]
            )
        elif action == "y":
            view = await delete_item(uid, args[0]), Markup([[Btn("Back to list", callback_data="l|0")]])
        await query.answer()
        if view and action == "a" and not str(query.message.text).startswith("📄 Choose"):
            await say(chat, *view)
        elif view:
            await query.message.edit_text(view[0], reply_markup=view[1])
        elif action == "k":
            kind, item_id = parse(uid, args[0])
            it = await torbox.item(key_of(account(uid)), kind, item_id)
            if not it or not torbox.ready(it):
                raise ValueError("Files are not ready")
            await send_links(uid, chat, args[0], it)
        elif action == "s":
            await stream(uid, chat, args[0])
        elif action == "st":
            view = await status_view(uid)
        elif action == "cn":
            await cancel_transfer(uid, int(args[0]))
            view = await status_view(uid)
        elif action == "cd":
            text = await delete_item(uid, args[0])
            store.run("DELETE FROM notices WHERE chat=? AND ref=?", chat, args[0])
            view = text, Markup([[Btn("📋 Status", callback_data="st")]])
        elif action == "e":
            await details(uid, chat, args[0], int(args[1]))
        elif action == "c":
            await file_card(uid, chat, args[0], int(args[1]))
        elif action == "o":
            await stream_options(uid, chat, args[0], int(args[1]))
        elif action == "w":
            await watch_menu(uid, chat, args[0])
        elif action == "t":
            await queue_telegram_file(uid, chat, args[0], int(args[1]))
        elif action == "p":
            await send_playlist(uid, chat, args[0], int(args[1]))
        elif action == "u":
            chosen = picked.get((uid, args[0]))
            if not chosen:
                raise ValueError("Select at least one file")
            await upload(uid, chat, args[0], chosen)
            picked.pop((uid, args[0]), None)
            await say(chat, "☁️ Mirroring in the background.")
    except Exception as e:
        log.info("button: %s", e)
        await say(chat, f"⚠️ {escape(str(e))}")


# ---------- messages ----------
async def download_ytdlp_to_telegram(chat, url):
    """Download one public media URL with yt-dlp and upload it to Telegram."""
    status = await say(chat, "🔎 <b>yt-dlp</b>\nValidating the public media URL…")
    loop = asyncio.get_running_loop()
    last_hook = [0.0]

    def hook(data):
        now = time()
        state = data.get("status")
        if state not in ("downloading", "finished") or (state != "finished" and now - last_hook[0] < 3):
            return
        last_hook[0] = now
        downloaded = int(data.get("downloaded_bytes") or 0)
        total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or 0)
        speed = float(data.get("speed") or 0)
        eta = data.get("eta")
        percent = int(min(100, downloaded * 100 / total)) if total else 0
        text = (
            "⬇️ <b>yt-dlp downloading</b>\n"
            f"{bar(percent)} · <b>{percent}%</b>\n"
            f"📦 <code>{size(downloaded)} / {size(total) if total else 'unknown'}</code>\n"
            f"⚡ <code>{size(speed)}/s</code> · ⏳ <code>{eta_label(eta)}</code>"
        )
        loop.call_soon_threadsafe(
            lambda: asyncio.create_task(edit(chat, status.id, text))
        )

    try:
        with TemporaryDirectory(prefix="torbox-ytdlp-") as folder:
            await edit(chat, status.id, "⬇️ <b>yt-dlp downloading</b>\nStarting extractor…")
            path, info = await asyncio.to_thread(ytdlp_support.download, url, folder, hook)
            file_size = path.stat().st_size
            if file_size > tgvideo.LIMIT:
                raise ValueError("Downloaded file exceeds Telegram's 2 GB upload limit.")
            title = str(info.get("title") or path.name)
            caption = f"🎬 <b>{escape(title[:180])}</b>\n📦 <code>{size(file_size)}</code> · {escape(str(info.get('extractor') or 'yt-dlp'))}"
            await edit(
                chat, status.id,
                "📤 <b>yt-dlp download complete</b>\n"
                f"<code>{escape(path.name[:180])}</code>\n"
                f"📦 <code>{size(file_size)}</code>\nUploading to Telegram…",
            )
            last_upload = [0.0]
            began = time()

            async def upload_progress(current, total):
                now = time()
                if now - last_upload[0] < 4 and current < total:
                    return
                last_upload[0] = now
                percent = int(current * 100 / (total or file_size))
                speed = current / max(1, now - began)
                remaining = max(0, int(((total or file_size) - current) / speed)) if speed else 0
                await edit(
                    chat, status.id,
                    "📤 <b>Uploading to Telegram</b>\n"
                    f"{bar(percent)} · <b>{percent}%</b>\n"
                    f"📦 <code>{size(current)} / {size(total or file_size)}</code>\n"
                    f"⚡ <code>{size(speed)}/s</code> · ⏳ <code>{eta_label(remaining)}</code>",
                )

            if path.suffix.lower() in VIDEO:
                await app.send_video(
                    chat, str(path), caption=caption, supports_streaming=True,
                    progress=upload_progress,
                )
            else:
                await app.send_document(
                    chat, str(path), caption=caption,
                    progress=upload_progress,
                )
            await edit(
                chat, status.id,
                f"✅ <b>yt-dlp finished</b>\n{escape(title[:180])}\n📦 <code>{size(file_size)}</code>",
            )
    except Exception as exc:
        detail = str(exc).split("?", 1)[0][:220]
        await edit(
            chat, status.id,
            f"⚠️ <b>yt-dlp failed</b>\n{escape(detail or type(exc).__name__)}",
        )


HELP = """<b>TorBox Mirror</b>

Send a magnet, link, <code>.torrent</code> or <code>.nzb</code> in private chat.

<b>Commands</b> (with a link, or as a reply to one)
/add or /mirror · get the links
/extract · export GDFlix direct links (reply to a message or include multiple links)
/ytdlp URL · download one public media URL to Telegram
/list · your items
/status · running tasks, with cancel
/stats · usage
/me · account
/drivetest · check Google Drive
/speedtest · find the fastest Drive method

<b>Your own accounts</b> (private chat)
/setkey KEY · your TorBox key (<code>/setkey off</code>)
Send <code>token.json</code> · your Drive
/deltoken · remove your Drive token

<b>Admin</b>
/auth · /unauth · /addsudo · /rmsudo"""


def find_links(text):
    """Return every URL or magnet in a message, in the order it was sent."""
    found = search(r"(magnet:\?[^\s]+|https?://[^\s]+)", text or "")
    values = []
    for match in __import__("re").finditer(r"(?:magnet:\?[^\s]+|https?://[^\s]+)", text or ""):
        value = match.group(0).rstrip(".,;!?)>]}\\\"'")
        if value and value not in values:
            values.append(value)
    return values


def find_link(text):
    links = find_links(text)
    return links[0] if links else ""


def target_of(message, arg):
    """The message and link a command refers to: its own text, else the replied one."""
    link = find_link(arg)
    if link:
        return message, link
    if message.document and str(message.document.file_name).lower().endswith((".torrent", ".nzb")):
        return message, ""  # command written as the file's caption
    reply = message.reply_to_message
    if reply:
        name = (reply.document.file_name or "").lower() if reply.document else ""
        if name.endswith((".torrent", ".nzb")):
            return reply, ""
        text = reply.text or reply.caption
        link = find_link(str(text or ""))
        if not link:
            for entity in reply.entities or reply.caption_entities or []:
                if getattr(entity, "url", None):
                    link = find_link(entity.url)
        if link:
            return message, link
    raise ValueError("Add a link, or reply to a magnet, link or .torrent file")


async def on_message(_, message):
    user = message.from_user
    if not user:
        return
    uid, chat = user.id, message.chat.id
    private = message.chat.type.name == "PRIVATE"
    text = (message.text or message.caption or "").strip()
    command, _, arg = text.partition(" ")
    command, arg = command.split("@")[0].lower(), arg.strip()
    is_command = command.startswith("/")
    doc = (message.document.file_name or "").lower() if message.document else ""
    torrent_file = doc.endswith((".torrent", ".nzb"))
    is_input = (torrent_file and not is_command) or (
        private and text.startswith(("magnet:?", "http://", "https://"))
    )
    if not (is_command or is_input or (private and doc == "token.json")):
        return
    if not allowed(uid, chat):
        if private:
            await say(chat, f"Not authorized. Your ID: <code>{uid}</code>")
        return
    try:
        if doc == "token.json" and private:
            if message.document.file_size > 20000:
                raise ValueError("Not a token file")
            raw = (await message.download(in_memory=True)).getvalue()
            file = f"{store.DATA}/tokens/{uid}.json"
            cleaned = drive.clean_token(raw)
            with open(file, "w") as f:
                f.write(cleaned)
            chmod(file, 0o600)
            await message.delete()
            await say(chat, "Drive token saved.")
        elif is_input:
            await handle_input(message, uid, find_link(text), AUTO_MIRROR, chat)
        elif command in ("/start", "/help"):
            await say(chat, HELP)
        elif command in ("/add", "/mirror"):
            source, link = target_of(message, arg)
            await handle_input(source, uid, link, command == "/mirror" or AUTO_MIRROR, chat)
        elif command in ("/extract", "/batch"):
            source_text = arg
            if not source_text and message.reply_to_message:
                source_text = message.reply_to_message.text or message.reply_to_message.caption or ""
            await extract_gdflix_manifest(chat, source_text)
        elif command in ("/ytdlp", "/yt"):
            media_url = find_link(arg)
            if not media_url and message.reply_to_message:
                media_url = find_link(message.reply_to_message.text or message.reply_to_message.caption or "")
            if not media_url:
                raise ValueError("Use /ytdlp followed by one public media URL.")
            await download_ytdlp_to_telegram(chat, media_url)
        elif command == "/list":
            view = await list_menu(uid)
            await say(chat, view[0], view[1])
        elif command == "/me":
            if account(uid) or admin(uid):
                data = await torbox.api(key_of(account(uid)), "GET", "user/me")
                await say(chat, escape(f"Plan: {data.get('plan')}\nExpires: {data.get('premium_expires_at')}"))
            else:
                await say(chat, f"Used today: {store.used_today(uid)} of {DAILY_LIMIT or 'unlimited'}")
        elif command == "/setkey":
            if not private:
                await message.delete()
                raise ValueError("Send your key in private chat only")
            if arg != "off":
                await torbox.api(arg, "GET", "user/me")
            store.set_user(uid, "key", None if arg == "off" else arg)
            await message.delete()
            await say(chat, "Key removed." if arg == "off" else "Key saved.")
        elif command == "/speedtest":
            if not admin(uid):
                raise ValueError("Not allowed")
            await speedtest(chat, uid, arg)
        elif command == "/status":
            await say(chat, *await status_view(uid))
        elif command == "/stats":
            await say(chat, stats_text(uid))
        elif command == "/drivetest":
            token_file = drive.token_path(uid, admin(uid))
            if not token_file:
                raise ValueError("No Drive token found")
            folder = FOLDER if token_file.endswith("/token.json") else ""
            report = await asyncio.to_thread(drive.check, token_file, folder)
            await say(chat, f"✅ {escape(report)}")
        elif command == "/deltoken":
            file = f"{store.DATA}/tokens/{uid}.json"
            Path(file).unlink(missing_ok=True)
            await say(chat, "Drive token removed.")
        elif command in ("/auth", "/unauth", "/addsudo", "/rmsudo"):
            if not admin(uid) or (command in ("/addsudo", "/rmsudo") and uid != OWNER):
                raise ValueError("Not allowed")
            reply = message.reply_to_message
            target = int(arg) if arg else reply.from_user.id if reply and reply.from_user else chat
            if role(target) == "sudo" and uid != OWNER:
                raise ValueError("Only the owner can change a sudo user")
            value = {"/auth": "auth", "/unauth": None, "/addsudo": "sudo", "/rmsudo": "auth"}[command]
            store.set_user(target, "role", value)
            await say(chat, f"Done: <code>{target}</code>")
    except Exception as e:
        log.info("message: %s", e)
        await say(chat, f"⚠️ {escape(str(e) or 'Something went wrong')}")


async def main():
    global app
    from pyrogram.handlers import CallbackQueryHandler, MessageHandler

    app = Client(
        "torbox", api_id=int(environ["TELEGRAM_API"]), api_hash=environ["TELEGRAM_HASH"],
        bot_token=environ["BOT_TOKEN"], workdir=store.DATA,
    )
    app.add_handler(MessageHandler(on_message, filters.text | filters.document))
    app.add_handler(CallbackQueryHandler(on_button))
    await app.start()
    log.info("Bot started")
    runner = None
    if PUBLIC_URL:
        runner = await web.start(int(environ.get("WEB_PORT") or 8080), resolve, resolve_pack_zip)
    tasks = [asyncio.create_task(worker()), asyncio.create_task(transfer_worker("drive")),
             asyncio.create_task(transfer_worker("tg")),
             asyncio.create_task(health_worker())]
    await idle()
    for task in tasks:
        task.cancel()
    if runner:
        await runner.cleanup()
    await app.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
