# -*- coding: utf-8 -*-
"""四平台短视频聚合池 + 防盗链流代理（统一刷流页 /shorts 的后端）。

架构原则（2026-12-25 定）：
- 不用 ResourceCenter 存推荐流：推荐流要的是新鲜直链（B站/抖音 CDN 直链带时效），
  ResourceCenter 是 7 天 TTL 资源库且缓存命中时不刷新 video。这里用纯内存池：
  每条 item 记录 fetched_at，超 URL_TTL 视为直链过期不再下发，后台按低水位补新批。
- 采集=按需取，不囤积：只在池子低于低水位或前端请求时补一批，不无限后台爬取。
- 四个来源各自独立文件、惰性 import，任何一个挂了不影响其余三个：
    douyin   -> fleet.shorts_dy.fetch
    kuaishou -> fleet.shorts_ks.fetch
    bilibili -> fleet.shorts_bili.fetch
    tiktok   -> fleet.shorts_tiktok.fetch
- 统一 item 字段：platform, id, title, author, cover, video, duration, likes, share_url, fetched_at
- /api/shorts/stream 流代理：严格 CDN 域名白名单 + 重定向逐跳校验（防 SSRF），
  透传客户端 Range，带各平台需要的 Referer/UA，TikTok 走海外代理，其余国内直连。
"""

import collections
import importlib
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fleet import net

PLATFORMS = ("douyin", "kuaishou", "bilibili", "tiktok")

_MODULES = {
    "douyin": "fleet.shorts_dy",
    "kuaishou": "fleet.shorts_ks",
    "bilibili": "fleet.shorts_bili",
    "tiktok": "fleet.shorts_tiktok",
}

PLAT_LABELS = {
    "douyin": "抖音",
    "kuaishou": "快手",
    "bilibili": "B站",
    "tiktok": "TikTok",
}

DEFAULT_REFERER = {
    "douyin": "https://www.douyin.com/",
    "kuaishou": "https://www.kuaishou.com/",
    "bilibili": "https://www.bilibili.com/",
    "tiktok": "https://www.tiktok.com/",
}

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# CDN / 图片域名后缀白名单 -> 归属平台（用于决定 Referer 和代理）
_ALLOWED_SUFFIXES = {
    ".bilivideo.com": "bilibili", ".bilibili.com": "bilibili", ".hdslb.com": "bilibili",
    ".biliapi.net": "bilibili", ".biliapi.com": "bilibili",
    ".douyinpic.com": "douyin", ".douyinvod.com": "douyin", ".douyincdn.com": "douyin",
    ".snssdk.com": "douyin", ".amemv.com": "douyin", ".bytecdn.cn": "douyin",
    ".byteimg.com": "douyin", ".pstatp.com": "douyin", ".douyin.com": "douyin",
    ".kwimgs.com": "kuaishou", ".kwaicdn.com": "kuaishou", ".kuaishou.com": "kuaishou", ".ksapisrv.com": "kuaishou",
    ".wskwai.com": "kuaishou", ".kwai.net": "kuaishou", ".gifshow.com": "kuaishou",
    ".yximgs.com": "kuaishou", ".kskwai.com": "kuaishou", ".kspkg.com": "kuaishou",
    ".tiktokcdn.com": "tiktok", ".tiktokcdn-us.com": "tiktok", ".muscdn.com": "tiktok",
    ".musical.ly": "tiktok", ".tiktokv.com": "tiktok", ".byteoversea.com": "tiktok",
    ".tiktok.com": "tiktok", ".isnssdk.com": "tiktok", ".byteicdn.com": "tiktok",
}

URL_TTL = 25 * 60          # 直链视为新鲜的时长（秒）
LOW_WATER = 24             # 每平台池内新鲜条目低于此数触发补货
REFILL_INTERVAL = 75       # 同一平台两次常规补货最小间隔（秒）
ERR_BACKOFF = 120          # 失败后基础退避（按连续失败次数翻倍封顶）
MAX_BATCH = 40
MAX_RECENT = 1500


