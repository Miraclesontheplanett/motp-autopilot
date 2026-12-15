"""Bilgi dayanagi: video metnindeki bilgiler yalnizca Wikipedia'dan cekilen kaynak metne dayanir.
Yapay zekanin kafasindan bilgi uydurmasini engellemek icin kullanilir. Erisilemezse konu atlanir."""
import logging
import re

import httpx

log = logging.getLogger("wiki")
API = "https://en.wikipedia.org/w/api.php"
UA = {"User-Agent": "MiraclesOnThePlanetBot/1.0 (educational wildlife page; contact via Instagram @Miraclesontheplanett)"}
MAX_CHARS = 2400


def _clean(text):
    text = re.sub(r"\[\d+\]", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def ground(subject):
    """subject: ortak ad (ornegin 'snow leopard'). Dondurur: dict(title, text, url) ya da None."""
    subject = (subject or "").strip()
    if len(subject) < 3:
        return None
    try:
        r = httpx.get(API, headers=UA, timeout=20, params={
            "action": "query", "format": "json", "redirects": 1, "generator": "search",
            "gsrsearch": subject, "gsrlimit": 1, "prop": "extracts|info",
            "exintro": 1, "explaintext": 1, "inprop": "url", "exlimit": 1,
        })
        r.raise_for_status()
        pages = (r.json().get("query") or {}).get("pages") or {}
        for p in pages.values():
            text = _clean(p.get("extract"))
            if len(text) < 200:
                continue
            title = p.get("title") or subject
            # Bir hayvan/dogal tur sayfasi gibi gorunmeyen sonuclari ele (kisi, sirket, film vb.)
            low = text.lower()
            bad = ("is an american", "is a british", "is a film", "is a band", "is a company", "is a video game")
            if any(b in low[:200] for b in bad):
                return None
            return {"title": title, "text": text[:MAX_CHARS], "url": p.get("fullurl") or ""}
    except Exception as e:
        log.info("wikipedia grounding failed: %s", type(e).__name__)
    return None
