"""能力清单 → MCP 工具表。

为什么有这一层：
  MCP 规范（2025-06-18）里 tool 的 **name 必须匹配 `^[a-zA-Z0-9_-]{1,64}$`**，
  而本仓的能力名是 `domain.verb`（`pc.state`、`pcctl.clipboard.read`）——
  带点，不合规。所以要有一层**确定性的双向映射**：

      pc.state            ⇄  pc_state
      pcctl.clipboard.read ⇄  pcctl_clipboard_read

  规则只有一条：`.` → `_`。不做别的变换（不 camelCase、不加前缀），
  因为规则越简单越可逆，出问题时人肉能对得上。

  为什么不是「直接拿能力名当工具名」：
  有些 MCP 客户端会严格校验工具名，`.` 直接被拒；而且工具名会被塞进
  模型的上下文里，`pc_state` 比 `pc.state` 少一层心智负担。

  映射必须**可逆且无冲突**——否则 `a.b` 和 `a_b` 会撞成一个。
  `_selftest()` 里钉死了这条：真扫全仓能力名，撞了就炸。
"""
import re

from ..core.result import CODES

#: MCP 规范允许的工具名字符集。
MCP_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

#: 多设备选址键：MCP 客户端用 `arguments.__device__` 指定落到哪台设备，
#: 不传 = 注册表自动挑一台在线设备。以前它是未公开的魔法键，schema 里没有，
#: 严格校验的客户端根本发不出去。
DEVICE_KEY = "__device__"
_DEVICE_PROP = {
    "type": "string",
    "description": "指定执行设备名（多设备选址）；不传 = 自动挑一台在线设备",
}



def to_mcp_name(cap_name):
    """能力名 → MCP 工具名（`.` → `_`）。"""
    return cap_name.replace(".", "_")


def from_mcp_name(tool_name):
    """MCP 工具名 → 能力名（`_` → `.`）。

    注意：这是**有损反解**——`pc_state` 能解回 `pc.state`，但如果真存在
    一个叫 `pc_state` 的能力（带下划线），反解会指向别的能力。
    所以真要用某个工具名找能力时，必须走 `resolve_tool`（它查表，
    查不到就说「没有这个工具」，绝不猜）。
    """
    return tool_name.replace("_", ".")


def is_valid_mcp_name(name):
    """这个名字能不能直接当 MCP 工具名用。"""
    return bool(MCP_NAME_RE.match(name))


# ---------------------------------------------------------------- 参数类型

#: 本仓 Param.type → JSON Schema type。
#: `any` 故意映射成 None（JSON Schema 里「任意」就是不写 type）。
#: 映射表里没有的类型一律当 string 处理并**不静默**——真出现未知类型时，
#: schema 里照原样写进 description，由人看。
_JSON_TYPES = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "json": "object",
    "dict": "object",
    "list": "array",
    "any": None,
}

#: 描述里写着的默认值/枚举（550 个参数的老习惯）。这里只认**能落地**的形状：
#: 数字、true/false、开/关、短 ASCII 字面量，以及 `A（默认）/ B / C` 这类枚举。
#: 认不出来的（「默认今天」「默认同目录加…」）就不写 default——宁缺毋假。
_TOK = r"[A-Za-z0-9_*#][A-Za-z0-9_.+\-*#]*"
_SEP = r"[|/｜]"
_TRUE_WORDS = ("true", "开", "带", "要", "给", "跟", "有", "算", "改", "传",
               "深底", "保留", "递归", "同步")
_FALSE_WORDS = ("false", "不开", "不带", "不要", "不给", "不跟", "不算", "不改",
                "不传", "关", "浅底", "不保留", "不递归", "异步")


def _doc_default(param):
    """从 doc 里抽出**写得明确**的默认值；抽不出返回 None。"""
    doc = param.doc or ""
    if "默认" not in doc:
        return None
    t = param.type
    if t == "bool":
        m = re.search(r"默认\s*[（(]?\s*(%s)" % "|".join(
            sorted(_TRUE_WORDS + _FALSE_WORDS, key=len, reverse=True)),
            doc, re.IGNORECASE)
        if not m:
            return None
        return m.group(1).lower() in _TRUE_WORDS
    if t in ("int", "float", "json"):
        m = re.search(r"默认\s*[（(]?\s*(-?\d+(?:\.\d+)?)\s*([kKmM])?", doc)
        if not m:
            return None
        v = float(m.group(1)) * {"k": 1024, "m": 1024 * 1024}.get(
            (m.group(2) or "").lower(), 1)
        return int(v) if t == "int" else v
    # str / list / dict：先看「X（默认）」，再看「默认 X」
    m = re.search(r"(%s)\s*[（(]\s*默认" % _TOK, doc)
    if m:
        return m.group(1)
    m = re.search(r"默认\s*[（(]?\s*(%s)" % _TOK, doc)
    return m.group(1) if m else None


