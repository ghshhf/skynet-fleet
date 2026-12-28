# -*- coding: utf-8 -*-
"""TikTok（海外抖音）网页端短视频推荐/探索流采集。

对外契约：
    fetch(count=20, cursor=None) -> {"items": [...], "cursor": ..., "note": ...}

链路说明：
    TikTok 网页端 /api/recommend/item_list 与 /api/explore/item_list 强制校验
    X-Gnarly + X-Dynosaur（纯 Python XBogus 请求只回空体），SSR /foryou 的
    __UNIVERSAL_DATA_FOR_REHYDRATION__ 里仅内嵌固定 2 条（边缘缓存）。
    因此主链路用无头 Edge（--headless=new，走 _proxy_url() 动态解析的活代理）打开
    https://www.tiktok.com/explore ，由 TikTok 自己的前端 JS 完成签名请求，
    通过 CDP 拦截 api/explore/item_list 响应体并模拟滚轮加载更多批次；
    抓完即关闭浏览器并清理临时 profile，不留驻后台进程。

    playAddr 直链注意：接口里 video.playAddr 常指向 v16-webapp-prime.tiktok.com，
    实测直接 403；而 video.bitrateInfo[].PlayAddr.UrlList 中的
    https://v16-webapp.tiktok.com/...（以及 UrlList 里的 www.tiktok.com 跳转链）
    实测返回 206 video/mp4 且带 ftyp。这里每条候选都经过 Range 探测验证后才返回。

流代理解析：
    media_proxy()  动态选路（net.resolve_proxy → proxycore.ensure_cached_proxy 自建 7891）
    MEDIA_PROXY    兜底常量 http://127.0.0.1:3067（不再写死用于请求）
    PROXY_REFERER = https://www.tiktok.com/
    PROXY_UA      = 验证时使用的桌面 Chrome UA
"""
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from fleet import net

PROXY_REFERER = "https://www.tiktok.com/"
PROXY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MEDIA_PROXY = "http://127.0.0.1:3067"

_PROXY = MEDIA_PROXY
_PROXY_CACHE = {"ts": 0.0, "url": ""}


def _proxy_url():
    """动态解析可用出网代理：先走 net.resolve_proxy（自有7891/活着的系统代理），
    都没有时用 proxycore.ensure_cached_proxy 按需拉起本地 sing-box 出海内核。"""
    now = time.time()
    if _PROXY_CACHE["url"] and now - _PROXY_CACHE["ts"] < 15.0:
        return _PROXY_CACHE["url"]
    url = ""
    try:
        url = net.resolve_proxy()[0] or ""
    except Exception:
        url = ""
    if not url:
        try:
            from fleet import proxycore
            url = proxycore.ensure_cached_proxy()[0] or ""
        except Exception:
            url = ""
    _PROXY_CACHE["ts"] = now
    _PROXY_CACHE["url"] = url or _PROXY
    return _PROXY_CACHE["url"]


def media_proxy():
    """给流代理用的动态代理地址入口（避免 MEDIA_PROXY 常量写死过期端口）。"""
    return _proxy_url()
_EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_PROFILE_PARENT = os.path.join(
    os.path.splitdrive(os.path.dirname(os.path.abspath(__file__)))[0] + os.sep, "Temp")

_LOCK = threading.RLock()
_POOL = []            # 已验证可播的 item（按抓取顺序追加）
_DEFAULT_POS = [0]    # cursor=None 时的默认消费位置
_CURSORS = {}         # token -> _POOL 下标
_CURSOR_ORDER = []    # 用于限制 _CURSORS 规模
_SEQ = [0]


# --------------------------------------------------------------------------- 解析与选链

def _to_int(v, default=0):
    try:
        return int(v)
    except Exception:
        try:
            return int(float(v))
        except Exception:
            return default


def _https(url):
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if url.startswith("http://"):
        return "https://" + url[7:]
    return url if url.startswith("https://") else ""


