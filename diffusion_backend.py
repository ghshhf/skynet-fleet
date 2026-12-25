# -*- coding: utf-8 -*-
"""后端无关的扩散执行层 + 三层自动探测（骁龙 QNN / 天玑 LiteRT-NPU / MNN-CPU）。

为什么要有这一层
================
两台手机（骁龙 8 Gen 3、天玑 9400+）的 NPU 运行时不是一套东西：骁龙走 QNN/HTP
（local-dream 的 libstable_diffusion_core.so 已实测可用），天玑走 LiteRT NPU
（ai-edge-litert-sdk-mediatek + NpuCompatibilityChecker）。以前视频帧链把
「手机 NPU」等同于「骁龙」，换到天玑就只能报错或静默出占位片。

这里按三层递进，不写死机型、盘符、IP：
  ① getprop 判厂商（taro/sm8650/qcom→qualcomm，mt6991/mt6989→mediatek）；
  ② 查运行期库与运行时（QNN / LiteRT NPU / Vulkan / MNN）；
  ③ 256×256 / 2 步 smoke 生成，验非 NaN、非纯色后才晋级后端。
结果缓存 capability.json，支持 FLEET_SD_BACKEND 覆盖。

统一契约 `DiffusionBackend.generate(...)`：一次生成一张图，返回
{ok, path|bytes, err, backend, ms}。视频帧链把它当「关键帧生成器」注入，
不再关心底层是 QNN、LiteRT 还是 CPU。缺 runner 时返回明确可读错误，不做静默占位。
"""
import json
import math
import os
import struct
import time
import zlib


# 与视频帧链共用的静态形状闸：unet.bin 按分辨率切过 patch，表外尺寸会出彩色噪声。
FRAME_SIZES = {
    (512, 512), (768, 768), (1024, 1024),
    (768, 512), (512, 768), (1024, 768), (768, 1024),
}
SMOKE_SIZE = (256, 256)
SMOKE_STEPS = 2
SMOKE_STD_MIN = 1.0          # 低于此视作纯色/常数图（smoke 失败）
DEFAULT_ROOT = "/data/local/tmp/ld"
QUALCOMM_TOKENS = ("taro", "sm8650", "sm8750", "qcom", "qualcomm", "sdm", "sm8", "sm7")
MEDIATEK_TOKENS = ("mt6991", "mt6989", "mt6985", "mt689", "mediatek", "mtk", "dimensity")
BACKEND_NAMES = ("localdream_direct", "litert_npu", "mnn_cpu")
_ALIASES = {
    "localdream": "localdream_direct",
    "localdream_direct": "localdream_direct",
    "qnn": "localdream_direct",
    "direct": "localdream_direct",
    "litert": "litert_npu",
    "litert_npu": "litert_npu",
    "mnn": "mnn_cpu",
    "mnn_cpu": "mnn_cpu",
}


def parse_size(size, allow_smoke=False):
    """解析 WxH 并过 FRAME_SIZES 静态形状闸；smoke 允许 256x256。"""
    s = str(size or "512x512").lower().replace("×", "x")
    if "x" not in s:
        raise RuntimeError(f"size 要写成 WxH（如 512x512），收到 {size!r}")
    try:
        w, h = (int(v) for v in s.split("x", 1))
    except ValueError:
        raise RuntimeError(f"size 解析失败：{size!r}")
    if (w, h) in (SMOKE_SIZE, SMOKE_SIZE[::-1]) and allow_smoke:
        return w, h
    if (w, h) not in FRAME_SIZES:
        allowed = "、".join("%dx%d" % p for p in sorted(FRAME_SIZES))
        raise RuntimeError(f"扩散后端不支持 {w}x{h}（没有对应 patch）。可选：{allowed}")
    return w, h


