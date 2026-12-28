"""天网 · 代理管理面（参考 Karing / sing-box 架构）

把 Karing「一套规则跨多订阅源、节点归一、延迟选优」的代理管理能力搬进天网。
注意：这是**管理面**（解析订阅、归一节点、加载规则、测速选优、生成分流配置），
不绑定某个核心二进制——天网现有 gitport 是克制型（只接管救得动的站），
本模块产出的节点/规则数据可喂给任意兼容核心（gitport 或 sing-box）。

数据格式直接照抄 sing-box：
- 节点：sing-box outbound 风格（type/server/server_port/uuid/password/sni/network…）
- 规则集：sing-box rule-set source JSON（{version,rules:[{domain_suffix,ip_cidr,…}]}）
- 规则应用：[{rule_set, outbound:"direct|proxy|block", name}]（抄 recommend/cn.json）

零强依赖：yaml 可用就用（解析 Clash 订阅），不可用退化为自写 mini 解析。
GBK 防线（2026-11-01 铁律）：输出可能含 ✓ ✗ → 等外字符，入口重配 UTF-8 兜底。
"""
import base64
import ipaddress
import json
import os
import re
import socket
import sys
import time
from urllib.parse import unquote

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

# 已知协议 → sing-box outbound type 的归一映射
_PROTO_MAP = {
    "vmess": "vmess", "vless": "vless", "trojan": "trojan",
    "ss": "shadowsocks", "shadowsocks": "shadowsocks",
    "shadowsocksr": "shadowsocks", "ssr": "shadowsocks",
    "socks": "socks", "socks5": "socks", "socks5h": "socks", "http": "http",
    "https": "http", "tuic": "tuic", "hysteria": "hysteria2",
    "hysteria2": "hysteria2", "wireguard": "wireguard",
    "snell": "snell", "anytls": "anytls",
}

# karing-ruleset 默认位置（克隆到 E:/xmanbian/karing-ruleset 后自动加载完整国内直连规则）
_KARING_RULESET_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "karing-ruleset")
)
if not os.path.isdir(_KARING_RULESET_DIR):
    _KARING_RULESET_DIR = os.environ.get("FLEET_KARING_RULESET") or os.path.expanduser(
        "~/.fleet/karing-ruleset"
    )


def _coerce_port(v):
    """端口归一：外部订阅里 `port:` 留空、写成字符串、甚至写成 `"443 "` 都见过。

    直接 int() 会抛 ValueError，而这发生在**解析过程中**——只要一条坏节点，
    整份订阅都解析不出来。解析层不该被单条脏数据炸掉，统一按 0 处理，后续
    生成配置时 `not server_port` 会把这条自然滤掉。
    """
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0


class ProxyNode:
    """归一后的代理节点（sing-box outbound 风格）。

    所有来源的订阅最终都归一成这个对象，保证「一套模型跨多订阅源」。
    extra 装各协议专属字段（uuid/password/sni/method/path/host/flow…）。
    """

    def __init__(self, name, proto, server, port, extra=None, source=None):
        self.name = name
        self.proto = proto            # 归一后的类型（见 _PROTO_MAP）
        self.server = server
        self.port = _coerce_port(port)
        self.extra = extra or {}
        self.source = source          # 来自哪个订阅（多源归一时区分）
        self.latency_ms = None       # 测速结果（None=未测 / -1=不可达）
        self.ok = None               # 三态：None 未测 / True 可达 / False 不可达

    def to_outbound(self):
        """导出 sing-box outbound JSON（直接可进 sing-box 配置）。"""
        ob = {"tag": self.name, "type": self.proto,
              "server": self.server, "server_port": self.port}
        ob.update(self.extra)
        return ob

    def to_dict(self):
        d = {"name": self.name, "proto": self.proto, "server": self.server,
             "port": self.port, "source": self.source,
             "latency_ms": self.latency_ms, "ok": self.ok}
        d.update({f"x_{k}": v for k, v in self.extra.items()})
        return d

    @classmethod
    def from_dict(cls, d):
        """to_dict() 的逆操作（深解/跨进程回传的节点 dict 还原成对象）。"""
        extra = {k[2:]: v for k, v in d.items() if k.startswith("x_")}
        n = cls(d.get("name"), d.get("proto"), d.get("server"),
                d.get("port", 0), extra, d.get("source"))
        n.latency_ms = d.get("latency_ms")
        n.ok = d.get("ok")
        return n

    def __repr__(self):
        lat = "?" if self.latency_ms is None else f"{self.latency_ms:.0f}ms"
        return f"<{self.proto} {self.name} {self.server}:{self.port} {lat}>"


# ───────────────────────── 订阅解析 ─────────────────────────

def _b64decode(s):
    """容错 base64：严格校验字母表+长度，解码结果必须是合法 UTF-8 文本，否则返回空串。

    用于「可能是 base64 包裹，也可能就是明文」的场景（节点名 / vmess JSON / 订阅）。
    validate=True 拒绝含 `-`、空格等非 base64 字符的明文；strict UTF-8 拒绝解码出
    乱码的短字符串（如节点名 "test" 恰好是合法 base64 但解码是二进制）。

    两种字母表都试：标准（+/）与 URL-safe（-_，SIP002 的 ss:// userinfo 用它，
    且常省掉 `=` 填充）。只认标准字母表会把 `ss://YWVz..._w0rd@host` 静默解析成
    「method=整段乱码、password 为空」的畸形节点。
    """
    s = (s or "").strip()
    if not s:
        return ""
    for altchars in (None, b"-_"):
        try:
            raw = base64.b64decode(s + "=" * (-len(s) % 4),
                                   altchars=altchars, validate=True)
        except Exception:
            continue
        try:
            text = raw.decode("utf-8", "strict")
        except UnicodeDecodeError:
            continue
        # 解码出控制字节说明原串其实是明文：如节点名 "HK" 恰好是合法 base64，
        # 解出来是 0x1c —— 不能把这种「看着像 base64 的短名字」改写成乱码。
        if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in text):
            continue
        return text
    return ""


def _try_yaml():
    try:
        import yaml  # 环境已有 6.0.3
        return yaml
    except ModuleNotFoundError:
        return None


