"""网络层 · 免费模型网关的注册表与探测（P0）。

一句话：**把"哪个云端能用"变成一条命令能查清的事。**

为什么要这一层（而不是在手机端分别对接三次）
--------------------------------------------
freellmapi、zen-gate、dsh-our-free-model 三个仓库长得完全不一样，做的事却是同一件：
把上游的**免费额度**翻译成一个 OpenAI 兼容端点。差异只在「上游从哪来」「怎么轮换」
「有没有局域网口」。

所以对天网来说它们不是三个系统，是**同一种资源的三个实例**。分别对接三次的话：
  · 加第四家要改四处（路由、UI、记账、设置）；
  · 三家共享同一批上游账号，各自记账必然互相抢额度；
  · 密钥散落在手机端，手机丢了等于全泄。
⇒ 抽一层 Provider 注册表，手机只认"云引擎"，不认具体是哪家。

设计上刻意不做的两件事
----------------------
1. **不 fork 那三个仓库**。它们是外部依赖，跟着上游走；一 fork 就要同步三家，纯负债。
2. **不把端口写死成唯一真相**。三家端口都能变（dsh 明确写了"占用则顺延，
   实际端口落盘"）。所以是「候选端口扫描 + 读它们自己的配置文件 + 手填」三路合流，
   任何一路拿到都算数。
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.error
from . import endpoints
from . import net
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict

try:
    import requests
except Exception:                      # 没装 requests 时走 _StdlibHttp（net.urlopen 完整 HTTP 回退）
    requests = None


class _StdlibResp:
    """requests.Response 薄壳：status_code / headers / content / text / json / iter_lines。"""

    def __init__(self, status_code, headers, body):
        self.status_code = int(status_code or 0)
        self.headers = dict(headers or {})
        self.content = body or b""

    @property
    def text(self):
        ct = ""
        for k, v in self.headers.items():
            if str(k).lower() == "content-type":
                ct = str(v or "")
                break
        m = re.search(r"charset=([\w\-]+)", ct, re.I)
        enc = m.group(1) if m else "utf-8"
        try:
            return self.content.decode(enc, "replace")
        except LookupError:
            return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)

    def iter_lines(self, decode_unicode=False):
        lines = self.text.splitlines() if decode_unicode else self.content.splitlines()
        for ln in lines:
            yield ln

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _StdlibStreamResp(_StdlibResp):
    """stream=True 时的响应壳：iter_lines 从连接逐行读（SSE 可用），用完须 close。"""

    def __init__(self, raw, status_code, headers):
        self._raw = raw
        self.status_code = int(status_code or 0)
        self.headers = dict(headers or {})
        self.content = b""

    @property
    def text(self):
        data = self._raw.read()
        self.close()
        return data.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)

    def iter_lines(self, decode_unicode=False):
        try:
            while True:
                ln = self._raw.readline()
                if not ln:
                    break
                if decode_unicode and isinstance(ln, bytes):
                    ln = ln.decode("utf-8", "replace")
                yield ln.rstrip(b"\r\n" if isinstance(ln, bytes) else "\r\n")
        finally:
            self.close()

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass


class _StdlibHttp:
    """无 requests 时的完整回退：一律走 fleet.net.urlopen（遵守出向选路纪律）。"""

    def get(self, url, headers=None, timeout=20, proxies=None, **kw):
        return self._open("GET", url, None, headers, timeout, proxies, **kw)

    def post(self, url, headers=None, json=None, data=None, timeout=90, proxies=None, **kw):
        hdrs = dict(headers or {})
        if data is None and json is not None:
            data = globals()["json"].dumps(json, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            data = data.encode("utf-8")
        return self._open("POST", url, data, hdrs, timeout, proxies, **kw)

    def _open(self, method, url, data, headers, timeout, proxies, stream=False, **kw):
        if isinstance(timeout, (tuple, list)):
            timeout = timeout[-1] if len(timeout) > 1 else timeout[0]
        timeout = float(timeout if timeout is not None else 20)
        proxy = None                       # net.urlopen 默认：先直连，网络失败回退代理
        if isinstance(proxies, dict):
            alive_px = [v for v in proxies.values() if v]
            proxy = alive_px[0] if alive_px else "direct"   # 全空 = 显式禁代理（回环）
        try:
            raw = net.urlopen(url, data=data, headers=headers or {}, timeout=timeout,
                              proxy=proxy, method=method)
        except urllib.error.HTTPError as e:
            # requests 对 4xx/5xx 不抛异常而是返回带状态码的响应，这里对齐该契约
            try:
                body = e.read()
            except Exception:
                body = b""
            hdrs = dict(e.headers.items()) if e.headers else {}
            try:
                e.close()
            except Exception:
                pass
            return _StdlibResp(e.code, hdrs, body)
        code = getattr(raw, "status", None) or raw.getcode() or 200
        hdrs = dict(raw.headers.items()) if getattr(raw, "headers", None) else {}
        if stream:
            return _StdlibStreamResp(raw, code, hdrs)
        try:
            body = raw.read()
        finally:
            raw.close()
        return _StdlibResp(code, hdrs, body)


#: 统一 HTTP 入口：有 requests 用 requests，没有则走完整标准库回退；测试可整体替换 _HTTP 打桩。
_HTTP = requests if requests is not None else _StdlibHttp()


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Provider:
    """一个可用的上游端点。

    `source` 只用于**展示与人眼判断**（"这是 dsh 还是 zen-gate"），
    **路由逻辑不许依赖它** —— 路由只看 kind / 能力 / 额度。
    一旦让路由认识具体品牌，加第四家就得改路由，这层就白抽了。
    """
    id: str
    label: str
    kind: str                       # gateway | local | paid
    base: str                       # 形如 http://127.0.0.1:3001/v1
    source: str = ""                # freellmapi | zen-gate | dsh | llama.cpp | self
    key_env: str = ""               # 密钥从哪个环境变量取（不落盘）
    key: str = ""                   # 显式给的密钥（只在内存，不写文件）
    key_hint: str = ""              # 从网关自己的配置文件里读到的密钥（内存；不打印、不落盘）
    models: list = field(default_factory=list)
    alive: bool = False
    latency_ms: int = 0
    needs_key: bool = False
    note: str = ""                  # 死了要说清为什么，不许只写"不可用"
    checked_at: float = 0.0

    @property
    def real_key(self):
        """优先级：显式给 > 环境变量 > 网关配置里自动读到的。

        第三级是 2026-10-25 补的：端口都从人家的配置文件里读了，Key 就在同一个文件，
        没道理再让人去配一遍环境变量——那样 `discover()` 会显示"活着但要 Key"，
        模型数永远是 0，等于探测白做一半。
        """
        if self.key:
            return self.key
        if self.key_env:
            got = os.environ.get(self.key_env, "")
            if got:
                return got
        return self.key_hint


#: 绝不能出现在任何对外输出里的字段（落盘/HTTP/日志/界面）。
#:
#: 加秘密字段只改这一处。注意两个消费方的形态不一样，别以为都自动安全了：
#:   · `render()` 是**白名单**——逐个字段拼，天然漏不出新字段，但它也不读这里；
#:   · `snapshot()` 是**黑名单**——`asdict()` 全量倒出再剔除，所以必须读这里。
#: 这次出事的就是黑名单那侧漏了一个字段（`key_hint`），而 `render()` 那边
#: 早有测试盯着，看起来"都防住了"。
_SECRET_FIELDS = ("key", "key_hint")


# 内置候选：每个都带「为什么是这个端口」的出处，省得下次再翻 README。
BUILTIN = [
    Provider(
        id="llmgw", label="天网 llmgw 网关", kind="gateway",
        base=endpoints.url("PROVIDER_LLMGW", "http://127.0.0.1:8790/v1"), source="self",
        note="8 类模型链（claude/gpt/cn/coder/big/fast/vision/flash）；串行流式 + 上游并发闸；"
             "http://127.0.0.1:8790/v1/models 会列出分类名",
    ),
    Provider(
        id="freellmapi", label="FreeLLMAPI", kind="gateway",
        base=endpoints.url("PROVIDER_FREE_LLMAPI", "http://127.0.0.1:3001/v1"), source="freellmapi",
        key_env="FREELMAPI_KEY",
        note="34 家 / 635 端点；鉴权用仪表盘「密钥」页顶部的统一 Key",
    ),
    Provider(
        id="dsh-local", label="dsh 本机网关", kind="gateway",
        base=endpoints.url("PROVIDER_DSH_LOCAL", "http://127.0.0.1:8326/v1"), source="dsh",
        key_env="DSH_KEY",
        note="Chat Completions + Responses；免登录免 Key，凭据在宿主凭据库",
    ),
    Provider(
        id="dsh-relay", label="dsh 局域网中继", kind="gateway",
        base=endpoints.url("PROVIDER_DSH_RELAY", "http://127.0.0.1:18899/v1"), source="dsh",
        key_env="DSH_LAN_KEY",
        note="独立 LAN Key（与本机 Key 不通用）；默认关，开了才活",
    ),
    Provider(
        id="zen-gate", label="Zen Gate", kind="gateway",
        base=endpoints.url("PROVIDER_ZEN_GATE", "http://127.0.0.1:8787/v1"), source="zen-gate",
        key_env="ZENGATE_KEY",
        note="端口在面板里配；这里只是候选，discover() 会读它自己的配置改正",
    ),
    Provider(
        id="llama-8080", label="本机 llama.cpp · 8080", kind="local",
        base=endpoints.url("PROVIDER_LLAMA_8080", "http://127.0.0.1:8080/v1"), source="llama.cpp",
        note="常驻 Qwen3.5-4B（Vulkan，32K ctx）",
    ),
    Provider(
        id="llama-8090", label="本机 llama.cpp · 8090", kind="local",
        base=endpoints.url("PROVIDER_LLAMA_8090", "http://127.0.0.1:8090/v1"), source="llama.cpp",
        note="Meissa Qwen2.5-7B（q8_0）",
    ),
]

# 降级链：按「失效概率从低到高」排。
# 本地排第一不是偏好，是它唯一不依赖任何上游政策；
# 自付排最后因为它唯一会真花钱。
#
# llmgw（11-01 接入）排在最前，理由值得写清楚：它不是「第四家网关」，而是**上面那批的总出口**。
# 它背后串着 8 条分类链（claude/gpt/cn/coder/big/fast/vision/flash），链内每个候选都是免费额度，
# 前一个挂了自动退下一个，还带首字节闸和上游并发闸。放在最前不是偏爱自己，
# 是「先走那条已经做过失败兜底的路」——本地 llama.cpp 只有一个小模型，拿它当第一跳
# 等于把「能答对」换成了「能答」。本地那两跳留作 llmgw 整个没起时的兜底。
FALLBACK_ORDER = ["llmgw", "llama-8080", "llama-8090", "dsh-local", "dsh-relay",
                  "zen-gate", "freellmapi", "paid"]


# ---------------------------------------------------------------------------
# 配置发现：三家各自的落盘位置不一样，读它们自己的话，别猜
# ---------------------------------------------------------------------------

def _read_json(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _iter_json(root, depth=2):
    """扫一个目录下的 json（限制层数，别把整个盘翻一遍）。"""
    if not os.path.isdir(root):
        return
    root = os.path.abspath(root)
    for cur, dirs, files in os.walk(root):
        if cur[len(root):].count(os.sep) >= depth:
            dirs[:] = []
        for fn in files:
            if fn.endswith(".json"):
                yield os.path.join(cur, fn)


def _find_in(obj, keys, accept):
    """在任意嵌套 JSON 里深度优先找第一个满足 accept(v) 的值。

    `_find_key_in` 与 `_find_port_in` 共用这一个遍历器，差别只在候选字段名
    与取值判据；找到第一个像的就返回，找不到返回 None。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in keys:
                got = accept(v)
                if got:
                    return got
            got = _find_in(v, keys, accept)
            if got:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = _find_in(v, keys, accept)
            if got:
                return got
    return None


