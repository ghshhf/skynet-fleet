"""快手网页端短视频推荐流采集模块。

为什么不用纯 HTTP POST /rest/v/feed/hot：
实测无浏览器安全上下文时该接口返回 result=2（或无 __NS_hxfalcon 签名时返回
result=400002 验证码挑战）。快手 KWS 安全 SDK 会劫持页面里的 window.fetch，
自动为请求加上 kwfv1 等 Cookie 以及 kww 头 / __NS_hxfalcon 签名参数。

因此本模块链路：
1. 惰性启动一个无头 Edge（--headless=new、非 HeadlessChrome UA、禁用 AutomationControlled、
   独立临时 profile、CREATE_NO_WINDOW），通过 CDP 打开 https://www.kuaishou.com/new-reco 。
2. 在页面上下文执行 window.fetch('/rest/v/feed/hot', ...)（由页面 KWS SDK 自动签名），
   拿到 result=1 的 feeds 与 pcursor，经 CDP 返回精简后的字段。
3. 模块内常驻复用该页面会话与浏览器进程（进程退出 atexit 自动清理），
   用有界游标缓存支持任意 count 与连续翻页。
"""

import atexit
import itertools
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

import websocket

PROXY_REFERER = "https://www.kuaishou.com/"
PROXY_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PAGE_URL = "https://www.kuaishou.com/new-reco"
_TEMP_ROOT = os.path.join(
    os.path.splitdrive(os.path.dirname(os.path.abspath(__file__)))[0] + os.sep, "Temp")
_FEED_PATH = "/rest/v/feed/hot"
_SEARCH_PATH = "/rest/v/search/feed"
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_CREATE_NO_WINDOW = 0x08000000
_CDP_TIMEOUT = 15

# 本地 CDP 查询也强制直连，避免系统代理拦截 127.0.0.1
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_LOCK = threading.RLock()
_WORKER = None
_CURSORS = {}
_CURSOR_ORDER = []
_SEARCH_CURSORS = {}
_SEARCH_CURSOR_ORDER = []
_SEARCH_SEQ = itertools.count(1)
_SEQ = itertools.count(1)


def _find_edge():
    for p in _EDGE_PATHS:
        if os.path.isfile(p):
            return p
    found = shutil.which("msedge")
    if found:
        return found
    raise RuntimeError("kuaishou: 未找到 Microsoft Edge 可执行文件")


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _kill_tree(pid):
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=10,
        )
    except Exception:
        pass


