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
import base64
import collections
import concurrent.futures
import ctypes
import ctypes.wintypes
import html
import http.cookiejar
import itertools
import json
import os
import re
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
_PROFILE_BASE = os.path.join(
    os.path.splitdrive(os.path.dirname(os.path.abspath(__file__)))[0] + os.sep,
    "Temp", "dy_feed_profile")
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
_SEARCH_CURSORS = {}                  # 不透明搜索游标 -> 分页状态
_SEARCH_SEEN = {}                     # keyword -> OrderedDict(近期已下发 aweme_id -> ts)
_SEARCH_SEEN_MAX = 600
_SEARCH_MAX_PAGES = 3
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


_SEARCH_DY_JS = r"""
(async function(spec) {
    var kw = spec.keyword || '';
    var count = spec.count || 10;
    var offset = spec.offset || 0;
    var mode = spec.mode || 'general';
    var path = mode === 'item' ? '/aweme/v1/web/search/item/' : '/aweme/v1/web/general/search/single/';
    var channel = mode === 'item' ? 'aweme_video_web' : 'aweme_general';
    var params = [
        'device_platform=webapp', 'aid=6383', 'channel=channel_pc_web',
        'version_code=170400', 'version_name=17.4.0', 'pc_client_type=1',
        'os_name=windows',
        'keyword=' + encodeURIComponent(kw),
        'search_channel=' + channel,
        'count=' + count, 'offset=' + offset
    ];
    var base = location.origin + path + '?' + params.join('&');
    try {
        var sig = window.byted_acrawler.frontierSign({url: base});
        if (!sig || !sig['X-Bogus']) {
            return JSON.stringify({code: -1, msg: 'frontierSign 未返回 X-Bogus', list: []});
        }
        var url = base + '&X-Bogus=' + encodeURIComponent(sig['X-Bogus']);
        var ctrl = new AbortController();
        var timer = setTimeout(function() { ctrl.abort(); }, 7000);
        var resp;
        try {
            resp = await fetch(url, {
                credentials: 'include',
                headers: {'Accept': 'application/json'},
                signal: ctrl.signal
            });
        } finally {
            clearTimeout(timer);
        }
        var txt = await resp.text();
        if (txt === 'blocked' || !txt || txt[0] !== '{') {
            return JSON.stringify({
                code: -2,
                msg: 'HTTP ' + resp.status + ' 非JSON/被拦截: ' + txt.slice(0, 80),
                list: []
            });
        }
        var j = JSON.parse(txt);
        var rawList = [];
        if (Array.isArray(j.aweme_list)) {
            rawList = j.aweme_list;
        }
        if (!rawList.length && Array.isArray(j.data)) {
            for (var di = 0; di < j.data.length; di++) {
                var d = j.data[di];
                if (d && d.aweme_info) rawList.push(d.aweme_info);
            }
        }
        var trimmed = [];
        for (var i = 0; i < rawList.length; i++) {
            var a = rawList[i];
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
        return JSON.stringify({
            code: j.status_code,
            msg: j.status_msg || '',
            has_more: (j.has_more === 1 || j.has_more === true) ? 1 : 0,
            raw_count: rawList.length,
            list: trimmed
        });
    } catch (e) {
        return JSON.stringify({code: -3, msg: 'JS异常: ' + String(e), list: []});
    }
})(__SPEC__)
"""

# 官方搜索接口要求登录（实测未登录恒返回 status_code=2483「请先登录，再继续搜索吧」）时的
# 免登录关键词发现链路：360 搜索精准命中结果拿种子 aweme_id -> amemv 免 Cookie 详情补齐直链字段，
# 并以种子为起点调网页端 aweme/related（frontierSign 签名）滚雪球扩展同主题视频。
_SEARCH_RELATED_JS = r"""
(async function(spec) {
    try {
        var params = [
            'device_platform=webapp', 'aid=6383', 'channel=channel_pc_web',
            'pc_client_type=1', 'version_code=190500', 'version_name=19.5.0',
            'aweme_id=' + encodeURIComponent(spec.vid), 'count=' + (spec.count || 20)
        ];
        var base = location.origin + '/aweme/v1/web/aweme/related/?' + params.join('&');
        var sig = window.byted_acrawler.frontierSign({url: base});
        if (!sig || !sig['X-Bogus']) {
            return JSON.stringify({code: -1, msg: 'frontierSign 未返回 X-Bogus', list: []});
        }
        var full = base + '&X-Bogus=' + encodeURIComponent(sig['X-Bogus']);
        var ctrl = new AbortController();
        var timer = setTimeout(function() { ctrl.abort(); }, 8000);
        try {
            var resp = await fetch(full, {
                credentials: 'include',
                headers: {'Accept': 'application/json'},
                signal: ctrl.signal
            });
            var txt = await resp.text();
            if (!txt || txt.charAt(0) !== '{') {
                return JSON.stringify({code: -2, msg: 'HTTP ' + resp.status + ' 非JSON/被拦截', list: []});
            }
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
            return JSON.stringify({code: j.status_code, msg: j.status_msg || '', list: trimmed});
        } finally {
            clearTimeout(timer);
        }
    } catch (e) {
        return JSON.stringify({code: -3, msg: 'JS异常: ' + String(e), list: []});
    }
})(__SPEC__)
"""