def _find_key_in(obj, keys=("mainkey", "lankey", "apikey", "api_key", "authkey",
                            "access_key", "token", "secret", "key")):
    """在网关自己的配置里找密钥。

    只取看起来真像凭据的值（长度够、不是明显的占位符），免得把 `"key": ""`
    或某个字段名本身当成密钥。
    """
    def accept(v):
        if isinstance(v, str):
            s = v.strip()
            # 太短的多半是开关/枚举，不是凭据
            if len(s) >= 8 and s.lower() not in ("true", "false", "none", "null"):
                return s
        return ""
    return _find_in(obj, keys, accept) or ""


def _find_port_in(obj, keys=("port", "listen_port", "gateway_port", "http_port")):
    """在任意嵌套 JSON 里找端口。找到第一个像端口的就返回。"""
    def accept(v):
        if isinstance(v, (int, str)):
            try:
                n = int(str(v).strip())
                if 1 <= n <= 65535:
                    return n
            except Exception:
                pass
        return None
    return _find_in(obj, keys, accept)


def _zen_gate_ports():
    """zen-gate 的端口在面板里配，落盘在 %APPDATA%\\zen-gate\\ 下的 json。

    顺手把 mainKey 一起读出来：端口都从这儿取了，Key 就在同一个文件里。
    返回 (port, 文件, key)；key 只进内存，不打印、不落盘。
    """
    roots = [
        os.path.join(os.environ.get("APPDATA", ""), "zen-gate"),
        os.path.expanduser("~/.config/zen-gate"),
        os.path.expanduser("~/Library/Application Support/zen-gate"),
    ]
    for r in roots:
        if not r or not os.path.isdir(r):
            continue
        for f in _iter_json(r):
            d = _read_json(f)
            p = _find_port_in(d)
            if p:
                return p, f, _find_key_in(d)
    return None, "", ""


