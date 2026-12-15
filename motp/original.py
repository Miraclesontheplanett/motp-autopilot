"""Haftalık özgün içerik: AI fikir + bilgi doğrulama + lisanslı (Pixabay) video üzerine metin bindirme.
Gerçek gibi görünen AI üretimi sahte hayvan videosu ÜRETİLMEZ."""
import json
import logging
import random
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
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]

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
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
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


def _used_pixabay_ids():
    raw = db.kv_get("used_pixabay_ids", "[]")
    try:
        data = json.loads(raw)
        return {int(x) for x in data if str(x).isdigit()}
    except Exception:
        return set()


def _mark_pixabay_used(vid_id):
    if not vid_id:
        return
    used = _used_pixabay_ids()
    used.add(int(vid_id))
    trimmed = sorted(used)[-500:]
    db.kv_set("used_pixabay_ids", json.dumps(trimmed))


def _pixabay(query, skip_ids=None):
    """Pixabay'dan once kullanilmamis, AI etiketi olmayan uygun bir klip bulur.
    Dondurur: (hit, indirme_adresi) ya da (None, None)."""
    blocked = set(skip_ids or ()) | _used_pixabay_ids()
    words = [w for w in re.findall(r"[a-z]+", query.lower()) if len(w) > 3]

    def _search(q_text, min_h, strict_tags, per_page=25):
        r = httpx.get(
            "https://pixabay.com/api/videos/",
            params={
                "key": config.PIXABAY_API_KEY,
                "q": q_text[:100],
                "video_type": "film",
                "per_page": per_page,
                "safesearch": "true",
            },
            timeout=30,
        )
        r.raise_for_status()
        matches = []
        for v in r.json().get("hits", []):
            vid_id = v.get("id")
            if vid_id in blocked:
                continue
            if not (8 <= (v.get("duration") or 0) <= 60):
                continue
            tags_str = (v.get("tags") or "").lower()
            tags = {t.strip() for t in tags_str.split(",")}
            if tags & AI_TAGS:
                continue
            if strict_tags and words and not any(w.rstrip("s") in tags_str for w in words):
                continue
            files = [
                f for f in (v.get("videos") or {}).values()
                if isinstance(f, dict) and f.get("url") and (f.get("height") or 0) >= min_h
                and 0 < (f.get("size") or 0) <= MAX_CLIP_BYTES
            ]
            if files:
                best = max(files, key=lambda f: f["height"])
                matches.append((v, best["url"]))
        return matches

    # 1. Asama: 1080p+ ve etiket eslesmeli arama
    strict_hits = _search(query, min_h=1080, strict_tags=True, per_page=25)
    if strict_hits:
        return random.choice(strict_hits)

    # 2. Asama: Bulunamazsa 720p+ ve daha genis etiketlerle yedek arama
    relaxed_hits = _search(query, min_h=720, strict_tags=False, per_page=40)
    if relaxed_hits:
        return random.choice(relaxed_hits)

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
        _mark_pixabay_used(vid.get("id"))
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


# Dogrulanmis, herkesce bilinen yedek fikir havuzu (AI yokken veya dogrulama gecmediginde).
FALLBACK_IDEAS = [
    {
        "title": "Octopus hearts",
        "search_query": "octopus underwater",
        "lines": [
            "Did you know?",
            "Octopuses have three hearts",
            "Two pump blood to the gills",
            "One pumps it to the body",
        ],
        "question": "Which sea creature fascinates you most?",
        "hashtags": ["#octopus", "#oceanlife", "#didyouknow", "#wildlife", "#nature"],
        "story_text": "Did you know? Octopuses have three hearts.",
    },
    {
        "title": "Arctic foxes in snow",
        "search_query": "arctic fox snow",
        "lines": [
            "Did you know?",
            "Arctic foxes change coat color",
            "White in winter, brown in summer",
            "Built for subzero survival",
        ],
        "question": "Would you survive an Arctic winter?",
        "hashtags": ["#arcticfox", "#wildlife", "#naturefacts", "#winter", "#animals"],
        "story_text": "Arctic foxes switch coat colors with the seasons.",
    },
    {
        "title": "Sea turtles gliding",
        "search_query": "sea turtle underwater",
        "lines": [
            "Did you know?",
            "Sea turtles navigate vast oceans",
            "Many return to natal beaches",
            "Guided by Earth's magnetic field",
        ],
        "question": "Have you ever seen a sea turtle up close?",
        "hashtags": ["#seaturtle", "#ocean", "#marinewildlife", "#didyouknow", "#nature"],
        "story_text": "Sea turtles use Earth's magnetic field to navigate.",
    },
    {
        "title": "Eagle soaring high",
        "search_query": "eagle flying",
        "lines": [
            "Did you know?",
            "Eagles ride rising warm air",
            "Thermal currents lift them effortlessly",
            "Saving energy over long distances",
        ],
        "question": "Which bird of prey is your favorite?",
        "hashtags": ["#eagle", "#birds", "#wildlife", "#nature", "#sky"],
        "story_text": "Eagles use thermal updrafts to soar for hours.",
    },
    {
        "title": "Dolphins riding waves",
        "search_query": "dolphins ocean waves",
        "lines": [
            "Did you know?",
            "Dolphins use signature whistles",
            "Each acts like a personal name",
            "Helping pods stay connected",
        ],
        "question": "What amazes you most about dolphins?",
        "hashtags": ["#dolphins", "#oceanlife", "#wildlife", "#didyouknow", "#nature"],
        "story_text": "Dolphins use unique whistles to identify each other.",
    },
]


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
        ideas = random.sample(FALLBACK_IDEAS, k=min(3, len(FALLBACK_IDEAS)))
        note = "YEDEK fikir (AI yok/dogrulama gecmedi)"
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
        _mark_pixabay_used(vid.get("id"))
        info = [f"title: {idea.get('title')}", f"fikir kaynagi: {note}",
                "lines:"] + [f"  - {x}" for x in idea["lines"][:4]] + [
                f"question: {idea.get('question')}", f"hashtags: {idea.get('hashtags')}",
                f"klip sayfasi (kontrol edin): {vid.get('pageURL')}", f"klip sahibi: {vid.get('user')}",
                f"klip etiketleri: {vid.get('tags')}"]
        (preview / "sample.txt").write_text("\n".join(info), encoding="utf-8")
        return f"sample ok ({note}): {vid.get('pageURL')}"
    raise RuntimeError("Pixabay'da uygun klip bulunamadi (konu/sure/cozunurluk/etiket filtreleri)")