# 多路种子并发取详情（网页端 frontierSign 签名 /aweme/v1/web/aweme/detail/，替代间歇 444 的 amemv），
# 同一 JS 内并发取 /aweme/v1/web/search/sug/ 相关搜索词（免登录可用，带 ≤4s AbortController 超时）。
_SEARCH_SEED_DETAIL_JS = r"""
(async function(spec) {
    var kw = spec.keyword || '';
    var ids = spec.ids || [];
    function trimAweme(a) {
        var pa = (a.video && a.video.play_addr && a.video.play_addr.url_list) || [];
        var cov = (a.video && a.video.cover && a.video.cover.url_list) || [];
        var ocov = (a.video && a.video.origin_cover && a.video.origin_cover.url_list) || [];
        return {
            id: String(a.aweme_id || ''),
            type: a.aweme_type,
            has_images: !!(a.images && a.images.length),
            desc: a.desc || '',
            author: (a.author && a.author.nickname) || '',
            dur: a.video.duration || a.duration || 0,
            digg: (a.statistics && a.statistics.digg_count) || 0,
            cover: cov[0] || ocov[0] || '',
            urls: pa,
            vuri: (a.video.play_addr && a.video.play_addr.uri) || a.video.uri || ''
        };
    }
    async function signedGet(path) {
        var base = location.origin + path;
        var sig = window.byted_acrawler.frontierSign({url: base});
        if (!sig || !sig['X-Bogus']) throw new Error('no X-Bogus');
        var full = base + '&X-Bogus=' + encodeURIComponent(sig['X-Bogus']);
        var ctrl = new AbortController();
        var timer = setTimeout(function() { ctrl.abort(); }, 5000);
        try {
            var r = await fetch(full, {
                credentials: 'include',
                headers: {'Accept': 'application/json'},
                signal: ctrl.signal
            });
            var txt = await r.text();
            if (!txt || txt.charAt(0) !== '{') throw new Error('HTTP ' + r.status);
            return JSON.parse(txt);
        } finally {
            clearTimeout(timer);
        }
    }
    var sugP = (async function() {
        try {
            var j = await signedGet('/aweme/v1/web/search/sug/?device_platform=webapp&aid=6383&keyword=' + encodeURIComponent(kw));
            var words = [];
            var sl = j.sug_list || [];
            for (var i = 0; i < sl.length; i++) {
                var c = sl[i] && sl[i].content ? String(sl[i].content).trim() : '';
                if (c && c.length <= 16 && words.indexOf(c) < 0) words.push(c);
            }
            return {code: j.status_code, words: words};
        } catch (e) {
            return {code: -3, words: []};
        }
    })();
    var details = [];
    var next = 0;
    async function worker() {
        while (next < ids.length) {
            var idx = next++;
            try {
                var j = await signedGet('/aweme/v1/web/aweme/detail/?device_platform=webapp&aid=6383&aweme_id=' + encodeURIComponent(ids[idx]));
                if (j.status_code === 0 && j.aweme_detail) {
                    var a = j.aweme_detail;
                    if (a.video && a.video.play_addr) details.push(trimAweme(a));
                }
            } catch (e) {}
        }
    }
    var ws = [];
    for (var w = 0; w < 8; w++) ws.push(worker());
    var sr = await Promise.all([sugP, Promise.all(ws)]);
    return JSON.stringify({
        sug_code: sr[0].code,
        words: sr[0].words,
        details: details,
        detail_total: ids.length
    });
})(__SPEC__)
"""

