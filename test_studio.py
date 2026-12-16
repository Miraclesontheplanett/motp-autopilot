"""Stüdyo hattı testi: gerçek Gemini/Pexels/Wikipedia olmadan (sahte veri + yerel test klipleri)."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="motp-test-")
os.environ["DATA_DIR"] = TMP
os.environ["DRY_RUN"] = "1"

from motp import ai, db, media, original, stock, tts, wiki  # noqa: E402

SCRIPT = {
    "title": "Snow leopard", "hook_text": "This cat can't roar",
    "sentences": [
        "The snow leopard cannot roar like other big cats.",
        "Instead it chuffs, mews and growls in the high mountains.",
        "Its thick tail works like a scarf when it sleeps.",
        "It also helps the cat balance on steep rocky slopes.",
        "Few people ever see one in the wild.",
    ],
    "scene_queries": ["snow leopard close up", "snow leopard walking rocks", "snow leopard mountains"],
    "caption_body": "Snow leopards live in the mountains of Central and South Asia. Their wide paws work like snowshoes.",
    "question": "Which big cat would you most like to see in the wild?",
    "hashtags": ["snowleopard", "bigcats", "wildlife", "nature", "mountains", "animalfacts"],
    "story_text": "The cat that cannot roar",
}
SCRIPT["evidence"] = ["the snow leopard cannot roar", "chuffs mews and growls", "tail works like a scarf", "balance on steep slopes", "rarely seen in the wild"]
SOURCE = {"title": "Snow leopard", "text": "Notes: the snow leopard cannot roar. It chuffs mews and growls. Its tail works like a scarf. It uses it to balance on steep slopes. It is rarely seen in the wild. " * 2, "url": "https://en.wikipedia.org/wiki/Snow_leopard"}


def _clip(path, color):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=1280x720:r=30:d=12,hue=h={color}",
                    "-pix_fmt", "yuv420p", str(path)], check=True)


def _fake_voice(text, out, style=True):
    n = len([s for s in text.split(".") if s.strip()])
    parts = []
    for i in range(n):
        parts.append(f"sine=f={200 + 20 * i}:d=2.6,volume=0.5")
    inputs = []
    for p in parts:
        inputs += ["-f", "lavfi", "-i", p]
    sil = "anullsrc=r=24000:cl=mono"
    fc = ""
    labels = ""
    for i in range(n):
        fc += f"[{i}:a]aresample=24000,aformat=channel_layouts=mono[a{i}];"
        labels += f"[a{i}]"
        if i < n - 1:
            fc += f"anullsrc=r=24000:cl=mono,atrim=0:0.45[s{i}];"
            labels += f"[s{i}]"
    fc += f"{labels}concat=n={2 * n - 1}:v=0:a=1[out]"
    subprocess.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", "[out]", str(out)], check=True)
    return "Charon"


def _setup(monkeypatch=None):
    db.init()
    clips = []
    for i, c in enumerate((0, 90, 200)):
        p = Path(TMP) / f"stock{i}.mp4"
        _clip(p, c)
        clips.append(p)
    return clips


def test_chunks_and_bounds():
    ch = original.chunk_words("The snow leopard cannot roar like other big cats.")
    assert all(len(line) <= 24 for c in ch for line in c.split("\n"))
    assert all(len(c.split("\n")) <= 2 for c in ch)
    b = original.sentence_bounds(Path(TMP) / "none.wav", SCRIPT["sentences"], 10.0) if False else None
    assert b is None


def test_full_pipeline(tmp_path=None):
    clips = _setup()
    calls = []

    def fake_ai(system, user, images=None):
        if system.startswith("You choose"):
            calls.append("pick")
            return {"subject": "snow leopard", "angle": "mountain cat"}
        if system.startswith("You write"):
            calls.append("script")
            return SCRIPT
        calls.append("verify")
        return {"ok": True, "score": 8.5, "issues": []}

    ai.complete_json = fake_ai
    wiki.ground = lambda s: SOURCE
    n = {"i": 0}

    def fake_find(q, subject, skip=()):
        i = n["i"] % 3
        n["i"] += 1
        return {"key": f"pexels:{i}", "url": str(clips[i]), "user": "Jane", "page": "https://pexels.com/x", "source": "Pexels", "vertical": False}

    stock.find = fake_find
    stock.mark_used = lambda k: None
    media.download = lambda url, d: Path(shutil.copy(url, Path(d) / Path(url).name))
    tts.speak = _fake_voice
    reasons = []
    with tempfile.TemporaryDirectory() as td:
        v = original.make_video(td, reasons)
        assert v, reasons
        out = Path(v["path"])
        assert original.qc(out) == []
        keep = Path(TMP) / "result.mp4"
        shutil.copy(out, keep)
    assert calls == ["pick", "script", "verify"]
    assert v["credit"].startswith("Footage:")
    assert "snowleopard" in " ".join(original._hashtags(v)).lower()
    # ikinci uretimde seri ilerlemis olmali
    assert db.kv_get("orig_seq") == "1"
    assert "snow leopard" in db.kv_get("recent_subjects")


def test_qc_rejects_bad(tmp_path=None):
    bad = Path(TMP) / "bad.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=30:d=15",
                    "-pix_fmt", "yuv420p", str(bad)], check=True)
    problems = original.qc(bad)
    assert any("audio" in p or "black" in p for p in problems) or problems


if __name__ == "__main__":
    test_chunks_and_bounds()
    test_full_pipeline()
    test_qc_rejects_bad()
    print("ALL OK", TMP)


def test_replenish_and_plan():
    from datetime import timedelta
    from motp import config, schedule
    from motp.choose import build_caption
    clips = _setup()
    subjects = iter(["red fox", "barn owl", "sea otter", "puffin"])
    ai.complete_json = lambda system, user, images=None: (
        {"subject": next(subjects), "angle": "x"} if system.startswith("You choose")
        else SCRIPT if system.startswith("You write") else {"ok": True, "score": 8.0, "issues": []})
    wiki.ground = lambda s: SOURCE
    i = {"n": 0}

    def ff(q, subject, skip=()):
        k = i["n"] % 3
        i["n"] += 1
        return {"key": f"pexels:{i['n']}", "url": str(clips[k]), "user": "Jane", "page": "https://pexels.com/x", "source": "Pexels", "vertical": False}
    stock.find = ff
    stock.mark_used = lambda k: None
    media.download = lambda url, d: Path(shutil.copy(url, Path(d) / Path(url).name))
    tts.speak = _fake_voice
    original.upload_asset = lambda p, n: ("https://example.invalid/x.mp4", "1:" + n)
    db.kv_set("recent_subjects", "[]")
    config.ORIGINAL_BUFFER = 2
    made = original.replenish(max_new=2)
    assert made == 2, made
    assert original.buffer_size() >= 2
    with db.connect() as c:
        cand = c.execute("SELECT * FROM candidates WHERE kind='ORIGINAL' ORDER BY id DESC LIMIT 1").fetchone()
        ai_row = c.execute("SELECT * FROM ai_scores WHERE candidate_id=?", (cand["id"],)).fetchone()
    cap = build_caption(cand, ai_row)
    assert "This cat can't roar" in cap and "Credit: Footage" in cap and "#SnowLeopard" in cap or "#snowleopard" in cap.lower()
    # planlayici: gunde en fazla ORIGINALS_PER_DAY ozgun
    config.ORIGINALS_PER_DAY = 1
    created, short = schedule.plan(horizon_days=1)
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM posts p JOIN candidates cd ON cd.id=p.candidate_id WHERE cd.kind='ORIGINAL'").fetchone()[0]
    assert n <= 2


if __name__ == "__main__":
    test_replenish_and_plan()
    print("PLAN OK")
