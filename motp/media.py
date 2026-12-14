"""Videoyu kaynaktan indirip Instagram'in sevdigi guvenli bicime (H.264/AAC, MP4, faststart) cevirir.
Meta'nin kendi sunucusundan baska bir hesabin CDN adresini cekmesi (video_url) sik sik
'Media upload has failed with error code 2207076' ile biter. Biz indirip kendimiz yukluyoruz."""
import logging
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import httpx

log = logging.getLogger("media")
MAX_BYTES = 250 * 1024 * 1024
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def workdir():
    d = Path(tempfile.mkdtemp(prefix="motp-"))
    return d


def download(url, dest_dir):
    out = Path(dest_dir) / f"{uuid.uuid4().hex}.mp4"
    size = 0
    with httpx.stream("GET", url, timeout=120, follow_redirects=True, headers={"User-Agent": UA}) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"download HTTP {r.status_code}")
        ctype = r.headers.get("content-type", "")
        if ctype and not (ctype.startswith("video/") or "octet-stream" in ctype or "mp4" in ctype):
            raise RuntimeError(f"download unexpected content-type {ctype[:40]}")
        with open(out, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuntimeError("download too large")
                f.write(chunk)
    if size < 10_000:
        raise RuntimeError("download too small")
    return out


def transcode(src, kind="REELS"):
    """Guvenli MP4'e cevirir. ffmpeg yoksa/basarisizsa orijinal dosyayi dondurur."""
    if not shutil.which("ffmpeg"):
        return Path(src)
    out = Path(src).with_name(Path(src).stem + "-ig.mp4")
    limit = "60" if kind == "STORIES" else "90"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-t", limit,
           "-vf", "scale='min(1080,iw)':-2,fps=30",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart", str(out)]
    try:
        subprocess.run(cmd, check=True, timeout=300, capture_output=True)
        if out.exists() and out.stat().st_size > 10_000:
            return out
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("transcode failed: %s", type(e).__name__)
    return Path(src)


def cleanup(d):
    shutil.rmtree(d, ignore_errors=True)
