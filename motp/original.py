"""Günlük/haftalık özgün içerik: Performansa ve kitleye göre kendi özel serilerini türeten
AI fikir motoru + bilgi doğrulama + anlatıya birebir uyumlu çok-sahnelli görsel üretimi
(stok veya anlatı sahnelerine göre AI görsel) + gerçekçi seslendirme (TTS/Gemini) / doğa sesi."""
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

# Yalnizca ilham/ornek niteligindedir; sistem bunlara bagli kalmadan kendi ozgun serilerini uretir.
EXAMPLE_SERIES_SEEDS = [
    "Myth or Fact?",
    "Spot It!",
    "Animal Superpowers",
    "Baby Animal Monday",
    "Top 5",
    "Endangered Alert",
    "Wild Near You",
    "Trending in Nature",
]

AMBIENT_SERIES_KEYWORDS = (
    "spot", "calm", "quiet", "peaceful", "stillness", "soundscape", "ambient",
    "baby", "hatchling", "cub", "calf", "sleep", "drift", "soothing",
)

# Yemek/mutfak/pisirme alakasiz klip veya sahnelerini filtrelemek icin olumsuz kelimeler
COOKING_NOISE_TOKENS = (
    "cook", "cooking", "grill", "grilling", "pan", "skillet", "fry", "frying",
    "boil", "boiling", "steam", "steaming", "recipe", "kitchen", "chef", "plate",
    "dish", "food", "eat", "eating", "dinner", "meal", "restaurant", "garlic", "butter",
)

PLAN_SYS = """You are the creative director for the Instagram wildlife & nature page @Miraclesontheplanett (US+Europe audience, English).
Given recent performance data, invent fresh, original series concepts about wildlife and nature tailored to this audience—do NOT feel bound to repeat any example series names; invent your own distinctive series titles and angles, evolving them over time based on what performs best.
For today's batch, propose 5 distinct ideas across original series concepts, varied in angle and audio style.

CRITICAL VISUAL-SUBJECT & MULTI-SCENE ALIGNMENT:
Every single visual scene in the video MUST match the exact wildlife subject, behavior, and facts told in the on-screen lines, narration, and caption! NEVER pick cooking, kitchen, food preparation, or unrelated clips.
- Choose a clear, searchable "subject_keyword" (single core noun like "mantis shrimp", "dolphin", "turtle", "eagle", "octopus", "fox", "owl", "deer", "whale") and "search_query" that directly depicts the real wildlife subject in nature.
- Provide "scenes": a list of 3 distinct, sequential visual scene descriptions (each with "search_query" and "visual_prompt") that illustrate the progression of the narration/lines (e.g., Scene 1: subject in habitat / close-up; Scene 2: specific action, adaptation, or behavior described in the narration; Scene 3: environmental impact or natural outcome). Each "visual_prompt" must describe a realistic documentary nature scene in vertical 9:16 framing with zero text, captions, or watermarks.

AUDIO & CAPTION STRATEGY:
Decide "audio_mode" for retention and saves:
- "voiceover": spoken narration (35-55 words) when fast-paced facts, comparisons, surprising adaptations, conservation stories, or explanations benefit from spoken voice. Write "narration" in a natural, conversational, documentary-host style with short sentences, commas/pauses, and natural pacing (avoid robotic tongue-twisters or overly stiff phrasing).
- "ambient": natural soundscape (ocean/birds/wind/forest/rain) with NO spoken narration, paired with a richer informative "caption_body" below the post — great for observation challenges, tranquil wildlife moments, or immersive nature scenes.
- Provide a rich "sound_prompt" describing the exact natural audio atmosphere needed for the scene.
- Also provide "music_prompt" and "music_query" describing a subtle, gentle, non-intrusive background music track that fits the mood of the wildlife story without ever overpowering spoken narration or nature sounds (e.g. "soft warm ambient pad and gentle acoustic marimba/piano texture", "calm subtle cinematic nature underscore with very soft strings").

Only include facts you are highly confident are true and widely documented; no exact numbers unless certain; no medical/political claims.
Return ONLY a JSON array of objects:
{
  "title": str,
  "series": str (an original or evolving wildlife/nature series name, 2-4 words, plain text),
  "subject_keyword": str (core subject noun to verify in video tags),
  "search_query": str (stock video search for the primary subject in nature),
  "visual_prompt": str (photographic wildlife/nature scene description for AI fallback, no text/watermarks),
  "scenes": [
    {"search_query": str, "visual_prompt": str},
    {"search_query": str, "visual_prompt": str},
    {"search_query": str, "visual_prompt": str}
  ],
  "audio_mode": "voiceover" | "ambient",
  "ambient_query": str,
  "sound_prompt": str,
  "music_query": str,
  "music_prompt": str,
  "lines": [3-4 short on-screen lines, each <=60 chars, first line is a curiosity hook, plain text, NO emojis],
  "narration": str (if voiceover: 35-55 word natural spoken English voiceover script; if ambient: empty string ""),
  "caption_body": str (2-4 engaging, informative sentences for the Instagram post description/caption, plain text, no hashtags),
  "question": str (comment-inviting question),
  "hashtags": [5-8],
  "story_text": str
}."""

