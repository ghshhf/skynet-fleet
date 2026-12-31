"""fleet.zen_gate —— 本机 zen-gate（Lamp Guide）网关直连：库 + CLI。

## 为什么要有这么一层

本机 `127.0.0.1:8787` 起的是 Lamp Guide 的 zen-gate：OpenAI 兼容聚合网关，
52 个模型挂在一个端口后面。能直连不代表好直连，直接 curl 会踩三个坑：

1. **未知模型返 401，不返 404**。401 在 HTTP 里是「鉴权」，脚本一看就去翻 key、
   换 key，方向全错——真实原因只是模型名拼错（或少了 `(light)` 尾巴）。
   本层先**预检**：`/v1/models` 拿清单比对，没对上直接报 `unknown_model`，
   根本不发请求；万一网关仍回 401，再按 body 里有没有「模型」二字判一次，
   绝不混成 `auth`。
2. **它自己不返 429**。限流发生在网关内部换上游：表现出来是 200 + 空正文、
   或干脆等到超时，而不是一个干净的 429。所以「收到 429 再退避」这条常规
   路径在这里是空的。本层把「空正文 / 超时 / 5xx / 连接断」一律视为可重试：
   先原地重试一次（超时放宽 50%），再把备用模型拉起来接着跑。
3. **延迟从 1.6s 飘到 25s**。同一个模型，问「回一个字」4.5s，问长材料 25s 也
   正常。固定 30s 两头不讨好：小请求白等、大请求被腰斩。本层按**输入规模
   分档**（fast/normal/slow/xl），再用 `probe` 实测延迟把档位抬到
   「实测 × 4 + 5s」，重试再放宽。

key 只从 `%APPDATA%\\zen-gate\\config.json` 的 `mainKey` 运行时读取：不进代码、
不进日志、不进产物；所有对外字符串都过 `redact()`。**只读**网关，不重启它。

## 给脚本用（返回结构化 dict，永不抛网络异常）

    from fleet.zen_gate import ask, ask_many, probe
    r = ask("用一句话解释 QUIC", model="deepseek-v4.1-flash-free")
    r["ok"], r["text"], r["attempts"]

失败也是 dict：`{"ok": False, "error": {"kind", "message", "status"}, "attempts": [...]}`，
`kind ∈ unknown_model / auth / timeout / empty / upstream / rate_limited / blocked /
connection / bad_request / config`。429 时信封里还会带 `suggestions`（网关点名的可用模型）；
403（RegionError）算 `blocked`——只换模型，不算整单失败。

## CLI（`python -m fleet.zen_gate` 或 `python tools/zen.py`）

    ask     <问题> [-m 模型] [--file 文件 ...] [--chunk N] [--stream]
                    [--json-mode] [--text] [--fallback N] [--retries N]
    fanout  <问题> --models a,b,c        # 同一问题多模型并行
    probe   [--only PAT] [--concurrency 4] [--rounds 2] [--out 路径]
    models  [--only PAT] [--refresh]

输出约定：默认 stdout 打 JSON 信封（脚本直接 `json.loads`）；`--text` 只打正文；
`--stream` 边流边打正文、摘要走 stderr（此时 stdout 不是 JSON，脚本别混用）。
"""
import argparse
import concurrent.futures
import difflib
import fnmatch
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8787"
CONFIG_ENV = "ZEN_GATE_CONFIG"
BASE_ENV = "ZEN_GATE_BASE"
MANIFEST_ENV = "ZEN_GATE_MANIFEST"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST_DEFAULT = os.path.join(_ROOT, "var", "zen_gate_models.json")

# 退出码：调用方按码分流，别自己再猜字符串
EXIT = {
    "ok": 0, "generic": 1, "config": 2, "unknown_model": 3, "auth": 4,
    "timeout": 5, "empty": 6, "upstream": 7, "connection": 8,
    "bad_request": 9, "bad_args": 10, "rate_limited": 11, "blocked": 12,
}

# 分档超时（秒）：按「输入字符数」定档，再被实测延迟抬升。
# 为什么是这几档：小问 2k 字符内实测 1.6~8s，45s 足够三次心跳；
# 8k 级材料 10~20s；再往上（整份文件）会碰 25s 的慢上游，给到 180s 顶。
TIERS = (
    (2_000, "fast", 20.0),
    (12_000, "normal", 45.0),
    (48_000, "slow", 90.0),
    (None, "xl", 180.0),
)

_RETRYABLE = ("timeout", "empty", "upstream", "connection")

# 本机回环永远不该走代理：fleet/__init__ 会按「家有代理」装全局 opener，
# 那条路对 localhost 只会添乱（系统代理一停就是 10061）。这里自建直连 opener。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_MODELS_CACHE = {"ts": 0.0, "base": "", "data": None}
_CACHE_TTL = 300.0
_LOCK = threading.Lock()

# 日志里绝不许出现的东西：显式 key + 任何 Bearer/长 token 串
_KEY = {"value": ""}


class GateError(Exception):
    """网关层错误：kind 决定能不能重试、调用方怎么处理。"""

    def __init__(self, kind, message, detail="", status=0, retryable=None, model="",
                 suggestions=None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.detail = detail
        self.status = status
        self.retryable = (kind in _RETRYABLE) if retryable is None else retryable
        self.model = model
        # 429 时网关会在 error.suggestions 里点名「现在还能用」的模型，直接拿来当备选
        self.suggestions = list(suggestions or [])

    def as_dict(self):
        d = {"kind": self.kind, "message": self.message,
             "detail": self.detail, "status": self.status,
             "retryable": self.retryable}
        if self.suggestions:
            d["suggestions"] = self.suggestions
        return d


# ---------------------------------------------------------------- 脱敏 / key

def mask_key(key):
    """给人看的 key 指纹：前缀 + 长度，够判断「换没换 key」，不够拿去用。"""
    if not key:
        return "<空>"
    return "%s***%d位" % (key[:3], len(key))


def redact(text, key=None):
    """把 key 与任何 Bearer/长随机串打码。宁可多打，不可漏放。"""
    s = str(text)
    for k in (key, _KEY["value"]):
        if k and len(k) >= 8:
            s = s.replace(k, "<已打码>")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1<已打码>", s)
    s = re.sub(r"\b[A-Za-z0-9_\-]{32,}\b", "<已打码>", s)
    return s


def config_path(explicit=None):
    """zen-gate 配置的位置。只读，不写、不备份、不碰网关进程。"""
    if explicit:
        return explicit
    env = os.environ.get(CONFIG_ENV)
    if env:
        return env
    appdata = os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, "zen-gate", "config.json")
    return os.path.expanduser("~/.config/zen-gate/config.json")


def load_config(path=None):
    p = config_path(path)
    try:
        with open(p, encoding="utf-8-sig") as f:
            obj = json.load(f)
    except FileNotFoundError:
        raise GateError("config", "找不到 zen-gate 配置：%s" % p,
                        detail="Lamp Guide 没装或没跑过？本工具只读配置，不重启它")
    except ValueError as e:
        raise GateError("config", "zen-gate 配置不是合法 JSON：%s" % p,
                        detail=redact(str(e)))
    if not isinstance(obj, dict):
        raise GateError("config", "zen-gate 配置根必须是 JSON 对象：%s" % p)
    return obj