def _dsh_ports():
    """dsh 独立服务默认 ~/.our-free-model，落盘的实际端口会覆盖默认值。

    同样顺手读 key（dsh 免登录免 Key，但独立服务/中继可能配了 LAN Key）。
    """
    root = os.path.expanduser("~/.our-free-model")
    for f in _iter_json(root):
        d = _read_json(f)
        p = _find_port_in(d)
        if p:
            return p, f, _find_key_in(d)
    return None, "", ""


def discover():
    """返回 (providers, notes)。notes 记「谁从哪读到的端口」，出问题能回溯。"""
    provs = [Provider(**{**asdict(p), "models": [], "checked_at": 0.0}) for p in BUILTIN]
    notes = []
    by_id = {p.id: p for p in provs}

    p, f, k = _zen_gate_ports()
    if p and by_id.get("zen-gate"):
        by_id["zen-gate"].base = "http://127.0.0.1:%d/v1" % p
        if k:
            by_id["zen-gate"].key_hint = k
        notes.append("zen-gate 端口 %d 读自 %s" % (p, f))

    p, f, k = _dsh_ports()
    if p:
        for pid in ("dsh-local", "dsh-relay"):
            if by_id.get(pid) and pid == "dsh-local":
                by_id[pid].base = "http://127.0.0.1:%d/v1" % p
                if k:
                    by_id[pid].key_hint = k
                notes.append("dsh 端口 %d 读自 %s" % (p, f))

    # 用户手填的覆盖（本地配置，不进仓库）
    cfg = os.path.expanduser("~/.fleet/providers.json")
    d = _read_json(cfg)
    if isinstance(d, dict):
        for k, v in (d.get("override") or {}).items():
            if k in by_id and isinstance(v, str) and v:
                by_id[k].base = v
                notes.append("%s 被 %s 覆盖为 %s" % (k, cfg, v))
    return provs, notes


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def _tcp_ok(host, port, timeout=0.35):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


#: 大清单网关（zen-gate 796 个模型）的 /models 实测要 ~10s：
#: 统一 1.2s 超时不够用，读超时单独放宽到这个上限（只重试一次）。
_SLOW_MODELS_TIMEOUT = 20.0
#: 模型清单进程内缓存：agent_server/doctor 每次请求都 probe_all，
#: 不缓存就是每次都等 10s。端口仍每次实探，只有清单复用。
_MODELS_MEM = {}
_MODELS_TTL = 300.0
_MODELS_REFRESHING = set()
_MODELS_REFRESH_LOCK = threading.Lock()


def _is_timeout(exc):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(
            exc.reason, (TimeoutError, socket.timeout)):
        return True
    if requests is None:
        return False
    return isinstance(exc, getattr(getattr(requests, "exceptions", None),
                                  "Timeout", ()))


def _models_cached(base):
    c = _MODELS_MEM.get(base or "")
    if c and time.time() - c["ts"] < _MODELS_TTL:
        return c
    return None


def _model_ids_of(obj):
    """从 /models 响应里取 id 列表（兼容 data / models 两种字段）。"""
    items = obj.get("data") if isinstance(obj, dict) else None
    if items is None and isinstance(obj, dict):
        items = obj.get("models")
    return [x.get("id") for x in (items or []) if isinstance(x, dict) and x.get("id")]


def _remember_models(base, models, latency_ms):
    if base and models:
        _MODELS_MEM[base] = {"ts": time.time(), "models": list(models),
                             "latency_ms": int(latency_ms or 0)}


def _refresh_models_bg(base, headers):
    """清单过期后后台刷新：probe 不阻塞等 10s 的 /models。

    大清单网关每次拉清单实测 ~10s；/api/health 这类高频端点若同步过期重拉，
    每 TTL 就会卡一次整轮探活。所以先用旧清单回答，另起线程把新清单补上。
    同一 base 同时只跑一个刷新线程。
    """
    if not base:
        return
    with _MODELS_REFRESH_LOCK:
        if base in _MODELS_REFRESHING:
            return
        _MODELS_REFRESHING.add(base)

    def run():
        t0 = time.time()
        try:
            r = _HTTP.get(base.rstrip("/") + "/models", headers=headers,
                          timeout=_SLOW_MODELS_TIMEOUT, **_proxy_kw(base))
            if r.status_code == 200:
                ids = _model_ids_of(r.json())
                if ids:
                    _remember_models(base, ids, int((time.time() - t0) * 1000))
        except Exception:
            pass
        finally:
            with _MODELS_REFRESH_LOCK:
                _MODELS_REFRESHING.discard(base)

    threading.Thread(target=run, daemon=True, name="providers-models-refresh").start()


def _host_port(base):
    m = re.match(r"https?://([^/:]+)(?::(\d+))?", base or "")
    if not m:
        return None, None
    return m.group(1), int(m.group(2) or (443 if base.startswith("https") else 80))


def _proxy_kw(base):
    """本机回环永远不该走代理：代理环境变量一起来，requests 会把 127.0.0.1
    也塞给代理（一停就是 10061）。与 zen_gate 的 ProxyHandler({}) 同一条。
    """
    host, _ = _host_port(base)
    if host in ("127.0.0.1", "localhost", "::1"):
        return {"proxies": {"http": None, "https": None}}
    return {}


def probe(p, timeout=1.2):
    """探一个 provider。

    🔴 判据：**先探端口再谈 HTTP**。
    端口都不通时直接给"端口没监听"，不要发请求等超时——
    这一条是 `ctrl_client.available()` 那次的教训：失败路径最慢，而它恰恰最常被调。
    """
    host, port = _host_port(p.base)
    if not host:
        p.alive, p.note = False, "base 写错了：%r" % p.base
        return p
    t0 = time.time()
    if not _tcp_ok(host, port):
        p.alive, p.latency_ms = False, 0
        p.note = "端口没监听（%s:%s）—— 网关没起，或端口顺延了" % (host, port)
        p.checked_at = time.time()
        return p

    url = p.base.rstrip("/") + "/models"
    headers = {}
    k = p.real_key
    if k:
        headers["Authorization"] = "Bearer " + k
    cached = _MODELS_MEM.get(p.base or "")
    if cached and cached.get("models"):
        age = time.time() - cached["ts"]
        tail = ""
        if age >= _MODELS_TTL:
            _refresh_models_bg(p.base, headers)     # 过期：后台刷新，本轮不等
            tail = "，后台刷新中"
        p.models = list(cached["models"])
        p.alive, p.needs_key = True, False
        p.latency_ms = cached["latency_ms"]
        p.note = "活（模型清单缓存 %ds 前，%d 个%s）" % (
            int(age), len(p.models), tail)
        p.checked_at = time.time()
        return p
    try:
        r = _HTTP.get(url, headers=headers, timeout=timeout, **_proxy_kw(p.base))
    except Exception as e:
        # 端口通但 /models 读超时 ≠ 网关死：zen-gate 这类大清单网关实测要 ~10s
        # （796 个模型），统一 1.2s 超时会把活网关判死、整条降级链跳过它。
        # 读超时放宽再试一次；连接错误不重试（端口已证明通）。
        if not _is_timeout(e) or timeout >= _SLOW_MODELS_TIMEOUT:
            p.alive, p.latency_ms = False, 0
            p.note = "端口通但 /models 失败：%s" % type(e).__name__
            p.checked_at = time.time()
            return p
        try:
            r = _HTTP.get(url, headers=headers, timeout=_SLOW_MODELS_TIMEOUT,
                          **_proxy_kw(p.base))
        except Exception as e2:
            p.alive, p.latency_ms = False, 0
            p.note = "端口通但 /models 超时（%.1fs 与 %.0fs 两次）" % (
                timeout, _SLOW_MODELS_TIMEOUT)
            p.checked_at = time.time()
            return p

    p.latency_ms = int((time.time() - t0) * 1000)
    p.checked_at = time.time()
    if r.status_code == 401 or r.status_code == 403:
        p.alive, p.needs_key = True, True
        p.note = "活着，但要 Key（HTTP %d）—— 配 %s" % (r.status_code, p.key_env or "密钥")
        return p
    if r.status_code >= 400:
        p.alive = False
        p.note = "HTTP %d：%s" % (r.status_code, (r.text or "")[:80].replace("\n", " "))
        return p
    try:
        p.models = _model_ids_of(r.json())
    except Exception:
        p.models = []
    p.alive = True
    p.needs_key = False
    p.note = "活" if p.models else "活（/models 没返回列表）"
    if p.models:
        _remember_models(p.base, p.models, p.latency_ms)
    return p