def _png_pixels(data):
    """stdlib 解 8-bit 非交错 RGB/RGBA PNG → (w, h, ch, bytearray)。失败返回 None。"""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat = 8, bytearray()
    w = h = depth = ctype = interlace = None
    while pos + 12 <= len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype, _comp, _flt, interlace = struct.unpack(">IIBBBBB", chunk)
        elif typ == b"IDAT":
            idat.extend(chunk)
        elif typ == b"IEND":
            break
    if depth != 8 or ctype not in (2, 6) or interlace != 0 or not w or not h:
        return None
    ch = 3 if ctype == 2 else 4
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    stride = w * ch
    if len(raw) < h * (stride + 1):
        return None
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        p += 1
        row = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:
            for i in range(ch, stride):
                row[i] = (row[i] + row[i - ch]) & 255
        elif f == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                a = row[i - ch] if i >= ch else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                a = row[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 255
        elif f != 0:
            return None
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return w, h, ch, out


def image_stats(data):
    """验产物非 NaN、非纯色。返回 {"ok", "std", "mean", "reason"}。"""
    if isinstance(data, str) and os.path.isfile(data):
        try:
            with open(data, "rb") as f:
                data = f.read()
        except OSError as e:
            return {"ok": False, "reason": f"读产物失败：{e}"}
    if not isinstance(data, (bytes, bytearray)) or not data:
        return {"ok": False, "reason": "产物为空"}
    data = bytes(data)
    px = _png_pixels(data)
    if px is not None:
        w, h, ch, buf = px
        # 均匀抽样，避免大图 smoke 在纯 Python 里拖慢
        step = max(1, (w * h) // 4096)
        vals = [[], [], []]
        stride = w * ch
        for idx in range(0, w * h, step):
            base = idx * ch
            for c in range(3):
                vals[c].append(buf[base + c])
    else:
        # 非 PNG（如 JPEG）交给可选 PIL，没有就如实判失败，不放行
        try:
            import io
            from PIL import Image
            im = Image.open(io.BytesIO(data)).convert("RGB")
            small = im.resize((min(64, im.width), min(64, im.height)))
            flat = list(small.getdata())
            vals = [[p[c] for p in flat] for c in range(3)]
        except Exception as e:
            return {"ok": False, "reason": f"无法解码产物（{type(e).__name__}: {e}）"}
    means, stds = [], []
    for col in vals:
        if not col:
            return {"ok": False, "reason": "产物无像素"}
        m = sum(col) / float(len(col))
        var = sum((v - m) ** 2 for v in col) / float(len(col))
        means.append(m)
        stds.append(math.sqrt(var))
    if not all(math.isfinite(v) for v in means + stds):
        return {"ok": False, "reason": "产物含 NaN/Inf", "std": stds, "mean": means}
    if max(stds) < SMOKE_STD_MIN:
        return {"ok": False, "reason": "产物是纯色/常数值（smoke 不通过）",
                "std": stds, "mean": means}
    return {"ok": True, "std": [round(v, 3) for v in stds],
            "mean": [round(v, 3) for v in means]}


def _envelope(backend, t0, ok=True, path="", data=None, err=""):
    return {"ok": ok, "path": path or "", "bytes": data if isinstance(data, bytes) else b"",
            "err": err or "", "backend": backend, "ms": int((time.time() - t0) * 1000)}


class DiffusionBackend:
    """扩散后端契约。generate 一次出一张图，永不抛异常，失败带 err。"""

    name = "base"

    def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0, seed=-1,
                 model=None, image=None, denoise=None, on_progress=None):
        raise NotImplementedError

    def capabilities(self):
        return {"name": self.name, "img2img": False, "frame_sizes": sorted(FRAME_SIZES)}

    def probe(self):
        return False


def _default_adb_sh(*args, **kw):
    try:
        from fleet import engine as _eng
        return _eng.sh(*args, **kw)
    except Exception as e:
        return -1, "", f"adb 不可用：{type(e).__name__}: {e}"


def vendor_from_props(props):
    """只按芯片/板级属性判厂商，不写死 ro.product.model。"""
    blob = " ".join(str(props.get(k) or "") for k in (
        "ro.board.platform", "ro.chipname", "ro.product.model")).lower()
    if any(t in blob for t in QUALCOMM_TOKENS):
        return "qualcomm"
    if any(t in blob for t in MEDIATEK_TOKENS):
        return "mediatek"
    return "unknown"


class NpuCompatibilityChecker:
    """天玑 LiteRT NPU 兼容性桥：查 ai-edge-litert-sdk-mediatek 是否可用。"""

    SDK_PKG = "ai-edge-litert-sdk-mediatek"

    def __init__(self, adb_sh=None):
        self.adb_sh = adb_sh or _default_adb_sh

    def available(self):
        rc, out, _err = self.adb_sh("shell", "pm", "list", "packages", timeout=30)
        return rc == 0 and self.SDK_PKG in (out or "")

    def check(self):
        if self.available():
            return True, ""
        return False, f"未装 {self.SDK_PKG}（NpuCompatibilityChecker 不可用）"


class LocalDreamDirectBackend(DiffusionBackend):
    """骁龙 QNN/HTP 直驱：复用 image_gen_runner 已验证的 SSE/img2img 协议栈。"""

    name = "localdream_direct"

    def __init__(self, device=None, timeout=900):
        self.device = device
        self.timeout = timeout

    def capabilities(self):
        return {"name": self.name, "vendor": "qualcomm", "runtime": "qnn_htp",
                "img2img": True, "frame_sizes": sorted(FRAME_SIZES),
                "smoke_size": "256x256"}

    def probe(self):
        try:
            return CapabilityProbe(device=self.device).detect().get("selected") == self.name
        except Exception:
            return False

    def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0, seed=-1,
                 model=None, image=None, denoise=None, on_progress=None):
        t0 = time.time()
        try:
            w, h = parse_size(size, allow_smoke=True)
            import image_gen_runner as ig
            out_dir = os.environ.get("FLEET_SD_OUT") or os.path.join(
                os.path.expanduser("~"), ".fleet", "sd_out")
            path = ig.localdream_backend(
                prompt, neg=neg, size=f"{w}x{h}", steps=int(steps), seed=seed, cfg=cfg,
                model=model, out_dir=out_dir, timeout=self.timeout,
                image=image, denoise=denoise, on_progress=on_progress)
            return _envelope(self.name, t0, path=path)
        except Exception as e:
            return _envelope(self.name, t0, ok=False,
                             err=f"{type(e).__name__}: {e}")


