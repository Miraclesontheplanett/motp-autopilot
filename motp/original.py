"""Ozgun icerik stüdyosu: sabit seri rotasyonu, Wikipedia'ya dayali bilgi, kisa senaryo,
tek marka sesiyle seslendirme, cumle bazli senkron altyazi, kalite kontrol.

Ilkeler:
- Bilgi yalnizca Wikipedia'dan cekilen kaynak metne dayanir; dogrulanamazsa video uretilmez.
- Gorsel yalnizca lisansli stok videodur (Pexels/Pixabay). Yapay zeka ile uretilmis hayvan goruntusu YOK.
- Her videoda ayni marka sesi (tts.py). Ses uretilemezse video uretilmez.
- Kalite kontrolden gecmeyen video yayin kuyruguna girmez."""
import json
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx

from . import ai, config, db, media, metrics, stock, tts, wiki
from .choose import _sanitize, _tags

log = logging.getLogger("original")

FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
W, H = 1080, 1920
MUSIC_DIR = config.ROOT / "assets" / "music"
LEAD = 0.30   # ses baslamadan once kisa bosluk (sn)
TAIL = 0.80   # son cumleden sonra sessizlik (sn)

# Sabit seri rotasyonu: her yeni video siradaki seriyi kullanir.
SERIES = [
    {"name": "Baby Wild", "tag": "BabyWild",
     "brief": "A young animal (cub, pup, chick, calf, fawn, hatchling...) and one charming, true thing about how it grows up or is cared for. Warm, gentle tone."},
    {"name": "Myth or Fact?", "tag": "MythOrFact",
     "brief": "Start from a popular belief about this animal. Say it plainly, then reveal whether it is true or false and the real story. The hook is the myth itself."},
    {"name": "Animal Superpowers", "tag": "AnimalSuperpowers",
     "brief": "One genuinely astonishing ability or adaptation of this animal and how it works, in simple words. Awe and curiosity."},
    {"name": "Wild Near You", "tag": "WildNearYou",
     "brief": "An animal that lives in the United States or Europe that people may not realise is nearby, with one surprising fact and a way to spot it respectfully."},
    {"name": "3 Wild Facts", "tag": "ThreeWildFacts",
     "brief": "Exactly three quick, different facts about this animal, each its own short sentence. The hook promises three facts."},
    {"name": "Wild Wonders", "tag": "WildWonders",
     "brief": "A striking behaviour, habitat or life-cycle moment of this animal, told like a short story with a beginning and a payoff."},
    {"name": "Endangered Alert", "tag": "EndangeredAlert",
     "brief": "A threatened species: why it is at risk (from the source) and one hopeful or practical thing. Serious but hopeful tone, no gore, no blame."},
    {"name": "Did You Know?", "tag": "DidYouKnow",
     "brief": "One short surprising fact with a clean payoff. Very tight and punchy."},
]

PICK_SYS = """You choose the next topic for the Instagram wildlife page @Miraclesontheplanett (audience: United States and Europe, English).
Return ONLY a JSON object: {"subject": str, "angle": str}
- "subject": the common English name of ONE specific animal species that has its own Wikipedia article (for example "snow leopard", "mantis shrimp", "European robin"). Never a vague group like "birds".
- Pick animals people love or are curious about, with a mix of famous and little-known ones. Vary continents, habitats and animal classes.
- Do NOT repeat or closely resemble any recently used subject.
- Follow the series brief for what kind of animal fits.
- "angle": one sentence on what makes it interesting for this series."""

