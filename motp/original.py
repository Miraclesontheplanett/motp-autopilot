"""Haftalık özgün içerik: AI fikir + bilgi doğrulama + lisanslı (Pixabay) video üzerine metin bindirme.
Gerçek gibi görünen AI üretimi sahte hayvan videosu ÜRETİLMEZ."""
import logging
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import httpx

from . import ai, config, db, media, metrics, tts
from .choose import _sanitize, _tags

log = logging.getLogger("original")
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"]

PLAN_SYS = """You plan original short-form content for the Instagram wildlife page @Miraclesontheplanett (US+Europe audience, English).
Given recent performance data, propose exactly 5 ideas for this week, varied in angle. Each idea is a "Did you know?"
or ranking/comparison reel built from STOCK nature footage with on-screen text. Only include facts you are highly
confident are true and widely documented; no exact numbers unless certain; no medical/political claims.
Return ONLY a JSON array of: {"title": str, "search_query": str (stock video search, e.g. "elephant herd"),
"lines": [3-4 short on-screen lines, each <=60 chars, first line is a curiosity hook, plain text, NO emojis],
"narration": str (a 35-55 word voiceover script, natural spoken English, same facts as the lines, starts with the hook, no emojis, no hashtags),
"question": str (comment-inviting question), "hashtags": [5-8], "story_text": str}."""

VERIFY_SYS = """You are a strict fact-checker for wildlife claims. Input: JSON array of ideas with on-screen lines and a narration script.
For each index return {"i": int, "ok": bool, "reason": str}. ok=false if any line is wrong, misleading, exaggerated,
or you are not highly confident, in the lines OR in the narration. Return ONLY a JSON array."""


def _font():
    for f in FONTS:
        if Path(f).exists():
            return f
    return None



EMOJI_RE = re.compile("[\U00010000-\U0010FFFF\u2190-\u21FF\u2300-\u23FF\u2460-\u24FF\u25A0-\u27BF\u2900-\u2BFF\uFE00-\uFE0F\u200D\u20E3]")


def _plain(s):
    """Videonun uzerine yazilacak metinden emoji/simge ayiklar (yazi tipinde olmayan karakter kare kutu olur)."""
    s = EMOJI_RE.sub("", s or "")
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"').replace("\u2013", "-").replace("\u2014", "-")
    return " ".join(s.split())


def captions_on():
    p = config.DATA_DIR / "captions.txt"
    try:
        return not (p.exists() and p.read_text(encoding="utf-8").strip().lower() in ("off", "0", "no", "hayir"))
    except Exception:
        return True


def _narration(idea):
    n = _plain(_sanitize(idea.get("narration") or ""))
    if len(n.split()) < 12:
        parts = [_plain(_sanitize(l)) for l in idea["lines"][:4]]
        n = " ".join(x if x[-1] in ".?!" else x + "." for x in parts if x)
    return n


AI_TAGS = {"ai generated", "ai-generated", "aigenerated", "artificial intelligence", "midjourney", "generated", "ai"}
MAX_CLIP_BYTES = 200 * 1024 * 1024


def _pixabay(query, skip_ids=()):
    """Pixabay'dan hareketli, konuyla ilgili, yapay zeka etiketi olmayan bir klip bulur.
    Dondurur: (hit, indirme_adresi) ya da (None, None)."""
    r = httpx.get("https://pixabay.com/api/videos/",
                  params={"key": config.PIXABAY_API_KEY, "q": query[:100], "video_type": "film",
                          "per_page": 20, "safesearch": "true"},
                  timeout=30)
    r.raise_for_status()
    words = [w for w in re.findall(r"[a-z]+", query.lower()) if len(w) > 3]
    for v in r.json().get("hits", []):
        if v.get("id") in skip_ids:
            continue
        if not (8 <= (v.get("duration") or 0) <= 60):
            continue
        tags = {t.strip() for t in (v.get("tags") or "").lower().split(",")}
        if tags & AI_TAGS:
            continue
        # konuyla ilgisiz klipleri ele: aranan kelimelerden en az biri etiketlerde gecmeli
        if words and not any(w.rstrip("s") in (v.get("tags") or "").lower() for w in words):
            continue
        files = [f for f in (v.get("videos") or {}).values()
                 if isinstance(f, dict) and f.get("url") and (f.get("height") or 0) >= 1080
                 and 0 < (f.get("size") or 0) <= MAX_CLIP_BYTES]
        if files:
            best = max(files, key=lambda f: f["height"])
            return v, best["url"]
    return None, None


