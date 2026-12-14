"""AI katmani. Saglayici ortam degiskeniyle secilir (gemini | anthropic)."""
import base64
import json
import logging
import random
import re
import sys
import time

import httpx

from . import config, db

log = logging.getLogger("ai")


# Google'in 404 mesajinda onerdigi model basa alindi.
GEMINI_FALLBACKS = ["gemini-3.5-flash-lite", "gemini-flash-latest", "gemini-3.8-flash"]

# Yogunlukta (429/5xx) her model icin bekleme sureleri (saniye).
BACKOFF = [15, 30, 60, 90]
# Tum modeller yogunsa bu surec icinde bu kadar saniye AI'yi tekrar deneme.
COOLDOWN = 600

_dead_models = set()   # 404 veren modeller, bu calismada bir daha denenmez
_down_until = 0.0      # devre kesici: bu zamana kadar AI cagrilmaz


class AIUnavailable(Exception):
    pass


def _say(msg):
    print(f"AI: {msg}", file=sys.stderr, flush=True)


def _budget():
    key = "ai_calls_" + db.now().strftime("%Y%m%d")
    n = int(db.kv_get(key, "0"))
    if n >= config.AI_MAX_CALLS_PER_DAY:
        _say("daily AI call budget reached")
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


def _wait(attempt, retry_after=None):
    base = BACKOFF[min(attempt, len(BACKOFF) - 1)]
    if retry_after:
        try:
            base = max(base, min(float(retry_after), 120))
        except ValueError:
            pass
    time.sleep(base + random.uniform(0, 5))


def complete_json(system, user, images=None):
    """images: [(mime, bytes), ...]"""
    global _down_until
    if time.time() < _down_until:
        _say("AI marked unavailable for now (cooldown), skipping call")
        raise AIUnavailable("ai cooldown")
    _budget()
    try:
        if config.AI_PROVIDER == "anthropic":
            return _anthropic(system, user, images or [])
        return _gemini(system, user, images or [])
    except AIUnavailable as e:
        # Yogunluk/kota kaynakli bir basarisizliktan sonra ayni calismada
        # tekrar tekrar beklememek icin kisa sure AI'yi kapat.
        if "quota/unavailable" in str(e) or "anthropic unavailable" in str(e):
            _down_until = time.time() + COOLDOWN
        raise


def _gemini(system, user, images):
    if not config.GEMINI_API_KEY:
        _say("GEMINI_API_KEY is empty")
        raise AIUnavailable("no GEMINI_API_KEY")
    parts = [{"text": user}]
    for mime, data in images:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}})
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}}
    # Google eski modelleri kapatabiliyor: model bulunamazsa siradaki denenir.
    models = [m for m in dict.fromkeys([config.GEMINI_MODEL] + GEMINI_FALLBACKS)
              if m and m not in _dead_models]
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(len(BACKOFF)):
            try:
                r = httpx.post(url, json=body, headers={"x-goog-api-key": config.GEMINI_API_KEY}, timeout=120)
            except httpx.HTTPError as e:
                _say(f"network error {type(e).__name__} model={model}")
                _wait(attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                _say(f"gemini HTTP {r.status_code} model={model} attempt={attempt + 1}: {r.text[:200]}")
                _wait(attempt, r.headers.get("retry-after"))
                continue
            if r.status_code == 404:
                _say(f"model not found: {model}: {r.text[:200]}")
                _dead_models.add(model)
                break
            if r.status_code >= 400:
                _say(f"gemini HTTP {r.status_code} model={model}: {r.text[:300]}")
                raise AIUnavailable(f"gemini HTTP {r.status_code}")
            try:
                answer = r.json()["candidates"][0]["content"]["parts"]
                out = _extract_json("".join(p.get("text", "") for p in answer if not p.get("thought")))
            except (KeyError, IndexError, ValueError):
                _say(f"gemini bad response: {r.text[:200]}")
                raise AIUnavailable("gemini bad response")
            _say(f"ok model={model}")
            return out
    raise AIUnavailable("gemini quota/unavailable")


def _anthropic(system, user, images):
    if not config.ANTHROPIC_API_KEY:
        _say("ANTHROPIC_API_KEY is empty")
        raise AIUnavailable("no ANTHROPIC_API_KEY")
    content = [{"type": "image", "source": {"type": "base64", "media_type": m, "data": base64.b64encode(d).decode()}}
               for m, d in images]
    content.append({"type": "text", "text": user})
    body = {"model": config.ANTHROPIC_MODEL, "max_tokens": 4000, "system": system,
            "messages": [{"role": "user", "content": content}]}
    hdr = {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    for attempt in range(len(BACKOFF)):
        try:
            r = httpx.post("https://api.anthropic.com/v1/messages", json=body, headers=hdr, timeout=120)
        except httpx.HTTPError as e:
            _say(f"network error {type(e).__name__}")
            _wait(attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            _say(f"anthropic HTTP {r.status_code} attempt={attempt + 1}: {r.text[:200]}")
            _wait(attempt, r.headers.get("retry-after"))
            continue
        if r.status_code >= 400:
            _say(f"anthropic HTTP {r.status_code}: {r.text[:300]}")
            raise AIUnavailable(f"anthropic HTTP {r.status_code}")
        try:
            return _extract_json(r.json()["content"][0]["text"])
        except (KeyError, IndexError, ValueError):
            _say("anthropic bad response")
            raise AIUnavailable("anthropic bad response")
    raise AIUnavailable("anthropic unavailable")