SCRIPT_SYS = """You write the script for a 15-25 second vertical wildlife video for @Miraclesontheplanett (US + Europe audience, English).
You get a series brief, the subject, and SOURCE TEXT from Wikipedia. Use ONLY facts stated in the source text. Never add numbers, records or claims that are not in it. If the source lacks a good fact, return {"skip": true}.
Every sentence must be backed by the source: for each sentence give an "evidence" entry, an EXACT short quote (4-14 words) copied word for word from the source text that supports it. If you cannot find an exact quote for a statement, do not write that statement. Do not use outside knowledge, not even common knowledge.
Style: a warm, curious nature-documentary host talking to a friend. Short, concrete sentences (6-14 words). No jargon, no filler, no hype words like "insane" or "mind-blowing", no emojis, no hashtags in sentences.
Structure of "sentences" (4 to 5 sentences, 34-48 words in total):
1. HOOK: a surprising or curious opening that makes people stay. It must be specific to this animal. Not "Did you know".
2-4. The story or facts, one idea per sentence, each with a concrete detail.
Last: a short payoff or a gentle closing thought. Do NOT ask a question inside the sentences.
Return ONLY a JSON object:
{"title": str,
 "hook_text": str (the hook as a short on-screen headline, max 42 characters),
 "sentences": [str, ...],
 "evidence": [str, ...] (one exact source quote per sentence, same order),
 "scene_queries": [3 stock-video search phrases, each starting with the subject name; 1 = animal close-up, 2 = animal doing the behaviour described, 3 = habitat or wide shot],
 "caption_body": str (2 sentences for the post description that add a detail NOT spoken in the video; plain text),
 "question": str (one specific, easy-to-answer question for comments, tied to the animal),
 "hashtags": [6 relevant hashtag words without #],
 "story_text": str (max 90 characters, a teaser)}"""

VERIFY_SYS = """You are a strict fact-checker and editor for a wildlife video.
Input: SOURCE TEXT (Wikipedia) and a SCRIPT (sentences, caption_body).
Return ONLY a JSON object: {"ok": bool, "score": number 1-10, "issues": [str]}
ok=false if ANY statement in the sentences or caption_body is not directly supported by the source text, if there are invented numbers, if it is misleading or exaggerated, or if it is generic and boring.
score = how strong the hook and the story are for a short video (10 = would make most viewers stay and share)."""


# ------------------------------------------------------------------ yardimcilar
def _font():
    for f in FONTS:
        if Path(f).exists():
            return f
    return None


def _run(cmd, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-4:]
        raise RuntimeError(f"{Path(cmd[0]).name} failed: " + " | ".join(tail)[:300])
    return r


EMOJI_RE = re.compile("[\U00010000-\U0010FFFF←-⇿⌀-⏿①-⓿■-➿⤀-⯿︀-️‍⃣]")


def _plain(s):
    s = EMOJI_RE.sub("", s or "")
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-").replace("…", "...")
    return " ".join(s.split())


def _kv_list(key):
    try:
        return json.loads(db.kv_get(key, "[]"))
    except Exception:
        return []


def _next_series():
    i = int(db.kv_get("orig_seq", "0") or 0)
    return SERIES[i % len(SERIES)], i


def _advance_series(i):
    db.kv_set("orig_seq", i + 1)


def _remember_subject(subject):
    items = _kv_list("recent_subjects")
    items.append(subject.lower())
    db.kv_set("recent_subjects", json.dumps(items[-80:]))


# ------------------------------------------------------------------ senaryo
def pick_subject(series):
    recent = _kv_list("recent_subjects")
    user = (f"Series: {series['name']}\nBrief: {series['brief']}\n"
            f"Recently used subjects (do not repeat): {', '.join(recent[-40:]) or 'none'}\n"
            f"Page performance (best first): {json.dumps(metrics.summary(5))[:600]}")
    r = ai.complete_json(PICK_SYS, user)
    if isinstance(r, list):
        r = r[0] if r else {}
    subject = _plain(_sanitize((r or {}).get("subject") or "")).lower()
    if not subject or subject in recent:
        return None, ""
    return subject, _plain(_sanitize((r or {}).get("angle") or ""))


def write_script(series, subject, angle, source, feedback=None):
    user = (f"Series: {series['name']}\nSeries brief: {series['brief']}\nSubject: {subject}\nAngle: {angle}\n\n"
            f"SOURCE TEXT (Wikipedia, {source['title']}):\n{source['text']}")
    if feedback:
        user += ("\n\nYour previous attempt was rejected for these reasons. Rewrite the script and remove or replace every "
                 f"unsupported statement, using only exact source facts:\n{feedback}")
    s = ai.complete_json(SCRIPT_SYS, user)
    if isinstance(s, list):
        s = s[0] if s else {}
    if not isinstance(s, dict) or s.get("skip") or not s.get("sentences"):
        return None
    sents = [_plain(_sanitize(x)) for x in s["sentences"] if _plain(_sanitize(x))][:5]
    words = sum(len(x.split()) for x in sents)
    if len(sents) < 3 or not (24 <= words <= 60):
        return None
    scenes = [_plain(_sanitize(q)) for q in (s.get("scene_queries") or []) if q][:3]
    while len(scenes) < 3:
        scenes.append(f"{subject} in the wild")
    return {
        "title": _plain(_sanitize(s.get("title") or subject.title())),
        "hook_text": _plain(_sanitize(s.get("hook_text") or sents[0]))[:42],
        "sentences": sents,
        "evidence": [str(x) for x in (s.get("evidence") or [])],
        "scene_queries": scenes,
        "caption_body": _plain(_sanitize(s.get("caption_body") or "")),
        "question": _plain(_sanitize(s.get("question") or "")) or "What do you think?",
        "hashtags": s.get("hashtags") or [],
        "story_text": _plain(_sanitize(s.get("story_text") or ""))[:140],
    }


