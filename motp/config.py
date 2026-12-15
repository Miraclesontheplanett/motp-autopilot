import os
from pathlib import Path


def env(key, default=""):
    # Secret'a yapistirirken gelen bosluk / satir sonu HTTP basligini bozuyor, temizle.
    v = (os.environ.get(key) or "").strip()
    return v or default


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(env("DATA_DIR", str(ROOT / "data")))
DB_PATH = DATA_DIR / "motp.db"

GRAPH = f"https://graph.facebook.com/{env('GRAPH_VERSION', 'v21.0')}"
IG_USER_ID = env("IG_USER_ID")
TOKEN = env("IG_ACCESS_TOKEN")

# DRY_RUN=1 (varsayılan): hiçbir şey paylaşılmaz/silinmez/yanıtlanmaz, sadece rapor.
DRY_RUN = env("DRY_RUN", "1") != "0"

REELS_PER_DAY = int(env("REELS_PER_DAY", "2"))
STORIES_PER_DAY = int(env("STORIES_PER_DAY", "3"))

# AI: gemini (ücretsiz kota) | anthropic
AI_PROVIDER = env("AI_PROVIDER", "gemini")
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-2.5-flash")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = env("ANTHROPIC_MODEL", "claude-sonnet-5-5")
AI_MAX_CALLS_PER_DAY = int(env("AI_MAX_CALLS_PER_DAY", "80"))
AI_MIN_SCORE = float(env("AI_MIN_SCORE", "6.5"))

# Ozgun icerik: hazir (yayinlanmamis) video stogu ve gunluk ust sinir
ORIGINAL_BUFFER = int(env("ORIGINAL_BUFFER", "6"))        # hazirda bekleyen ozgun video sayisi hedefi
ORIGINALS_PER_DAY = int(env("ORIGINALS_PER_DAY", "2"))    # gunde en fazla kac ozgun video planlansin
RAW_REELS_PER_30D = int(env("RAW_REELS_PER_30D", "8"))    # 30 gunde en fazla kac ham (baskasindan) Reels

PEXELS_API_KEY = env("PEXELS_API_KEY")
PIXABAY_API_KEY = env("PIXABAY_API_KEY")

# online_followers saatleri hangi saat diliminde dönüyor? (Meta dokümanını doğrulayın)
INSIGHTS_TZ = env("INSIGHTS_TZ", "America/Los_Angeles")

SCAN_PER_RUN = int(env("SCAN_PER_RUN", "60"))     # saatlik ~200 çağrı limitine saygı
MAX_AGE_DAYS = int(env("MAX_AGE_DAYS", "30"))
MIN_RATIO = float(env("MIN_RATIO", "1.3"))         # hesabın medyan etkileşiminin kaç katı
REPLIES_PER_RUN = int(env("REPLIES_PER_RUN", "8"))
MIN_QUEUE = int(env("MIN_QUEUE", "4"))

# Bildirim (hepsi isteğe bağlı). Hiçbiri yoksa acil durumda workflow bilerek "failed" olur
# ve GitHub size e-posta atar.
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = int(env("SMTP_PORT", "465"))
SMTP_USER = env("SMTP_USER")
SMTP_PASSWORD = env("SMTP_PASSWORD")
NOTIFY_EMAIL = env("NOTIFY_EMAIL")

# Özgün içerik barındırma (Actions içinde otomatik gelir)
GITHUB_TOKEN = env("GITHUB_TOKEN")
GITHUB_REPOSITORY = env("GITHUB_REPOSITORY")

PAGE_HANDLE = env("PAGE_HANDLE", "Miraclesontheplanett")
BASE_HASHTAGS = ["#wildlife", "#nature", "#animals", "#wildlifephotography", "#naturelovers", "#animalsofinstagram"]
