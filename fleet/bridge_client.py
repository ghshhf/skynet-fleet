# -*- coding: utf-8 -*-
"""只读控制台：经 /pair 中继访问孩子端桥的行协议，纯 stdlib。

只放行只读指令；密钥与令牌来自环境变量或本机配置，源码不含默认值。
"""
import base64
import hashlib
import hmac
import json
import os
import socket
import ssl
import struct
import time
from pathlib import Path
from urllib.parse import urlparse

OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

READ_ONLY_OPS = frozenset("""
PING A11Y STATE BATT LOCK LOC FOCUS UI WINDOWS UITEXT PERMS DEVICE
SMS CALLS CONTACTS PHOTOS VIDEOS AUDIO FILES APPS CALENDAR WIFI NET
CLIP ACCOUNTS USAGE NOTIFS IRINFO BTSTATE
""".split())

DEFAULT_ROOM = "kidphone"


def pair_token(room, secret):
    return hmac.new(str(secret).encode("utf-8"), str(room).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:32]


def normalize_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("https://"):
        url = "wss://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://"):]
    if not url.startswith(("ws://", "wss://")):
        return ""
    url = url.rstrip("/")
    parsed = urlparse(url)
    if not parsed.netloc:
        return ""
    path = parsed.path or ""
    if not path.endswith("/pair"):
        path = (path + "/pair") if path else "/pair"
    return parsed.scheme + "://" + parsed.netloc + path


def _read_text(path):
    try:
        p = Path(path)
        return p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else ""
    except OSError:
        return ""


def discover_config():
    """返回预填配置与来源；不返回任何硬编码密钥。"""
    root = Path(__file__).resolve().parents[1]
    home = Path.home()
    candidates = [
        (root.parent / ".fleet", root / "android_bridge"),
        (root / ".fleet", root / "android_bridge"),
        (home / ".fleet", root / "android_bridge"),
    ]
    url = os.environ.get("SKYNET_BRIDGE_URL", "").strip()
    room = os.environ.get("SKYNET_PAIR_ROOM", "").strip() or DEFAULT_ROOM
    secret = os.environ.get("SKYNET_PAIR_SECRET", "").strip()
    token = os.environ.get("SKYNET_BRIDGE_TOKEN", "").strip()
    src = []
    for fleet_dir, bridge_dir in candidates:
        if not url:
            url = _read_text(fleet_dir / "relay_url.txt")
            if url:
                src.append("relay_url.txt")
        if not secret:
            secret = _read_text(fleet_dir / "wsrelay.secret")
            if secret:
                src.append("wsrelay.secret")
        if not token:
            token = _read_text(bridge_dir / ".token")
            if token:
                src.append(".token")
        if url and secret and token:
            break
    return {
        "ok": True,
        "url": normalize_url(url),
        "room": room,
        "secret": secret,
        "token": token,
        "source": ",".join(src) if src else "env",
    }


def _send_frame(f, payload, opcode=OP_TEXT, mask=True):
    head = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head.append((0x80 if mask else 0) | n)
    elif n < 65536:
        head.append((0x80 if mask else 0) | 126)
        head += struct.pack("!H", n)
    else:
        head.append((0x80 if mask else 0) | 127)
        head += struct.pack("!Q", n)
    if mask:
        key = os.urandom(4)
        head += key
        payload = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
    f.write(bytes(head) + payload)
    f.flush()


