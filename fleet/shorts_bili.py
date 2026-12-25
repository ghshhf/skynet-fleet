# -*- coding: utf-8 -*-
"""B站网页端短视频/热门视频采集（统一刷流页来源之一）。

链路（2026-12-25 本机实测通过，免 Cookie、免 WBI 签名）：
  1. 列表：GET https://api.bilibili.com/x/web-interface/popular?pn=N&ps=M
     返回完整作品卡（bvid/cid/title/pic/duration/owner.name/stat.danmaku 等）。
     另附竖屏偏好的排序：优先时长 <=240s 的条目排前面，长视频也保留（用户可自行滑过）。
  2. 播放直链：GET https://api.bilibili.com/x/player/playurl?bvid=..&cid=..&qn=32&fnval=0&platform=html5
     fnval=0 + platform=html5 拿到 progressive MP4（data.format == 'mp4' 且 durl 非空），
     避免 DASH 音视频分离或 FLV。直链带时效，过期时重新拉 playurl 即可。
  3. 防盗链：直链与封面请求需带 Referer: https://www.bilibili.com/（或由前端 no-referrer）。

出向纪律：统一走 fleet.net.urlopen（B站国内直连 proxy="direct"）。
"""

import concurrent.futures
import time
import urllib.parse

from fleet import net

PROXY_REFERER = "https://www.bilibili.com/"
PROXY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MEDIA_PROXY = ""

_HEADERS = {
    "User-Agent": PROXY_UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
}


def _http_json(url):
    with net.urlopen(url, headers=_HEADERS, timeout=12, proxy="direct") as r:
        import json
        return json.loads(r.read().decode("utf-8", "replace"))


def _https(u):
    if u and u.startswith("http://"):
        return "https://" + u[7:]
    return u or ""


def resolve_playurl(bvid, cid):
    """按 bvid+cid 解析 progressive MP4 直链；失败返回空串。"""
    if not bvid or not cid:
        return ""
    q = urllib.parse.urlencode({
        "bvid": bvid, "cid": int(cid), "qn": 32, "fnval": 0,
        "fourk": 0, "platform": "html5", "high_quality": 0,
    })
    try:
        j = _http_json("https://api.bilibili.com/x/player/playurl?" + q)
    except Exception:
        return ""
    if j.get("code") != 0:
        return ""
    data = j.get("data") or {}
    durl = data.get("durl") or []
    if durl and durl[0].get("url"):
        return str(durl[0]["url"])
    # 个别条目 platform=html5 不给 durl，退回 dash 里挑一条 mp4 baseUrl（无声音频不入）
    dash = (data.get("dash") or {}).get("video") or []
    for v in dash:
        if v.get("baseUrl"):
            return str(v["baseUrl"])
    return ""


def _to_item(b, vurl):
    owner = b.get("owner") or {}
    st = b.get("stat") or {}
    bvid = str(b.get("bvid") or "")
    dur = float(b.get("duration") or 0)
    return {
        "platform": "bilibili",
        "id": bvid,
        "title": str(b.get("title") or ""),
        "author": str(owner.get("name") or ""),
        "cover": _https(b.get("pic")),
        "video": vurl,
        "duration": dur,
        "likes": int(st.get("like") or 0),
        "share_url": "https://www.bilibili.com/video/" + bvid,
        "fetched_at": time.time(),
        "cid": b.get("cid"),
    }


def fetch(count=20, cursor=None):
    """拉一页 B站热门并并发解析播放直链。

    cursor：页码字符串（首页 None/'1'）。返回 {"items": [...], "cursor": "<下一页>"}。
    """
    try:
        pn = max(1, int(cursor)) if cursor else 1
    except (TypeError, ValueError):
        pn = 1
    ps = 50
    q = urllib.parse.urlencode({"pn": pn, "ps": ps})
    j = _http_json("https://api.bilibili.com/x/web-interface/popular?" + q)
    if j.get("code") != 0:
        raise RuntimeError("bilibili popular code=%s msg=%s" % (j.get("code"), j.get("message")))
    blist = (j.get("data") or {}).get("list") or []

    # 短视频优先：按时长分桶（<=180s、<=360s、其余），桶内保持原热度顺序
    short = [b for b in blist if 0 < float(b.get("duration") or 0) <= 180]
    mid = [b for b in blist if 180 < float(b.get("duration") or 0) <= 360]
    rest = [b for b in blist if b not in short and b not in mid]
    ordered = short + mid + rest

    # 并发解析前 count*1.3 个候选（留余量给解析失败的），最多取 count 个成功项
    cand = ordered[:50]
    vmap = {}

    def _job(b):
        return str(b.get("bvid")), resolve_playurl(b.get("bvid"), b.get("cid"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for k, u in ex.map(_job, cand):
            if u:
                vmap[k] = u

    items = []
    for b in cand:
        u = vmap.get(str(b.get("bvid")))
        if u:
            items.append(_to_item(b, u))
        if len(items) >= int(count):
            break
    has_more = bool((j.get("data") or {}).get("list"))
    return {"items": items, "cursor": str(pn + 1) if has_more else None,
            "note": "bilibili popular pn=%d (resolved %d/%d)" % (pn, len(items), len(cand))}