VERIFY_SYS = """You are a strict fact-checker and visual-consistency reviewer for wildlife claims.
Input: JSON array of ideas with series, subject_keyword, scenes, on-screen lines, narration script, and caption_body.
For each index return {"i": int, "ok": bool, "reason": str}.
ok=false if any claim is wrong, misleading, exaggerated, or not well-documented, if scenes/queries mention cooking/food/kitchen, OR if lines/narration/caption make specific animal claims not tied to subject_keyword. Return ONLY a JSON array."""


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


def _recent_series_names(c=None, limit=14):
    """Son uretilen ozgun iceriklerde gecen seri isimlerini dondurur."""
    names = []
    try:
        conn = c or db.connect()
        rows = conn.execute(
            "SELECT reasoning FROM ai_scores WHERE candidate_id IN "
            "(SELECT id FROM candidates WHERE kind='ORIGINAL' ORDER BY id DESC LIMIT ?)",
            (limit,),
        ).fetchall()
        for r in rows:
            txt = (r["reasoning"] or "").strip()
            if "(" in txt:
                cand_series = txt.split("(", 1)[0].strip()
                if cand_series and cand_series.lower() not in {"original verified"}:
                    names.append(cand_series)
    except Exception:
        pass
    return names


def _pick_series_direction(c=None):
    """Son kullanilan serilere bakarak yeni/farkli bir seri yonergesi uretir."""
    recent = _recent_series_names(c=c, limit=14)
    recent_low = {x.lower() for x in recent}
    unused_seeds = [s for s in EXAMPLE_SERIES_SEEDS if s.lower() not in recent_low]
    seed_hint = random.choice(unused_seeds) if unused_seeds else "Invent a brand-new original wildlife/nature series concept"
    return recent, seed_hint


def _clean_series_name(raw_series, fallback_title=""):
    """AI tarafindan uretilen ozel seri adini temizler; bos gelirse baslik/konudan ozel bir seri adi turetir."""
    s = _plain(_sanitize(raw_series or ""))
    s = re.sub(r"^\[[^\]]+\]\s*", "", s).strip(" -–—:;")
    if len(s) >= 2:
        return s[:45]
    title_clean = _plain(_sanitize(fallback_title or ""))
    if title_clean:
        words = [w for w in re.findall(r"[A-Za-z0-9']+", title_clean) if len(w) > 2][:3]
        if words:
            return " ".join(w.capitalize() for w in words)[:45]
    return "Wild Chronicles"


def _audio_mode(idea):
    mode = str(idea.get("audio_mode") or "").strip().lower()
    if mode in ("ambient", "nature", "soundscape", "silent"):
        return "ambient"
    if mode == "voiceover":
        return "voiceover"
    series = _clean_series_name(idea.get("series"), idea.get("title"))
    s_low = series.lower()
    if any(k in s_low for k in AMBIENT_SERIES_KEYWORDS):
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
    series = _clean_series_name(idea.get("series"), idea.get("title"))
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
            m_aud = getattr(config, "GEMINI_AUDIO_MODEL", "") or "gemini-3.5-flash-lite"
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{m_aud}:generateContent"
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

    return _generate_ai_ambient_wav(idea, out_wav, target_seconds=target_seconds)


def _humanize_voice_wav(wav_path, tmp_dir):
    """Mevcut TTS ciktisina dogal nefes/akicilik ve sicak belgesel tonu kazandirir."""
    wav_p = Path(wav_path)
    if not wav_p.exists():
        return wav_p, "tts"
    polished = Path(tmp_dir) / "voice_natural.wav"
    # Hafif hiz (1.03x -> 1/1.03 asetrate) ve dogal belgesel eq + kompresyon
    af = (
        "highpass=f=75,"
        "equalizer=f=180:width_type=o:width=1.5:g=1.8,"
        "equalizer=f=3200:width_type=o:width=1.5:g=-1.5,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=12:release=140,"
        "loudnorm=I=-16:TP=-1.5:LRA=11"
    )
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(wav_p), "-af", af, "-ar", "44100", "-ac", "2", str(polished)],
            check=True,
            timeout=60,
        )
        if polished.exists() and polished.stat().st_size > 0:
            return polished, "tts_natural"
    except Exception as e:
        log.info("Voice polish skipped (%s), using raw TTS wav", type(e).__name__)
    return wav_p, "tts"