def _norm(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def evidence_ok(script, source):
    """Her cumle icin verilen alintinin kaynak metinde birebir bulunmasini ister (yapay zeka uydurmasin)."""
    src = _norm(source["text"])
    ev = [_norm(e) for e in script.get("evidence") or []]
    if len(ev) < len(script["sentences"]):
        return False, "evidence missing for some sentences"
    bad = [e for e in ev[:len(script["sentences"])] if len(e.split()) < 3 or e not in src]
    return (not bad), (f"{len(bad)} evidence quote(s) not found in source" if bad else "")


def verify_script(script, source):
    user = (f"SOURCE TEXT:\n{source['text']}\n\nSCRIPT:\n{json.dumps({'sentences': script['sentences'], 'caption_body': script['caption_body']})}")
    v = ai.complete_json(VERIFY_SYS, user)
    if isinstance(v, list):
        v = v[0] if v else {}
    ok = isinstance(v, dict) and v.get("ok") is True
    try:
        score = float((v or {}).get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    return ok and score >= 7.0, score, (v or {}).get("issues")


# ------------------------------------------------------------------ zamanlama ve altyazi
def _voice_gaps(wav):
    """Cumleler arasindaki sessizlikleri bulur: [(orta_nokta, sure), ...]"""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(wav), "-af", "silencedetect=noise=-32dB:d=0.20", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=60)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [(float(a), float(b)) for a, b in re.findall(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", r.stderr)]
    gaps = []
    for (end, dur) in ends:
        start = end - dur
        if start > 0.3:
            gaps.append(((start + end) / 2, dur))
    return gaps


def sentence_bounds(wav, sentences, voice_dur):
    """Her cumle icin (bas, bit) saniyesi (ses dosyasi zamaninda)."""
    n = len(sentences)
    cuts = None
    gaps = _voice_gaps(wav)
    gaps = [g for g in gaps if g[0] < voice_dur - 0.3]
    if len(gaps) >= n - 1:
        best = sorted(sorted(gaps, key=lambda g: -g[1])[:n - 1], key=lambda g: g[0])
        cuts = [g[0] for g in best]
    if cuts is None:
        total_chars = sum(len(s) for s in sentences)
        acc, cuts = 0, []
        for s in sentences[:-1]:
            acc += len(s)
            cuts.append(voice_dur * acc / total_chars)
    edges = [0.0] + cuts + [voice_dur]
    return [(edges[i], edges[i + 1]) for i in range(n)]


def chunk_words(sentence, max_line=22, max_lines=2):
    """Cumleyi ekranda tek seferde gosterilecek en fazla 2 satirlik parcalara boler (satir basi <= 24 harf)."""
    lines, line = [], ""
    for w in sentence.split():
        if line and len(line) + 1 + len(w) > max_line:
            lines.append(line)
            line = w
        else:
            line = (line + " " + w).strip()
    if line:
        lines.append(line)
    # Tek kelimelik son satir yetim kalmasin: bir oncekine sigiyorsa ekle
    if len(lines) >= 2 and len(lines[-1].split()) == 1 and len(lines[-2]) + 1 + len(lines[-1]) <= max_line + 2:
        lines[-2] = lines[-2] + " " + lines[-1]
        lines.pop()
    chunks = [lines[i:i + max_lines] for i in range(0, len(lines), max_lines)]
    # Son parca tek ve cok kisa satirsa onceki parcayla dengele
    if len(chunks) >= 2 and len(chunks[-1]) == 1 and len(chunks[-1][0].split()) <= 2 and len(chunks[-2]) == 2:
        moved = chunks[-2].pop()
        chunks[-1].insert(0, moved)
    return ["\n".join(c) for c in chunks]


def build_caption_events(sentences, bounds, offset):
    """[(metin, bas, bit, kanca_mi)] altyazi olaylari (video zamaninda)."""
    events = []
    for si, (s, (a, b)) in enumerate(zip(sentences, bounds)):
        chunks = chunk_words(s)
        weights = [max(len(c.replace("\n", " ")), 6) for c in chunks]
        total = sum(weights)
        t = a
        for c, w in zip(chunks, weights):
            dur = (b - a) * w / total
            events.append((c, t + offset, t + dur + offset, si == 0))
            t += dur
    return events


# ------------------------------------------------------------------ video
def _scene_groups(n_sent):
    """Cumle indekslerini 3 sahneye boler."""
    if n_sent <= 3:
        return [[i] for i in range(n_sent)]
    cuts = [0, round(n_sent / 3), round(2 * n_sent / 3), n_sent]
    return [list(range(cuts[i], cuts[i + 1])) for i in range(3)]


def _scene_clip(src, dur, out):
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,"
          "eq=contrast=1.04:saturation=1.08,format=yuv420p")
    _run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(src), "-t", f"{dur:.2f}", "-vf", vf, "-an",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", str(out)], timeout=300)


def _music_track(total):
    """assets/music/ icindeki parcalardan (son 3'te kullanilmayan) birini secer. Yoksa (None, '')."""
    import random
    tracks = sorted([p for p in MUSIC_DIR.glob("*") if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".ogg")]) if MUSIC_DIR.exists() else []
    if not tracks:
        return None, ""
    recent = _kv_list("recent_music")
    pool = [t for t in tracks if t.name not in recent[-3:]] or tracks
    t = random.choice(pool)
    db.kv_set("recent_music", json.dumps((recent + [t.name])[-6:]))
    credit = ""
    cf = MUSIC_DIR / "credits.txt"
    if cf.exists():
        for line in cf.read_text(encoding="utf-8").splitlines():
            if "=" in line and line.split("=", 1)[0].strip() == t.name:
                credit = line.split("=", 1)[1].strip()
    return t, credit


def _info_card(title, dur, out):
    """Klip bulunamayan sahne icin kodla cizilen hareketli kart: tur adi + buyuyen cizgi (altyaziyi yinelemez)."""
    font = _font()
    fp = f":fontfile={font}" if font else ""
    d = Path(out).parent
    name = d / "card_title.txt"
    name.write_text("\n".join(chunk_words(title.upper(), max_line=14, max_lines=3)), encoding="utf-8")
    vf = (f"drawbox=x=(iw-iw*0.5)/2:y=ih*0.27:w=iw*0.5*min(1\\,t/0.8):h=6:color=0xFFD84D@0.95:t=fill,"
          f"drawtext=textfile={name}{fp}:expansion=none:fontsize=96:fontcolor=white:line_spacing=16:x=(w-text_w)/2:y=h*0.31:"
          f"alpha='min(1,t/0.6)',"
          f"drawbox=x=0:y=ih-14:w=iw*t/{dur:.2f}:h=14:color=0xFFD84D@0.95:t=fill")
    _run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x0f2a22:s={W}x{H}:r=30:d={dur:.2f}",
          "-vf", vf + ",format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", str(out)], timeout=120)