class LiteRTNpuBackend(DiffusionBackend):
    """天玑 LiteRT NPU 后端接口。runner 未注入时如实报缺依赖，不静默占位。"""

    name = "litert_npu"
    MISSING = ("LiteRT NPU 未安装：需 ai-edge-litert-sdk-mediatek 与 "
               "NpuCompatibilityChecker，并通过 runner= 注入 LiteRT 执行器")

    def __init__(self, runner=None, device=None):
        self.runner = runner
        self.device = device

    def capabilities(self):
        return {"name": self.name, "vendor": "mediatek", "runtime": "litert_npu",
                "img2img": True, "frame_sizes": sorted(FRAME_SIZES),
                "installed": self.runner is not None}

    def probe(self):
        if self.runner is not None:
            return True
        try:
            return CapabilityProbe(device=self.device).detect().get("selected") == self.name
        except Exception:
            return False

    def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0, seed=-1,
                 model=None, image=None, denoise=None, on_progress=None):
        t0 = time.time()
        if self.runner is None:
            return _envelope(self.name, t0, ok=False, err=self.MISSING)
        try:
            w, h = parse_size(size, allow_smoke=True)
            fn = self.runner.generate if hasattr(self.runner, "generate") else self.runner
            res = fn(prompt=prompt, neg=neg, size=f"{w}x{h}", steps=int(steps), cfg=cfg,
                     seed=seed, model=model, image=image, denoise=denoise,
                     on_progress=on_progress)
            if isinstance(res, (str, bytes)):
                if isinstance(res, str):
                    if not os.path.isfile(res):
                        return _envelope(self.name, t0, ok=False,
                                         err=f"runner 返回了非文件路径的字符串：{res[:120]!r}")
                    return _envelope(self.name, t0, path=res)
                return _envelope(self.name, t0, data=res)
            if isinstance(res, dict):
                name = res.get("backend") or self.name
                return _envelope(name, t0, ok=bool(res.get("ok", True)),
                                 path=res.get("path", ""), data=res.get("bytes"),
                                 err=res.get("err", ""))
            return _envelope(self.name, t0, ok=False,
                             err=f"runner 返回了不支持的类型：{type(res).__name__}")
        except Exception as e:
            return _envelope(self.name, t0, ok=False, err=f"{type(e).__name__}: {e}")


