"""SQLite storage, so pending work survives restarts."""

import sqlite3
from datetime import date
from os import environ, makedirs

DATA = environ.get("DATA_DIR", "data")
makedirs(f"{DATA}/tokens", exist_ok=True)
db = sqlite3.connect(f"{DATA}/bot.db", isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, role TEXT, key TEXT);
CREATE TABLE IF NOT EXISTS usage(id INTEGER, day TEXT, used INTEGER, PRIMARY KEY(id, day));
-- account 0 is the bot's TorBox key, otherwise the id of a user with their own key
CREATE TABLE IF NOT EXISTS items(
  account INTEGER, ref TEXT, uid INTEGER, chat INTEGER, src TEXT, created REAL,
  waiting INTEGER, mirror INTEGER, PRIMARY KEY(account, ref, uid));
CREATE TABLE IF NOT EXISTS transfers(
  n INTEGER PRIMARY KEY, uid INTEGER, chat INTEGER, account INTEGER, ref TEXT,
  file_id INTEGER, name TEXT, size INTEGER, tries INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS notices(chat INTEGER, ref TEXT, msg INTEGER, PRIMARY KEY(chat, ref));
CREATE TABLE IF NOT EXISTS links(
  code TEXT PRIMARY KEY, account INTEGER, ref TEXT, file_id INTEGER, expires REAL);
CREATE TABLE IF NOT EXISTS batches(
  uid INTEGER, chat INTEGER, ref TEXT, folder TEXT, link TEXT, ok INTEGER, total INTEGER,
  single INTEGER, PRIMARY KEY(uid, chat, ref));
CREATE TABLE IF NOT EXISTS cards(chat INTEGER, msg INTEGER, uid INTEGER, ref TEXT, file_id INTEGER);
CREATE TABLE IF NOT EXISTS done(
  uid INTEGER, ref TEXT, file_id INTEGER, link TEXT, expires REAL,
  PRIMARY KEY(uid, ref, file_id));
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS added(uid INTEGER, ref TEXT, day TEXT, bytes INTEGER);
CREATE TABLE IF NOT EXISTS traffic(uid INTEGER, kind TEXT, bytes INTEGER);
CREATE TABLE IF NOT EXISTS expiring(chat INTEGER, msg INTEGER, at REAL);
CREATE TABLE IF NOT EXISTS drive_files(uid INTEGER, file_id TEXT PRIMARY KEY, delete_at REAL);
CREATE TABLE IF NOT EXISTS gdflix_packs(
  code TEXT PRIMARY KEY, uid INTEGER, chat INTEGER, source TEXT, title TEXT,
  members TEXT, mirror INTEGER, expires REAL
);
CREATE TABLE IF NOT EXISTS gdflix_zips(
  code TEXT PRIMARY KEY, name TEXT, files TEXT, expires REAL
);
""")


# added later: where a transfer goes, "drive" or "tg"
if "dest" not in [r["name"] for r in db.execute("PRAGMA table_info(transfers)")]:
    db.execute("ALTER TABLE transfers ADD COLUMN dest TEXT DEFAULT 'drive'")

if "name" not in [r["name"] for r in db.execute("PRAGMA table_info(links)")]:
    db.execute("ALTER TABLE links ADD COLUMN name TEXT")


def all_(sql, *args):
    return db.execute(sql, args).fetchall()


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def run(sql, *args):
    db.execute(sql, args)


def user(uid):
    return one("SELECT * FROM users WHERE id=?", uid)


def set_user(uid, column, value):
    assert column in ("role", "key")
    run("INSERT OR IGNORE INTO users(id) VALUES(?)", uid)
    run(f"UPDATE users SET {column}=? WHERE id=?", value, uid)


def used_today(uid):
    row = one("SELECT used FROM usage WHERE id=? AND day=?", uid, date.today().isoformat())
    return row["used"] if row else 0


def count_use(uid):
    run(
        "INSERT INTO usage VALUES(?,?,1) ON CONFLICT(id, day) DO UPDATE SET used=used+1",
        uid, date.today().isoformat(),
    )
