"""Günlük/haftalık özgün içerik: Seri tabanlı AI fikir + bilgi doğrulama +
konu uyumlu stok klip (Pixabay/Pexels) -> bulamazsa yapay zeka görsel üretimi +
içeriğe uygun seslendirme (TTS) / doğa sesi / yapay zeka ses üretimi."""
import base64
import json
import logging
import math
import random
import re
import shutil
import struct
import subprocess
import tempfile
import textwrap
import wave
from pathlib import Path

import httpx

from . import ai, config, db, media, metrics, tts
from .choose import _sanitize, _tags

log = logging.getLogger("original")
FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]

SERIES_CATALOG = {
    "Myth or Fact?": {
        "default_audio": "voiceover",
        "angle": "Debunk or confirm a widespread wildlife myth with clear facts.",
        "hints": ["ostrich", "chameleon", "bat", "bull", "lemming", "goldfish"],
    },
    "Spot It!": {
        "default_audio": "ambient",
        "angle": "Camouflage or hidden animal spot-the-subject moment with calm atmosphere.",
        "hints": ["owl", "chameleon", "leaf insect", "snow leopard", "frog"],
    },
    "Animal Superpowers": {
        "default_audio": "voiceover",
        "angle": "Remarkable survival adaptation or biological superpower.",
        "hints": ["octopus", "mantis shrimp", "arctic fox", "peregrine falcon", "cheetah"],
    },
    "Baby Animal Monday": {
        "default_audio": "ambient",
        "angle": "Young wildlife moment paired with gentle nature sound and warm facts.",
        "hints": ["cub", "calf", "fawn", "chick", "pup"],
    },
    "Top 5": {
        "default_audio": "voiceover",
        "angle": "Ranked countdown or comparison across a clear wildlife theme.",
        "hints": ["predators", "birds", "ocean animals", "fast animals", "insects"],
    },
    "Endangered Alert": {
        "default_audio": "voiceover",
        "angle": "Conservation status and how people can help protect a threatened species.",
        "hints": ["sea turtle", "orangutan", "pangolin", "rhino", "snow leopard"],
    },
    "Wild Near You": {
        "default_audio": "voiceover",
        "angle": "Wildlife species native to North America or Europe that viewers might encounter.",
        "hints": ["red fox", "barn owl", "deer", "wolf", "lynx"],
    },
    "Trending in Nature": {
        "default_audio": "voiceover",
        "angle": "Timely wildlife or nature story explained clearly and accurately.",
        "hints": ["whale", "migration", "coral reef", "eagle", "wolves"],
    },
}

SERIES_NAMES = list(SERIES_CATALOG.keys())

PLAN_SYS = """You plan daily original short-form content for the Instagram wildlife page @Miraclesontheplanett (US+Europe audience, English).
Given recent performance data and a target series (or mix of series), propose 5 distinct ideas, varied in angle and audio style.
Available series:
- Myth or Fact?: Debunk or confirm common wildlife myths; sparks debate and comments.
- Spot It!: Camouflage/hidden subject moment; increases watch time and completion.
- Animal Superpowers: Surprising survival ability; high share/save value.
- Baby Animal Monday: Young wildlife clip + short informative fact; great save rate and routine.
- Top 5: Ranked countdown/comparison (e.g. fastest, most surprising traits).
- Endangered Alert: Threatened species status and conservation/help context.
- Wild Near You: Species found in the US & Europe; builds regional connection.
- Trending in Nature: Timely wildlife/nature topic explained accurately.

CRITICAL VISUAL-SUBJECT ALIGNMENT:
The video clip MUST visually show the main subject mentioned in the on-screen lines, narration, and caption!
- Choose a clear, searchable "subject_keyword" (single core noun like "dolphin", "turtle", "eagle", "octopus", "fox", "owl", "deer", "whale") and "search_query" that directly depicts it.
- Provide a detailed "visual_prompt" (used only if stock footage cannot find a closely matching subject) describing a realistic, photographic nature scene in vertical 9:16 framing with no text or watermarks.

AUDIO & CAPTION STRATEGY:
Decide "audio_mode" for retention and saves:
- "voiceover": spoken narration (35-55 words) for fact-heavy, Myth or Fact?, Animal Superpowers, Top 5, Endangered Alert, or Wild Near You ideas.
- "ambient": natural soundscape (ocean/birds/wind/forest/rain) with NO spoken narration, paired with a richer informative "caption_body" below the post — ideal for Spot It!, Baby Animal Monday, or calm/scenic wildlife moments.
- Provide a rich "sound_prompt" describing the exact natural audio atmosphere needed for the scene (e.g. "gentle ocean waves lapping on a rocky shore with soft sea breeze", "calm forest morning with distant birds and soft rustling leaves", "soft rain falling on lush jungle foliage").

Only include facts you are highly confident are true and widely documented; no exact numbers unless certain; no medical/political claims.
Return ONLY a JSON array of objects:
{
  "title": str,
  "series": str (one of the 8 series names),
  "subject_keyword": str (core subject noun to verify in video tags, e.g. "dolphin", "turtle", "eagle", "octopus", "fox"),
  "search_query": str (stock video search, e.g. "dolphins swimming", "sea turtle underwater"),
  "visual_prompt": str (photographic wildlife/nature scene description for AI fallback if stock has no matching subject, no text/watermarks),
  "audio_mode": "voiceover" | "ambient",
  "ambient_query": str (e.g. "ocean waves", "forest birds", "wind nature", "rain jungle"),
  "sound_prompt": str (detailed natural soundscape description tailored to the visual scene),
  "lines": [3-4 short on-screen lines, each <=60 chars, first line is a curiosity hook, plain text, NO emojis],
  "narration": str (if voiceover: 35-55 word natural spoken English voiceover script; if ambient: empty string ""),
  "caption_body": str (2-4 engaging, informative sentences for the Instagram post description/caption, plain text, no hashtags),
  "question": str (comment-inviting question),
  "hashtags": [5-8],
  "story_text": str
}."""