def parse_clash_yaml(text, source="clash"):
    """解析 Clash / Clash.Meta YAML 订阅，抽出 proxies 列表。

    有 yaml 走标准库；没有则退化到 mini 解析（只认 proxies 下的扁平字段）。
    返回 ProxyNode 列表。
    """
    nodes = []
    y = _try_yaml()
    data = None
    if y:
        try:
            data = y.safe_load(text)
        except Exception:
            data = None
    if isinstance(data, dict) and isinstance(data.get("proxies"), list):
        for p in data["proxies"]:
            if not isinstance(p, dict):
                continue
            try:
                nodes.append(_clash_item_to_node(p, source))
            except Exception:
                continue   # 单条脏节点不连坐整份订阅
    else:
        nodes = _mini_clash(text, source)
    return nodes


def _clash_item_to_node(p, source):
    proto = _PROTO_MAP.get((p.get("type") or "").lower())
    name = p.get("name", "")
    server = p.get("server", "")
    port = p.get("port", 0)
    extra = {}
    # 各协议专属字段归一
    for k in ("uuid", "password", "cipher", "method", "sni", "servername",
              "network", "path", "host", "flow", "tls", "skip-cert-verify",
              "alterId", "encryption", "plugin", "plugin-opts"):
        if k in p:
            extra[k] = p[k]
    # Clash 的 ws/grpc 传输常嵌在 ws-opts/grpc-opts
    for opt_key, dst in (("ws-opts", "ws"), ("grpc-opts", "grpc")):
        if opt_key in p and isinstance(p[opt_key], dict):
            extra[dst] = p[opt_key]
    if proto is None:
        proto = (p.get("type") or "unknown").lower()
    return ProxyNode(name, proto, server, port, extra, source)


def _mini_clash(text, source):
    """无 yaml 时的退化解析：只认 proxies: 下 `- key: value` 扁平结构。"""
    nodes = []
    lines = text.splitlines()
    cur = None
    in_proxies = False
    for ln in lines:
        s = ln.rstrip()
        if re.match(r"^proxies:\s*$", s):
            in_proxies = True
            continue
        if in_proxies and re.match(r"^\S", s):  # 退出了 proxies 块
            in_proxies = False
        if not in_proxies:
            continue
        m = re.match(r"^\s{2,}-\s*(\w+):\s*(.*)$", s)  # 列表项首项
        if m:
            if cur:
                nodes.append(_mini_node(cur, source))
            cur = {m.group(1): _strip(m.group(2))}
            continue
        m2 = re.match(r"^\s{4,}(\w[\w-]*):\s*(.*)$", s)
        if m2 and cur is not None:
            cur[m2.group(1)] = _strip(m2.group(2))
    if cur:
        nodes.append(_mini_node(cur, source))
    return nodes


def _strip(v):
    return v.strip().strip('"').strip("'")


def _mini_node(d, source):
    proto = _PROTO_MAP.get((d.get("type") or "").lower(),
                           (d.get("type") or "unknown").lower())
    # extra 不能带 type/name/server/port，否则 to_outbound() 的 ob.update(extra)
    # 会把 sing-box 类型改回 Clash 的 "ss" 并混入 name/port 字段。
    extra = {k: v for k, v in d.items() if k not in ("name", "type", "server", "port")}
    return ProxyNode(d.get("name", ""), proto, d.get("server", ""),
                     d.get("port", 0) or 0, extra, source)


_HOST_PORT = re.compile(
    r"^(?P<host>\[[0-9A-Fa-f:.%]+\]|[^:/?#\[\]]+):(?P<port>\d+)$")


def _link_name(uri, fallback):
    """取链接 `#fragment` 里的节点名：先 percent-decode，再尝试 base64 解名。

    订阅里的中文名/emoji 名基本都是 URL 编码的（`#%E9%A6%99%E6%B8%AF`），
    不解码就会把 `%E9%A6%99...` 原样当成节点名。
    """
    name = unquote(uri.split("#", 1)[1]) if "#" in uri else ""
    name = name.strip()
    if not name:
        return fallback
    return _b64decode(name) or name


def _host_port(hostpart):
    """`host:port` / `[::1]:port` → (host, port)；不合法或端口越界返回 (None, 0)。"""
    m = _HOST_PORT.match(hostpart or "")
    if not m:
        return None, 0
    port = int(m.group("port"))
    if not (1 <= port <= 65535):
        return None, 0
    return m.group("host").strip("[]"), port


def _split_link(uri):
    """用 urlsplit 拆链接 → (auth 原文, host, port, query)；不合法返回 None。

    旧的 `[^@]*@` + `[^:/?#]+` 正则遇到 IPv6 字面量（`[::1]:1080`）或密码里带
    原始 `@` 就整条丢节点；urlsplit 走标准 netloc 解析，支持 `[v6]` 与最后一个 `@`。
    """
    from urllib.parse import urlsplit
    try:
        u = urlsplit(uri)
        port = u.port
    except ValueError:
        return None
    if not u.hostname or not port or not (1 <= port <= 65535):
        return None
    auth = u.netloc.rpartition("@")[0] if "@" in u.netloc else None
    return auth, u.hostname, port, u.query