def _doc_enum(param, default):
    """从 doc 里抽出枚举：只认 `A（默认）/ B / C`、`A/B/C，默认 B`、`A|B（默认 A）`。"""
    if param.type != "str":
        return ()
    doc = param.doc or ""
    if not doc:
        return ()
    groups = []
    # ① X（默认）/ Y / Z
    m = re.search(r"(%s)\s*[（(]\s*默认[^）)]*[）)]\s*"
                  r"((?:%s\s*%s\s*)+)" % (_TOK, _SEP, _TOK), doc)
    if m:
        groups = [m.group(1)] + re.findall(_TOK, m.group(2))
    # ② A/B/C，默认 X
    if not groups:
        m = re.search(r"((?:%s\s*%s\s*)+%s)\s*[，,]\s*默认\s*(%s)"
                      % (_TOK, _SEP, _TOK, _TOK), doc)
        if m:
            groups = re.findall(_TOK, m.group(1))
    # ③ A|B|C（默认 X）
    if not groups:
        m = re.search(r"((?:%s\s*%s\s*)+%s)\s*[（(]\s*默认\s*(%s)"
                      % (_TOK, _SEP, _TOK, _TOK), doc)
        if m:
            groups = re.findall(_TOK, m.group(1))
    seen = []
    for g in groups:
        if g not in seen:
            seen.append(g)
    if len(seen) < 2 or len(seen) > 24:
        return ()
    if default is not None and default not in seen:
        return ()
    return tuple(seen)


def _param_contract(param):
    """Param → (default, enum)。显式字段优先，缺的才从描述里补。"""
    default = param.default
    enum = tuple(param.enum or ())
    if default is None:
        default = _doc_default(param)
    if not enum:
        enum = _doc_enum(param, default)
    return default, enum


def _param_schema(param):
    """一个 Param → JSON Schema property。"""
    jt = _JSON_TYPES.get(param.type, "string")
    prop = {"type": jt} if jt else {}
    default, enum = _param_contract(param)
    if enum:
        prop["enum"] = list(enum)
    if default is not None:
        prop["default"] = default
    if param.doc:
        prop["description"] = param.doc
    if param.type not in _JSON_TYPES:
        prop["description"] = (
            (param.doc + " ") if param.doc else "") + \
            f"（注意：本仓参数类型 {param.type!r} 不在已知映射表里，按 string 给了 schema）"
    return prop


def input_schema(cap):
    """一条 Capability → MCP 的 `inputSchema`。

    形状按规范：`{"type":"object", "properties":{...}, "required":[...]}`。
    `__device__` 永远公开——它是多设备选址键，不是隐藏魔法。
    不再写 `additionalProperties: false`：67 条无参能力因此发不出去过
    （严格校验的客户端连 `__device__` 都当多余键），未知键由
    `toolschema.validate_args` 在入口处统一丢弃并回话。
    """
    props = {DEVICE_KEY: dict(_DEVICE_PROP)}
    required = []
    for p in cap.params:
        props[p.name] = _param_schema(p)
        if p.required:
            required.append(p.name)
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


# ---------------------------------------------------------------- 输出契约

#: 所有工具共用的输出 schema：就是 `DeviceResult.as_dict()` 那套字段，
#: 外加 `retryable`（调用方不用再背一遍哪些 code 值得重试）。
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean", "description": "这次调用成没成"},
        "cap": {"type": "string", "description": "本仓能力名"},
        "device": {"type": "string", "description": "实际执行设备"},
        "code": {"type": "string", "enum": list(CODES),
                 "description": "ok/unavailable/denied/timeout/unsupported/error"},
        "data": {"type": "object", "description": "能力自己的载荷"},
        "err": {"type": "string", "description": "失败原因（成功时为空）"},
        "ms": {"type": "number", "description": "执行耗时毫秒"},
        "side_effect": {"type": "boolean", "description": "是否改变了外部世界"},
        "retryable": {"type": "boolean", "description": "是否值得重试"},
        "via": {"type": "string", "description": "经什么通道达成"},
    },
    "required": ["ok", "cap", "code"],
    "additionalProperties": True,
}



# ---------------------------------------------------------------- 工具构造