VERIFY_SYS = """You are a strict fact-checker and visual-consistency reviewer for wildlife claims.
Input: JSON array of ideas with series, subject_keyword, on-screen lines, narration script, and caption_body.
For each index return {"i": int, "ok": bool, "reason": str}.
ok=false if any claim is wrong, misleading, exaggerated, or not well-documented, OR if lines/narration/caption make specific animal claims not tied to subject_keyword. Return ONLY a JSON array."""


def _font():
    for f in FONTS:
        if Path(f).exists():
            return f
    return None


def _has_drawtext():
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15)
        return "drawtext" in (r.stdout or "")
    except Exception:
        return False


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


def _pick_series_for_today(c=None):
    """Bugun icin henuz kullanilmamis ya da en az kullanilmis seriyi secer."""
    recent_series = []
    try:
        conn = c or db.connect()
        rows = conn.execute(
            "SELECT reasoning FROM ai_scores WHERE candidate_id IN "
            "(SELECT id FROM candidates WHERE kind='ORIGINAL' ORDER BY id DESC LIMIT 14)"
        ).fetchall()
        for r in rows:
            txt = r["reasoning"] or ""
            for s in SERIES_NAMES:
                if s.lower() in txt.lower():
                    recent_series.append(s)
    except Exception:
        pass
    unused = [s for s in SERIES_NAMES if s not in recent_series]
    pool = unused or SERIES_NAMES
    return random.choice(pool)


def _normalize_series(idea, fallback_series=None):
    raw = str(idea.get("series") or "").strip()
    for s in SERIES_NAMES:
        if s.lower() == raw.lower():
            return s
    return fallback_series if fallback_series in SERIES_NAMES else "Animal Superpowers"


def _audio_mode(idea):
    mode = str(idea.get("audio_mode") or "").strip().lower()
    if mode in ("ambient", "nature", "soundscape", "silent"):
        return "ambient"
    if mode == "voiceover":
        return "voiceover"
    series = _normalize_series(idea)
    default_mode = SERIES_CATALOG.get(series, {}).get("default_audio", "voiceover")
    if default_mode == "ambient":
        return "ambient"
    q = f"{idea.get('title', '')} {idea.get('search_query', '')}".lower()
    ambient_hints = ("ocean", "wave", "sea", "waterfall", "rain", "forest", "bird", "sunset", "aurora", "whale", "turtle", "river")
    if any(h in q for h in ambient_hints) and random.random() < 0.45:
        return "ambient"
    return "voiceover"


def _narration(idea):
    if _audio_mode(idea) == "ambient":
        return None
    n = _plain(_sanitize(idea.get("narration") or ""))
    if len(n.split()) < 12:
        parts = [_plain(_sanitize(l)) for l in idea["lines"][:4]]
        n = " ".join(x if x[-1] in ".?!" else x + "." for x in parts if x)
    return n


