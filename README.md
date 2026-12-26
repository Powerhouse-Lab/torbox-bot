# TorBox Telegram bot

1. `cp config.env.example config.env` and fill it in (no quotes).
2. Drive (optional): `mkdir -p data`, put `token.pickle` or `credentials.json` in `data/`, then
   `sudo docker compose run --rm bot python make_token.py`
3. `sudo docker compose up -d --build`
4. Logs: `sudo docker compose logs -f`

Send `/help` to the bot for commands. `data/` holds keys and tokens: keep it private and back it up.
