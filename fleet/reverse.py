# -*- coding: utf-8 -*-
"""逆向/拆解引擎：把「拿不到的数据」拆出来。

定位（为什么值得单独一层）
------------------------
信息获取层（L2-L6）拿的都是**已经暴露**的数据：扫描得到 SSID、拍照得到画面、
crt.sh 吐子域。但还有一类数据是**不暴露、必须拆**才有的：
  - 一段 BLE 广播字节里设备自称什么、厂商是谁
  - 一个固件/APK 里硬编码了哪些 URL、密钥、版本横幅
这就是用户说的「你必须拆解啊，否则根本得不到一些相关数据」。

两段式（和 webtool.py 同一条纪律）
--------------------------------
1. **确定性拆解**：AD 结构遍历、strings 分类——纯计算，
   答案唯一，不劳模型，也**不允许模型编**。
2. **LLM 假设层**（re_llm）：模型只读第 1 段产出的事实 JSON，输出人话假设。
   假设必须标「假设」，事实必须标「事实」——模型读不懂时会说读不懂，
   而不是把猜测说成结论（诚实原则）。

入口（都返回 dict，ok/err + facts，与 osint.py 同约定）：
  ble_report(hex)        BLE 广播原文 → AD 结构 → 设备画像
  binary_report(path)    二进制/固件/APK → strings 分类 + 文件魔数
  llm_hypothesize(kind, facts)  上面任一 facts → LLM 假设

支持的真实捕获格式：
  - BLE HCI 广播原文 hex（hcidump / WireShark 里抄的那种）
"""
import json
import os
import re
import struct


# ================================================================ BLE 广播拆解

_AD_TYPES = {
    0x01: "flags", 0x02: "uuid16_partial", 0x03: "uuid16",
    0x04: "uuid32_partial", 0x05: "uuid32",
    0x06: "uuid128_partial", 0x07: "uuid128",
    0x08: "name_short", 0x09: "name", 0x0A: "tx_power",
    0x16: "service_data_16", 0x20: "service_data_32", 0x21: "service_data_128",
    0xFF: "manufacturer",
}
# 常见厂商 ID（蓝牙 SIG 分配表里那几个天天出现的）
_COMPANIES = {
    0x004C: "Apple", 0x0006: "Microsoft", 0x0075: "Samsung",
    0x00E0: "Google", 0x038F: "Xiaomi", 0x0157: "Xiaomi",
    0x0499: "Ruuvi", 0x0059: "Nordic", 0x0001: "Nokia",
}


def _hex_to_bytes(s):
    t = re.sub(r"[^0-9a-fA-F]", "", s or "")
    if len(t) % 2:
        t = t[:-1]
    return bytes.fromhex(t)


def parse_ble_adv(hex_str):
    """BLE 广播原文 hex → AD 结构拆解。

    这就是「不拆就没有」的那类数据：裸字节里设备自称什么、带哪些服务 UUID、
    厂商数据里藏了什么（iBeacon 的 UUID/major/minor 也在这层）。
    """
    try:
        b = _hex_to_bytes(hex_str)
    except ValueError:
        return {"ok": False, "err": "不是合法 hex"}
    if not b:
        return {"ok": False, "err": "空"}

    out = {"ok": True, "ad": [], "flags": None, "name": None,
           "uuids": [], "manufacturer": None, "service_data": [],
           "tx_power": None, "ibeacon": None, "raw_len": len(b)}
    i = 0
    while i < len(b):
        ln = b[i]
        if ln == 0:
            break
        if i + 1 + ln > len(b):
            out["ad"].append({"type_hex": "??", "err": "长度越界，后面截断"})
            break
        t = b[i + 1]
        v = b[i + 2:i + 1 + ln]
        name = _AD_TYPES.get(t, "type_0x%02X" % t)
        rec = {"type_hex": "0x%02X" % t, "type": name, "value_hex": v.hex()}
        if t == 0x01:
            out["flags"] = v.hex()
            rec["flags"] = {"le_limited_discoverable": bool(v and v[0] & 0x01),
                            "le_general_discoverable": bool(v and v[0] & 0x02),
                            "br_edr_not_supported": bool(v and v[0] & 0x04)}
        elif t in (0x08, 0x09):
            try:
                out["name"] = v.decode("utf-8")
                rec["name"] = out["name"]
            except UnicodeDecodeError:
                rec["name"] = "<非 UTF-8>"
        elif t in (0x02, 0x03, 0x04, 0x05, 0x06, 0x07):
            sz = {0x02: 2, 0x03: 2, 0x04: 4, 0x05: 4, 0x06: 16, 0x07: 16}[t]
            for j in range(0, len(v) - sz + 1, sz):
                if sz == 2:
                    u = "%04X" % struct.unpack("<H", v[j:j + 2])[0]
                elif sz == 4:
                    u = "%08X" % struct.unpack("<I", v[j:j + 4])[0]
                else:
                    u = v[j:j + 16].hex().upper()
                out["uuids"].append(u)
        elif t == 0x0A:
            out["tx_power"] = struct.unpack("<b", v[:1])[0] if v else None
        elif t in (0x16, 0x20, 0x21):
            sd = {"uuid": None, "data": v[2:].hex() if len(v) > 2 else ""}
            if t == 0x16 and len(v) >= 2:
                sd["uuid"] = "%04X" % struct.unpack("<H", v[:2])[0]
            out["service_data"].append(sd)
        elif t == 0xFF and len(v) >= 2:
            cid = struct.unpack("<H", v[:2])[0]
            data = v[2:]
            out["manufacturer"] = {
                "company_id": "0x%04X" % cid,
                "company": _COMPANIES.get(cid, "未登记/未知"),
                "data_hex": data.hex(), "data_len": len(data)}
            # iBeacon：Apple(0x4C) + 子类型 0x02 + 长度 0x15
            if cid == 0x004C and len(data) >= 23 and data[0] == 0x02 and data[1] == 0x15:
                try:
                    out["ibeacon"] = {
                        "uuid": str(data[2:18]).upper() if False else data[2:18].hex().upper(),
                        "major": struct.unpack(">H", data[18:20])[0],
                        "minor": struct.unpack(">H", data[20:22])[0],
                        "measured_power": struct.unpack("<b", data[22:23])[0]}
                except struct.error:
                    pass
        out["ad"].append(rec)
        i += 1 + ln
    if not out["ad"]:
        out["ok"] = False
        out["err"] = "一个完整 AD 结构都没解析出来（字节可能不是广播原文）"
    return out