def load_key(path=None):
    """运行时读 mainKey：不缓存到文件、不进参数、不进日志。"""
    cfg = load_config(path)
    key = (cfg.get("mainKey") or "").strip()
    if not key:
        raise GateError("config", "zen-gate 配置里没有 mainKey：%s" % config_path(path))
    _KEY["value"] = key
    return key


def base_url(explicit=None, cfg_path=None):
    """网关地址：显式参数 > 环境变量 > 配置里的 port > 8787。"""
    if explicit:
        return explicit.rstrip("/")
    env = os.environ.get(BASE_ENV)
    if env:
        return env.rstrip("/")
    try:
        port = int((load_config(cfg_path) or {}).get("port") or 0)
    except Exception:
        port = 0
    return "http://127.0.0.1:%d" % (port or 8787)


def key_fingerprint(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------- 日志

def _log(msg, quiet=False, key=None):
    if quiet:
        return
    try:
        sys.stderr.write("[zen] " + redact(msg, key) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP 层

def _http_error(code, raw, model=""):
    """把网关的 HTTP 错误翻成 GateError —— 关键是别把「未知模型」当鉴权。"""
    body = redact(raw)
    msg, sug = "", []
    try:
        obj = json.loads(raw)
        err = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
            sug = [str(x) for x in (err.get("suggestions") or []) if x]
        elif isinstance(err, str):
            msg = err
    except ValueError:
        msg = raw[:200]
    low = msg.lower()
    if code == 404:
        kind = "unknown_model"
    elif code == 401:
        # zen-gate 对未知模型的原文：「此模型需要配置渠道 API Key」，
        # 与真正的「missing API key」同为 401 —— 只能靠正文区分。
        if ("模型" in msg) or ("model" in low) or ("渠道" in msg):
            kind = "unknown_model"
        else:
            kind = "auth"
    elif code == 400 or code == 413:
        kind = "bad_request"
    elif code == 403:
        # 实测原文：{"type":"RegionError","message":"This model is not available
        # in your country"} —— 是「这个模型在你这儿不能用」，换模型即可，
        # 不该像 bad_request 那样整单放弃。
        kind = "blocked"
    elif code == 429:
        # 它一般不造 429，但会把上游的「Free usage limit」原样透传上来，
        # 还附一份 suggestions（现在还能用的模型）—— 这份清单比我们自己猜的备用好。
        kind = "rate_limited"
    else:
        kind = "upstream" if code >= 500 else "bad_request"
    hint = ""
    if kind == "unknown_model":
        hint = "（网关把未知模型报成 401，这不是 key 的问题）"
    elif kind == "rate_limited" and ("promotion" in low or "free usage" in low):
        hint = "（免费推广额度用完：这是网关全局状态，不是某个模型坏了，也不是 key 失效）"
    return GateError(kind, "HTTP %d%s" % (code, ("：" + msg) if msg else ""),
                     detail=body[:400] + hint, status=code, model=model,
                     suggestions=sug)


def _open(path, payload, key, base, timeout, stream=False):
    url = base.rstrip("/") + path
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET", headers={
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "Authorization": "Bearer " + key,
    })
    try:
        return _OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise _http_error(e.code, e.read().decode("utf-8", "replace"))
    except (socket.timeout, TimeoutError):
        raise GateError("timeout", "请求超时（%.1fs）" % timeout,
                        detail="网关延迟会从 1.6s 飘到 25s，超时已按输入规模分档")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise GateError("timeout", "请求超时（%.1fs）" % timeout)
        raise GateError("connection", "连不上网关：%s" % reason,
                        detail="确认 Lamp Guide 在跑（本工具不会去重启它）")
    except OSError as e:
        raise GateError("connection", "网络错误：%s" % e)


def _read_json(resp):
    raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError:
        raise GateError("upstream", "网关返回的不是 JSON：%s" % redact(raw[:200]))


def list_models(base=None, key=None, refresh=False, timeout=15.0):
    """模型清单（带 300s 进程内缓存）。预检的唯一真源。"""
    base = base or base_url()
    key = key or load_key()
    with _LOCK:
        fresh = (not refresh and _MODELS_CACHE["data"] is not None
                 and _MODELS_CACHE["base"] == base
                 and time.time() - _MODELS_CACHE["ts"] < _CACHE_TTL)
        if fresh:
            return _MODELS_CACHE["data"]
    resp = _open("/v1/models", None, key, base, timeout)
    obj = _read_json(resp)
    data = obj.get("data") if isinstance(obj, dict) else None
    if not isinstance(data, list):
        raise GateError("upstream", "模型清单结构不认识（没有 data 数组）")
    with _LOCK:
        _MODELS_CACHE.update({"ts": time.time(), "base": base, "data": data})
    return data


def model_ids(base=None, key=None, refresh=False):
    return [str(m.get("id")) for m in list_models(base=base, key=key, refresh=refresh)]


def ensure_model(model, base=None, key=None, refresh_on_miss=True):
    """预检：模型不在清单里就直接失败，别让网关的 401 冒充鉴权错误。"""
    ids = model_ids(base=base, key=key)
    if model in ids:
        return model
    if refresh_on_miss:                      # 清单一小时一变，miss 时重拉一次再说
        ids = model_ids(base=base, key=key, refresh=True)
        if model in ids:
            return model
    near = difflib.get_close_matches(model, ids, n=3, cutoff=0.4)
    tip = ("；最接近：%s" % "、".join(near)) if near else ""
    raise GateError("unknown_model",
                    "网关没有模型「%s」（共 %d 个）%s" % (model, len(ids), tip),
                    detail="先 `python -m fleet.zen_gate models` 看清单；"
                           "网关对未知模型返 401，但那是模型名问题，不是 key")


# ---------------------------------------------------------------- 模型挑选 / 超时

def manifest_path(explicit=None):
    return explicit or os.environ.get(MANIFEST_ENV) or MANIFEST_DEFAULT


def load_manifest(path=None):
    p = manifest_path(path)
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _latency_map(manifest):
    out = {}
    for m in (manifest or {}).get("models") or []:
        if m.get("ok") and m.get("latency_ms"):
            out[m["id"]] = float(m["latency_ms"])
    return out


def pick_model(manifest=None, base=None, key=None):
    """没指定模型时挑一个：清单里最快能用的优先，其次网关清单首个裸模型。

    清单会过期 —— 实测网关的模型 ID 会整批换名（`kilo-auto/free` 换成了
    `aggregate/auto`）。所以这里拿当前清单求交集，别把已下架的名字递出去。
    """
    man = manifest if manifest is not None else load_manifest()
    order = [i for i in (man or {}).get("fallback_order") or [] if i]
    ids = []
    try:
        ids = model_ids(base=base, key=key)
    except GateError:
        ids = []
    if ids:
        order = [i for i in order if i in ids]
    if order:
        return order[0]
    plain = [i for i in ids if "(" not in i]
    if plain:
        return plain[0]
    if ids:
        return ids[0]
    raise GateError("connection", "网关没有返回任何模型", detail="确认 Lamp Guide 在跑")