def render(lines, src_url, out, narration=None):
    """1080x1920 dikey video. narration verilirse sabit marka sesiyle seslendirilir; sure sese gore ayarlanir."""
    font = _font()
    tmp = Path(out).parent
    raw = media.download(src_url, tmp)
    lines = [x for x in (_plain(l)[:60] for l in lines) if x]
    wav = None
    if narration:
        wav = tmp / "voice.wav"
        tts.speak(narration, wav)
        total = min(max(tts.duration(wav) + 1.0, 8.0), 55.0)
    else:
        total = min(4.0 * len(lines), 20.0)
    filt = ["scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"]
    if captions_on() and lines:
        weights = [max(len(x), 10) for x in lines]
        span, t0 = total - 0.5, 0.0
        for i, line in enumerate(lines):
            tf = tmp / f"t{i}.txt"
            tf.write_text(textwrap.fill(line, 20), encoding="utf-8")
            t1 = t0 + span * weights[i] / sum(weights)
            fp = f":fontfile={font}" if font else ""
            filt.append(f"drawtext=textfile={tf}{fp}:expansion=none:fontsize=58:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=24:"
                        f"x=(w-text_w)/2:y=h*0.60:enable='between(t,{t0:.2f},{t1:.2f})'")
            t0 = t1
    cmd = ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(raw)]
    if wav:
        cmd += ["-i", str(wav), "-map", "0:v:0", "-map", "1:a:0",
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,apad", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += ["-t", f"{total:.2f}", "-vf", ",".join(filt),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, timeout=600)


# ---- barındırma: public deponun Release dosyası (Meta'nın indirebilmesi için herkese açık adres) ----
def upload_asset(path, name):
    if not (config.GITHUB_TOKEN and config.GITHUB_REPOSITORY):
        raise RuntimeError("GITHUB_TOKEN/GITHUB_REPOSITORY missing")
    h = {"Authorization": f"Bearer {config.GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{config.GITHUB_REPOSITORY}"
    rel = httpx.post(f"{api}/releases", headers=h, json={"tag_name": name, "name": name, "prerelease": True}, timeout=30)
    rel.raise_for_status()
    rj = rel.json()
    up = rj["upload_url"].split("{")[0] + f"?name={name}.mp4"
    with open(path, "rb") as f:
        a = httpx.post(up, headers={**h, "Content-Type": "video/mp4"}, content=f.read(), timeout=300)
    a.raise_for_status()
    return a.json()["browser_download_url"], str(rj["id"]) + ":" + name


def delete_asset(asset_id):
    try:
        rid, tag = asset_id.split(":", 1)
        h = {"Authorization": f"Bearer {config.GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
        api = f"https://api.github.com/repos/{config.GITHUB_REPOSITORY}"
        httpx.delete(f"{api}/releases/{rid}", headers=h, timeout=30)
        httpx.delete(f"{api}/git/refs/tags/{tag}", headers=h, timeout=30)
    except Exception:
        log.warning("asset cleanup failed")


def weekly():
    if not config.PIXABAY_API_KEY:
        return 0
    ideas = ai.complete_json(PLAN_SYS, "Recent performance:\n" + str(metrics.summary()))
    ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
    verdict = ai.complete_json(VERIFY_SYS, str([{"i": n, "lines": i["lines"], "narration": i.get("narration", "")} for n, i in enumerate(ideas)]))
    good = {int(v["i"]) for v in verdict if isinstance(v, dict) and v.get("ok") is True}
    made = 0
    for n, idea in enumerate(ideas):
        if n not in good:
            continue
        try:
            vid, link = _pixabay(idea["search_query"])
            if not link:
                continue
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "out.mp4"
                render([_sanitize(x) for x in idea["lines"][:4]], link, out, narration=_narration(idea))
                tag = f"orig-{db.now().strftime('%Y%m%d%H%M%S')}-{n}"
                url, asset = upload_asset(out, tag)
        except Exception as e:
            log.warning("original %s failed: %s", n, type(e).__name__)
            continue
        credit = f"Footage by {vid.get('user') or 'Pixabay creator'} / Pixabay"
        with db.connect() as c:
            cur = c.execute(
                "INSERT INTO candidates(source_handle,media_id,permalink,caption,media_url,kind,credit,ts,status,asset_id,created_at,ratio) "
                "VALUES('original',?,?,?,?,'ORIGINAL',?,?,'selected',?,?,?)",
                (tag, vid.get("pageURL"), idea.get("title", ""), url, credit, db.iso(), asset, db.iso(), 3.0))
            c.execute("INSERT INTO ai_scores(candidate_id,score,reasoning,hook,question,hashtags,story_text) VALUES(?,?,?,?,?,?,?)",
                      (cur.lastrowid, 9.0, "original verified", _plain(_sanitize(idea["lines"][0])),
                       _sanitize(idea.get("question")) or "What do you think?", " ".join(_tags(idea.get("hashtags"))),
                       _sanitize(idea.get("story_text")) or "Did you know?"))
        made += 1
    db.audit("original_weekly", f"made={made}")
    return made


# Dogrulanmis, herkesce bilinen yedek fikir (sadece onizleme icin, AI yokken).
FALLBACK_IDEA = {"title": "Octopus hearts", "search_query": "octopus",
                 "lines": ["Did you know?", "Octopuses have three hearts", "Two pump blood to the gills", "One pumps it to the body"],
                 "question": "Which sea creature fascinates you most?",
                 "hashtags": ["#octopus", "#oceanlife", "#didyouknow", "#wildlife", "#nature"],
                 "story_text": "Did you know? Octopuses have three hearts."}


def sample():
    """ONIZLEME: tek bir ornek video uretir, hicbir yere yuklemez/paylasmaz/kuyruga eklemez.
    Dosyalar 'preview' klasorune yazilir; workflow bunu 'preview' adli artifact olarak saklar."""
    if not config.PIXABAY_API_KEY:
        raise RuntimeError("PIXABAY_API_KEY bos: GitHub Secrets'a ekleyin ve autopilot.yml'de tanimli olsun")
    note = "AI fikri + dogrulama"
    try:
        ideas = ai.complete_json(PLAN_SYS, "Recent performance:\n" + str(metrics.summary()))
        ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
        verdict = ai.complete_json(VERIFY_SYS, str([{"i": n, "lines": i["lines"], "narration": i.get("narration", "")} for n, i in enumerate(ideas)]))
        good = {int(v["i"]) for v in verdict if isinstance(v, dict) and v.get("ok") is True}
        ideas = [i for n, i in enumerate(ideas) if n in good]
    except ai.AIUnavailable:
        ideas = []
    if not ideas:
        ideas, note = [FALLBACK_IDEA], "YEDEK fikir (AI yok/dogrulama gecmedi)"
    preview = config.ROOT / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    for idea in ideas:
        vid, link = _pixabay(idea["search_query"])
        if not link:
            continue
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out.mp4"
            render([_sanitize(x) for x in idea["lines"][:4]], link, out, narration=_narration(idea))
            shutil.copy(out, preview / "sample.mp4")
        info = [f"title: {idea.get('title')}", f"fikir kaynagi: {note}",
                "lines:"] + [f"  - {x}" for x in idea["lines"][:4]] + [
                f"question: {idea.get('question')}", f"hashtags: {idea.get('hashtags')}",
                f"klip sayfasi (kontrol edin): {vid.get('pageURL')}", f"klip sahibi: {vid.get('user')}",
                f"klip etiketleri: {vid.get('tags')}"]
        (preview / "sample.txt").write_text("\n".join(info), encoding="utf-8")
        return f"sample ok ({note}): {vid.get('pageURL')}"
    raise RuntimeError("Pixabay'da uygun klip bulunamadi (konu/sure/cozunurluk/etiket filtreleri)")