def _video_candidates(raw):
    """按可播概率排出候选 URL：UrlList 里的 v16-webapp 直连优先，避开 -prime 403 域名。"""
    v = raw.get("video") or {}
    urls = []

    def add(u):
        u = _https(u)
        if u and u not in urls and "playback1.mp4" not in u:
            urls.append(u)

    bis = list(v.get("bitrateInfo") or [])

    def _bi_rank(bi):
        fmt = str(bi.get("Format", "")).lower()
        ct = str(bi.get("CodecType") or bi.get("codecType") or "").lower()
        # 若显式标了非 h264 编码（如 bytevc1/h265），排最后避免浏览器只解出音频
        non_h264 = 1 if ct and ct not in ("h264", "avc", "avc1") else 0
        return (non_h264, 0 if fmt == "mp4" else 1)

    bis.sort(key=_bi_rank)
    # 每个码率档位先取一个候选 URL，保证 cands[:4] 跨不同编码/档位，而不是同一档的镜像
    for bi in bis:
        pa = bi.get("PlayAddr") or {}
        ulist = pa.get("UrlList") or []
        if ulist:
            add(ulist[0])
    for bi in bis:
        pa = bi.get("PlayAddr") or {}
        for u in (pa.get("UrlList") or [])[1:]:
            add(u)

    pas = v.get("PlayAddrStruct")
    if isinstance(pas, dict):
        for u in (pas.get("UrlList") or pas.get("urlList") or []):
            add(u)

    for k in ("playAddr", "downloadAddr"):
        u = _https(v.get(k))
        # -prime 域名实测 403；先放最后兜底
        if u and ("-prime." not in u):
            add(u)
    for k in ("playAddr", "downloadAddr"):
        u = _https(v.get(k))
        if u:
            add(u)

    # 优先直连无跳转的 v16-webapp.tiktok.com，其次 tiktokcdn，再其他
    def rank(u):
        host = urllib.parse.urlsplit(u).netloc
        if host == "v16-webapp.tiktok.com":
            return 0
        if host.endswith("tiktokcdn.com"):
            return 1
        if host == "www.tiktok.com":
            return 2
        return 3
    urls.sort(key=rank)
    return urls


def _raw_to_item(raw, video_url):
    vid = str(raw.get("id") or "")
    author = raw.get("author")
    author_uid = ""
    author_name = ""
    if isinstance(author, dict):
        author_uid = author.get("uniqueId") or ""
        author_name = author.get("nickname") or ""
    elif isinstance(author, str):
        author_uid = author
        author_name = author
    if not author_uid:
        author_uid = raw.get("authorName") or raw.get("authorId") or ""
    name = author_uid or author_name
    v = raw.get("video") or {}
    cover = _https(v.get("cover") or v.get("originCover") or v.get("dynamicCover") or "")
    stats = raw.get("stats") or {}
    share_url = raw.get("shareUrl")
    if not (isinstance(share_url, str) and share_url.startswith("https://")):
        share_url = "https://www.tiktok.com/@%s/video/%s" % (author_uid or name, vid)
    try:
        dur = float(v.get("duration") or 0)
    except Exception:
        dur = 0.0
    # 个别接口 duration 是毫秒
    if dur > 3600:
        dur = dur / 1000.0
    return {
        "platform": "tiktok",
        "id": vid,
        "title": str(raw.get("desc") or ""),
        "author": str(name or ""),
        "cover": cover,
        "video": video_url,
        "duration": dur,
        "likes": _to_int(stats.get("diggCount"), 0),
        "share_url": share_url,
        "fetched_at": time.time(),
    }


def _probe_url(url, is_video=True):
    import urllib.error
    headers = {"User-Agent": PROXY_UA, "Referer": PROXY_REFERER}
    if is_video:
        headers["Range"] = "bytes=0-1023"
    for _attempt in range(2):
        try:
            r = net.urlopen(url, headers=headers, timeout=10, proxy=_proxy_url(), fallback=False)
            try:
                head = r.read(64 if is_video else 32)
                st = r.status
                ct = r.headers.get("Content-Type") or ""
            finally:
                r.close()
            if st not in (200, 206):
                return False  # 403/404 是确定性失败，直接换候选 URL
            if is_video:
                return b"ftyp" in head[:16] and ("video" in ct or "octet-stream" in ct or not ct)
            return head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG") or head[:4] == b"RIFF" or "image" in ct
        except urllib.error.HTTPError:
            return False
        except Exception:
            continue  # 代理偶发断连/超时重试一次
    return False