# ================================================================ 二进制 strings

_RE_URL = re.compile(rb"(https?|ftp)://[^\s\"'<>]{4,120}")
_RE_IP = re.compile(rb"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
                    rb"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b")
_RE_EMAIL = re.compile(rb"[A-Za-z0-9._%+-]{2,64}@[A-Za-z0-9.-]{2,64}\.[A-Za-z]{2,12}")
_RE_HEX64 = re.compile(rb"\b[0-9a-fA-F]{64}\b")
_RE_HEX32 = re.compile(rb"\b[0-9a-fA-F]{32}\b")
_RE_VER = re.compile(rb"\b\d+\.\d+(?:\.\d+){0,2}(?:[-.][A-Za-z0-9]+)?\b")
_RE_PATH = re.compile(rb"(?:/[A-Za-z0-9._-]+){2,}")
_RE_B64 = re.compile(rb"\b[A-Za-z0-9+/]{24,}={0,2}\b")

_MAGIC = [
    (b"\x7fELF", "ELF 可执行/库"),
    (b"MZ", "PE 可执行（Windows）"),
    (b"PK\x03\x04", "zip（APK/jar 也是这个）"),
    (b"dex\n", "Dalvik dex"),
    (b"\xde\xad\xbe\xef", "ARM 固件镜像"),
    (b"uboot", "U-Boot 头"),
]


def binary_strings(data, min_len=6, top=8):
    """抽可打印字符串并按类型分类。返回 {counts, 分类明细}。"""
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    runs = re.findall(rb"[\x20-\x7e]{%d,}" % min_len, data)
    cats = {"url": [], "ip": [], "email": [], "hex64": [], "hex32": [],
            "version": [], "path": [], "base64ish": []}
    for s in runs:
        if _RE_URL.search(s):
            cats["url"].append(s[:100])
        elif _RE_EMAIL.search(s):
            cats["email"].append(s[:80])
        elif _RE_IP.search(s):
            cats["ip"].append(s[:60])
        elif _RE_HEX64.search(s):
            cats["hex64"].append(s[:70])
        elif _RE_HEX32.search(s):
            cats["hex32"].append(s[:40])
        elif _RE_VER.search(s):
            cats["version"].append(s[:50])
        elif _RE_PATH.search(s):
            cats["path"].append(s[:80])
        elif _RE_B64.search(s) and len(s) >= 24:
            cats["base64ish"].append(s[:60])
    def _s(x):
        return x.decode("utf-8", "replace")

    return {k: [_s(x) for x in v[:top]] for k, v in cats.items()}, len(runs)


def binary_report(path, max_bytes=8 * 1024 * 1024):
    """文件 → strings 分类 + 魔数 + 大小。只读，绝不上传原文。"""
    if not os.path.isfile(path):
        return {"ok": False, "err": "文件不存在：%s" % path}
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(max_bytes)
    magic = next((m for sig, m in _MAGIC if head.startswith(sig)), None)
    cats, n_runs = binary_strings(head)
    return {"ok": True, "path": path, "size": size, "magic": magic,
            "strings_total": n_runs, "strings": cats,
            "note": ("只看前 %d 字节；分类是正则猜的，"
                     "hex32/hex64 是「像」不「是」" % min(size, max_bytes))}


# ================================================================ 汇总入口
def ble_report(hex_str, llm=False):
    facts = parse_ble_adv(hex_str)
    if llm and facts.get("ok"):
        facts["hypothesis"] = llm_hypothesize("ble", facts)
    return facts