def tier_for(chars):
    """输入规模 -> (档名, 基础超时秒)。"""
    for limit, name, secs in TIERS:
        if limit is None or chars <= limit:
            return name, secs
    return "xl", 180.0


def timeout_for(chars, measured_ms=None, attempt=0, ceiling=None):
    """分档超时，并按实测延迟与重试次数放宽。

    逻辑：基础档位不够「实测 × 4 + 5s」时用后者（慢模型配大超时，
    免得 25s 的慢上游每次都被 20s 砍掉）；重试再 ×1.5（上游换了一次，
    这一次大概率更慢）。ceiling 是调用方显式上限。
    """
    _name, secs = tier_for(chars)
    if measured_ms:
        secs = max(secs, min(measured_ms / 1000.0 * 4.0 + 5.0, 180.0))
    secs = secs * (1.0 + 0.5 * max(0, attempt))
    if ceiling:
        secs = min(secs, float(ceiling))
    return round(secs, 1)


def fallbacks_for(model, count=2, manifest=None, base=None, key=None):
    """备用模型：清单里实测能用的，按延迟升序，排除自己。"""
    man = manifest if manifest is not None else load_manifest()
    order = [i for i in (man or {}).get("fallback_order") or [] if i and i != model]
    if not order:
        try:
            order = [i for i in model_ids(base=base, key=key) if i != model]
        except GateError:
            order = []
    return order[:max(0, count)]


# ---------------------------------------------------------------- 单次调用

def _chat_once(model, messages, key, base, timeout, stream=False, on_delta=None,
               max_tokens=None, temperature=None, json_mode=False):
    payload = {"model": model, "messages": messages, "stream": bool(stream)}
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    t0 = time.perf_counter()
    resp = _open("/v1/chat/completions", payload, key, base, timeout, stream=stream)
    served_by = resp.headers.get("X-Zen-Gate-Served-By") or ""
    req_id = resp.headers.get("X-Zen-Gate-Request-Id") or ""

    if not stream:
        obj = _read_json(resp)
        latency = (time.perf_counter() - t0) * 1000.0
        choice = (obj.get("choices") or [{}])[0] or {}
        msg = choice.get("message") or {}
        text = (msg.get("content") or "").strip()
        reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
        if not text:
            raise GateError(
                "empty",
                "网关返回 200 但正文为空（%s）" % ("只有 reasoning，%d 字" % len(reasoning)
                                                 if reasoning else "什么都没给"),
                detail="它自己不返 429——限流表现为空正文，按重试/换备用模型处理",
                model=model)
        return {"text": text, "reasoning": reasoning, "usage": obj.get("usage") or {},
                "served_by": served_by or obj.get("model") or model,
                "response_model": obj.get("model") or "", "request_id": req_id,
                "latency_ms": round(latency, 1)}

    # SSE：逐行 data: {...}，delta.content 是正文，delta.reasoning* 是思考
    parts, reasoning_parts = [], []
    read = getattr(resp, "readline", None)
    try:
        while True:
            raw = read() if read else b""
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("error"):
                err = obj["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise _http_error(502, json.dumps({"error": {"message": msg}}), model)
            delta = ((obj.get("choices") or [{}])[0] or {}).get("delta") or {}
            piece = delta.get("content") or ""
            thought = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if thought:
                reasoning_parts.append(thought)
            if piece:
                parts.append(piece)
                if on_delta:
                    on_delta(piece)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    text = "".join(parts).strip()
    if not text:
        raise GateError("empty", "流式返回没有正文（可能只有思考片段）",
                        detail="按超时/空回重试策略处理", model=model)
    return {"text": text, "reasoning": "".join(reasoning_parts).strip(), "usage": {},
            "served_by": served_by or model, "response_model": "",
            "request_id": req_id,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1)}


# ---------------------------------------------------------------- 失败解析

def parse_json_answer(text):
    """从模型回复里抠 JSON：容忍 ```json 围栏和前后废话。"""
    if not text:
        return None
    s = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", s, re.S)
    if fence:
        s = fence.group(1).strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = s.find(opener), s.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(s[i:j + 1])
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------- 主入口 ask

def _build_messages(prompt, system=None, files=None, prefix=None):
    sections = []
    for path in files or []:
        text = read_text(path)
        sections.append("### 文件 %s\n%s" % (os.path.basename(str(path)), text))
    body = prompt or ""
    if sections:
        head = prefix or "下面是待处理的材料，请结合材料回答最后的问题："
        body = "\n\n".join(sections) + "\n\n" + head + "\n\n" + body
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": body})
    return msgs, body


def read_text(path):
    """读文件正文：优先复用 fleet.text（BOM/UTF-16/GBK 都能认）。"""
    try:
        from fleet import text as FT
        text = FT.read(str(path), default=None)
        if text is not None:
            return text
    except Exception:
        pass
    with open(str(path), encoding="utf-8", errors="replace") as f:
        return f.read()


def chunk_text(text, size=6000):
    """按段落切块，尽量不把句子劈开；单段超长才硬切。"""
    if not text:
        return [""]
    if size <= 0 or len(text) <= size:
        return [text]
    chunks, buf = [], ""
    for para in re.split(r"(?<=\n)\s*\n", text):
        while len(para) > size:                      # 一段就超长：硬切
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(para[:size])
            para = para[size:]
        if len(buf) + len(para) + 2 <= size:
            buf = (buf + "\n\n" + para).strip("\n") if buf else para
        else:
            chunks.append(buf)
            buf = para
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c.strip()] or [""]


def _attempt_record(model, ok, kind="", error="", latency_ms=None, tier="", timeout_s=0):
    rec = {"model": model, "ok": bool(ok)}
    if kind:
        rec["kind"] = kind
    if error:
        rec["error"] = error
    if latency_ms is not None:
        rec["latency_ms"] = latency_ms
    if tier:
        rec["tier"] = tier
    if timeout_s:
        rec["timeout_s"] = timeout_s
    return rec


