"""Instagram Graph API istemcisi. Yazma işlemleri DRY_RUN'da engellenir."""
import logging
import time

import httpx

from . import config

log = logging.getLogger("graph")
RETRY_CODES = {1, 2, 4, 17, 32, 341, 613}
AUTH_CODES = {102, 190}


class GraphError(Exception):
    def __init__(self, message, code=None, subcode=None, status=None):
        super().__init__(message)
        self.code, self.subcode, self.status = code, subcode, status

    @property
    def is_auth(self):
        return self.code in AUTH_CODES


def _request(method, path, params=None):
    url = path if path.startswith("http") else f"{config.GRAPH}/{path.lstrip('/')}"
    p = dict(params or {})
    p["access_token"] = config.TOKEN
    last = None
    for attempt in range(4):
        try:
            if method == "POST":
                r = httpx.post(url, data=p, timeout=60)
            else:
                r = httpx.request(method, url, params=p, timeout=60)
        except httpx.HTTPError as e:
            last = GraphError(f"network: {type(e).__name__}")
            time.sleep(3 * (attempt + 1))
            continue
        try:
            j = r.json()
        except ValueError:
            j = {}
        err = j.get("error") if isinstance(j, dict) else None
        if r.status_code < 400 and not err:
            return j
        code = (err or {}).get("code")
        last = GraphError((err or {}).get("message", f"HTTP {r.status_code}")[:300], code,
                          (err or {}).get("error_subcode"), r.status_code)
        if code in RETRY_CODES or r.status_code >= 500:
            time.sleep(5 * 2 ** attempt)
            continue
        raise last
    raise last


def get(path, **params):
    return _request("GET", path, params)


def write(method, path, **params):
    if config.DRY_RUN:
        log.info("DRY_RUN: %s %s skipped", method, path.split("/")[-1][:12])
        return {"id": "dry-run", "success": True}
    return _request(method, path, params)


# ---- okuma ----
def business_discovery(handle):
    f = (f"business_discovery.username({handle})"
         "{followers_count,media_count,media.limit(30)"
         "{id,caption,media_type,media_product_type,media_url,thumbnail_url,permalink,"
         "like_count,comments_count,timestamp}}")
    return get(config.IG_USER_ID, fields=f)["business_discovery"]


def fresh_media_url(handle, media_id):
    """Yayın anında taze (süresi dolmamış) video adresi."""
    for m in business_discovery(handle).get("media", {}).get("data", []):
        if m.get("id") == media_id:
            return m.get("media_url")
    return None


def tags(limit=25):
    f = ("id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,username,"
         "like_count,comments_count")
    return get(f"{config.IG_USER_ID}/tags", fields=f, limit=limit).get("data", [])


def online_followers():
    return get(f"{config.IG_USER_ID}/insights", metric="online_followers", period="lifetime").get("data", [])


def own_media(limit=10):
    return get(f"{config.IG_USER_ID}/media", fields="id,permalink,timestamp,media_product_type", limit=limit).get("data", [])


def comments(media_id, limit=50):
    return get(f"{media_id}/comments", fields="id,text,username,timestamp,hidden", limit=limit).get("data", [])


def media_insights(media_id):
    return get(f"{media_id}/insights", metric="reach,saved,shares,likes,comments").get("data", [])


def me_ok():
    return get(config.IG_USER_ID, fields="id,username")


# ---- yazma ----
def create_container(kind, video_url, caption=""):
    p = {"media_type": "REELS" if kind == "REELS" else "STORIES", "video_url": video_url}
    if kind == "REELS":
        p["caption"] = caption
        p["share_to_feed"] = "true"
    return write("POST", f"{config.IG_USER_ID}/media", **p)["id"]


def create_container_resumable(kind, caption=""):
    """Dosyayi biz yukleyecegiz (Meta bir URL'den cekmeyecek). (container_id, upload_uri) dondurur."""
    p = {"media_type": "REELS" if kind == "REELS" else "STORIES", "upload_type": "resumable"}
    if kind == "REELS":
        p["caption"] = caption
        p["share_to_feed"] = "true"
    j = write("POST", f"{config.IG_USER_ID}/media", **p)
    return j["id"], j.get("uri")


def upload_resumable(cid, uri, path):
    """Videoyu rupload.facebook.com'a gonderir."""
    import os
    size = os.path.getsize(path)
    url = uri or f"https://rupload.facebook.com/ig-api-upload/{config.GRAPH.rsplit('/', 1)[-1]}/{cid}"
    headers = {"Authorization": f"OAuth {config.TOKEN}", "offset": "0", "file_size": str(size),
               "Content-Type": "application/octet-stream"}
    with open(path, "rb") as f:
        data = f.read()
    try:
        r = httpx.post(url, headers=headers, content=data, timeout=600)
    except httpx.HTTPError as e:
        raise GraphError(f"upload network: {type(e).__name__}")
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code >= 400 or not j.get("success", False):
        raise GraphError(f"upload failed HTTP {r.status_code}: {str(j)[:200]}", status=r.status_code)
    return True


def wait_container(cid, timeout=420):
    end = time.time() + timeout
    while time.time() < end:
        st = get(cid, fields="status_code,status")
        if st.get("status_code") == "FINISHED":
            return True
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise GraphError(f"container {st.get('status_code')}: {st.get('status', '')}"[:300])
        time.sleep(10)
    raise GraphError("container timeout")


def publish(cid):
    return write("POST", f"{config.IG_USER_ID}/media_publish", creation_id=cid)["id"]


def hide_comment(cid):
    return write("POST", cid, hide="true")


def delete_comment(cid):
    return write("DELETE", cid)


def reply_comment(cid, message):
    return write("POST", f"{cid}/replies", message=message)