def _verify_one(raw):
    """为单条作品选出实测可播的视频直链；封面不可达则丢弃。"""
    if raw.get("isAd"):
        return None
    vid = str(raw.get("id") or "")
    if not (vid.isdigit() and 15 <= len(vid) <= 22):
        return None
    cands = _video_candidates(raw)
    if not cands:
        return None
    chosen = None
    for u in cands[:4]:
        if _probe_url(u, is_video=True):
            chosen = u
            break
    if not chosen:
        return None
    item = _raw_to_item(raw, chosen)
    if item["cover"] and not _probe_url(item["cover"], is_video=False):
        # 封面主 URL 失败时试 originCover/dynamicCover
        v = raw.get("video") or {}
        alt = None
        for k in ("originCover", "dynamicCover", "cover"):
            u = _https(v.get(k))
            if u and u != item["cover"] and _probe_url(u, is_video=False):
                alt = u
                break
        if not alt:
            return None
        item["cover"] = alt
    return item


def _verify_batch(raw_items, want, max_workers=4):
    out = []
    seen = set()
    raw_items = list(raw_items)
    # 分批并发验证，凑够 want 条即提前结束（并发别开太高，避免本地代理连接拥堵）
    step = max(max_workers * 3, want)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for i in range(0, len(raw_items), step):
            chunk = raw_items[i:i + step]
            futs = list(ex.map(_verify_one, chunk))
            for it in futs:
                if it and it["id"] not in seen:
                    seen.add(it["id"])
                    out.append(it)
                    if len(out) >= want:
                        return out
    return out


# --------------------------------------------------------------------------- 无头 Edge CDP 抓取

def _find_edge():
    for p in _EDGE_CANDIDATES:
        if os.path.isfile(p):
            return p
    return None


