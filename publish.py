"""Yayıncı: vakti gelen gönderileri paylaşır. Yayın anında AI gerekmez."""
import logging
from datetime import timedelta

from . import config, db, graph, notify

log = logging.getLogger("publish")
MAX_LATE_HOURS = 6
MAX_PER_TICK = 2


def _resolve_url(cand):
    if cand["kind"] == "ORIGINAL":
        return cand["media_url"]
    if config.DRY_RUN:
        return cand["media_url"] or "dry-run"
    return graph.fresh_media_url(cand["source_handle"], cand["media_id"])


def tick(manual=False):
    """manual=True (Actions'tan job=publish): vakti gelmiş gönderi yoksa sıradaki Reels'i şimdiye çeker, en fazla 1 gönderi paylaşır."""
    now = db.now()
    done = 0
    limit = 1 if manual else MAX_PER_TICK
    with db.connect() as c:
        # Çok gecikmiş olanları atla (mesela uzun kesinti sonrası aynı anda yığılma olmasın)
        c.execute("UPDATE posts SET status='missed' WHERE status='scheduled' AND scheduled_utc<?",
                  (db.iso(now - timedelta(hours=MAX_LATE_HOURS)),))
        c.execute("UPDATE candidates SET status='selected' WHERE status='scheduled' AND id IN "
                  "(SELECT candidate_id FROM posts WHERE status='missed')")
        if manual and not config.DRY_RUN:
            has_due = c.execute("SELECT COUNT(*) FROM posts WHERE status='scheduled' AND scheduled_utc<=?", (db.iso(now),)).fetchone()[0]
            if not has_due:
                nxt = c.execute("SELECT id FROM posts WHERE status='scheduled' AND kind='REELS' ORDER BY scheduled_utc LIMIT 1").fetchone()
                if nxt:
                    c.execute("UPDATE posts SET scheduled_utc=? WHERE id=?", (db.iso(now - timedelta(minutes=1)), nxt["id"]))
                    db.audit("manual_publish_pull", f"post={nxt['id']}")
        due = c.execute("SELECT p.*, cd.source_handle, cd.media_id, cd.media_url, cd.kind AS ckind, cd.asset_id "
                        "FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
                        "WHERE p.status='scheduled' AND p.scheduled_utc<=? ORDER BY "
                        "CASE p.kind WHEN 'REELS' THEN 0 ELSE 1 END, p.scheduled_utc LIMIT ?",
                        (db.iso(now), limit)).fetchall()
    for p in due:
        cand = {"kind": p["ckind"], "media_url": p["media_url"], "source_handle": p["source_handle"],
                "media_id": p["media_id"]}
        with db.connect() as c:
            c.execute("UPDATE posts SET status='publishing', attempts=attempts+1 WHERE id=?", (p["id"],))
        try:
            url = _resolve_url(cand)
            if not url:
                raise graph.GraphError("source media no longer available")
            if config.DRY_RUN:
                with db.connect() as c:
                    c.execute("UPDATE posts SET status='dry', posted_at=? WHERE id=?", (db.iso(), p["id"]))
                    c.execute("UPDATE candidates SET status='selected' WHERE id=?", (p["candidate_id"],))
                db.audit("dry_publish", f"{p['kind']} post={p['id']}")
                done += 1
                continue
            cid = graph.create_container(p["kind"], url, p["caption"] or "")
            graph.wait_container(cid)
            mid = graph.publish(cid)
            with db.connect() as c:
                c.execute("UPDATE posts SET status='posted', ig_media_id=?, creation_id=?, posted_at=?, error=NULL WHERE id=?",
                          (mid, cid, db.iso(), p["id"]))
                c.execute("UPDATE candidates SET status='posted' WHERE id=?", (p["candidate_id"],))
            if p["ckind"] == "ORIGINAL" and p["asset_id"]:
                from . import original
                original.delete_asset(p["asset_id"])
            done += 1
        except graph.GraphError as e:
            final = e.is_auth or e.code in (9004, 2207026, 2207027) or p["attempts"] + 1 >= 3
            with db.connect() as c:
                if final:
                    c.execute("UPDATE posts SET status='failed', error=? WHERE id=?", (str(e)[:300], p["id"]))
                    c.execute("UPDATE candidates SET status='rejected', reject_reason='publish failed' WHERE id=?", (p["candidate_id"],))
                else:
                    c.execute("UPDATE posts SET status='scheduled', error=?, scheduled_utc=? WHERE id=?",
                              (str(e)[:300], db.iso(now + timedelta(minutes=30)), p["id"]))
            if e.is_auth:
                notify.alert("Instagram token geçersiz/süresi dolmuş. Yeni token alıp GitHub Secrets'ı güncelleyin.", urgent=True)
                raise
            if final:
                notify.alert(f"Gönderi #{p['id']} ({p['kind']}) yayınlanamadı: {str(e)[:120]}")
    return done
