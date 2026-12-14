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
    """data/following.html (veya .json) bulunursa kaynak listesine yükler ve listeyi eşitler:
    yeni listede olmayan kaynaklar 'unfollowed' diye engellenir (şikayet engelleri korunur).
    data/remove.txt varsa içindeki hesaplar (satır başına bir tane) 'manual' diye engellenir."""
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
        handles = list(dict.fromkeys(x.strip().lower() for x in names if x))
        removed = 0
        with db.connect() as c:
            for h in handles:
                cur = c.execute("INSERT OR IGNORE INTO sources(handle) VALUES(?)", (h,))
                n += cur.rowcount
                c.execute("UPDATE sources SET blocked=0, block_reason=NULL WHERE handle=? AND block_reason='unfollowed'", (h,))
            if len(handles) >= 20:  # liste bozuk/boşsa herkesi engellemeyelim
                keep = set(handles)
                for r in c.execute("SELECT handle FROM sources WHERE blocked=0").fetchall():
                    if r["handle"] not in keep:
                        c.execute("UPDATE sources SET blocked=1, block_reason='unfollowed' WHERE handle=?", (r["handle"],))
                        removed += 1
        p.rename(p.with_name(p.stem + ".imported" + p.suffix))
        db.audit("import_following", f"{n} new, {removed} unfollowed, {len(handles)} in list")
    apply_removals()
    return n


def apply_removals():
    """data/remove.txt: elle çıkarılacak hesaplar. Engellenenlerin planlı gönderileri iptal edilir."""
    p = config.DATA_DIR / "remove.txt"
    k = 0
    if p.exists():
        names = [x.strip().lstrip("@").lower() for x in p.read_text(encoding="utf-8").splitlines()]
        with db.connect() as c:
            for h in [x for x in names if x and not x.startswith("#")]:
                c.execute("INSERT OR IGNORE INTO sources(handle) VALUES(?)", (h,))
                c.execute("UPDATE sources SET blocked=1, block_reason='manual' WHERE handle=?", (h,))
                k += 1
        p.rename(p.with_name("remove.applied.txt"))
        db.audit("remove_sources", f"{k} handles")
    with db.connect() as c:
        cur = c.execute("UPDATE posts SET status='cancelled' WHERE status='scheduled' AND candidate_id IN "
                        "(SELECT cd.id FROM candidates cd JOIN sources s ON s.handle=cd.source_handle WHERE s.blocked=1)")
        if cur.rowcount:
            db.audit("cancel_blocked_posts", str(cur.rowcount))
        c.execute("UPDATE candidates SET status='rejected', reject_reason='source blocked' "
                  "WHERE status IN ('new','shortlisted','selected','review','scheduled') "
                  "AND source_handle IN (SELECT handle FROM sources WHERE blocked=1)")
        act = c.execute("SELECT COUNT(*) FROM sources WHERE blocked=0").fetchone()[0]
        blk = c.execute("SELECT COUNT(*) FROM sources WHERE blocked=1").fetchone()[0]
    print(f"sources: active={act} blocked={blk} removed_now={k}")
    return k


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
