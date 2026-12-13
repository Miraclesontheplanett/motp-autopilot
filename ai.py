"""AI katmanı. Sağlayıcı ortam değişkeniyle seçilir (gemini | anthropic).
Günlük çağrı sınırı aşılırsa AIUnavailable fırlatır, çağıran taraf kural tabanlı yedeğe döner."""
import base64
import json
import logging
import re
import time

import httpx

from . import config, db

log = logging.getLogger("ai")


class AIUnavailable(Exception):
    pass


def _budget():
    key = "ai_calls_" + db.now().strftime("%Y%m%d")
    n = int(db.kv_get(key, "0"))
    if n >= config.AI_MAX_CALLS_PER_DAY:
        raise AIUnavailable("daily AI call budget reached")
    db.kv_set(key, n + 1)


def _extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"(\[.*\]|\{.*\})", text, re.S)
        if m:
            return json.loads(m.group(1))
        raise


def complete_json(system, user, images=None):
    """images: [(mime, bytes), ...]"""
    _budget()
    if config.AI_PROVIDER == "anthropic":
        return _anthropic(system, user, images or [])
    return _gemini(system, user, images or [])


def _gemini(system, user, images):
    if not config.GEMINI_API_KEY:
        raise AIUnavailable("no GEMINI_API_KEY")
    parts = [{"text": user}]
    for mime, data in images:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}})
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
    for attempt in range(3):
        try:
            r = httpx.post(url, json=body, headers={"x-goog-api-key": config.GEMINI_API_KEY}, timeout=90)
        except httpx.HTTPError:
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise AIUnavailable(f"gemini HTTP {r.status_code}")
        try:
            return _extract_json(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        except (KeyError, IndexError, ValueError):
            raise AIUnavailable("gemini bad response")
    raise AIUnavailable("gemini quota/unavailable")


def _anthropic(system, user, images):
    if not config.ANTHROPIC_API_KEY:
        raise AIUnavailable("no ANTHROPIC_API_KEY")
    content = [{"type": "image", "source": {"type": "base64", "media_type": m, "data": base64.b64encode(d).decode()}}
               for m, d in images]
    content.append({"type": "text", "text": user})
    body = {"model": config.ANTHROPIC_MODEL, "max_tokens": 4000, "system": system,
            "messages": [{"role": "user", "content": content}]}
    hdr = {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    for attempt in range(3):
        try:
            r = httpx.post("https://api.anthropic.com/v1/messages", json=body, headers=hdr, timeout=90)
        except httpx.HTTPError:
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise AIUnavailable(f"anthropic HTTP {r.status_code}")
        try:
            return _extract_json(r.json()["content"][0]["text"])
        except (KeyError, IndexError, ValueError):
            raise AIUnavailable("anthropic bad response")
    raise AIUnavailable("anthropic unavailable")