def probe_all(provs=None, timeout=1.2, workers=8):
    """并发探测。串行的话 6 个 provider × 1.2s 上限 = 7 秒，终端会明显卡。"""
    provs = provs if provs is not None else discover()[0]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(lambda x: probe(x, timeout=timeout), provs))
    return provs


def fallback_chain(provs):
    """按 FALLBACK_ORDER 排，没探活的排后面（但**不丢**）。

    为什么不丢：网关可能下一秒就起来，把它从链里删掉就再也回不来。
    """
    idx = {pid: i for i, pid in enumerate(FALLBACK_ORDER)}
    return sorted(provs, key=lambda p: (not p.alive, idx.get(p.id, 99)))


# ---------------------------------------------------------------------------
# P2：路由（选谁做）+ 额度记账（按上游账号，不按网关）
# ---------------------------------------------------------------------------

# 模型 id → 上游厂商。记账的键必须是「厂商 + 账号」，不是网关名：
# 同一个智谱账号可能同时被 dsh 和 zen-gate 消耗，按网关记账就会出现
# 「以为还有额度、实际早打满」。这是 freellmapi 按 Key 跟踪用量那条教训的推广。
VENDOR_HINTS = [
    (r"^(glm|chatglm)", "zhipu"),
    (r"^deepseek", "deepseek"),
    (r"^(qwen|qwq)", "alibaba"),
    (r"^(gpt|o[1-9]|text-davinci|chatgpt)", "openai"),
    (r"^claude", "anthropic"),
    (r"^(gemini|gemma)", "google"),
    (r"^(kimi|moonshot)", "moonshot"),
    (r"^(minimax|abab)", "minimax"),
    (r"^step", "stepfun"),
    (r"^nemotron", "nvidia"),
    (r"^mimo", "xiaomi"),
    (r"^llama", "meta"),
    (r"^(mistral|mixtral)", "mistral"),
    (r"^ernie", "baidu"),
    (r"^hunyuan", "tencent"),
    (r"^(doubao|seed)", "bytedance"),
    (r"^(yi-|01-ai)", "01ai"),
    (r"^(glm-4|internlm)", "internlm"),
]


def vendor_of(model_id):
    """从模型 id 推上游厂商。推不出来就返回 unknown——**不许瞎猜成某一家**。

    猜错比不猜更糟：把 A 厂的用量记到 B 厂头上，等于额度账本身就是错的。
    """
    m = (model_id or "").strip().lower()
    if not m:
        return "unknown"
    # 带网关前缀的（如 "zen-gate/deepseek-v4"）先剥掉
    if "/" in m:
        m = m.split("/", 1)[1]
    for pat, name in VENDOR_HINTS:
        if re.match(pat, m):
            return name
    return "unknown"


# 模态需求：只看 provider 自己报上来的模型表，不猜、不假设它"应该支持"。
_NEED_PAT = {
    "vision": re.compile(r"(vision|[-_]vl\b|4v|omni|image)", re.I),
    "audio":  re.compile(r"(audio|voice|whisper|tts|speech|asr)", re.I),
    "long":   re.compile(r"(128k|200k|256k|512k|1m|long)", re.I),
    "embed":  re.compile(r"(embed|bge|gte)", re.I),
}


def supports(p, need):
    """provider 能不能满足这个需求。

    没探活或模型表为空的，一律 False——**模型表都拿不到就别谈支持什么**。
    """
    if not p.alive or not p.models:
        return False
    if not need:
        return True
    pat = _NEED_PAT.get(need)
    if not pat:
        return True
    return any(pat.search(m) for m in p.models)


def route(provs=None, need=None, exclude=(), model=None):
    """按降级链 + 需求选一个 provider。返回 (provider, reason)。

    选不出来时 provider 是 None，但 **reason 必须说清为什么**——
    静默返回 None 会让调用方以为"没有可用后端"，实际可能只是需求太窄。
    """
    provs = provs if provs is not None else probe_all()
    skip = set(exclude)
    seen = []
    for p in fallback_chain(provs):
        if p.id in skip:
            continue
        if model and model not in (p.models or []):
            seen.append("%s(无此模型)" % p.id)
            continue
        if not supports(p, need):
            seen.append("%s(不满足 %s)" % (p.id, need or "-"))
            continue
        return p, "选 %s：链位 %d，%dms，%d 模型" % (
            p.id, FALLBACK_ORDER.index(p.id) if p.id in FALLBACK_ORDER else 99,
            p.latency_ms, len(p.models or []))
    return None, "没有可用 provider（链上 %d 个；淘汰原因：%s）" % (
        len(provs), "、".join(seen) or "全被排除")


def pick_model(p, need=None, skip=(), blocked=()):
    """从一个 provider 的模型表里挑一个能用的。挑不出来返回 None（不许瞎编模型名）。

    `skip` 是这家已经试过且失败的模型——2026-10-25 实测出来的：
    一家网关的 23 个模型走的是**不同上游车道**，其中一条报
    `FreeUsageLimitError`（429）不代表整家废了，换同一个网关的下一个模型就能成。
    只会换 provider 不会换模型，等于把 23 条车道当 1 条用。

    `blocked` 是**跨调用**记住的坏车道（Quota.blocked_models）。
    skip 只活在一次 chat() 里，blocked 活 6 小时——不加它，下一轮对话会
    把已返回 429 的端点再试一遍。
    """
    if not p.models:
        return None
    skip = set(skip) | set(blocked)
    pat = _NEED_PAT.get(need) if need else None
    pool = [m for m in p.models if m not in skip]
    if pat:
        hit = [m for m in pool if pat.search(m)]
        return hit[0] if hit else None
    return pool[0] if pool else None


