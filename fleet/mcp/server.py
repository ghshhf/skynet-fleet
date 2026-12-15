"""MCP server（stdio）：把注册表变成一个 MCP server。

为什么要有它：
  「设备也是 MCP」——本仓的 9 台设备本质上就是 9 个 MCP server，
  只是我们以前没这么说、也没这么做。于是外部的 AI 客户端
  （Claude Desktop / Cursor / 别的机器上的 agent）**没法用本仓的能力**——
  本仓明明有 70 项能力、9 台设备，却只在自己家的界面里能用。

  这个模块把注册表按 MCP 规范（2025-06-18）暴露出去：
    initialize   握手，报协议版本与能力
    tools/list   列工具（工具名 = 能力名映射，带 JSON Schema）
    tools/call   调工具（走注册表 ⇒ 走闸门）

三条铁律：

1. **动手能力在 MCP 路径上照样过闸门**（本仓红线 3）。
   默认导出的工具里**没有**有副作用的能力——stdio 进程没有 GUI 弹窗可等，
   等不到人就是没人授权（fail-closed）。
   即使显式开了 include_unsafe，`registry.call` 在没有 gate 时
   也会按 fail-closed 拒绝（注册表自己就写了这条）。

2. **零依赖**。JSON-RPC 2.0 over stdio 就是「一行一个 JSON 对象」，
   不需要 SDK。本仓铁律「纯 CPU 文本处理一律本机做、零第三方依赖」。

3. **不静默**。未知方法回 -32601、未知工具回 -32602、
   工具执行失败回 `isError: true` 并带原因。
   绝不用「空结果」假装成功——那是最阴的失败形态。
"""
import json
import sys

from ..catalog import build
from ..core.result import RETRYABLE
from .schema import ToolIndex, tool_table
from ..toolschema import validate_args


PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "device-fleet"
SERVER_VERSION = "0.2"

# JSON-RPC 标准错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

#: stdio/headless 场景等不到人点「允许」。ask 档开出的票没人能批，
#: 所以拒绝文案必须直接告诉调用方：用 allow 清单，而不是让他一直重试。
_HEADLESS_HINT = (
    "（stdio/headless 没有人可点确认：请用 allow 清单，"
    "例如启动时 --allow 'input.*'，或写进 fleet_gate.json 的 allow）")


class _ParamError(Exception):
    """参数不合法（缺 name / arguments 不是对象 / cursor 不是数字）。→ JSON-RPC -32602。"""


# ---------------------------------------------------------------- 结果信封

def _ok(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id, code, message, data=None):
    e = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": e}


def _text_result(text, is_error=False, structured=None):
    """MCP 的工具结果：内容是数组，不是裸值。

    `structuredContent` 与文本**同时给**：文本给人/老客户端看，
    结构化给按 outputSchema 校验的客户端看——两者永远同一形状。
    """
    out = {"content": [{"type": "text",
                        "text": text if isinstance(text, str) else str(text)}],
           "isError": bool(is_error)}
    if structured is not None:
        out["structuredContent"] = structured
    return out


def _payload(res):
    """DeviceResult（或鸭子类型）→ 统一结构化载荷。

    字段就是 `DeviceResult.as_dict()` 那套，外加 `retryable`——
    调用方不用再背一遍哪些 code 值得重试。
    """
    if hasattr(res, "as_dict"):
        try:
            payload = dict(res.as_dict())
        except Exception:
            payload = {}
    else:
        payload = {}
    for k in ("ok", "cap", "device", "code", "data", "err", "ms",
              "side_effect", "via"):
        payload.setdefault(k, getattr(res, k, None))
    if payload.get("data") is None:
        payload["data"] = {}
    # 鸭子类型的最小兜底（个别老桩/假设备只实现 ok/data/err/code），
    # 但**形状必须稳定**：字段在、类型对，客户端才敢按 outputSchema 解析。
    payload["ok"] = bool(payload.get("ok"))
    payload["cap"] = str(payload.get("cap") or "")
    payload["device"] = str(payload.get("device") or "")
    payload["code"] = str(payload.get("code") or "error")
    payload["err"] = str(payload.get("err") or "")
    try:
        payload["ms"] = float(payload.get("ms") or 0.0)
    except (TypeError, ValueError):
        payload["ms"] = 0.0
    payload["side_effect"] = bool(payload.get("side_effect"))
    payload["via"] = str(payload.get("via") or "")
    payload["retryable"] = payload.get("code") in RETRYABLE
    return payload


