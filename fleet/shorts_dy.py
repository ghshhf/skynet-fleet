# -*- coding: utf-8 -*-
"""抖音网页端短视频推荐流采集（走网页端接口，不走 App X-Gorgon 接口）。

链路（全部实测验证）：
1. 惰性启动无头 Edge（--headless=new，直连 --no-proxy-server，非 HeadlessChrome 的 UA，
   --disable-blink-features=AutomationControlled，临时 profile 放 E:\\Temp\\dy_feed_profile），
   通过 CDP（websocket-client）打开 https://www.douyin.com/ 让网页自己的 JS 完成
   __ac_nonce -> __ac_signature 挑战并加载 webmssdk（window.byted_acrawler）。
2. 页面同源上下文内调用 window.byted_acrawler.frontierSign({url}) 取得 X-Bogus 签名，
   再 fetch 网页端推荐接口 https://www.douyin.com/aweme/v1/web/tab/feed/
   （credentials: include，自动携带浏览器全部 Cookie），可并行多批、返回 status_code=0。
3. 作品直链优先取 play_addr.url_list 中 /aweme/v1/play/ 条目（playwm 替换为 play 去水印），
   回退 https://www.douyin.com/aweme/v1/play/?video_id=<video_id>&aid=6383。
   实测带 Referer=https://www.douyin.com/ 与 PROXY_UA 请求返回 200/206 video/mp4（ftyp 头），
   302 跳转后的 CDN 域名（*.douyinvod.com）也在 shorts.py 流代理白名单内。
   注：play_addr 中 *-web-prime.douyinvod.com/video/tos/... 部分条目实测直连会 403，
   因此本模块优先选 /aweme/v1/play/ 跳转链，并在入池前逐条实测 Range 前 32 字节确保可播。

长驻无头浏览器由锁串行管理、异常自愈重启、atexit 与 Windows Job Object 兜底清理进程树。
"""

import atexit
import collections
import concurrent.futures
import ctypes
import ctypes.wintypes
import itertools
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import websocket

try:
    from fleet import net
except Exception:  # 允许脱离包直接运行测试
    net = None

PROXY_REFERER = "https://www.douyin.com/"
PROXY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_HOME_URL = "https://www.douyin.com/"
_PROFILE_BASE = r"E:\Temp\dy_feed_profile"
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_MAX_CDP_TIMEOUT = 20
_VERIFY_TIMEOUT = 8
_RECENT_MAX = 1500
_BUFFER_TTL = 20 * 60  # 缓冲池内已验证条目最长保留 20 分钟

_LOCK = threading.RLock()
_SESSION = None
_BUFFER = collections.deque()          # [(normalized_item, alt_video_url, buffered_ts)]
_BUFFER_IDS = set()
_RECENT_SERVED = collections.OrderedDict()  # aweme_id -> ts
_SEQ = itertools.count(1)
_REFRESH_SEQ = itertools.count(1)
_BG_WATCHDOG_STARTED = False

_INIT_SCRIPT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    "window.__dy_injected = true;"
)

