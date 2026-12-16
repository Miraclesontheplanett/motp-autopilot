"""Her calismada hangi isin vakti geldiyse onu yapar."""
import logging
import sys
from datetime import timedelta

from . import ai, collect, config, db, graph, metrics, moderate, notify, original, publish, rules, schedule, choose

log = logging.getLogger("runner")


def due(key, every=None, daily_at=None, weekly_at=None):
    now = db.now()
    last = db.kv_get("last_" + key)
    last_dt = db.parse_iso(last) if last else None
    if every is not None:
        return last_dt is None or now - last_dt >= every
    if daily_at is not None:
        target = now.replace(hour=daily_at[0], minute=daily_at[1], second=0, microsecond=0)
        return now >= target and (last_dt is None or last_dt < target)
    if weekly_at is not None:
        wd, h = weekly_at
        target = (now - timedelta(days=(now.weekday() - wd) % 7)).replace(hour=h, minute=0, second=0, microsecond=0)
        return now >= target and (last_dt is None or last_dt < target)
    return False


def done(key):
    db.kv_set("last_" + key, db.iso())


def reset_fallback():
    """Sablonla hazirlanmis (AI'siz) kuyrugu temizler, adaylari yeniden puanlanmak uzere geri koyar."""
    with db.connect() as c:
        ids = [r[0] for r in c.execute("SELECT candidate_id FROM ai_scores WHERE fallback=1")]
        for i in ids:
            c.execute("UPDATE posts SET status='cancelled' WHERE candidate_id=? AND status='scheduled'", (i,))
            c.execute("UPDATE candidates SET status='shortlisted' WHERE id=? AND status IN ('scheduled','selected','review')", (i,))
            c.execute("DELETE FROM ai_scores WHERE candidate_id=?", (i,))
    return len(ids)


def prepare_pipeline():
    rules.run()
    _, fallback = choose.run()
    created, short = schedule.plan()
    return created, short, fallback


def run_job(name, fn, results):
    try:
        results[name] = fn()
        db.kv_set("fail_" + name, "0")
    except graph.GraphError as e:
        if e.is_auth:
            raise
        _fail(name, e, results)
    except ai.AIUnavailable as e:
        results[name] = f"ai unavailable: {e}"
    except Exception as e:
        _fail(name, e, results)


def _fail(name, e, results):
    n = int(db.kv_get("fail_" + name, "0")) + 1
    db.kv_set("fail_" + name, n)
    results[name] = f"error {type(e).__name__}: {str(e)[:150]}"
    print(f"JOB ERROR {name}: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    if n >= 3:
        notify.alert(f"'{name}' ardisik {n} kez hata verdi ({type(e).__name__}). Actions gunlugune bakin.", urgent=True)


def print_queue():
    """Kuyruktaki gonderileri gunluge yazar (sadece sayilar/zamanlar, icerik yok)."""
    with db.connect() as c:
        rows = c.execute(
            "SELECT id, kind, scheduled_utc, attempts, error FROM posts WHERE status='scheduled' ORDER BY scheduled_utc"
        ).fetchall()
    with db.connect() as c:
        mix = c.execute(
            "SELECT cd.kind AS k, p.kind AS pk, COUNT(*) n FROM posts p JOIN candidates cd ON cd.id=p.candidate_id "
            "WHERE p.status IN ('posted','scheduled','dry') AND p.scheduled_utc>=datetime('now','-30 day') GROUP BY cd.kind, p.kind").fetchall()
    orig = sum(m["n"] for m in mix if m["k"] == "ORIGINAL")
    raw = sum(m["n"] for m in mix if m["k"] != "ORIGINAL")
    raw_reels = sum(m["n"] for m in mix if m["k"] != "ORIGINAL" and m["pk"] == "REELS")
    print(f"mix30d: original={orig} raw={raw} raw_reels={raw_reels}/{config.RAW_REELS_PER_30D}")
    print(f"queued: {len(rows)} -> " + ", ".join(
        f"#{r['id']} {r['kind']}@{r['scheduled_utc']} (try={r['attempts']}, err={r['error']})" for r in rows
    ))


def tick(force=None):
    db.init()
    results = {}
    mode = "DRY_RUN" if config.DRY_RUN else "LIVE"
    if force == "collect" or due("collect", every=timedelta(hours=3)):
        run_job("collect", collect.run, results)
        done("collect")
        force_prep = True
    else:
        force_prep = False
    if force == "audience" or due("audience", daily_at=(5, 0)):
        run_job("audience", schedule.refresh_audience, results)
        done("audience")
    if force == "plan":
        run_job("reset", reset_fallback, results)
    if force == "plan" or force_prep or due("plan", daily_at=(3, 30)) or schedule.queue_size("REELS") < config.MIN_QUEUE // 2 + 1:
        run_job("prepare", prepare_pipeline, results)
        done("plan")
        prep = results.get("prepare")
        if isinstance(prep, tuple) and prep[1].get("REELS", 0) > 0:
            notify.alert(f"Kuyruk dusuk: {prep[1]['REELS']} Reels slotu bos (yeterli uygun icerik yok).")
    if not force or force == "publish":
        run_job("publish", publish.tick, results)
    if force == "moderate" or due("moderate", every=timedelta(minutes=28)):
        run_job("moderate", moderate.run, results)
        done("moderate")
    if force == "metrics" or due("metrics", daily_at=(5, 30)):
        run_job("metrics", metrics.run, results)
        done("metrics")
    if force == "sample":
        run_job("sample", original.sample, results)
    if force in ("weekly", "originals") or due("originals", every=timedelta(hours=5)):
        run_job("originals", original.replenish, results)
        done("originals")
    if force == "heartbeat" or due("heartbeat", weekly_at=(0, 4)):
        def hb():
            graph.me_ok()
            notify.alert(f"Sistem calisiyor ({mode}). Kuyruk: {schedule.queue_size('REELS')} Reels, {schedule.queue_size('STORIES')} Story.")
            return "ok"
        run_job("heartbeat", hb, results)
        done("heartbeat")
    db.audit("tick", f"{mode} {results}")
    if config.DRY_RUN and due("report", daily_at=(18, 0)):
        with db.connect() as c:
            rows = c.execute("SELECT kind, scheduled_utc FROM posts WHERE status IN ('scheduled','dry') ORDER BY scheduled_utc LIMIT 12").fetchall()
        notify.alert("DRY_RUN raporu, planlanan gonderiler: " + "; ".join(f"{r['kind']} {r['scheduled_utc']}" for r in rows))
        done("report")
    for k, v in results.items():
        print(f"{k}: {v}")
    print_queue()
    return results


def main(argv):
    force = argv[1] if len(argv) > 1 and argv[1] else None
    code = 0
    try:
        tick(force)
    except graph.GraphError as e:
        print("AUTH ERROR", e.code)
        notify.alert("Instagram token gecersiz. Yeni token alip GitHub Secrets'i guncelleyin.", urgent=True)
        code = 1
    if notify.URGENT_UNDELIVERED:
        print("URGENT (no notification channel):", len(notify.URGENT_UNDELIVERED))
        code = 1
    return code
