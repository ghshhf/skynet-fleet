# -*- coding: utf-8 -*-
"""纯本地短视频推荐引擎（四平台刷流 /shorts 用，对标抖音「多目标打分+画像兴趣+探索利用+多样性重排」）。

特性：
- 纯本地 SQLite 持久化（WAL 模式），模块导入时绝不建库，第一次调用任意函数时惰性建库建表。
- 全方法线程安全（单连接 + RLock 串行化读写），仅依赖 Python 标准库，不 import fleet.shorts 避免循环依赖。
- 兴趣画像：细粒度特征词（#话题# / 中文二字滑窗 bigram 停用字过滤 / 英文数字单词 >=2 字符，上限 24 个）
  + 作者权重 + 18+ 粗粒度显式类别（cat_weights，重点强化「不点赞但看很久」的隐式观看信号）+ 主动搜索信号。
- 打分：平台原生序召回分 + 标签/作者兴趣修正 + 类别兴趣分（显著比重，tanh squash）+ 显式/隐式反馈修正
  + 短视频时长倾向 + 10% 探索席位 + 贪心 MMR 多样性重排（作者/平台频控 + 非偏好类别连续疲劳衰减）。
"""

import math
import os
import random
import re
import sqlite3
import threading
import time

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shorts_rec.db")
_DEFAULT_PLAT_WEIGHTS = {"douyin": 1.15, "kuaishou": 1.0, "bilibili": 1.0, "tiktok": 1.0}

_MAX_EVENTS = 50000          # events 流水表最多保留行数
_MAX_TAGS_PER_ITEM = 24      # 每个标题最多提取的特征词数（防刷分爆炸）
_CLAMP_W = 8.0               # 标签/作者/类别权重硬截断区间 [-8.0, +8.0]
_DECAY_PER_HOUR = 0.998      # 单行权重按未更新时间间隔的小时数做指数衰减（0.998/h，符合 0.995~0.999 量级）
_EXPLORE_RATIO = 0.10        # 探索席位占比 10%
_JITTER_MAX = 0.18           # 随机扰动上限 [0, 0.18]
_CAT_SCORE_SHARE = 1.2       # 类别兴趣分在总分中的权重倍数（显著比重）
_CAT_FATIGUE_STREAK = 4      # 同一主导类别连续超过 4 条触发疲劳衰减
_CAT_FATIGUE_PENALTY = 0.4   # 疲劳衰减惩罚分
_CAT_FATIGUE_PROTECT_W = 2.0 # cat_weight > 2.0 的强偏好类别不施加疲劳衰减

CATEGORIES = {
    "颜值美女": ["美女", "颜值", "小姐姐", "女神", "甜妹", "辣妹", "纯欲", "氛围感", "身材", "模特", "写真", "jk", "JK", "比基尼", "穿搭展示"],
    "舞蹈": ["舞蹈", "跳舞", "热舞", "编舞", "宅舞", "翻跳"],
    "萌宠": ["猫", "喵", "橘猫", "奶猫", "狗", "狗狗", "金毛", "柴犬", "柯基", "萌宠", "宠物"],
    "美食": ["美食", "吃播", "做饭", "菜谱", "家常菜", "探店", "好吃", "宵夜", "烘焙", "火锅", "烧烤"],
    "游戏": ["游戏", "电竞", "王者", "原神", "和平精英", "LOL", "英雄联盟", "CS2", "黑神话", "吃鸡", "steam", "手游"],
    "科普知识": ["科普", "涨知识", "原理", "科学", "宇宙", "物理", "历史", "冷知识"],
    "汽车": ["汽车", "车", "试驾", "跑车", "新能源", "比亚迪", "特斯拉", "越野"],
    "体育": ["篮球", "足球", "NBA", "CBA", "世界杯", "健身", "跑步", "马拉松", "球赛", "库里", "梅西"],
    "音乐": ["音乐", "唱歌", "翻唱", "歌曲", "演唱会", "弹唱", "rap", "说唱"],
    "搞笑": ["搞笑", "沙雕", "整活", "段子", "搞笑视频", "笑死", "抽象"],
    "影视": ["电影", "电视剧", "影视", "解说", "剪辑", "追剧", "动漫剪辑"],
    "动漫": ["动漫", "二次元", "番剧", "漫展", "cos", "cosplay", "手办", "谷子"],
    "旅行": ["旅行", "旅游", "风景", "攻略", "自驾", "露营", "雪山", "海边"],
    "时尚穿搭": ["穿搭", "搭配", "时尚", "ootd", "OOTD", "服装", "显瘦", "通勤"],
    "数码科技": ["手机", "数码", "评测", "苹果", "华为", "电脑", "AI", "人工智能", "显卡", "耳机"],
    "财经": ["财经", "股票", "基金", "经济", "楼市", "股市", "投资"],
    "生活记录": ["日常", "vlog", "VLOG", "记录", "生活碎片", "乡村", "农村"],
    "新闻热点": ["热点", "新闻", "热搜", "现场", "官方通报"],
}