def _parse_vless_trojan(uri, proto):
    """vless:// / trojan:// / socks:// / http:// 这类 `scheme://user@host:port?query#name`"""
    parsed = _split_link(uri)
    if not parsed or parsed[0] is None:
        return None
    _auth, host, port, query = parsed
    extra = {}
    for kv in query.split("&"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            extra[k] = unquote(v)   # 参数是 URL 编码的（path=%2Fws → /ws）
    if proto == "vless" and _auth:
        extra.setdefault("uuid", unquote(_auth))
    elif proto == "trojan" and _auth:
        extra.setdefault("password", unquote(_auth))
    elif proto in ("socks", "http") and _auth:
        cred = unquote(_auth)
        if ":" not in cred:
            cred = _b64decode(cred) or cred   # socks://base64(user:pass)@ 也常见
        if ":" in cred:
            u, p = cred.split(":", 1)
            extra["username"], extra["password"] = u, p
        elif cred:
            extra["username"] = cred
    name = _link_name(uri, f"{proto}-{host}")
    return ProxyNode(name, proto, host, port, extra, "v2ray-link")


def _parse_hysteria2(uri):
    """hysteria2:// / hy2:// 链接：`hysteria2://password@server:port?sni=...&insecure=1&obfs=...#name`

    hy2:// 是 hysteria2 的旧式短名（yaml 与链接里都常见），一并处理。
    常用参数：sni / insecure / obfs(salamander) / obfs-password / upmbps / downmbps /
    ports(多端口) / alpn / pinSHA256 / ip_version。
    """
    parsed = _split_link(uri)
    if not parsed or not parsed[0]:
        return None
    _auth, host, port, query = parsed
    extra = {"password": unquote(_auth)}
    for kv in query.split("&"):
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        extra[k] = unquote(v)
    # 归一：sni→servername、insecure→skip-cert-verify、obfs-password→obfs 密码
    if extra.get("sni"):
        extra.setdefault("servername", extra["sni"])
    if extra.get("insecure") in ("1", "true", "True"):
        extra["skip-cert-verify"] = True
    name = _link_name(uri, f"hy2-{host}")
    return ProxyNode(name, "hysteria2", host, port, extra, "v2ray-link")


def parse_v2ray_links(text, source="v2ray"):
    """逐行解析 vmess:// vless:// trojan:// ss:// hysteria2:// socks:// http:// 链接。

    单行畸形只丢这一行：一条坏链接（比如 port 写成 `abc` 的 vmess）不能把整份
    订阅的其余节点一起带崩——订阅是外部数据，容错边界必须画在「行」上。
    """
    nodes = []
    for raw in text.splitlines():
        u = raw.strip()
        if not u or "://" not in u:
            continue
        scheme = u.split("://", 1)[0].lower()
        try:
            if scheme == "vmess":
                n = _parse_vmess(u)
            elif scheme in ("vless", "trojan", "socks", "socks5", "socks5h", "http", "https"):
                n = _parse_vless_trojan(u, _PROTO_MAP.get(scheme, scheme))
            elif scheme in ("ss", "shadowsocks"):
                n = _parse_ss(u)
            elif scheme in ("hysteria2", "hy2"):
                n = _parse_hysteria2(u)
            else:
                continue
        except Exception:
            continue
        if n:
            n.source = source
            nodes.append(n)
    return nodes


def _parse_vmess(uri):
    """vmess:// 是 base64 的 JSON：`{"v":"2","ps":"名","add":"host","port":123,"id":"uuid",...}`

    额外提取 ws/tls 关键字段：net(传输)/tls/sni/host/path/alpn，否则 ws+tls 节点会缺字段。
    """
    b = uri.split("://", 1)[1].split("#")[0]
    j = _b64decode(b)
    try:
        d = json.loads(j)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    name = d.get("ps") or d.get("remark") or "vmess"
    extra = {"uuid": d.get("id"), "alterId": d.get("aid", 0),
             "security": d.get("scy", "auto"), "network": d.get("net", "tcp")}
    if d.get("tls") in ("tls", "true", "1", True):
        extra["tls"] = True
    if d.get("sni"):
        extra["servername"] = d["sni"]
    if d.get("host"):
        extra["host"] = d["host"]
    if d.get("path"):
        extra["path"] = d["path"]
    if d.get("alpn"):
        extra["alpn"] = d["alpn"]
    try:
        port = int(d.get("port", 0) or 0)
    except (TypeError, ValueError):
        port = 0   # 外部订阅里 port 写成字符串/空值都见过，丢掉端口好过整份订阅解析崩
    return ProxyNode(name, "vmess", d.get("add", ""), port, extra, "v2ray-link")


def _parse_ss(uri):
    """ss:// 三种形态：
    ① SIP002：ss://base64url(method:password)@host:port/?plugin=...#name
    ② 明文：ss://method:password@host:port#name
    ③ 旧式整段 base64：ss://base64(method:password@host:port)#name

    ③ 是老机场至今仍在发的格式，原来只认 ①②，这类订阅会被整条丢掉。
    """
    body = uri.split("://", 1)[1].split("#")[0].split("?", 1)[0].rstrip("/")
    name = _link_name(uri, "ss")
    if "@" in body:
        left, hostpart = body.rsplit("@", 1)
        cred = _b64decode(left) or unquote(left)
    else:
        dec = _b64decode(body) or _b64decode(unquote(body))
        if not dec or "@" not in dec:
            return None
        cred, _, hostpart = dec.rpartition("@")
    host, port = _host_port(hostpart)
    if not host or ":" not in (cred or ""):
        return None
    method, _, password = cred.partition(":")
    return ProxyNode(name, "shadowsocks", host, port,
                     {"method": method.strip(), "password": password},
                     "v2ray-link")


def parse_singbox_json(obj_or_text, source="sing-box"):
    """解析 sing-box 配置里的 outbounds（type 属代理协议的那些）。"""
    if isinstance(obj_or_text, str):
        try:
            obj = json.loads(obj_or_text)
        except Exception:
            return []
    else:
        obj = obj_or_text
    nodes = []
    outs = obj.get("outbounds", []) if isinstance(obj, dict) else []
    proxy_types = set(_PROTO_MAP.values())
    for o in outs:
        if not isinstance(o, dict):
            continue
        t = o.get("type", "")
        if t not in proxy_types:
            continue
        nodes.append(ProxyNode(
            o.get("tag", o.get("server", "")), t,
            o.get("server", ""), o.get("server_port", 0),
            {k: v for k, v in o.items() if k not in ("tag", "type", "server", "server_port")},
            source))
    return nodes


def parse_subscription(raw, fmt=None, source="subscription"):
    """自动判断格式并解析：Clash YAML / sing-box JSON / V2ray 链接串 / 混合。

    返回 ProxyNode 列表。多格式混合时取并集（Karing 的「一套规则跨多源」前提）。
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    # sing-box JSON
    if raw.lstrip().startswith("{"):
        try:
            return parse_singbox_json(raw, source)
        except Exception:
            pass
    # 含 vmess:// vless:// socks5:// hysteria2:// 等链接 → 链接串
    # 旧正则 `socks` + `s?` 匹配不到 `socks5://`，整条订阅掉到 YAML 分支返回空。
    if re.search(r"^(vmess|vless|trojan|ss|socks5h|socks5?|https?|hysteria2|hy2)://", raw, re.M | re.I):
        return parse_v2ray_links(raw, source)
    # 否则当 Clash YAML
    if fmt == "clash" or raw.lstrip().startswith("proxies:") or "proxies:" in raw[:4000]:
        return parse_clash_yaml(raw, source)
    return parse_clash_yaml(raw, source)


# ───────────────────────── 逆向解析兜底 ─────────────────────────

def _try_full_b64(raw):
    """尝试把整段当 base64 解码（很多订阅是 base64 包裹的自定义格式）。

    只接受「解码后像文本」的结果，避免把恰好能 base64 解的二进制误判。
    先剥掉所有空白：`base64` 命令行默认按 76 列折行，多行包裹的订阅
    （机场后台导出常见）原来因为 `"\\n" in s` 直接被拒，救不回来。
    """
    s = re.sub(r"\s+", "", raw or "")
    if not s:
        return None
    try:
        d = base64.b64decode(s + "=" * (-len(s) % 4))
    except Exception:
        return None
    if d and all(32 <= b < 127 or b in (9, 10, 13) for b in d[:200]):
        return d
    return None


def _samples_from_text(text):
    """文本 → proto_reverse 的样本列表（每行一帧，限前 50 行，太长无意义）。"""
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln:
            out.append(ln.encode("utf-8", "replace"))
        if len(out) >= 50:
            break
    if not out and text:
        out.append(text.encode("utf-8", "replace"))
    return out


def deep_analyze(raw):
    """常规解析不成的兜底：先解 base64 包裹再回喂解析器，仍不成再逆向拆字节结构。

    免费订阅最常见的隐藏形式是「整段 base64 包裹的自定义链接串/JSON/YAML」——
    常规 parse_subscription 因首字符不是 {/vmess:// 而漏判。这里先解包重解析，
    救回节点（method="reversed" 但 nodes 非空）；实在救不回才交给 proto_reverse
    拆结构（method="reversed" 且 deep 有报告），拆不出则如实 method="failed"。

    返回 {method, nodes, deep?}：
      - method="standard"：常规解析已识别，nodes 非空（不走兜底）
      - method="reversed"：常规未识别，但 base64 解包后救回节点（nodes 非空），
                           或已用 proto_reverse 拆出结构（deep 非空）
      - method="failed"：都未给出结论（如实说明）
    """
    nodes = parse_subscription(raw)
    if nodes:
        return {"method": "standard", "nodes": [n.to_dict() for n in nodes], "deep": None}
    # 第一层兜底：base64 解包 → 再回喂解析器（救回节点）
    decoded = _try_full_b64(raw)
    if decoded:
        try:
            payload = decoded.decode("utf-8", "replace") if isinstance(decoded, (bytes, bytearray)) else decoded
            rescued = parse_subscription(payload)
            if rescued:
                return {"method": "reversed", "nodes": [n.to_dict() for n in rescued],
                        "b64_decoded": True,
                        "deep": None,
                        "note": "整段 base64 包裹，解包后救回节点"}
        except Exception:
            pass
        payload = decoded.decode("utf-8", "replace") if isinstance(decoded, (bytes, bytearray)) else raw
    else:
        payload = raw
    # 第二层兜底：proto_reverse 拆字节结构（不假装解析成节点，拆得出就报，拆不出如实说）
    samples = _samples_from_text(payload)
    if not samples:
        return {"method": "failed", "nodes": [], "err": "无可用样本"}
    try:
        from . import proto_reverse as PR
        report = PR.proto_report(samples, hunt_checksum=True)
        return {"method": "reversed", "nodes": [], "b64_decoded": decoded is not None,
                "deep": report,
                "note": "常规解析与 base64 解包都未识别，已用天网协议逆向拆解字节结构（见 deep 字段）"}
    except Exception as e:  # 逆向引擎自身异常也不能让调用方崩
        return {"method": "failed", "nodes": [], "err": str(e)}


# ───────────────────────── 延迟探测 ─────────────────────────

def probe_node(node, timeout=3.0):
    """TCP connect 到 server:port 测 RTT。

    这是「节点可达性 + 基础延迟」探针（Karing 测的是 outbound 端到端延迟，
    但天网克制场景下先测 TCP 连通性，足够支撑选优与多机出口健康度判断）。
    ok=True 可达；ok=False 不可达（latency_ms=-1）。

    地址族交给 getaddrinfo 决定：原来写死 AF_INET，IPv6 节点（`::1` / 2408:…）
    一律 gaierror 判死，而天网跨网络直连恰恰吃就是 IPv6 这条资源——活的 v6 节点
    被永久标成不可达，pick_best 永远跳过它。多个地址按顺序试，总耗时不超过 timeout。
    """
    t0 = time.monotonic()
    try:
        infos = socket.getaddrinfo(node.server, node.port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        infos = []
    ok = False
    rtt_ms = -1
    for fam, typ, proto, _canon, sa in infos:
        remain = timeout - (time.monotonic() - t0)
        if remain <= 0:
            break
        try:
            sock = socket.socket(fam, typ, proto)
        except OSError:
            continue
        sock.settimeout(remain)
        t_conn = time.monotonic()
        try:
            sock.connect(sa)
            ok = True
            rtt_ms = round((time.monotonic() - t_conn) * 1000, 1)
        except (OSError, socket.timeout):
            ok = False
        finally:
            try:
                sock.close()
            except Exception:
                pass
        if ok:
            break
    if ok:
        node.latency_ms = rtt_ms
        node.ok = True
    else:
        node.latency_ms = -1
        node.ok = False
    return node


def probe_all(nodes, timeout=3.0, max_workers=16):
    """并发测速（ThreadPoolExecutor 随用随关，保持返回顺序与原列表就地更新）。

    旧实现完全忽略 `max_workers` 纯串行跑，32 个超时节点按 timeout=3s 要干等 96s，
    `proxy.test`/`proxy.pick` 在普通订阅规模下就会卡到不可用。
    """
    nodes = list(nodes)
    if not nodes:
        return nodes
    try:
        workers = max(1, min(int(max_workers or 1), len(nodes)))
    except (TypeError, ValueError):
        workers = min(16, len(nodes))
    if workers == 1:
        for n in nodes:
            probe_node(n, timeout)
        return nodes
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="proxymgr-probe") as ex:
        list(ex.map(lambda n: probe_node(n, timeout), nodes))
    return nodes


# ───────────────────────── 规则集 + 路由 ─────────────────────────

def _clean_host(v):
    """去掉 host 两端空白、端口或 IPv6 方括号：`[::1]:443`/`[::1]`→`::1`，`a.com:443`→`a.com`。"""
    s = (v or "").strip()
    if s.startswith("["):
        end = s.find("]")
        return s[1:end] if end > 0 else s
    if s.count(":") == 1:
        h, _, p = s.partition(":")
        if p.isdigit():
            return h
    return s


def _as_list(v):
    """规则字段归一成列表：sing-box rule-set 允许 `"domain_suffix": "x.com"` 单值写法。

    不归一的话 `set.update("x.com")` 会把字符串拆成单个字符进集合——规则静默失效，
    而且往域名后缀集合里塞进一堆单字符垃圾。
    """
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    try:
        return list(v)
    except TypeError:
        return []


class RuleSet:
    """sing-box rule-set source 格式规则集：{version,rules:[{domain,domain_suffix,domain_keyword,ip_cidr,geoip,geosite}]}"""

    def __init__(self, tag, data=None):
        self.tag = tag
        self.domains = set()        # 精确域名
        self.domain_suffix = set()  # 后缀（*.example.com）
        self.domain_keyword = set()
        self.ip_cidrs = []          # ipaddress 网络对象
        if data:
            self.load(data)

    def load(self, data):
        for rule in (data.get("rules") or []):
            if not isinstance(rule, dict):
                continue
            self.domains.update(x.lower() for x in _as_list(rule.get("domain")) if isinstance(x, str))
            self.domain_suffix.update(x.lower() for x in _as_list(rule.get("domain_suffix")) if isinstance(x, str))
            self.domain_keyword.update(x.lower() for x in _as_list(rule.get("domain_keyword")) if isinstance(x, str))
            for c in _as_list(rule.get("ip_cidr")):
                try:
                    self.ip_cidrs.append(ipaddress.ip_network(c, strict=False))
                except ValueError:
                    pass

    def matches_domain(self, host):
        # 旧写法 `.split(":")[0]` 会把 IPv6（`2001:db8::1`/`[::1]`）截成 `2001` 或 `[`。
        # rstrip(".")：FQDN 写法 `taobao.com.` 是合法的，不去掉尾点会漏匹配、被送去代理。
        host = _clean_host(host).lower().rstrip(".")
        if not host:
            return False
        if host in self.domains:
            return True
        for suf in self.domain_suffix:
            s = suf.lstrip("*.")
            if host == s or host.endswith("." + s):
                return True
        for kw in self.domain_keyword:
            if kw.lower() in host:
                return True
        return False

    def matches_ip(self, ip):
        try:
            addr = ipaddress.ip_address(_clean_host(ip))
        except ValueError:
            return False
        return any(addr in net for net in self.ip_cidrs)


class RouteTable:
    """规则应用表（抄 recommend/cn.json 的 [{rule_set, outbound, name}] 结构）。

    outbound 取值：direct（直连）/ proxy（走代理）/ block（拦截）。
    多条规则按顺序匹配，先匹配先生效；无命中走默认 outbound。
    """

    def __init__(self, default="direct"):
        self.default = default
        self.rules = []          # [(RuleSet, outbound, name)]
        self._index = {}         # tag -> RuleSet（便于动态增删）

    def add_ruleset(self, ruleset, outbound, name=None):
        self._index[ruleset.tag] = ruleset
        self.rules.append((ruleset, outbound, name or ruleset.tag))

    def from_spec(self, spec):
        """spec 形如 recommend/cn.json 的 rules 数组：
        [{rule_set:["geosite:apple-cn"], outbound:"direct", name:"苹果"}]
        其中 geosite:/geoip: 前缀映射到已加载的 _index。
        """
        for r in spec or []:
            if not isinstance(r, dict):
                continue
            outbound = r.get("outbound", self.default)
            name = r.get("name")
            # sing-box 允许 `"rule_set": "tag"` 单字符串写法；直接 for 字符串会逐字符拆散，
            # `rule_set: None` 则抛 TypeError。统一走 _as_list 归一。
            for rs_tag in _as_list(r.get("rule_set")):
                if not isinstance(rs_tag, str) or not rs_tag:
                    continue
                tag = rs_tag.split(":", 1)[1] if rs_tag.startswith(("geosite:", "geoip:")) else rs_tag
                rs = self._index.get(rs_tag) or self._index.get(tag)
                if rs:
                    self.rules.append((rs, outbound, name))
                # 未加载的 rule_set 跳过（不报错，规则是数据不是代码）

    def route(self, host=None, ip=None):
        for rs, outbound, name in self.rules:
            if host and rs.matches_domain(host):
                return outbound, name
            # host 传的就是 IP 字面量（含 `[::1]` / `192.168.1.1:80`）时也按 IP 规则匹配，
            # 原来只查显式 `ip=` 参数，导致 host 填本机/内网 IP 反被判去代理。
            if (ip or host) and rs.matches_ip(ip or host):
                return outbound, name
        return self.default, None

    def decision(self, host=None, ip=None):
        out, name = self.route(host, ip)
        return {"outbound": out, "rule": name}


# ───────────────────────── 选优 ─────────────────────────

def pick_best(nodes, prefer="latency", only_ok=True):
    """按延迟选最优节点。only_ok 时只从可达节点里选；不可达节点永远排在可达之后。"""
    cand = [n for n in nodes if (not only_ok) or (n.ok is True)]
    if not cand:
        cand = [n for n in nodes if n.latency_ms is not None and n.latency_ms >= 0 and n.ok is not False]
    if not cand:
        cand = [n for n in nodes if n.ok is not False]
    if not cand:
        return None
    if prefer == "latency":
        # 不可达节点 latency_ms=-1，若只按数值升序排会排在 50ms 活节点前面。
        cand.sort(key=lambda n: (
            0 if n.ok is True else 1,
            n.latency_ms if (n.latency_ms is not None and n.latency_ms >= 0) else 1e9,
        ))
    return cand[0]


# ───────────────────────── 内置 + 外部规则加载 ─────────────────────────

# 内置精简国内直连（无外部依赖也能跑；完整版靠 load_karing_ruleset）
BUILTIN_CN_DOMAINS = [
    "baidu.com", "qq.com", "taobao.com", "jd.com", "tmall.com", "163.com",
    "sina.com.cn", "weibo.com", "163.com", "aliyun.com", "alicdn.com",
    "bilibili.com", "iqiyi.com", "youku.com", "tencent.com", "tencentcloud.com",
    "hao123.com", "sohu.com", "ifeng.com", "xinhuanet.com", "people.com.cn",
    "gov.cn", "edu.cn", "chinatax.gov.cn", "icbc.com.cn", "ccb.com",
    "abchina.com", "bankcomm.com", "cmbchina.com", "cnki.net", "cas.cn",
]
BUILTIN_CN_SUFFIX = [
    "*.baidu.com", "*.qq.com", "*.taobao.com", "*.jd.com", "*.tmall.com",
    "*.163.com", "*.sina.com.cn", "*.weibo.com", "*.aliyun.com", "*.alicdn.com",
    "*.bilibili.com", "*.iqiyi.com", "*.youku.com", "*.tencent.com",
    "*.tencentcloud.com", "*.gov.cn", "*.edu.cn", "*.cn",
]
BUILTIN_CN_CIDR = ["10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16",
                   "127.0.0.0/8", "1.0.1.0/24", "1.2.4.0/22", "1.4.4.0/22"]


def builtin_cn_ruleset():
    rs = RuleSet("cn-direct")
    rs.domains.update(BUILTIN_CN_DOMAINS)
    rs.domain_suffix.update(BUILTIN_CN_SUFFIX)
    for c in BUILTIN_CN_CIDR:
        try:
            rs.ip_cidrs.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            pass
    return rs


# 本机/局域网必须直连：不放在「国内直连」里，因为加载了 karing 完整规则集时
# 内置那份会被整个替换掉，而 karing 的 ChinaIp 不含 ::1/fe80::/fc00::，IPv6 回环
# 和局域网会被判去代理 —— 直连自己设备的第一条就可能先绕进代理。
LOCAL_DIRECT_CIDR = [
    "127.0.0.0/8", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fe80::/10", "fc00::/7",
]


def local_direct_ruleset():
    rs = RuleSet("local-direct")
    for c in LOCAL_DIRECT_CIDR:
        try:
            rs.ip_cidrs.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            pass
    rs.domains.update({"localhost"})
    rs.domain_suffix.update({"localhost", "local"})
    return rs


def load_karing_ruleset(dir_path=None):
    """从 karing-ruleset 目录加载完整国内直连规则（ChinaDomain/ChinaIp），覆盖内置精简版。

    直接引用外部目录，不复制数据。返回 RuleSet 或 None（目录不存在）。
    """
    d = dir_path or _KARING_RULESET_DIR
    if not os.path.isdir(d):
        return None
    rs = RuleSet("cn-direct")
    for rel in ("ACL4SSR/ChinaDomain.json", "ACL4SSR/ChinaIp.json"):
        fp = os.path.join(d, rel)
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                rs.load(json.load(f))
        except Exception:
            pass
    return rs if (rs.domains or rs.domain_suffix or rs.ip_cidrs) else None


def default_routetable():
    """默认路由表：本机/局域网与国内直连，其余代理；广告/隐私类可后续挂 block。"""
    rt = RouteTable(default="proxy")
    rt.add_ruleset(local_direct_ruleset(), "direct", "本机/局域网直连")
    cn = load_karing_ruleset() or builtin_cn_ruleset()
    rt.add_ruleset(cn, "direct", "国内直连")
    return rt


# ───────────────────────── 自测 ─────────────────────────

def _selftest():
    print("== proxymgr 自测 ==")
    fails = []

    def chk(cond, msg):
        print(("  ✓ " if cond else "  ✗ ") + msg)
        if not cond:
            fails.append(msg)

    # 1) Clash YAML 解析
    clash = """
proxies:
  - name: "HK-1"
    type: vmess
    server: hk.example.com
    port: 443
    uuid: 11111111-2222-3333-4444-555555555555
    alterId: 0
    cipher: auto
    network: ws
    ws-opts:
      path: /path
  - name: "JP-ss"
    type: ss
    server: jp.example.com
    port: 8388
    cipher: aes-256-gcm
    password: secret123
"""
    nodes = parse_clash_yaml(clash, "test-clash")
    chk(len(nodes) == 2, f"Clash 解析出 2 个节点（实际 {len(nodes)}）")
    chk(nodes[0].proto == "vmess" and nodes[0].extra.get("uuid") ==
        "11111111-2222-3333-4444-555555555555", "vmess 字段归一正确")
    chk(nodes[0].extra.get("ws", {}).get("path") == "/path", "ws-opts 嵌进去")
    # Clash 的 ss 加密字段叫 cipher（部分实现也用 method），两者都进 extra
    _ss_cipher = nodes[1].extra.get("cipher") or nodes[1].extra.get("method")
    chk(nodes[1].proto == "shadowsocks" and _ss_cipher == "aes-256-gcm", "ss 协议归一 + cipher")

    # 2) V2ray 链接解析
    vless = "vless://abcd-ef01-2345@sg.example.com:443?type=ws&security=tls#Singapore-1"
    trojan = "trojan://pass@hk2.example.com:443?sni=hk2.example.com#HK-2"
    vnodes = parse_v2ray_links(vless + "\n" + trojan)
    chk(len(vnodes) == 2, f"V2ray 链接解析出 2 个（实际 {len(vnodes)}）")
    chk(vnodes[0].proto == "vless" and vnodes[0].extra.get("uuid") ==
        "abcd-ef01-2345", "vless uuid 提取")
    chk(vnodes[1].proto == "trojan" and vnodes[1].extra.get("password") ==
        "pass", "trojan password 提取")
    chk(vnodes[0].name == "Singapore-1", "链接 #name 解码为节点名")

    # 3) sing-box JSON 解析
    sb = {"outbounds": [
        {"tag": "direct", "type": "direct"},
        {"tag": "gateway", "type": "socks", "server": "127.0.0.1", "server_port": 7890,
         "username": "u", "password": "p"},
    ]}
    snodes = parse_singbox_json(sb)
    chk(len(snodes) == 1 and snodes[0].proto == "socks", "sing-box 只抽代理 outbound")
    chk(snodes[0].extra.get("username") == "u", "sing-box extra 保留")

    # 4) 自动判断格式
    auto = parse_subscription(clash, source="auto")
    chk(len(auto) == 2, "parse_subscription 自动判 Clash")
    auto2 = parse_subscription(vless, source="auto")
    chk(len(auto2) == 1 and auto2[0].proto == "vless", "parse_subscription 自动判链接")

    # 5) 延迟探测（不依赖外网：用确定超时 + 确定拒绝的本地目标）
    t = ProxyNode("loopback-deny", "socks", "127.0.0.1", 1)
    probe_node(t, timeout=1.0)
    chk(t.ok is False and t.latency_ms == -1, "不可达节点 ok=False")
    t2 = ProxyNode("unreach", "socks", "198.51.100.1", 1)  # TEST-NET-2，必超时
    probe_node(t2, timeout=0.5)
    chk(t2.ok is False, "超时节点 ok=False")
    # 选优：两个不可达里挑不出可达，返回 None 不崩
    best = pick_best([t, t2])
    chk(best is None, "全不可达时 pick_best 返回 None 不崩")

    # 6) 规则集 + 路由
    rt = default_routetable()
    d_cn = rt.route("www.baidu.com")
    chk(d_cn[0] == "direct", f"baidu 走直连（实际 {d_cn}）")
    d_github = rt.route("github.com")
    chk(d_github[0] == "proxy", f"github 走代理（实际 {d_github}）")
    # 内置规则（无 karing 目录时）也应生效
    rt2 = RouteTable(default="proxy")
    rt2.add_ruleset(builtin_cn_ruleset(), "direct", "国内直连")
    chk(rt2.route("www.qq.com")[0] == "direct", "内置 *.qq.com 直连")
    chk(rt2.route(ip="192.168.1.1")[0] == "direct", "私有网段直连")

    # 7) 外部规则集加载（若 karing-ruleset 存在）
    kr = load_karing_ruleset()
    if kr:
        chk(len(kr.domain_suffix) > 100, f"karing 国内域名规则已加载（{len(kr.domain_suffix)} 后缀）")
        print(f"  · 已引用 karing-ruleset：{len(kr.domain_suffix)} 域名后缀 / {len(kr.ip_cidrs)} 网段")
    else:
        print("  · 未找到 karing-ruleset 目录，使用内置精简规则（已 clone 到 E:/xmanbian/karing-ruleset 后会自动加载完整版）")

    # 8) 逆向解析兜底：无法识别的格式交给 proto_reverse 拆结构（不崩、不假装成功）
    weird = "ZGZne2NvbnRlbnR9"  # base64("dfg{content}")，伪数据，常规解析识别不了
    da = deep_analyze(weird)
    chk(da["method"] in ("reversed", "failed"), f"无法识别格式走 deepen 兜底（实际 {da['method']}）")
    chk(da["method"] != "standard" or len(da["nodes"]) > 0, "兜底不会把失败包装成成功")
    # 常规可识别的不走 deepest
    da2 = deep_analyze(clash)
    chk(da2["method"] == "standard" and len(da2["nodes"]) == 2, "可识别格式走 standard，不误触发逆向")
    print(f"  · deep_analyze 兜底路径：method={da['method']}")

    # 9) 阶段4：hysteria2 链接解析
    hy2 = "hysteria2://pass123@hy2.example.com:443?sni=hy2.example.com&insecure=1&obfs=salamander&obfs-password=obfs123&upmbps=100#HY2"
    hnodes = parse_v2ray_links(hy2)
    chk(len(hnodes) == 1 and hnodes[0].proto == "hysteria2", "hysteria2 链接解析")
    chk(hnodes[0].extra.get("password") == "pass123", "hysteria2 password")
    chk(hnodes[0].extra.get("obfs") == "salamander" and
        hnodes[0].extra.get("obfs-password") == "obfs123", "hysteria2 obfs 字段")
    chk(hnodes[0].extra.get("skip-cert-verify") is True, "hysteria2 insecure 归一")

    # 10) 阶段5：deep_analyze base64 解包救回节点
    wrapped = base64.b64encode(vless.encode()).decode()
    da3 = deep_analyze(wrapped)
    chk(da3["method"] == "reversed" and len(da3.get("nodes", [])) == 1,
        "base64 包裹订阅深解救回节点")

    # 11) 短明文名不被 base64 误判
    chk(_b64decode("JP-ss") == "", "短明文名不误判 base64")
    _cn_b64 = base64.b64encode("香港".encode()).decode()
    chk(_b64decode(_cn_b64) == "香港", "合法 base64 中文名正确解码")
    chk(_b64decode("HK") == "", "两位合法 base64 的明文名不被解成控制字符")

    # 12) ss 三种写法：SIP002 / 明文 / 旧式整段 base64
    legacy_ss = "ss://" + base64.b64encode(
        b"aes-256-gcm:secret@1.2.3.4:8388").decode() + "#%E8%80%81%E5%BC%8F"
    ln = parse_v2ray_links(legacy_ss)
    chk(len(ln) == 1 and ln[0].extra == {"method": "aes-256-gcm", "password": "secret"}
        and ln[0].name == "老式", f"旧式整段 base64 的 ss:// 能解出节点（实际 {ln}）")
    _u = base64.urlsafe_b64encode(b"aes-128-gcm:pa?ss/w0rd").decode().rstrip("=")
    sn = parse_v2ray_links("ss://%s@[2001:db8::1]:8388#v6" % _u)
    chk(len(sn) == 1 and sn[0].extra.get("password") == "pa?ss/w0rd"
        and sn[0].server == "2001:db8::1", f"SIP002 base64url + IPv6 字面量（实际 {sn}）")

    # 13) 链接里的 percent 编码要还原（名字与参数）
    pn = parse_v2ray_links(
        "vless://uuid-1@sg.example.com:443?type=ws&path=%2Fws#%E9%A6%99%E6%B8%AF")
    chk(pn and pn[0].name == "香港" and pn[0].extra.get("path") == "/ws",
        f"#name 与 query 参数 percent-decode（实际 {pn[0].name!r}/{pn[0].extra.get('path')!r}）")

    # 14) 一行畸形不拖垮整份订阅（坏节点留 port=0，proxycore 生成配置时自会过滤）
    bad_vmess = "vmess://" + base64.b64encode(
        b'{"add":"x.com","port":"abc","id":"u"}').decode()
    mix = parse_v2ray_links(bad_vmess + "\n" + "trojan://p@ok.example.com:443#ok")
    chk(len(mix) == 2 and mix[0].port == 0 and mix[1].name == "ok",
        "vmess port 非数字不抛异常，后续链接照常解析")

    # 14b) Clash YAML 里 port 留空/写成空串，只废这一条，不能整份订阅解析失败
    clash_dirty = ("proxies:\n"
                   "  - name: good\n    type: ss\n    server: b.example.com\n"
                   "    port: 8388\n    cipher: aes-256-gcm\n    password: p\n"
                   "  - name: bad\n    type: ss\n    server: c.example.com\n"
                   "    port: \"\"\n    cipher: aes-256-gcm\n    password: p\n")
    cd = parse_subscription(clash_dirty, fmt="clash")
    chk(len(cd) == 2 and cd[0].port == 8388 and cd[1].port == 0,
        f"Clash 空端口节点不抛 ValueError（实际 {[n.port for n in cd]}）")

    # 15) 规则集允许单值写法（sing-box rule-set 的 "domain_suffix": "x.com"）
    rs_single = RuleSet("t")
    rs_single.load({"rules": [{"domain_suffix": "google.com",
                               "domain": ["a.com"], "ip_cidr": "1.2.3.0/24"}]})
    chk(rs_single.domain_suffix == {"google.com"} and len(rs_single.ip_cidrs) == 1
        and rs_single.matches_domain("www.google.com") and rs_single.matches_ip("1.2.3.4"),
        "规则集单值字符串归一（不拆成单字符、不静默丢规则）")

    # 15b) 默认路由：本机/局域网（含 IPv6）必须直连；FQDN 尾点不能漏匹配
    rt = default_routetable()
    # decision() 返回 dict（proxy.rules 设备以 **dec 展开），这里不能按 tuple 用 [0] 索引。
    chk(rt.decision(ip="::1")["outbound"] == "direct", "IPv6 回环直连（原来 ::1 被判去代理）")
    chk(rt.decision(ip="fe80::1")["outbound"] == "direct", "IPv6 链路本地直连")
    chk(rt.decision(ip="192.168.1.5")["outbound"] == "direct", "IPv4 局域网直连")
    chk(rt.decision(host="localhost")["outbound"] == "direct", "localhost 直连")
    chk(rt.decision(host="taobao.com.")["outbound"] == "direct", "FQDN 尾点仍命中国内直连")
    chk(rt.decision(host="google.com")["outbound"] == "proxy", "海外站点仍走代理")
    chk(rt.decision(host="[::1]:443")["outbound"] == "direct", "host 传 IPv6+端口也直连")

    # 18) 选优/解析/规则回归：死节点 -1ms 不抢跑、socks5 自动识别、IPv6 链接、字符串 rule_set
    _live = ProxyNode("live", "socks", "127.0.0.1", 1080)
    _live.ok, _live.latency_ms = True, 50.0
    _dead = ProxyNode("dead", "socks", "127.0.0.1", 1081)
    _dead.ok, _dead.latency_ms = False, -1
    chk(pick_best([_live, _dead], only_ok=False) is _live, "only_ok=False 时死节点(-1ms)不压过活节点")
    _s5 = parse_subscription("socks5://u:p@127.0.0.1:1080#s5")
    chk(len(_s5) == 1 and _s5[0].proto == "socks", "parse_subscription 自动识别 socks5://")
    _v6l = parse_v2ray_links("vless://u@[::1]:443#v6")
    chk(len(_v6l) == 1 and _v6l[0].server == "::1", "vless IPv6 链接解析")
    _rt_s = RouteTable()
    _rt_s._index[rs_single.tag] = rs_single
    _rt_s.from_spec([{"rule_set": "t", "outbound": "direct"}])
    chk(len(_rt_s.rules) == 1, "from_spec 接受单字符串 rule_set")

    # 16) 多行折行的整段 base64 订阅也要能救回（base64 CLI 默认 76 列折行）
    import textwrap
    wrapped_multi = "\n".join(textwrap.wrap(
        base64.b64encode((vless + "\n" + trojan).encode()).decode(), 76))
    da4 = deep_analyze(wrapped_multi)
    chk(da4["method"] == "reversed" and len(da4.get("nodes") or []) == 2,
        f"多行 base64 包裹订阅深解救回 2 个节点（实际 {len(da4.get('nodes') or [])}）")

    # 17) IPv6 节点测速不能一律判死（起一个本地 v6 监听实测）
    v6srv, v6chk = None, "本机没有可用 IPv6 回环，跳过"
    try:
        v6srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        v6srv.bind(("::1", 0))
        v6srv.listen(1)
        v6n = ProxyNode("v6-live", "vmess", "::1", v6srv.getsockname()[1])
        probe_node(v6n, timeout=1.0)
        v6chk = None
        chk(v6n.ok is True, "活的 IPv6 节点测速为可达（原来 AF_INET 写死判死）")
    except OSError:
        print("  · 跳过 IPv6 回环测速：" + v6chk)
    finally:
        if v6srv:
            v6srv.close()

    print("\n自测结果：", "全部通过 ✓" if not fails else f"{len(fails)} 项失败 ✗")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(_selftest())
