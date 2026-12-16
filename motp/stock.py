"""Lisansli stok video arama (Pexels + Pixabay). Konuyla eslesmeyen, yemek/mutfak ya da yapay zeka
etiketli klipler elenir. Kullanilan klipler hatirlanir (tekrar olmasin)."""
import json
import logging
import random
import re

import httpx

from . import config, db

log = logging.getLogger("stock")

AI_TAGS = {"ai generated", "ai-generated", "aigenerated", "artificial intelligence", "midjourney", "generated", "ai"}
NOISE = {
    "cook", "cooking", "grill", "grilling", "pan", "skillet", "fry", "frying", "boil", "boiling", "recipe", "kitchen",
    "chef", "plate", "dish", "food", "eating", "dinner", "meal", "restaurant", "garlic", "butter", "cartoon", "toy",
    "drone", "aerial", "timelapse", "logo", "intro", "template", "zoo", "cage", "captive", "circus",
}
KV = "used_stock_ids"
MAX_BYTES = 120 * 1024 * 1024


def _used():
    try:
        return set(json.loads(db.kv_get(KV, "[]")))
    except Exception:
        return set()


def mark_used(key):
    used = list(_used())
    used.append(key)
    db.kv_set(KV, json.dumps(used[-800:]))


def _noisy(text):
    return bool(set(re.findall(r"[a-z]+", (text or "").lower())) & NOISE)


def _stem(subject):
    s = re.sub(r"[^a-z ]", "", (subject or "").lower()).strip()
    words = [w for w in s.split() if len(w) > 2]
    # Cok kelimeli turlerde (snow leopard) son kelime yeterli ayirt edicidir.
    w = words[-1] if words else s
    return w.rstrip("s") if len(w) > 4 else w


def _pexels(query, stem, skip):
    if not config.PEXELS_API_KEY:
        return []
    try:
        r = httpx.get("https://api.pexels.com/videos/search", headers={"Authorization": config.PEXELS_API_KEY},
                      params={"query": query[:100], "per_page": 30, "orientation": "portrait", "size": "medium"}, timeout=25)
        r.raise_for_status()
    except Exception as e:
        log.info("pexels failed: %s", type(e).__name__)
        return []
    out = []
    for v in r.json().get("videos", []):
        key = f"pexels:{v.get('id')}"
        slug = str(v.get("url") or "").lower()
        if key in skip or _noisy(slug) or (stem and stem not in slug):
            continue
        if not (5 <= (v.get("duration") or 0) <= 45):
            continue
        files = [f for f in v.get("video_files") or [] if f.get("link") and (f.get("height") or 0) >= 1080
                 and (f.get("height") or 0) > (f.get("width") or 0)]
        if not files:
            files = [f for f in v.get("video_files") or [] if f.get("link") and (f.get("height") or 0) >= 720]
        if files:
            best = max(files, key=lambda f: f.get("height") or 0)
            out.append({"key": key, "url": best["link"], "user": (v.get("user") or {}).get("name") or "Pexels creator",
                        "page": v.get("url") or "", "source": "Pexels", "vertical": best.get("height", 0) > best.get("width", 0)})
    return out


def _pixabay(query, stem, skip):
    if not config.PIXABAY_API_KEY:
        return []
    try:
        r = httpx.get("https://pixabay.com/api/videos/", params={
            "key": config.PIXABAY_API_KEY, "q": query[:100], "video_type": "film", "per_page": 40, "safesearch": "true"}, timeout=30)
        r.raise_for_status()
    except Exception as e:
        log.info("pixabay failed: %s", type(e).__name__)
        return []
    out = []
    for v in r.json().get("hits", []):
        key = f"pixabay:{v.get('id')}"
        tags = (v.get("tags") or "").lower()
        if key in skip or _noisy(tags) or ({t.strip() for t in tags.split(",")} & AI_TAGS):
            continue
        if stem and stem not in tags:
            continue
        if not (5 <= (v.get("duration") or 0) <= 45):
            continue
        files = [f for f in (v.get("videos") or {}).values()
                 if isinstance(f, dict) and f.get("url") and (f.get("height") or 0) >= 720 and 0 < (f.get("size") or 0) <= MAX_BYTES]
        if files:
            best = max(files, key=lambda f: f["height"])
            out.append({"key": key, "url": best["url"], "user": v.get("user") or "Pixabay creator",
                        "page": v.get("pageURL") or "", "source": "Pixabay", "vertical": False})
    return out


COMMONS_OK = ("cc0", "public domain", "pd", "cc by 1", "cc by 2", "cc by 3", "cc by 4", "cc-by-")
UA = {"User-Agent": "MiraclesOnThePlanetBot/1.0 (educational wildlife page; contact via Instagram @Miraclesontheplanett)"}


def _license_ok(name):
    n = (name or "").lower().replace("_", " ")
    if "sa" in n.split() or "-sa" in n or " sa " in n or n.endswith(" sa") or "nc" in n.split() or "nd" in n.split():
        return False   # ShareAlike / NonCommercial / NoDerivs: kullanmiyoruz
    return any(n.startswith(x) or x in n for x in COMMONS_OK)


def _strip_html(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t or "")).strip()


def _commons(query, stem, skip):
    """Wikimedia Commons video arama: yalnizca CC0 / kamu malı / CC BY (kredi ile)."""
    try:
        r = httpx.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=25, params={
            "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6, "gsrlimit": 30,
            "gsrsearch": f"{query} filetype:video", "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata"})
        r.raise_for_status()
    except Exception as e:
        log.info("commons failed: %s", type(e).__name__)
        return []
    out = []
    for pg in ((r.json().get("query") or {}).get("pages") or {}).values():
        info = (pg.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        key = f"commons:{pg.get('pageid')}"
        title = (pg.get("title") or "").lower()
        if key in skip or not info.get("url") or not _license_ok(lic) or _noisy(title):
            continue
        if stem and stem not in title and stem not in _strip_html((meta.get("ImageDescription") or {}).get("value", "")).lower():
            continue
        if (info.get("size") or 0) > MAX_BYTES or (info.get("height") or 0) < 480:
            continue
        artist = _strip_html((meta.get("Artist") or {}).get("value", "")) or "Wikimedia Commons contributor"
        out.append({"key": key, "url": info["url"], "user": f"{artist[:40]} ({lic})", "page": info.get("descriptionurl") or "",
                    "source": "Wikimedia Commons", "vertical": (info.get("height") or 0) > (info.get("width") or 0)})
    return out


def find(query, subject, skip=()):
    """Konuyla eslesen bir klip dondurur (dikey olanlar once) ya da None."""
    stem = _stem(subject)
    blocked = set(skip) | _used()
    hits = _pexels(query, stem, blocked) + _pixabay(query, stem, blocked)
    if not hits:
        hits = _commons(subject, stem, blocked)   # son care: Wikimedia Commons
    if not hits:
        return None
    vertical = [h for h in hits if h["vertical"]]
    return random.choice(vertical or hits)
