# TorBox Telegram bot

1. `cp config.env.example config.env` and fill it in (no quotes).
2. Drive (optional): `mkdir -p data`, put `token.pickle` or `credentials.json` in `data/`, then
   `sudo docker compose run --rm bot python make_token.py`
3. `sudo docker compose up -d --build`
4. Logs: `sudo docker compose logs -f`

Send `/help` to the bot for commands. `data/` holds keys and tokens: keep it private and back it up.

## GDFlix links

Send a GDFlix `/file/...` link or `/pack/...` link in the bot's private chat (or use `/add` with the link).

For direct-link extraction without adding anything to TorBox, use `/extract` followed by one or more GDFlix links, or reply to a message containing links with `/extract`. It expands pack links, resolves the individual files, and sends a TXT link list plus a CSV manifest showing successes and failures. Up to 30 source links and 150 files are allowed per extraction.

- **File links:** the bot tries Quick/Instant DL, Fast Cloud, PixelDrain and GoFile mirrors. When it finds multiple routes, the bot shows **Auto**, **GoFile**, and/or **PixelDrain** buttons so you can choose; a button is shown only when that mirror is present on the GDFlix file page. The bot prioritizes hosts on TorBox's advertised list but still tries unlisted routes because TorBox says that list is incomplete. TorBox's actual WebDL response decides whether a route is accepted. PixelDrain share links are normalized to its standard file/API URLs; public Telegram message links are passed to TorBox's Telegram resolver. Login-only GDFlix routes still require a browser/account session.
- **Pack links:** the bot reads the pack's file list and offers two choices:
  - **Add files separately:** each pack file is resolved and added to TorBox as its own Web Download.
  - **Add the whole pack as one ZIP:** the bot streams a ZIP from this server and submits that ZIP URL to TorBox as a single Web Download. ZIP creation streams the files and does not need to save the full archive on disk.

### ZIP mode setup

ZIP mode requires `PUBLIC_URL` in `config.env` to be the public address of this bot's HTTP server, reachable by TorBox. For example:

```env
PUBLIC_URL=http://YOUR_SERVER_IP:8080
WEB_PORT=8080
```

Use your HTTPS domain instead if you have a reverse proxy configured. Make sure the server firewall allows incoming traffic to that address and port. Without `PUBLIC_URL`, individual-file mode still works, but pack ZIP mode is disabled.

### TorBox host support

TorBox only accepts web downloads from sites in its current supported-hoster list. A direct link can open in a browser and still be rejected by TorBox. When TorBox rejects a GDFlix result as an unsupported site, the bot now reports the final hostname and checks TorBox's live hoster list. Use `/extract` to export the resolved links independently of TorBox.

### Additional media and transfers

- **yt-dlp:** Send `/ytdlp https://...` (or `/yt https://...`) to download one public media URL and upload it to Telegram. Playlists are disabled, no browser cookies are used, and downloads are limited to the bot's 2,000 MiB Telegram upload cap. Files are stored temporarily on the VPS and deleted after the Telegram upload finishes.
- **Telegram File:** Each individual TorBox file card has a `Telegram File` action. It queues videos, audio, archives and documents up to 2,000 MiB for upload into the chat.
- **Google Drive:** Tapping GDrive creates or updates a normal chat status message with the transfer method, percentage, bytes, speed and ETA instead of showing progress only in a popup.

### Progress

TorBox download status includes the server state, percentage, downloaded/total bytes, current speed and ETA when TorBox supplies those fields. Google Drive and Telegram transfers show their upload progress, byte counts, speed and estimated remaining time. Pack operations also show the file count and any members that fail.

After updating an existing deployment, rebuild the container with `sudo docker compose up -d --build`.
