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


def tick(force=None):
    db.init()
    results = {}
    mode = "DRY_RUN" if config.DRY_RUN else "LIVE"
