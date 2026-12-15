"""Akıllı zamanlama (takipçi aktifliği) + öncelikli kuyruk planlama.
Öncelik: önce Reels slotları dolar, sonra Story slotları."""
import logging
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, db, graph
from .choose import build_caption

log = logging.getLogger("schedule")

# Veri yokken ABD + Avrupa çakışmasına göre varsayılan ağırlıklar (UTC saat)
DEFAULT_CURVE = {8: .4, 9: .3, 10: .3, 11: .35, 12: .5, 13: .6, 14: .8, 15: 1.0, 16: .8, 17: .75,
                 18: .9, 19: 1.0, 20: .9, 21: .7, 22: .6, 23: .5, 0: .5, 1: .4}


def refresh_audience():
    """online_followers -> audience(weekday, hour_utc). Hata olursa varsayılan eğri kullanılır."""
    try:
        data = graph.online_followers()
    except graph.GraphError as e:
        if e.is_auth:
            raise
        return 0
    tz = ZoneInfo(config.INSIGHTS_TZ)
    n = 0
    with db.connect() as c:
        for d in data:
            for v in d.get("values", []):
                try:
                    end = datetime.strptime(v["end_time"], "%Y-%m-%dT%H:%M:%S%z")
                except (KeyError, ValueError):
                    continue
                day = end.astimezone(tz).date()
                for h, val in (v.get("value") or {}).items():
                    local = datetime(day.year, day.month, day.day, int(h), tzinfo=tz)
                    u = local.astimezone(ZoneInfo("UTC"))
                    row = c.execute("SELECT value FROM audience WHERE weekday=? AND hour_utc=?", (u.weekday(), u.hour)).fetchone()
                    nv = float(val) if not row else 0.8 * row["value"] + 0.2 * float(val)
                    c.execute("INSERT INTO audience(weekday,hour_utc,value) VALUES(?,?,?) "
                              "ON CONFLICT(weekday,hour_utc) DO UPDATE SET value=?", (u.weekday(), u.hour, nv, nv))
                    n += 1
    db.audit("audience", f"{n} points")
    return n


def _scores(weekday):
    with db.connect() as c:
        rows = c.execute("SELECT hour_utc, value FROM audience WHERE weekday=?", (weekday,)).fetchall()
    if len(rows) >= 18:
        mx = max(r["value"] for r in rows) or 1
        return {r["hour_utc"]: r["value"] / mx for r in rows}
    return {h: DEFAULT_CURVE.get(h, 0.05) for h in range(24)}


def pick_hours(day, n, avoid=(), gap=4):
    sc = _scores(day.weekday())
    chosen = []
    for h, _ in sorted(sc.items(), key=lambda x: -x[1]):
        if len(chosen) == n:
            break
        if all(abs(h - x) >= gap for x in chosen) and all(abs(h - a) >= 2 for a in avoid):
            chosen.append(h)
    return sorted(chosen)


def _slot_time(day, hour):
    rnd = random.Random(f"{day}-{hour}")
    return datetime(day.year, day.month, day.day, hour, rnd.randint(3, 50), tzinfo=ZoneInfo("UTC"))


def queue_size(kind=None):
    q = "SELECT COUNT(*) FROM posts WHERE status='scheduled' AND scheduled_utc>?"
    args = [db.iso()]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    with db.connect() as c:
        return c.execute(q, args).fetchone()[0]


def _raw_reels_30d(c, now):
    since = db.iso(now - timedelta(days=30))
    return c.execute(
        "SELECT COUNT(*) FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
        "WHERE p.kind='REELS' AND cd.kind!='ORIGINAL' AND p.status IN ('scheduled','posted','publishing','dry') "
        "AND p.scheduled_utc>=?", (since,)).fetchone()[0]


def _best_candidate(c, day_str, taken_originals, kind="REELS", raw_ok=True):
    rows = c.execute(
        "SELECT cd.*, a.score AS ai_score FROM candidates cd JOIN ai_scores a ON a.candidate_id=cd.id "
        "WHERE cd.status='selected' AND cd.source_handle NOT IN (SELECT handle FROM sources WHERE blocked=1) AND cd.id NOT IN "
        " (SELECT candidate_id FROM posts WHERE status IN ('scheduled','publishing','posted','dry')) "
        "ORDER BY a.score DESC, cd.ratio DESC").fetchall()
    for r in rows:
        if r["kind"] == "ORIGINAL" and taken_originals.get(day_str, 0) >= config.ORIGINALS_PER_DAY:
            continue
        if kind == "REELS" and r["kind"] != "ORIGINAL" and not raw_ok:
            continue   # ham Reels ust sinirina ulasildi: Instagram'in orijinallik kuralini korumak icin
        return r
    return None


def plan(horizon_days=3):
    """Önümüzdeki günler için Reels ve Story slotlarını doldurur. Önce Reels."""
    now = db.now()
    created = 0
    short = {"REELS": 0, "STORIES": 0}
    with db.connect() as c:
        originals_day = {}
        for r in c.execute(
                "SELECT substr(p.scheduled_utc,1,10) d, COUNT(*) n FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
                "WHERE cd.kind='ORIGINAL' AND p.status IN ('scheduled','posted','dry','publishing') GROUP BY d"):
            originals_day[r["d"]] = r["n"]
        raw_used = _raw_reels_30d(c, now)
        for off in range(horizon_days):
            day = (now + timedelta(days=off)).date()
            ds = day.isoformat()
            reel_hours = pick_hours(day, config.REELS_PER_DAY, gap=5)
            story_hours = pick_hours(day, config.STORIES_PER_DAY, avoid=reel_hours, gap=3)
            for kind, hours in (("REELS", reel_hours), ("STORIES", story_hours)):
                existing = [db.parse_iso(r["scheduled_utc"]) for r in c.execute(
                    "SELECT scheduled_utc FROM posts WHERE kind=? AND substr(scheduled_utc,1,10)=? "
                    "AND status IN ('scheduled','publishing','posted','dry')", (kind, ds))]
                for h in hours:
                    when = _slot_time(day, h)
                    if when < now + timedelta(minutes=25):
                        continue
                    if any(abs((e - when).total_seconds()) < 2 * 3600 for e in existing):
                        continue
                    cand = _best_candidate(c, ds, originals_day, kind, raw_ok=raw_used < config.RAW_REELS_PER_30D)
                    if not cand:
                        short[kind] += 1
                        continue
                    ai_row = c.execute("SELECT * FROM ai_scores WHERE candidate_id=?", (cand["id"],)).fetchone()
                    cap = build_caption(cand, ai_row) if kind == "REELS" else (ai_row["story_text"] or "")
                    c.execute("INSERT INTO posts(candidate_id,kind,caption,scheduled_utc) VALUES(?,?,?,?)",
                              (cand["id"], kind, cap, db.iso(when)))
                    c.execute("UPDATE candidates SET status='scheduled' WHERE id=?", (cand["id"],))
                    existing.append(when)
                    if cand["kind"] == "ORIGINAL":
                        originals_day[ds] = originals_day.get(ds, 0) + 1
                    elif kind == "REELS":
                        raw_used += 1
                    created += 1
    db.audit("plan", f"created={created} short={short}")
    return created, short