# 页面上下文内签名并并行请求 tab/feed，只回传裁剪后的字段，避免超大 CDP 消息。
_FETCH_FEED_JS = r"""
(async function(spec) {
    var batches = spec.batches || 6;
    var startIdx = spec.start_index || 1;
    var reqs = [];
    for (var k = 0; k < batches; k++) {
        reqs.push((function(idx, pull) {
            var params = [
                'device_platform=webapp', 'aid=6383', 'channel=channel_pc_web',
                'count=20', 'refresh_index=' + idx, 'pull_type=' + pull,
                'os_name=windows', 'pc_client_type=1'
            ];
            var base = location.origin + '/aweme/v1/web/tab/feed/?' + params.join('&');
            var sig = window.byted_acrawler.frontierSign({url: base});
            if (!sig || !sig['X-Bogus']) return Promise.resolve({code: -1, list: []});
            var url = base + '&X-Bogus=' + encodeURIComponent(sig['X-Bogus']);
            return fetch(url, {credentials: 'include', headers: {'Accept': 'application/json'}})
                .then(function(r) { return r.text(); })
                .then(function(txt) {
                    if (txt === 'blocked' || txt[0] !== '{') return {code: -2, list: []};
                    var j = JSON.parse(txt);
                    var l = j.aweme_list || [];
                    var trimmed = [];
                    for (var i = 0; i < l.length; i++) {
                        var a = l[i];
                        if (!a || !a.video || !a.video.play_addr) continue;
                        var pa = a.video.play_addr.url_list || [];
                        var cov = (a.video.cover && a.video.cover.url_list) || [];
                        var ocov = (a.video.origin_cover && a.video.origin_cover.url_list) || [];
                        trimmed.push({
                            id: String(a.aweme_id || ''),
                            type: a.aweme_type,
                            has_images: !!(a.images && a.images.length),
                            desc: a.desc || '',
                            author: (a.author && a.author.nickname) || '',
                            dur: a.video.duration || a.duration || 0,
                            digg: (a.statistics && a.statistics.digg_count) || 0,
                            cover: cov[0] || ocov[0] || '',
                            urls: pa,
                            vuri: a.video.play_addr.uri || a.video.uri || ''
                        });
                    }
                    return {code: j.status_code, has_more: j.has_more, list: trimmed};
                })
                .catch(function(e) { return {code: -3, list: []}; });
        })(startIdx + k, (k === 0 && startIdx <= 1) ? 0 : 2));
    }
    var bs = await Promise.all(reqs);
    var hasMore = 0;
    for (var i = 0; i < bs.length; i++) {
        if (bs[i].has_more) { hasMore = 1; break; }
    }
    return JSON.stringify({has_more: hasMore, batches: bs});
})(__SPEC__)
"""


def _direct_opener():
    if net is not None:
        return None
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url, timeout=2):
    if net is not None:
        with net.urlopen(url, timeout=timeout, proxy="direct") as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    with _direct_opener().open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _probe_video(url, timeout=_VERIFY_TIMEOUT):
    """直连实测视频 URL：带 Referer/UA/Range，返回 (ok, detail)。"""
    headers = {
        "User-Agent": PROXY_UA,
        "Referer": PROXY_REFERER,
        "Range": "bytes=0-1023",
        "Accept": "*/*",
    }
    try:
        if net is not None:
            resp = net.urlopen(url, headers=headers, timeout=timeout, proxy="direct")
        else:
            req = urllib.request.Request(url, headers=headers, method="GET")
            resp = _direct_opener().open(req, timeout=timeout)
        try:
            head = resp.read(32)
            st = getattr(resp, "status", None) or resp.getcode()
            ct = resp.headers.get("Content-Type") or ""
            ok = st in (200, 206) and b"ftyp" in head[:16]
            return ok, "HTTP %s %s" % (st, ct)
        finally:
            resp.close()
    except Exception as e:
        code = getattr(e, "code", None)
        return False, str(code or type(e).__name__)


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _find_edge():
    for p in _EDGE_PATHS:
        if os.path.isfile(p):
            return p
    found = shutil.which("msedge")
    if found and os.path.isfile(found):
        return found
    raise RuntimeError("未找到本机 Edge 浏览器 (msedge.exe)")


def _kill_tree(proc):
    """只清理我们自己 Popen 的 Edge 进程树，绝不动用户已有 Edge。"""
    if proc is None:
        return
    pid = proc.pid
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=8, creationflags=flags,
        )
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


# Windows Job Object：Python 进程无论正常退出还是被强杀，内核都会回收整棵 Edge 进程树。
_JOB_HANDLE = None
_JOB_KEEPALIVE = None


def _assign_kill_on_close_job(proc):
    global _JOB_HANDLE, _JOB_KEEPALIVE
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        if _JOB_HANDLE is None:
            h = kernel32.CreateJobObjectW(None, None)
            if not h:
                return

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.wintypes.DWORD),
                    ("SchedulingClass", ctypes.wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                h, 9, ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                kernel32.CloseHandle(h)
                return
            _JOB_HANDLE = h
            _JOB_KEEPALIVE = (JOBOBJECT_EXTENDED_LIMIT_INFORMATION, info)
        handle = kernel32.OpenProcess(0x0100 | 0x0001, False, proc.pid)  # SET_QUOTA | TERMINATE
        if handle:
            try:
                kernel32.AssignProcessToJobObject(_JOB_HANDLE, handle)
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass


class _CDP:
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(
            ws_url, timeout=15, suppress_origin=True, max_size=64 * 1024 * 1024)
        self.mid = 0

    def call(self, method, params=None, timeout=_MAX_CDP_TIMEOUT):
        self.mid += 1
        mid = self.mid
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("CDP error: %s" % str(msg["error"])[:160])
                return msg.get("result") or {}

    def eval_js(self, expr, timeout=_MAX_CDP_TIMEOUT):
        r = self.call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": True,
        }, timeout=timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError("页面 JS 异常: %s" % str(r["exceptionDetails"])[:180])
        res = r.get("result") or {}
        return res.get("value")