def tool_for(cap, include_unsafe=False, owners=None):
    """一条 Capability → 一个 MCP tool 字典。

    `include_unsafe=False`（默认）时，**有副作用的能力不导出**。
    这不是功能缺失，是安全默认：
      · MCP 是「给别的机器用的口」，那边的模型拿到工具就能直接调；
      · 而本仓的红线 3 是「动手能力必须过审批闸门」，
        而 stdio 的 MCP server 进程**没有 GUI 弹窗可等**。
      · 所以默认只给只读口。想开动手口必须显式 include_unsafe=True，
        且那时 registry.call 没有 gate 会 fail-closed 拒绝（见 server.py）。

    `owners` 是这台设备（或这台 MCP server）支持的能力名集合；
    给了就只导出自己支持的那些（= 一台设备就是一个 MCP server）。
    """
    if not include_unsafe and (cap.side_effect or cap.destructive):
        return None
    if owners is not None and cap.name not in owners:
        return None

    name = to_mcp_name(cap.name)
    desc = cap.title or cap.name
    if cap.note:
        desc = f"{desc}。{cap.note}"
    desc += f"（本仓能力名 {cap.name}）"

    tool = {
        "name": name,
        "title": cap.title or cap.name,
        "description": desc,
        "inputSchema": input_schema(cap),
        # 输出契约与返回值同源：structuredContent 就是 DeviceResult.as_dict()。
        "outputSchema": dict(OUTPUT_SCHEMA),
        "annotations": {
            # 只读口 ⇒ 模型调它不会改变外部世界。
            "readOnlyHint": not (cap.side_effect or cap.destructive),
            # 会改外部世界但不是不可逆的（例如开应用、发通知）。
            "destructiveHint": bool(cap.destructive),
            # 本仓能力都是「查一下 / 做一次」，不是幂等的增删。
            "idempotentHint": False,
            # 多数能力要碰真实环境（真文件、真网络）。
            "openWorldHint": True,
        },
    }
    return tool


def tool_table(caps, include_unsafe=False, owners=None):
    """一批 Capability → MCP 的 `tools` 数组（tools/list 的 result）。

    排序必须**确定**：规范建议 server 返回稳定的顺序（便于客户端缓存、
    便于模型侧 prompt cache 命中）。所以按工具名排，不按注册顺序。
    """
    out = []
    for cap in caps:
        t = tool_for(cap, include_unsafe=include_unsafe, owners=owners)
        if t is not None:
            out.append(t)
    out.sort(key=lambda t: t["name"])
    return out


class ToolIndex:
    """工具名 ⇄ 能力名的双向索引。

    为什么不做「反解 + 查表」而是**建索引**：
    `_` → `.` 的反解是有损的（`pc_state` 反解成 `pc.state`，
    但若真有能力叫 `pc_state` 就指错了）。索引是**按真名建**的，
    所以 `resolve` 一定指向真身；`resolve_mcp_name` 找不到就说找不到。
    """

    def __init__(self, caps):
        self._by_mcp = {}          # mcp 名 → Capability
        self._by_cap = {}          # 能力名 → mcp 名
        for c in caps:
            mn = to_mcp_name(c.name)
            if mn in self._by_mcp:
                raise ValueError(
                    f"工具名冲突：能力 {self._by_mcp[mn].name} 与 {c.name} "
                    f"都映射成 {mn}。映射规则只有 '.'→'_'，撞了说明能力命名有问题")
            self._by_mcp[mn] = c
            self._by_cap[c.name] = mn

    def resolve(self, tool_name):
        """工具名 → Capability。找不到返回 None。"""
        return self._by_mcp.get(tool_name)

    def resolve_cap(self, cap_name):
        """能力名 → MCP 工具名。找不到返回 None。"""
        return self._by_cap.get(cap_name)

    def names(self):
        return sorted(self._by_mcp)

    def __len__(self):
        return len(self._by_mcp)


# ---------------------------------------------------------------- 自测

