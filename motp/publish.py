"""Yayıncı: vakti gelen gönderileri paylaşır. Yayın anında AI gerekmez."""
import logging
from datetime import timedelta

from . import config, db, graph, media, notify

log = logging.getLogger("publish")
MAX_LATE_HOURS = 6
MAX_PER_TICK = 2


def _resolve_url(cand):
    if cand["kind"] == "ORIGINAL":
        return cand["media_url"]
    if config.DRY_RUN:
        return cand["media_url"] or "dry-run"
    return graph.fresh_media_url(cand["source_handle"], cand["media_id"])


def _post_video(kind, url, caption, reencode=True, hosted_url=None):
    """Videoyu indir -> guvenli MP4'e cevir -> Meta'ya dogrudan yukle (resumable).
    Olmazsa public GitHub Release adresiyle video_url yontemine don.
    Donus: (creation_id, asset_id_or_None)"""
    work = media.workdir()
    asset = None
    first_err = ""
    try:
        raw = media.download(url, work)
        prepared = media.transcode(raw, kind) if reencode else raw
        try:
            cid, uri = graph.create_container_resumable(kind, caption)
            graph.upload_resumable(cid, uri, prepared)
            graph.wait_container(cid)
            return cid, None
        except graph.GraphError as e:
            if e.is_auth:
                raise
            first_err = f"resumable[{e.code}/{e.subcode}]: {str(e)[:90]}"
            log.warning("resumable failed (%s), trying hosted url", str(e)[:120])
            print(f"PUBLISH resumable failed: code={e.code} sub={e.subcode} {str(e)[:200]}")
        if hosted_url:
            hosted = hosted_url
        else:
            from . import original
            tag = f"post-{db.now().strftime('%Y%m%d%H%M%S')}"
            hosted, asset = original.upload_asset(prepared, tag)
        try:
            cid = graph.create_container(kind, hosted, caption)
            graph.wait_container(cid)
        except graph.GraphError as e2:
            print(f"PUBLISH hosted failed: code={e2.code} sub={e2.subcode} {str(e2)[:200]}")
            raise graph.GraphError(f"{first_err} | hosted[{e2.code}/{e2.subcode}]: {str(e2)[:90]}",
                                   e2.code, e2.subcode, e2.status)
        return cid, asset
    except graph.GraphError:
        if asset:
            from . import original
            original.delete_asset(asset)
        raise
    except Exception as e:  # indirme/ffmpeg/hosting hatalari
        if asset:
            from . import original
            original.delete_asset(asset)
        raise graph.GraphError(f"media pipeline: {type(e).__name__}: {str(e)[:150]}")
    finally:
        media.cleanup(work)


def tick():
    now = db.now()
    done = 0
    with db.connect() as c:
        # Çok gecikmiş olanları atla (mesela uzun kesinti sonrası aynı anda yığılma olmasın)
        c.execute("UPDATE posts SET status='missed' WHERE status='scheduled' AND scheduled_utc<?",
                  (db.iso(now - timedelta(hours=MAX_LATE_HOURS)),))
        c.execute("UPDATE candidates SET status='selected' WHERE status='scheduled' AND id IN "
                  "(SELECT candidate_id FROM posts WHERE status='missed')")
        due = c.execute("SELECT p.*, cd.source_handle, cd.media_id, cd.media_url, cd.kind AS ckind, cd.asset_id "
                        "FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
                        "WHERE p.status='scheduled' AND p.scheduled_utc<=? ORDER BY "
                        "CASE p.kind WHEN 'REELS' THEN 0 ELSE 1 END, p.scheduled_utc LIMIT ?",
                        (db.iso(now), MAX_PER_TICK)).fetchall()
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
            if p["ckind"] == "ORIGINAL":
                # Kendi urettigimiz video: yeniden kodlamadan indirip dogrudan Meta'ya yukler (2207076'ya karsi),
                # olmazsa ayni Release adresini video_url olarak dener.
                cid, tmp_asset = _post_video(p["kind"], url, p["caption"] or "", reencode=False, hosted_url=url)
            else:
                cid, tmp_asset = _post_video(p["kind"], url, p["caption"] or "")
            mid = graph.publish(cid)
            if tmp_asset:
                from . import original
                original.delete_asset(tmp_asset)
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