class _EdgeSession:
    def __init__(self):
        self.proc = None
        self.cdp = None
        self.profile_dir = None
        self.port = None
        self.refresh_idx = 0
        self._closed = False

    def start(self):
        edge = _find_edge()
        os.makedirs(_PROFILE_BASE, exist_ok=True)
        seq = next(_SEQ)
        self.profile_dir = os.path.join(
            _PROFILE_BASE, "inst_%d_%d" % (os.getpid(), seq))
        os.makedirs(self.profile_dir, exist_ok=True)
        self.port = _free_port()
        args = [
            edge,
            "--headless=new",
            "--disable-gpu",
            "--mute-audio",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-proxy-server",  # 国内抖音强制直连，避免海外代理触发风控
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--user-agent=" + PROXY_UA,
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=" + self.profile_dir,
            "--window-size=1280,900",
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            args,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        _assign_kill_on_close_job(self.proc)

        ws_url = None
        deadline = time.time() + 12
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("Edge 提前退出 code=%s" % self.proc.returncode)
            try:
                tabs = _http_json("http://127.0.0.1:%d/json/list" % self.port, timeout=2)
                pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ws_url:
            raise RuntimeError("Edge CDP 端口连接超时")

        self.cdp = _CDP(ws_url)
        self.cdp.call("Page.enable")
        self.cdp.call("Runtime.enable")
        self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _INIT_SCRIPT})
        self.cdp.call("Network.setUserAgentOverride", {"userAgent": PROXY_UA})
        self.cdp.call("Page.navigate", {"url": _HOME_URL})

        ready_deadline = time.time() + 20
        while time.time() < ready_deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("Edge 页面加载过程中退出")
            try:
                ok = self.cdp.eval_js(
                    "!!(window.byted_acrawler && window.byted_acrawler.frontierSign)",
                    timeout=5)
                if ok is True:
                    return self
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError("页面 webmssdk (byted_acrawler) 20s 内未就绪")

    def alive(self):
        return (not self._closed and self.proc is not None
                and self.proc.poll() is None and self.cdp is not None)

    def fetch_feed(self, batches=6):
        if not self.alive():
            raise RuntimeError("无头会话不可用")
        self.refresh_idx += batches
        spec = json.dumps({"batches": batches, "start_index": self.refresh_idx})
        expr = _FETCH_FEED_JS.replace("__SPEC__", spec)
        raw = self.cdp.eval_js(expr, timeout=_MAX_CDP_TIMEOUT)
        if not isinstance(raw, str):
            raise RuntimeError("feed 返回非字符串")
        data = json.loads(raw)
        return data

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.cdp is not None:
            try:
                self.cdp.ws.close()
            except Exception:
                pass
            self.cdp = None
        _kill_tree(self.proc)
        self.proc = None
        if self.profile_dir:
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception:
                pass


def _close_session_locked():
    global _SESSION
    s = _SESSION
    _SESSION = None
    if s is not None:
        try:
            s.close()
        except Exception:
            pass


def _get_session_locked(force_new=False):
    global _SESSION, _BG_WATCHDOG_STARTED
    if force_new:
        _close_session_locked()
    if _SESSION is not None and _SESSION.alive():
        return _SESSION
    _close_session_locked()
    last_err = None
    for attempt in range(2):
        s = _EdgeSession()
        try:
            s.start()
            _SESSION = s
            break
        except Exception as e:
            last_err = e
            s.close()
    if _SESSION is None:
        raise RuntimeError("无头 Edge 启动失败: %s" % last_err)

    if not _BG_WATCHDOG_STARTED:
        _BG_WATCHDOG_STARTED = True

        def _watchdog():
            while True:
                time.sleep(30)
                with _LOCK:
                    s = _SESSION
                    if s is not None and s.proc is not None and s.proc.poll() is not None:
                        _close_session_locked()

        t = threading.Thread(target=_watchdog, daemon=True, name="shorts-dy-watchdog")
        t.start()
    return _SESSION