class _EdgeWorker:
    """持有一个无头 Edge 页面及到该页面的 CDP WebSocket 连接。"""

    def __init__(self):
        self.proc = None
        self.ws = None
        self.profile = None
        self._ids = itertools.count(1)
        self._start()

    def _start(self):
        base_dir = os.path.join(_TEMP_ROOT, "ks_feed_profile")
        try:
            os.makedirs(base_dir, exist_ok=True)
            self.profile = tempfile.mkdtemp(prefix="inst_", dir=base_dir)
        except OSError:
            self.profile = tempfile.mkdtemp(prefix="ks_feed_profile_")
        port = _free_port()
        edge = _find_edge()
        cmd = [
            edge,
            "--headless=new",
            "--remote-debugging-port=%d" % port,
            "--remote-allow-origins=*",
            "--user-data-dir=" + self.profile,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--mute-audio",
            "--disable-blink-features=AutomationControlled",
            "--user-agent=" + PROXY_UA,
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        try:
            ws_url = self._wait_target(port)
            self.ws = websocket.create_connection(
                ws_url, timeout=_CDP_TIMEOUT, suppress_origin=True
            )
            self._call("Runtime.enable")
            self._call("Page.enable")
            self._call("Page.navigate", {"url": _PAGE_URL}, timeout=_CDP_TIMEOUT)
            self._wait_kws_ready()
        except Exception:
            self.close()
            raise

    def _wait_target(self, port):
        deadline = time.time() + 15
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    "kuaishou: 无头 Edge 提前退出 code=%s" % self.proc.returncode
                )
            try:
                with _LOCAL_OPENER.open(
                    "http://127.0.0.1:%d/json/list" % port, timeout=2
                ) as r:
                    targets = json.loads(r.read().decode("utf-8", "replace"))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return t["webSocketDebuggerUrl"]
            except Exception as e:
                last_err = e
            time.sleep(0.25)
        raise RuntimeError("kuaishou: 连接无头 Edge CDP 超时: %s" % last_err)

    def _call(self, method, params=None, timeout=_CDP_TIMEOUT):
        if self.ws is None:
            raise RuntimeError("kuaishou: CDP WebSocket 未连接")
        mid = next(self._ids)
        self.ws.send(
            json.dumps({"id": mid, "method": method, "params": params or {}})
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.ws.settimeout(max(0.5, deadline - time.time()))
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(
                        "kuaishou: CDP %s error: %s" % (method, msg["error"])
                    )
                return msg.get("result", {})
        raise RuntimeError("kuaishou: CDP %s 响应超时" % method)

    def _eval_js(self, expr, timeout=_CDP_TIMEOUT):
        res = self._call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "awaitPromise": True,
                "returnByValue": True,
                "timeout": timeout * 1000,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            ed = res["exceptionDetails"]
            desc = (ed.get("exception") or {}).get("description") or ed.get("text")
            raise RuntimeError("kuaishou: 页面 JS 执行异常: %s" % desc)
        return (res.get("result") or {}).get("value")

    def _wait_kws_ready(self):
        deadline = time.time() + 20
        last_state = ""
        while time.time() < deadline:
            try:
                expr = (
                    "JSON.stringify({href: location.href, ck: document.cookie,"
                    " hooked: window.fetch.toString().indexOf('[native code]') === -1})"
                )
                raw = self._eval_js(expr, timeout=5)
                st = json.loads(raw) if raw else {}
                href = st.get("href") or ""
                ck = st.get("ck") or ""
                last_state = "href=%s hooked=%s ck_names=%s" % (
                    href,
                    st.get("hooked"),
                    ",".join(sorted(c.split("=")[0] for c in ck.split("; ") if c)),
                )
                if (
                    "kuaishou.com" in href
                    and st.get("hooked")
                    and "kwfv1=" in ck
                    and "kwssectoken=" in ck
                ):
                    return
            except Exception as e:
                last_state = str(e)
            time.sleep(0.4)
        raise RuntimeError("kuaishou: 页面 KWS 安全 SDK 就绪超时 (%s)" % last_state)

    def fetch_feed_batch(self, pcursor=""):
        """在页面上下文调用被 KWS 劫持的 fetch，返回 {result, pcursor, feeds, ...}"""
        body = {"pcursor": str(pcursor)} if pcursor else {}
        js = """
        (async () => {
            try {
                const r = await fetch(%s, {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'content-type': 'application/json'},
                    body: JSON.stringify(%s)
                });
                const d = await r.json();
                const slim = (d.feeds || []).map(f => {
                    const p = (f && f.photo) || {};
                    const a = (f && f.author) || {};
                    return {
                        type: f && f.type,
                        shareUrl: f && f.shareUrl,
                        author: {name: a.name, userName: a.userName},
                        photo: {
                            id: p.id,
                            photoId: p.photoId,
                            caption: p.caption,
                            duration: p.duration,
                            likeCount: p.likeCount,
                            coverUrl: p.coverUrl,
                            overrideCoverUrl: p.overrideCoverUrl,
                            thumbnailUrl: p.thumbnailUrl,
                            photoUrl: p.photoUrl,
                            shareUrl: p.shareUrl,
                            photoUrls: p.photoUrls,
                            mainMvUrls: p.mainMvUrls
                        }
                    };
                });
                return JSON.stringify({
                    http_status: r.status,
                    result: d.result,
                    error_msg: d.error_msg || d.message || null,
                    data_result: d.data && d.data.result,
                    pcursor: d.pcursor || '',
                    feeds: slim
                });
            } catch (e) {
                return JSON.stringify({js_error: String(e)});
            }
        })()
        """ % (
            json.dumps(_FEED_PATH),
            json.dumps(json.dumps(body)),
        )
        raw = self._eval_js(js, timeout=_CDP_TIMEOUT)
        if not raw:
            raise RuntimeError("kuaishou: 页面 fetch 返回空结果")
        info = json.loads(raw)
        if info.get("js_error"):
            raise RuntimeError("kuaishou /rest/v/feed/hot JS 异常: %s" % info["js_error"])
        if info.get("http_status") != 200:
            raise RuntimeError(
                "kuaishou /rest/v/feed/hot HTTP %s result=%s error_msg=%s"
                % (info.get("http_status"), info.get("result"), info.get("error_msg"))
            )
        if info.get("result") != 1:
            raise RuntimeError(
                "kuaishou /rest/v/feed/hot result=%s error_msg=%s data_result=%s"
                % (info.get("result"), info.get("error_msg"), info.get("data_result"))
            )
        return info

    def search_feed_batch(self, keyword, pcursor="", web_page_area=""):
        """复用页面内主 bundle 导出的 customFetch（内部 axios 实例带 KWS sig4 签名适配器
        与 kww 头注入），调用 /rest/v/search/feed 并返回精简结果。
        直接在 /new-reco 页面上下文执行，不导航、不替换主会话页面。
        """
        body = {
            "keyword": str(keyword),
            "page": "search",
            "webPageArea": str(web_page_area or ""),
            "pcursor": str(pcursor or ""),
        }
        js = r"""
        (async () => {
            try {
                if (!window.__ksMainModPromise) {
                    let urls = Array.from(document.scripts).map(s => s.src)
                        .filter(s => /\/assets\/index-[^/]+\.js$/.test(s));
                    if (!urls.length) {
                        urls = performance.getEntriesByType('resource').map(r => r.name)
                            .filter(s => /\/assets\/index-[^/]+\.js$/.test(s));
                    }
                    if (!urls.length) {
                        return JSON.stringify({js_error: 'main bundle script not found'});
                    }
                    window.__ksMainModPromise = import(urls[0]).catch(e => {
                        window.__ksMainModPromise = null;
                        throw e;
                    });
                }
                const mod = await window.__ksMainModPromise;
                let fn = window.__ksCustomFetch;
                if (typeof fn !== 'function') {
                    if (typeof mod.a === 'function') {
                        fn = mod.a;
                    } else {
                        for (const k of Object.keys(mod)) {
                            const v = mod[k];
                            if (typeof v === 'function') {
                                const s = Function.prototype.toString.call(v);
                                if (s.indexOf('method:') !== -1 && s.indexOf('body:') !== -1
                                    && s.indexOf('credentials:') !== -1 && s.indexOf('.json=') !== -1) {
                                    fn = v;
                                    break;
                                }
                            }
                        }
                    }
                    window.__ksCustomFetch = fn;
                }
                if (typeof fn !== 'function') {
                    return JSON.stringify({js_error: 'customFetch export not found in main bundle'});
                }
                const body = JSON.parse(%s);
                const r = await fn(%s, {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'content-type': 'application/json', 'Accept': 'application/json'},
                    body: body
                });
                const d = await r.json();
                const obj = (d && d.data && typeof d.data === 'object' && d.result === undefined)
                    ? d.data : (d || {});
                const slim = ((obj && obj.feeds) || []).map(f => {
                    const p = (f && f.photo) || {};
                    const a = (f && f.author) || {};
                    return {
                        type: f && f.type,
                        shareUrl: f && f.shareUrl,
                        author: {name: a.name, userName: a.userName},
                        photo: {
                            id: p.id,
                            photoId: p.photoId,
                            caption: p.caption,
                            duration: p.duration,
                            likeCount: p.likeCount,
                            coverUrl: p.coverUrl,
                            overrideCoverUrl: p.overrideCoverUrl,
                            thumbnailUrl: p.thumbnailUrl,
                            photoUrl: p.photoUrl,
                            shareUrl: p.shareUrl,
                            photoUrls: p.photoUrls,
                            mainMvUrls: p.mainMvUrls
                        }
                    };
                });
                return JSON.stringify({
                    http_status: r.status,
                    result: obj && obj.result !== undefined ? obj.result : null,
                    error_msg: (obj && (obj.error_msg || obj.message)) || (d && d.error ? String(d.error) : null),
                    pcursor: (obj && obj.pcursor) || '',
                    webPageArea: (obj && obj.webPageArea) || '',
                    feeds: slim
                });
            } catch (e) {
                return JSON.stringify({js_error: String(e)});
            }
        })()
        """ % (
            json.dumps(json.dumps(body, ensure_ascii=False), ensure_ascii=False),
            json.dumps(_SEARCH_PATH),
        )
        raw = self._eval_js(js, timeout=_CDP_TIMEOUT)
        if not raw:
            raise RuntimeError("kuaishou: 搜索页面 JS 返回空结果")
        info = json.loads(raw)
        if info.get("js_error"):
            raise RuntimeError("kuaishou %s JS 异常: %s" % (_SEARCH_PATH, info["js_error"]))
        if info.get("http_status") != 200:
            raise RuntimeError(
                "kuaishou %s HTTP %s result=%s error_msg=%s"
                % (info.get("http_status"), info.get("result"), info.get("error_msg"))
            )
        return info

    def is_alive(self):
        if self.proc is None or self.proc.poll() is not None or self.ws is None:
            return False
        try:
            href = self._eval_js("location.href", timeout=5) or ""
            return "kuaishou.com" in href
        except Exception:
            return False

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.proc is not None:
            if self.proc.poll() is None:
                _kill_tree(self.proc.pid)
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    pass
            self.proc = None
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None


def _cleanup():
    global _WORKER
    with _LOCK:
        if _WORKER is not None:
            _WORKER.close()
            _WORKER = None
    try:
        base = os.path.join(_TEMP_ROOT, "ks_feed_profile")
        if os.path.isdir(base) and not os.listdir(base):
            os.rmdir(base)
    except Exception:
        pass


atexit.register(_cleanup)


def _ensure_worker(force_new=False):
    global _WORKER
    if _WORKER is not None and (force_new or not _WORKER.is_alive()):
        _WORKER.close()
        _WORKER = None
    if _WORKER is None:
        _WORKER = _EdgeWorker()
    return _WORKER


def _fetch_page(pcursor):
    """拉取一页 feed；失败时最多重建一次浏览器会话，仍失败则抛出带具体原因的异常。"""
    global _WORKER
    last_err = None
    for attempt in range(2):
        try:
            worker = _ensure_worker(force_new=(attempt > 0))
            return worker.fetch_feed_batch(pcursor)
        except Exception as e:
            last_err = e
            if attempt == 0:
                with _LOCK:
                    if _WORKER is not None:
                        _WORKER.close()
                        _WORKER = None
    if isinstance(last_err, Exception):
        raise last_err
    raise RuntimeError("kuaishou /rest/v/feed/hot unknown error")


def _https(url):
    if isinstance(url, str) and url:
        if url.startswith("http://"):
            return "https://" + url[len("http://"):]
        if url.startswith("https://"):
            return url
    return ""


def _pick_video(photo):
    urls = photo.get("photoUrls")
    if isinstance(urls, list):
        for entry in urls:
            u = _https(entry.get("url") if isinstance(entry, dict) else entry)
            if u and ".m3u8" not in u.lower():
                return u
    u = _https(photo.get("photoUrl")) or _https(photo.get("playUrl"))
    if u and ".m3u8" not in u.lower():
        return u
    vals = photo.get("mainMvUrls")
    if isinstance(vals, dict):
        vals = list(vals.values())
    if isinstance(vals, list):
        for entry in vals:
            u = _https(entry.get("url") if isinstance(entry, dict) else entry)
            if u and ".m3u8" not in u.lower() and ".mp4" in u.lower():
                return u
    return ""


def _to_int(val):
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        s = val.strip().replace(",", "")
        mult = 1
        if s.endswith(("w", "W", "万")):
            mult = 10000
            s = s[:-1]
        try:
            return int(float(s) * mult)
        except ValueError:
            return 0
    return 0


def _duration_seconds(photo):
    try:
        d = float(photo.get("duration"))
    except (TypeError, ValueError):
        return 0.0
    if d <= 0:
        return 0.0
    return round(d / 1000.0, 3) if d >= 1000 else round(d, 3)


def _normalize_feed(feed):
    if not isinstance(feed, dict):
        return None
    photo = feed.get("photo")
    if not isinstance(photo, dict):
        photo = feed
    pid = photo.get("id") or photo.get("photoId") or feed.get("photoId")
    if not pid:
        return None
    pid = str(pid)
    video = _pick_video(photo)
    if not video:
        return None

    author = feed.get("author")
    if not isinstance(author, dict):
        author = {}
    author_name = author.get("name") or author.get("userName") or ""
    cover = (
        _https(photo.get("coverUrl"))
        or _https(photo.get("overrideCoverUrl"))
        or _https(photo.get("thumbnailUrl"))
    )
    share_url = photo.get("shareUrl") or feed.get("shareUrl")
    if not isinstance(share_url, str) or not share_url.startswith("http"):
        share_url = "https://www.kuaishou.com/short-video/" + pid
    return {
        "platform": "kuaishou",
        "id": pid,
        "title": str(photo.get("caption") or ""),
        "author": str(author_name),
        "cover": cover,
        "video": video,
        "duration": _duration_seconds(photo),
        "likes": _to_int(photo.get("likeCount")),
        "share_url": share_url,
        "fetched_at": time.time(),
    }


def _save_cursor(pcursor, leftover, no_more):
    token = "ks%d" % next(_SEQ)
    _CURSORS[token] = (pcursor, list(leftover), bool(no_more))
    _CURSOR_ORDER.append(token)
    while len(_CURSOR_ORDER) > 64:
        old = _CURSOR_ORDER.pop(0)
        _CURSORS.pop(old, None)
    return token


def fetch(count=20, cursor=None):
    """抓取快手网页端推荐视频。

    返回 {"items": [...], "cursor": 下一页游标或 None}。
    失败（result != 1 / 请求异常 / 连续 0 条且非自然 no_more）在 items 为空时抛出
    RuntimeError（上层 shorts.py 会捕获记录 err），绝不静默返回空池。
    """
    try:
        count = max(1, int(count or 20))
    except (TypeError, ValueError):
        count = 20

    items = []
    leftover = []
    pcursor = ""
    no_more = False
    note = ""

    with _LOCK:
        if cursor and cursor in _CURSORS:
            pcursor, saved_left, no_more = _CURSORS[cursor]
            leftover = list(saved_left)
        elif cursor and cursor != "no_more":
            pcursor = str(cursor)

        if leftover:
            take = leftover[:count]
            leftover = leftover[len(take):]
            items.extend(take)

        max_pages = min(6, max(1, (count - len(items) + 19) // 20 + 1))
        pages = 0
        empty_streak = 0
        while len(items) < count and not no_more and pages < max_pages:
            pages += 1
            try:
                info = _fetch_page(pcursor)
            except Exception as e:
                note = str(e) or repr(e)
                break

            raw_feeds = info.get("feeds") or []
            pcursor = str(info.get("pcursor") or "")
            if pcursor == "no_more":
                no_more = True

            batch = []
            seen = {it["id"] for it in items}
            seen.update(it["id"] for it in leftover)
            for f in raw_feeds:
                norm = _normalize_feed(f)
                if norm and norm["id"] not in seen:
                    seen.add(norm["id"])
                    batch.append(norm)

            if batch:
                empty_streak = 0
                need = count - len(items)
                items.extend(batch[:need])
                leftover.extend(batch[need:])
            else:
                empty_streak += 1
                note = (
                    "kuaishou /rest/v/feed/hot returned 0 playable items "
                    "(raw_feeds=%d pcursor=%r)" % (len(raw_feeds), pcursor)
                )
                if empty_streak >= 2 or no_more or not raw_feeds:
                    break

    if not items:
        raise RuntimeError(note or "kuaishou: 未能获取到任何可播视频")

    next_cursor = None
    if leftover or not no_more:
        next_cursor = _save_cursor(pcursor, leftover, no_more)
    result = {"items": items[:count], "cursor": next_cursor}
    if note:
        result["note"] = note
    return result

def _fetch_search_page(keyword, pcursor, web_page_area):
    """拉一页搜索结果；CDP/网络层异常时最多重建一次浏览器会话，业务 result 错误交由上层重试。"""
    global _WORKER
    last_err = None
    for attempt in range(2):
        try:
            worker = _ensure_worker(force_new=(attempt > 0))
            return worker.search_feed_batch(keyword, pcursor, web_page_area)
        except Exception as e:
            last_err = e
            if attempt == 0:
                with _LOCK:
                    if _WORKER is not None:
                        _WORKER.close()
                        _WORKER = None
    raise last_err or RuntimeError("kuaishou /rest/v/search/feed unknown error")


def _save_search_cursor(pcursor, leftover, no_more, keyword, web_page_area):
    token = "kss%d" % next(_SEARCH_SEQ)
    _SEARCH_CURSORS[token] = (
        pcursor, list(leftover), bool(no_more), str(keyword), str(web_page_area or "")
    )
    _SEARCH_CURSOR_ORDER.append(token)
    while len(_SEARCH_CURSOR_ORDER) > 64:
        old = _SEARCH_CURSOR_ORDER.pop(0)
        _SEARCH_CURSORS.pop(old, None)
    return token


def search(keyword, count=20, cursor=None):
    """搜索快手网页端视频。

    返回 {"items": [...], "cursor": 下一页游标或 None}。
    失败（HTTP 非 200 / result 非 1 风控或签名失败 / 连续 0 条可播视频）导致 items 为空时，
    抛出带具体 result / error_msg 的 RuntimeError。
    """
    keyword = str(keyword or "").strip()
    if not keyword:
        raise RuntimeError("kuaishou search: keyword 不能为空")
    try:
        count = max(1, int(count or 20))
    except (TypeError, ValueError):
        count = 20

    items = []
    leftover = []
    pcursor = ""
    web_page_area = ""
    no_more = False
    note = ""

    with _LOCK:
        if cursor and cursor in _SEARCH_CURSORS:
            pcursor, saved_left, no_more, _kw, web_page_area = _SEARCH_CURSORS[cursor]
            leftover = list(saved_left)
        elif cursor and cursor != "no_more":
            pcursor = str(cursor)

        if leftover:
            take = leftover[:count]
            leftover = leftover[len(take):]
            items.extend(take)

        max_pages = min(4, max(1, (count - len(items) + 19) // 20 + 1))
        pages = 0
        empty_streak = 0
        while len(items) < count and not no_more and pages < max_pages:
            pages += 1
            info = None
            last_err = ""
            for attempt in range(3):
                try:
                    cand = _fetch_search_page(keyword, pcursor, web_page_area)
                except Exception as e:
                    last_err = str(e) or repr(e)
                    time.sleep(1.0)
                    continue
                rc = cand.get("result")
                if rc == 1:
                    info = cand
                    break
                last_err = (
                    "kuaishou %s HTTP %s result=%s error_msg=%s keyword=%r pcursor=%r"
                    % (
                        _SEARCH_PATH,
                        cand.get("http_status"),
                        rc,
                        cand.get("error_msg"),
                        keyword,
                        pcursor,
                    )
                )
                # 冷启动首次或触发风控 result=2 时短暂退避后重试
                time.sleep(1.2 + 0.8 * attempt)

            if info is None:
                note = last_err or "kuaishou search unknown error"
                break

            raw_feeds = info.get("feeds") or []
            new_pcursor = str(info.get("pcursor") or "")
            web_page_area = str(info.get("webPageArea") or web_page_area or "")
            if not new_pcursor or new_pcursor == "no_more" or (pcursor and new_pcursor == pcursor):
                no_more = True
            pcursor = new_pcursor

            batch = []
            seen = {it["id"] for it in items}
            seen.update(it["id"] for it in leftover)
            for f in raw_feeds:
                norm = _normalize_feed(f)
                if norm and norm["id"] not in seen:
                    seen.add(norm["id"])
                    batch.append(norm)

            if batch:
                empty_streak = 0
                need = count - len(items)
                items.extend(batch[:need])
                leftover.extend(batch[need:])
            else:
                empty_streak += 1
                note = (
                    "kuaishou %s returned 0 playable items "
                    "(result=%s error_msg=%s raw_feeds=%d keyword=%r pcursor=%r)"
                    % (
                        _SEARCH_PATH,
                        info.get("result"),
                        info.get("error_msg"),
                        len(raw_feeds),
                        keyword,
                        pcursor,
                    )
                )
                if empty_streak >= 2 or no_more or not raw_feeds:
                    break

            if len(items) < count and not no_more and pages < max_pages:
                time.sleep(0.6)

    if not items:
        raise RuntimeError(note or "kuaishou: 搜索未能获取到任何可播视频")

    next_cursor = None
    if leftover or not no_more:
        next_cursor = _save_search_cursor(pcursor, leftover, no_more, keyword, web_page_area)
    result = {"items": items[:count], "cursor": next_cursor}
    if note:
        result["note"] = note
    return result