def _drawtext_filters(events, series_name, tmp):
    font = _font()
    fp = f":fontfile={font}" if font else ""
    out = []
    # seri etiketi (ust, guvenli bolge)
    tag = tmp / "tag.txt"
    tag.write_text(series_name.upper(), encoding="utf-8")
    out.append(f"drawtext=textfile={tag}{fp}:expansion=none:fontsize=34:fontcolor=white@0.92:borderw=3:bordercolor=black@0.8:"
               f"x=(w-text_w)/2:y=h*0.115")
    for i, (text, a, b, hook) in enumerate(events):
        size, color = (74, "0xFFD84D") if hook else (64, "white")
        lines = text.split("\n")
        step = int(size * 1.28)
        for li, line in enumerate(lines):
            tf = tmp / f"cap{i}_{li}.txt"
            tf.write_text(line, encoding="utf-8")
            dy = int((li - (len(lines) - 1) / 2) * step)
            out.append(f"drawtext=textfile={tf}{fp}:expansion=none:fontsize={size}:fontcolor={color}:borderw=6:bordercolor=black@0.92:"
                       f"shadowx=2:shadowy=3:shadowcolor=black@0.6:x=(w-text_w)/2:y=h*0.58-text_h/2+({dy}):"
                       f"enable='gte(t,{a:.2f})*lt(t,{b:.2f})'")
    return out