def _cleanup_all():
    with _LOCK:
        _close_session_locked()


def close():
    """显式关闭后台无头浏览器并清理临时 profile（进程退出时也会自动调用）。"""
    _cleanup_all()


atexit.register(_cleanup_all)


def _normalize_candidate(raw):
    """把网页端 aweme 字段转成契约 dict，并附带一个回退直链用于验证。"""
    if not isinstance(raw, dict):
        return None
    aid = str(raw.get("id") or "").strip()
    if not aid:
        return None
    aweme_type = raw.get("type")
    if aweme_type in (2, 68):
        return None
    urls = raw.get("urls") or []
    if raw.get("has_images") and not urls:
        return None
    urls = [u for u in urls if isinstance(u, str) and u.startswith("http")]

    api_urls = [u for u in urls if "/aweme/v1/play" in u]
    play_urls = []
    for u in api_urls:
        play_urls.append(u.replace("playwm", "play"))
    # 非 play API 的普通 CDN 直链也作为次选（排除实测易 403 的 web-prime 主机）
    for u in urls:
        if "/aweme/v1/play" in u:
            continue
        if "web-prime" in u:
            continue
        play_urls.append(u.replace("playwm", "play"))
    vuri = str(raw.get("vuri") or "").strip()
    if vuri:
        play_urls.append(
            "https://www.douyin.com/aweme/v1/play/?video_id="
            + urllib.parse.quote(vuri) + "&aid=6383")
    # 去重保持顺序
    seen_u = set()
    cands = []
    for u in play_urls:
        if u.startswith("http://"):
            u = "https://" + u[len("http://"):]
        if u not in seen_u:
            seen_u.add(u)
            cands.append(u)
    if not cands:
        return None

    try:
        dur_ms = float(raw.get("dur") or 0)
    except (TypeError, ValueError):
        dur_ms = 0.0
    duration = round(dur_ms / 1000.0, 3) if dur_ms > 0 else 0.0
    try:
        likes = int(raw.get("digg") or 0)
    except (TypeError, ValueError):
        likes = 0
    cover = str(raw.get("cover") or "")
    if cover.startswith("http://"):
        cover = "https://" + cover[len("http://"):]

    item = {
        "platform": "douyin",
        "id": aid,
        "title": str(raw.get("desc") or ""),
        "author": str(raw.get("author") or ""),
        "cover": cover,
        "video": cands[0],
        "duration": duration,
        "likes": likes,
        "share_url": "https://www.douyin.com/video/%s" % aid,
        "fetched_at": time.time(),
    }
    alts = cands[1:3]
    return item, alts


def _verify_one(entry):
    item, alts = entry
    ok, detail = _probe_video(item["video"])
    if ok:
        return entry
    for alt in alts:
        ok2, detail2 = _probe_video(alt)
        if ok2:
            item["video"] = alt
            return entry
    return None


def _buffer_unseen_ids_locked():
    return set(_BUFFER_IDS) | set(_RECENT_SERVED.keys())


