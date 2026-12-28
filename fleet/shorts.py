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
import concurrent.futures
import importlib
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
    ".bilivideo.cn": "bilibili", ".bilivideo.net": "bilibili", ".yirujs.com": "bilibili",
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
        "cid": raw.get("cid"),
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


def _rec_rank(cands, count):
    """交给 shorts_rec 做多目标打分 + MMR 重排；模块异常时回退轮询交错。"""
    try:
        from fleet import shorts_rec
        ranked = shorts_rec.rank(cands, count=count)
        if isinstance(ranked, list) and ranked:
            return ranked
    except Exception:
        pass
    by = {}
    for it in cands:
        by.setdefault(it["platform"], []).append(it)
    out, idx = [], {k: 0 for k in by}
    while len(out) < count:
        progressed = False
        for k, lst in by.items():
            if idx[k] < len(lst) and len(out) < count:
                out.append(dict(lst[idx[k]]))
                idx[k] += 1
                progressed = True
        if not progressed:
            break
    return out


def get_feed(p="all", count=20, refresh=False, wait=0.0):
    """从内存池取一批个性化推荐流：保留各平台原生推荐序（_native_rank），
    由 shorts_rec 结合点赞/观看时长/划走/点踩画像做重排，并做近期下发去重。"""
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
            any_fetching = any(_POOL[wp]["fetching"] for wp in wanted)
        if not any_fetching or time.time() >= deadline:
            break
        if wait <= 0:
            break
        time.sleep(0.4)

    now = time.time()
    stats = {}
    cands = []
    for wp in wanted:
        with _LOCK:
            st = _POOL[wp]
            fresh_items = [it for it in st["items"].values()
                           if now - it["fetched_at"] < URL_TTL]
            cand = list(fresh_items) if fresh_items else list(st["items"].values())
            stats[wp] = {
                "label": PLAT_LABELS[wp],
                "pool": len(st["items"]),
                "fetching": st["fetching"],
                "err": st["err"],
                "last_ok": st["last_ok"],
                "total": st["total"],
            }
        # 不 shuffle：OrderedDict 保留平台原生批次顺序作为 _native_rank。
        # 已下发过的放后面并给较大 _native_rank 兜底，由 rank 的兴趣分决定是否召回。
        unseen = [it for it in cand if (it["platform"], it["id"]) not in _RECENT]
        seen = [it for it in cand if (it["platform"], it["id"]) in _RECENT]
        for pos, it in enumerate(unseen):
            d = dict(it)
            d["_native_rank"] = pos
            cands.append(d)
        for pos, it in enumerate(seen):
            d = dict(it)
            d["_native_rank"] = pos + 200
            cands.append(d)

    out = _rec_rank(cands, count)
    for it in out:
        it.pop("_native_rank", None)

    with _LOCK:
        for it in out:
            _RECENT[(it["platform"], it["id"])] = time.time()
        while len(_RECENT) > MAX_RECENT:
            _RECENT.popitem(last=False)

    pending = [wp for wp in wanted if stats[wp]["fetching"] and not any(
        it["platform"] == wp for it in out)]
    return {"ok": True, "items": out, "pending": pending, "stats": stats,
            "ts": now}


# ---------------- 行为画像 + 搜索 + 单条直链刷新 ----------------


def record_event(ev):
    """前端上报 watch/skip/like/unlike/fav/dislike/open。绝不抛异常影响主流程。"""
    try:
        from fleet import shorts_rec
        return shorts_rec.record_event(ev or {})
    except Exception as e:
        return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}


def rec_stats():
    try:
        from fleet import shorts_rec
        return shorts_rec.stats()
    except Exception as e:
        return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}


def rec_reset():
    try:
        from fleet import shorts_rec
        return shorts_rec.reset()
    except Exception as e:
        return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}


def _pool_put(p, raw_items):
    now = time.time()
    n = 0
    with _LOCK:
        box = _POOL[p]["items"]
        for raw in raw_items or []:
            it = _norm_item(p, raw)
            if not it:
                continue
            it["fetched_at"] = now
            box[it["id"]] = it
            n += 1
        while len(box) > 120:
            box.popitem(last=False)
    return n


def _search_one_plat(p, q, count, cursor):
    mod = _get_mod(p)
    fn = getattr(mod, "search", None)
    if fn is None:
        raise RuntimeError("该平台暂不支持搜索")
    res = fn(keyword=q, count=count, cursor=cursor)
    if isinstance(res, list):
        items, ncur, note = res, None, ""
    elif isinstance(res, dict):
        items = res.get("items") or []
        ncur = res.get("cursor")
        note = str(res.get("note") or "")
    else:
        items, ncur, note = [], None, ""
    norm = []
    seen = set()
    for raw in items:
        it = _norm_item(p, raw)
        if not it or it["id"] in seen:
            continue
        seen.add(it["id"])
        norm.append(it)
    if norm:
        _pool_put(p, norm)
    return norm, ncur, note


