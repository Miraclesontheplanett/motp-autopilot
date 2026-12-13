"""Aşama 1: ucuz, kural tabanlı ön eleme (AI çağrısı yok)."""
import re
from datetime import timedelta

from . import config, db

BANNED = ["porn", "sex", "nude", "nsfw", "gore", "torture", "cruelty", "abuse", "dead body", "trophy hunt",
          "giveaway", "promo code", "discount code", "link in bio", "#ad", "#sponsored", "paid partnership",
          "sponsored by", "shop now", "buy now"]


def _key(caption):
    s = re.sub(r"[^a-z0-9 ]", "", (caption or "").lower())
    return " ".join(s.split())[:60]


def run():
    since = db.iso(db.now() - timedelta(days=30))
    recent_src = db.iso(db.now() - timedelta(days=3))
    with db.connect() as c:
        keys = {_key(r["caption"]) for r in c.execute(
            "SELECT caption FROM candidates WHERE status IN ('scheduled','posted','selected') AND created_at>?", (since,))}
        keys.discard("")
        recent = {r["source_handle"] for r in c.execute(
            "SELECT DISTINCT cd.source_handle FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
            "WHERE p.status IN ('scheduled','posted','dry') AND p.scheduled_utc>?", (recent_src,))}
        blocked = {r["handle"] for r in c.execute("SELECT handle FROM sources WHERE blocked=1")}
        rows = c.execute("SELECT * FROM candidates WHERE status='new'").fetchall()
        ok = bad = 0
        for r in rows:
            why = []
            text = (r["caption"] or "").lower()
            if r["source_handle"] in blocked:
                why.append("source blocked")
            if r["kind"] != "ORIGINAL":
                if r["ratio"] < config.MIN_RATIO:
                    why.append("low engagement ratio")
                if not r["media_url"]:
                    why.append("no media url")
                if r["source_handle"] in recent:
                    why.append("source used recently")
            if any(b in text for b in BANNED):
                why.append("banned keyword")
            k = _key(r["caption"])
            if k and k in keys:
                why.append("duplicate caption")
            if why:
                c.execute("UPDATE candidates SET status='rejected', reject_reason=? WHERE id=?", ("; ".join(why), r["id"]))
                bad += 1
            else:
                c.execute("UPDATE candidates SET status='shortlisted' WHERE id=?", (r["id"],))
                if k:
                    keys.add(k)
                recent.add(r["source_handle"])
                ok += 1
    db.audit("stage1", f"passed={ok} rejected={bad}")
    return ok, bad