_RE_SYS = ("你是无线电/嵌入式逆向工程师。只根据给定的事实 JSON 说话："
           "能推出什么就说什么，推不出就说「事实不足，别硬猜」。"
           "先说结论再说依据；结论里区分「事实」与「推断」，推断必须标『推断』。"
           "200 字以内。")


def llm_hypothesize(kind, facts):
    """事实 → LLM 假设。断网/无额度时返回带原因的降级说明（不假装有假设）。"""
    from . import re_llm
    ok, why = re_llm.available()
    if not ok:
        return {"ok": False, "err": "LLM 不可用：%s" % why}
    prompt = ("下面是%s拆解得到的事实 JSON。请给出：①这是什么（协议/设备/内容）"
              "②依据（引用 JSON 里的哪些字段）③还缺什么数据才能进一步确认。\n%s"
              % ({"ble": "BLE 广播", "binary": "二进制文件",
                  "proto": "未知二进制协议（多帧样本）"
                  }.get(kind, kind),
                 json.dumps(facts, ensure_ascii=False)[:2600]))
    try:
        txt, used = re_llm.ask(prompt, system=_RE_SYS)
        return {"ok": True, "model": used, "text": txt,
                "label": "假设（模型读事实后的推断，不是测量结论）"}
    except RuntimeError as e:
        return {"ok": False, "err": str(e)[:160]}


# ================================================================ 自测
def _selftest():
    ok = fail = 0

    def chk(cond, what):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  [X] %s" % what)

    # ① BLE：手搓一条广播（flags + 名字 + Apple 厂商数据）
    # AD 长度字节含 type 自身：iBeacon 厂商段 = type(1)+cid(2)+数据(23) = 26 = 0x1A
    adv = (bytes([0x02, 0x01, 0x06])
           + bytes([0x05, 0x09]) + b"Pods"
           + bytes([0x1A, 0xFF, 0x4C, 0x00, 0x02, 0x15])
           + bytes(range(16))          # iBeacon UUID 16 字节
           + bytes([0x00, 0x01, 0x00, 0x02, 0xC5]))
    b = parse_ble_adv(adv.hex())
    chk(b["ok"] and b["name"] == "Pods" and b["flags"] == "06"
        and b["manufacturer"]["company"] == "Apple",
        "BLE 拆解：flags/名字/Apple 厂商")
    chk(b["ibeacon"] and b["ibeacon"]["major"] == 1 and b["ibeacon"]["minor"] == 2,
        "iBeacon UUID/major/minor 拆出")

    # ⑪ BLE 非广播字节 → 诚实报错（长度 0 = 一个结构都没有）
    b2 = parse_ble_adv("00")
    chk((not b2["ok"]) and b2.get("err"), "垃圾字节诚实报错")

    # ⑫ 二进制 strings 分类
    blob = (b"\x00\x00GET https://api.example.com/v1/status HTTP/1.1\x00"
            b"user@example.com\x00192.168.1.42\x00"
            b"\x00" + b"a1b2c3d4" * 8 + b"\x00"          # 独立的 64 位 hex
            b"v2.14.3-beta\x00/usr/local/bin/tool\x00"
            b"\x7fELF\x02\x01\x01\x00")
    cats, n = binary_strings(blob)
    chk(any("api.example.com" in u for u in cats["url"]), "strings：URL")
    chk(any("user@example.com" in e for e in cats["email"]), "strings：邮箱")
    chk(any("192.168.1.42" in i for i in cats["ip"]), "strings：IPv4")
    chk(len(cats["hex64"]) >= 1, "strings：64 位 hex（像密钥）")
    chk(any("2.14.3" in v for v in cats["version"]), "strings：版本号")
    chk(any("usr/local/bin" in p for p in cats["path"]), "strings：路径")

    # ⑬ ELF 魔数
    rep = binary_report(__file__ if os.path.isfile(__file__) else ".")
    # （__file__ 是 .py，测不了魔数；单独造个 ELF 头文件测）
    import tempfile
    tmp = tempfile.mkdtemp()
    elf = os.path.join(tmp, "fw.bin")
    with open(elf, "wb") as fh:
        fh.write(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8 + b"http://iot.vendor.io/ota")
    rep = binary_report(elf)
    chk(rep["ok"] and rep["magic"] == "ELF 可执行/库"
        and any("iot.vendor.io" in u for u in rep["strings"]["url"]),
        "binary_report：ELF 魔数 + 固件里的 OTA 地址")

    print("reverse 自测：%d 过 %d 挂" % (ok, fail))
    return fail == 0


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv or not sys.argv[1:]:
        sys.exit(0 if _selftest() else 1)
    # 命令行速用：python -m fleet.reverse ble <hex> / binary <path>
    op = sys.argv[1]
    if op == "ble":
        print(json.dumps(ble_report(" ".join(sys.argv[2:])), ensure_ascii=False,
                         indent=1))
    elif op == "binary":
        print(json.dumps(binary_report(sys.argv[2]), ensure_ascii=False,
                         indent=1))
    else:
        print("用法：python -m fleet.reverse ble|binary …")
