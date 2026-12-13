# MOTP Autopilot (ücretsiz, sunucusuz)

@Miraclesontheplanett için Instagram otomasyonu. GitHub Actions 20 dakikada bir uyanır; içerik toplar, eler,
AI ile seçer, açıklamaları hazırlar, kuyruğa koyar ve vakti gelince paylaşır. Bilgisayarınızın açık olması gerekmez.

## Öncelik sırası
1. Günde 2 Reels (hep önce dolar) 2. Günde 3-4 Story 3. Haftalık özgün içerik 4. Yorum yanıtları.
Kuyruk 2-3 gün önceden hazır tutulur; AI kotası bitse bile hazır kuyruk paylaşılır.

## Kurulum (bir kerelik)

### 1) Depolar
- `motp-autopilot` (PUBLIC): bu klasörün içindekileri yükleyin (web arayüzü: Add file -> Upload files).
- `motp-data` (PRIVATE): içinde en az bir dosya olmalı. `following.html` dosyanızı buraya yükleyin
  (boş depo checkout edilemez). Dosya ilk çalışmada okunur ve `following.imported.html` olur.

### 2) Secrets (motp-autopilot -> Settings -> Secrets and variables -> Actions -> Secrets)
Zorunlu: `IG_USER_ID`, `IG_ACCESS_TOKEN`, `GEMINI_API_KEY`, `DATA_REPO` (örn. `kullanici/motp-data`), `DATA_REPO_TOKEN`
İsteğe bağlı: `PEXELS_API_KEY` (haftalık özgün içerik için), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
`SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_EMAIL`, `ANTHROPIC_API_KEY`

### 3) Variables (aynı sayfada Variables sekmesi)
`DRY_RUN` = `1` (başlangıç). Gerçek paylaşım için `0`. İsteğe bağlı: `STORIES_PER_DAY` (3 veya 4), `REELS_PER_DAY`,
`AI_PROVIDER` (`gemini` | `anthropic`), `INSIGHTS_TZ`.

### 4) Instagram token
Graph API Explorer'da uzun ömürlü kullanıcı token'ı alın, sonra `me/accounts` çağrısındaki sayfanızın
`access_token` değerini `IG_ACCESS_TOKEN` yapın (sayfa token'ı bu yolla süresiz olur).

### 5) Başlat
Actions sekmesi -> `autopilot` -> Run workflow. İlk çalışmada kaynaklar yüklenir. DRY_RUN=1 iken hiçbir şey paylaşılmaz,
günlükte ve (varsa) Telegram/e-postada "şunu şu saatte paylaşırdım" raporu görürsünüz.

## Bildirim yoksa
Telegram/e-posta kurmazsanız acil durumlarda (şikayet, geçersiz token, tekrarlayan hata) çalışma bilerek "failed" olur
ve GitHub size e-posta gönderir.

## Bilinen belirsizlikler (ilk gerçek denemede doğrulanacak)
- Meta'nın başka bir hesabın `media_url` adresinden Reels yüklemeyi kabul etmesi.
- GitHub Release adreslerinden (özgün videolar) yüklemeyi kabul etmesi.
- `online_followers` saatlerinin saat dilimi (`INSIGHTS_TZ`).
- Gemini model adı (`GEMINI_MODEL`) güncel mi.
- Business Discovery yalnızca Business/Creator hesapları döndürür; kişisel hesaplar otomatik atlanır.
- Story'lerde API ile etiket/anket/yazı eklenemez.
- Yorum DM'leri ve carousel bu sürümde yok.

## Komutlar
`python -m motp` normal çalışma, `python -m motp collect|plan|publish|moderate|metrics|weekly|heartbeat` zorla.
Test: `pytest tests/`
