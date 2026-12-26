"""Creates data/token.json from data/token.pickle (your own file) or data/credentials.json."""

import json
import pickle
from os import path
from urllib.parse import parse_qs, urlparse

from google_auth_oauthlib.flow import InstalledAppFlow

if path.exists("data/token.pickle"):
    with open("data/token.pickle", "rb") as f:
        creds = pickle.load(f)
else:
    flow = InstalledAppFlow.from_client_secrets_file(
        "data/credentials.json", ["https://www.googleapis.com/auth/drive"]
    )
    flow.redirect_uri = "http://localhost:1"
    url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    print("\nOpen this:\n\n" + url + "\n")
    query = parse_qs(urlparse(input("Paste the localhost address: ").strip()).query)
    if "code" not in query:
        raise SystemExit("No code in that address")
    flow.fetch_token(code=query["code"][0])
    creds = flow.credentials

with open("data/token.json", "w") as f:
    json.dump({k: getattr(creds, k) for k in ("refresh_token", "client_id", "client_secret")}, f)
print("data/token.json created")
