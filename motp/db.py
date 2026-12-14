import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  handle TEXT PRIMARY KEY,
  status TEXT DEFAULT 'new',          -- new|ok|personal|error
  last_checked TEXT, fail_count INTEGER DEFAULT 0,
  blocked INTEGER DEFAULT 0, block_reason TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY,
  source_handle TEXT, media_id TEXT UNIQUE, permalink TEXT, caption TEXT,
  thumb_url TEXT, media_url TEXT, kind TEXT DEFAULT 'DISCOVERY',  -- DISCOVERY|TAGGED|ORIGINAL
  credit TEXT, ts TEXT, likes INTEGER DEFAULT 0, comments INTEGER DEFAULT 0,
  eng REAL DEFAULT 0, ratio REAL DEFAULT 1,
  status TEXT DEFAULT 'new',          -- new|shortlisted|rejected|selected|review|scheduled|posted
  reject_reason TEXT, asset_id TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cand_status ON candidates(status);
CREATE TABLE IF NOT EXISTS ai_scores (
  candidate_id INTEGER PRIMARY KEY, score REAL, reasoning TEXT,
  hook TEXT, question TEXT, hashtags TEXT, story_text TEXT, fallback INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY, candidate_id INTEGER, kind TEXT, caption TEXT,
  scheduled_utc TEXT, status TEXT DEFAULT 'scheduled', -- scheduled|publishing|posted|dry|failed|missed|cancelled
  attempts INTEGER DEFAULT 0, creation_id TEXT, ig_media_id TEXT, error TEXT, posted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_posts_due ON posts(status, scheduled_utc);
CREATE TABLE IF NOT EXISTS audience (
  weekday INTEGER, hour_utc INTEGER, value REAL, PRIMARY KEY(weekday, hour_utc)
);
CREATE TABLE IF NOT EXISTS metrics (
  post_id INTEGER PRIMARY KEY, reach INTEGER, saves INTEGER, shares INTEGER,
  likes INTEGER, comments INTEGER, at TEXT
);
CREATE TABLE IF NOT EXISTS comments_seen (id TEXT PRIMARY KEY, action TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, at TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at TEXT, action TEXT, detail TEXT);
"""

_local = threading.local()


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def init():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.executescript(SCHEMA)


@contextmanager
def connect():
    """Ayni surec icinde ic ice cagrilarda AYNI baglantiyi kullanir.

    Eskiden ic ice acilan ikinci baglanti, dis baglantinin yazdigi (henuz
    kaydedilmemis) satirlar yuzunden kilitleniyor ve 30 sn sonra
    'database is locked' hatasi veriyordu. Kayit en distaki cikista yapilir.
    """
    outer = getattr(_local, "conn", None)
    if outer is not None:
        yield outer
        return
    c = sqlite3.connect(config.DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    _local.conn = c
    try:
        yield c
        c.commit()
    except BaseException:
        try:
            c.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        _local.conn = None
        c.close()


def kv_get(key, default=None):
    with connect() as c:
        r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(key, value):
    with connect() as c:
        c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, str(value)))


def audit(action, detail=""):
    with connect() as c:
        c.execute("INSERT INTO audit(at,action,detail) VALUES(?,?,?)", (iso(), action, str(detail)[:1000]))