def ask(prompt, model=None, system=None, files=None, base=None, key=None,
        stream=False, on_delta=None, json_mode=False, max_tokens=None,
        temperature=None, fallback=3, retries=1, timeout=None, quiet=True,
        precheck=True, manifest=None, chunk_chars=0, reduce=True,
        chunk_workers=2, prefix=None):
    """问一次，返回结构化信封（永不抛网络/网关异常，失败也在信封里）。

    fallback：主模型失败后最多换几个备用；retries：每个模型原地重试几次。
    网关不返 429，所以「空正文/超时」都走这条路，而不是等一个 429。
    """
    key = key or load_key()
    base = base or base_url()
    man = manifest if manifest is not None else load_manifest()
    msgs, body = _build_messages(prompt, system, files, prefix)
    envelope = {"ok": False, "requested_model": model, "model": "",
                "text": "", "data": None, "usage": {}, "served_by": "",
                "latency_ms": 0, "attempts": [], "gateway": base,
                "request_id": "", "prompt_chars": len(body)}

    # 长材料：切块 → 分段问 → 合并再问（chunk_chars<=0 时整段直发）
    if chunk_chars and chunk_chars > 0 and len(body) > chunk_chars:
        return _ask_chunked(prompt, model, system, body, base, key, json_mode,
                            max_tokens, temperature, fallback, retries, timeout,
                            quiet, chunk_chars, reduce, chunk_workers, man,
                            on_delta, stream)

    try:
        if model is None:
            model = pick_model(man, base=base, key=key)
            envelope["requested_model"] = model
            _log("未指定模型，按实测清单选最快的：%s" % model, quiet, key)
            envelope["auto_model"] = True
        if precheck:
            ensure_model(model, base=base, key=key)
    except GateError as e:
        envelope["error"] = e.as_dict()
        envelope["exit_code"] = EXIT.get(e.kind, 1)
        return envelope

    pending = [model] + fallbacks_for(model, fallback, man, base=base, key=key)
    measured = _latency_map(man).get(model)
    last = None
    tried = []
    rate_streak = 0
    budget = max(1, fallback) + 1 + 4          # 被 429 连锁推着换模型时别无限试

    # 备用模型也过滤一遍：清单可能过期，把已下架的模型塞进链路只会白打一次 401
    try:
        known_ids = set(model_ids(base=base, key=key))
        pending = [m for m in pending if m in known_ids]
    except GateError:
        known_ids = None

    while pending and len(tried) < budget:
        m = pending.pop(0)
        if m in tried:
            continue
        tried.append(m)
        for attempt in range(max(0, retries) + 1):
            tier, _base_secs = tier_for(len(body) + len(system or ""))
            tmo = timeout_for(len(body) + len(system or ""),
                              measured_ms=measured if m == model else None,
                              attempt=attempt, ceiling=timeout)
            try:
                res = _chat_once(m, msgs, key, base, tmo, stream=stream,
                                 on_delta=on_delta, max_tokens=max_tokens,
                                 temperature=temperature, json_mode=json_mode)
            except GateError as e:
                last = e
                envelope["attempts"].append(
                    _attempt_record(m, False, e.kind, redact(e.message, key),
                                    tier=tier, timeout_s=tmo))
                _log("模型 %s 第 %d 次失败：%s/%s" % (m, attempt + 1, e.kind, e.message), quiet, key)
                if e.kind in ("auth", "bad_request"):
                    envelope["error"] = e.as_dict()       # 全局性问题，换模型也没用
                    envelope["exit_code"] = EXIT.get(e.kind, 1)
                    return envelope
                if e.kind in ("unknown_model", "blocked"):
                    break                                  # 这个模型不可用，换下一个
                if e.kind == "rate_limited":
                    # 配额耗尽不是 0.5 秒能缓过来的：原地重试纯浪费，直接换。
                    # 网关自己给的 suggestions 是「现在真的还能用」的清单，优先插队；
                    # 但要过一遍真实清单 —— 实测它会建议一个网关里根本不存在的名字。
                    rate_streak += 1
                    _log("模型 %s 报限流（%s），换备用模型" % (m, e.status or "429"), quiet, key)
                    if e.suggestions:
                        usable_sug = [s for s in e.suggestions
                                      if known_ids is None or s in known_ids]
                        if len(usable_sug) < len(e.suggestions):
                            _log("忽略 %d 个不在网关清单里的建议"
                                 % (len(e.suggestions) - len(usable_sug)), quiet, key)
                        if usable_sug:
                            _log("网关建议改用：%s" % "、".join(usable_sug), quiet, key)
                            envelope.setdefault("suggestions", []).extend(usable_sug)
                            pending = [s for s in usable_sug
                                       if s not in tried and s not in pending] + pending
                        dropped = [s for s in e.suggestions if s not in usable_sug]
                        if dropped:
                            envelope.setdefault("suggestions_ignored", []).extend(dropped)
                    if rate_streak >= 3:
                        # 连着三个都 429 就不是单个模型的事：多半整条免费额度都满了。
                        # 再换下去只是把八次 429 打完，不如立刻如实报「配额满」。
                        last = GateError(
                            "rate_limited",
                            "连续 %d 个模型都被上游限流：当前免费配额已满" % rate_streak,
                            detail="这不是 key 问题；等一会儿再试，或跑 probe 刷新清单看哪个还活着",
                            status=429)
                        envelope["error"] = last.as_dict()
                        envelope["exit_code"] = EXIT["rate_limited"]
                        envelope["tried"] = list(tried)
                        return envelope
                    break
                if not e.retryable or attempt >= retries:
                    break
                time.sleep(min(0.5 * (attempt + 1), 2.0))   # 空回/超时：轻退避再试
                continue

            text = res["text"]
            if json_mode:
                data = parse_json_answer(text)
                if data is None:                           # 一次修复：让它只吐 JSON
                    fix = msgs + [{"role": "assistant", "content": text},
                                  {"role": "user", "content": "只输出合法 JSON，不要任何解释或围栏。"}]
                    try:
                        res2 = _chat_once(m, fix, key, base, tmo, stream=False,
                                          json_mode=True, max_tokens=max_tokens,
                                          temperature=0)
                        data = parse_json_answer(res2["text"])
                        if data is not None:
                            text, res = res2["text"], res2
                        envelope["attempts"].append(
                            _attempt_record(m, data is not None, "json_repair" if data is None else "",
                                            "" if data is not None else "修复后仍不是 JSON",
                                            latency_ms=res2["latency_ms"]))
                    except GateError as e:
                        envelope["attempts"].append(_attempt_record(m, False, "json_repair", e.message))
                envelope["data"] = data
                if data is None:
                    envelope["json_error"] = "模型没按 JSON 输出（原文已保留在 text）"

            envelope.update({
                "ok": True, "model": m, "text": text,
                "reasoning": res.get("reasoning") or "",
                "usage": res.get("usage") or {},
                "served_by": res.get("served_by") or m,
                "response_model": res.get("response_model") or "",
                "latency_ms": res.get("latency_ms") or 0,
                "request_id": res.get("request_id") or "",
                "tier": tier, "timeout_s": tmo,
                "attempts": envelope["attempts"] + [
                    _attempt_record(m, True, latency_ms=res.get("latency_ms"),
                                    tier=tier, timeout_s=tmo)],
                "fallback_used": m != model,
                "exit_code": 0,
            })
            if res.get("served_by") and res["served_by"] != m:
                envelope["routed_note"] = ("网关把它转给了 %s（smartRouting），"
                                           "看 served_by 而不是 requested_model"
                                           % res["served_by"])
            return envelope

    e = last or GateError("upstream", "没有可用模型")
    if rate_streak and e.kind in ("unknown_model", "empty"):
        # 兜底模型是 429 链的产物：真相是配额满，别让最后那个「模型不存在」顶罪
        e = GateError("rate_limited",
                      "备选模型都不可用（最后由 %s 结束），根因是上游限流" % e.kind,
                      detail="等配额恢复再试，或跑 probe 重刷清单找到此刻还活着的模型",
                      status=429)
    envelope["error"] = e.as_dict()
    envelope["exit_code"] = EXIT.get(e.kind, 1)
    envelope["tried"] = [a["model"] for a in envelope["attempts"]]
    return envelope