def search_all(q, p="all", count=20, cursor=None):
    """四平台网页端搜索聚合。单平台失败只进 errors，不拖垮其它平台；不应用推荐去重（用户主动搜）。"""
    q = str(q or "").strip()
    if not q:
        return {"ok": False, "err": "搜索关键词为空", "items": []}
    count = max(1, min(40, int(count or 20)))
    wanted = _wanted_platforms(p)
    # 搜索行为本身记为正向兴趣信号
    try:
        from fleet import shorts_rec
        shorts_rec.record_search(q)
    except Exception:
        pass

    # cursor 支持传 JSON 字符串 {"douyin": "...", ...} 以支持各平台各自的分页游标
    cur_map = {}
    if isinstance(cursor, str) and cursor.startswith("{"):
        try:
            import json as _json
            cm = _json.loads(cursor)
            if isinstance(cm, dict):
                cur_map = cm
        except Exception:
            pass

    per, cursors, notes, errors = {}, {}, {}, {}
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(wanted))
    try:
        futs = {ex.submit(_search_one_plat, wp, q, count,
                          cur_map.get(wp) if cur_map else cursor): wp for wp in wanted}
        for fu, wp in futs.items():
            try:
                items, ncur, note = fu.result(timeout=55)
                per[wp] = items
                cursors[wp] = ncur
                notes[wp] = note
                if not items and note:
                    notes[wp] = note
            except Exception as e:
                per[wp] = []
                cursors[wp] = None
                errors[wp] = "%s: %s" % (type(e).__name__, str(e)[:160])
    finally:
        ex.shutdown(wait=False)

    # 各平台按各自搜索相关度顺序跨平台轮询交错，首屏就能刷到每个平台的搜索结果
    out = []
    idx = {wp: 0 for wp in wanted}
    while len(out) < count * len(wanted):
        progressed = False
        for wp in wanted:
            lst = per.get(wp) or []
            i = idx[wp]
            if i < len(lst):
                out.append(dict(lst[i]))
                idx[wp] += 1
                progressed = True
        if not progressed:
            break
    ok = bool(out) or not errors
    return {"ok": ok, "query": q, "items": out, "errors": errors,
            "cursors": cursors, "notes": notes, "ts": time.time()}


def refresh_item_video(p, item_id, share_url="", cid=None):
    """单条视频直链过期（403/播放失败）时重解析新链并回填内存池。

    douyin 走 DouyinResolver 多链路兜底；bilibili 走 view+playurl；
    kuaishou/tiktok 重抓一批找同 ID。返回 {"ok": bool, "video": str, "err": str}。
    """
    p = str(p or "").strip()
    item_id = str(item_id or "").strip()
    if p not in PLATFORMS or not item_id:
        return {"ok": False, "err": "非法 platform/id"}
    vurl, err = "", ""

    if p == "douyin":
        try:
            from fleet.kinds.parse import DouyinResolver
            url = share_url or ("https://www.douyin.com/video/" + item_id)
            r = DouyinResolver().resolve(url)
            if r.get("ok"):
                vurl = str(r.get("nwm_url") or "")
            else:
                err = str(r.get("err") or "抖音解析失败")
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
    elif p == "bilibili":
        try:
            bmod = _get_mod("bilibili")
            if not cid:
                with _LOCK:
                    cit = _POOL["bilibili"]["items"].get(item_id)
                    cid = (cit or {}).get("cid")
            if not cid:
                j = bmod._http_json(
                    "https://api.bilibili.com/x/web-interface/view?bvid=" + item_id)
                cid = (j.get("data") or {}).get("cid")
            if cid:
                vurl = bmod.resolve_playurl(item_id, cid) or ""
            if not vurl and not err:
                err = "playurl 未返回可用 MP4"
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
    else:
        try:
            res = _get_mod(p).fetch(count=20, cursor=None)
            rlist = res.get("items") if isinstance(res, dict) else (res or [])
            for raw in rlist:
                if str(raw.get("id")) == item_id and raw.get("video"):
                    vurl = str(raw["video"])
                    break
            if not vurl:
                err = "新一批中未找回该视频（原作品可能已下架或沉底）"
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])

    if not vurl:
        return {"ok": False, "video": "", "err": err or "未拿到新直链"}

    with _LOCK:
        it = _POOL[p]["items"].get(item_id)
        if it is not None:
            it["video"] = vurl
            it["fetched_at"] = time.time()
            if cid:
                it["cid"] = cid
    return {"ok": True, "video": vurl, "platform": p, "id": item_id, "verified": True}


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
            mod = _get_mod("tiktok")
            fn = getattr(mod, "media_proxy", None)
            if callable(fn):
                proxy_url = str(fn() or "")
            else:
                proxy_url = str(getattr(mod, "MEDIA_PROXY", "") or "")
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