def _build_post_caption(idea, mode):
    """Paylasim altina gelecek seri etiketli ve bilgilendirici aciklama metnini hazirlar."""
    series = _normalize_series(idea)
    title = _sanitize(idea.get("title") or "")
    body = _sanitize(idea.get("caption_body") or "")
    if not body:
        parts = [_plain(_sanitize(l)) for l in idea.get("lines", [])[:4]]
        body = " ".join(x if x[-1] in ".?!" else x + "." for x in parts if x)
    prefix = f"[{series}]"
    if title and title.lower() not in body.lower():
        core = f"{title} — {body}".strip()
    else:
        core = body.strip()
    return f"{prefix} {core}".strip()


def _synth_ambient_wav(out_wav, kind="ocean", seconds=14.0, sr=44100):
    """Harici ses bulunamazsa veya uretilemezse icerige uygun dogal ortam sesi sentezler."""
    n_samples = int(seconds * sr)
    rng = random.Random(42)
    low1 = 0.0
    low2 = 0.0
    frames = bytearray()
    for i in range(n_samples):
        t = i / sr
        white = rng.uniform(-1.0, 1.0)
        low1 = 0.985 * low1 + 0.015 * white
        low2 = 0.96 * low2 + 0.04 * low1
        if any(k in kind for k in ("bird", "forest", "jungle", "owl", "eagle")):
            env = 0.25 + 0.12 * math.sin(2 * math.pi * 0.18 * t)
            chirp_gate = max(0.0, math.sin(2 * math.pi * 0.45 * t)) ** 12
            freq = 2400 + 650 * math.sin(2 * math.pi * 7.5 * t)
            chirp = 0.06 * chirp_gate * math.sin(2 * math.pi * freq * t)
            sample = low2 * env * 2.2 + chirp
        elif any(k in kind for k in ("wind", "mountain", "snow", "arctic", "fox", "wolf")):
            swell = 0.35 + 0.25 * math.sin(2 * math.pi * 0.11 * t)
            sample = low2 * swell * 2.5
        elif any(k in kind for k in ("rain", "storm", "waterfall", "river")):
            rain_env = 0.32 + 0.08 * math.sin(2 * math.pi * 0.22 * t)
            sample = (0.7 * low1 + 0.3 * low2) * rain_env * 2.4
        else:
            wave_env = 0.28 + 0.45 * (0.5 * (1.0 + math.sin(2 * math.pi * 0.12 * t - 1.2))) ** 2
            sample = low2 * wave_env * 2.8
        fade = min(1.0, t / 0.8, max(0.0, (seconds - t) / 0.8))
        val = max(-0.85, min(0.85, sample * fade))
        frames += struct.pack("<h", int(val * 32767))
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _generate_ai_ambient_wav(idea, out_wav, target_seconds=14.0):
    """Icerige uygun dogal ses uretir: once Gemini native audio dener, basarisizsa
    konuya ozgu zengin doga ses katmani (dalga/kus/ruzgar/yagmur harmonisi) olusturur."""
    api_key = getattr(config, "GEMINI_API_KEY", "") or ""
    prompt_desc = _sanitize(
        idea.get("sound_prompt")
        or idea.get("ambient_query")
        or f"Natural ambient soundscape matching {idea.get('title') or idea.get('search_query') or 'wildlife nature'}"
    )
    if api_key:
        try:
            endpoint = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
            r = httpx.post(
                f"{endpoint}?key={api_key}",
                json={
                    "contents": [{
                        "parts": [{
                            "text": (
                                f"Generate a calm, realistic nature soundscape audio clip ({int(target_seconds)} seconds, no speech, no music): "
                                f"{prompt_desc}."
                            )
                        }]
                    }],
                    "generationConfig": {"responseModalities": ["AUDIO"]},
                },
                timeout=60,
            )
            if r.status_code == 200:
                data = r.json()
                for cand in data.get("candidates", []):
                    for part in (cand.get("content") or {}).get("parts", []):
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and inline.get("data"):
                            raw_bytes = base64.b64decode(inline["data"])
                            with tempfile.TemporaryDirectory() as td:
                                raw_in = Path(td) / "ai_audio.bin"
                                raw_in.write_bytes(raw_bytes)
                                subprocess.run(
                                    [
                                        "ffmpeg", "-y", "-v", "error",
                                        "-stream_loop", "-1", "-i", str(raw_in),
                                        "-t", f"{target_seconds:.2f}",
                                        "-ar", "44100", "-ac", "2",
                                        str(out_wav),
                                    ],
                                    check=True,
                                    timeout=60,
                                )
                                return out_wav, "ai_audio"
        except Exception as e:
            log.info("Gemini audio generation fallback to rich synthesized soundscape: %s", type(e).__name__)

    kind = f"{prompt_desc} {idea.get('ambient_query', '')} {idea.get('search_query', '')}".lower()
    _synth_ambient_wav(out_wav, kind=kind, seconds=target_seconds)
    return out_wav, "ai_soundscape"


