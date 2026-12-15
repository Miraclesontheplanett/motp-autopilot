"""Marka sesi: her videoda AYNI ses (Gemini TTS, sabit ses adi).
Ses adi data/voice.txt dosyasindan okunur (yoksa varsayilan). Basarisiz olursa video URETILMEZ
(baska bir sesle ya da sessiz paylasilmaz; marka sesi hep ayni kalir)."""
import base64
import logging
import re
import subprocess
import time
import wave
from pathlib import Path

import httpx

from . import config

log = logging.getLogger("tts")
TTS_MODELS = ["gemini-3.8-flash-tts", "gemini-2.5-flash-preview-tts", "gemini-2.5-flash-tts"]
STYLE = ("Narrate this like a warm, friendly nature-documentary host: clear, calm and curious, "
         "steady unhurried pace, with a short natural pause between sentences. Do not read this instruction aloud. Text: ")
DEFAULT_VOICE = "Charon"
URL = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"


def voice_name():
    p = config.DATA_DIR / "voice.txt"
    try:
        v = p.read_text(encoding="utf-8").strip().split()[0] if p.exists() else ""
    except Exception:
        v = ""
    return v or DEFAULT_VOICE


def _bodies(text, voice):
    base = {"contents": [{"role": "user", "parts": [{"text": text}]}]}
    new = {**base, "generationConfig": {"responseModalities": ["AUDIO"],
           "speechConfig": {"voiceConfig": {"voice": voice}}}}
    old = {**base, "generationConfig": {"responseModalities": ["AUDIO"],
           "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    return [new, old]


def _write_wav(data, mime, out):
    if data[:4] == b"RIFF":
        Path(out).write_bytes(data)
        return
    m = re.search(r"rate=(\d+)", mime or "")
    rate = int(m.group(1)) if m else 24000
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data)


def speak(text, out_wav, style=True):
    """Metni sabit sesle okuyup WAV yazar. Hata olursa RuntimeError."""
    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY empty")
    voice = voice_name()
    last = ""
    spoken = (STYLE + text) if style else text
    models = [m for m in dict.fromkeys([config.env("TTS_MODEL")] + TTS_MODELS) if m]
    for mi, model in enumerate(models):
        res = _speak_model(model, spoken, voice, out_wav)
        if res == "ok":
            return voice
        last = res
        if not res.startswith("HTTP 404") and "model" not in res.lower():
            break
    raise RuntimeError(f"TTS failed: {last}")


def _speak_model(model, text, voice, out_wav):
    """'ok' ya da hata aciklamasi dondurur (404 = model yok, siradaki model denenir)."""
    last = ""
    for shape, body in enumerate(_bodies(text, voice)):
        for attempt in range(1, 5):
            try:
                r = httpx.post(URL.format(m=model), json=body,
                               headers={"x-goog-api-key": config.GEMINI_API_KEY}, timeout=120)
            except httpx.HTTPError as e:
                last = f"network {type(e).__name__}"
                time.sleep(5 * attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}"
                log.warning("TTS %s attempt=%s", last, attempt)
                time.sleep(10 * attempt)
                continue
            if r.status_code == 404:
                return f"HTTP 404 model {model} not found"
            if r.status_code == 400 and shape == 0:
                last = "HTTP 400 (new schema), trying old schema"
                break
            if r.status_code >= 400:
                return f"HTTP {r.status_code} voice={voice}: {r.text[:200]}"
            for part in ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts", []):
                d = part.get("inlineData") or part.get("inline_data")
                if d and d.get("data"):
                    _write_wav(base64.b64decode(d["data"]), d.get("mimeType") or d.get("mime_type"), out_wav)
                    return "ok"
            last = "no audio in response"
            break
        else:
            continue
    return last or "unknown"


def duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    return float(r.stdout.strip())