class MnnCpuBackend(DiffusionBackend):
    """MNN CPU 兜底接口；runner 未注入时明确报错，不冒充可用后端。"""

    name = "mnn_cpu"
    MISSING = ("MNN CPU 后端未安装：需注入 runner（libMNN.so + 权重），"
               "不可用 LiteRT NPU 时不静默降级为空产物")

    def __init__(self, runner=None, device=None):
        self.runner = runner
        self.device = device

    def capabilities(self):
        return {"name": self.name, "vendor": "any", "runtime": "mnn_cpu",
                "img2img": True, "frame_sizes": sorted(FRAME_SIZES),
                "installed": self.runner is not None}

    def probe(self):
        if self.runner is not None:
            return True
        try:
            return CapabilityProbe(device=self.device).detect().get("selected") == self.name
        except Exception:
            return False

    def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0, seed=-1,
                 model=None, image=None, denoise=None, on_progress=None):
        t0 = time.time()
        if self.runner is None:
            return _envelope(self.name, t0, ok=False, err=self.MISSING)
        try:
            w, h = parse_size(size, allow_smoke=True)
            fn = self.runner.generate if hasattr(self.runner, "generate") else self.runner
            res = fn(prompt=prompt, neg=neg, size=f"{w}x{h}", steps=int(steps), cfg=cfg,
                     seed=seed, model=model, image=image, denoise=denoise,
                     on_progress=on_progress)
            if isinstance(res, (str, bytes)):
                if isinstance(res, str):
                    if not os.path.isfile(res):
                        return _envelope(self.name, t0, ok=False,
                                         err=f"runner 返回了非文件路径的字符串：{res[:120]!r}")
                    return _envelope(self.name, t0, path=res)
                return _envelope(self.name, t0, data=res)
            if isinstance(res, dict):
                return _envelope(res.get("backend") or self.name, t0,
                                 ok=bool(res.get("ok", True)),
                                 path=res.get("path", ""), data=res.get("bytes"),
                                 err=res.get("err", ""))
            return _envelope(self.name, t0, ok=False,
                             err=f"runner 返回了不支持的类型：{type(res).__name__}")
        except Exception as e:
            return _envelope(self.name, t0, ok=False, err=f"{type(e).__name__}: {e}")