class MediaError(Exception):
    def __init__(self, code, msg):
        super(MediaError, self).__init__(msg)
        self.code = int(code) if code else 502
        self.msg = str(msg)


_LOCK = threading.RLock()
_POOL = {p: {"items": collections.OrderedDict(), "cursor": None, "last_fetch": 0.0,
             "last_ok": 0.0, "fetching": False, "err": "", "fails": 0, "total": 0,
             "last_note": ""}
         for p in PLATFORMS}
_RECENT = collections.OrderedDict()
_MOD_CACHE = {}
_MOD_ERR = {}
_BG_STARTED = False
_WAKE = threading.Event()


def _get_mod(p):
    name = _MODULES[p]
    with _LOCK:
        m = _MOD_CACHE.get(p)
    if m is not None:
        return m
    m = importlib.import_module(name)
    with _LOCK:
        _MOD_CACHE[p] = m
        _MOD_ERR.pop(p, None)
    return m


def _norm_item(p, raw):
    if not isinstance(raw, dict):
        return None
    vid_url = str(raw.get("video") or "").strip()
    vid = str(raw.get("id") or "").strip()
    if not vid_url or not vid:
        return None
    try:
        dur = float(raw.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    try:
        likes = int(raw.get("likes") or 0)
    except (TypeError, ValueError):
        likes = 0
    return {
        "platform": p,
        "id": vid,
        "title": str(raw.get("title") or ""),
        "author": str(raw.get("author") or ""),
        "cover": str(raw.get("cover") or ""),
        "video": vid_url,
        "duration": dur,
        "likes": likes,
        "share_url": str(raw.get("share_url") or ""),
        "fetched_at": float(raw.get("fetched_at") or time.time()),
    }


def _fetch_one(p, count=30):
    """抓一批入池。同一平台同时只跑一个 fetch（_POOL[p]['fetching'] 保证）。"""
    with _LOCK:
        st = _POOL[p]
        # 认领由 _kick 在锁内原子完成；这里只兜底直接调 _fetch_one 的情况
        cursor = st["cursor"]
        st["last_fetch"] = time.time()

    err = ""
    note = ""
    added = 0
    new_cursor = None
    try:
        mod = _get_mod(p)
        res = mod.fetch(count=int(count), cursor=cursor)
        if isinstance(res, list):
            items, new_cursor = res, None
        elif isinstance(res, dict):
            items = res.get("items") or []
            new_cursor = res.get("cursor")
            note = str(res.get("note") or "")
        else:
            items = []
        now = time.time()
        with _LOCK:
            box = _POOL[p]["items"]
            for raw in items:
                it = _norm_item(p, raw)
                if not it:
                    continue
                # 只要仍带非空 video 就入池；用当前入库时间刷新 fetched_at 以保持新鲜窗口
                key = it["id"]
                it["fetched_at"] = now
                box[key] = it
                added += 1
            # 池容量封顶（每平台最多留 120 条，超出的挤掉最老的）
            while len(box) > 120:
                box.popitem(last=False)
            _POOL[p]["total"] += added
            if new_cursor is not None:
                _POOL[p]["cursor"] = new_cursor
            if added == 0:
                _POOL[p]["err"] = note or "fetch 返回 0 条可播视频"
                _POOL[p]["fails"] += 1
                _POOL[p]["last_note"] = note
            else:
                _POOL[p]["last_ok"] = now
                _POOL[p]["last_note"] = note
                _POOL[p]["err"] = ""
                _POOL[p]["fails"] = 0
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, str(e)[:200])
        with _LOCK:
            _POOL[p]["err"] = err
            _POOL[p]["fails"] += 1
            _POOL[p]["last_note"] = "cursor=%r; items=%s" % (cursor, type(e).__name__)
    finally:
        with _LOCK:
            _POOL[p]["fetching"] = False


def _kick(p, count=30):
    with _LOCK:
        st = _POOL[p]
        if st["fetching"]:
            return False
        st["fetching"] = True
    t = threading.Thread(target=_fetch_one, args=(p, count), daemon=True,
                         name="shorts-fetch-" + p)
    t.start()
    return True