def _ask_chunked(prompt, model, system, body, base, key, json_mode, max_tokens,
                 temperature, fallback, retries, timeout, quiet, chunk_chars,
                 reduce, workers, man, on_delta, stream):
    """长材料：切块并行问，再把分段答案合并成最终回答。"""
    chunks = chunk_text(body, chunk_chars)
    out = {"ok": False, "requested_model": model, "model": model, "text": "",
           "data": None, "chunked": True, "chunk_chars": chunk_chars,
           "chunk_count": len(chunks), "chunks": [], "attempts": [],
           "usage": {}, "gateway": base, "prompt_chars": len(body)}
    _log("长材料 %d 字，切成 %d 块（%d 字/块）" % (len(body), len(chunks), chunk_chars), quiet, key)
    task = prompt or "请把这段材料概括成要点。"

    def _one(i_chunk):
        i, ch = i_chunk
        q = "（第 %d/%d 段）\n\n%s\n\n【要求】%s" % (i + 1, len(chunks), ch, task)
        r = ask(q, model=model, system=system, base=base, key=key, json_mode=False,
                max_tokens=max_tokens, temperature=temperature, fallback=fallback,
                retries=retries, timeout=timeout, quiet=True, precheck=False,
                manifest=man)
        return i, r

    answers = [None] * len(chunks)
    failures = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i, r in ex.map(_one, list(enumerate(chunks))):
            answers[i] = r
            out["attempts"].extend(r.get("attempts") or [])
            out["chunks"].append({"index": i, "chars": len(chunks[i]),
                                  "ok": bool(r.get("ok")),
                                  "model": r.get("model") or "",
                                  "text": r.get("text") or "",
                                  "error": (r.get("error") or {}).get("message", "")})
            if not r.get("ok"):
                failures += 1

    usable = [a for a in answers if a and a.get("ok")]
    if not usable:
        out["error"] = {"kind": "upstream", "message": "所有分块都失败了",
                        "detail": "先 probe 一遍模型，再 --fallback 加备用"}
        out["exit_code"] = EXIT["upstream"]
        return out

    if not reduce:
        text = "\n\n".join("【第 %d 段】\n%s" % (i + 1, a["text"]) for i, a in enumerate(answers) if a and a.get("ok"))
        if stream and on_delta:
            on_delta(text)
        out.update({"ok": True, "text": text, "model": usable[0].get("model") or model,
                   "failed_chunks": failures, "exit_code": 0})
        return out

    joined = "\n\n".join("【第 %d/%d 段】\n%s" % (i + 1, len(chunks), a["text"])
                         for i, a in enumerate(answers) if a and a.get("ok"))
    final_q = ("下面是同一份材料的分段处理结果，请按要求综合成最终答案"
               "（不要提「分段」，不要重复原文）：\n\n%s\n\n【要求】%s" % (joined, task))
    fin = ask(final_q, model=model, system=system, base=base, key=key,
              json_mode=json_mode, max_tokens=max_tokens, temperature=temperature,
              fallback=fallback, retries=retries, timeout=timeout, quiet=True,
              precheck=False, manifest=man, stream=stream, on_delta=on_delta)
    out["attempts"].extend(fin.get("attempts") or [])
    out["reduce"] = {"ok": bool(fin.get("ok")), "model": fin.get("model") or "",
                     "latency_ms": fin.get("latency_ms") or 0,
                     "error": (fin.get("error") or {}).get("message", "")}
    if not fin.get("ok"):
        # 合并失败不算全盘失败：分段答案还在，原样交回去
        out.update({"ok": True, "text": joined, "model": model,
                   "degraded": "合并失败，返回分段答案", "failed_chunks": failures,
                   "exit_code": 0})
        return out
    out.update({"ok": True, "text": fin["text"], "model": fin["model"],
               "data": fin.get("data"), "usage": fin.get("usage") or {},
               "served_by": fin.get("served_by") or "",
               "latency_ms": fin.get("latency_ms") or 0,
               "failed_chunks": failures, "exit_code": 0})
    return out


# ---------------------------------------------------------------- 多模型并行

def ask_many(prompt, models, system=None, files=None, base=None, key=None,
             workers=None, **kw):
    """同一问题并行问多个模型，返回 {ok, results:[信封...], ok_count}。"""
    key = key or load_key()
    base = base or base_url()
    _msgs, body = _build_messages(prompt, system, files)
    out = {"ok": False, "prompt": prompt, "prompt_chars": len(body),
           "models": list(models), "results": [], "ok_count": 0, "gateway": base}

    def _one(m):
        return ask(prompt, model=m, system=system, files=files, base=base, key=key,
                   precheck=False, **kw)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers or min(8, len(models) or 1)) as ex:
        for r in ex.map(_one, list(models)):
            out["results"].append(r)
    out["ok_count"] = sum(1 for r in out["results"] if r.get("ok"))
    out["ok"] = out["ok_count"] > 0
    if out["ok"]:
        out["exit_code"] = 0
    else:
        first_kind = ((out["results"] or [{}])[0].get("error") or {}).get("kind", "upstream")
        out["exit_code"] = EXIT.get(first_kind, 1)
    return out


# ---------------------------------------------------------------- probe

PROBE_TIERS = ((4000, "fast"), (10000, "normal"), (20000, "slow"), (None, "very_slow"))


def _latency_tier(ms):
    for limit, name in PROBE_TIERS:
        if limit is None or ms < limit:
            return name
    return "very_slow"


def probe(models=None, only=None, concurrency=4, rounds=1, prompt="只回复两个字：收到",
          base=None, key=None, timeout=None, out=None, quiet=True, manifest=None,
          refresh=True):
    """实测每个模型现在到底能不能用、延迟多少，写一份可复用清单。

    清单（默认 var/zen_gate_models.json）里有：每个模型的 ok/延迟/实际服务方，
    以及 usable 和 fallback_order —— 后续 ask 直接拿它选模型、定超时。

    注意：全量跑一遍会对 52 个模型各发一次请求，实测会把免费额度吃掉一大截
    （跑完立刻再问，往往整条链都 429）。日常用 `--only 'kilo*'` 这类子集就够；
    清单只是**探测那一刻**的快照：配额恢复后重跑一次，网关换名后也重跑一次
    （实测 52 个 `kilo-auto/*` 一夜之间变成 18 个 `aggregate/*`）。
    """
    key = key or load_key()
    base = base or base_url()
    info = list_models(base=base, key=key, refresh=refresh)
    meta = {str(m.get("id")): m for m in info}
    ids = [str(m.get("id")) for m in info]
    if models:
        want = set(models)
        ids = [i for i in ids if i in want]
    if only:
        ids = [i for i in ids if fnmatch.fnmatch(i, only)]

    def _one(mid):
        best, last_err, served = None, "", ""
        last_kind, last_status = "", 0
        for _ in range(max(1, rounds)):
            try:
                res = _chat_once(mid, [{"role": "user", "content": prompt}], key, base,
                                 timeout or timeout_for(len(prompt)), stream=False,
                                 max_tokens=32, temperature=0)
                ms = res["latency_ms"]
                served = res.get("served_by") or mid
                best = ms if best is None else min(best, ms)
            except GateError as e:
                last_err = "%s: %s" % (e.kind, e.message)
                last_kind, last_status = e.kind, e.status
        rec = {"id": mid, "ok": best is not None, "latency_ms": round(best or 0, 1),
               "served_by": served,
               "context_window": meta.get(mid, {}).get("context_window"),
               "max_output_tokens": meta.get(mid, {}).get("max_output_tokens")}
        if best is None:
            rec["error"] = redact(last_err)
            rec["kind"] = last_kind or "unknown"
            if last_status:
                rec["status"] = last_status
            rec["rate_limited"] = (last_status == 429)
        else:
            rec["tier"] = _latency_tier(best)
        return rec

    t0 = time.time()
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
        for rec in ex.map(_one, ids):
            results.append(rec)
            _log("%-52s %s %6.0fms" % (rec["id"], "ok  " if rec["ok"] else "FAIL",
                                       rec["latency_ms"]), quiet, key)
    ok = [r for r in results if r["ok"]]
    ok.sort(key=lambda r: r["latency_ms"])
    man = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base": base,
        "key_fingerprint": key_fingerprint(key),
        "gateway_models": len(ids),
        "ok": len(ok),
        "failed": len(results) - len(ok),
        "probe_prompt": prompt,
        "rounds": max(1, rounds),
        "elapsed_s": round(time.time() - t0, 1),
        "models": results,
        "usable": [r["id"] for r in ok],
        "fallback_order": [r["id"] for r in ok],
        "failed_models": [r["id"] for r in results if not r["ok"]],
    }
    path = manifest_path(out)
    if out is not False:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
            # 原子写：直接 open(path,"w") 在写一半失败/并发 probe 时会把上一份
            # 好清单截断成坏 JSON，pick_model/fallback_order 随即全废。
            from . import store as _store
            _store.atomic_write_json(path, man, indent=2)
            man["manifest"] = path
        except OSError as e:
            man["manifest_error"] = redact(str(e))
    man["exit_code"] = 0 if ok else EXIT["upstream"]
    return man