def _selftest():
    # 映射可逆
    assert to_mcp_name("pc.state") == "pc_state"
    assert from_mcp_name("pc_state") == "pc.state"
    assert to_mcp_name("pcctl.clipboard.read") == "pcctl_clipboard_read"

    # 生成的工具名都合规
    for n in ("pc_state", "pcctl_clipboard_read", "adb_wifi_list"):
        assert is_valid_mcp_name(n), n
    assert not is_valid_mcp_name("pc.state")
    assert not is_valid_mcp_name("")
    assert not is_valid_mcp_name("a" * 65)

    # 参数类型映射
    from fleet.core.registry import Capability, Param
    cap = Capability("demo.echo", "回声",
                     params=(Param("text", "str", True, "要说的话"),
                             Param("n", "int", doc="几次"),
                             Param("flag", "bool")))
    s = input_schema(cap)
    assert s["type"] == "object"
    assert s["properties"]["text"]["type"] == "string"
    assert s["properties"]["n"]["type"] == "integer"
    assert s["properties"]["flag"]["type"] == "boolean"
    assert s["required"] == ["text"]
    assert "additionalProperties" not in s
    # 多设备选址键必须公开（以前是未公开的魔法键）
    assert s["properties"][DEVICE_KEY]["type"] == "string"

    # 无参数的能力不能再写 additionalProperties: false（严格客户端发不出 __device__）
    cap2 = Capability("demo.now", "现在几点")
    s2 = input_schema(cap2)
    assert "additionalProperties" not in s2
    assert DEVICE_KEY in s2["properties"]

    # list / dict / any 是合法类型，不能再被当 string
    cap_t = Capability("demo.types", "类型",
                       params=(Param("paths", "list"), Param("headers", "dict"),
                               Param("raw", "any")))
    st = input_schema(cap_t)["properties"]
    assert st["paths"]["type"] == "array"
    assert st["headers"]["type"] == "object"
    assert "type" not in st["raw"]

    # 描述里写明的默认值/枚举要进 schema
    cap_d = Capability("demo.def", "默认值",
                       params=(Param("n", "int", doc="秒，默认 25"),
                               Param("flag", "bool", doc="保留，默认 false"),
                               Param("mode", "str",
                                     doc="structured（默认）/ describe"),
                               Param("fmt", "str",
                                     doc="mp3/wav/flac，默认 mp3")))
    sd = input_schema(cap_d)["properties"]
    assert sd["n"]["default"] == 25
    assert sd["flag"]["default"] is False
    assert sd["mode"]["default"] == "structured"
    assert sd["mode"]["enum"] == ["structured", "describe"]
    assert sd["fmt"]["default"] == "mp3", sd["fmt"]
    assert sd["fmt"]["enum"] == ["mp3", "wav", "flac"], sd["fmt"]

    # 显式 Param.default / enum 压过描述
    cap_e = Capability("demo.exp", "显式",
                       params=(Param("x", "int", doc="默认 1", default=2),
                               Param("y", "str", enum=("a", "b"))))
    se = input_schema(cap_e)["properties"]
    assert se["x"]["default"] == 2
    assert se["y"]["enum"] == ["a", "b"]

    # 输出契约与 DeviceResult.as_dict() 同源
    t_echo = tool_for(cap)
    assert t_echo["outputSchema"]["properties"]["retryable"]["type"] == "boolean"
    assert "code" in t_echo["outputSchema"]["properties"]

    # 副作用能力默认不导出
    cap3 = Capability("demo.kill", "删东西", side_effect=True, destructive=True)
    assert tool_for(cap3) is None
    assert tool_for(cap3, include_unsafe=True) is not None
    t = tool_for(cap3, include_unsafe=True)
    assert t["annotations"]["readOnlyHint"] is False
    assert t["annotations"]["destructiveHint"] is True

    # owners 过滤
    assert tool_for(cap, owners={"demo.other"}) is None
    assert tool_for(cap, owners={"demo.echo"}) is not None

    # 索引：'.→_' 是有损的，a.b 与 a_b 会撞 ⇒ 索引必须当场炸，不许静默覆盖
    try:
        ToolIndex([Capability("a.b", "x"), Capability("a_b", "y")])
    except ValueError as e:
        assert "工具名冲突" in str(e)
    else:
        raise AssertionError("a.b 与 a_b 撞名，索引应该抛错")

    # 同一个能力名重复登记也要炸
    try:
        ToolIndex([Capability("a.b", "x"), Capability("a.b", "x2")])
    except ValueError:
        pass
    else:
        raise AssertionError("同名能力应该撞出来")

    # 全仓真能力名不许撞
    from fleet.catalog import CAPABILITIES
    ToolIndex(list(CAPABILITIES))          # 撞了这里就抛

    # 工具表顺序确定
    caps = [Capability("z.b", "z"), Capability("a.a", "a")]
    t1 = tool_table(caps)
    t2 = tool_table(list(reversed(caps)))
    assert [t["name"] for t in t1] == [t["name"] for t in t2] == ["a_a", "z_b"]

    print("fleet.mcp.schema selftest ok")


if __name__ == "__main__":
    _selftest()