def _bg_loop():
    while True:
        _WAKE.wait(8.0)
        _WAKE.clear()
        now = time.time()
        for p in PLATFORMS:
            with _LOCK:
                st = _POOL[p]
                fresh = sum(1 for it in st["items"].values()
                            if now - it["fetched_at"] < URL_TTL)
                fetching = st["fetching"]
                last_fetch = st["last_fetch"]
                fails = st["fails"]
            if fetching:
                continue
            backoff = ERR_BACKOFF * min(4, max(1, fails)) if fails else REFILL_INTERVAL
            # 从未成功过的平台冷启动间隔短一点，但不轰炸
            min_gap = min(backoff, 45 if fresh == 0 else backoff)
            if fresh < LOW_WATER and (now - last_fetch) >= min_gap:
                _kick(p, 30)


def ensure_bg():
    global _BG_STARTED
    with _LOCK:
        if _BG_STARTED:
            return
        _BG_STARTED = True
    t = threading.Thread(target=_bg_loop, daemon=True, name="shorts-pool-bg")
    t.start()


def prime():
    """服务启动/首次打开页面时预热所有平台池子（后台线程跑，不阻塞调用方）。"""
    ensure_bg()
    for p in PLATFORMS:
        with _LOCK:
            need = len(_POOL[p]["items"]) < 6 and not _POOL[p]["fetching"]
        if need:
            _kick(p, 30)


def _wanted_platforms(p):
    if not p or p == "all":
        return list(PLATFORMS)
    if p in _MODULES:
        return [p]
    return list(PLATFORMS)


def get_feed(p="all", count=20, refresh=False, wait=0.0):
    """从内存池取一批推荐流，跨平台轮询混排 + 近期去重。返回 dict（不阻塞长抓）。"""
    ensure_bg()
    count = max(1, min(MAX_BATCH, int(count or 20)))
    wanted = _wanted_platforms(p)
    now = time.time()

    for wp in wanted:
        with _LOCK:
            st = _POOL[wp]
            fresh_n = sum(1 for it in st["items"].values()
                          if now - it["fetched_at"] < URL_TTL)
            can_retry = (now - st["last_fetch"]) >= (ERR_BACKOFF if st["fails"] else 25)
            empty_pool = len(st["items"]) == 0
        if refresh:
            if not st["fetching"] and (now - st["last_fetch"]) > 5:
                _kick(wp, max(30, count))
        elif empty_pool or (fresh_n < count and can_retry):
            _kick(wp, max(30, count))

    deadline = time.time() + max(0.0, min(float(wait or 0.0), 30.0))
    while True:
        with _LOCK:
            avail = sum(len(_POOL[wp]["items"]) for wp in wanted)
            any_fetching = any(_POOL[wp]["fetching"] for wp in wanted)
        if not any_fetching or time.time() >= deadline:
            break
        if wait <= 0:
            break
        time.sleep(0.4)

    now = time.time()
    per = {}
    stats = {}
    for wp in wanted:
        with _LOCK:
            st = _POOL[wp]
            fresh_items = [it for it in st["items"].values()
                           if now - it["fetched_at"] < URL_TTL]
            # 直链若用 module 内旧时间戳导致过老但池里只有它，也兜底给（好过空）
            cand = list(fresh_items) if fresh_items else list(st["items"].values())
            stats[wp] = {
                "label": PLAT_LABELS[wp],
                "pool": len(st["items"]),
                "fetching": st["fetching"],
                "err": st["err"],
                "last_ok": st["last_ok"],
                "total": st["total"],
            }
        random.shuffle(cand)
        unseen = [it for it in cand if (it["platform"], it["id"]) not in _RECENT]
        seen_ids = set((it["platform"], it["id"]) for it in unseen)
        fallback = [it for it in cand if (it["platform"], it["id"]) not in seen_ids]
        per[wp] = unseen + fallback

    out = []
    idx = {wp: 0 for wp in wanted}
    # 多平台轮询交错，单平台顺序发
    while len(out) < count:
        progressed = False
        for wp in wanted:
            lst = per[wp]
            i = idx[wp]
            if i < len(lst) and len(out) < count:
                it = dict(lst[i])
                idx[wp] += 1
                out.append(it)
                progressed = True
        if not progressed:
            break

    with _LOCK:
        for it in out:
            _RECENT[(it["platform"], it["id"])] = time.time()
        while len(_RECENT) > MAX_RECENT:
            _RECENT.popitem(last=False)

    pending = [wp for wp in wanted if stats[wp]["fetching"] and not any(
        it["platform"] == wp for it in out)]
    return {"ok": True, "items": out, "pending": pending, "stats": stats,
            "ts": now}