# 一次 CDP 往返并发请求多个种子的 aweme/related（每个请求独立 ≤6s AbortController 超时）。
_SEARCH_MULTI_RELATED_JS = r"""
(async function(spec) {
    var vids = spec.vids || [];
    async function one(vid) {
        try {
            var params = [
                'device_platform=webapp', 'aid=6383', 'channel=channel_pc_web',
                'pc_client_type=1', 'version_code=190500', 'version_name=19.5.0',
                'aweme_id=' + encodeURIComponent(vid), 'count=' + (spec.count || 20)
            ];
            var base = location.origin + '/aweme/v1/web/aweme/related/?' + params.join('&');
            var sig = window.byted_acrawler.frontierSign({url: base});
            if (!sig || !sig['X-Bogus']) return {vid: vid, code: -1, msg: 'no X-Bogus', list: []};
            var full = base + '&X-Bogus=' + encodeURIComponent(sig['X-Bogus']);
            var ctrl = new AbortController();
            var timer = setTimeout(function() { ctrl.abort(); }, 6000);
            try {
                var resp = await fetch(full, {
                    credentials: 'include',
                    headers: {'Accept': 'application/json'},
                    signal: ctrl.signal
                });
                var txt = await resp.text();
                if (!txt || txt.charAt(0) !== '{') {
                    return {vid: vid, code: -2, msg: 'HTTP ' + resp.status, list: []};
                }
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
                return {vid: vid, code: j.status_code, msg: j.status_msg || '', list: trimmed};
            } finally {
                clearTimeout(timer);
            }
        } catch (e) {
            return {vid: vid, code: -3, msg: String(e).slice(0, 60), list: []};
        }
    }
    var res = await Promise.all(vids.map(one));
    return JSON.stringify(res);
})(__SPEC__)
"""

_MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


def _search_http_text(url, timeout=8, ua=PROXY_UA):
    if net is not None:
        with net.urlopen(url, headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9"},
                         timeout=timeout, proxy="direct") as r:
            return r.read().decode("utf-8", "replace")
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with _direct_opener().open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _search_text_variants(txt):
    """生成 HTML 反转义 + 反斜杠斜杠还原 + 多重百分号解码后的文本变体，覆盖嵌套跳转链接。"""
    out = []
    t0 = html.unescape(txt or '').replace('\\/', '/')
    t0 = re.sub(r'\\u002f', '/', t0, flags=re.I)
    out.append(t0)
    t1 = html.unescape(urllib.parse.unquote(t0)).replace('\\/', '/')
    if t1 != t0:
        out.append(t1)
    t2 = html.unescape(urllib.parse.unquote(t1)).replace('\\/', '/')
    if t2 != t1:
        out.append(t2)
    # 解码跳转参数（Bing u=a1<base64url>、常见 url=/target= 参数）
    for t in list(out):
        for m in re.findall(r"[?&](u|url|target|redirect|to)=([^&\"'<>\s]+)", t):
            kind, val = m[0], m[1]
            if kind == 'u' and val.startswith('a1'):
                b = val[2:]
                b += '=' * ((4 - len(b) % 4) % 4)
                try:
                    dec = base64.urlsafe_b64decode(b.encode('ascii')).decode('utf-8', 'ignore')
                except Exception:
                    continue
            else:
                dec = urllib.parse.unquote(val)
            if 'http' in dec:
                out.append(dec)
    return out


def _extract_dy_ids(txt):
    """从文本及其多重编码/跳转参数变体中提取抖音作品 ID（去重保序）。"""
    pats = (
        r'douyin\.com/video/(\d{15,22})',
        r'iesdouyin\.com/share/video/(\d{15,22})',
        r'modal_id=(\d{15,22})',
    )
    ids = []
    for t in _search_text_variants(txt):
        for pat in pats:
            for aid in re.findall(pat, t, re.I):
                if aid not in ids:
                    ids.append(aid)
    return ids


def _search_360_source(keyword, timeout=5):
    """360 移动搜索 + 风控时跳过/桌面补充；返回 (ids, 状态说明)。"""
    url = 'https://m.so.com/s?q=' + urllib.parse.quote(keyword)
    try:
        txt = _search_http_text(url, timeout=timeout, ua=_MOBILE_UA)
    except Exception as e:
        return [], '360m异常:%s' % str(e)[:40]
    n_bytes = len(txt)
    if n_bytes < 20000:
        return [], '360m风控页(%dB)' % n_bytes
    ids = _extract_dy_ids(txt)
    if len(ids) < 3:
        # 移动页正常但链接少时补桌面 360 一页
        try:
            durl = 'https://www.so.com/s?q=' + urllib.parse.quote(keyword + ' 抖音')
            dtxt = _search_http_text(durl, timeout=timeout, ua=PROXY_UA)
            if len(dtxt) >= 20000:
                for aid in _extract_dy_ids(dtxt):
                    if aid not in ids:
                        ids.append(aid)
        except Exception:
            pass
    return ids, '360m正常(%dB)' % n_bytes