def _prepare_ambient_audio(idea, tmp_dir, target_seconds=14.0):
    """Konusmasiz videolar icin icerige uygun ses bulur veya AI ile uretir.
    Dondurur: (wav_path, audio_source_label)."""
    query = (idea.get("ambient_query") or idea.get("search_query") or "nature ocean birds").strip()
    out_wav = tmp_dir / "ambient.wav"
    # 1. Once Pixabay Audio uzerinde icerige uygun ses ara
    try:
        r = httpx.get(
            "https://pixabay.com/api/audio/",
            params={
                "key": config.PIXABAY_API_KEY,
                "q": query[:80],
                "per_page": 15,
            },
            timeout=20,
        )
        if r.status_code == 200:
            hits = [
                h for h in r.json().get("hits", [])
                if h.get("url") and (h.get("duration") or 0) >= 6
            ]
            if hits:
                chosen = random.choice(hits)
                raw_audio = media.download(chosen["url"], tmp_dir)
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(raw_audio),
                     "-t", f"{target_seconds:.2f}", "-ar", "44100", "-ac", "2", str(out_wav)],
                    check=True,
                    timeout=60,
                )
                return out_wav, "stock:PixabayAudio"
    except Exception as e:
        log.info("Pixabay audio unavailable (%s), generating content-matched AI sound", type(e).__name__)

    # 2. Stok ses yoksa veya uygun degilse icerige uygun AI ses uret
    return _generate_ai_ambient_wav(idea, out_wav, target_seconds=target_seconds)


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


def _tag_matches_subject(tags_str, subject_stem):
    if not subject_stem:
        return True
    return subject_stem in (tags_str or "").lower()


def _pexels_search(query, subj_stem, blocked, min_h=720):
    """Pexels API anahtari varsa once konuyla uyumlu klip arar."""
    api_key = getattr(config, "PEXELS_API_KEY", "") or ""
    if not api_key:
        return None, None, None
    try:
        r = httpx.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": api_key},
            params={"query": query[:100], "per_page": 20, "size": "medium"},
            timeout=25,
        )
        r.raise_for_status()
        candidates = []
        for v in r.json().get("videos", []):
            vid_id = v.get("id")
            if not vid_id or int(vid_id) in blocked:
                continue
            dur = v.get("duration") or 0
            if not (8 <= dur <= 60):
                continue
            url_slug = str(v.get("url") or "").lower()
            if subj_stem and subj_stem not in url_slug:
                continue
            files = [
                f for f in (v.get("video_files") or [])
                if isinstance(f, dict) and f.get("link") and (f.get("height") or 0) >= min_h
            ]
            if files:
                best = max(files, key=lambda f: f.get("height") or 0)
                candidates.append((v, best["link"]))
        if candidates:
            chosen_v, link = random.choice(candidates)
            meta = {
                "id": f"pexels:{chosen_v.get('id')}",
                "pageURL": chosen_v.get("url") or "https://www.pexels.com/videos/",
                "user": (chosen_v.get("user") or {}).get("name") or "Pexels creator",
                "tags": query,
            }
            return meta, link, True
    except Exception as e:
        log.info("Pexels search skipped/failed: %s", type(e).__name__)
    return None, None, None


def _pixabay_search(query, skip_ids=None, subject_keyword=None):
    """Stok videolardan (Pixabay + varsa Pexels) konuyla eslesen klip arar.
    Dondurur: (hit, indirme_adresi, matched_strict_subject)."""
    blocked = set(skip_ids or ()) | _used_pixabay_ids()
    subj_clean = re.sub(r"[^a-z]", "", (subject_keyword or "").lower())
    subj_stem = subj_clean.rstrip("s") if len(subj_clean) > 3 else subj_clean
    words = [w for w in re.findall(r"[a-z]+", query.lower()) if len(w) > 3]

    def _search(q_text, min_h, strict_tags, require_subject, per_page=30):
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
            if require_subject and subj_stem and not _tag_matches_subject(tags_str, subj_stem):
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

    hits = _search(query, min_h=1080, strict_tags=True, require_subject=True, per_page=30)
    if hits:
        v, u = random.choice(hits)
        return v, u, True

    hits = _search(query, min_h=720, strict_tags=False, require_subject=True, per_page=40)
    if hits:
        v, u = random.choice(hits)
        return v, u, True

    px_meta, px_url, px_ok = _pexels_search(query, subj_stem, blocked, min_h=720)
    if px_ok and px_url:
        return px_meta, px_url, True

    return None, None, False