class _Frames:
    def __init__(self, f):
        self.f = f
        self.buf = bytearray()

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.f.read(max(4096, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("连接已关闭")
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read(self):
        while True:
            b0, b1 = self._need(2)
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0f
            masked = (b1 & 0x80) != 0
            ln = b1 & 0x7f
            if ln == 126:
                ln = struct.unpack("!H", self._need(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._need(8))[0]
            mask = self._need(4) if masked else None
            data = self._need(ln)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == OP_PING:
                _send_frame(self.f, data, OP_PONG)
                continue
            if opcode == OP_CLOSE:
                raise ConnectionError("对端关闭了连接")
            if opcode == OP_CONT:
                continue
            if opcode not in (OP_TEXT, OP_BIN):
                continue
            return (data if fin else self._read_fin(data)), opcode

    def _read_fin(self, first):
        parts = [first]
        while True:
            b0, b1 = self._need(2)
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0f
            masked = (b1 & 0x80) != 0
            ln = b1 & 0x7f
            if ln == 126:
                ln = struct.unpack("!H", self._need(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._need(8))[0]
            mask = self._need(4) if masked else None
            data = self._need(ln)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == OP_PING:
                _send_frame(self.f, data, OP_PONG)
                continue
            if opcode == OP_CONT:
                parts.append(data)
                if fin:
                    return b"".join(parts)
                continue
            raise ConnectionError("分片帧被其他帧打断")


class BridgeConsole:
    def __init__(self, url, room, secret, token, timeout=45):
        self.url = normalize_url(url)
        self.room = (room or DEFAULT_ROOM).strip()
        self.secret = (secret or "").strip()
        self.token = (token or "").strip()
        self.timeout = timeout
        self.raw = None
        self.f = None
        self.rd = None

    def connect(self):
        if not all((self.url, self.room, self.secret, self.token)):
            raise ValueError("中继地址 / 房间 / 密钥 / 令牌缺一不可")
        parsed = urlparse(self.url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/pair"
        raw = socket.create_connection((host, port), timeout=self.timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        raw.settimeout(self.timeout)
        f = raw.makefile("rwb")
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET " + path + " HTTP/1.1\r\n"
               + "Host: " + host + "\r\n"
               + "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               + "Sec-WebSocket-Key: " + key + "\r\n"
               + "Sec-WebSocket-Version: 13\r\n\r\n")
        f.write(req.encode("ascii"))
        f.flush()
        head = bytearray()
        while b"\r\n\r\n" not in head:
            b = f.read(1)
            if not b:
                raise ConnectionError("握手无响应")
            head += b
            if len(head) > 8192:
                raise ConnectionError("握手头过大")
        first = bytes(head).split(b"\r\n", 1)[0].decode("ascii", "replace")
        if "101" not in first:
            raise ConnectionError("升级被拒：" + first[:80])
        self.raw, self.f = raw, f
        self.rd = _Frames(f)
        hello = json.dumps({"room": self.room,
                            "token": pair_token(self.room, self.secret)}).encode("utf-8")
        _send_frame(f, hello, OP_TEXT)
        deadline = time.time() + max(self.timeout, 95)  # 与中继 PAIR_WAIT=90 对齐
        while time.time() < deadline:
            data, _op = self.rd.read()
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                continue
            if msg.get("ok") is False:
                raise ConnectionError("配对被拒：" + str(msg.get("err") or msg))
            if msg.get("paired"):
                break
        else:
            raise ConnectionError("配对超时")
        _send_frame(f, ("AUTH " + self.token).encode("utf-8"), OP_TEXT)
        reply = self._read_reply()
        if not reply.startswith("OK auth"):
            raise ConnectionError("认证失败：" + reply[:80])
        return self

    def _read_reply(self):
        """跳过设备侧主动推来的 EV 事件帧，只取命令回执。"""
        while True:
            data, _op = self.rd.read()
            text = data.decode("utf-8", "replace")
            if not text.startswith("EV "):
                return text

    def send(self, cmd):
        cmd = (cmd or "").strip()
        if "\r" in cmd or "\n" in cmd:
            return "ERR read-only: multiline"
        op = cmd.split(None, 1)[0].upper() if cmd else ""
        if op not in READ_ONLY_OPS:
            return "ERR read-only: " + (op or "empty")
        _send_frame(self.f, (cmd + "\n").encode("utf-8"), OP_TEXT)
        return self._read_reply()

    def run(self, cmds, per_cmd_timeout=None):
        if self.f is None:
            self.connect()
        if per_cmd_timeout:
            self.raw.settimeout(per_cmd_timeout)
        rows = []
        for cmd in cmds:
            try:
                reply = self.send(cmd)
            except Exception as e:
                rows.append({"cmd": cmd,
                             "reply": ("ERR " + type(e).__name__ + ": " + str(e))[:20000]})
                break  # 半帧残留会让后续回执错位，直接中断本批
            rows.append({"cmd": cmd, "reply": reply[:20000]})
        return {"ok": True, "rows": rows}

    def close(self):
        if self.f is not None:
            try:
                _send_frame(self.f, b"", OP_CLOSE)
            except Exception:
                pass
            try:
                self.f.close()
            except Exception:
                pass
        if self.raw is not None:
            try:
                self.raw.close()
            except Exception:
                pass
        self.raw = self.f = self.rd = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *_exc):
        self.close()