class CapabilityProbe:
    """三层探测 + capability.json 缓存 + FLEET_SD_BACKEND 覆盖。

    adb_sh / runners / checker / cache_path 均可注入，离线测试不碰真机。
    """

    def __init__(self, device=None, adb_sh=None, runners=None, checker=None,
                 cache_path=None, ttl=86400, backends=None):
        serial = device if isinstance(device, str) else (
            (device or {}).get("serial") or os.environ.get("FLEET_ANDROID_SERIAL") or "local")
        self.device = serial
        self.adb_sh = adb_sh or _default_adb_sh
        self.runners = dict(runners or {})   # {"litert_npu": fn/obj, "mnn_cpu": fn/obj}
        self.backends = dict(backends or {}) # 按名字注入整个后端（离线测试用）
        self.checker = checker or NpuCompatibilityChecker(self.adb_sh)
        self.cache_path = cache_path or os.environ.get("FLEET_CAPABILITY_CACHE") or os.path.join(
            os.path.expanduser("~"), ".fleet", "capability.json")
        self.ttl = ttl
        self.selected_backend = None   # 第三层 smoke 晋级的实例（含 runner）

    def _sh(self, *args, **kw):
        try:
            return self.adb_sh(*args, **kw)
        except Exception as e:
            return -1, "", f"{type(e).__name__}: {e}"

    def _getprop(self, key):
        rc, out, _err = self._sh("shell", "getprop", key, timeout=20)
        return (out or "").strip() if rc == 0 else ""

    def _ls(self, path):
        rc, out, _err = self._sh("shell", "ls", "-1", path, timeout=30)
        return (out or "") if rc == 0 else ""

    def read_props(self):
        """第一层：只读板级/芯片/型号属性。"""
        return {k: self._getprop(k) for k in
                ("ro.board.platform", "ro.chipname", "ro.product.model", "ro.gpu")}

    def runtimes(self, props=None):
        """第二层：查运行期库与运行时（QNN / LiteRT NPU / Vulkan / MNN）。"""
        props = props or self.read_props()
        root = os.environ.get("FLEET_ENGINE_ROOT") or DEFAULT_ROOT
        lib_dirs = (root.rstrip("/") + "/runtime_libs", "/vendor/lib64",
                    "/data/local/tmp/litert")
        # QNN 库实际装在 App 的 arm64 库目录；惰性导入，保持本文件单文件 stdlib 直跑可用
        try:
            from fleet import engine as _eng
        except Exception:
            try:
                import engine as _eng
            except Exception:
                _eng = None
        if _eng is not None:
            try:
                app_lib = _eng.native_lib_dir()
            except Exception:
                app_lib = ""
            if app_lib:
                lib_dirs = (app_lib,) + lib_dirs
        listings = [self._ls(d) for d in lib_dirs]
        blob = "\n".join(listings)
        qnn_htp = any("libQnnHtp" in ln for ln in blob.splitlines())
        qnn_sys = "libQnnSystem.so" in blob
        litert_libs = [ln.strip() for ln in blob.splitlines() if "liblitert_" in ln]
        npu_ok, npu_reason = self.checker.check()
        gpu = str(props.get("ro.gpu") or "").strip()
        vulkaninfo = self._sh("shell", "which", "vulkaninfo", timeout=20)
        vulkan = bool((vulkaninfo[0] == 0 and "vulkaninfo" in (vulkaninfo[1] or ""))
                      or gpu or self._getprop("ro.vulkan"))
        return {
            "qnn": bool(qnn_htp and qnn_sys),
            "qnn_htp": qnn_htp,
            "qnn_system": qnn_sys,
            "litert_npu": bool(litert_libs and npu_ok),
            "litert_libs": litert_libs,
            "npu_checker": npu_reason or "ok",
            "vulkan": vulkan,
            "gpu": gpu,
            "mnn": any("libMNN" in ln for ln in blob.splitlines()),
        }

    def _candidates(self, vendor, rt):
        """按厂商 + 运行期库排候选，再由第三层 smoke 决定晋级谁。"""
        names = []
        if vendor == "qualcomm":
            names.append("localdream_direct" if rt.get("qnn") else "mnn_cpu")
        elif vendor == "mediatek":
            if rt.get("litert_npu"):
                names.append("litert_npu")
            names.append("mnn_cpu")
        else:
            if rt.get("qnn"):
                names.append("localdream_direct")
            if rt.get("litert_npu"):
                names.append("litert_npu")
            names.append("mnn_cpu")
        factories = {
            "localdream_direct": lambda: LocalDreamDirectBackend(device=self.device),
            "litert_npu": lambda: LiteRTNpuBackend(
                runner=self.runners.get("litert_npu"), device=self.device),
            "mnn_cpu": lambda: MnnCpuBackend(
                runner=self.runners.get("mnn_cpu"), device=self.device),
        }
        return [(n, self.backends.get(n) or factories[n]())
                for n in dict.fromkeys(names)]

    def smoke(self, backend, size=SMOKE_SIZE, steps=SMOKE_STEPS):
        """第三层：256×256 / 2 步真生成，验非 NaN / 非纯色。"""
        sm_size = "%dx%d" % size
        res = backend.generate("a red apple, sharp edges", neg="", size=sm_size,
                               steps=steps, cfg=7.0, seed=42)
        err = res.get("err") or ""
        # 直驱引擎对 256 没有 patch，允许退回 512 只跑 2 步（仍是 smoke 成本）
        if not res.get("ok") and size == SMOKE_SIZE and (
                "的 patch" in err or "没有对应 patch" in err or "no patch" in err.lower()):
            sm_size = "512x512"
            res = backend.generate("a red apple, sharp edges", neg="", size=sm_size,
                                   steps=steps, cfg=7.0, seed=42)
            err = res.get("err") or ""
        if not res.get("ok"):
            return {"ok": False, "reason": err or "smoke 生成失败", "size": sm_size,
                    "steps": steps}
        st = image_stats(res.get("bytes") or res.get("path"))
        return dict(st, ok=st["ok"], size=sm_size, steps=steps,
                    ms=res.get("ms", 0), backend=backend.name)

    def _load_cache(self):
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict):
                return doc.get("devices", {}).get(self.device)
        except Exception:
            pass
        return None

    def _save_cache(self, info):
        try:
            doc = {}
            if os.path.isfile(self.cache_path):
                try:
                    with open(self.cache_path, encoding="utf-8") as f:
                        doc = json.load(f)
                except Exception:
                    doc = {}
            if not isinstance(doc, dict):
                doc = {}
            doc.setdefault("version", 1)
            doc.setdefault("devices", {})[self.device] = info
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def detect(self, force=False):
        """跑完三层探测并缓存；FLEET_SD_BACKEND 直接覆盖结果。"""
        override = normalize_name(os.environ.get("FLEET_SD_BACKEND"))
        if override:
            self.selected_backend = None
            return {"ok": True, "selected": override, "source": "env",
                    "vendor": "", "props": {}, "runtimes": {},
                    "smoke": None, "reason": "", "ts": int(time.time())}
        cached = None if force else self._load_cache()
        if (cached and isinstance(cached, dict)
                and time.time() - float(cached.get("ts") or 0) < self.ttl):
            sel = cached.get("selected") or ""
            if sel and (self.selected_backend is None
                        or getattr(self.selected_backend, "name", "") != sel):
                for n, b in self._candidates(
                        vendor_from_props(cached.get("props") or {}),
                        cached.get("runtimes") or {}):
                    if n == sel:
                        self.selected_backend = b
                        break
            return dict(cached, source="cache")
        props = self.read_props()
        vendor = vendor_from_props(props)
        rt = self.runtimes(props)
        candidates = self._candidates(vendor, rt)
        self.selected_backend = None
        smoke, fails, selected = None, [], ""
        for name, b in candidates:
            sm = self.smoke(b)
            if sm.get("ok"):
                smoke, selected = dict(sm, backend=name), name
                self.selected_backend = b
                break
            fails.append("%s: %s" % (name, sm.get("reason") or "未知"))
        info = {
            "ok": bool(selected), "vendor": vendor, "props": props, "runtimes": rt,
            "candidates": [n for n, _b in candidates], "smoke": smoke,
            "failures": fails, "selected": selected, "tier": 3 if selected else 0,
            "reason": "" if selected else "三层探测未晋级后端（" + "; ".join(fails) + "）",
            "ts": int(time.time()), "source": "probe",
        }
        if selected:
            self._save_cache(info)
        return info