def _search_360_seed_ids(keyword, timeout=8):
    """从 360 搜索提取抖音作品 ID（兼容 www/iesdouyin/modal_id/多重编码/跳转参数）。"""
    ids, _st = _search_360_source(keyword, timeout=timeout)
    return ids


def _search_baidu_source(keyword, timeout=5):
    """百度移动搜索（CookieJar + Referer）：优先提 data-log 中 mu 的 douyin 视频直链。"""
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj), urllib.request.ProxyHandler({}))
    url = 'https://m.baidu.com/s?word=' + urllib.parse.quote(keyword + ' site:douyin.com')
    req = urllib.request.Request(url, headers={
        'User-Agent': _MOBILE_UA,
        'Referer': 'https://m.baidu.com/',
        'Accept-Language': 'zh-CN,zh;q=0.9',
    })
    try:
        with op.open(req, timeout=timeout) as r:
            txt = r.read().decode('utf-8', 'replace')
    except Exception as e:
        return [], 'baidu异常:%s' % str(e)[:40]
    n_bytes = len(txt)
    if n_bytes < 50000:
        return [], 'baidu安全验证页(%dB)' % n_bytes
    t = html.unescape(txt)
    ids = []
    # 优先自然结果 data-log 里的 "mu":"https://www.douyin.com/video/<id>"
    for mu in re.findall(r'"mu"\s*:\s*"([^"]+)"', t):
        mm = re.search(r'douyin\.com/video/(\d{15,22})', mu)
        if mm and mm.group(1) not in ids:
            ids.append(mm.group(1))
    for aid in _extract_dy_ids(txt):
        if aid not in ids:
            ids.append(aid)
    return ids, 'baidu正常(%dB)' % n_bytes


def _search_bing_video_source(query, timeout=5):
    """Bing 视频搜索：按结果顺序解析 mmeta 的 murl（douyin.com/video/<id>）。"""
    url = 'https://www.bing.com/videos/search?q=' + urllib.parse.quote(query) + '&count=50'
    try:
        txt = _search_http_text(url, timeout=timeout, ua=PROXY_UA)
    except Exception as e:
        return [], '异常:%s' % str(e)[:40]
    u = html.unescape(txt).replace('\\/', '/')
    ids = []
    for mu in re.findall(r'"murl"\s*:\s*"([^"]+)"', u):
        mm = re.search(r'douyin\.com/video/(\d{15,22})', mu)
        if mm and mm.group(1) not in ids:
            ids.append(mm.group(1))
    if not ids:
        ids = _extract_dy_ids(txt)
    else:
        for aid in _extract_dy_ids(txt):
            if aid not in ids:
                ids.append(aid)
    return ids, '%dB' % len(txt)


def _search_bing_web_source(keyword, timeout=5):
    """Bing 网页搜索（含 u=a1 base64 跳转解码兜底），补充与视频搜索不同的索引种子。"""
    url = 'https://www.bing.com/search?q=' + urllib.parse.quote(keyword + ' douyin.com/video') + '&count=30'
    try:
        txt = _search_http_text(url, timeout=timeout, ua=PROXY_UA)
    except Exception as e:
        return [], '异常:%s' % str(e)[:40]
    ids = _extract_dy_ids(txt)
    return ids, '%dB' % len(txt)


def _search_parallel_tasks(tasks, timeout=6.5):
    """并发执行 [(label, fn)] 种子任务，单个 fn 返回 (ids, desc)；控制总等待时间。"""
    out = {}
    if not tasks:
        return out
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(tasks)))
    try:
        futs = {label: ex.submit(fn) for label, fn in tasks}
        for label, fut in futs.items():
            t0 = time.time()
            try:
                out[label] = fut.result(timeout=max(0.5, timeout - (time.time() - t0)))
            except Exception as e:
                out[label] = ([], '超时/异常:%s' % type(e).__name__)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return out