# 预编译类别关键词匹配器：纯 ASCII 字母数字词（ai/jk/rap/cos 等）要求两侧非字母数字，防止误伤 detail/grape
_CAT_PATTERNS = {}
for _cat, _kws in CATEGORIES.items():
    _pats = []
    for _kw in _kws:
        if re.fullmatch(r"[A-Za-z0-9]+", _kw):
            _pats.append(re.compile(r"(?<![a-z0-9])" + re.escape(_kw.lower()) + r"(?![a-z0-9])"))
        else:
            _pats.append(re.compile(re.escape(_kw.lower())))
    _CAT_PATTERNS[_cat] = _pats

_HASHTAG_RE = re.compile(r"#([^#\s\[\]]{1,24})")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+-]{1,30}")

# 常见虚词/停用字：出现在 bigram 开头或结尾视为低信息量噪声
_STOP_PREFIX = frozenset("的了是我你他她这那一个有没在就都也很还又和与到把被让于为或及等啊呀吗呢吧哦嘛啦")
_STOP_SUFFIX = frozenset("的了着吗呢吧啊呀")
_STOP_BIGRAMS = frozenset({
    "我们", "你们", "他们", "自己", "这个", "那个", "什么", "怎么", "可以", "没有", "一个",
    "就是", "还是", "不是", "真的", "知道", "时候", "现在", "今天", "视频", "大家", "喜欢",
    "一下", "这么", "那么", "因为", "所以", "如果", "已经", "不会", "不要", "这样", "那样",
})

# 标签/作者权重的静态事件增量；watch/skip 在 _event_deltas 里按时长与完播率细化
_EVENT_DELTAS = {
    "dislike": (-0.6, -1.2),    # 强负反馈
    "like": (0.5, 0.8),         # 强正反馈
    "unlike": (-0.5, -0.8),     # 取消点赞：权重回退
    "fav": (0.6, 0.9),          # 收藏/喜欢：强正反馈
    "open": (0.6, 0.9),         # 点原站查看：强兴趣正反馈
}

_LOCK = threading.RLock()
_CONN = None                  # 惰性初始化的全局单连接（配合 _LOCK 使用）
_CONN_DB_PATH = None


def _db_path():
    return os.environ.get("SHORTS_REC_DB") or _DEFAULT_DB


