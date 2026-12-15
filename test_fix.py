"""Yayin akisi (indir -> donustur -> resumable yukle), yedek yol ve hesap cikarma testleri."""
import os, subprocess, sys, tempfile
from datetime import timedelta
from pathlib import Path

tmp = tempfile.mkdtemp()
os.environ.update({"DATA_DIR": tmp, "DRY_RUN": "0", "IG_USER_ID": "123", "IG_ACCESS_TOKEN": "tok"})
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from motp import collect, config, db, graph, media, publish, schedule  # noqa: E402

VIDEO = Path(tmp) / "src.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=30:duration=3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(VIDEO)], check=True)

calls = []


def setup_candidates():
    db.init()
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO sources(handle) VALUES('alpha')")
        c.execute("INSERT INTO candidates(source_handle,media_id,caption,kind,credit,status,created_at) "
                  "VALUES('alpha','m-1','x','DISCOVERY','@alpha','scheduled',?)", (db.iso(),))
        cid = c.execute("SELECT id FROM candidates WHERE media_id='m-1'").fetchone()[0]
        c.execute("INSERT INTO posts(candidate_id,kind,caption,scheduled_utc) VALUES(?,?,?,?)",
                  (cid, "REELS", "hello", db.iso(db.now() - timedelta(minutes=1))))


def fake_download(url, d):
    calls.append(("download", url))
    out = Path(d) / "dl.mp4"
    out.write_bytes(VIDEO.read_bytes())
    return out


def test_resumable_path(monkeypatch=None):
    setup_candidates()
    graph.fresh_media_url = lambda h, m: "https://cdn.example/v.mp4"
    media.download = fake_download

    def fake_request(method, path, params=None):
        calls.append((method, path, sorted((params or {}).keys())))
        if path.endswith("/media") and params.get("upload_type") == "resumable":
            return {"id": "C1", "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/C1"}
        if path == "C1":
            return {"status_code": "FINISHED"}
        if path.endswith("/media_publish"):
            return {"id": "IGM1"}
        raise AssertionError(path)
    graph._request = fake_request

    class R:
        status_code = 200
        def json(self): return {"success": True}
    sent = {}

    def fake_post(url, headers=None, content=None, timeout=None):
        sent.update(url=url, headers=headers, size=len(content))
        return R()
    graph.httpx.post = fake_post
    assert publish.tick() == 1
    with db.connect() as c:
        st = c.execute("SELECT status, ig_media_id FROM posts").fetchone()
    assert st["status"] == "posted" and st["ig_media_id"] == "IGM1"
    assert sent["url"].startswith("https://rupload.facebook.com/ig-api-upload/")
    assert sent["headers"]["offset"] == "0" and int(sent["headers"]["file_size"]) == sent["size"] > 10_000
    assert sent["headers"]["Authorization"] == "OAuth tok"
    print("resumable path ok", sent["size"], "bytes")


def test_transcode():
    out = media.transcode(VIDEO, "REELS")
    assert out.exists() and out.stat().st_size > 10_000
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(out)],
                           capture_output=True, text=True).stdout
    assert "h264" in probe and "aac" in probe, probe


def test_removals_and_following():
    db.init()
    names = [f"acct{i}" for i in range(25)]
    html = "".join(f'<a href="https://www.instagram.com/_u/{n}">x</a>'.replace('">x', '">x') for n in names)
    (Path(tmp) / "following.html").write_text(html.replace('">x</a>', '">x</a>'))
    # regex ister: instagram.com/_u/<ad>"  -> yukaridaki bicim bunu saglar
    collect.import_following()
    (Path(tmp) / "remove.txt").write_text("# yorum\n@Acct3\nacct4\n\nunknownacct\n")
    with db.connect() as c:
        c.execute("INSERT INTO candidates(source_handle,media_id,caption,kind,status,created_at) VALUES('acct3','z-1','c','DISCOVERY','selected',?)", (db.iso(),))
    collect.apply_removals()
    with db.connect() as c:
        blocked = {r[0] for r in c.execute("SELECT handle FROM sources WHERE blocked=1")}
        st = c.execute("SELECT status FROM candidates WHERE media_id='z-1'").fetchone()[0]
    assert {"acct3", "acct4", "unknownacct"} <= blocked and st == "rejected"
    assert (Path(tmp) / "remove.applied.txt").exists()
    # yeni listede olmayanlar 'unfollowed' olur
    (Path(tmp) / "following.html").write_text("".join(f'<a href="https://www.instagram.com/_u/{n}">x</a>' for n in names[:22]))
    collect.import_following()
    with db.connect() as c:
        rs = {r["handle"]: r["block_reason"] for r in c.execute("SELECT handle, block_reason FROM sources WHERE blocked=1")}
    assert rs["acct24"] == "unfollowed" and rs["acct3"] == "manual"
    print("removals ok", len(rs))


def test_fallback_hosted_url():
    from motp import original
    db.init()
    with db.connect() as c:
        c.execute("DELETE FROM posts")
    seen = {}
    media.download = fake_download

    def fake_request(method, path, params=None):
        if path.endswith("/media") and (params or {}).get("upload_type") == "resumable":
            raise graph.GraphError("resumable not allowed for this app", code=100)
        if path.endswith("/media"):
            seen["video_url"] = params["video_url"]
            return {"id": "C2"}
        if path == "C2":
            return {"status_code": "FINISHED"}
        raise AssertionError(path)
    graph._request = fake_request
    original.upload_asset = lambda p, tag: ("https://github.com/x/y/releases/download/t/a.mp4", "9:t")
    deleted = []
    original.delete_asset = lambda a: deleted.append(a)
    cid, asset = publish._post_video("REELS", "https://cdn/v.mp4", "cap")
    assert cid == "C2" and asset == "9:t" and seen["video_url"].startswith("https://github.com/")
    print("fallback ok")