def normalize_name(name):
    """把 FLEET_SD_BACKEND / FLEET_VIDEO_BACKEND 的别名归一到后端名。"""
    return _ALIASES.get(str(name or "").strip().lower(), "")


def _named_backend(name, device=None, runners=None):
    key = normalize_name(name)
    if not key:
        raise RuntimeError("未知扩散后端 %r；可选：%s"
                           % (name, ", ".join(BACKEND_NAMES + ("auto",))))
    if key == "localdream_direct":
        return LocalDreamDirectBackend(device=device)
    if key == "litert_npu":
        return LiteRTNpuBackend(runner=(runners or {}).get("litert_npu"), device=device)
    return MnnCpuBackend(runner=(runners or {}).get("mnn_cpu"), device=device)


def backend_for(device=None, probe=None, runners=None, force=False, **kw):
    """按探测结果自动选路；FLEET_SD_BACKEND 优先。

    device 可传 serial 字符串、CapabilityProbe 实例或探测结果 dict。
    未安装对应 runner 时返回的后端 generate() 会给出明确错误，不静默占位。
    """
    override = normalize_name(os.environ.get("FLEET_SD_BACKEND"))
    if override:
        return _named_backend(override, device=device if isinstance(device, str) else None,
                              runners=runners)
    if isinstance(probe, CapabilityProbe):
        p = probe
    elif isinstance(probe, dict):
        name = probe.get("selected") or ""
        if not name:
            raise RuntimeError("探测结果没有可用后端：%s" % (probe.get("reason") or "未知"))
        return _named_backend(name, device=device if isinstance(device, str) else None,
                              runners=runners)
    else:
        p = CapabilityProbe(device=device, runners=runners, **kw)
    info = p.detect(force=force)
    name = info.get("selected") or ""
    if not name:
        raise RuntimeError("扩散后端探测失败：%s" % (info.get("reason") or "无可用运行时"))
    kind = {"localdream_direct": LocalDreamDirectBackend,
            "litert_npu": LiteRTNpuBackend, "mnn_cpu": MnnCpuBackend}.get(name)
    if kind and isinstance(getattr(p, "selected_backend", None), kind):
        return p.selected_backend
    return _named_backend(name, device=p.device, runners=p.runners or runners)