def _result_from_device(res):
    """DeviceResult → MCP 工具结果（成功/失败同一个形状）。"""
    payload = _payload(res)
    ok = bool(payload.get("ok"))
    if ok:
        body = payload.get("data") or {}
        try:
            text = json.dumps(body, ensure_ascii=False, default=str)
        except Exception:
            text = str(body)
        if not body:
            brief = getattr(res, "brief", None)
            text = brief() if callable(brief) else f"{payload.get('cap')} ok"
        return _text_result(text, structured=payload)
    err = str(payload.get("err") or "")
    code = payload.get("code") or "error"
    text = f"{code}: {err}"
    # ask 档在 headless 里开不出票：把处置办法直接写进错误，别让人猜。
    if code == "denied" and ("待确认" in err or "需要确认" in err
                             or "需要审批闸门" in err):
        text += _HEADLESS_HINT
    return _text_result(text, is_error=True, structured=payload)



# ---------------------------------------------------------------- server

class MCPServer:
    """注册表 → MCP server。

    `include_unsafe=True` 时才导出有副作用的能力。默认 False。
    `gate` 是审批闸门（跟 registry.call 用的是同一个约定）：
      · 给了 ⇒ 动手能力真的能过闸（GUI 场景可以复用审批中枢）
      · 没给 ⇒ registry 自己 fail-closed 拒绝
    `domain` 只导出某个域（`input.*` 的 `input`）；空 = 全部。
    `limit` 是 tools/list 每页条数；0 = 不分页（一次全发）。
    """

    def __init__(self, registry=None, include_unsafe=False, gate=None,
                 domain="", limit=0):
        self.registry = registry if registry is not None else build()
        self.include_unsafe = bool(include_unsafe)
        self.gate = gate
        self.domain = str(domain or "").strip().lower()
        try:
            self.limit = max(0, int(limit or 0))
        except (TypeError, ValueError):
            self.limit = 0
        self.index = ToolIndex(list(self.registry.capabilities()))

    # ---------------- 工具表 ----------------

    def _caps(self, domain=None):
        caps = list(self.registry.capabilities())
        d = self.domain if domain is None else str(domain or "").strip().lower()
        if d:
            caps = [c for c in caps if c.name.split(".", 1)[0].lower() == d]
        return caps

    def _all_tools(self, domain=None):
        """不按域过滤时的完整导出表（判「导出与否」用）。"""
        return tool_table(self._caps(domain), include_unsafe=self.include_unsafe)

    def tools(self, params=None):
        """tools/list 的 result（支持 cursor 分页）。

        cursor 是服务端自己给的不透明串，这里就是下一页的起始下标。
        客户端只该原样回传，不该解析它。
        """
        params = params or {}
        table = self._all_tools()
        if self.limit <= 0:
            return {"tools": table}
        raw = params.get("cursor")
        if raw in (None, ""):
            start = 0
        else:
            try:
                start = max(0, int(str(raw)))
            except (TypeError, ValueError):
                raise _ParamError(f"cursor 必须是服务端返回的值，收到 {raw!r}")
        page = table[start:start + self.limit]
        out = {"tools": page}
        if start + self.limit < len(table):
            out["nextCursor"] = str(start + self.limit)
        return out

    def _tool_names(self, domain=None):
        return set(t["name"] for t in self._all_tools(domain))

    # ---------------- 派发 ----------------

    def handle(self, req):
        """一个 JSON-RPC 请求 → 一个 JSON-RPC 响应（None 表示不需要回）。

        通知（没有 id）不回复——这是 JSON-RPC 的规矩，
        回一句反而会让客户端的 id 对不上。
        """
        # 批请求（数组）：逐条处理，全是通知就整体不回（JSON-RPC 的规矩）。
        # 放在这里而不是 HTTP 层——stdio 也可能收到数组，规则必须只有一份。
        if isinstance(req, list):
            out = [self.handle(x) for x in req]
            out = [r for r in out if r is not None]
            return out or None

        if not isinstance(req, dict):
            return _err(None, INVALID_REQUEST, "请求不是 JSON 对象")

        req_id = req.get("id")
        method = req.get("method")
        is_notification = "id" not in req

        if req.get("jsonrpc") != "2.0":
            return _err(req_id, INVALID_REQUEST,
                        f"jsonrpc 必须是 '2.0'，实际是 {req.get('jsonrpc')!r}")
        if not method:
            return _err(req_id, INVALID_REQUEST, "请求里没有 method")

        params = req.get("params") or {}
        if not isinstance(params, dict):
            return _err(req_id, INVALID_PARAMS, "params 必须是对象")

        try:
            if method == "initialize":
                return _ok(req_id, self._initialize(params))
            if method == "tools/list":
                try:
                    return _ok(req_id, self.tools(params))
                except _ParamError as e:
                    return _err(req_id, INVALID_PARAMS, str(e))
            if method == "tools/call":
                try:
                    return _ok(req_id, self._call_tool(params))
                except _ParamError as e:
                    return _err(req_id, INVALID_PARAMS, str(e))
            if method == "notifications/initialized":
                return None                    # 通知，不回
            if method == "ping":
                return _ok(req_id, {})
        except Exception as e:                  # 兜住一切，但要说清是什么错
            return _err(req_id, INTERNAL_ERROR, f"{type(e).__name__}: {e}")

        if is_notification:
            return None
        return _err(req_id, METHOD_NOT_FOUND, f"没有这个方法: {method}")

    def _initialize(self, params):
        client = params.get("clientInfo") or {}
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            # 非规范字段：把自己的身份说清楚，客户端爱不爱看随它。
            "instructions": (
                "设备编队的 MCP server。发现能力的顺序：先 cap_find"
                "（本仓能力名 cap.find）按关键词检索，再 cap_detail 取单条"
                "完整参数——不要猜参数名。工具名 = 能力名把 '.' 换成 '_'"
                "（pc_state 即 pc.state）。多设备能力用 arguments.__device__ "
                "指定设备名，不传则由注册表挑一台在线设备。有副作用的能力"
                "默认不导出；开 --unsafe 后仍需审批闸门，stdio/headless 场景"
                "请用 --allow 清单放行。工具表可按域过滤与分页（--domain / "
                "--limit，或 tools/list 的 cursor）。"
            ),
            "_client": client.get("name", ""),
        }

    def _call_tool(self, params):
        name = params.get("name")
        if not name:
            raise _ParamError("tools/call 缺 name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise _ParamError("arguments 必须是对象")

        cap = self.index.resolve(name)
        # 🔴 先判「导出与否」，再判「有没有这个能力」——
        # 顺序反了会给出误导性文案（早先版本就是这样：索引建自全部能力，
        # 所以动手工具永远能被 resolve 到，用户看到的是「需要审批闸门」，
        # 而不是「这个工具根本没导出给你」——两者的处置完全不同）。
        if cap is not None and name not in self._tool_names():
            if name in self._tool_names(domain=""):
                return _text_result(
                    f"工具 {name} 存在，但被 --domain 过滤掉了"
                    f"（当前只导出 {self.domain}.* 域；去掉 --domain 或改用对应域）",
                    is_error=True)
            return _text_result(
                f"工具 {name} 存在但没有导出：{cap.name} 是有副作用的能力"
                f"（approval={cap.approval}, side_effect={cap.side_effect}，"
                f"destructive={cap.destructive}），默认不暴露给 MCP 客户端"
                f"（要动手请用 --unsafe，并配审批闸门/--allow）",
                is_error=True)
        if cap is None:
            return _text_result(f"没有这个工具: {name}", is_error=True)

        # 模型/客户端给的参数是不可信数据：与云端 function-calling 同一套校验。
        device = args.pop("__device__", "") or ""
        ok, verdict = validate_args(cap, args)
        if not ok:
            return _text_result(f"参数不合法：{verdict}", is_error=True)
        note = ""
        if isinstance(verdict, dict) and "args" in verdict:
            args = verdict["args"]
            note = verdict.get("note", "")
        else:
            args = verdict or {}
        res = self.registry.call(cap.name, device=device, args=args, gate=self.gate)
        out = _result_from_device(res)
        if note:
            out["content"].append({"type": "text", "text": note})
            if isinstance(out.get("structuredContent"), dict):
                out["structuredContent"]["note"] = note
        return out

    # ---------------- stdio 循环 ----------------

    def serve_stdio(self, stdin=None, stdout=None):
        """按行读 JSON-RPC，按行写 JSON-RPC。

        一行一个 JSON 对象（这是 stdio 传输的规定，不是我们图省事）。
        读到空行跳过；读到**不是 JSON 的行**回 -32700 并继续
        （不退出——一条脏数据不该让整个 server 死掉）。
        """
        sin = stdin if stdin is not None else sys.stdin
        sout = stdout if stdout is not None else sys.stdout
        # 🔴 stdio 传输的规约就是 UTF-8（MCP 官方定义）。中文 Windows 的
        # stdout 默认 GBK：tools/list 的描述里一个 `⇒` 就能把 server 写崩
        # （2026-11-01 实测，UnicodeEncodeError at 21551 字符）。这里强制
        # 重配两条流——宁可字符糊掉，stdio server 不许因编码死。
        for s in (sin, sout):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        for line in sin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as e:
                resp = _err(None, PARSE_ERROR, f"这一行不是合法 JSON: {e}")
            else:
                resp = self.handle(req)
            if resp is None:
                continue
            sout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sout.flush()


# ---------------------------------------------------------------- HTTP 复用

def handle_json(req, registry=None, include_unsafe=False, gate=None,
                domain="", limit=0):
    """一个（或一批）JSON-RPC 请求 → 响应对象。给 HTTP 传输复用。

    为什么单独抽出来：stdio 是「一行一个 JSON」，HTTP 是「一个 body 一个 JSON」，
    但**协议处理完全是同一套**——抽出来是为了让两条传输共享同一份派发逻辑，
    免得以后改了 stdio 忘了改 HTTP（那是必然会发生的事）。

    批请求（数组）按 JSON-RPC 的规矩：逐条处理，**全是不需要回的通知时回 None**
    （等价于什么都不回）。
    """
    srv = MCPServer(registry=registry, include_unsafe=include_unsafe, gate=gate,
                    domain=domain, limit=limit)
    return srv.handle(req)


# ---------------------------------------------------------------- CLI

def _main(argv):
    import argparse
    from ..gate import DEFAULT_PATH, ApprovalGate

    ap = argparse.ArgumentParser(
        prog="python -m fleet.mcp.server",
        description="设备编队 · MCP server（stdio）")
    ap.add_argument("--unsafe", action="store_true",
                    help="连有副作用的能力也导出（危险：没有 GUI 弹窗可等审批）")
    ap.add_argument("--gate-file", default="",
                    help="审批策略文件（默认 fleet_gate.json；mode/allow/deny 写在里面）")
    ap.add_argument("--allow", action="append", default=[], metavar="PATTERN",
                    help="免问清单，可多次；支持通配，如 --allow 'input.*'。"
                         "headless 场景靠它放行 level 1 能力（level 2 仍要一次一票）")
    ap.add_argument("--domain", default="",
                    help="只导出某个域的工具（如 input）；空 = 全部")
    ap.add_argument("--limit", type=int, default=50,
                    help="tools/list 每页条数（默认 50，0 = 一次全发）")
    ap.add_argument("--list", action="store_true",
                    help="只打印工具表然后退出（不启 stdio 循环）")
    args = ap.parse_args(argv)

    # 🔴 stdio MCP 以前 gate=None：196 条动手能力一调就回「需要审批闸门」。
    # 现在默认装上真闸门——headless 等不到人，所以 ask 档会开票并如实说
    # 「请用 allow 清单」，而不是假装放行。
    gate = ApprovalGate(path=args.gate_file or DEFAULT_PATH,
                        allow=args.allow or None)

    srv = MCPServer(include_unsafe=args.unsafe, gate=gate,
                    domain=args.domain, limit=args.limit)
    if args.list:
        print(json.dumps(srv.tools(), ensure_ascii=False, indent=2))
        return 0
    srv.serve_stdio()
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