def render(script, series, clips, out):
    """clips: 3 stok klip yolu. Dondurur: ses kaynagi etiketi."""
    tmp = Path(out).parent
    narration = " ".join(s if s[-1] in ".?!" else s + "." for s in script["sentences"])
    wav = tmp / "voice.wav"
    voice = tts.speak(narration, wav)
    vdur = tts.duration(wav)
    if vdur < 8 or vdur > 52:
        raise RuntimeError(f"voice duration {vdur:.1f}s out of range")
    total = LEAD + vdur + TAIL
    bounds = sentence_bounds(wav, script["sentences"], vdur)
    events = build_caption_events(script["sentences"], bounds, LEAD)

    # Sahneleri cumle sinirlarina gore kes
    groups = _scene_groups(len(script["sentences"]))
    scene_files = []
    for gi, grp in enumerate(groups):
        start = 0.0 if gi == 0 else LEAD + bounds[grp[0]][0]
        end = total if gi == len(groups) - 1 else LEAD + bounds[grp[-1]][1]
        f = tmp / f"scene{gi}.mp4"
        if len(clips) < len(groups) and gi == len(groups) - 1:
            _info_card(script["title"], max(end - start, 1.5), f)
        else:
            _scene_clip(clips[gi % len(clips)], max(end - start, 1.5), f)
        scene_files.append(f)
    lst = tmp / "scenes.txt"
    lst.write_text("\n".join(f"file '{p}'" for p in scene_files), encoding="utf-8")
    joined = tmp / "joined.mp4"
    _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

    filt = _drawtext_filters(events, series["name"], tmp)
    vf = ",".join(["fade=t=in:st=0:d=0.35"] + filt)
    track, music_credit = _music_track(total)
    voice_af = f"adelay={int(LEAD * 1000)}|{int(LEAD * 1000)},apad=whole_dur={total:.2f}"
    if track:
        fc_a = (f"[1:a]{voice_af}[vo];[2:a]aloop=loop=-1:size=2e9,atrim=0:{total:.2f},volume=0.14,"
                f"afade=t=in:st=0:d=1.2,afade=t=out:st={total - 1.5:.2f}:d=1.5[mu];"
                f"[vo][mu]amix=inputs=2:duration=first:dropout_transition=0,loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"afade=t=out:st={total - 0.5:.2f}:d=0.5[a]")
        extra_in = ["-i", str(track)]
    else:
        fc_a = f"[1:a]{voice_af},loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=out:st={total - 0.5:.2f}:d=0.5[a]"
        extra_in = []
    _run(["ffmpeg", "-y", "-v", "error", "-i", str(joined), "-i", str(wav), *extra_in, "-filter_complex",
          f"[0:v]{vf}[v];{fc_a}", "-map", "[v]", "-map", "[a]", "-t", f"{total:.2f}",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(out)])
    return f"brand_voice:{voice}", music_credit


# ------------------------------------------------------------------ kalite kontrol
def qc(path):
    """Sorun listesi dondurur; bos liste = gecti."""
    problems = []
    p = Path(path)
    if not p.exists() or p.stat().st_size < 150_000:
        return ["file missing or too small"]
    if p.stat().st_size > 90 * 1024 * 1024:
        problems.append("file too large")
    pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                         "-of", "json", str(p)], capture_output=True, text=True, timeout=60)
    try:
        info = json.loads(pr.stdout)
    except ValueError:
        return ["ffprobe unreadable"]
    kinds = [s.get("codec_type") for s in info.get("streams", [])]
    vs = next((s for s in info["streams"] if s.get("codec_type") == "video"), {})
    dur = float(info.get("format", {}).get("duration") or 0)
    if "audio" not in kinds:
        problems.append("no audio")
    if (vs.get("width"), vs.get("height")) != (W, H):
        problems.append(f"bad size {vs.get('width')}x{vs.get('height')}")
    if not (12 <= dur <= 58):
        problems.append(f"duration {dur:.1f}s")
    vol = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(p), "-af", "volumedetect", "-vn", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=120).stderr
    m = re.search(r"mean_volume: (-?[\d.]+) dB", vol)
    if m and float(m.group(1)) < -38:
        problems.append("audio too quiet")
    bl = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(p), "-vf", "blackdetect=d=0.8:pix_th=0.12", "-an", "-f", "null", "-"],
                        capture_output=True, text=True, timeout=120).stderr
    if "black_start" in bl:
        problems.append("black frames")
    return problems