# ---------------------------------------------------------------- CLI

def _emit(obj, pretty=False):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False,
                                indent=2 if pretty else None) + "\n")
    sys.stdout.flush()


def _print_models(rows, manifest=None, only=None):
    lat = _latency_map(manifest)
    for m in rows:
        mid = str(m.get("id"))
        if only and not fnmatch.fnmatch(mid, only):
            continue
        ms = lat.get(mid)
        flag = ("%6.0fms" % ms) if ms else "  未测"
        sys.stdout.write("%-52s %10s  ctx=%-7s %s\n" % (
            mid, flag, m.get("context_window") or "-",
            "ok" if ms else ""))
    sys.stdout.flush()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    def _common(sp):
        """让 `--pretty` / `--quiet` 写在子命令后面也认（脚本里更顺）。
        默认 SUPPRESS：子命令不写就不覆盖全局值。"""
        sp.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS)
        sp.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(
        prog="fleet.zen_gate",
        description="本机 zen-gate（127.0.0.1:8787）直连工具：预检模型、分档超时、空回重试、并行与实测清单")
    p.add_argument("--base", help="网关地址（默认取配置里的 port）")
    p.add_argument("--config", help="zen-gate 配置路径（默认 %%APPDATA%%\\zen-gate\\config.json）")
    p.add_argument("--manifest", help="实测清单路径（默认 var/zen_gate_models.json）")
    p.add_argument("--quiet", action="store_true", help="不往 stderr 打进度")
    p.add_argument("--pretty", action="store_true", help="JSON 缩进输出")
    p.add_argument("--selftest", action="store_true", help="离线自测（起一个假网关，不碰真网关）")
    sub = p.add_subparsers(dest="cmd")

    a = sub.add_parser("ask", help="问一次（可贴文件、切块、流式、要 JSON）")
    a.add_argument("prompt", nargs="?", default="")
    a.add_argument("-m", "--model")
    a.add_argument("-s", "--system")
    a.add_argument("-f", "--file", action="append", default=[])
    a.add_argument("--chunk", type=int, default=0, metavar="N", help="长材料切块字数（0=整段）")
    a.add_argument("--no-reduce", action="store_true", help="切块后不合并，直接拼分段答案")
    a.add_argument("--chunk-workers", type=int, default=2)
    a.add_argument("--stream", action="store_true", help="流式：正文边到边打（stdout 不再是 JSON）")
    a.add_argument("--json-mode", action="store_true", help="要求模型输出 JSON，解析进 data")
    a.add_argument("--text", action="store_true", help="只打正文")
    a.add_argument("--fallback", type=int, default=3, help="备用模型个数")
    a.add_argument("--retries", type=int, default=1, help="每个模型原地重试次数")
    a.add_argument("--timeout", type=float, help="单次超时上限（秒），覆盖分档")
    a.add_argument("--max-tokens", type=int)
    a.add_argument("--temperature", type=float)
    a.add_argument("--no-precheck", action="store_true", help="跳过模型预检（默认必检）")
    _common(a)

    f = sub.add_parser("fanout", help="同一问题多模型并行")
    f.add_argument("prompt", nargs="?")
    f.add_argument("--models", required=True, help="逗号分隔的模型名")
    f.add_argument("-f", "--file", action="append", default=[])
    f.add_argument("-s", "--system")
    f.add_argument("--workers", type=int)
    f.add_argument("--timeout", type=float)
    f.add_argument("--text", action="store_true", help="只打正文（按模型分行）")
    _common(f)

    pr = sub.add_parser("probe", help="实测模型可用性/延迟，写可复用清单")
    pr.add_argument("--only", help="只测匹配的模型（glob，如 'kilo*'）")
    pr.add_argument("--models", help="逗号分隔，指定测哪些")
    pr.add_argument("--concurrency", type=int, default=4)
    pr.add_argument("--rounds", type=int, default=1)
    pr.add_argument("--prompt", default="只回复两个字：收到")
    pr.add_argument("--timeout", type=float)
    pr.add_argument("--out", default=None, help="清单写哪里（默认 var/zen_gate_models.json）")
    pr.add_argument("--no-write", action="store_true", help="只测不写清单")
    _common(pr)

    m = sub.add_parser("models", help="列模型（清单里测过的带延迟）")
    m.add_argument("--only")
    m.add_argument("--refresh", action="store_true")
    m.add_argument("--json", action="store_true", help="输出 JSON")
    _common(m)

    args = p.parse_args(argv)
    if args.selftest:
        return _selftest()

    quiet = args.quiet
    cfg = args.config
    try:
        key = load_key(cfg)
        base = base_url(args.base, cfg)
    except GateError as e:
        _emit({"ok": False, "error": e.as_dict(), "exit_code": EXIT["config"]}, args.pretty)
        return EXIT["config"]

    cmd = args.cmd or "ask"

    def _emit_gate_error(e):
        code = EXIT.get(e.kind, 1)
        _emit({"ok": False, "error": e.as_dict(), "exit_code": code}, args.pretty)
        return code

    if cmd == "models":
        try:
            rows = list_models(base=base, key=key, refresh=getattr(args, "refresh", False))
        except GateError as e:
            return _emit_gate_error(e)
        man = load_manifest(args.manifest)
        if args.json:
            lat = _latency_map(man)
            _emit({"ok": True, "count": len(rows), "gateway": base,
                   "models": [{"id": m.get("id"), "context_window": m.get("context_window"),
                               "max_output_tokens": m.get("max_output_tokens"),
                               "latency_ms": lat.get(str(m.get("id")))} for m in rows]},
                  args.pretty)
        else:
            _print_models(rows, man, args.only)
        return 0

    if cmd == "probe":
        models = [x.strip() for x in (args.models or "").split(",") if x.strip()]
        try:
            man = probe(models=models or None, only=args.only, concurrency=args.concurrency,
                        rounds=args.rounds, prompt=args.prompt, base=base, key=key,
                        timeout=args.timeout, out=False if args.no_write else (args.out or args.manifest),
                        quiet=quiet, refresh=True)
        except GateError as e:
            return _emit_gate_error(e)
        _emit(man, args.pretty)
        return man.get("exit_code", 0)

    if cmd == "fanout":
        models = [x.strip() for x in args.models.split(",") if x.strip()]
        r = ask_many(args.prompt or "", models, system=args.system, files=args.file,
                     base=base, key=key, workers=args.workers, timeout=args.timeout,
                     quiet=quiet, manifest=load_manifest(args.manifest))
        if args.text:
            for item in r["results"]:
                sys.stdout.write("== %s ==\n%s\n" % (item.get("model") or item["requested_model"],
                                                     item.get("text") or (item.get("error") or {}).get("message", "")))
            return r.get("exit_code", 0)
        _emit(r, args.pretty)
        return r.get("exit_code", 0)

    # ask
    man = load_manifest(args.manifest)
    kw = dict(model=args.model, system=args.system, files=args.file, base=base, key=key,
              json_mode=args.json_mode, max_tokens=args.max_tokens,
              temperature=args.temperature, fallback=args.fallback, retries=args.retries,
              timeout=args.timeout, quiet=quiet, precheck=not args.no_precheck,
              manifest=man, chunk_chars=args.chunk, reduce=not args.no_reduce,
              chunk_workers=args.chunk_workers)
    if args.stream:
        r = ask(args.prompt, stream=True, on_delta=lambda d: (sys.stdout.write(d), sys.stdout.flush()), **kw)
        _log("流式结束：模型=%s 延迟=%.0fms ok=%s" % (
            r.get("model") or "-", r.get("latency_ms") or 0, r.get("ok")), False, key)
        if not r.get("ok"):
            _log("失败：%s" % (r.get("error") or {}).get("message", ""), False, key)
        return r.get("exit_code", 0)
    r = ask(args.prompt, **kw)
    if args.text:
        sys.stdout.write((r.get("text") or "") + "\n")
    else:
        _emit(r, args.pretty)
    return r.get("exit_code", 0)