def _selftest():
    """纯离线自检：mock adb + 假 PNG，不碰真机。"""
    import io
    import tempfile
    from PIL import Image

    bad = []

    def check(cond, msg):
        print(("  [ok] " if cond else "  [!!] ") + msg)
        if not cond:
            bad.append(msg)

    def fake_png(size=(256, 256), seed=1):
        buf = io.BytesIO()
        Image.effect_noise(size, 40.0).convert("RGB").save(buf, format="PNG")
        return buf.getvalue()

    solid_png = io.BytesIO()
    Image.new("RGB", (256, 256), (12, 34, 56)).save(solid_png, format="PNG")
    solid = solid_png.getvalue()
    good = fake_png()

    def make_sh(props, libs=""):
        def sh(*args, **kw):
            if len(args) >= 3 and args[1] == "getprop":
                return 0, props.get(args[2], "") + "\n", ""
            if "pm" in args and "packages" in args:
                return 0, ("package:ai-edge-litert-sdk-mediatek\n"
                           if props.get("_sdk") else ""), ""
            if "ls" in args:
                return (0, libs, "") if libs else (1, "", "No such file")
            if "which" in args:
                return 1, "", ""
            return 0, "", ""
        return sh

    qnn_props = {"ro.board.platform": "taro", "ro.chipname": "SM8650",
                 "ro.product.model": "Pixel", "ro.gpu": "Adreno 750"}
    mtk_props = {"ro.board.platform": "mt6991", "ro.chipname": "MT6991",
                 "ro.product.model": "Dimensity", "ro.gpu": "Mali-G925", "_sdk": True}
    qnn_libs = "libQnnHtp.so\nlibQnnHtpSkel.so\nlibQnnSystem.so\nlibMNN.so\n"
    mtk_libs = "liblitert_runtime.so\nlibMNN.so\n"

    tmp = tempfile.mkdtemp(prefix="db_selftest_")
    saved = {k: os.environ.get(k) for k in ("FLEET_SD_BACKEND", "FLEET_CAPABILITY_CACHE",
                                            "FLEET_ENGINE_ROOT")}
    os.environ.pop("FLEET_SD_BACKEND", None)
    os.environ["FLEET_CAPABILITY_CACHE"] = os.path.join(tmp, "capability.json")
    try:
        print("[厂商判定]")
        check(vendor_from_props(qnn_props) == "qualcomm", "taro/sm8650 -> qualcomm")
        check(vendor_from_props(mtk_props) == "mediatek", "mt6991 -> mediatek")
        check(vendor_from_props({"ro.product.model": "Unknown"}) == "unknown",
              "不认识的属性 -> unknown（不瞎猜）")

        class FakeDirect(DiffusionBackend):
            name = "localdream_direct"
            def generate(self, *a, **kw):
                return {"ok": True, "bytes": good, "backend": self.name}

        print("[三层探测 + 缓存]")
        p_q = CapabilityProbe("q", adb_sh=make_sh(qnn_props, qnn_libs),
                              backends={"localdream_direct": FakeDirect()})
        d = p_q.detect()
        check(d["runtimes"]["qnn"] is True, "QNN HTP + System 库齐备 -> qnn=True")
        check(d["selected"] == "localdream_direct" and d["tier"] == 3,
              "骁龙 smoke 通过 -> localdream_direct（实际 %r / %s）"
              % (d["selected"], d.get("reason")))
        check(os.path.isfile(os.environ["FLEET_CAPABILITY_CACHE"]),
              "结果缓存 capability.json")
        check(CapabilityProbe("q", adb_sh=make_sh(qnn_props, qnn_libs),
                              backends={"localdream_direct": FakeDirect()}
                              ).detect()["source"] == "cache",
              "二次探测命中缓存，不重复 smoke")

        print("[天玑 LiteRT + 回退]")
        fake_litert = lambda *a, **kw: {"ok": True, "bytes": fake_png(), "backend": "litert_npu"}
        p_m = CapabilityProbe("m", adb_sh=make_sh(mtk_props, mtk_libs),
                              runners={"litert_npu": fake_litert})
        d_m = p_m.detect()
        check(d_m["runtimes"]["litert_npu"] is True, "liblitert + SDK -> litert_npu 可用")
        check(d_m["selected"] == "litert_npu", "天玑优先 LiteRT NPU")
        b_m = backend_for(probe=p_m)
        check(isinstance(b_m, LiteRTNpuBackend), "backend_for 自动选 LiteRTNpuBackend")

        print("[未安装 runner 时不静默占位]")
        p_miss = CapabilityProbe("m2", adb_sh=make_sh(mtk_props, mtk_libs))
        d_miss = p_miss.detect()
        check(d_miss["selected"] == "" and "MNN CPU" in d_miss["reason"],
              "LiteRT/MNN 都没装 -> 明确降级原因不晋级")
        r_miss = LiteRTNpuBackend().generate("x")
        check(r_miss["ok"] is False and "ai-edge-litert-sdk-mediatek" in r_miss["err"],
              "LiteRTNpuBackend 无 runner -> 可读错误")
        r_miss2 = MnnCpuBackend().generate("x")
        check(r_miss2["ok"] is False and "MNN" in r_miss2["err"],
              "MnnCpuBackend 无 runner -> 可读错误")

        print("[smoke 失败降级]")
        bad_runner = lambda *a, **kw: {"ok": True, "bytes": solid}
        good_runner = lambda *a, **kw: {"ok": True, "bytes": good}
        p_fb = CapabilityProbe("fb", adb_sh=make_sh(mtk_props, mtk_libs),
                               runners={"litert_npu": bad_runner, "mnn_cpu": good_runner})
        d_fb = p_fb.detect()
        check(d_fb["selected"] == "mnn_cpu" and "纯色" in " ".join(d_fb["failures"]),
              "LiteRT 出纯色被 smoke 拦下 -> 回退 mnn_cpu")
        check(isinstance(backend_for(probe=p_fb), MnnCpuBackend),
              "backend_for 跟随降级结果")

        print("[FLEET_SD_BACKEND 覆盖]")
        os.environ["FLEET_SD_BACKEND"] = "mnn_cpu"
        check(isinstance(backend_for(), MnnCpuBackend), "环境变量覆盖选路")
        check(CapabilityProbe("x").detect()["source"] == "env", "探测结果标 env")
        os.environ.pop("FLEET_SD_BACKEND", None)

        print("[img2img payload 与静态形状闸]")
        seen = {}
        def spy(*a, **kw):
            seen.update(kw)
            return {"ok": True, "bytes": good}
        b = LiteRTNpuBackend(runner=spy)
        r = b.generate("cat", neg="blur", size="512x512", steps=8, cfg=6.5, seed=9,
                       image="aGVsbG8=", denoise=0.28)
        check(r["ok"] and seen.get("image") == "aGVsbG8=" and seen.get("denoise") == 0.28,
              "image/denoise 透传给 runner")
        try:
            parse_size("600x600")
            check(False, "600x600 应被形状闸拒绝")
        except RuntimeError:
            check(True, "600x600 被 FRAME_SIZES 闸拒绝")
        check(parse_size("256x256", allow_smoke=True) == (256, 256),
              "smoke 允许 256x256")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print("\n%s  %d 项失败" % ("ALL PASS" if not bad else "FAILED", len(bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print(__doc__)
