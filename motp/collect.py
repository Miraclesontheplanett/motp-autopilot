"""Kaynak toplama: izinli hesaplar (Business Discovery) + sayfanın etiketlendiği gönderiler.
Medya İNDİRİLMEZ; yalnızca üst veri saklanır, yayın anında taze adres alınır."""
import logging
import re
import statistics
import time
from datetime import datetime, timedelta, timezone

from . import config, db, graph

log = logging.getLogger("collect")


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def import_following():
    """data/following.html (veya .json) bulunursa kaynak listesine yükler."""
    n = 0
    for name in ("following.html", "following.json"):
        p = config.DATA_DIR / name
        if not p.exists():
            continue
        raw = p.read_text(encoding="utf-8")
        if name.endswith(".json"):
            import json
            d = json.loads(raw)
            items = d.get("relationships_following", d) if isinstance(d, dict) else d
            names = [e["string_list_data"][0].get("value") for e in items]
        else:
            names = re.findall(r'instagram\.com/_u/([A-Za-z0-9._]+)"', raw)
        with db.connect() as c:
            for h in dict.fromkeys(x.strip().lower() for x in names if x):
                cur = c.execute("INSERT OR IGNORE INTO sources(handle) VALUES(?)", (h,))
                n += cur.rowcount
        p.rename(p.with_name(p.stem + ".imported" + p.suffix))
        db.audit("import_following", f"{n} sources")
    return n


def _eng(m):
    return (m.get("like_count") or 0) + 5 * (m.get("comments_count") or 0)


def scan():
    cutoff = db.iso(db.now() - timedelta(days=30))
    with db.connect() as c:
        rows = c.execute(
            "SELECT handle FROM sources WHERE blocked=0 AND ("
            " status IN ('new','ok') OR (status='personal' AND last_checked < ?) OR (status='error' AND fail_count<5))"
            " ORDER BY last_checked IS NOT NULL, last_checked LIMIT ?", (cutoff, config.SCAN_PER_RUN)).fetchall()
    added = 0
    for r in rows:
        h = r["handle"]
        try:
            bd = graph.business_discovery(h)
        except graph.GraphError as e:
            if e.is_auth:
                raise
            kind = "personal" if (e.code in (110, 24, 100) or "business" in str(e).lower()) else "error"
            with db.connect() as c:
                c.execute("UPDATE sources SET status=?, last_checked=?, fail_count=fail_count+1 WHERE handle=?",
                          (kind, db.iso(), h))
            time.sleep(0.3)
            continue
        media = bd.get("media", {}).get("data", [])
        engs = [_eng(m) for m in media]
        med = max(statistics.median(engs), 1) if len(engs) >= 5 else None
        with db.connect() as c:
            c.execute("UPDATE sources SET status='ok', last_checked=?, fail_count=0 WHERE handle=?", (db.iso(), h))
            for m in media:
                if m.get("media_type") != "VIDEO":
                    continue
                ts = parse_ts(m.get("timestamp"))
                if not ts or db.now() - ts > timedelta(days=config.MAX_AGE_DAYS):
                    continue
                e = _eng(m)
                cur = c.execute(
                    "INSERT OR IGNORE INTO candidates(source_handle,media_id,permalink,caption,thumb_url,media_url,kind,"
                    "credit,ts,likes,comments,eng,ratio,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h, m["id"], m.get("permalink"), (m.get("caption") or "")[:600], m.get("thumbnail_url"),
                     m.get("media_url"), "DISCOVERY", f"@{h}", db.iso(ts), m.get("like_count") or 0,
                     m.get("comments_count") or 0, e, (e / med) if med else 1.0, "new", db.iso()))
                added += cur.rowcount
        time.sleep(0.3)
    return added


def collect_tags():
    added = 0
    try:
        items = graph.tags()
    except graph.GraphError as e:
        if e.is_auth:
            raise
        return 0
    with db.connect() as c:
        for m in items:
            if m.get("media_type") != "VIDEO" or not m.get("username"):
                continue
            h = m["username"].lower()
            cur = c.execute(
                "INSERT OR IGNORE INTO candidates(source_handle,media_id,permalink,caption,thumb_url,media_url,kind,"
                "credit,ts,likes,comments,eng,ratio,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (h, m["id"], m.get("permalink"), (m.get("caption") or "")[:600], m.get("thumbnail_url"),
                 m.get("media_url"), "TAGGED", f"@{h}", m.get("timestamp"), m.get("like_count") or 0,
                 m.get("comments_count") or 0, 0, 2.0, "new", db.iso()))
            added += cur.rowcount
    return added


def prune():
    old = db.iso(db.now() - timedelta(days=45))
    with db.connect() as c:
        c.execute("DELETE FROM candidates WHERE created_at < ? AND status IN ('new','rejected','review','shortlisted')", (old,))
        c.execute("DELETE FROM comments_seen WHERE at < ?", (old,))
        c.execute("DELETE FROM alerts WHERE at < ?", (old,))
        c.execute("DELETE FROM audit WHERE at < ?", (old,))


def run():
    imported = import_following()
    added = scan()
    added += collect_tags()
    prune()
    db.audit("collect", f"imported={imported} added={added}")
    return added