def _harvest_raw(want_raw, time_budget=22.0):
    """启动无头 Edge 抓 /explore 原生 itemList，返回去重后的 raw item 列表。"""
    import websocket

    edge = _find_edge()
    if not edge:
        return []
    try:
        os.makedirs(_PROFILE_PARENT, exist_ok=True)
        profile = tempfile.mkdtemp(prefix="tt_feed_profile_", dir=_PROFILE_PARENT)
    except Exception:
        profile = tempfile.mkdtemp(prefix="tt_feed_profile_")

    args = [
        edge,
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-blink-features=AutomationControlled",
        "--disable-extensions",
        "--mute-audio",
        "--remote-debugging-port=0",
        "--window-size=1280,960",
        "--user-agent=" + PROXY_UA,
        "--proxy-server=" + _proxy_url(),
        "--user-data-dir=" + profile,
        "about:blank",
    ]
    create_no_window = 0x08000000 if os.name == "nt" else 0
    proc = None
    ws = None
    items = {}
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=create_no_window,
        )
        port = None
        port_file = os.path.join(profile, "DevToolsActivePort")
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                if os.path.isfile(port_file):
                    lines = open(port_file, encoding="ascii").read().splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
            except Exception:
                pass
            time.sleep(0.1)
        if not port:
            return []

        targets = None
        for _ in range(20):
            try:
                raw_t = urllib.request.urlopen("http://127.0.0.1:%d/json/list" % port, timeout=5).read()
                targets = json.loads(raw_t)
                if any(t.get("type") == "page" for t in targets):
                    break
            except Exception:
                pass
            time.sleep(0.2)
        page = next((t for t in (targets or []) if t.get("type") == "page"), None)
        if not page or not page.get("webSocketDebuggerUrl"):
            return []

        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=20)
        ws.settimeout(0.25)
        state = {"mid": 0, "tags": {}, "reqs": {}}

        def send(method, params=None, tag=None):
            state["mid"] += 1
            i = state["mid"]
            if tag is not None:
                state["tags"][i] = tag
            ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
            return i

        def pump(duration, stop_check=None):
            end = time.time() + duration
            while time.time() < end:
                if stop_check and stop_check():
                    return
                try:
                    m = json.loads(ws.recv())
                except Exception as e:
                    if type(e).__name__ == "WebSocketTimeoutException":
                        continue
                    return
                if "id" in m:
                    tag = state["tags"].pop(m["id"], None)
                    if tag == "body":
                        r = m.get("result", {}) or {}
                        if "body" in r:
                            try:
                                raw_b = r["body"]
                                body = base64.b64decode(raw_b) if r.get("base64Encoded") else raw_b.encode("utf-8")
                                j = json.loads(body.decode("utf-8", "replace"))
                                lst = j.get("itemList") or []
                                for it in lst:
                                    if isinstance(it, dict) and it.get("id") and not it.get("isAd"):
                                        items[str(it["id"])] = it
                            except Exception:
                                pass
                    continue
                meth = m.get("method")
                if meth == "Network.requestWillBeSent":
                    state["reqs"][m["params"]["requestId"]] = m["params"]["request"]["url"]
                elif meth == "Network.loadingFinished":
                    rid = m["params"]["requestId"]
                    u = state["reqs"].get(rid, "")
                    if "item_list" in u and "api/" in u:
                        send("Network.getResponseBody", {"requestId": rid}, tag="body")

        t0 = time.time()
        send("Network.enable")
        send("Page.enable")
        send("Page.navigate", {"url": "https://www.tiktok.com/explore"})

        # 等首批响应回来（最多 8s）
        pump(8.0, stop_check=lambda: len(items) >= 20 and time.time() - t0 > 6.0)
        scroll_expr = (
            "(function(){var best=null,bestD=0;"
            "var els=document.querySelectorAll('div,main,section');"
            "for(var i=0;i<els.length;i++){var e=els[i];"
            "var d=e.scrollHeight-e.clientHeight;"
            "if(d>bestD && e.clientHeight>200){var s=getComputedStyle(e).overflowY;"
            "if(s==='auto'||s==='scroll'||s==='overlay'){best=e;bestD=d;}}}"
            "if(best){best.scrollTop+=1200;best.dispatchEvent(new Event('scroll',{bubbles:true}));return 'el:'+best.scrollTop;}"
            "window.scrollBy(0,1200);return 'win:'+window.scrollY;})()"
        )
        scrolls = 0
        while len(items) < want_raw and time.time() - t0 < time_budget and scrolls < 8:
            send("Runtime.evaluate", {"expression": scroll_expr, "returnByValue": True})
            send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": 640, "y": 500, "deltaX": 0, "deltaY": 1200,
            })
            pump(2.2, stop_check=lambda: len(items) >= want_raw)
            scrolls += 1
        # 把剩余未完成 getResponseBody 收干净
        pump(1.0)
        return list(items.values())
    except Exception as e:
        import sys as _sys
        _sys.stderr.write("[shorts_tiktok] harvest error: %r\n" % (e,))
        return []
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if proc is not None:
            try:
                if proc.poll() is None and os.name == "nt":
                    # 连子进程树一起结束，避免残留无头渲染进程
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=create_no_window, timeout=10,
                    )
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        # 清理临时 profile（Edge 文件句柄可能稍晚释放，重试一次）
        for _ in range(3):
            try:
                if os.path.isdir(profile):
                    shutil.rmtree(profile, ignore_errors=False)
                break
            except Exception:
                time.sleep(0.3)
                shutil.rmtree(profile, ignore_errors=True)