# ---------------- 流代理（/api/shorts/stream） ----------------


def classify_media_url(url):
    """校验 URL 是否为白名单 CDN，返回 (归属平台或None, 纯主机名)。非法抛 MediaError(400)。"""
    try:
        u = urllib.parse.urlparse(str(url or ""))
    except Exception:
        raise MediaError(400, "URL 无法解析")
    if u.scheme not in ("http", "https"):
        raise MediaError(400, "只允许 http/https")
    if u.username or u.password:
        raise MediaError(400, "不允许带用户凭据的 URL")
    if u.port not in (None, 80, 443):
        raise MediaError(400, "只允许 80/443 端口")
    host = (u.hostname or "").lower().rstrip(".")
    if not host:
        raise MediaError(400, "缺主机名")
    for suf, plat in _ALLOWED_SUFFIXES.items():
        if host == suf[1:] or host.endswith(suf):
            return plat, host
    raise MediaError(403, "CDN 域名不在白名单：%s" % host)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 4
    max_repeats = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        classify_media_url(newurl)  # 非白名单直接抛 MediaError，阻止跳转 SSRF
        return super(_SafeRedirect, self).redirect_request(
            req, fp, code, msg, headers, newurl)


def _stream_opener(p):
    if p == "tiktok":
        proxy_url = ""
        try:
            proxy_url = str(getattr(_get_mod("tiktok"), "MEDIA_PROXY", "") or "")
        except Exception:
            pass
        if not proxy_url:
            proxy_url = net.resolve_proxy()[0] or ""
        ph = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}) if proxy_url \
            else urllib.request.ProxyHandler({})
    else:
        # 国内 CDN 严格直连：绝不绕到海外代理导致防盗链/地域 403
        ph = urllib.request.ProxyHandler({})
    return urllib.request.build_opener(ph, _SafeRedirect())


def _media_meta(p):
    ref = DEFAULT_REFERER.get(p, "")
    ua = DEFAULT_UA
    try:
        mod = _get_mod(p)
        ref = str(getattr(mod, "PROXY_REFERER", ref))
        ua = str(getattr(mod, "PROXY_UA", ua) or ua)
    except Exception:
        pass
    return ref, ua


def open_stream(url, range_header=None):
    """打开上游媒体流。返回 (status, out_headers_dict, resp_obj)。调用方负责 close(resp_obj)。"""
    plat_guess, host = classify_media_url(url)
    ref, ua = _media_meta(plat_guess or "bilibili")
    headers = {
        "User-Agent": ua,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    if ref:
        headers["Referer"] = ref
    if range_header:
        rh = str(range_header).strip()
        if rh.startswith("bytes=") and len(rh) < 120 and "\r" not in rh and "\n" not in rh:
            headers["Range"] = rh

    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _stream_opener(plat_guess or "")
    try:
        resp = opener.open(req, timeout=15)
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            e.close()
        except Exception:
            pass
        raise MediaError(code, "上游拒绝 %d (%s)" % (code, host))
    except MediaError:
        raise
    except Exception as e:
        raise MediaError(502, "拉流失败 %s: %s" % (type(e).__name__, str(e)[:120]))

    st = getattr(resp, "status", None) or resp.getcode() or 200
    if st >= 400:
        try:
            resp.close()
        except Exception:
            pass
        raise MediaError(st, "上游返回 %d" % st)

    out = {}
    for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        v = resp.headers.get(k)
        if v:
            out[k] = v
    out.setdefault("Content-Type", "video/mp4")
    out["Cache-Control"] = "no-store"
    return st, out, resp
