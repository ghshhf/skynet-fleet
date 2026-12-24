# -*- coding: utf-8 -*-
"""t82：资源整合 MVP —— 资源卡片、去重、信息流、行为偏好、NetForce 导入。

守计划书第 27–28 页的验收线：
  ① 一条内容只出现一次（规范链接 + 内容指纹两层去重）；
  ② 每条卡片保留来源与原始链接，多源转载合并不丢出处；
  ③ 点赞/收藏/评论落库并反向影响标签权重，重复点赞不刷权重；
  ④ 信息流有透明 `why`、同站限流、可分页；
  ⑤ 现有 resources.json / classified.json 能直接导入，不重爬。

全离线：临时 SQLite + 临时 JSON，不依赖 LLM、不联网。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fleet.resource_center import ResourceCenter, canon_url

FAIL = []


def check(cond, msg):
    print(("  [ok] " if cond else "  [X]  ") + msg)
    if not cond:
        FAIL.append(msg)


tmp = tempfile.mkdtemp(prefix="rc_")
db = os.path.join(tmp, "resources.db")
rc = ResourceCenter(db)

print("① 规范链接与入库去重")
check(canon_url("https://www.Example.com/a/?utm_source=x&b=2#top")
      == "https://example.com/a?b=2", "去 www / utm / fragment / 末尾斜杠")
check(canon_url("example.com/a") == "https://example.com/a", "裸域名补 https")

r = rc.ingest("test", [
    {"url": "https://example.com/a?utm_source=x", "title": "AI 模型入门",
     "summary": "从零讲注意力机制", "tags": ["AI", "教程"]},
    {"url": "https://example.com/b", "title": "另一个资源", "tags": ["工具"]},
    {"url": "https://mirror.com/a", "title": "AI 模型入门",
     "summary": "从零讲注意力机制", "tags": ["AI"]},
])
check(r["ok"] and r["new"] == 2 and r["merged"] + r["hit"] == 1,
      "3 条入库 = 2 新 + 1 跨站合并/命中")
check(rc.ingest("test", [{"url": "https://example.com/a?utm_source=y",
                          "title": "AI 模型入门", "summary": "从零讲注意力机制"}])["new"] == 0,
      "换 utm 再入库不会新增")

feed = rc.feed("", limit=10)
check(feed["ok"] and feed["total"] == 2, "信息流只有 2 张卡（去重后）")
check(all(x["why"] for x in feed["items"]), "每张卡都有透明 why")
check(any("AI" in x["tags"] for x in feed["items"]), "标签跟着卡片出来")

print("② 详情与多源出处")
a = next(x for x in feed["items"] if "AI" in x["tags"])
det = rc.detail(a["id"])
check(det["ok"] and len(det["item"]["origins"]) == 2, "转载合并后仍保留 2 个出处")
check(det["item"]["url"].startswith("https://example.com/a"), "卡片用规范链接")

print("③ 行为与偏好")
check(rc.act(a["id"], "comment", "")["ok"] is False, "空评论被拒")
r1 = rc.act(a["id"], "like")
check(r1["ok"] and any(p["tag"] == "AI" for p in r1["prefs"]), "点赞把 AI 权重抬起来")
check(rc.act(a["id"], "like").get("duplicate") is True, "重复点赞不重复加权")
check(rc.act(a["id"], "favorite")["ok"], "收藏落库")
check(rc.act(a["id"], "comment", "讲得清楚")["ok"], "评论落库")
det = rc.detail(a["id"])
check(len(det["item"]["actions"]) == 3, "详情里能看到 3 条行为")
f = rc.feed("", limit=10, session_id="s2")
first = f["items"][0]
check(first["id"] == a["id"], "偏好生效：点赞过的 AI 卡排第一")
check(first["liked"] and first["faved"] and first["comments"] == 1,
      "信息流卡片带回赞/收藏/评论标记")

print("④ 主题筛选 / 搜索 / 分页")
check(rc.feed("AI", limit=10)["total"] == 1, "主题 AI 只回 1 条")
check(rc.search("注意力")["items"], "搜索命中摘要")
more = [{"url": "https://site%d.com/p" % i, "title": "条目 %d" % i,
         "summary": "普通内容 %d" % i, "tags": ["杂项"]} for i in range(5)]
rc.ingest("test", more)
p1 = rc.feed("", limit=2, cursor=0, session_id="page")
p2 = rc.feed("", limit=2, cursor=p1["next_cursor"], session_id="page")
check(p1["next_cursor"] == 2 and len(p1["items"]) == 2, "第一页 2 条 + next_cursor=2")
check(not ({x["id"] for x in p1["items"]} & {x["id"] for x in p2["items"]}), "两页不重复")

print("⑤ NetForce 既有成果导入")
res = [{"url": "https://good.example", "domain": "good.example", "type": "site",
        "found_via": "seed", "noise": False},
       {"url": "https://noise.example", "domain": "noise.example", "type": "site",
        "noise": True}]
cls = [{"domain": "good.example", "title": "好站", "desc": "一个资源站",
        "category": "AI/工具", "http_ok": True}]
rp = os.path.join(tmp, "resources.json")
cp = os.path.join(tmp, "classified.json")
json.dump(res, open(rp, "w", encoding="utf-8"))
json.dump(cls, open(cp, "w", encoding="utf-8"))
imp = rc.import_existing(rp, cp)
check(imp["ok"] and imp["scanned"] == 1, "noise 站点被跳过，只搬 1 条")
check(rc.search("好站")["items"], "导入后可搜到标题")
st = rc.stats()
check(st["resources"] >= 8 and st["sources"] >= 2, "统计口径：资源数/来源数")
check(st["prefs"] and st["actions"] == 3, "偏好与行为统计对得上")

print("⑥ HTTP 接线")
import threading
import time
import urllib.error
import urllib.request

os.environ["FLEET_RESOURCE_DB"] = db
from fleet.agent_server import FleetAgentServer  # noqa: E402

srv = FleetAgentServer(host="127.0.0.1", port=0, token="test-token", build=False)
threading.Thread(target=srv.start, daemon=True).start()
for _ in range(100):
    if srv.bind_port:
        break
    time.sleep(0.05)
base = "http://127.0.0.1:%d" % srv.bind_port


def get(path, token=None):
    req = urllib.request.Request(base + path)
    if token:
        req.add_header("X-Fleet-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


code, html = get("/resources")
check(code == 200 and "资源流" in html, "GET /resources 出单页")
code, _ = get("/api/resources")
check(code == 401, "资源 API 没 token 仍 401")
code, body = get("/api/resources?limit=1", "test-token")
check(code == 200 and json.loads(body)["ok"], "带 token 能读信息流")
code, body = get("/api/resources/stats", "test-token")
check(code == 200 and json.loads(body)["resources"] >= 8, "stats 走 HTTP")
srv.stop()

print("⑦ 有界缓存：TTL / LRU / 字节上限 / pinned / 命中零写入 / 级联清理")
import sqlite3
import time as _time
from hashlib import sha1
from fleet import resource_center as RCM

check(RCM.TTL_SECONDS == 7 * 86400 and RCM.MAX_ENTRIES == 600
      and RCM.MAX_BYTES == 24 * 1024 * 1024 and RCM.SWEEP_INTERVAL_SECONDS == 600,
      "策略常量与手机端一致：TTL 7 天 / 600 条 / 24MB / 清理节流 10 分钟")
now = _time.time()
entries = [
    {"id": "old", "updated_at": now - RCM.TTL_SECONDS - 10, "accessed_at": now,
     "bytes": 10, "pinned": True},
    {"id": "future", "updated_at": now + RCM.CLOCK_SKEW_SECONDS + 10,
     "accessed_at": now, "bytes": 10, "pinned": False},
    {"id": "lru", "updated_at": now - 10, "accessed_at": now - 100,
     "bytes": 100, "pinned": False},
    {"id": "pin", "updated_at": now - 20, "accessed_at": now - 200,
     "bytes": 100, "pinned": True},
    {"id": "hot", "updated_at": now - 30, "accessed_at": now - 5,
     "bytes": 100, "pinned": False},
]
check(set(RCM.evict_cache_entries(entries, now)) == {"old", "future"},
      "TTL 按 updated_at 淘汰：访问不续命，pinned 也过期，未来时钟同样清")
d_lru = RCM.evict_cache_entries(entries, now, max_entries=1)
check("lru" in d_lru and "hot" in d_lru and "pin" not in d_lru,
      "容量淘汰按 accessed_at LRU，pinned 排最后")
hot_only = [e for e in entries if e["id"] in ("lru", "pin", "hot")]
check(RCM.evict_cache_entries(hot_only, now, max_bytes=200) == ["lru"],
      "字节上限淘汰 LRU 且保护 pinned")

db2 = os.path.join(tmp, "cache2.db")
rc2 = ResourceCenter(db2)
base_item = {"url": "https://cache.example/p", "title": "缓存条目",
             "summary": "正文", "tags": ["缓存"]}
rc2.ingest("s1", [base_item])
with sqlite3.connect(db2) as c:
    c.executescript("""
    CREATE TABLE audit(k TEXT);
    CREATE TRIGGER tr_res AFTER INSERT ON resources BEGIN INSERT INTO audit VALUES('res'); END;
    CREATE TRIGGER tr_res_u AFTER UPDATE ON resources BEGIN INSERT INTO audit VALUES('res_u'); END;
    CREATE TRIGGER tr_orig AFTER INSERT ON origins BEGIN INSERT INTO audit VALUES('orig'); END;
    CREATE TRIGGER tr_orig_u AFTER UPDATE ON origins BEGIN INSERT INTO audit VALUES('orig_u'); END;
    CREATE TRIGGER tr_tag AFTER INSERT ON tags BEGIN INSERT INTO audit VALUES('tag'); END;
    CREATE TRIGGER tr_src_u AFTER UPDATE ON sources BEGIN INSERT INTO audit VALUES('src_u'); END;
    """)
r_hit = rc2.ingest("s1", [{"url": "https://cache.example/p?utm_source=z",
                           "title": "缓存条目", "summary": "正文", "tags": ["缓存"]}])
with sqlite3.connect(db2) as c:
    writes = c.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
check(r_hit["hit"] >= 1 and writes == 0, "命中 canonical_url + fingerprint 且字段完整时零写入")
for i in range(4):
    rc2.ingest("src%d" % i, [{"url": "https://cache.example/p", "title": "缓存条目",
                              "summary": "正文", "id": "ext%d" % i, "blob": "x" * 900}])
with sqlite3.connect(db2) as c:
    raws = [r[0] for r in c.execute("SELECT raw FROM origins")]
check(len(raws) == 3 and all(len(x) <= RCM.RAW_MAX_CHARS for x in raws),
      "origin raw 截断到 512 字、单条最多 3 个来源")

db3 = os.path.join(tmp, "cache3.db")
rc3 = ResourceCenter(db3)
cache_dir = os.path.join(tmp, "resource_cache")
os.environ["FLEET_RESOURCE_CACHE_DIR"] = cache_dir
os.makedirs(os.path.join(cache_dir, "preview_img"))
rc3.ingest("s", [{"url": "https://c%d.example/p" % i, "title": "条目%d" % i,
                  "summary": "内容%d" % i} for i in range(4)])
with sqlite3.connect(db3) as c:
    ids = [r[0] for r in c.execute("SELECT id FROM resources ORDER BY canonical_url")]
    urls = [r[0] for r in c.execute("SELECT canonical_url FROM resources ORDER BY canonical_url")]
    c.execute("UPDATE resources SET updated_at=?,accessed_at=?,bytes=? WHERE id=?",
              (now - RCM.TTL_SECONDS - 60, now, 1000, ids[0]))
    c.execute("UPDATE resources SET updated_at=?,accessed_at=?,bytes=? WHERE id=?",
              (now - 2000, now - 1000, 20 * 1024 * 1024, ids[1]))
    c.execute("UPDATE resources SET updated_at=?,accessed_at=?,bytes=? WHERE id=?",
              (now - 2000, now - 900, 1024 * 1024, ids[2]))
    c.execute("UPDATE resources SET updated_at=?,accessed_at=?,bytes=? WHERE id=?",
              (now - 2000, now - 10, 10 * 1024 * 1024, ids[3]))
    c.execute("INSERT INTO actions(resource_id,action,text,created_at) VALUES(?,'like','',?)",
              (ids[0], now))
    c.execute("INSERT INTO actions(resource_id,action,text,created_at) VALUES(?,'favorite','',?)",
              (ids[2], now))
    c.execute("INSERT INTO exposures(resource_id,session_id,times,clicked,last_at) "
              "VALUES(?,'s',1,0,?)", (ids[0], now))
    c.execute("CREATE TABLE previews(url TEXT, fetched_at REAL)")
    c.execute("INSERT INTO previews(url,fetched_at) VALUES(?,?)", (urls[0], now))
disk = os.path.join(cache_dir, "preview_img", sha1(urls[0].encode("utf-8")).hexdigest() + ".bin")
with open(disk, "wb") as f:
    f.write(b"cached")
check(rc3.sweep(force=False) == 0, "清理节流 10 分钟：短时间内不扫全表")
evicted = rc3.sweep(force=True)
with sqlite3.connect(db3) as c:
    left = {r[0] for r in c.execute("SELECT id FROM resources")}
    tail = tuple(c.execute("SELECT COUNT(*) FROM %s WHERE %s" % (t, cond),
                           (ids[0],)).fetchone()[0]
                 for t, cond in (("origins", "resource_id=?"), ("tags", "resource_id=?"),
                                 ("actions", "resource_id=?"), ("exposures", "resource_id=?")))
    pv = c.execute("SELECT COUNT(*) FROM previews WHERE url=?", (urls[0],)).fetchone()[0]
check(evicted >= 2 and left == {ids[2], ids[3]},
      "TTL 先清过期 pinned；字节上限按 LRU 淘汰，pinned 靠后")
check(tail == (0, 0, 0, 0) and pv == 0 and not os.path.exists(disk),
      "级联清理 origins/tags/actions/exposures/previews 与磁盘缓存")
os.environ.pop("FLEET_RESOURCE_CACHE_DIR", None)

print("t82 resource_center:", "PASS" if not FAIL else "FAIL (%d 项)" % len(FAIL))
sys.exit(1 if FAIL else 0)