def _prepare_voiceover_audio(narration, tmp_dir):
    """Konusma metni icin once daha dogal/gercekci ses uretmeyi dener (varsa Gemini audio),
    yoksa veya basarisiz olursa tts.speak + dogal tonlama isleminden gecirir."""
    out_wav = tmp_dir / "voice.wav"
    api_key = getattr(config, "GEMINI_API_KEY", "") or ""
    if api_key:
        try:
            m_vo = getattr(config, "GEMINI_AUDIO_MODEL", "") or "gemini-3.5-flash-lite"
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{m_vo}:generateContent"
            r = httpx.post(
                f"{endpoint}?key={api_key}",
                json={
                    "contents": [{
                        "parts": [{
                            "text": (
                                "Read the following wildlife documentary script in a calm, warm, natural human narrator voice "
                                "with natural pacing and clear articulation (no robotic monotone, no exaggerated hype): "
                                f"{narration}"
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
                            raw_in = Path(tmp_dir) / "gemini_voice.bin"
                            raw_in.write_bytes(raw_bytes)
                            subprocess.run(
                                [
                                    "ffmpeg", "-y", "-v", "error",
                                    "-i", str(raw_in),
                                    "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                                    "-ar", "44100", "-ac", "2",
                                    str(out_wav),
                                ],
                                check=True,
                                timeout=60,
                            )
                            if out_wav.exists() and out_wav.stat().st_size > 0:
                                return out_wav, "gemini_voice"
        except Exception as e:
            log.info("Gemini natural voice unavailable (%s), falling back to tts.speak", type(e).__name__)

    tts.speak(narration, out_wav)
    return _humanize_voice_wav(out_wav, tmp_dir)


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


def _is_cooking_noise(text):
    low = (text or "").lower()
    tokens = set(re.findall(r"[a-z]+", low))
    if tokens & set(COOKING_NOISE_TOKENS):
        return True
    return any(k in low for k in ("shrimp scampi", "garlic butter", "fried shrimp", "cooking shrimp"))


def _tag_matches_subject(tags_str, subject_stem):
    if not subject_stem:
        return True
    return subject_stem in (tags_str or "").lower()


def _pexels_search(query, subj_stem, blocked, min_h=720):
    """Pexels API anahtari varsa once konuyla uyumlu klip arar."""
    api_key = getattr(config, "PEXELS_API_KEY", "") or ""
    if not api_key or _is_cooking_noise(query):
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
            if not (6 <= dur <= 60):
                continue
            url_slug = str(v.get("url") or "").lower()
            if _is_cooking_noise(url_slug):
                continue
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
    if _is_cooking_noise(query):
        return None, None, False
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
            if not (6 <= (v.get("duration") or 0) <= 60):
                continue
            tags_str = (v.get("tags") or "").lower()
            if _is_cooking_noise(tags_str):
                continue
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


def _generate_ai_scene_mp4(scene_desc, subject, out_mp4, duration_sec=5.0, motion_seed=0):
    """Verilen sahne tarifine gore 9:16 gercekci doga gorseli uretip hareketli sahne (.mp4) olusturur."""
    api_key = getattr(config, "GEMINI_API_KEY", "") or ""
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY eksik; AI gorsel uretilemiyor")

    clean_desc = _sanitize(scene_desc)
    prompt = (
        f"Generate a vertical 9:16 photorealistic wildlife photograph: {clean_desc}. "
        "Authentic natural history documentary photography, realistic environment, sharp focus on the subject, "
        "no cooking, no food, no kitchen, no text, no captions, no watermarks."
    )

    img_bytes = None
    models_to_try = [
        getattr(config, "GEMINI_IMAGE_MODEL", "") or "",
        "gemini-3.5-flash-lite",
        "gemini-flash-latest",
        "gemini-3.8-flash",
    ]
    tried = set()
    last_exc = None
    for m_name in models_to_try:
        m_clean = (m_name or "").strip()
        if not m_clean or m_clean in tried:
            continue
        tried.add(m_clean)
        try:
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{m_clean}:generateContent"
            r = httpx.post(
                f"{endpoint}?key={api_key}",
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseModalities": ["IMAGE"]},
                },
                timeout=90,
            )
            if r.status_code in (404, 429, 503):
                last_exc = httpx.HTTPStatusError(f"HTTP {r.status_code} for {m_clean}", request=r.request, response=r)
                continue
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
            if img_bytes:
                break
        except Exception as exc:
            last_exc = exc
            continue

    if not img_bytes and last_exc is not None:
        raise last_exc

    if not img_bytes:
        raise RuntimeError("Gemini gorsel yaniti bos dondu")

    with tempfile.TemporaryDirectory() as td:
        img_path = Path(td) / "ai_scene.png"
        img_path.write_bytes(img_bytes)
        fps = 25
        phase = motion_seed * 1.15
        vf = (
            f"scale=1280:2276:force_original_aspect_ratio=increase,"
            f"crop=1080:1920:x='(iw-1080)*(0.5+0.28*sin(n/{fps}*0.25+{phase:.2f}))':y='(ih-1920)*(0.5+0.22*cos(n/{fps}*0.22+{phase:.2f}))',"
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

    return {
        "id": None,
        "pageURL": "AI Generated Multi-Scene Visual (Gemini)",
        "user": "AI Generated",
        "tags": f"ai generated, {(subject or 'wildlife').lower()}",
    }


def _extract_scene_specs(idea):
    """Fikir icinden anlatinin adimlarini gosteren 3 farkli sahne tanimi cikarir."""
    subject = _sanitize(idea.get("subject_keyword") or idea.get("title") or "wildlife")
    narration = _sanitize(idea.get("narration") or idea.get("caption_body") or "")
    base_prompt = _sanitize(
        idea.get("visual_prompt")
        or f"Realistic nature documentary shot of {subject} in its natural wild habitat, soft natural light"
    )
    raw_scenes = idea.get("scenes")
    specs = []
    if isinstance(raw_scenes, list):
        for sc in raw_scenes[:3]:
            if isinstance(sc, dict):
                sq = _sanitize(sc.get("search_query") or idea.get("search_query") or subject)
                vp = _sanitize(sc.get("visual_prompt") or "")
                if sq or vp:
                    specs.append({
                        "search_query": sq,
                        "visual_prompt": vp or f"{base_prompt}, depicting {narration[:120] if narration else sq}",
                    })
    default_angles = [
        ("natural wild habitat close-up", f"Close-up natural documentary photograph of {subject} in its real wild habitat, authentic behavior, no text or food"),
        ("active behavior and adaptation", f"Action and behavioral moment of {subject} in the wild illustrating: {narration[:140] if narration else subject}, realistic documentary photo, no text"),
        ("wider natural environment context", f"Wide environmental documentary view of {subject} within its natural ecosystem and habitat, natural lighting, no text"),
    ]
    idx = len(specs)
    while len(specs) < 3:
        lbl, p_txt = default_angles[idx % len(default_angles)]
        q_txt = f"{subject} {lbl}".strip() if idx > 0 else _sanitize(idea.get("search_query") or subject)
        specs.append({"search_query": q_txt, "visual_prompt": p_txt})
        idx += 1
    return specs[:3], subject


def _stitch_scene_clips(clip_paths, out_mp4, per_scene_sec=5.0):
    """Farkli sahne kliplerini 1080x1920 dikey formatta sirayla birlestirir."""
    with tempfile.TemporaryDirectory() as td:
        norm_files = []
        for idx, cp in enumerate(clip_paths):
            np = Path(td) / f"norm_{idx}.mp4"
            vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=25,format=yuv420p"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-stream_loop", "-1", "-i", str(cp),
                    "-t", f"{per_scene_sec:.2f}",
                    "-vf", vf,
                    "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    str(np),
                ],
                check=True,
                timeout=300,
            )
            norm_files.append(np)
        concat_list = Path(td) / "scenes.txt"
        concat_list.write_text("\n".join(f"file '{p}'" for p in norm_files), encoding="utf-8")
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:v", "copy", "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
            timeout=300,
        )




def _synth_gentle_music_wav(out_wav, mood_text="calm nature", seconds=14.0, sr=44100):
    """Konusmayi veya doga sesini bastirmayan, yumusak ve uyumlu bir arka plan fon muzigi sentezler."""
    n_samples = int(seconds * sr)
    low = (mood_text or "").lower()
    # Konu atmosferine gore uyumlu armonik akor dizisi (Hz)
    if any(k in low for k in ("ocean", "deep", "sea", "whale", "turtle", "dolphin", "water")):
        chords = [
            (130.81, 196.00, 261.63),  # C3 - G3 - C4
            (110.00, 164.81, 246.94),  # A2 - E3 - B3
            (174.61, 220.00, 261.63),  # F3 - A3 - C4
            (196.00, 246.94, 293.66),  # G3 - B3 - D4
        ]
    elif any(k in low for k in ("snow", "winter", "arctic", "fox", "wolf", "mountain", "peak")):
        chords = [
            (146.83, 220.00, 293.66),  # D3 - A3 - D4
            (130.81, 196.00, 246.94),  # C3 - G3 - B3
            (116.54, 174.61, 220.00),  # Bb2 - F3 - A3
            (130.81, 196.00, 261.63),  # C3 - G3 - C4
        ]
    else:
        chords = [
            (146.83, 220.00, 277.18),  # D3 - A3 - C#4
            (196.00, 246.94, 293.66),  # G3 - B3 - D4
            (110.00, 164.81, 220.00),  # A2 - E3 - A3
            (164.81, 246.94, 329.63),  # E3 - B3 - E4
        ]

    chord_dur = 3.5
    lp = 0.0
    frames = bytearray()
    for i in range(n_samples):
        t = i / sr
        c_idx = int(t / chord_dur) % len(chords)
        local_t = t % chord_dur
        # Her akor gecisinde yumusak zarf
        c_env = min(1.0, local_t / 0.7, max(0.0, (chord_dur - local_t) / 0.8))
        freqs = chords[c_idx]
        pad = 0.0
        for idx_f, f in enumerate(freqs):
            slow_lfo = 0.75 + 0.25 * math.sin(2 * math.pi * (0.09 + idx_f * 0.03) * t + idx_f)
            tone = (
                0.65 * math.sin(2 * math.pi * f * t)
                + 0.25 * math.sin(2 * math.pi * (f * 2.0) * t + 0.4)
                + 0.10 * math.sin(2 * math.pi * (f * 0.5) * t)
            )
            pad += tone * slow_lfo / len(freqs)

        # Çok hafif yumuşak pluck/marimba dokunuşu (her ~1.75 sn'de bir)
        note_t = t % 1.75
        pluck_env = math.exp(-note_t * 6.5) if note_t < 0.9 else 0.0
        pluck_freq = freqs[(int(t / 1.75) + 1) % len(freqs)] * 2.0
        pluck = 0.16 * pluck_env * math.sin(2 * math.pi * pluck_freq * t)

        raw_sig = (pad * 0.45 + pluck) * c_env
        # Yumusak low-pass filtre ile tiz/sertlik birakma
        lp = 0.92 * lp + 0.08 * raw_sig
        fade_in_out = min(1.0, t / 1.0, max(0.0, (seconds - t) / 1.2))
        val = max(-0.75, min(0.75, lp * fade_in_out))
        frames += struct.pack("<h", int(val * 32767))

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _prepare_background_music(idea, tmp_dir, target_seconds=14.0, has_voiceover=False):
    """Icerige uyumlu, sesi bastirmayan hafif bir fon muzigi hazirlar.
    Dondurur: (wav_path_or_none, music_source_label)."""
    out_wav = Path(tmp_dir) / "bg_music.wav"
    info = idea or {}
    q = (info.get("music_query") or info.get("ambient_query") or info.get("search_query") or "calm ambient nature").strip()
    m_prompt = _sanitize(info.get("music_prompt") or f"Subtle calm background music matching {info.get('title') or q}")

    # 1. Pixabay Audio uzerinde hafif fon muzigi/ambient aramayi dene
    try:
        r = httpx.get(
            "https://pixabay.com/api/audio/",
            params={
                "key": config.PIXABAY_API_KEY,
                "q": f"ambient {q}"[:80],
                "per_page": 10,
            },
            timeout=15,
        )
        if r.status_code == 200:
            hits = [
                h for h in r.json().get("hits", [])
                if h.get("url") and (h.get("duration") or 0) >= 6
            ]
            if hits:
                chosen = random.choice(hits)
                raw_m = media.download(chosen["url"], tmp_dir)
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-stream_loop", "-1", "-i", str(raw_m),
                        "-t", f"{target_seconds:.2f}",
                        "-ar", "44100", "-ac", "2",
                        str(out_wav),
                    ],
                    check=True,
                    timeout=60,
                )
                return out_wav, "stock:PixabayMusic"
    except Exception as e:
        log.info("Pixabay music unavailable (%s), synthesizing gentle underscore", type(e).__name__)

    # 2. Icerik ruhuna uygun yumusak fon muzigi sentezle
    mood_ctx = f"{m_prompt} {q} {info.get('title', '')}"
    _synth_gentle_music_wav(out_wav, mood_text=mood_ctx, seconds=target_seconds)
    return out_wav, "ai_gentle_music"


def render(lines, src_url, out, narration=None, ambient_idea=None, prebuilt_video=None):
    """1080x1920 dikey video.
    Dondurur: audio_source_label ('gemini_voice', 'tts_natural', 'tts', 'stock:PixabayAudio', 'ai_audio', 'ai_soundscape', veya 'none').
    """
    font = _font()
    tmp = Path(out).parent
    lines = [x for x in (_plain(l)[:60] for l in lines) if x]
    wav = None
    audio_src = "none"
    if narration:
        wav, audio_src = _prepare_voiceover_audio(narration, tmp)
        total = min(max(tts.duration(wav) + 1.0, 8.0), 55.0)
    else:
        total = min(max(3.8 * max(len(lines), 3), 10.0), 18.0)
        wav, audio_src = _prepare_ambient_audio(ambient_idea or {}, tmp, target_seconds=total)

    raw = Path(prebuilt_video) if prebuilt_video else media.download(src_url, tmp)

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

    music_wav, msrc = _prepare_background_music(
        ambient_idea or {},
        tmp,
        target_seconds=total,
        has_voiceover=bool(narration),
    )
    if wav and Path(wav).exists() and music_wav and Path(music_wav).exists():
        audio_src = f"{audio_src}+{msrc}"
    elif music_wav and Path(music_wav).exists() and audio_src == "none":
        audio_src = msrc

    cmd = ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(raw)]
    if wav and Path(wav).exists() and music_wav and Path(music_wav).exists():
        # Konusma varsa fon muzigi cok dusuk (-22dB civari / 0.14), doga sesi varsa hafif altta (0.22)
        m_gain = 0.14 if narration else 0.22
        main_af = "loudnorm=I=-16:TP=-1.5:LRA=11,apad" if narration else "volume=0.55,apad"
        fc = (
            f"[1:a]{main_af}[main];"
            f"[2:a]volume={m_gain:.2f},afade=t=in:st=0:d=1.2,afade=t=out:st={max(0.0, total - 1.5):.2f}:d=1.5,apad[bg];"
            f"[main][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        cmd += [
            "-i", str(wav),
            "-i", str(music_wav),
            "-filter_complex", fc,
            "-map", "0:v:0",
            "-map", "[aout]",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        ]
    elif wav and Path(wav).exists():
        af = "loudnorm=I=-16:TP=-1.5:LRA=11,apad" if narration else "volume=0.55,apad"
        cmd += ["-i", str(wav), "-map", "0:v:0", "-map", "1:a:0",
                "-af", af, "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    elif music_wav and Path(music_wav).exists():
        cmd += [
            "-i", str(music_wav),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-af", f"volume=0.22,afade=t=in:st=0:d=1.2,afade=t=out:st={max(0.0, total - 1.5):.2f}:d=1.5,apad",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        ]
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
    """Anlatidaki her sahne icin once konuyla eslesen stok klip arar; bulamazsa
    anlatiya birebir uygun AI sahnesi uretir ve 3 farkli sahneyi tek videoda birlestirir.
    Dondurur: (vid_meta, link_or_none, prebuilt_mp4_or_none, visual_source_label)."""
    scene_specs, subject = _extract_scene_specs(idea)
    per_scene_sec = 5.6 if mode == "voiceover" else 4.8
    used_stock_ids = set()
    clip_paths = []
    sources_used = []
    primary_meta = None

    for idx, sc in enumerate(scene_specs):
        vid, link, matched = _pixabay_search(
            sc["search_query"],
            skip_ids=used_stock_ids,
            subject_keyword=subject,
        )
        if matched and link:
            vid_id = vid.get("id")
            if vid_id and not str(vid_id).startswith("pexels:"):
                used_stock_ids.add(vid_id)
                _mark_pixabay_used(vid_id)
            downloaded = media.download(link, Path(td_path))
            clip_paths.append(downloaded)
            src_name = "Pexels" if str(vid_id or "").startswith("pexels:") else "Pixabay"
            sources_used.append(f"stock:{src_name}")
            if primary_meta is None:
                primary_meta = vid
        else:
            ai_clip = Path(td_path) / f"ai_scene_{idx}.mp4"
            try:
                ai_meta = _generate_ai_scene_mp4(
                    sc["visual_prompt"],
                    subject,
                    ai_clip,
                    duration_sec=per_scene_sec,
                    motion_seed=idx,
                )
                clip_paths.append(ai_clip)
                sources_used.append("ai_scene")
                if primary_meta is None:
                    primary_meta = ai_meta
            except Exception as ai_err:
                log.warning("scene %s AI visual skipped due to %s", idx, type(ai_err).__name__)
                if not clip_paths:
                    # Stoktan tek bir genel konu klibi daha dene
                    fb_vid, fb_link, fb_ok = _pixabay_search(subject, skip_ids=used_stock_ids, subject_keyword=subject)
                    if fb_ok and fb_link:
                        clip_paths.append(media.download(fb_link, Path(td_path)))
                        sources_used.append("stock:fallback")
                        if primary_meta is None:
                            primary_meta = fb_vid
                    else:
                        raise

    stitched_mp4 = Path(td_path) / "multiscene.mp4"
    _stitch_scene_clips(clip_paths, stitched_mp4, per_scene_sec=per_scene_sec)

    unique_srcs = list(dict.fromkeys(sources_used))
    if unique_srcs == ["ai_scene"]:
        vsrc = "ai_generated_multiscene"
    elif "ai_scene" in unique_srcs:
        vsrc = "mixed_multiscene"
    else:
        vsrc = f"{unique_srcs[0]}_multiscene"

    meta = primary_meta or {
        "id": None,
        "pageURL": "Multi-Scene Wildlife Visuals",
        "user": "Wildlife Visual Pipeline",
        "tags": subject.lower(),
    }
    if len(unique_srcs) > 1 or unique_srcs == ["ai_scene"]:
        meta = {
            **meta,
            "pageURL": f"{meta.get('pageURL') or 'Wildlife Pipeline'} (3-scene story)",
        }
    return meta, None, stitched_mp4, vsrc


def _produce_batch(target_count=1):
    """Belirtilen sayida (varsayilan 1 = gunluk 1 ozgun icerik) AI'in kendi ozel serilerini tureterek
    anlatiya uyumlu cok sahneli ozgun video uretir."""
    if not config.PIXABAY_API_KEY and not getattr(config, "GEMINI_API_KEY", ""):
        return 0
    recent_series, seed_hint = _pick_series_direction()
    prompt_user = (
        f"Recently used series (create fresh, distinct series concepts and avoid repeating these): {recent_series}\n"
        f"Optional inspiration prompt: {seed_hint}\n"
        f"Recent performance:\n{metrics.summary()}"
    )
    ideas = ai.complete_json(PLAN_SYS, prompt_user)
    ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
    for i in ideas:
        i["series"] = _clean_series_name(i.get("series"), i.get("title"))

    verdict = ai.complete_json(VERIFY_SYS, str([
        {
            "i": n,
            "series": i["series"],
            "subject_keyword": i.get("subject_keyword", ""),
            "scenes": i.get("scenes", []),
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
            series_name = _clean_series_name(idea.get("series"), idea.get("title"))
            idea["series"] = series_name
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
        credit = "AI Generated Multi-Scene" if "ai_generated" in vsrc else f"Footage by {vid.get('user') or 'Creator'} ({vsrc})"
        with db.connect() as c:
            cur = c.execute(
                "INSERT INTO candidates(source_handle,media_id,permalink,caption,media_url,kind,credit,ts,status,asset_id,created_at,ratio) "
                "VALUES('original',?,?,?,?,'ORIGINAL',?,?,'selected',?,?,?)",
                (tag, vid.get("pageURL"), post_caption, url, credit, db.iso(), asset, db.iso(), 3.0))
            c.execute("INSERT INTO ai_scores(candidate_id,score,reasoning,hook,question,hashtags,story_text) VALUES(?,?,?,?,?,?,?)",
                      (cur.lastrowid, 9.0, f"{series_name} ({mode}, {vsrc}, {asrc})", _plain(_sanitize(idea["lines"][0])),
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


# Yedek fikirler (AI/dogrulama gecmediginde veya kesinti halinde kullanilir).
FALLBACK_IDEAS = [
    {
        "title": "Do Octopuses Have Three Hearts?",
        "series": "Deep Sea Oddities",
        "subject_keyword": "octopus",
        "visual_prompt": "Underwater documentary photo of an octopus resting on coral reef rocks in clear blue ocean water",
        "scenes": [
            {"search_query": "octopus underwater reef", "visual_prompt": "Close-up wildlife documentary shot of a wild octopus resting on a colorful coral reef in clear blue ocean water, no text or food"},
            {"search_query": "octopus swimming ocean", "visual_prompt": "Underwater nature scene showing an octopus gliding smoothly over rocky seabed and sea plants, natural lighting, no text"},
            {"search_query": "coral reef ocean underwater", "visual_prompt": "Wide underwater documentary view of a vibrant coral reef ecosystem supporting marine life, natural daylight, no text"},
        ],
        "audio_mode": "voiceover",
        "ambient_query": "ocean underwater",
        "sound_prompt": "Calm underwater ocean current with gentle bubbles around a coral reef",
        "lines": [
            "Deep Sea Oddities: 3 hearts",
            "Two pump blood to the gills",
            "One pumps it to the body",
            "Built for deep ocean survival",
        ],
        "narration": "Did you know octopuses actually have three hearts? Two of them pump blood directly to the gills, while the third heart circulates oxygen-rich blood to the rest of the body.",
        "caption_body": "Octopuses have three hearts working together in the deep sea. Two pump blood through the gills, while the third sends it across the body—and actually pauses while they swim.",
        "question": "Which sea creature adaptation amazes you most?",
        "hashtags": ["#octopus", "#oceanlife", "#didyouknow", "#wildlife", "#nature"],
        "story_text": "Deep Sea Oddities: 3 hearts.",
    },
    {
        "title": "Sea Turtles Crossing Oceans",
        "series": "Ocean Wanderers",
        "subject_keyword": "turtle",
        "visual_prompt": "Photorealistic sea turtle gliding through sunlit turquoise ocean water above sandy seabed",
        "scenes": [
            {"search_query": "sea turtle swimming underwater", "visual_prompt": "Underwater documentary shot of a wild sea turtle gliding gracefully through sunlit turquoise ocean water, no text"},
            {"search_query": "ocean waves sandy beach", "visual_prompt": "Natural coastal ocean swells rolling gently toward a sandy turtle nesting shore in morning light, no text"},
            {"search_query": "deep blue ocean water", "visual_prompt": "Expansive open ocean current in clear blue water where migratory marine species travel, natural lighting, no text"},
        ],
        "audio_mode": "ambient",
        "ambient_query": "ocean waves underwater",
        "sound_prompt": "Soothing underwater ocean swells and gentle coastal waves",
        "lines": [
            "Ocean Wanderers: Sea turtles",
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
        "series": "Survival Shifts",
        "subject_keyword": "fox",
        "visual_prompt": "Wild fox standing alert in crisp winter snow with soft natural daylight in northern wilderness",
        "scenes": [
            {"search_query": "fox winter snow wildlife", "visual_prompt": "Wildlife documentary photo of a wild fox with thick winter coat standing alert in crisp snow, natural daylight, no text"},
            {"search_query": "fox forest wildlife", "visual_prompt": "Wild fox moving through a natural woodland habitat during seasonal transition, authentic nature photography, no text"},
            {"search_query": "snowy wilderness landscape", "visual_prompt": "Wide northern winter landscape with snow-covered terrain and cold crisp air, natural light, no text"},
        ],
        "audio_mode": "voiceover",
        "ambient_query": "winter wind snow",
        "sound_prompt": "Soft arctic breeze blowing across open snowfields",
        "lines": [
            "Survival Shifts: Seasonal foxes",
            "Thick fur shifts with seasons",
            "White in snow, earthy in summer",
            "Built for subzero survival",
        ],
        "narration": "Arctic foxes are built for extreme cold. Their thick fur turns pure white in winter to blend into the snow, then sheds to brown or gray in summer to match tundra rocks.",
        "caption_body": "Foxes adapt remarkably to seasonal shifts—with Arctic foxes turning white in winter snow and brown in summer tundra—while compact ears and dense fur help retain body heat.",
        "question": "Would you survive an Arctic winter?",
        "hashtags": ["#fox", "#wildlife", "#naturefacts", "#winter", "#animals"],
        "story_text": "Survival Shifts: Seasonal coats.",
    },
    {
        "title": "Eagles Riding Thermal Currents",
        "series": "Skyward Instincts",
        "subject_keyword": "eagle",
        "visual_prompt": "Wild eagle soaring high with wide wings spread against rocky mountain peaks and clear sky",
        "scenes": [
            {"search_query": "eagle flying sky", "visual_prompt": "Wildlife documentary shot of a wild eagle soaring high with wide wings spread against clear sky, no text"},
            {"search_query": "hawk bird of prey flight", "visual_prompt": "Bird of prey gliding smoothly on rising air currents above rocky ridges, natural light, no text"},
            {"search_query": "rocky mountain peaks sky", "visual_prompt": "Wide mountain ridge and sky landscape where thermal updrafts form over sunlit cliffs, no text"},
        ],
        "audio_mode": "ambient",
        "ambient_query": "mountain wind birds",
        "sound_prompt": "High mountain wind currents and distant bird calls in open sky",
        "lines": [
            "Skyward Instincts: High peaks",
            "Riding invisible rising warm air",
            "Thermal currents lift them up",
            "Soaring with minimal effort",
        ],
        "narration": "",
        "caption_body": "Instead of burning energy with constant wingbeats, raptors locate invisible columns of rising warm air called thermals, spiraling upward effortlessly to scan wide terrain below.",
        "question": "Can you spot every movement in the sky?",
        "hashtags": ["#eagle", "#birds", "#wildlife", "#nature", "#sky"],
        "story_text": "Skyward Instincts: Thermal soaring.",
    },
    {
        "title": "Dolphin Signature Whistles",
        "series": "Hidden Signals",
        "subject_keyword": "dolphin",
        "visual_prompt": "Wild dolphins swimming together just beneath clear blue ocean waves in morning sunlight",
        "scenes": [
            {"search_query": "dolphins swimming ocean", "visual_prompt": "Underwater wildlife shot of wild dolphins swimming together in clear blue ocean water, morning sunlight, no text"},
            {"search_query": "dolphin pod underwater", "visual_prompt": "Close view of dolphins moving together as a pod beneath gentle ocean waves, natural light, no text"},
            {"search_query": "open ocean waves sunlight", "visual_prompt": "Wide view of calm blue ocean swells with sunlight filtering through the water surface, no text"},
        ],
        "audio_mode": "ambient",
        "ambient_query": "ocean waves dolphins",
        "sound_prompt": "Gentle rolling ocean waves and calm marine water movement",
        "lines": [
            "Hidden Signals: Whistle names",
            "Dolphins use signature whistles",
            "Helping pods stay connected",
            "Across stretches of open water",
        ],
        "narration": "",
        "caption_body": "It is a fact: dolphins develop unique signature whistles early in life that function much like names, helping pod members recognize and stay connected with one another in the wild.",
        "question": "What surprises you most about dolphins?",
        "hashtags": ["#dolphins", "#oceanlife", "#wildlife", "#didyouknow", "#nature"],
        "story_text": "Hidden Signals: Dolphin whistles.",
    },
]


def sample():
    """ONIZLEME: tek bir ornek video uretir, hicbir yere yuklemez/paylasmaz/kuyruga eklemez.
    Dosyalar 'preview' klasorune yazilir; workflow bunu 'preview' adli artifact olarak saklar."""
    if not config.PIXABAY_API_KEY and not getattr(config, "GEMINI_API_KEY", ""):
        raise RuntimeError("PIXABAY_API_KEY ve GEMINI_API_KEY bos: GitHub Secrets'a ekleyin")
    recent_series, seed_hint = _pick_series_direction()
    note = "AI ozel seri + dogrulama"
    try:
        ideas = ai.complete_json(
            PLAN_SYS,
            (
                f"Recently used series (create fresh, distinct series concepts and avoid repeating these): {recent_series}\n"
                f"Optional inspiration prompt: {seed_hint}\n"
                f"Recent performance:\n{metrics.summary()}"
            ),
        )
        ideas = [i for i in ideas if isinstance(i, dict) and i.get("lines")][:5]
        for i in ideas:
            i["series"] = _clean_series_name(i.get("series"), i.get("title"))
        verdict = ai.complete_json(VERIFY_SYS, str([
            {
                "i": n,
                "series": i["series"],
                "subject_keyword": i.get("subject_keyword", ""),
                "scenes": i.get("scenes", []),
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
        note = "YEDEK fikir (AI yok/dogrulama gecmedi)"
    preview = config.ROOT / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    for idea in ideas:
        series_name = _clean_series_name(idea.get("series"), idea.get("title"))
        idea["series"] = series_name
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
        info = [
            f"seri: {series_name}",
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
        return f"sample ok ({series_name} | {mode} | {vsrc} | {asrc}): {vid.get('pageURL')}"
    raise RuntimeError("Uygun klip veya gorsel uretilemedi")
