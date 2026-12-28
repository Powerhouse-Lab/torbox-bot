# TorBox Telegram bot

1. `cp config.env.example config.env` and fill it in (no quotes).
2. Drive (optional): `mkdir -p data`, put `token.pickle` or `credentials.json` in `data/`, then
   `sudo docker compose run --rm bot python make_token.py`
3. `sudo docker compose up -d --build`
4. Logs: `sudo docker compose logs -f`

Send `/help` to the bot for commands. `data/` holds keys and tokens: keep it private and back it up.

## GDFlix links

Send a GDFlix `/file/...` link to the bot in private chat (or use `/add` with the link). The bot tries GDFlix Quick DL first and the Fast Cloud route as a fallback, then submits the resolved download URL to TorBox as a Web Download. The resolver dependency is included in `requirements.txt`.

After updating an existing deployment, rebuild the container with `sudo docker compose up -d --build`.