def _search_external_seeds(kw, timeout=5):
    """多路外部种子并发抓取：Bing视频(3组query) + Bing网页 + 360移动 + 百度移动。"""
    tasks = [
        ('Bing视频(%s抖音)' % kw, lambda: _search_bing_video_source(kw + ' 抖音', timeout=timeout)),
        ('Bing视频(抖音%s)' % kw, lambda: _search_bing_video_source('抖音 ' + kw, timeout=timeout)),
        ('Bing视频(site)', lambda: _search_bing_video_source(kw + ' site:douyin.com/video', timeout=timeout)),
        ('Bing网页', lambda: _search_bing_web_source(kw, timeout=timeout)),
        ('360移动', lambda: _search_360_source(kw, timeout=timeout)),
        ('百度移动', lambda: _search_baidu_source(kw, timeout=timeout)),
    ]
    res = _search_parallel_tasks(tasks, timeout=timeout + 1.5)
    ordered = []
    stats = []
    # Bing 视频主查询优先，其余源补新 ID
    order_keys = [
        'Bing视频(%s抖音)' % kw, 'Bing视频(抖音%s)' % kw, 'Bing视频(site)',
        '360移动', '百度移动', 'Bing网页',
    ]
    for label in order_keys:
        ids, desc = res.get(label, ([], '无返回'))
        n_new = 0
        for aid in ids:
            if aid not in ordered:
                ordered.append(aid)
                n_new += 1
        stats.append('%s:%d(%s,新增%d)' % (label, len(ids), desc, n_new))
    return ordered, stats


_SEARCH_REL_WORD_MAP = {
    '萌宠': ['宠物', '猫咪', '狗狗', '萌宠日常'],
    '猫': ['猫咪', '小猫', '宠物猫'],
    '狗': ['狗狗', '小狗', '萌犬'],
    '美食': ['美食教程', '家常菜', '美食分享'],
    '搞笑': ['搞笑视频', '搞笑日常', '沙雕搞笑'],
}


def _search_related_words(kw, sug_words, limit=4):
    """关键词扩展：优先抖音 sug 相关词，辅以同义表与拆词/后缀兜底。"""
    words = []

    def add(w):
        w = (w or '').strip()
        if w and w != kw and w not in words and len(w) <= 16:
            words.append(w)

    for w in sug_words or []:
        add(w)
    for w in _SEARCH_REL_WORD_MAP.get(kw, ()):
        add(w)
    if len(kw) >= 3:
        add(kw[:2])
    add(kw + '日常')
    add(kw + '视频')
    return words[:limit]


def _search_related_query_seeds(words, timeout=5):
    """用相关词并发重试 Bing 视频种子源，返回 (ordered_ids, 命中摘要)。"""
    tasks = [
        ('%s' % w, lambda w=w: _search_bing_video_source(w + ' 抖音', timeout=timeout))
        for w in words[:4]
    ]
    res = _search_parallel_tasks(tasks, timeout=timeout + 1.5)
    ordered = []
    stats = []
    for w, _t in tasks:
        ids, desc = res.get(w, ([], '无返回'))
        stats.append('%s:%d' % (w, len(ids)))
        for aid in ids:
            if aid not in ordered:
                ordered.append(aid)
    return ordered, '相关词Bing种子[%s]' % ', '.join(stats)

def _aweme_detail_to_raw(d):
    """把详情接口的完整 aweme_detail 映射为 _normalize_candidate 所需的精简结构。"""
    if not isinstance(d, dict):
        return None
    v = d.get("video") or {}
    pa = v.get("play_addr") or {}
    cov = (v.get("cover") or {}).get("url_list") or []
    ocov = (v.get("origin_cover") or {}).get("url_list") or []
    return {
        "id": str(d.get("aweme_id") or ""),
        "type": d.get("aweme_type"),
        "has_images": bool(d.get("images")),
        "desc": d.get("desc") or "",
        "author": (d.get("author") or {}).get("nickname") or "",
        "dur": v.get("duration") or d.get("duration") or 0,
        "digg": (d.get("statistics") or {}).get("digg_count") or 0,
        "cover": (cov[0] if cov else "") or (ocov[0] if ocov else ""),
        "urls": pa.get("url_list") or [],
        "vuri": pa.get("uri") or v.get("uri") or "",
    }