def _generate_ai_scene_mp4(idea, out_mp4, duration_sec=14.0):
    """Stok havuzda alakali klip bulunamadiginda Gemini ile 9:16 gorsel uretip
    yumusak kamera hareketiyle (.mp4) videoya cevirir."""
    api_key = getattr(config, "GEMINI_API_KEY", "") or ""
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY eksik; AI gorsel uretilemiyor")

    subject = _sanitize(idea.get("subject_keyword") or idea.get("title") or "wildlife")
    scene_desc = _sanitize(
        idea.get("visual_prompt")
        or f"Realistic nature photography of {subject} in its natural habitat, soft natural light, crisp detail, no text, no watermark"
    )
    prompt = (
        f"Generate a vertical 9:16 photorealistic wildlife photograph: {scene_desc}. "
        "Natural documentary photography style, sharp focus on the main subject, clean composition, zero text or logos."
    )

    img_bytes = None
    endpoint = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"
    r = httpx.post(
        f"{endpoint}?key={api_key}",
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        },
        timeout=90,
    )
    r.raise_for_status()
    data = r.json()
    for cand in data.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                img_bytes = base64.b64decode(inline["data"])
                break
        if img_bytes:
            break

    if not img_bytes:
        raise RuntimeError("Gemini gorsel yaniti bos dondu")

    with tempfile.TemporaryDirectory() as td:
        img_path = Path(td) / "ai_scene.png"
        img_path.write_bytes(img_bytes)
        fps = 25
        vf = (
            f"scale=1280:2276:force_original_aspect_ratio=increase,"
            f"crop=1080:1920:x='(iw-1080)*(0.5+0.3*sin(n/{fps}*0.25))':y='(ih-1920)*(0.5+0.25*cos(n/{fps}*0.2))',"
            f"fps={fps},format=yuv420p"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-loop", "1", "-i", str(img_path),
                "-t", f"{duration_sec:.2f}",
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
            timeout=300,
        )

    meta = {
        "id": None,
        "pageURL": "AI Generated Visual (Gemini)",
        "user": "AI Generated",
        "tags": f"ai generated, {subject.lower()}",
    }
    return meta


