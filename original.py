"""Haftalık özgün içerik: AI fikir + bilgi doğrulama + lisanslı (Pexels) video üzerine metin bindirme.
Gerçek gibi görünen AI üretimi sahte hayvan videosu ÜRETİLMEZ."""
import logging
import subprocess
import tempfile
from pathlib import Path

import httpx

from . import ai, config, db, metrics
from .choose import _sanitize, _tags

log = logging.getLogger("original")
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"]

PLAN_SYS = """You plan original short-form content for the Instagram wildlife page @Miraclesontheplanett (US+Europe audience, English).
Given recent performance data, propose exactly 5 ideas for this week, varied in angle. Each idea is a "Did you know?"
or ranking/comparison reel built from STOCK nature footage with on-screen text. Only include facts you are highly
confident are true and widely documented; no exact numbers unless certain; no medical/political claims.
Return ONLY a JSON array of: {"title": str, "search_query": str (stock video search, e.g. "elephant herd"),
"lines": [3-4 short on-screen lines, each <=60 chars, first line is a curiosity hook],
"question": str (comment-inviting question), "hashtags": [5-8], "story_text": str}."""

VERIFY_SYS = """You are a strict fact-checker for wildlife claims. Input: JSON array of ideas with on-screen lines.
For each index return {"i": int, "ok": bool, "reason": str}. ok=false if any line is wrong, misleading, exaggerated,
or you are not highly confident. Return ONLY a JSON array."""


def _font():
    for f in FONTS:
        if Path(f).exists():
            return f
    return None


def _pexels(query):
    r = httpx.get("https://api.pexels.com/videos/search",
                  params={"query": query, "orientation": "portrait", "per_page": 8, "size": "medium"},
                  headers={"Authorization": config.PEXELS_API_KEY}, timeout=30)
    r.raise_for_status()
    for v in r.json().get("videos", []):
        if not (8 <= (v.get("duration") or 0) <= 40):
            continue
        files = sorted([f for f in v["video_files"] if f.get("file_type") == "video/mp4" and (f.get("height") or 0) >= 1080],
                       key=lambda f: f["height"])
        if files:
            return v, files[0]["link"]
    return None, None


def render(lines, src_url, out):
    font = _font()
    tmp = Path(out).parent
    with httpx.stream("GET", src_url, timeout=120, follow_redirects=True) as r:
        r.raise_for_status()
        raw = tmp / "src.mp4"
        with open(raw, "wb") as f:
            for ch in r.iter_bytes(1 << 20):
                f.write(ch)
    seg = 4.0
    total = min(seg * len(lines), 20.0)
    filt = ["scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"]
    for i, line in enumerate(lines):
        tf = tmp / f"t{i}.txt"
        tf.write_text(line, encoding="utf-8")
        s, e = i * seg, min((i + 1) * seg, total)
        fp = f":fontfile={font}" if font else ""
        filt.append(f"drawtext=textfile={tf}{fp}:fontsize=64:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=24:"
                    f"x=(w-text_w)/2:y=h*0.68:enable='between(t,{s},{e})'")
    cmd = ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(raw), "-t", str(total), "-vf", ",".join(filt),
           "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, timeout=300)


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
    if not config.PEXELS_API_KEY:
        return 0
    ideas = ai.complete_json(PLAN_SYS, "Recent performance:\n" + str(metrics.summary()))
    ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
    verdict = ai.complete_json(VERIFY_SYS, str([{"i": n, "lines": i["lines"]} for n, i in enumerate(ideas)]))
    good = {int(v["i"]) for v in verdict if isinstance(v, dict) and v.get("ok") is True}
    made = 0
    for n, idea in enumerate(ideas):
        if n not in good:
            continue
        try:
            vid, link = _pexels(idea["search_query"])
            if not link:
                continue
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "out.mp4"
                render([_sanitize(x)[:60] for x in idea["lines"][:4]], link, out)
                tag = f"orig-{db.now().strftime('%Y%m%d%H%M%S')}-{n}"
                url, asset = upload_asset(out, tag)
        except Exception as e:
            log.warning("original %s failed: %s", n, type(e).__name__)
            continue
        credit = f"Footage by {(vid.get('user') or {}).get('name', 'Pexels creator')} / Pexels"
        with db.connect() as c:
            cur = c.execute(
                "INSERT INTO candidates(source_handle,media_id,permalink,caption,media_url,kind,credit,ts,status,asset_id,created_at,ratio) "
                "VALUES('original',?,?,?,?,'ORIGINAL',?,?,'selected',?,?,?)",
                (tag, vid.get("url"), idea.get("title", ""), url, credit, db.iso(), asset, db.iso(), 3.0))
            c.execute("INSERT INTO ai_scores(candidate_id,score,reasoning,hook,question,hashtags,story_text) VALUES(?,?,?,?,?,?,?)",
                      (cur.lastrowid, 9.0, "original verified", _sanitize(idea["lines"][0]),
                       _sanitize(idea.get("question")) or "What do you think?", " ".join(_tags(idea.get("hashtags"))),
                       _sanitize(idea.get("story_text")) or "Did you know?"))
        made += 1
    db.audit("original_weekly", f"made={made}")
    return made