def _top_up_locked(want):
    """抓取并实测验证新批次，把可播条目补进 _BUFFER，直到满足本次 want。"""
    added_total = 0
    saw_has_more = False
    summaries = []
    for round_i in range(2):
        # 只有会话本身坏死（无 ok 批次）时才重启浏览器，避免无意义冷启动
        session = _get_session_locked(force_new=(round_i == 1 and _SESSION is not None and not _SESSION.alive()))
        lack = max(want - len(_BUFFER), 1)
        batches = max(5, min(10, (max(lack, 15) // 5) + 4))
        data = session.fetch_feed(batches=batches)
        batches_res = data.get("batches") or []
        if data.get("has_more"):
            saw_has_more = True
        # 第一轮严格避开近期已下发条目；若仍凑不齐 want，第二轮只保证本批内不重复
        excluded = (_BUFFER_IDS | set(_RECENT_SERVED.keys())) if round_i == 0 else set(_BUFFER_IDS)
        candidates = []
        ok_batches = 0
        raw_total = 0
        for b in batches_res:
            if b.get("code") == 0:
                ok_batches += 1
            for raw in b.get("list") or []:
                raw_total += 1
                norm = _normalize_candidate(raw)
                if not norm:
                    continue
                it, _alts = norm
                if it["id"] in excluded:
                    continue
                excluded.add(it["id"])
                candidates.append(norm)
        summaries.append("r%d ok=%d/%d raw=%d cand=%d" % (
            round_i, ok_batches, len(batches_res), raw_total, len(candidates)))

        if candidates:
            workers = min(12, max(4, len(candidates)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                verified = list(ex.map(_verify_one, candidates))
            now = time.time()
            for entry in verified:
                if entry is None:
                    continue
                it = entry[0]
                if it["id"] in _BUFFER_IDS:
                    continue
                _BUFFER.append((it, entry[1], now))
                _BUFFER_IDS.add(it["id"])
                added_total += 1
        if len(_BUFFER) >= want:
            break
        if ok_batches == 0 and round_i == 0:
            # 页面 Cookie / 风控失效，重启一次干净会话再试一轮
            _close_session_locked()
            try:
                _get_session_locked(force_new=True)
            except Exception:
                break
    # 清理超龄缓冲
    now = time.time()
    while _BUFFER:
        _it, _alts, ts = _BUFFER[0]
        if now - ts <= _BUFFER_TTL:
            break
        old = _BUFFER.popleft()
        _BUFFER_IDS.discard(old[0]["id"])
    return added_total, saw_has_more, " | ".join(summaries)


def fetch(count=20, cursor=None):
    """抓取抖音网页端推荐流。

    返回 {"items": [item, ...], "cursor": <下一页游标或 None>, "note": str}。
    首次调用会惰性冷启动无头 Edge 并实测验证直链可播（约 8~15 秒），
    之后从已验证内存池秒回，池内不足时再向网页端 tab/feed 接口补新批。
    cursor 传上次返回的游标即可继续取下一批未重复作品。
    """
    global _RECENT_SERVED
    try:
        want = int(count or 20)
    except (TypeError, ValueError):
        want = 20
    want = max(1, min(want, 100))

    with _LOCK:
        note_parts = []
        has_more = True
        try:
            # 按需补货：缓冲不足以满足本次 count 时才向网页端拉新批
            if len(_BUFFER) < want:
                added, hm, summary = _top_up_locked(want)
                has_more = bool(hm) or bool(_BUFFER)
                note_parts.append("web tab/feed topup added=%d (%s)" % (added, summary))
            else:
                note_parts.append("web tab/feed 命中已验证内存池 (%d 条待命)" % len(_BUFFER))
        except Exception as e:
            # 异常自愈：关掉可能坏死的会话，下次调用重新冷启动
            _close_session_locked()
            note_parts.append("topup 异常: %s: %s" % (type(e).__name__, str(e)[:140]))

        out = []
        while _BUFFER and len(out) < want:
            entry = _BUFFER.popleft()
            it = entry[0]
            _BUFFER_IDS.discard(it["id"])
            _RECENT_SERVED[it["id"]] = time.time()
            while len(_RECENT_SERVED) > _RECENT_MAX:
                _RECENT_SERVED.popitem(last=False)
            out.append(dict(it))

        next_cursor = None
        if out and (has_more or _BUFFER):
            next_cursor = "dy-web-%d" % next(_SEQ)
        note_parts.append("cursor=%r 返回=%d 余池=%d" % (cursor, len(out), len(_BUFFER)))
        return {
            "items": out,
            "cursor": next_cursor,
            "note": "; ".join(note_parts),
        }


if __name__ == "__main__":
    import sys
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    t0 = time.time()
    r = fetch(n)
    print("elapsed=%.2fs count=%d cursor=%s" % (time.time() - t0, len(r["items"]), r["cursor"]))
    print(r["note"])
    for it in r["items"][:3]:
        print(it["id"], it["duration"], it["likes"], it["author"], it["video"][:100])
    _cleanup_all()