# ------------------------------------------------------------------ barindirma (Release dosyasi)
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


# ------------------------------------------------------------------ uretim
def make_video(td, dry_report=None):
    """Tek bir video uretir. Dondurur: dict(path, series, subject, script, score, credit, source_url, voice)
    ya da None (neden dry_report listesine yazilir)."""
    series, idx = _next_series()
    why = dry_report if dry_report is not None else []
    for attempt in range(3):
        subject, angle = pick_subject(series)
        if not subject:
            why.append("no subject")
            continue
        src = wiki.ground(subject)
        if not src:
            why.append(f"no wikipedia source for {subject}")
            _remember_subject(subject)
            continue
        script = write_script(series, subject, angle, src)
        if not script:
            why.append(f"no usable script for {subject}")
            _remember_subject(subject)
            continue
        ok, score, issues = False, 0.0, ""
        for rewrite in range(2):   # ilk deneme + bir kez duzeltme
            ev_ok, ev_msg = evidence_ok(script, src)
            if ev_ok:
                ok, score, issues = verify_script(script, src)
                if ok:
                    break
                ev_msg = str(issues)
            if rewrite == 0:
                fixed = write_script(series, subject, angle, src, feedback=ev_msg[:400])
                if not fixed:
                    break
                script = fixed
            else:
                issues = ev_msg
        if not ok:
            why.append(f"verify failed for {subject}: {str(issues)[:140]}")
            _remember_subject(subject)
            continue
        # Stok klipler: farkli 3 klip aranir, en az 2 farkli klip gerekir
        used, picked = set(), []
        for q in script["scene_queries"]:
            hit = stock.find(q, subject, skip=used) or stock.find(f"{subject} wildlife", subject, skip=used)
            if hit:
                used.add(hit["key"])
                picked.append(hit)
        if len(picked) < 2:
            why.append(f"not enough stock clips for {subject}")
            _remember_subject(subject)
            continue
        work = Path(td) / f"v{attempt}"
        work.mkdir(parents=True, exist_ok=True)
        files = [media.download(h["url"], work) for h in picked]
        out = work / "out.mp4"
        asrc, music_credit = render(script, series, files, out)
        problems = qc(out)
        if problems:
            why.append(f"qc failed for {subject}: {problems}")
            _remember_subject(subject)
            continue
        for h in picked:
            stock.mark_used(h["key"])
        _remember_subject(subject)
        _advance_series(idx)
        names = list(dict.fromkeys(f"{h['user']} on {h['source']}" for h in picked))
        credit = "Footage: " + ", ".join(names[:2]) + " | Facts: Wikipedia" + (f" | Music: {music_credit}" if music_credit else "")
        return {"path": out, "series": series, "subject": subject, "script": script, "score": score,
                "credit": credit, "page": picked[0]["page"], "voice": asrc, "clips": picked, "wiki": src["url"]}
    return None


def _post_text(v):
    s = v["script"]
    hook = s["hook_text"].rstrip(".")
    body = s["caption_body"]
    return f"{hook}\n\n{body}".strip() if body else hook


def _hashtags(v):
    base = list(v["script"]["hashtags"]) + [v["series"]["tag"]]
    return _tags(base)


def _store(v, url, asset, tag):
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO candidates(source_handle,media_id,permalink,caption,media_url,kind,credit,ts,status,asset_id,created_at,ratio) "
            "VALUES('original',?,?,?,?,'ORIGINAL',?,?,'selected',?,?,?)",
            (tag, v["page"], _post_text(v), url, v["credit"], db.iso(), asset, db.iso(), 3.0))
        c.execute("INSERT INTO ai_scores(candidate_id,score,reasoning,hook,question,hashtags,story_text) VALUES(?,?,?,?,?,?,?)",
                  (cur.lastrowid, max(9.0, v["score"]), f"{v['series']['name']} | {v['subject']} | {v['voice']}",
                   _post_text(v), v["script"]["question"], " ".join(_hashtags(v)),
                   v["script"]["story_text"] or v["script"]["hook_text"]))