def _get_conn():
    """首次调用时惰性建库建表（WAL + busy_timeout）。调用方须已持有 _LOCK。"""
    global _CONN, _CONN_DB_PATH
    path = _db_path()
    if _CONN is not None and _CONN_DB_PATH == path:
        return _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            pass
        _CONN = None
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            type TEXT NOT NULL,
            value REAL DEFAULT 0,
            watch_ms REAL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(id);

        CREATE TABLE IF NOT EXISTS item_feedback (
            item_key TEXT PRIMARY KEY,
            platform TEXT,
            author TEXT,
            title TEXT,
            like_flag INT DEFAULT 0,
            dislike_flag INT DEFAULT 0,
            watches INT DEFAULT 0,
            skips INT DEFAULT 0,
            total_watch_ms INT DEFAULT 0,
            last_at REAL
        );

        CREATE TABLE IF NOT EXISTS tag_weights (
            tag TEXT PRIMARY KEY,
            weight REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS author_weights (
            author_key TEXT PRIMARY KEY,
            weight REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cat_weights (
            cat TEXT PRIMARY KEY,
            weight REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        );
        """
    )
    conn.commit()
    _CONN = conn
    _CONN_DB_PATH = path
    return conn


def _clamp(v, lo=-_CLAMP_W, hi=_CLAMP_W):
    return lo if v < lo else (hi if v > hi else v)


def _to_float(v, default=0.0):
    try:
        if v is None:
            return default
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def extract_tags(title):
    """从标题提取细粒度特征标签（最多 24 个，去重保序）。

    - #话题词#：优先级 3（最强语义信号）
    - 英文/数字单词（>=2字符，小写）：优先级 2（纯数字仅保留 2~4 位）
    - 去话题后的连续中文 bigram 滑窗：优先级 1（过滤虚词首尾/停用组合）
    排序键为 -(priority + 0.1*出现频次(上限5))，同分按首次出现位置。
    """
    if not title:
        return []
    text = str(title)
    scores = {}
    first_pos = {}

    def _add(tag, prio, pos):
        if not tag or len(tag) > 24:
            return
        cur = scores.get(tag)
        if cur is None:
            scores[tag] = [prio, 1]
            first_pos[tag] = pos
        else:
            if prio > cur[0]:
                cur[0] = prio
            cur[1] += 1

    spans = []
    for m in _HASHTAG_RE.finditer(text):
        tag = m.group(1).strip().strip("，。！？,.!?")
        _add(tag, 3.0, m.start())
        spans.append((m.start(), m.end()))

    # 去掉话题片段，避免话题词重复拆成 bigram 刷权重
    clean_chars = list(text)
    for s, e in spans:
        for i in range(s, e):
            clean_chars[i] = " "
    clean = "".join(clean_chars)

    for m in _CJK_RUN_RE.finditer(clean):
        run = m.group(0)
        base = m.start()
        for i in range(max(0, len(run) - 1)):
            bg = run[i:i + 2]
            if bg in _STOP_BIGRAMS or bg[0] in _STOP_PREFIX or bg[1] in _STOP_SUFFIX:
                continue
            _add(bg, 1.0, base + i)

    for m in _WORD_RE.finditer(clean):
        w = m.group(0).lower()
        if len(w) >= 2 and (not w.isdigit() or 2 <= len(w) <= 4):
            _add(w, 2.0, m.start())

    ranked = sorted(
        scores.items(),
        key=lambda kv: (-(kv[1][0] + 0.1 * min(kv[1][1], 5)), first_pos[kv[0]])
    )
    return [tag for tag, _ in ranked[:_MAX_TAGS_PER_ITEM]]


def extract_categories(title, tags=None):
    """命中 title 或 tags 任一关键词即算候选类别（一条可属多类，每类只记一次，按 CATEGORIES 顺序返回）。"""
    text = (str(title or "") + " " + " ".join(tags or [])).lower()
    if not text.strip():
        return []
    out = []
    for cat, pats in _CAT_PATTERNS.items():
        for pat in pats:
            if pat.search(text):
                out.append(cat)
                break
    return out


def _event_deltas(etype, watch_ms, duration):
    """返回本次事件对 (标签, 作者, 类别) 的权重增量 (dtag, dauthor, dcat)。"""
    ratio = (watch_ms / 1000.0 / duration) if duration > 0 else 0.0
    if etype == "skip":
        # watch_ms < 2500 秒划强负；看得稍久的 skip 算中性略负
        if watch_ms < 2500:
            return -0.18, -0.25, -0.25
        return -0.05, -0.08, -0.08
    if etype == "watch":
        # 类别维度重点强化隐式观看信号：看满 8s 或完播 >=0.4 明确加分，看完 80% 再加一档
        if ratio >= 0.8 and watch_ms >= 3000:
            dcat = 0.40
        elif watch_ms >= 8000 or ratio >= 0.4:
            depth = max(min(1.0, ratio), min(1.0, watch_ms / 20000.0))
            dcat = 0.15 + 0.15 * depth
        else:
            dcat = 0.05  # 短看也给极轻正反馈，区分于秒划负反馈
        if watch_ms >= 6000 or ratio >= 0.3:
            depth = max(min(1.0, ratio), min(1.0, watch_ms / 20000.0))
            dtag = 0.15 + 0.20 * depth  # +0.15~+0.35
            return dtag, dtag * 1.5, dcat
        return 0.08, 0.12, dcat  # 普通观看基础 +0.08
    if etype == "like":
        return 0.5, 0.8, 0.4
    if etype == "fav":
        return 0.6, 0.9, 0.6
    if etype == "open":
        return 0.6, 0.9, 0.5
    if etype == "dislike":
        return -0.6, -1.2, -0.8
    if etype == "unlike":
        return -0.5, -0.8, -0.4
    return 0.0, 0.0, 0.0


def _bump_weight(table, key_col, key, delta, now):
    """单行 upsert + 按距上次更新间隔的小时数衰减旧权重 + clamp [-8, +8]。须在锁内调用。"""
    row = _CONN.execute(
        f"SELECT weight, updated_at FROM {table} WHERE {key_col}=?", (key,)
    ).fetchone()
    if row is None:
        new_w = _clamp(delta)
        _CONN.execute(
            f"INSERT INTO {table} ({key_col}, weight, updated_at) VALUES (?, ?, ?)",
            (key, new_w, now),
        )
    else:
        old_w, upd_at = row[0] or 0.0, row[1] or now
        hours = max(0.0, (now - upd_at) / 3600.0)
        decayed = old_w * (_DECAY_PER_HOUR ** min(hours, 72.0))
        new_w = _clamp(decayed + delta)
        _CONN.execute(
            f"UPDATE {table} SET weight=?, updated_at=? WHERE {key_col}=?",
            (new_w, now, key),
        )


def record_event(ev):
    """记录一次用户行为事件并更新标签/作者/类别画像。

    ev 兼容键：platform/p、id、type(watch/skip/like/unlike/fav/dislike/open)、
    watch_ms(毫秒)、duration(秒)、author、title。
    返回 {"ok": True} 或 {"ok": False, "err": "缺 platform/id"}。
    """
    if not isinstance(ev, dict):
        return {"ok": False, "err": "缺 platform/id"}
    p = ev.get("platform") or ev.get("p")
    raw_id = ev.get("id")
    if not p or raw_id is None or str(raw_id) == "":
        return {"ok": False, "err": "缺 platform/id"}
    p = str(p)
    item_key = f"{p}:{raw_id}"
    etype = str(ev.get("type") or "watch")
    watch_ms = max(0.0, _to_float(ev.get("watch_ms"), 0.0))
    duration = max(0.0, _to_float(ev.get("duration"), 0.0))
    author = str(ev.get("author") or "").strip()
    title = str(ev.get("title") or "").strip()
    now = time.time()

    dtag, dauthor, dcat = _event_deltas(etype, watch_ms, duration)
    tags = extract_tags(title)
    cats = extract_categories(title, tags) if dcat else []

    with _LOCK:
        conn = _get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO events (item_key, platform, type, value, watch_ms, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (item_key, p, etype, dtag, watch_ms, now),
            )
            # 流水表滚动裁剪：最多保留最近 _MAX_EVENTS 行（按自增主键删最老，走索引极快）
            max_id = cur.lastrowid or 0
            if max_id > _MAX_EVENTS:
                conn.execute("DELETE FROM events WHERE id <= ?", (max_id - _MAX_EVENTS,))

            # item_feedback 聚合：INSERT OR IGNORE 后 UPDATE，跨版本 SQLite 均兼容
            conn.execute(
                "INSERT OR IGNORE INTO item_feedback "
                "(item_key, platform, author, title, like_flag, dislike_flag, watches, skips, total_watch_ms, last_at) "
                "VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, ?)",
                (item_key, p, author, title, now),
            )
            like_flag = 1 if etype == "like" else None
            if etype == "unlike":
                like_flag = 0
            dislike_flag = None
            if etype == "dislike":
                dislike_flag = 1
                like_flag = 0  # 点踩同时清赞
            elif etype in ("like", "fav"):
                dislike_flag = 0  # 点赞/收藏清踩

            conn.execute(
                "UPDATE item_feedback SET "
                "author = CASE WHEN ? != '' THEN ? ELSE author END, "
                "title = CASE WHEN ? != '' THEN ? ELSE title END, "
                "like_flag = CASE WHEN ? IS NOT NULL THEN ? ELSE like_flag END, "
                "dislike_flag = CASE WHEN ? IS NOT NULL THEN ? ELSE dislike_flag END, "
                "watches = watches + ?, skips = skips + ?, "
                "total_watch_ms = total_watch_ms + ?, last_at = ? "
                "WHERE item_key = ?",
                (
                    author, author, title, title,
                    like_flag, like_flag, dislike_flag, dislike_flag,
                    1 if etype == "watch" else 0,
                    1 if etype == "skip" else 0,
                    int(watch_ms), now, item_key,
                ),
            )

            if dtag and tags:
                for t in tags:
                    _bump_weight("tag_weights", "tag", t, dtag, now)
            if dauthor and author:
                _bump_weight("author_weights", "author_key", f"{p}:{author}", dauthor, now)
            if dcat and cats:
                for c in cats:
                    _bump_weight("cat_weights", "cat", c, dcat, now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True}


def record_search(query):
    """记录用户主动搜索关键词：强兴趣信号，标签权重 +0.7、命中类别权重 +0.8（含衰减与截断）。

    不写入 events 流水（不改变观看/事件计数），只强化画像。返回 {"ok": True}。
    """
    q = str(query or "").strip()
    if q:
        tags = extract_tags(q)
        # 极短 query（如单字「猫」）提不出 bigram 时把 query 本身作为标签补入
        if q not in tags and len(q) <= 12:
            tags.append(q)
        cats = extract_categories(q, tags)
        now = time.time()
        with _LOCK:
            conn = _get_conn()
            try:
                for t in tags[:_MAX_TAGS_PER_ITEM]:
                    _bump_weight("tag_weights", "tag", t, 0.7, now)
                for c in cats:
                    _bump_weight("cat_weights", "cat", c, 0.8, now)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    return {"ok": True}


def _squash_interest(x):
    """tanh 平滑压缩到 (-2.5, +2.5) 开区间。"""
    return 2.5 * math.tanh(x / 2.5)


def rank(cands, count=20, plat_weights=None):
    """对候选短视频做多目标打分 + 兴趣/类别修正 + 探索利用 + MMR 多样性重排。

    不修改调用方 dict（返回浅拷贝新列表），不 shuffle 破坏平台原生序。
    """
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 20
    if count <= 0 or not cands:
        return []
    pw_map = dict(_DEFAULT_PLAT_WEIGHTS if plat_weights is None else plat_weights)

    # 1) 去重（同 (platform, id) 只留第一次出现），统计平台内序号作为缺省 _native_rank
    dedup = []
    seen_keys = set()
    plat_counter = {}
    for it in cands:
        if not isinstance(it, dict):
            continue
        p = str(it.get("platform") or "")
        raw_id = it.get("id")
        if not p or raw_id is None or str(raw_id) == "":
            continue
        dkey = (p, str(raw_id))
        if dkey in seen_keys:
            continue
        seen_keys.add(dkey)
        idx_in_plat = plat_counter.get(p, 0)
        plat_counter[p] = idx_in_plat + 1
        nr = it.get("_native_rank")
        if isinstance(nr, (int, float)) and not isinstance(nr, bool) and not math.isnan(nr) and nr >= 0:
            native_rank = float(nr)
        else:
            native_rank = float(idx_in_plat)
        item_key = f"{p}:{raw_id}"
        author = str(it.get("author") or "").strip()
        title = str(it.get("title") or "")
        duration = max(0.0, _to_float(it.get("duration"), 0.0))
        likes = max(0.0, _to_float(it.get("likes"), 0.0))
        tags = extract_tags(title)
        cats = extract_categories(title, tags)

        base = pw_map.get(p, 1.0) * (
            0.85 / (1.0 + 0.12 * native_rank)
            + 0.15 * min(1.0, math.log1p(likes) / 12.0)
        )
        dedup.append({
            "item": it,
            "platform": p,
            "id": str(raw_id),
            "item_key": item_key,
            "author": author,
            "author_key": f"{p}:{author}" if author else "",
            "tags": tags,
            "cats": cats,
            "duration": duration,
            "base": base,
        })

    if not dedup:
        return []

    # 2) 读取画像与反馈快照（锁内一次性读完，释放锁后纯内存计算，减少持锁时间）
    with _LOCK:
        conn = _get_conn()
        tag_w = dict(conn.execute("SELECT tag, weight FROM tag_weights").fetchall())
        author_w = dict(conn.execute("SELECT author_key, weight FROM author_weights").fetchall())
        cat_w = dict(conn.execute("SELECT cat, weight FROM cat_weights").fetchall())
        fb = {}
        keys = [d["item_key"] for d in dedup]
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT item_key, like_flag, dislike_flag, watches, skips "
                f"FROM item_feedback WHERE item_key IN ({ph})", chunk
            ).fetchall()
            for r in rows:
                fb[r[0]] = r

    # 3) 单条打分：base + 标签/作者兴趣 + 类别兴趣 + 显式/隐式反馈 + 短视频时长倾向 + 探索加成 + jitter
    normal_pool = []
    disliked_pool = []
    for d in dedup:
        _, like_flag, dislike_flag, watches, skips = (fb.get(d["item_key"]) or (0, 0, 0, 0, 0))
        tw = [tag_w[t] for t in d["tags"] if t in tag_w and abs(tag_w[t]) > 1e-6][:12]
        tag_avg = (sum(tw) / len(tw)) if tw else 0.0
        aw = author_w.get(d["author_key"], 0.0) if d["author_key"] else 0.0
        interest = _squash_interest(tag_avg + 0.6 * aw)

        cw = [cat_w[c] for c in d["cats"] if c in cat_w]
        cat_avg = (sum(cw) / len(cw)) if cw else 0.0
        cat_interest = _CAT_SCORE_SHARE * _squash_interest(cat_avg)

        # 主导类别：命中类别中画像权重最高者（用于连续疲劳判断）
        dominant_cat = None
        if d["cats"]:
            dominant_cat = max(d["cats"], key=lambda c: (cat_w.get(c, 0.0), -d["cats"].index(c)))

        fb_adj = 0.0
        if like_flag:
            fb_adj += 0.8
        if watches >= 1:
            fb_adj -= 1.2 * min(3, watches)
        if skips >= 1:
            fb_adj -= 0.4 * skips

        dur = d["duration"]
        if dur > 420:
            dur_adj = -0.5
        elif dur > 180:
            dur_adj = -0.25 * (dur - 180) / 240.0
        else:
            dur_adj = 0.0

        # 探索：没见过的作者 或 标签无权重历史（低画像确定性方向）给探索加成
        known_tags = sum(1 for t in d["tags"] if t in tag_w and abs(tag_w[t]) > 0.15)
        is_new_author = bool(d["author_key"]) and d["author_key"] not in author_w
        explore_eligible = is_new_author or known_tags <= max(1, len(d["tags"]) // 5)
        explore_bonus = 0.0
        if is_new_author:
            explore_bonus += 0.22
        if known_tags == 0:
            explore_bonus += 0.18

        score = base + interest + cat_interest + fb_adj + dur_adj + explore_bonus + random.uniform(0.0, _JITTER_MAX)
        d["score"] = score
        d["dominant_cat"] = dominant_cat
        d["dominant_cat_w"] = cat_w.get(dominant_cat, 0.0) if dominant_cat else 0.0
        d["dislike"] = bool(dislike_flag)
        d["explore_eligible"] = explore_eligible
        if d["dislike"]:
            d["score"] -= 3.0  # 兜底放行时点踩项也大幅沉底
            disliked_pool.append(d)
        else:
            normal_pool.append(d)

    target = min(count, len(normal_pool) if len(normal_pool) >= count else len(dedup))
    # 硬过滤点踩项：除非未点踩候选不足 count 的一半，否则绝不进结果
    allow_disliked = len(normal_pool) < count / 2.0
    pool = list(normal_pool)
    if allow_disliked and target > len(pool):
        pool.extend(disliked_pool)
        target = min(count, len(pool))

    # 4) 贪心 MMR 重排 + 10% 探索席位 + 同作者批次上限 2 + 非强偏好类别连续疲劳衰减
    n_explore = int(round(count * _EXPLORE_RATIO)) if count >= 10 else 0
    explore_quota = min(n_explore, max(0, len(pool) // 4))
    selected = []
    rem = list(pool)
    author_cnt = {}
    plat_streak = 0
    last_plat = None
    last_author_key = None
    last_dom_cat = None
    cat_streak = 0

    while rem and len(selected) < target:
        pos = len(selected)
        # 探索席位均匀分布：每 10 条里的第 6 条（pos = 5, 15, 25...）
        want_explore = explore_quota > 0 and (pos % 10 == 5)

        # 批次内同 (platform, author) 最多 2 条：优先在未达上限候选里挑（全达上限才放宽以保证返回条数）
        cap_avail = [d for d in rem if author_cnt.get((d["platform"], d["author"]), 0) < 2]
        cand_view = cap_avail if cap_avail else rem
        if want_explore:
            exp_avail = [d for d in cand_view if d["explore_eligible"]]
            if exp_avail:
                cand_view = exp_avail
                explore_quota -= 1

        best_d = None
        best_g = -1e18
        for d in cand_view:
            p, akey = d["platform"], d["author_key"]
            ac = author_cnt.get((p, d["author"]), 0)
            pen = 0.5 * ac
            if last_author_key and akey and akey == last_author_key:
                pen += 0.8  # 相邻不同作者（强罚）
            if last_plat is not None and p == last_plat:
                pen += 0.12
                if plat_streak >= 2:
                    pen += 0.35  # 连续同平台连发惩罚（硬约束优先级第三）
            dcat = d["dominant_cat"]
            if dcat and dcat == last_dom_cat and cat_streak >= _CAT_FATIGUE_STREAK:
                if d["dominant_cat_w"] <= _CAT_FATIGUE_PROTECT_W:
                    pen += _CAT_FATIGUE_PENALTY
            g = d["score"] - pen
            if g > best_g:
                best_g = g
                best_d = d

        rem.remove(best_d)
        selected.append(best_d)
        akey = (best_d["platform"], best_d["author"])
        author_cnt[akey] = author_cnt.get(akey, 0) + 1
        if best_d["platform"] == last_plat:
            plat_streak += 1
        else:
            plat_streak = 1
            last_plat = best_d["platform"]
        if best_d["dominant_cat"] and best_d["dominant_cat"] == last_dom_cat:
            cat_streak += 1
        else:
            cat_streak = 1
            last_dom_cat = best_d["dominant_cat"]
        last_author_key = best_d["author_key"]

    return [dict(d["item"]) for d in selected]


def stats():
    """画像轻量统计：前 15 非零标签（按绝对权重）、前 10 作者、前 10 偏好类别、事件/点赞/点踩/观看计数。"""
    with _LOCK:
        conn = _get_conn()
        trows = conn.execute("SELECT tag, weight FROM tag_weights WHERE ABS(weight) > 0.000001").fetchall()
        arows = conn.execute("SELECT author_key, weight FROM author_weights WHERE ABS(weight) > 0.000001").fetchall()
        crows = conn.execute("SELECT cat, weight FROM cat_weights WHERE ABS(weight) > 0.000001").fetchall()
        trows.sort(key=lambda r: (-abs(r[1]), r[0]))
        arows.sort(key=lambda r: (-abs(r[1]), r[0]))
        crows.sort(key=lambda r: (-abs(r[1]), r[0]))
        tags = [{"tag": r[0], "weight": round(r[1], 3)} for r in trows[:15]]
        authors = []
        for key, w in arows[:10]:
            p, _, a = key.partition(":")
            authors.append({"author": a, "platform": p, "weight": round(w, 3)})
        cats = [{"cat": r[0], "weight": round(r[1], 3)} for r in crows[:10]]
        events_n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        likes_n = conn.execute("SELECT COUNT(*) FROM item_feedback WHERE like_flag=1").fetchone()[0]
        dislikes_n = conn.execute("SELECT COUNT(*) FROM item_feedback WHERE dislike_flag=1").fetchone()[0]
        watches_n = conn.execute("SELECT COUNT(*) FROM events WHERE type='watch'").fetchone()[0]
    return {
        "ok": True,
        "tags": tags,
        "authors": authors,
        "categories": cats,
        "events": int(events_n),
        "likes": int(likes_n),
        "dislikes": int(dislikes_n),
        "watches": int(watches_n),
    }


def reset():
    """清空所有画像与事件数据（保留表结构与连接可用）。"""
    with _LOCK:
        conn = _get_conn()
        try:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM item_feedback")
            conn.execute("DELETE FROM tag_weights")
            conn.execute("DELETE FROM author_weights")
            conn.execute("DELETE FROM cat_weights")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True}
