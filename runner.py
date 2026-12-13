"""Her 20 dakikada bir çalışan tek giriş noktası. Hangi işin vakti geldiğini kendisi belirler,
GitHub gecikmeleri/atlanan çalışmalar sorun olmasın diye 'son çalışma' kayıtlarına bakar."""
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


def prepare_pipeline():
    """Önce Reels, sonra Story için içerik hazırlar: kural eleme -> AI seçimi -> kuyruğa planlama."""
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
    results[name] = f"error {type(e).__name__}"
    log.error("job %s failed: %s", name, type(e).__name__)
    if n >= 3:
        notify.alert(f"'{name}' ardışık {n} kez hata verdi ({type(e).__name__}). Actions günlüğüne bakın.", urgent=True)


def tick(force=None):
    db.init()
    results = {}
    mode = "DRY_RUN" if config.DRY_RUN else "LIVE"
    # 1) Kaynakları topla (3 saatte bir), kuyruk azaldıysa hemen hazırla
    if force == "collect" or due("collect", every=timedelta(hours=3)):
        run_job("collect", collect.run, results)
        done("collect")
        force_prep = True
    else:
        force_prep = False
    # 2) Aktiflik verisi (günlük) ve hazırlık (günlük 03:30 UTC veya kuyruk azaldığında)
    if force == "audience" or due("audience", daily_at=(5, 0)):
        run_job("audience", schedule.refresh_audience, results)
        done("audience")
    if force == "plan" or force_prep or due("plan", daily_at=(3, 30)) or schedule.queue_size("REELS") < config.MIN_QUEUE // 2 + 1:
        run_job("prepare", prepare_pipeline, results)
        done("plan")
        prep = results.get("prepare")
        if isinstance(prep, tuple) and prep[1].get("REELS", 0) > 0:
            notify.alert(f"Kuyruk düşük: {prep[1]['REELS']} Reels slotu boş (yeterli uygun içerik yok).")
    # 3) Yayın: her çalışmada (AI gerekmez, hazır kuyruktan)
    if not force or force == "publish":
        run_job("publish", publish.tick, results)
    # 4) Moderasyon (30 dk), düşük öncelik
    if force == "moderate" or due("moderate", every=timedelta(minutes=28)):
        run_job("moderate", moderate.run, results)
        done("moderate")
    # 5) Performans (günlük)
    if force == "metrics" or due("metrics", daily_at=(5, 30)):
        run_job("metrics", metrics.run, results)
        done("metrics")
    # 6) Haftalık özgün içerik (Pazar 06:00 UTC)
    if force == "weekly" or due("weekly", weekly_at=(6, 6)):
        run_job("weekly", original.weekly, results)
        done("weekly")
    # 7) Sağlık kontrolü (Pazartesi)
    if force == "heartbeat" or due("heartbeat", weekly_at=(0, 4)):
        def hb():
            graph.me_ok()
            notify.alert(f"Sistem çalışıyor ({mode}). Kuyruk: {schedule.queue_size('REELS')} Reels, {schedule.queue_size('STORIES')} Story.")
            return "ok"
        run_job("heartbeat", hb, results)
        done("heartbeat")
    db.audit("tick", f"{mode} {results}")
    # günlük kısa özet (yalnızca DRY_RUN'da, gerçek rapor için)
    if config.DRY_RUN and due("report", daily_at=(18, 0)):
        with db.connect() as c:
            rows = c.execute("SELECT kind, scheduled_utc FROM posts WHERE status IN ('scheduled','dry') ORDER BY scheduled_utc LIMIT 12").fetchall()
        notify.alert("DRY_RUN raporu, planlanan gönderiler: " + "; ".join(f"{r['kind']} {r['scheduled_utc']}" for r in rows))
        done("report")
    for k, v in results.items():
        print(f"{k}: {v}")
    return results


def main(argv):
    force = argv[1] if len(argv) > 1 else None
    code = 0
    try:
        tick(force)
    except graph.GraphError as e:
        print("AUTH ERROR", e.code)
        notify.alert("Instagram token geçersiz. Yeni token alıp GitHub Secrets'ı güncelleyin.", urgent=True)
        code = 1
    if notify.URGENT_UNDELIVERED:
        print("URGENT (no notification channel):", len(notify.URGENT_UNDELIVERED))
        code = 1
    return code