def _ssr_fallback(want):
    """兜底：纯 HTTP 抓 /foryou SSR 的 webapp.foryou.video.itemList（通常 2 条固定数据）。"""
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    px = _proxy_url()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": px, "https": px}),
        urllib.request.HTTPCookieProcessor(cj),
    )
    req = urllib.request.Request("https://www.tiktok.com/foryou", headers={
        "User-Agent": PROXY_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with opener.open(req, timeout=12) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception:
        return []
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except Exception:
        return []
    raws = (data.get("__DEFAULT_SCOPE__", {}).get("webapp.foryou.video", {}) or {}).get("itemList", []) or []
    return _verify_batch(raws, want)


# --------------------------------------------------------------------------- 对外接口

def _known_ids():
    return {it["id"] for it in _POOL}


def _fill_pool(min_new):
    """补充至少 min_new 条新的已验证 item 到 _POOL，返回新增条数。"""
    known = _known_ids()
    want_raw = max(min_new * 2 + 20, 45)
    raws = _harvest_raw(want_raw)
    fresh = [r for r in raws if str(r.get("id") or "") not in known]
    # 多验一批放进缓存，让紧接着的下一页游标调用直接命中缓存（毫秒级）
    target = max(min_new * 2, 40)
    added = _verify_batch(fresh, target)
    # 若新抓的不够，但本次抓到了已在池里的作品而池内还有未消费库存，也算够用
    _POOL.extend(added)
    if not added and min_new > 0:
        # 浏览器链路失败时尝试 SSR 兜底
        extra = _ssr_fallback(min_new)
        for it in extra:
            if it["id"] not in _known_ids():
                _POOL.append(it)
    return len(added)


def _new_cursor(pos):
    _SEQ[0] += 1
    tok = "tt%d-%d-%d" % (int(time.time()), _SEQ[0], pos)
    _CURSORS[tok] = pos
    _CURSOR_ORDER.append(tok)
    while len(_CURSOR_ORDER) > 128:
        old = _CURSOR_ORDER.pop(0)
        _CURSORS.pop(old, None)
    return tok


def fetch(count=20, cursor=None):
    """返回 {"items": [...], "cursor": ..., "note": ...}。

    - 首次（cursor=None）会拉起一次无头 Edge 抓约 40~60 条并验证可播性后缓存；
    - 缓存充足时热调用毫秒级返回；
    - cursor 为本模块不透明游标，用完当前缓存且需要更多时自动再触发一次采集翻页。
    """
    want = max(1, min(int(count or 20), 100))
    notes = []
    with _LOCK:
        if cursor is not None and str(cursor) in _CURSORS:
            start = _CURSORS.pop(str(cursor), 0)
        else:
            if cursor is not None:
                notes.append("游标不存在或已过期，已重新取新批次")
            start = _DEFAULT_POS[0]

        available = len(_POOL) - start
        if available < want:
            need = want - max(0, available)
            try:
                _fill_pool(need)
            except Exception as e:
                notes.append("补抓异常: %r" % (e,))
            available = max(0, len(_POOL) - start)

        items = _POOL[start:start + want]
        next_pos = start + len(items)
        _DEFAULT_POS[0] = next_pos
        next_cursor = _new_cursor(next_pos) if items else None
        if not items:
            next_cursor = None
            notes.append("未抓到可验证播放的 TikTok 作品（出海代理不可用或 CDN 校验未过）")
        elif len(items) < want:
            notes.append("本次返回 %d/%d 条（部分候选直链探测未通过）" % (len(items), want))
        res = {"items": items, "cursor": next_cursor}
        if notes:
            res["note"] = "；".join(notes)
        return res
# --------------------------------------------------------------------------- 关键词搜索

_SEARCH_POOLS = {}        # kw_key -> 已验证可播 item 列表（跨游标续批共享去重）
_SEARCH_CURSORS = {}      # 不透明 token "tts<N>" -> (kw_key, next_pos)
_SEARCH_TOKEN_ORDER = []  # 用于限制 _SEARCH_CURSORS 规模
_SEARCH_SEQ = [0]


def _extract_search_raws(j):
    """从搜索接口 JSON 提取作品 raw 列表（兼容 itemList / data[].item / data[] 直含 id+video）。"""
    out = []
    if not isinstance(j, dict):
        return out
    lst = j.get("itemList")
    if isinstance(lst, list):
        for it in lst:
            if isinstance(it, dict) and it.get("id") and not it.get("isAd"):
                out.append(it)
    data = j.get("data")
    if isinstance(data, list):
        for entry in data:
            if not isinstance(entry, dict) or entry.get("isAd"):
                continue
            it = entry.get("item")
            if not isinstance(it, dict):
                sub = entry.get("itemInfo")
                it = sub.get("itemStruct") if isinstance(sub, dict) else None
            if not isinstance(it, dict) and entry.get("id") and entry.get("video"):
                it = entry
            if isinstance(it, dict) and it.get("id") and not it.get("isAd"):
                out.append(it)
    return out


def _harvest_search_raw(keyword, want_raw=50, time_budget=15.0):
    """拉起短生命周期无头 Edge 搜索关键词，返回 (raws, error_note, source_note)。

    主链路：/search?q=... 截获 /api/search/general/full/ 的 data[].item。
    兜底：未登录匿名搜索被 TikTok 限流（API 200 但 content-length=0）时，同一会话内
          打开 /tag/<keyword> 截获 /api/challenge/item_list/ 的 itemList。
    """
    import websocket

    edge = _find_edge()
    if not edge:
        return [], "未找到可用的 Edge 浏览器（msedge.exe）", ""
    try:
        os.makedirs(_PROFILE_PARENT, exist_ok=True)
        profile = tempfile.mkdtemp(prefix="tt_feed_profile_", dir=_PROFILE_PARENT)
    except Exception:
        profile = tempfile.mkdtemp(prefix="tt_feed_profile_")

    args = [
        edge,
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-blink-features=AutomationControlled",
        "--disable-extensions",
        "--mute-audio",
        "--remote-debugging-port=0",
        "--window-size=1280,960",
        "--user-agent=" + PROXY_UA,
        "--proxy-server=" + _proxy_url(),
        "--user-data-dir=" + profile,
        "about:blank",
    ]
    create_no_window = 0x08000000 if os.name == "nt" else 0
    proc = None
    ws = None
    items = {}
    err_note = ""
    source_note = ""
    tag_used = ""
    try:
        t0 = time.time()
        proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=create_no_window,
        )
        port = None
        port_file = os.path.join(profile, "DevToolsActivePort")
        deadline = time.time() + 6.5
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                if os.path.isfile(port_file):
                    lines = open(port_file, encoding="ascii").read().splitlines()
                    if lines and lines[0].strip().isdigit():
                        port = int(lines[0].strip())
                        break
            except Exception:
                pass
            time.sleep(0.1)
        if not port:
            return [], "无头 Edge 启动失败（未获取到 DevTools 调试端口）", ""

        targets = None
        for _ in range(15):
            try:
                raw_t = urllib.request.urlopen("http://127.0.0.1:%d/json/list" % port, timeout=4).read()
                targets = json.loads(raw_t)
                if any(t.get("type") == "page" for t in targets):
                    break
            except Exception:
                pass
            time.sleep(0.15)
        page = next((t for t in (targets or []) if t.get("type") == "page"), None)
        if not page or not page.get("webSocketDebuggerUrl"):
            return [], "无头 Edge CDP 页面目标连接失败", ""

        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=15)
        ws.settimeout(0.25)
        state = {"mid": 0, "tags": {}, "reqs": {}, "stage": "search"}

        def send(method, params=None, tag=None):
            state["mid"] += 1
            i = state["mid"]
            if tag is not None:
                state["tags"][i] = tag
            ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
            return i

        def pump(duration, stop_check=None):
            end = time.time() + duration
            while time.time() < end:
                if stop_check and stop_check():
                    return
                try:
                    m = json.loads(ws.recv())
                except Exception as e:
                    if type(e).__name__ == "WebSocketTimeoutException":
                        continue
                    return
                if "id" in m:
                    tag = state["tags"].pop(m["id"], None)
                    if tag == "body":
                        r = m.get("result", {}) or {}
                        if "body" in r:
                            try:
                                raw_b = r["body"]
                                body = base64.b64decode(raw_b) if r.get("base64Encoded") else raw_b.encode("utf-8")
                                j = json.loads(body.decode("utf-8", "replace"))
                                if state["stage"] == "search":
                                    raws_new = _extract_search_raws(j)
                                else:
                                    lst = j.get("itemList") or []
                                    raws_new = [it for it in lst if isinstance(it, dict) and it.get("id") and not it.get("isAd")]
                                for it in raws_new:
                                    items[str(it["id"])] = it
                            except Exception:
                                pass
                    continue
                meth = m.get("method")
                if meth == "Network.requestWillBeSent":
                    state["reqs"][m["params"]["requestId"]] = m["params"]["request"]["url"]
                elif meth == "Network.loadingFinished":
                    rid = m["params"]["requestId"]
                    u = state["reqs"].get(rid, "")
                    stg = state["stage"]
                    if stg == "search":
                        # /search/video 的 /api/search/item/full/ 未登录实测返回空体；
                        # /search?q=... 综合页触发 /api/search/general/full/ 可返回结果
                        hit = "/api/search/" in u and "/full/" in u and "preview" not in u
                    else:
                        hit = "/api/challenge/item_list/" in u
                    if hit:
                        send("Network.getResponseBody", {"requestId": rid}, tag="body")

        send("Network.enable")
        send("Page.enable")

        # 阶段 1：TikTok 网页搜索页
        search_budget = min(time_budget * 0.55, 9.5)
        search_url = "https://www.tiktok.com/search?q=" + urllib.parse.quote(keyword)
        send("Page.navigate", {"url": search_url})
        pump(min(7.5, search_budget), stop_check=lambda: len(items) >= 10 and time.time() - t0 >= 3.0)
        scrolls = 0
        while items and len(items) < want_raw and time.time() - t0 < search_budget and scrolls < 3:
            send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": 640, "y": 500, "deltaX": 0, "deltaY": 1600,
            })
            send("Runtime.evaluate", {
                "expression": "window.scrollBy(0, 1600); 'ok'", "returnByValue": True,
            })
            pump(1.8, stop_check=lambda: len(items) >= want_raw)
            scrolls += 1
        if items:
            pump(0.4)
            return list(items.values()), "", ""

        # 阶段 2：匿名搜索 API 返回空体/限流时，回退同关键词话题标签页（同一会话内完成）
        state["stage"] = "tag"
        tag_slug = "".join(keyword.split()) or keyword
        tag_used = tag_slug
        tag_url = "https://www.tiktok.com/tag/" + urllib.parse.quote(tag_slug)
        tag_budget = min(7.0, max(6.5, time_budget + 1.0 - (time.time() - t0)))
        send("Page.navigate", {"url": tag_url})
        pump(min(5.5, tag_budget), stop_check=lambda: len(items) >= 20)
        scrolls = 0
        t_tag0 = time.time()
        while (len(items) < want_raw and time.time() - t_tag0 < max(0.0, tag_budget - 5.5) and scrolls < 3):
            send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": 640, "y": 500, "deltaX": 0, "deltaY": 1600,
            })
            send("Runtime.evaluate", {
                "expression": "window.scrollBy(0, 1600); 'ok'", "returnByValue": True,
            })
            pump(2.0, stop_check=lambda: len(items) >= want_raw)
            scrolls += 1
        if items:
            pump(0.4)
            source_note = "搜索接口匿名访问限流（返回空数据），已回退话题 #%s 相关作品" % tag_used
            return list(items.values()), "", source_note

        snippet = ""
        try:
            send("Runtime.evaluate", {
                "expression": "location.href + ' || ' + (document.body ? document.body.innerText.slice(0, 200) : '')",
                "returnByValue": True,
            }, tag="snippet")
            end_snip = time.time() + 1.8
            while time.time() < end_snip:
                try:
                    m = json.loads(ws.recv())
                except Exception:
                    continue
                if m.get("id") and state["tags"].get(m["id"]) == "snippet":
                    state["tags"].pop(m["id"], None)
                    snippet = str((m.get("result", {}).get("result", {}) or {}).get("value") or "")
                    break
        except Exception:
            pass
        low = snippet.lower()
        if "captcha" in low or "验证" in low:
            err_note = "搜索页及话题页触发验证码，未获取结果（%s）" % snippet[:70]
        elif "登录后" in snippet:
            err_note = "搜索页要求登录，未获取搜索结果（%s）" % snippet[:70]
        else:
            err_note = "搜索 API 与话题页均未返回有效作品数据（匿名搜索接口返回空体/限流）：%s" % snippet[:80]
        return [], err_note, ""
    except Exception as e:
        return list(items.values()), "搜索采集异常: %r" % (e,), source_note
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        if proc is not None:
            try:
                if proc.poll() is None and os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=create_no_window, timeout=10,
                    )
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        for _ in range(3):
            try:
                if os.path.isdir(profile):
                    shutil.rmtree(profile, ignore_errors=False)
                break
            except Exception:
                time.sleep(0.3)
                shutil.rmtree(profile, ignore_errors=True)