class Quota:
    """额度记账：键是「上游厂商 + 账号」，按天聚合，落 sqlite。

    为什么不按 provider 记：三家网关共享同一批上游账号，
    按网关记就会各算各的，合起来早超了却看不出来。
    """

    def __init__(self, path=None):
        self.path = path or os.path.expanduser("~/.fleet/quota.sqlite")
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        import sqlite3
        self._db = sqlite3.connect(self.path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS usage ("
            " day TEXT NOT NULL, vendor TEXT NOT NULL, account TEXT NOT NULL,"
            " calls INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,"
            " PRIMARY KEY (day, vendor, account))")
        self._db.commit()

    def add(self, vendor, account="", calls=1, tokens=0, day=None):
        import datetime
        day = day or datetime.date.today().isoformat()
        vendor = vendor or "unknown"
        self._db.execute(
            "INSERT INTO usage (day, vendor, account, calls, tokens) VALUES (?,?,?,?,?) "
            "ON CONFLICT (day, vendor, account) DO UPDATE SET "
            "calls = calls + excluded.calls, tokens = tokens + excluded.tokens",
            (day, vendor, account, calls, tokens))
        self._db.commit()

    def used(self, vendor, account="", day=None):
        import datetime
        day = day or datetime.date.today().isoformat()
        row = self._db.execute(
            "SELECT calls, tokens FROM usage WHERE day=? AND vendor=? AND account=?",
            (day, vendor, account or "")).fetchone()
        return (row[0], row[1]) if row else (0, 0)

    # ---------------- 车道记忆（2026-10-25 补：P2 只记不看，等于白记） ----------------
    #
    # 教训来自真跑：zen-gate 23 个模型走的是不同上游车道，`flint-40b-free`、
    # `mimo-v2.6-flash-free` 相继 429（FreeUsageLimitError）。当时 `chat()` 里有
    # tried_models，但**只在单次调用内有效**——下一次调用（下一轮对话、重启进程）
    # 又从头撞一遍同样的两条车道。撞一次 429 就是一趟完整 HTTP + 一次失败降级。
    #
    # 所以要把「该端点近期返回过 429」记下来，跨调用生效。
    # 记的是**事件**不是额度上限：各家免费车道的真实上限谁也不知道，
    # 编一个数字当上限就是拿估算当事实（红线）。能确定的只有「它刚拒绝过我」。

    #: 429 记多久（默认 6 小时）。免费车道的额度多是按天/按滚动窗口给的，
    #: 6 小时是个不装懂的折中：够避开这一波，又不至于把车道永久拉黑。
    BLOCK_TTL_S = 6 * 3600

    def mark_lane(self, model, provider="", status="429", note=""):
        """记一次车道拒绝（429 = 这条车道没钱了 / 403 = 整家风控）。"""
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS lane_events ("
            " ts REAL NOT NULL, provider TEXT, model TEXT, status TEXT, note TEXT)")
        self._db.execute(
            "INSERT INTO lane_events (ts, provider, model, status, note) "
            "VALUES (?,?,?,?,?)", (time.time(), provider or "", model or "",
                                   status, (note or "")[:200]))
        self._db.commit()

    def blocked_models(self, within_s=None):
        """最近被 429 过的模型（车道）集合。"""
        ttl = self.BLOCK_TTL_S if within_s is None else within_s
        try:
            rows = self._db.execute(
                "SELECT model FROM lane_events WHERE status='429' AND ts>=?",
                (time.time() - ttl,)).fetchall()
        except Exception:
            return set()                       # 表还没建 / 第一次跑
        return {r[0] for r in rows if r[0]}

    def blocked_providers(self, within_s=None):
        """最近被 403（风控）整家停用的 provider 集合。"""
        ttl = self.BLOCK_TTL_S if within_s is None else within_s
        try:
            rows = self._db.execute(
                "SELECT provider FROM lane_events WHERE status='403' AND ts>=?",
                (time.time() - ttl,)).fetchall()
        except Exception:
            return set()
        return {r[0] for r in rows if r[0]}

    def lane_events(self, limit=20):
        """给人看：最近发生了哪些拒绝。"""
        try:
            return self._db.execute(
                "SELECT ts, provider, model, status, note FROM lane_events "
                "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        except Exception:
            return []

    def report(self, day=None):
        """按天出一张表：每行一个「厂商/账号」。"""
        if day:
            rows = self._db.execute(
                "SELECT day, vendor, account, calls, tokens FROM usage WHERE day=? "
                "ORDER BY calls DESC", (day,)).fetchall()
        else:
            rows = self._db.execute(
                "SELECT day, vendor, account, calls, tokens FROM usage "
                "ORDER BY day DESC, calls DESC").fetchall()
        return rows

    def close(self):
        try:
            self._db.close()
        except Exception:
            pass


def chat(messages, provs=None, need=None, model=None, timeout=90,
         max_try=8, quota=None, account="", tools=None, tool_choice=None):
    """真发一轮，失败自动换下一个。

    返回 dict，成功时带：
      `ok` / `used`（实际用了谁的 id）/ `used_model` / `content` / `tried`（试过几个）
    失败时带 `ok=False` + `err`，并且 **err 里列出每一步为什么淘汰**，
    不许只回一句"全部失败"。

    降级是**两级**的，这是 2026-10-25 实测出来的，不是设计癖：
      一级 · 同一家内换模型（429 = 那条上游车道额度打满，别家车道可能还能用）
      二级 · 换下一家 provider
    另外 403 与 429 要分开对待（计划书 R3）：403 是风控，**整家停用不再碰**；
    429 只是这条车道没钱了，只跳过这个模型。
    """
    provs = provs if provs is not None else probe_all()
    tried, why = [], []
    tried_models = {}                 # provider_id -> 已失败的模型
    quota = quota if quota is not None else Quota()
    dead_provs = quota.blocked_providers()      # 跨调用记住的 403（风控）
    dead_models = quota.blocked_models()        # 跨调用记住的 429（车道打满）

    for _ in range(max_try):
        p, reason = route(provs, need=need, exclude=tried, model=model)
        if not p:
            return {"ok": False, "err": reason, "tried": tried, "why": why}
        if p.id in dead_provs:
            why.append("%s：上次 403 风控，整家停用（%.0f 小时内不碰）"
                       % (p.id, Quota.BLOCK_TTL_S / 3600.0))
            tried.append(p.id)
            continue
        m = model or pick_model(p, need, skip=tried_models.get(p.id, ()),
                                blocked=dead_models)
        if not m:
            why.append("%s：模型都试过了（%d 个，其中 %d 条车道刚被 429）"
                       % (p.id, len(p.models or []), len(dead_models)))
            tried.append(p.id)
            continue

        url = p.base.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        k = p.real_key
        if k:
            headers["Authorization"] = "Bearer " + k
        body = {"model": m, "messages": messages, "stream": False}
        if tools:                       # 给云端模型的工具表（P4，见 toolschema.py）
            body["tools"] = tools
            if tool_choice:
                body["tool_choice"] = tool_choice
        try:
            r = _HTTP.post(url, headers=headers, json=body, timeout=timeout,
                           **_proxy_kw(p.base))
        except Exception as e:
            why.append("%s/%s：%s" % (p.id, m, type(e).__name__))
            tried_models.setdefault(p.id, []).append(m)
            continue
        if r.status_code == 403:
            why.append("%s：HTTP 403 风控，整家停用" % p.id)
            quota.mark_lane("", p.id, "403", (r.text or "")[:80])
            dead_provs.add(p.id)
            tried.append(p.id)
            continue
        if r.status_code == 429:
            # 这条上游车道额度打满，不是网关挂了 ⇒ 只记这一条车道，别家车道照用
            why.append("%s/%s：HTTP 429 这条车道打满" % (p.id, m))
            quota.mark_lane(m, p.id, "429", (r.text or "")[:80])
            dead_models.add(m)
            tried_models.setdefault(p.id, []).append(m)
            continue
        if r.status_code >= 400:
            why.append("%s/%s：HTTP %d %s" % (p.id, m, r.status_code,
                                              (r.text or "")[:60].replace("\n", " ")))
            tried_models.setdefault(p.id, []).append(m)
            continue

        try:
            data = r.json()
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            content = msg.get("content", "")
            # 空正文 ≠ 答完：免费网关限流时常见 HTTP 200 + 空 content（zen_gate 实测）。
            # 当成功返回等于把空串交给上层，用户看到一片空白；这里按失败重试换模型。
            if not (content or "").strip() and not msg.get("tool_calls"):
                why.append("%s/%s：HTTP 200 但正文为空（空回不当作答）" % (p.id, m))
                tried_models.setdefault(p.id, []).append(m)
                continue
            usage = data.get("usage") or {}
            tokens = int(usage.get("total_tokens") or 0)
        except Exception as e:
            why.append("%s/%s：响应解析失败 %s" % (p.id, m, type(e).__name__))
            tried_models.setdefault(p.id, []).append(m)
            continue

        quota.add(vendor_of(m), account, calls=1, tokens=tokens)
        return {
            "ok": True,
            "used": p.id,           # 计划书 P2：响应里标注实际用了谁
            "used_model": m,
            "used_vendor": vendor_of(m),
            "content": content,
            "tokens": tokens,
            "raw": data,              # 工具调用要从这里读 tool_calls，不能只留 content
            "tried": tried + [p.id],
            "why": why,
        }
    return {"ok": False, "err": "试了 %d 次都失败" % len(tried),
            "tried": tried, "why": why}


# ---------------------------------------------------------------------------
# 落盘 / 输出
# ---------------------------------------------------------------------------

def snapshot(path=None):
    """把探测结果落一份，给 re_llm 之类的老读者用（形状与 ~/.workbuddy/models.json 对齐）。

    🔴 2026-10-28：原来只剔 `key`，把 `key_hint` 漏了。而 `key_hint` 是**真密钥**
    （从网关自己的配置文件里读出来的，`real_key` 就用它去调模型），它的注释还写着
    「内存；不打印、不落盘」——实际两件事都发生了：`/api/providers` 把它发给手机，
    本函数又把它写进 `~/.fleet/providers_snapshot.json`。`render()` 那边早有一条
    「渲染输出不许含密钥」的测试，这里没有，同一件事做两遍漏了一处。
    现在统一收在 `_SECRET_FIELDS`，谁加秘密字段只改那一处。
    """
    provs = probe_all()
    data = {
        "at": time.time(),
        "providers": [
            {k: v for k, v in asdict(p).items() if k not in _SECRET_FIELDS}
            for p in provs
        ],
        "models": [
            {
                "id": "%s/%s" % (p.id, m),
                "provider": p.id,
                "base": p.base,
                "alive": p.alive,
                "latency_ms": p.latency_ms,
            }
            for p in provs if p.alive for m in (p.models or [])
        ],
    }
    path = path or os.path.expanduser("~/.fleet/providers_snapshot.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return path, data


def render(provs, notes=None):
    out = []
    if notes:
        for n in notes:
            out.append("· " + n)
        out.append("")
    out.append("%-14s %-4s %-26s %6s %6s  %s" %
               ("ID", "状态", "端点", "延迟", "模型", "说明"))
    out.append("-" * 96)
    for p in fallback_chain(provs):
        out.append("%-14s %-4s %-26s %5dms %6s  %s" % (
            p.id,
            "活" if p.alive else "死",
            p.base.replace("http://", "").replace("https://", ""),
            p.latency_ms,
            len(p.models) or "-",
            (p.note or "")[:40],
        ))
    alive = [p for p in provs if p.alive]
    out.append("-" * 96)
    out.append("共 %d 个端点 / %d 个活着 / 覆盖模型 %d 个"
               % (len(provs), len(alive), sum(len(p.models) for p in alive)))
    return "\n".join(out)


def _selftest():
    """自测：不依赖任何真网关在跑，用假 HTTP 覆盖判据的四个分支。"""
    fails = []

    def ck(cond, why):
        if not cond:
            fails.append(why)

    # 1) base 写错 → 不许抛，要给出原因
    bad = Provider(id="x", label="x", kind="gateway", base="not-a-url")
    probe(bad)
    ck(not bad.alive and "base" in bad.note, "坏 base 应给出原因，实得 %r" % bad.note)

    # 2) 端口不通 → 走端口判据，不该发 HTTP（耗时必须远小于 timeout）
    dead = Provider(id="y", label="y", kind="gateway", base="http://127.0.0.1:1/v1")
    t = time.time()
    probe(dead, timeout=2.0)
    dt = time.time() - t
    ck(not dead.alive, "端口 1 不该判活")
    ck("端口没监听" in dead.note, "应报端口没监听，实得 %r" % dead.note)
    ck(dt < 1.0, "端口死探不能等满 timeout，实耗 %.2fs" % dt)

    # 3) 降级链：死的排后面但一个都不许丢
    ps = [Provider(id="freellmapi", label="a", kind="gateway", base="u", alive=False),
          Provider(id="llama-8080", label="b", kind="local", base="u", alive=True)]
    ch = fallback_chain(ps)
    ck(len(ch) == 2, "降级链不许丢项")
    ck(ch[0].id == "llama-8080", "活的应排前，实得 %s" % ch[0].id)

    # 4) 任意嵌套 json 里找端口
    ck(_find_port_in({"a": {"b": {"port": 8326}}}) == 8326, "_find_port_in 嵌套失败")
    ck(_find_port_in({"port": "abc"}) is None, "非数字端口应返回 None")
    ck(_find_port_in({"n": 999999}) is None, "越界端口应返回 None")

    # 5) discover 不许因为文件不存在就炸
    provs, _notes = discover()
    ck(len(provs) >= 5, "内置 provider 少于 5 个")

    # 6) 密钥三级优先：显式 > 环境变量 > 配置文件里读到的
    #    这条守的是 2026-10-25 那个 bug——端口从人家配置里读了，Key 却没读，
    #    结果探测显示"活着但要 Key"，模型数永远是 0，等于白探一半。
    pf = Provider(id="k", label="k", kind="gateway", base="u",
                  key_env="FLEET_TEST_KEY_X", key_hint="from-file")
    ck(pf.real_key == "from-file", "无显式无 env 时应回落配置文件，实得 %r" % pf.real_key)
    os.environ["FLEET_TEST_KEY_X"] = "from-env"
    try:
        ck(pf.real_key == "from-env", "env 应压过配置文件，实得 %r" % pf.real_key)
        pf.key = "explicit"
        ck(pf.real_key == "explicit", "显式应压过 env，实得 %r" % pf.real_key)
    finally:
        os.environ.pop("FLEET_TEST_KEY_X", None)

    # 7) _find_key_in：能挖出嵌套 mainKey，但绝不把开关/空值当密钥
    ck(_find_key_in({"a": {"b": {"mainKey": "sk-abcdefghij"}}}) == "sk-abcdefghij",
       "_find_key_in 嵌套失败")
    ck(_find_key_in({"key": ""}) == "", "空串不算密钥")
    ck(_find_key_in({"key": "true"}) == "", "开关值 true 不算密钥")
    ck(_find_key_in({"key": "abc"}) == "", "太短的不算密钥")

    # 8) key_hint 不许出现在渲染输出里（发现归发现，不许打印出去）
    leak = Provider(id="z", label="z", kind="gateway", base="http://127.0.0.1:1/v1",
                    key_hint="SUPER-SECRET-DO-NOT-PRINT")
    probe(leak, timeout=1.0)
    out = render([leak])
    ck("SUPER-SECRET" not in out, "渲染输出泄露了密钥")

    # 8b) 落盘那份同样不许带密钥（2026-10-28 的真事故：render 防住了，snapshot 没防，
    #     于是 zen-gate 的 36 字符真密钥被写进了 ~/.fleet/providers_snapshot.json，
    #     还被 /api/providers 发给手机。同一件事做两遍、只防了一处。）
    ck("key" in _SECRET_FIELDS and "key_hint" in _SECRET_FIELDS,
       "_SECRET_FIELDS 必须同时盖住 key 与 key_hint")
    dumped = {k: v for k, v in asdict(leak).items() if k not in _SECRET_FIELDS}
    ck("SUPER-SECRET" not in json.dumps(dumped, ensure_ascii=False),
       "snapshot 剔除规则漏了密钥字段")

    # ---- P2：路由 ----
    # 9) vendor_of：认得出的要说对，认不出的必须是 unknown（不许瞎猜成某一家）
    ck(vendor_of("deepseek-v4.1-flash-free") == "deepseek", "deepseek 判错")
    ck(vendor_of("glm-5.3-flash-free") == "zhipu", "glm 应判 zhipu")
    ck(vendor_of("zen-gate/whatever-xyz-123") == "unknown", "认不出应 unknown")

    # 10) 模型表为空就别谈支持什么
    empty = Provider(id="e", label="e", kind="gateway", base="u", alive=True, models=[])
    ck(not supports(empty, "vision"), "空模型表不能报支持")
    vis = Provider(id="v", label="v", kind="gateway", base="u", alive=True,
                   models=["qwen2-vl-7b", "deepseek-v3"])
    ck(supports(vis, "vision"), "有 vl 模型应判支持")
    ck(not supports(vis, "audio"), "没音频模型不该判支持")

    # 11) route 选不出来必须说清原因，不许静默 None
    p2, why2 = route([], need="vision")
    ck(p2 is None and why2, "选不出也要给原因")
    ck("淘汰原因" in why2 or "排除" in why2, "原因里要能看到淘汰过程：%r" % why2)

    # 12) 判据「手动关掉降级链第一环，同一轮不中断」：exclude 掉活的那个，
    #     必须自动落到下一个活的，而不是直接放弃
    a = Provider(id="llama-8080", label="a", kind="local", base="u", alive=True,
                 models=["qwen2-7b"])
    b = Provider(id="zen-gate", label="b", kind="gateway", base="u", alive=True,
                 models=["deepseek-v3"])
    ch = [a, b]
    pa, _ = route(ch)
    ck(pa.id == "llama-8080", "默认应走链首，实得 %s" % pa.id)
    pb, _ = route(ch, exclude=["llama-8080"])
    ck(pb.id == "zen-gate", "关掉第一环应自动换下一个，实得 %s" % pb.id)

    # ---- P2：额度记账 ----
    # 13) 按「厂商+账号」记：同厂商不同账号必须分开，不许合成一笔
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        q = Quota(os.path.join(td, "q.sqlite"))
        q.add("zhipu", "acct-A", tokens=100)
        q.add("zhipu", "acct-A", tokens=50)
        q.add("zhipu", "acct-B", tokens=7)
        ck(q.used("zhipu", "acct-A") == (2, 150),
           "同账号应累加，实得 %r" % (q.used("zhipu", "acct-A"),))
        ck(q.used("zhipu", "acct-B") == (1, 7),
           "不同账号必须分开，实得 %r" % (q.used("zhipu", "acct-B"),))
        ck(q.used("deepseek") == (0, 0), "没记过的不该有数")
        ck(len(q.report()) == 2, "报告应有 2 行，实得 %d" % len(q.report()))
        q.close()

    # 14) 判据「同一家内换模型」：这条是 2026-10-25 真跑出来的——
    #     zen-gate 23 个模型走不同上游车道，前两个报 429（FreeUsageLimitError），
    #     第三个 nemotron 直接成功。只会换 provider 的版本那一轮必失败。
    multi = Provider(id="m", label="m", kind="gateway", base="u", alive=True,
                     models=["lane-a", "lane-b", "lane-c"])
    ck(pick_model(multi) == "lane-a", "默认取第一个")
    ck(pick_model(multi, skip=["lane-a"]) == "lane-b", "跳过失败车道应取下一个")
    ck(pick_model(multi, skip=["lane-a", "lane-b"]) == "lane-c", "应继续往后找")
    ck(pick_model(multi, skip=["lane-a", "lane-b", "lane-c"]) is None,
       "全试过必须返回 None（好让上层换 provider），不许回头重复试")

    # 15) 车道记忆（跨调用）：429 记的是车道，403 记的是整家，两者别混。
    #     没有这一层，下一次 chat() 会再次命中已返回 429 的端点。
    with tempfile.TemporaryDirectory() as td:
        q2 = Quota(os.path.join(td, "q2.sqlite"))
        q2.mark_lane("lane-a", "zen-gate", "429", "FreeUsageLimitError")
        q2.mark_lane("", "dsh", "403", "风控")
        ck("lane-a" in q2.blocked_models(), "429 过的车道要记住")
        ck("lane-b" not in q2.blocked_models(), "没被拒的车道不许连坐")
        ck("dsh" in q2.blocked_providers(), "403 要整家停用")
        ck("zen-gate" not in q2.blocked_providers(),
           "429 只是一条车道没钱，不许把整家拉黑")
        ck(q2.blocked_models(within_s=-1) == set(), "过期窗口内不该有（TTL 要生效）")
        ck(len(q2.lane_events()) == 2, "事件表应有 2 条")
        # 记了就得用：pick_model 必须绕开
        ck(pick_model(multi, blocked=q2.blocked_models()) == "lane-b",
           "记住的坏车道必须被绕开，实得 %r" % pick_model(
               multi, blocked=q2.blocked_models()))
        # 记账与车道记忆是两张表，别互相污染
        ck(q2.used("nvidia") == (0, 0), "记账表不该被车道事件污染")
        q2.close()

    # 16) tools 透传（P4 云侧）：给了 tools 就必须进请求体，没给就不许出现。
    #     形状由 toolschema 保证，这里只钉「透传没丢」。
    #     统一替换模块级 _HTTP（不依赖 requests 是否安装，也不改全局 requests 模块属性）。
    import types as _types
    body_probe = {}

    class _R:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "收到"}}], "usage": {}}

    def fake_post(url, headers=None, json=None, timeout=None, **kw):
        body_probe.update(json or {})
        return _R()

    orig_http = _HTTP
    try:
        globals()["_HTTP"] = _types.SimpleNamespace(post=fake_post, get=orig_http.get)
        r1 = chat([{"role": "user", "content": "hi"}], provs=ch,
                  quota=Quota(os.path.join(tempfile.mkdtemp(), "q3.sqlite")))
        ck(r1.get("ok") is True, "假 HTTP 下 chat 应成功")
        ck("tools" not in body_probe, "没给 tools 时不许出现在请求体里")
        r2 = chat([{"role": "user", "content": "hi"}], provs=ch,
                  tools=[{"type": "function",
                          "function": {"name": "pc_state", "parameters": {}}}],
                  tool_choice="auto",
                  quota=Quota(os.path.join(tempfile.mkdtemp(), "q4.sqlite")))
        ck(body_probe.get("tools") and body_probe["tools"][0]["function"]["name"]
           == "pc_state", "tools 必须原样透传")
        ck(body_probe.get("tool_choice") == "auto", "tool_choice 要透传")
        ck("raw" in r2, "响应必须带 raw —— 工具调用要从 raw 里读 tool_calls")
    finally:
        globals()["_HTTP"] = orig_http

    # 17) 回环请求必须绕过代理；公网地址不干预（2026-12-16）
    ck(_proxy_kw("http://127.0.0.1:8787/v1") == {"proxies": {"http": None, "https": None}},
       "回环地址应显式禁用代理")
    ck(_proxy_kw("http://example.com/v1") == {}, "公网地址不该被禁用代理")

    # 19) 清单过期时 stale-while-revalidate：先答旧清单、后台刷新，不阻塞等 /models
    _ls = socket.socket()
    _ls.bind(("127.0.0.1", 0))
    _ls.listen(1)
    try:
        stale_base = "http://127.0.0.1:%d/v1" % _ls.getsockname()[1]
        _MODELS_MEM.clear()
        _remember_models(stale_base, ["m-old"], 7)
        _MODELS_MEM[stale_base]["ts"] = time.time() - _MODELS_TTL - 5
        sp = Provider(id="s", label="s", kind="gateway", base=stale_base)
        t3 = time.time()
        probe(sp, timeout=0.5)
        ck(sp.alive and sp.models == ["m-old"], "过期清单应复用旧值判活，实得 %r" % sp.models)
        ck("后台刷新" in (sp.note or ""), "应标明后台刷新中：%r" % sp.note)
        ck(time.time() - t3 < 0.4, "过期不该阻塞等 /models")
    finally:
        _MODELS_MEM.clear()
        _ls.close()

    # 18) 空正文不当作答：HTTP 200 + 空 content + 无 tool_calls 必须换下一个模型重试
    calls = {"n": 0}

    class _R2:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": ""}}], "usage": {}}

    class _R3:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "答"}}], "usage": {}}

    def fake_empty(url, headers=None, json=None, timeout=None, **kw):
        calls["n"] += 1
        return _R2() if calls["n"] == 1 else _R3()

    orig_http2 = _HTTP
    try:
        globals()["_HTTP"] = _types.SimpleNamespace(post=fake_empty, get=orig_http2.get)
        r3 = chat([{"role": "user", "content": "hi"}], provs=[multi],
                  quota=Quota(os.path.join(tempfile.mkdtemp(), "q5.sqlite")))
        ck(r3.get("ok") is True, "空回后应换模型成功")
        ck(r3.get("used_model") == "lane-b", "空回应跳 lane-a 取 lane-b，实得 %r"
           % r3.get("used_model"))
        ck(any("空" in str(x) for x in (r3.get("why") or [])),
           "why 里要写明空回原因")
    finally:
        globals()["_HTTP"] = orig_http2

    # 20) 真本地 HTTP 全链路（不打桩、只连 127.0.0.1 随机端口）：
    #     无 requests 环境下 probe 也要列出模型；chat 遇 429 换车道、遇 401/500/坏 JSON 记原因。
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Gw(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "deepseek-x"}, {"id": "qwen-vl-1"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            m = req.get("model")
            if m == "lane-a":
                code, obj = 429, {"error": "lane rate limited"}
            elif m == "lane-b":
                code, obj = 200, {"choices": [{"message": {"content": "本地真通"}}],
                                  "usage": {"total_tokens": 6}}
            else:
                code, obj = 500, {"error": "boom"}
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Gw)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = "http://127.0.0.1:%d/v1" % srv.server_address[1]
        lp = Provider(id="local-http", label="local", kind="gateway", base=base)
        probe(lp, timeout=2.0)
        ck(lp.alive and lp.models == ["deepseek-x", "qwen-vl-1"],
           "本地 HTTP 无打桩 probe 应列出模型，实得 alive=%r models=%r note=%r"
           % (lp.alive, lp.models, lp.note))
        lp.models = ["lane-a", "lane-b"]
        lp.note = ""
        _MODELS_MEM.pop(base, None)
        q6 = Quota(os.path.join(tempfile.mkdtemp(), "q6.sqlite"))
        try:
            r4 = chat([{"role": "user", "content": "hi"}], provs=[lp], quota=q6)
            ck(r4.get("ok") is True and r4.get("used_model") == "lane-b"
               and r4.get("content") == "本地真通",
               "本地 HTTP 无打桩 chat 应 429 换车道成功，实得 %r" % r4)
            ck("lane-a" in q6.blocked_models(), "本地 HTTP 429 车道应记入车道记忆")
        finally:
            q6.close()
    finally:
        srv.shutdown()
        srv.server_close()

    if fails:
        print("providers selftest: FAIL")
        for f in fails:
            print("  x " + f)
        return 1
    print("providers selftest: OK（%d 个内置端点）" % len(provs))
    return 0


def main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return _selftest()
    if "--json" in argv:
        _p, data = snapshot()
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    if "--snapshot" in argv:
        path, data = snapshot()
        print("已落盘：%s（%d 个模型）" % (path, len(data["models"])))
        return 0
    provs, notes = discover()
    probe_all(provs)
    print(render(provs, notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