def _preview_copy(v, tag):
    """Uretilen videoyu preview/ klasorune de kopyalar (Actions'ta 'preview' olarak indirilebilir)."""
    try:
        pv = config.ROOT / "preview"
        pv.mkdir(parents=True, exist_ok=True)
        shutil.copy(v["path"], pv / f"{tag}.mp4")
        s = v["script"]
        (pv / f"{tag}.txt").write_text("\n".join([
            f"seri: {v['series']['name']}", f"konu: {v['subject']}", f"ses: {v['voice']}", "",
            *[f"- {x}" for x in s["sentences"]], "", f"aciklama: {_post_text(v)}", f"soru: {s['question']}",
            f"kredi: {v['credit']}", f"kaynak: {v['wiki']}"]), encoding="utf-8")
    except Exception as e:
        log.info("preview copy failed: %s", type(e).__name__)


def buffer_size():
    with db.connect() as c:
        return c.execute(
            "SELECT COUNT(*) FROM candidates cd WHERE cd.kind='ORIGINAL' AND cd.status IN ('selected','scheduled')"
        ).fetchone()[0]


def replenish(max_new=2):
    """Hazir (yayinlanmamis) orijinal video sayisini ORIGINAL_BUFFER'a tamamlar."""
    need = max(0, config.ORIGINAL_BUFFER - buffer_size())
    made, reasons = 0, []
    for _ in range(min(need, max_new)):
        try:
            with tempfile.TemporaryDirectory() as td:
                v = make_video(td, reasons)
                if not v:
                    continue
                tag = f"orig-{db.now().strftime('%Y%m%d%H%M%S')}-{made}"
                url, asset = upload_asset(v["path"], tag)
            _store(v, url, asset, tag)
            _preview_copy(v, tag)
            made += 1
        except ai.AIUnavailable as e:
            reasons.append(f"AI unavailable: {e}")
            break
        except Exception as e:
            reasons.append(f"{type(e).__name__}: {str(e)[:120]}")
            log.warning("original failed: %s", type(e).__name__)
    db.audit("original_replenish", f"need={need} made={made} reasons={reasons}")
    print(f"original: need={need} made={made} buffer={buffer_size()} reasons={reasons}")
    return made


daily = replenish
weekly = replenish


def sample():
    """ONIZLEME: tek video uretir; yuklemez, kuyruga eklemez. preview/ klasorune yazar."""
    reasons = []
    preview = config.ROOT / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        v = make_video(td, reasons)
        if not v:
            (preview / "sample.txt").write_text("VIDEO URETILEMEDI\n" + "\n".join(reasons), encoding="utf-8")
            raise RuntimeError("sample failed: " + "; ".join(reasons)[:300])
        shutil.copy(v["path"], preview / "sample.mp4")
        # Telefonda hizlica bakmak icin 8 karelik ozet resim
        try:
            _run(["ffmpeg", "-y", "-v", "error", "-i", str(v["path"]), "-vf", "fps=1/2.5,scale=270:-1,tile=8x1",
                  "-frames:v", "1", str(preview / "sample_frames.jpg")], timeout=120)
        except Exception:
            pass
    s = v["script"]
    info = [
        f"seri: {v['series']['name']}", f"konu: {v['subject']}", f"baslik: {s['title']}", f"ses: {v['voice']}",
        f"kalite puani: {v['score']}", "", "SENARYO:", *[f"  - {x}" for x in s["sentences"]], "",
        f"ekran basligi: {s['hook_text']}", f"aciklama: {_post_text(v)}", f"soru: {s['question']}",
        f"etiketler: {' '.join(_hashtags(v))}", f"kredi: {v['credit']}", f"bilgi kaynagi: {v['wiki']}",
        "klipler: " + "; ".join(f"{h['source']} {h['page']}" for h in v["clips"]),
    ]
    (preview / "sample.txt").write_text("\n".join(info), encoding="utf-8")
    return f"sample ok ({v['series']['name']} | {v['subject']} | {v['voice']})"