def render(lines, src_url, out, narration=None, ambient_idea=None, prebuilt_video=None):
    """1080x1920 dikey video.
    Dondurur: audio_source_label ('tts', 'stock:PixabayAudio', 'ai_audio', 'ai_soundscape', veya 'none').
    """
    font = _font()
    tmp = Path(out).parent
    raw = Path(prebuilt_video) if prebuilt_video else media.download(src_url, tmp)
    lines = [x for x in (_plain(l)[:60] for l in lines) if x]
    wav = None
    audio_src = "none"
    if narration:
        wav = tmp / "voice.wav"
        tts.speak(narration, wav)
        total = min(max(tts.duration(wav) + 1.0, 8.0), 55.0)
        audio_src = "tts"
    else:
        total = min(max(3.8 * max(len(lines), 3), 10.0), 18.0)
        wav, audio_src = _prepare_ambient_audio(ambient_idea or {}, tmp, target_seconds=total)

    filt = ["scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"]
    if captions_on() and lines and _has_drawtext():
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
    elif captions_on() and lines:
        log.warning("ffmpeg drawtext filtresi bulunamadi, video yazi bindirmeden olusturuluyor")

    cmd = ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(raw)]
    if wav and Path(wav).exists():
        af = "loudnorm=I=-16:TP=-1.5:LRA=11,apad" if narration else "volume=0.55,apad"
        cmd += ["-i", str(wav), "-map", "0:v:0", "-map", "1:a:0",
                "-af", af, "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += ["-t", f"{total:.2f}", "-vf", ",".join(filt),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, timeout=600)
    return audio_src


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


def _build_visual_for_idea(idea, td_path, mode):
    """Once stok videoda konuyla eslesen klip arar; bulamazsa AI ile sahne uretir.
    Dondurur: (vid_meta, link_or_none, prebuilt_mp4_or_none, visual_source_label)."""
    vid, link, matched = _pixabay_search(idea["search_query"], subject_keyword=idea.get("subject_keyword"))
    if matched and link:
        src_name = "Pexels" if str(vid.get("id", "")).startswith("pexels:") else "Pixabay"
        return vid, link, None, f"stock:{src_name}"

    ai_mp4 = Path(td_path) / "ai_scene.mp4"
    dur = 16.0 if mode == "voiceover" else 14.0
    ai_meta = _generate_ai_scene_mp4(idea, ai_mp4, duration_sec=dur)
    return ai_meta, None, ai_mp4, "ai_generated"


def _produce_batch(target_count=1, single_series=None):
    """Belirtilen sayida (varsayilan 1 = gunluk 1 ozgun icerik) seri bazli özgün video uretir."""
    if not config.PIXABAY_API_KEY and not getattr(config, "GEMINI_API_KEY", ""):
        return 0
    series_focus = single_series or _pick_series_for_today()
    prompt_user = (
        f"Target series for today's lead idea: {series_focus}\n"
        f"Recent performance:\n{metrics.summary()}"
    )
    ideas = ai.complete_json(PLAN_SYS, prompt_user)
    ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
    for i in ideas:
        i["series"] = _normalize_series(i, fallback_series=series_focus)

    verdict = ai.complete_json(VERIFY_SYS, str([
        {
            "i": n,
            "series": i["series"],
            "subject_keyword": i.get("subject_keyword", ""),
            "lines": i["lines"],
            "narration": i.get("narration", ""),
            "caption_body": i.get("caption_body", ""),
        }
        for n, i in enumerate(ideas)
    ]))
    good = {int(v["i"]) for v in verdict if isinstance(v, dict) and v.get("ok") is True}
    made = 0
    for n, idea in enumerate(ideas):
        if made >= target_count:
            break
        if n not in good:
            continue
        try:
            mode = _audio_mode(idea)
            narr = _narration(idea)
            post_caption = _build_post_caption(idea, mode)
            with tempfile.TemporaryDirectory() as td:
                vid, link, prebuilt_mp4, vsrc = _build_visual_for_idea(idea, td, mode)
                out = Path(td) / "out.mp4"
                asrc = render(
                    [_sanitize(x) for x in idea["lines"][:4]],
                    link,
                    out,
                    narration=narr,
                    ambient_idea=idea,
                    prebuilt_video=prebuilt_mp4,
                )
                tag = f"orig-{db.now().strftime('%Y%m%d%H%M%S')}-{n}"
                url, asset = upload_asset(out, tag)
        except Exception as e:
            log.warning("original %s failed: %s", n, type(e).__name__)
            continue
        if vid.get("id") and not str(vid.get("id")).startswith("pexels:"):
            _mark_pixabay_used(vid.get("id"))
        credit = "AI Generated Scene" if vsrc == "ai_generated" else f"Footage by {vid.get('user') or 'Creator'} / {vsrc.split(':', 1)[1]}"
        with db.connect() as c:
            cur = c.execute(
                "INSERT INTO candidates(source_handle,media_id,permalink,caption,media_url,kind,credit,ts,status,asset_id,created_at,ratio) "
                "VALUES('original',?,?,?,?,'ORIGINAL',?,?,'selected',?,?,?)",
                (tag, vid.get("pageURL"), post_caption, url, credit, db.iso(), asset, db.iso(), 3.0))
            c.execute("INSERT INTO ai_scores(candidate_id,score,reasoning,hook,question,hashtags,story_text) VALUES(?,?,?,?,?,?,?)",
                      (cur.lastrowid, 9.0, f"{idea['series']} ({mode}, {vsrc}, {asrc})", _plain(_sanitize(idea["lines"][0])),
                       _sanitize(idea.get("question")) or "What do you think?", " ".join(_tags(idea.get("hashtags"))),
                       _sanitize(idea.get("story_text")) or post_caption[:140]))
        made += 1
    db.audit("original_weekly", f"made={made}")
    return made


def daily():
    """Her gun 1 adet seri tabanli özgün video uretir (zaten bugun uretildiyse tekrar uretmez)."""
    today_str = db.now().date().isoformat()
    with db.connect() as c:
        existing = c.execute(
            "SELECT COUNT(*) FROM candidates WHERE kind='ORIGINAL' AND substr(created_at,1,10)=?",
            (today_str,),
        ).fetchone()[0]
    if existing >= 1:
        return 0
    made = _produce_batch(target_count=1)
    db.audit("original_daily", f"made={made}")
    return made


def weekly():
    """Haftalik/toplu üretim çağrıldığında günlük ritimle uyumlu en fazla 1 özgün içerik üretir."""
    made = daily()
    db.audit("original_weekly", f"made={made}")
    return made


# Seri etiketli, herkesce bilinen yedek fikir havuzu.
FALLBACK_IDEAS = [
    {
        "title": "Do Octopuses Have Three Hearts?",
        "series": "Animal Superpowers",
        "subject_keyword": "octopus",
        "visual_prompt": "Underwater documentary photo of an octopus resting on coral reef rocks in clear blue ocean water",
        "audio_mode": "voiceover",
        "ambient_query": "ocean underwater",
        "sound_prompt": "Calm underwater ocean current with gentle bubbles around a coral reef",
        "lines": [
            "Animal Superpowers: 3 hearts",
            "Two pump blood to the gills",
            "One pumps it to the body",
            "Built for deep ocean survival",
        ],
        "narration": "Did you know octopuses actually have three hearts? Two of them pump blood directly to the gills, while the third heart circulates oxygen-rich blood to the rest of the body.",
        "caption_body": "Octopuses have three hearts working together in the deep sea. Two pump blood through the gills, while the third sends it across the body—and actually pauses while they swim.",
        "question": "Which sea creature superpower amazes you most?",
        "hashtags": ["#octopus", "#oceanlife", "#didyouknow", "#wildlife", "#nature"],
        "story_text": "Animal Superpowers: 3 hearts.",
    },
    {
        "title": "Sea Turtles Crossing Oceans",
        "series": "Endangered Alert",
        "subject_keyword": "turtle",
        "visual_prompt": "Photorealistic sea turtle gliding through sunlit turquoise ocean water above sandy seabed",
        "audio_mode": "ambient",
        "ambient_query": "ocean waves underwater",
        "sound_prompt": "Soothing underwater ocean swells and gentle coastal waves",
        "lines": [
            "Endangered Alert: Sea turtles",
            "Navigating vast ocean currents",
            "Guided by Earth's magnetic field",
            "Protecting nesting beaches matters",
        ],
        "narration": "",
        "caption_body": "Sea turtles navigate thousands of miles across open ocean using Earth's magnetic field like an internal compass, yet face threats from habitat loss, fishing gear, and ocean plastic.",
        "question": "Have you ever seen a sea turtle up close?",
        "hashtags": ["#seaturtle", "#ocean", "#conservation", "#wildlife", "#nature"],
        "story_text": "Sea turtles use Earth's magnetic field.",
    },
    {
        "title": "Arctic Foxes Shifting Coats",
        "series": "Wild Near You",
        "subject_keyword": "fox",
        "visual_prompt": "Wild fox standing alert in crisp winter snow with soft natural daylight in northern wilderness",
        "audio_mode": "voiceover",
        "ambient_query": "winter wind snow",
        "sound_prompt": "Soft arctic breeze blowing across open snowfields",
        "lines": [
            "Wild Near You: Seasonal foxes",
            "Thick fur shifts with seasons",
            "White in snow, earthy in summer",
            "Built for subzero survival",
        ],
        "narration": "Arctic foxes are built for extreme cold. Their thick fur turns pure white in winter to blend into the snow, then sheds to brown or gray in summer to match tundra rocks.",
        "caption_body": "Foxes adapt remarkably to seasonal shifts—with Arctic foxes turning white in winter snow and brown in summer tundra—while compact ears and dense fur help retain body heat.",
        "question": "Would you survive an Arctic winter?",
        "hashtags": ["#fox", "#wildlife", "#naturefacts", "#winter", "#animals"],
        "story_text": "Seasonal coat shifts in the wild.",
    },
    {
        "title": "Eagles Riding Thermal Currents",
        "series": "Spot It!",
        "subject_keyword": "eagle",
        "visual_prompt": "Wild eagle soaring high with wide wings spread against rocky mountain peaks and clear sky",
        "audio_mode": "ambient",
        "ambient_query": "mountain wind birds",
        "sound_prompt": "High mountain wind currents and distant bird calls in open sky",
        "lines": [
            "Spot It! High above the peaks",
            "Riding invisible rising warm air",
            "Thermal currents lift them up",
            "Soaring with minimal effort",
        ],
        "narration": "",
        "caption_body": "Instead of burning energy with constant wingbeats, raptors locate invisible columns of rising warm air called thermals, spiraling upward effortlessly to scan wide terrain below.",
        "question": "Can you spot every movement in the sky?",
        "hashtags": ["#eagle", "#birds", "#wildlife", "#nature", "#sky"],
        "story_text": "Spot It! Soaring on warm thermals.",
    },
    {
        "title": "Dolphin Signature Whistles",
        "series": "Myth or Fact?",
        "subject_keyword": "dolphin",
        "visual_prompt": "Wild dolphins swimming together just beneath clear blue ocean waves in morning sunlight",
        "audio_mode": "ambient",
        "ambient_query": "ocean waves dolphins",
        "sound_prompt": "Gentle rolling ocean waves and calm marine water movement",
        "lines": [
            "Fact: Personal whistle names",
            "Dolphins use signature whistles",
            "Helping pods stay connected",
            "Across stretches of open water",
        ],
        "narration": "",
        "caption_body": "It is a fact: dolphins develop unique signature whistles early in life that function much like names, helping pod members recognize and stay connected with one another in the wild.",
        "question": "What surprises you most about dolphins?",
        "hashtags": ["#dolphins", "#oceanlife", "#wildlife", "#didyouknow", "#nature"],
        "story_text": "Fact: Signature dolphin whistles.",
    },
]


def sample():
    """ONIZLEME: tek bir ornek video uretir, hicbir yere yuklemez/paylasmaz/kuyruga eklemez.
    Dosyalar 'preview' klasorune yazilir; workflow bunu 'preview' adli artifact olarak saklar."""
    if not config.PIXABAY_API_KEY and not getattr(config, "GEMINI_API_KEY", ""):
        raise RuntimeError("PIXABAY_API_KEY ve GEMINI_API_KEY bos: GitHub Secrets'a ekleyin")
    selected_series = _pick_series_for_today()
    note = f"AI fikri + dogrulama ({selected_series})"
    try:
        ideas = ai.complete_json(
            PLAN_SYS,
            f"Target series for today: {selected_series}\nRecent performance:\n{metrics.summary()}",
        )
        ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
        for i in ideas:
            i["series"] = _normalize_series(i, fallback_series=selected_series)
        verdict = ai.complete_json(VERIFY_SYS, str([
            {
                "i": n,
                "series": i["series"],
                "subject_keyword": i.get("subject_keyword", ""),
                "lines": i["lines"],
                "narration": i.get("narration", ""),
                "caption_body": i.get("caption_body", ""),
            }
            for n, i in enumerate(ideas)
        ]))
        good = {int(v["i"]) for v in verdict if isinstance(v, dict) and v.get("ok") is True}
        ideas = [i for n, i in enumerate(ideas) if n in good]
    except ai.AIUnavailable:
        ideas = []
    if not ideas:
        ideas = random.sample(FALLBACK_IDEAS, k=min(3, len(FALLBACK_IDEAS)))
        note = f"YEDEK fikir ({selected_series})"
    preview = config.ROOT / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    for idea in ideas:
        idea["series"] = _normalize_series(idea, fallback_series=idea.get("series") or selected_series)
        mode = _audio_mode(idea)
        narr = _narration(idea)
        post_caption = _build_post_caption(idea, mode)
        with tempfile.TemporaryDirectory() as td:
            vid, link, prebuilt_mp4, vsrc = _build_visual_for_idea(idea, td, mode)
            out = Path(td) / "out.mp4"
            asrc = render(
                [_sanitize(x) for x in idea["lines"][:4]],
                link,
                out,
                narration=narr,
                ambient_idea=idea,
                prebuilt_video=prebuilt_mp4,
            )
            shutil.copy(out, preview / "sample.mp4")
        if vid.get("id") and not str(vid.get("id")).startswith("pexels:"):
            _mark_pixabay_used(vid.get("id"))
        info = [
            f"seri: {idea.get('series')}",
            f"title: {idea.get('title')}",
            f"gorsel kaynagi: {vsrc}",
            f"ses kaynagi: {asrc}",
            f"fikir kaynagi: {note}",
            f"ses modu: {mode} ({'konusmali seslendirme' if mode == 'voiceover' else 'konusmasiz doga/ortam sesi'})",
            f"aciklama (caption): {post_caption}",
            "lines:",
        ] + [f"  - {x}" for x in idea["lines"][:4]] + [
            f"question: {idea.get('question')}",
            f"hashtags: {idea.get('hashtags')}",
            f"klip sayfasi / kaynak: {vid.get('pageURL')}",
            f"klip sahibi: {vid.get('user')}",
            f"klip etiketleri: {vid.get('tags')}",
        ]
        (preview / "sample.txt").write_text("\n".join(info), encoding="utf-8")
        return f"sample ok ({idea.get('series')} | {mode} | {vsrc} | {asrc}): {vid.get('pageURL')}"
    raise RuntimeError("Uygun klip veya gorsel uretilemedi")