def _new_search_cursor(kw_key, pos):
    _SEARCH_SEQ[0] += 1
    tok = "tts%d" % _SEARCH_SEQ[0]
    _SEARCH_CURSORS[tok] = (kw_key, pos)
    _SEARCH_TOKEN_ORDER.append(tok)
    while len(_SEARCH_TOKEN_ORDER) > 256:
        old = _SEARCH_TOKEN_ORDER.pop(0)
        _SEARCH_CURSORS.pop(old, None)
    return tok


def search(keyword, count=20, cursor=None):
    """按关键词搜索 TikTok 短视频，返回 {"items": [...], "cursor": ..., "note": ...}。

    - 通过无头 Edge 打开 https://www.tiktok.com/search?q=... 截获 /api/search/general/full/
      的 data[].item，过滤 isAd 后经 _verify_one 验证直链与封面；
    - 缓存本次关键词的已验证结果与游标偏移，游标续批优先命中缓存（毫秒级），
      缓存耗尽时再拉起一轮浏览器并跨批去重；
    - 失败时固定返回 {"items": [], "cursor": None, "note": "<具体原因>"}。
    """
    try:
        want = max(1, min(int(count or 20), 50))
    except Exception:
        want = 20
    kw = str(keyword or "").strip()
    if not kw:
        return {"items": [], "cursor": None, "note": "搜索关键词为空"}

    notes = []
    t_start = time.time()
    with _LOCK:
        if cursor is not None and str(cursor) in _SEARCH_CURSORS:
            c_kw, start = _SEARCH_CURSORS.pop(str(cursor))
        else:
            if cursor is not None:
                notes.append("搜索游标不存在或已过期，已返回新批次")
            c_kw, start = kw.lower(), 0
        pool = _SEARCH_POOLS.setdefault(c_kw, [])
        avail = max(0, len(pool) - start)
        if avail < want:
            need = want - avail
            if start == 0 and not pool:
                target_new = max(want, min(24, want + 4))
            else:
                target_new = max(need, min(24, need + 4))
            want_raw = max(target_new * 2, 45)
            # 给直链验证预留时间，保证总预算可控（<=35s）
            remaining_budget = max(9.0, min(13.5, 19.5 - (time.time() - t_start)))
            try:
                raws, herr, snote = _harvest_search_raw(kw, want_raw=want_raw, time_budget=remaining_budget)
                if snote and snote not in notes:
                    notes.append(snote)
            except Exception as e:
                raws, herr = [], "搜索采集异常: %r" % (e,)
            known = {it["id"] for it in pool}
            fresh = []
            seen_fresh = set(known)
            for r in raws:
                rid = str(r.get("id") or "")
                if rid and rid not in seen_fresh and not r.get("isAd"):
                    seen_fresh.add(rid)
                    fresh.append(r)
            verified = []
            if fresh:
                try:
                    verified = _verify_batch(fresh, target_new)
                except Exception as e:
                    notes.append("候选直链验证异常: %r" % (e,))
            existing_after = {it["id"] for it in pool}
            for it in verified:
                if it["id"] not in existing_after:
                    pool.append(it)
                    existing_after.add(it["id"])
            avail = max(0, len(pool) - start)
            if not verified and avail < want:
                if herr:
                    notes.append(herr)
                elif raws:
                    notes.append("搜索到 %d 条候选作品，但直链 Range 探测均未通过（出海代理 CDN 可达性异常）" % len(raws))
                else:
                    notes.append("未搜索到候选作品")

        items = pool[start:start + want]
        next_pos = start + len(items)
        next_cursor = _new_search_cursor(c_kw, next_pos) if items else None
        if items and len(items) < want:
            notes.append("本次返回 %d/%d 条可播结果" % (len(items), want))
        res = {"items": items, "cursor": next_cursor}
        if notes:
            res["note"] = "；".join(notes)
        return res