# ---------------------------------------------------------------- 离线自测

def _selftest():
    """起一个假网关（本地端口）验：预检 401 归类、空回重试、超时换模型、脱敏、切块、probe。"""
    import http.server
    import tempfile
    import threading as th

    state = {"flaky_left": 1}
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, code, obj, headers=None):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.endswith("/v1/models"):
                if not (self.headers.get("Authorization") or "").startswith("Bearer "):
                    return self._json(401, {"error": {"message": "missing API key",
                                                      "type": "authentication_error"}})
                return self._json(200, {"data": [
                    {"id": "ok-model", "context_window": 8192, "max_output_tokens": 1024},
                    {"id": "flaky-empty", "context_window": 8192, "max_output_tokens": 1024},
                    {"id": "always-empty", "context_window": 8192, "max_output_tokens": 1024},
                    {"id": "always-slow", "context_window": 8192, "max_output_tokens": 1024},
                    {"id": "limited", "context_window": 8192, "max_output_tokens": 1024},
                    {"id": "region-blocked", "context_window": 8192, "max_output_tokens": 1024},
                ]})
            return self._json(404, {"error": {"message": "nope"}})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            model = body.get("model")
            seen.append(model)
            if model not in ("ok-model", "flaky-empty", "always-empty", "always-slow",
                             "limited", "region-blocked"):
                # 假网关照着真网关的毛病：未知模型返 401，正文里带「模型」二字
                return self._json(401, {"error": {"message": "此模型需要配置渠道 API Key",
                                                  "type": "authentication_error"}})
            if model == "region-blocked":
                # 实测原文：403 RegionError（这个模型在你所在地区不可用）
                return self._json(403, {"type": "error", "error": {
                    "type": "RegionError",
                    "message": "This model is not available in your country"}})
            if model == "limited":
                # 上游配额耗尽透传 429 + suggestions（真网关也有这个字段）
                return self._json(429, {"error": {
                    "message": "Free usage limit reached",
                    "type": "rate_limit_error",
                    "suggestions": ["ghost-model"]}})
            if model == "always-slow":
                time.sleep(3.0)
                return self._json(200, {"choices": [{"message": {"content": "慢到了"}}]})
            if model == "always-empty":
                return self._json(200, {"choices": [{"message": {"content": "",
                                                                 "reasoning_content": "只有思考"}}]})
            if model == "flaky-empty" and state["flaky_left"] > 0:
                state["flaky_left"] -= 1
                return self._json(200, {"choices": [{"message": {"content": ""}}]})
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for part in ("你", "好"):
                    chunk = {"choices": [{"delta": {"content": part}}]}
                    self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            return self._json(200, {
                "model": model,
                "choices": [{"message": {"content": "收到", "reasoning_content": "思考中"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
                {"X-Zen-Gate-Served-By": model, "X-Zen-Gate-Request-Id": "zreq-selftest"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    th.Thread(target=srv.serve_forever, daemon=True).start()

    tmp = tempfile.mkdtemp(prefix="zen_selftest_")
    cfg = os.path.join(tmp, "config.json")
    fake_key = "selftest-key-0123456789abcdef0123456789abcdef"
    with open(cfg, "w", encoding="utf-8") as f:
        json.dump({"port": port, "mainKey": fake_key}, f)
    man_path = os.path.join(tmp, "models.json")
    base = "http://127.0.0.1:%d" % port

    fails = []

    def ck(cond, msg):
        if not cond:
            fails.append(msg)

    try:
        _KEY["value"] = ""
        key = load_key(cfg)
        ck(key == fake_key, "key 读取不对")
        ck(base_url(None, cfg) == base, "base 未按配置 port 推导")

        # ① 预检：清单外的模型直接 unknown_model，绝不发请求
        try:
            ensure_model("definitely-not-a-model", base=base, key=key, refresh_on_miss=False)
            fails.append("未知模型没有被预检拦住")
        except GateError as e:
            ck(e.kind == "unknown_model", "未知模型应判 unknown_model，实际 %s" % e.kind)
        ck("definitely-not-a-model" not in seen, "预检拦住了却仍发了请求")

        # ② 网关真回 401 时也要按「模型」二字归到 unknown_model，不是 auth
        e = _http_error(401, '{"error":{"message":"此模型需要配置渠道 API Key"}}')
        ck(e.kind == "unknown_model", "401+模型 应判 unknown_model，实际 %s" % e.kind)
        e = _http_error(401, '{"error":{"message":"missing API key"}}')
        ck(e.kind == "auth", "真正缺 key 的 401 应判 auth，实际 %s" % e.kind)

        # ③ 正常一问：结构化信封 + served_by + usage
        r = ask("hi", model="ok-model", base=base, key=key, precheck=True,
                manifest=False, quiet=True)
        ck(r.get("ok") and r.get("text") == "收到", "正常提问失败：%s" % r.get("error"))
        ck(r.get("served_by") == "ok-model" and r.get("request_id") == "zreq-selftest",
           "served_by/request_id 没带上")
        ck((r.get("usage") or {}).get("total_tokens") == 5, "usage 丢了")
        ck(r.get("exit_code") == 0, "成功时 exit_code 应为 0")

        # ④ 空正文 → 原地重试（网关不返 429，只能这么兜）
        r = ask("hi", model="flaky-empty", base=base, key=key, precheck=True,
                manifest=False, retries=1, quiet=True)
        ck(r.get("ok"), "空回重试后应成功：%s" % r.get("error"))
        kinds = [a.get("kind") for a in r.get("attempts") or []]
        ck("empty" in kinds, "重试记录里没有 empty：%s" % kinds)
        ck(len(r.get("attempts") or []) >= 2, "空回没有重试，attempts=%d" % len(r.get("attempts") or []))

        # ⑤ 一直空 → 换备用模型
        r = ask("hi", model="always-empty", base=base, key=key, precheck=True,
                manifest=False, retries=0, fallback=1, quiet=True)
        ck(r.get("ok") and r.get("model") == "ok-model", "没换到备用模型：%s" % r)
        ck(r.get("fallback_used") is True, "fallback_used 没标")

        # ⑥ 超时 → 换备用模型（超时压到 1s，假模型睡 3s）
        r = ask("hi", model="always-slow", base=base, key=key, precheck=True,
                manifest=False, retries=0, fallback=1, timeout=1.0, quiet=True)
        ck(r.get("ok") and r.get("model") == "ok-model", "超时后没换备用：%s" % r)
        ck(any(a.get("kind") == "timeout" for a in r.get("attempts") or []), "超时没记成 timeout")

        # ⑥b 429（上游配额透传）：归到 rate_limited、带上 suggestions、退出码 11
        e = _http_error(429, '{"error":{"message":"Free usage limit reached",'
                             '"type":"rate_limit_error","suggestions":["ok-model"]}}')
        ck(e.kind == "rate_limited", "429 应判 rate_limited，实际 %s" % e.kind)
        ck(e.suggestions == ["ok-model"], "429 的 suggestions 没解析出来")
        r = ask("hi", model="limited", base=base, key=key, precheck=True, manifest=False,
                retries=0, fallback=0, quiet=True)
        ck((r.get("error") or {}).get("kind") == "rate_limited", "限流失败没如实报 kind")
        ck(r.get("exit_code") == 11, "限流退出码应为 11，实际 %s" % r.get("exit_code"))
        ck(r.get("suggestions_ignored") == ["ghost-model"], "不在清单里的建议没被记下")

        # ⑥c 403 地区不可用：算 blocked，换模型继续，不要整单失败
        e = _http_error(403, '{"type":"error","error":{"type":"RegionError",'
                             '"message":"This model is not available in your country"}}')
        ck(e.kind == "blocked", "403 应判 blocked，实际 %s" % e.kind)
        r = ask("hi", model="region-blocked", base=base, key=key, precheck=True,
                manifest=False, retries=0, fallback=1, quiet=True)
        ck(r.get("ok") and r.get("model") == "ok-model", "403 后没换模型：%s" % r)

        # ⑦ 流式
        got = []
        r = ask("hi", model="ok-model", base=base, key=key, precheck=True, manifest=False,
                stream=True, on_delta=got.append, quiet=True)
        ck(r.get("ok") and "".join(got) == "你好", "流式拼接不对：%r / %r" % (got, r.get("error")))

        # ⑧ JSON 模式：假网关回「收到」，解析不出也不许崩
        r = ask("hi", model="ok-model", base=base, key=key, precheck=True, manifest=False,
                json_mode=True, retries=0, fallback=0, quiet=True)
        ck(r.get("ok") and r.get("data") is None and r.get("json_error"),
           "JSON 解析失败时应保留 text 并标 json_error")

        # ⑨ 多模型并行
        r = ask_many("hi", ["ok-model", "always-empty"], base=base, key=key, quiet=True,
                     retries=0, fallback=0, manifest=False)
        ck(r.get("ok") and r.get("ok_count") == 1 and len(r["results"]) == 2,
           "fanout 结构不对：%s" % r.get("ok_count"))

        # ⑩ 脱敏：信封与日志里都不许出现 key
        blob = json.dumps([r], ensure_ascii=False) + redact("Bearer " + fake_key)
        ck(fake_key not in blob, "输出里出现了明文 key")
        ck(fake_key[:3] + "***" in mask_key(fake_key), "mask_key 格式不对")
        ck("<已打码>" in redact("Authorization: Bearer " + fake_key), "Bearer 没打码")

        # ⑪ 切块：按段落切、拼回去等于原文
        para = "第一段。" * 400
        chunks = chunk_text(para + "\n\n" + para, 1000)
        ck(len(chunks) >= 2 and all(len(c) <= 1000 for c in chunks), "切块尺寸不对")
        ck("".join(chunks).count("第一段。") == 800, "切块丢内容")

        # ⑫ 分档超时：规模越大越宽，实测慢的抬升，重试再放宽
        t_small = timeout_for(100)
        t_big = timeout_for(100_000)
        ck(t_big > t_small, "分档超时不单调")
        ck(timeout_for(100, measured_ms=25000) >= 60, "实测 25s 的模型没抬高超时")
        ck(timeout_for(100, attempt=1) > timeout_for(100, attempt=0), "重试没放宽超时")
        ck(timeout_for(100, ceiling=5) == 5, "ceiling 没生效")

        # ⑬ probe：写清单，字段可复用（超时压到 1s，让慢模型如实挂掉）
        man = probe(base=base, key=key, concurrency=2, rounds=1, timeout=1.0,
                    out=man_path, quiet=True)
        ck(man.get("ok") == 2, "probe 成功数不对：%s" % man.get("ok"))
        ck("ok-model" in (man.get("usable") or []), "usable 里没有 ok-model")
        ck("always-empty" in (man.get("failed_models") or []), "失败模型没记进 failed_models")
        ck("always-slow" in (man.get("failed_models") or []), "超时模型没记进 failed_models")
        ck(os.path.isfile(man_path), "清单没写盘")
        on_disk = json.load(open(man_path, encoding="utf-8"))
        ck(on_disk.get("fallback_order") and on_disk["fallback_order"][0] == on_disk["usable"][0],
           "fallback_order 没按延迟排序")
        ck("latency_ms" in on_disk["models"][0], "清单缺延迟字段")

    finally:
        srv.shutdown()
        for fn in ("config.json", "models.json"):
            try:
                os.remove(os.path.join(tmp, fn))
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    if fails:
        print("FAIL: " + " | ".join(fails))
        return 1
    print("ALL PASS [zen_gate] 预检/401归类/空回重试/超时换备用/流式/JSON/并行/脱敏/切块/分档/probe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
