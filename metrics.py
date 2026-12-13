"""Yayınlanan gönderilerin performansı (haftalık plan bunlardan öğrenir)."""
from datetime import timedelta

from . import db, graph


def run():
    since = db.iso(db.now() - timedelta(days=14))
    with db.connect() as c:
        posts = c.execute("SELECT id, ig_media_id FROM posts WHERE status='posted' AND ig_media_id IS NOT NULL "
                          "AND posted_at>?", (since,)).fetchall()
    n = 0
    for p in posts:
        try:
            data = graph.media_insights(p["ig_media_id"])
        except graph.GraphError as e:
            if e.is_auth:
                raise
            continue
        vals = {d["name"]: (d.get("values") or [{}])[0].get("value", 0) for d in data}
        with db.connect() as c:
            c.execute("INSERT OR REPLACE INTO metrics(post_id,reach,saves,shares,likes,comments,at) VALUES(?,?,?,?,?,?,?)",
                      (p["id"], vals.get("reach", 0), vals.get("saved", 0), vals.get("shares", 0),
                       vals.get("likes", 0), vals.get("comments", 0), db.iso()))
        n += 1
    return n


def summary(limit=8):
    with db.connect() as c:
        rows = c.execute("SELECT p.kind, substr(p.caption,1,80) cap, m.reach, m.saves, m.shares, m.comments "
                         "FROM metrics m JOIN posts p ON p.id=m.post_id ORDER BY m.reach DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