def _search_amemv_raw(aid):
    u = ("https://api.amemv.com/aweme/v1/aweme/detail/?aid=6383&device_platform=web&aweme_id="
         + urllib.parse.quote(str(aid)))
    try:
        j = json.loads(_search_http_text(u, timeout=8))
    except Exception:
        return None
    if not isinstance(j, dict) or j.get("status_code") != 0:
        return None
    return _aweme_detail_to_raw(j.get("aweme_detail"))


def _search_verify_cands(cands, kw=None):
    if not cands:
        return []
    if kw:
        probe = kw if len(kw) <= 4 else kw[:2]
        cands = sorted(cands, key=lambda n: (0 if probe in (n[0].get("title") or "") else 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        return [e[0] for e in ex.map(_verify_one, cands) if e is not None]


def _search_take_verified(items, out, leftover, want):
    for it in items:
        if len(out) < want:
            out.append(it)
        else:
            leftover.append(it)


def _remember_search_served(keyword, ids):
    seen = _SEARCH_SEEN.setdefault(keyword, collections.OrderedDict())
    now = time.time()
    for aid in ids:
        seen[aid] = now
    while len(seen) > _SEARCH_SEEN_MAX:
        seen.popitem(last=False)


def _new_search_state(kw):
    return {
        "keyword": kw,
        "seen": set(),
        "queued": set(),
        "pool": [],            # 已规范化、待 Range 实测的候选 (item, alts)
        "leftover": [],        # 已实测可播但上次未装满的成品 dict
        "seeds": [],
        "seeds_set": set(),
        "detailed": set(),     # 已通过 web detail / related 拿到完整字段的 ID
        "expanded": set(),
        "sug_words": [],
        "official_tried": False,
        "seeds_fetched": False,
        "rel_expanded": False,
    }


def search(keyword, count=20, cursor=None):
    """按关键词搜索抖音视频并实测直链可播。

    优先调抖音网页端官方搜索接口（frontierSign 签 X-Bogus + 会话内同源 fetch）；
    若接口因未登录返回 status_code=2483 或风控失败，回退到免登录多源链路：
    Bing视频/Bing网页/360移动/百度移动并发拿作品种子 -> 会话内签名 web detail 并发补详情
    并取 sug 相关词 -> aweme/related 多路并发滚雪球扩展；种子不足时用 sug 相关词/同义词重试种子源。
    所有候选均经 _normalize_candidate 挑选直链并用 _verify_one 实测 Range + ftyp 可播。
    返回 {"items": [...], "cursor": ..., "note": str}；cursor 为不透明分页游标。
    """
    kw = str(keyword or "").strip()
    if not kw:
        raise RuntimeError("抖音搜索关键词不能为空")
    try:
        want = int(count or 20)
    except (TypeError, ValueError):
        want = 20
    want = max(1, min(want, 100))

    with _LOCK:
        prev_cursor = str(cursor) if cursor else None
        st = _SEARCH_CURSORS.get(prev_cursor) if prev_cursor else None
        if st is not None and st.get("keyword") != kw:
            st = None
        if prev_cursor and prev_cursor in _SEARCH_CURSORS:
            _SEARCH_CURSORS.pop(prev_cursor, None)
        if st is None:
            st = _new_search_state(kw)
            # cursor 为空（或无法识别的旧游标）时从起始页开始，并与同一 keyword 上次下发结果去重
            if not prev_cursor or prev_cursor.isdigit() or prev_cursor.startswith("dys"):
                st["seen"].update(_SEARCH_SEEN.get(kw, ()))
            if prev_cursor and prev_cursor.isdigit():
                st["skip_offset"] = int(prev_cursor)
        st.setdefault("sug_words", [])
        st.setdefault("detailed", set())
        st.setdefault("rel_expanded", False)

        recent_seen = _SEARCH_SEEN.get(kw, {})
        out = []
        seen_out = set()
        leftover = []
        reasons = []
        req_count = 0

        # 先消费上次已实测未装满的余量
        n_from_left = min(len(st["leftover"]), want)
        for it in st["leftover"][:n_from_left]:
            if it["id"] not in seen_out:
                seen_out.add(it["id"])
                st["seen"].add(it["id"])
                out.append(it)
        leftover = list(st["leftover"][n_from_left:])

        def collect_verified(verified_items):
            fresh = []
            for it in verified_items:
                if it["id"] in seen_out:
                    continue
                st["seen"].add(it["id"])
                seen_out.add(it["id"])
                fresh.append(it)
            for it in fresh:
                if len(out) < want:
                    out.append(it)
                else:
                    leftover.append(it)

        # ---- 1. 官方网页端搜索接口（每个 cursor 链只在首轮尝试，最多 2 个请求）----
        if len(out) < want and not st["official_tried"]:
            st["official_tried"] = True
            page_size = max(10, min(20, want))
            for mode in ("general", "item"):
                if len(out) >= want:
                    break
                req_count += 1
                try:
                    session = _get_session_locked()
                    spec = json.dumps({
                        "keyword": kw, "offset": 0,
                        "count": page_size, "mode": mode,
                    }, ensure_ascii=False)
                    raw = session.cdp.eval_js(
                        _SEARCH_DY_JS.replace("__SPEC__", spec), timeout=12)
                    res = json.loads(raw) if isinstance(raw, str) else {}
                except Exception as e:
                    reasons.append("%s 异常: %s" % (mode, str(e)[:100]))
                    continue
                code = res.get("code")
                raws = res.get("list") or []
                reasons.append("官方 %s status_code=%s status_msg=%r 原始=%d" % (
                    mode, code, res.get("msg"), res.get("raw_count") or 0))
                if code == 0 and raws:
                    cands = []
                    for r_it in raws:
                        norm = _normalize_candidate(r_it)
                        if not norm or norm[0]["id"] in st["seen"] or norm[0]["id"] in recent_seen:
                            continue
                        st["seen"].add(norm[0]["id"])
                        cands.append(norm)
                    collect_verified(_search_verify_cands(cands, kw=kw))
                    if code == 0 and len(out) >= want:
                        break
                # 2483 是服务端强制登录门槛，item/general 同策略，不再重复请求第二个
                if code == 2483:
                    break

        # ---- 2. 多路外部种子 + web detail/sug + 并发 related 扩展 ----
        related_batches_budget = 5
        if len(out) < want:
            if not st["seeds_fetched"]:
                st["seeds_fetched"] = True
                seed_ids, seed_stats = _search_external_seeds(kw)
                req_count += 6
                for sid in seed_ids:
                    if sid not in st["seeds_set"]:
                        st["seeds_set"].add(sid)
                        st["seeds"].append(sid)
                reasons.append("外部种子[%s] 去重总种子=%d" % (", ".join(seed_stats), len(seed_ids)))

            pool_work = list(st["pool"])
            st["pool"] = []

            def kw_rank(n):
                title = n[0].get("title") or ""
                if kw in title:
                    return 0
                if len(kw) > 2 and kw[:2] in title:
                    return 1
                return 2

            def enqueue_raws(raws):
                added = 0
                for r_it in raws or []:
                    norm = _normalize_candidate(r_it)
                    if not norm:
                        continue
                    aid = norm[0]["id"]
                    if aid in st["seen"] or aid in st["queued"] or aid in recent_seen:
                        continue
                    st["queued"].add(aid)
                    pool_work.append(norm)
                    added += 1
                return added

            t_phase2 = time.time()
            rounds = 0
            while len(out) < want and rounds < 14:
                if time.time() - t_phase2 > 32:
                    reasons.append("免登录扩展软超时(32s)，本轮先返回已验证结果")
                    break
                rounds += 1

                # 2.1 先实测池内待验证候选（优先关键词命中标题）
                pool_work[:] = [
                    n for n in pool_work
                    if n[0]["id"] not in st["seen"] and n[0]["id"] not in seen_out
                ]
                pool_work.sort(key=lambda n: kw_rank(n))
                if pool_work:
                    cap = min(32, max(want - len(out) + 12, 24))
                    batch = []
                    rest_pool = []
                    for norm in pool_work:
                        aid = norm[0]["id"]
                        if len(batch) < cap:
                            st["seen"].add(aid)
                            batch.append(norm)
                        else:
                            rest_pool.append(norm)
                    pool_work = rest_pool
                    collect_verified(_search_verify_cands(batch, kw=kw))
                    if len(out) >= want:
                        break
                    continue

                # 2.2 池内候选不足时，并发拉下一批种子详情（附带 sug 相关搜索词）
                pending_detail = [
                    s for s in st["seeds"]
                    if s not in st["detailed"] and s not in st["seen"]
                ][:24]
                if pending_detail and len(pool_work) < max(want - len(out), 12):
                    for sid in pending_detail:
                        st["detailed"].add(sid)
                    req_count += 1
                    try:
                        session = _get_session_locked()
                        spec = json.dumps({"keyword": kw, "ids": pending_detail}, ensure_ascii=False)
                        raw = session.cdp.eval_js(
                            _SEARCH_SEED_DETAIL_JS.replace("__SPEC__", spec), timeout=18)
                        dres = json.loads(raw) if isinstance(raw, str) else {}
                    except Exception as e:
                        reasons.append("web detail 异常: %s" % str(e)[:100])
                        _close_session_locked()
                    else:
                        for w in dres.get("words") or []:
                            if w not in st["sug_words"]:
                                st["sug_words"].append(w)
                        details = dres.get("details") or []
                        n_enq = enqueue_raws(details)
                        reasons.append("web detail 有效=%d 新入池=%d sug词=%d" % (
                            len(details), n_enq, len(dres.get("words") or [])))
                        continue

                # 2.3 详情/候选仍不足时，并发调 aweme/related 滚雪球扩展
                unexpanded = [s for s in st["seeds"] if s not in st["expanded"]]
                if unexpanded and len(pool_work) < max(want - len(out), 12) and related_batches_budget > 0:
                    related_batches_budget -= 1
                    pick = unexpanded[:4]
                    for sid in pick:
                        st["expanded"].add(sid)
                    req_count += 1
                    try:
                        session = _get_session_locked()
                        spec = json.dumps({"vids": pick, "count": 20})
                        raw = session.cdp.eval_js(
                            _SEARCH_MULTI_RELATED_JS.replace("__SPEC__", spec), timeout=12)
                        rels = json.loads(raw) if isinstance(raw, str) else []
                    except Exception as e:
                        reasons.append("multi related 异常: %s" % str(e)[:100])
                        _close_session_locked()
                        continue
                    ok_batches = 0
                    new_pool = 0
                    codes = []
                    for r in rels:
                        codes.append(r.get("code"))
                        if r.get("code") != 0:
                            continue
                        ok_batches += 1
                        for r_it in r.get("list") or []:
                            aid = str(r_it.get("id") or "")
                            if not aid:
                                continue
                            # related 结果自带完整字段，直接标记已取详情并作为后续滚雪球种子
                            st["detailed"].add(aid)
                            if aid not in st["seeds_set"] and len(st["seeds"]) < 150:
                                st["seeds_set"].add(aid)
                                st["seeds"].append(aid)
                            new_pool += enqueue_raws([r_it])
                    reasons.append("related并发%s codes=%s 新入池=%d" % (len(pick), codes, new_pool))
                    if ok_batches == 0:
                        reasons.append("related 全部失败")
                    continue

                # 2.4 种子耗尽时：用 sug 相关词 / 同义词 / 拆词后缀扩展搜索词重试种子源
                if not st["rel_expanded"]:
                    st["rel_expanded"] = True
                    words = _search_related_words(kw, st.get("sug_words"))
                    rel_ids, rel_stat = _search_related_query_seeds(words, timeout=5)
                    req_count += len(words)
                    added_s = 0
                    for sid in rel_ids:
                        if sid not in st["seeds_set"]:
                            st["seeds_set"].add(sid)
                            st["seeds"].append(sid)
                            added_s += 1
                    reasons.append("关键词回退%s 新种子=%d" % (rel_stat, added_s))
                    if added_s:
                        continue

                # 2.1~2.4 均无新候选可补充时结束本轮搜索
                if unexpanded and related_batches_budget > 0 and pool_work == [] and not pending_detail:
                    continue
                if not pool_work:
                    break

            # 未实测完的 pool_work 留给下次 cursor 续批
            st["pool"] = [n for n in pool_work if n[0]["id"] not in st["seen"]][:120]

        st["leftover"] = leftover[:120]
        if not out:
            reason_str = "; ".join(reasons) or "未知原因"
            raise RuntimeError("抖音搜索失败 keyword=%r 无可播结果: %s" % (kw, reason_str))

        _remember_search_served(kw, [it["id"] for it in out])
        next_cursor = "dys%d" % next(_SEQ)
        _SEARCH_CURSORS[next_cursor] = st
        while len(_SEARCH_CURSORS) > 64:
            _SEARCH_CURSORS.pop(next(iter(_SEARCH_CURSORS)))

        note = "抖音关键词链(官方优先+多源种子Bing视频/360/百度+web detail/sug+related并发扩展+关键词命中优先) 返回=%d 内部请求=%d 余量=%d 待验池=%d | %s" % (
            len(out), req_count, len(leftover), len(st["pool"]), " | ".join(reasons[-6:]))
        return {"items": out, "cursor": next_cursor, "note": note}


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
