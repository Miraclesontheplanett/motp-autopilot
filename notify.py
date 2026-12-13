"""Bildirimler. Telegram / e-posta isteğe bağlı. Hiçbir kanal yoksa acil uyarı,
çalıştırma sonunda bilerek hata (exit 1) üretir; GitHub bu durumda size e-posta atar."""
import logging
import smtplib
from email.message import EmailMessage

import httpx

from . import config, db

log = logging.getLogger("notify")
URGENT_UNDELIVERED = []


def _channels():
    return bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID) or bool(config.SMTP_HOST and config.NOTIFY_EMAIL)


def alert(msg, urgent=False):
    level = "urgent" if urgent else "info"
    with db.connect() as c:
        c.execute("INSERT INTO alerts(at,level,msg) VALUES(?,?,?)", (db.iso(), level, msg[:1500]))
    delivered = False
    if config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID:
        try:
            httpx.post(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
                       json={"chat_id": config.TELEGRAM_CHAT_ID, "text": ("🚨 " if urgent else "ℹ️ ") + msg[:3500]},
                       timeout=20)
            delivered = True
        except httpx.HTTPError:
            log.warning("telegram failed")
    if config.SMTP_HOST and config.NOTIFY_EMAIL:
        try:
            m = EmailMessage()
            m["Subject"] = ("[URGENT] " if urgent else "[MOTP] ") + msg[:60]
            m["From"], m["To"] = config.SMTP_USER or config.NOTIFY_EMAIL, config.NOTIFY_EMAIL
            m.set_content(msg)
            with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as s:
                if config.SMTP_USER:
                    s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(m)
            delivered = True
        except Exception:
            log.warning("smtp failed")
    if urgent and not delivered:
        URGENT_UNDELIVERED.append(msg)
