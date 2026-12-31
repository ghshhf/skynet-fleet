# -*- coding: utf-8 -*-
"""手机 NPU 引擎直驱（**不经过 App**）。

为什么要有这一层
================

之前天网是「借 App 的能力」：控制口 8808 由 App 的 RemoteHostService 提供，
出图要靠 App 起进程、App 决定分辨率。能用，但意味着：

  1. App 不在前台 / 被 force-stop / MIUI 拦了非导出 service（实测就是如此），
     整条能力就断；
  2. 引擎真正的命令行参数（--type / --patch / --upscaler_mode / --convert）
     都被 App 包住了，我们只能用 App 允许的那几个选择。

真相：local-dream 的 App 只是个壳，它 exec 的是自带的 native 可执行文件
`libstable_diffusion_core.so`（sd15cpu/sd15npu/sdxl/anima）和
`libdit_engine.so`（zimage / klein / qwen21 / krea2turbo）。**这就是那个引擎**，
它本身是个命令行 HTTP 服务，能自己在 adb shell 里跑起来。

本模块把它据为己有。

踩过的坑（都是实测）
====================

- **SELinux 域决定能不能用 NPU。** 以 `run-as <pkg>` 身份跑，域是 runas_app，
  QNN 起 DSP 时 `createUnsignedPD failed, 0x3`（权限拒绝）；
  换成 `adb shell`（u:r:shell:s0）就正常。同样的二进制、同样的库，换个域天差地别。
- **模型在 App 私有目录，shell 身份读不到。** 用
  `run-as pkg sh -c 'cd files && tar cf - models runtime_libs' | tar xf - -C <公共目录>`
  跨身份管道拷出来。反过来不行（run-as 写不进 /data/local/tmp）。
- **QNN 的 HTP 独占。** 同时刻只能有一个 diffusion 进程，换模型/分辨率必须 kill 旧的。
- **分辨率不是请求参数，是启动参数。** SD1.5 NPU 的 unet.bin 按分辨率切，
  非 512 要传 `--patch WxH.patch`（App 命名规则：正方形 768.patch、
  长方形 512x768.patch）。不传就出彩色噪声。

放大服务（upscaler_mode）
=========================
同一个二进制的第二种启动模式：`--upscaler_mode` 起一个**纯放大**服务，
只挂 /upscale，不加载扩散模型、不占 QNN/HTP（strings: "skipping MNN and QNN
model initialization"）。实测它能和生成引擎**并存**（8082 生成 + 8083 放大
同时 /health 200），所以两台各管各的端口，互不干扰。

为什么不用生成引擎的 /upscale：sd15npu 生成进程根本没注册这个路由（实测 404）；
App 模式里放大走的是另一个 8081 进程——那本来就不是一个服务。直驱把它显式化。

环境变量
========
FLEET_LOCAL_DREAM_ENGINE  生成口地址 "host:port"（直驱总开关，默认 8082）
FLEET_LOCAL_DREAM_UPSCALE 放大服务地址 "host:port"（默认同 host:8083）
FLEET_ENGINE_ROOT         设备工作目录（默认 /data/local/tmp/ld）
FLEET_ENGINE_PKG          App 包名（默认 io.github.xororz.localdream）
FLEET_ADB                 adb 路径
"""


import os
import subprocess
import time

DEFAULT_ROOT = "/data/local/tmp/ld"
DEFAULT_PKG = "io.github.xororz.localdream"
EXEC_SD = "libstable_diffusion_core.so"
EXEC_DIT = "libdit_engine.so"
SD_TYPES = ("sd15cpu", "sd15npu", "sdxl", "sdxlmnn", "anima")
DIT_TYPES = ("zimage", "klein", "qwen21", "krea2turbo")
STATE_PREFIX = "engine_state"
UPSCALE_TOKEN = "--upscaler_mode"   # cmdline 里区分放大进程与生成进程的唯一标记
DEFAULT_UPSCALE_PORT = 8083


def adb_path():
    """adb 可执行文件。找不到就早点说清楚，别让 subprocess 抛原生异常。"""
    import shutil
    p = os.environ.get("FLEET_ADB") or shutil.which("adb")
    if not p:
        raise RuntimeError(
            "找不到 adb：把它放进 PATH，或设 FLEET_ADB=<adb.exe 绝对路径>")
    return p


def sh(*args, **kw):
    """跑一条 adb 命令。返回 (rc, stdout, stderr)。"""
    timeout = kw.get("timeout", 60)
    input_bytes = kw.get("input_bytes")
    cmd = [adb_path()]
    cmd.extend([a for a in args if a is not None])
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           input=input_bytes)
        return (p.returncode,
                (p.stdout or b"").decode("utf-8", "replace"),
                (p.stderr or b"").decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        return -9, "", "timeout"


def write_device_file(path, content, mode="755"):
    """把文本写进设备。stdin 走 `adb shell cat >` 是二进制安全的；
    反过来用 `adb shell cat file` 读会经过 pty 把换行变成 CRLF，不能用于二进制。
    """
    data = content.encode("utf-8") if isinstance(content, str) else content
    return sh("shell", "cat > '%s' && chmod %s '%s'" % (path, mode, path),
              timeout=120, input_bytes=data)


def root():
    return os.environ.get("FLEET_ENGINE_ROOT") or DEFAULT_ROOT


def pkg():
    return os.environ.get("FLEET_ENGINE_PKG") or DEFAULT_PKG


def native_lib_dir():
    """App 安装包的 arm64 库目录（引擎二进制在里面）。"""
    rc, out, err = sh("shell", "pm path %s" % pkg(), timeout=30)
    base = ""
    for ln in out.splitlines():
        if ln.startswith("package:"):
            base = ln[len("package:"):].strip()
            break
    if not base:
        raise RuntimeError("取不到 %s 的包路径（装了吗？）：%s" % (pkg(), err.strip()))
    return base.rsplit("/", 1)[0] + "/lib/arm64"


def _ensure_models(timeout=1200):
    """一次 adb 调用拿模型列表；目录不存在才从 App 私有目录跨身份拷贝。

    原来 ensure_root（ls 判存在）+ models（ls 列表）是两次 adb 往返，
    目录存在时纯浪费——ls 的输出本身就同时回答了两个问题。
    """
    r = root()
    rc, out, _ = sh("shell",
                    "if [ -d '%s/models' ]; then ls '%s/models'; "
                    "else echo __NO_MODELS__; fi" % (r, r), timeout=30)
    if "__NO_MODELS__" not in out:
        return [x.strip() for x in out.split() if x.strip()]
    home = "/data/user/0/%s/files" % pkg()
    script = ("mkdir -p '%s' && run-as %s sh -c 'cd %s && "
              "tar cf - models runtime_libs' | tar xf - -C '%s' && "
              "chmod -R 777 '%s'" % (r, pkg(), home, r, r))
    rc, out, err = sh("shell", script, timeout=timeout)
    if "tar:" in err or rc != 0:
        raise RuntimeError(
            "从 App 私有目录拷模型失败：%s（debug 包里没有 models 目录时就会这样）"
            % ((err.strip() or out.strip())[-200:]))
    rc, out, _ = sh("shell", "ls '%s/models' 2>/dev/null" % r, timeout=30)
    return [x.strip() for x in out.split() if x.strip()]


def patches(model):
    """模型支持的分辨率 → patch 文件名。"""
    rc, out, _ = sh("shell",
                    "ls '%s/models/%s' 2>/dev/null | grep '.patch$'"
                    % (root(), model), timeout=30)
    res = {}
    for name in (x.strip() for x in out.split() if x.strip()):
        stem = name[:-len(".patch")]
        w, _, h = stem.partition("x") if "x" in stem else (stem, "", stem)
        if w.isdigit() and h.isdigit():
            res[(int(w), int(h) if h else int(w))] = name
    return res


def patch_for(model, width, height):
    """按 App 规则挑 patch（正方形优先 <size>.patch）。返回绝对路径或 None。"""
    w, h = int(width), int(height)
    if w == 512 and h == 512:
        return None
    pm = patches(model)
    key = (w, h)
    if key in pm:
        return "%s/models/%s/%s" % (root(), model, pm[key])
    if w == h and (w, w) in pm:
        return "%s/models/%s/%s" % (root(), model, pm[(w, w)])
    return None


def exec_for(type_):
    return EXEC_DIT if str(type_) in DIT_TYPES else EXEC_SD


def _state_path(port):
    return "%s/%s.%d.json" % (root(), STATE_PREFIX, int(port))


def read_state(port):
    rc, out, _ = sh("shell", "cat '%s' 2>/dev/null" % _state_path(port),
                    timeout=20)
    if rc != 0 or not out.strip():
        return None
    import json
    try:
        return json.loads(out)
    except ValueError:
        return None


def _write_state(port, state):
    import json
    try:
        write_device_file(_state_path(port), json.dumps(state))
    except Exception:
        pass


def pid_of_engine(type_=None):
    """正在跑的**生成**引擎 pid 列表。

    一次 ps 查两种引擎，省 adb 往返。🔴 必须排除放大进程：它俩是同一个二进制
    （NAME 都叫 libstable_diffusion_core.so），只按名字 grep 会把放大服务也杀掉。
    放大进程 cmdline 带 --upscaler_mode，用 ARGS 列把它滤掉。
    """
    names = [exec_for(type_)] if type_ else [EXEC_SD, EXEC_DIT]
    grep = " ".join("-e '%s'" % n for n in names)
    rc, out, _ = sh("shell",
                    "ps -A -o PID,ARGS 2>/dev/null | grep -F %s | grep -v -- '%s'"
                    % (grep, UPSCALE_TOKEN), timeout=30)
    pids = []
    for ln in out.splitlines():
        parts = ln.split()
        if parts and parts[0].isdigit():
            pids.append(int(parts[0]))
    return pids


def stop_all():
    """杀掉设备上的引擎进程。换模型/换分辨率前必须做——HTP 是独占的。"""
    killed = pid_of_engine()
    if killed:
        sh("shell", "kill -9 %s 2>/dev/null"
           % " ".join(str(p) for p in killed), timeout=20)
    sh("shell", "rm -f '%s/%s.'*.json" % (root(), STATE_PREFIX), timeout=20)
    if killed:
        time.sleep(1.5)  # 等 HTP 释放；不等的话新进程 dev create 会失败
    return killed


def upscaler_endpoint(host=None, port=None):
    """放大服务地址。显式 FLEET_LOCAL_DREAM_UPSCALE 优先；否则同生成 host、端口 8083。"""
    raw = (os.environ.get("FLEET_LOCAL_DREAM_UPSCALE") or "").strip()
    if raw:
        if raw.startswith("http://") or raw.startswith("https://"):
            raw = raw.split("://", 1)[1]
        h, _, p = raw.rstrip("/").partition(":")
        return h, int(p) if p.isdigit() else DEFAULT_UPSCALE_PORT
    gh, _ = endpoint(host, port)
    return gh, DEFAULT_UPSCALE_PORT


def upscaler_pid():
    """放大服务 pid（按 cmdline 的 --upscaler_mode 标记挑，绝不与生成进程混淆）。"""
    # 🔴 grep 必须带 `--` 终止符：--upscaler_mode 以 -- 开头，不加会被当选项，
    # 结果恒为空（2026-12-13 实测：热复用每次都误判成冷启动）。
    rc, out, _ = sh("shell",
                    "ps -A -o PID,ARGS 2>/dev/null | grep -F -- '%s' | grep -v grep"
                    % UPSCALE_TOKEN, timeout=30)
    for ln in out.splitlines():
        parts = ln.split()
        if parts and parts[0].isdigit():
            return int(parts[0])
    return None


def stop_upscaler():
    """只杀放大服务，不动生成引擎。"""
    pid = upscaler_pid()
    if pid:
        sh("shell", "kill -9 %d 2>/dev/null" % pid, timeout=20)
    return pid


def upscale_models():
    """直驱下列出手机上的放大模型（不请求 App 的 8808 控制口）。

    返回 [{"id": "realistic", "path": "/data/local/tmp/ld/models/upscaler_realistic/upscaler.bin"}, ...]。
    目录名 upscaler_<id>，权重固定叫 upscaler.bin——这是 App 拷出来的布局。
    """
    rc, out, _ = sh("shell",
                    "for d in '%s'/models/upscaler_*; do "
                    "[ -f \"$d/upscaler.bin\" ] && echo \"$(basename \"$d\")\"; done"
                    % root(), timeout=30)
    models = []
    for name in (x.strip() for x in out.splitlines() if x.strip()):
        mid = name[len("upscaler_"):] if name.startswith("upscaler_") else name
        models.append({"id": mid,
                       "path": "%s/models/%s/upscaler.bin" % (root(), name)})
    return models


def start_upscaler(host=None, port=None, timeout=90, force=False):
    """拉起纯放大服务并保证 /health。返回 dict(ok, port, pid, models, err, reused)。"""
    h, port = upscaler_endpoint(host, port)
    if not force:
        pid = upscaler_pid()
        if pid and health(h, port):
            return {"ok": True, "host": h, "port": port, "pid": pid,
                    "models": len(upscale_models()), "err": "", "reused": True}
    models = upscale_models()
    if not models:
        return {"ok": False, "host": h, "port": port, "pid": None, "models": 0,
                "err": "手机上没有放大模型（%s/models/upscaler_*/upscaler.bin 不存在）" % root()}
    stop_upscaler()
    lib = native_lib_dir()
    script = "%s/start_upscale_%d.sh" % (root(), int(port))
    log = "%s/upscale_%d.log" % (root(), int(port))
    lines = [
        "#!/system/bin/sh",
        "export LD_LIBRARY_PATH=%s:%s/runtime_libs:/vendor/lib64:/system/lib64"
        % (lib, root()),
        'export ADSP_LIBRARY_PATH="%s/runtime_libs;/vendor/dsp/cdsp;'
        '/vendor/lib/rfsa/adsp;/system/lib/rfsa/adsp;"' % root(),
        'export DSP_LIBRARY_PATH="%s/runtime_libs;/vendor/dsp/cdsp"' % root(),
        'exec "%s/%s" --upscaler_mode --lib_dir "%s/runtime_libs" '
        '--port "%d" --listen_all' % (lib, EXEC_SD, root(), int(port)),
    ]
    try:
        write_device_file(script, "\n".join(lines) + "\n")
    except Exception as e:
        return {"ok": False, "host": h, "port": port, "pid": None, "models": len(models),
                "err": "写放大启动脚本失败：%s" % e}
    sh("shell", "cd '%s' && nohup sh %s > %s 2>&1 &" % (root(), script, log),
       timeout=15)
    deadline = time.time() + timeout
    pid = None
    while time.time() < deadline:
        if health(h, port, timeout=3):
            pid = upscaler_pid()
            if pid:
                break
        time.sleep(0.5)
    if not pid:
        return {"ok": False, "host": h, "port": port, "pid": None, "models": len(models),
                "err": "放大服务没起来：%s" % _tail_path(log, 6)}
    return {"ok": True, "host": h, "port": port, "pid": pid, "models": len(models), "err": ""}


def _tail_path(log_path, n=8):
    rc, out, _ = sh("shell", "tail -n %d '%s' 2>/dev/null" % (int(n), log_path),
                    timeout=30)
    return " / ".join(x.strip() for x in out.splitlines() if x.strip())[-400:]


def endpoint(host=None, port=None):
    """从 FLEET_LOCAL_DREAM_ENGINE 解析 (host, port)。显式 host/port 优先。

    只给 host、不给 port（如 `start(..., host=host, port=None)`）时也必须认
    这个 host，端口才回落环境变量/8082；原先 `if host and port` 会把显式 host
    整个丢掉，错连到环境变量里的旧手机 IP。
    """
    raw = (os.environ.get("FLEET_LOCAL_DREAM_ENGINE") or "").strip()
    env_h, env_p = "", 8082
    if raw:
        if raw.startswith("http://") or raw.startswith("https://"):
            raw = raw.split("://", 1)[1]
        raw = raw.rstrip("/")
        env_h, _, p = raw.partition(":")
        env_p = int(p) if p.isdigit() else 8082
    if not (host or env_h):
        raise RuntimeError(
            "引擎直驱未配置：设 FLEET_LOCAL_DREAM_ENGINE=<手机IP>:<端口>（默认 8082）")
    return (host or env_h), (int(port) if port else env_p)


def enabled():
    return bool((os.environ.get("FLEET_LOCAL_DREAM_ENGINE") or "").strip())


def health(host=None, port=None, timeout=3):
    import urllib.request as u
    h, p = endpoint(host, port)
    try:
        op = u.build_opener(u.ProxyHandler({}))
        with op.open(u.Request("http://%s:%d/health" % (h, p)),
                     timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def wait_health(host=None, port=None, timeout=180):
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        if health(host, port, timeout=3):
            return True
        _t.sleep(0.5)
    return False


def _start_sh(model, width, height, port, type_, extra=None):
    """拼启动脚本。返回 shell 脚本文本。"""
    lib = native_lib_dir()
    r = root()
    ex = "%s/%s" % (lib, exec_for(type_))
    lines = [
        "#!/system/bin/sh",
        # LD_LIBRARY_PATH 必须带 App lib 目录：QNN 五个库是 App 资产，不在系统库路径
        "export LD_LIBRARY_PATH=%s:%s/runtime_libs:/vendor/lib64:/system/lib64"
        % (lib, r),
        # ADSP_LIBRARY_PATH 少了 /vendor/dsp/cdsp 就拿不到 skel → QnnDevice_create 0x36b1
        'export ADSP_LIBRARY_PATH="%s/runtime_libs;/vendor/dsp/cdsp;'
        '/vendor/lib/rfsa/adsp;/system/lib/rfsa/adsp;"' % r,
        'export DSP_LIBRARY_PATH="%s/runtime_libs;/vendor/dsp/cdsp"' % r,
    ]
    cmd = [ex, "--type", type_,
           "--model_dir", "%s/models/%s" % (r, model),
           "--lib_dir", "%s/runtime_libs" % r,
           "--port", str(int(port)), "--listen_all"]
    p = patch_for(model, width, height)
    if p:
        cmd += ["--patch", p]
    if extra:
        cmd += list(extra)
    lines.append("exec " + " ".join('"%s"' % c for c in cmd))
    return "\n".join(lines) + "\n"


def start(model=None, width=512, height=512, port=None, host=None,
          type_="sd15npu", timeout=180, force=False):
    """拉起引擎并保证它在 mouth pi 服务。返回 dict(ok,model,width,height,port,pid,err)。"""
    h, port = endpoint(host, port)
    width, height = int(width), int(height)

    # 热路径：health 是活性的唯一判据（HTTP，便宜，连接被拒是瞬时的）。
    # 原来末尾还串了 _alive(state.pid) —— 那查的是「记录里的 pid 还在不在」，
    # 不是「服务在不在」。health 200 已经证明有进程在监听：再查 pid 纯属多一次
    # adb 往返，而且引擎被重启换了 pid 时会误判成冷启动，白等几十秒重载权重。
    # 先把 health 提到最前：不通就不必读 state（连接拒绝瞬时返回，冷启动不退化）。
    # 热路径从 2 次 adb（read_state + _alive）降到 1 次（read_state）。
    if not force and health(h, port):
        st = read_state(port)
        if (st and st.get("pid") and st.get("type") == type_
                and int(st.get("width") or 0) == width
                and int(st.get("height") or 0) == height
                and (model is None or st.get("model") == model)):
            return {"ok": True, "model": st.get("model"), "width": width,
                    "height": height, "port": port, "pid": st["pid"],
                    "err": "", "reused": True}

    try:
        ms = _ensure_models()
    except Exception as e:
        return {"ok": False, "model": model or "", "port": port,
                "err": "%s: %s" % (type(e).__name__, e)}
    if not ms:
        return {"ok": False, "model": model or "", "port": port,
                "err": "设备上没有模型（%s/models 为空）" % root()}
    model = model or ms[0]
    if model not in ms:
        return {"ok": False, "model": model, "port": port,
                "err": "没有模型 %r；可用：%s" % (model, ", ".join(ms))}
    if (width, height) != (512, 512) and not patch_for(model, width, height):
        sizes = ", ".join("%dx%d" % k for k in sorted(patches(model)))
        return {"ok": False, "model": model, "port": port,
                "err": "%s 没有 %dx%d 的 patch，只有：%s" % (model, width, height, sizes)}

    stop_all()
    script = "%s/start_%d.sh" % (root(), int(port))
    log = "%s/engine_%d.log" % (root(), int(port))
    try:
        write_device_file(script, _start_sh(model, width, height, port, type_))
    except Exception as e:
        return {"ok": False, "model": model, "port": port,
                "err": "写启动脚本失败：%s" % e}

    # adb shell 会因为后台进程持有 stdout 而不返回，超时不代表失败，亲自确认进程
    sh("shell", "cd '%s' && nohup sh %s > %s 2>&1 &" % (root(), script, log),
       timeout=15)

    import time as _t
    deadline = _t.time() + timeout
    pid = None
    # 加载权重的几十秒里只探 HTTP 健康口（便宜）；adb ps 每秒一次太贵，
    # 健康口通了才查一次 pid。失败时补查一次，保住两种错误文案的区分。
    while _t.time() < deadline:
        if health(h, port, timeout=3):
            pids = pid_of_engine(type_)
            if pids:
                pid = pids[0]
                break
        _t.sleep(0.5)
    if not pid:
        if pid_of_engine(type_):
            return {"ok": False, "model": model, "port": port,
                    "err": "进程起来了但 %d 没监听：%s" % (port, tail_log(port, 10))}
        return {"ok": False, "model": model, "port": port,
                "err": "引擎进程没起来：%s" % tail_log(port, 8)}
    _write_state(port, {"model": model, "width": width,
                        "height": height, "port": int(port),
                        "type": type_, "pid": pid, "ts": int(_t.time())})
    return {"ok": True, "model": model, "width": width,
            "height": height, "port": port, "pid": pid, "err": ""}


def tail_log(port, n=8):
    rc, out, _ = sh("shell", "tail -n %d '%s/engine_%d.log' 2>/dev/null"
                    % (int(n), root(), int(port)), timeout=30)
    return " / ".join(x.strip() for x in out.splitlines() if x.strip())[-500:]


def generate(payload=None, host=None, port=None, timeout=300, on_progress=None,
             image=None, denoise_strength=None):
    """发一次 /generate，返回 (bytes, meta)。SSE 流里读 type=complete 那条。

    payload 沿用旧用法（dict）；也给 prompt 字符串简写（自动包成 {"prompt": ...}）；
    image/denoise_strength 可单独传入走 img2img，与帧链同一进程、同一 SSE 格式，
    不破坏文生图路径。
    on_progress(d) 可选：每条 SSE progress 事件回调一次（异常忽略，不打断出图）。
    """
    import base64 as _b
    import json as _j
    import urllib.request as u
    if payload is None:
        payload = {}
    if isinstance(payload, str):
        payload = {"prompt": payload}
    payload = dict(payload)
    if image is not None:
        payload["image"] = image
    if denoise_strength is not None:
        payload["denoise_strength"] = float(denoise_strength)
    h, p = endpoint(host, port)
    op = u.build_opener(u.ProxyHandler({}))
    req = u.Request("http://%s:%d/generate" % (h, p),
                    data=_j.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
    img = None
    meta = {}
    with op.open(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                d = _j.loads(line[5:].strip())
            except ValueError:
                continue
            if d.get("type") == "error":
                raise RuntimeError("引擎出图报错：%s" % (d.get("message") or "未知"))
            if d.get("type") == "progress":
                if on_progress:
                    try:
                        on_progress(d)
                    except Exception:
                        pass
                continue
            if d.get("type") == "complete":
                img = d.get("image")
                meta = d
                break
    if not img:
        raise RuntimeError("引擎没回访图像；最后一条消息：%s"
                           % str(meta)[:200])
    return _b.b64decode(img), {k: v for k, v in meta.items() if k != "image"}


def _selftest():
    """纯逻辑自检（不碰真机、不联网）。"""
    fails = []
    n = [0]

    def chk(name, cond, extra=""):
        n[0] += 1
        print(("  ok   " if cond else "  FAIL ") + name +
              ("" if cond else "   <- %s" % extra))
        if not cond:
            fails.append(name)

    print("== patch 命名规则（抄 BackendService.kt:548） ==")
    real_patches = globals()["patches"]
    old_root = os.environ.get("FLEET_ENGINE_ROOT")
    globals()["patches"] = lambda m: {(768, 768): "768.patch",
                                      (512, 768): "512x768.patch",
                                      (768, 512): "768x512.patch",
                                      (1024, 768): "1024x768.patch"}
    os.environ["FLEET_ENGINE_ROOT"] = "/tmp/ld"
    R = "/tmp/ld"
    try:
        chk("512x512 不需要 patch（unet.bin 本来就是 512 网格）",
            patch_for("m", 512, 512) is None)
        chk("正方形 768 用 768.patch",
            patch_for("m", 768, 768) == R + "/models/m/768.patch",
            str(patch_for("m", 768, 768)))
        chk("长方形 512x768 用 512x768.patch（不能拿 768.patch 顶）",
            patch_for("m", 512, 768) == R + "/models/m/512x768.patch",
            str(patch_for("m", 512, 768)))
        chk("1024x768 用 1024x768.patch",
            patch_for("m", 1024, 768) == R + "/models/m/1024x768.patch")
        chk("没有的分辨率返回 None（避免硬跑出噪声）",
            patch_for("m", 640, 640) is None)
    finally:
        globals()["patches"] = real_patches
        if old_root:
            os.environ["FLEET_ENGINE_ROOT"] = old_root
        else:
            os.environ.pop("FLEET_ENGINE_ROOT", None)

    print("\n== 启动脚本拼装 ==")
    old_root = os.environ.get("FLEET_ENGINE_ROOT")
    old_libdir = globals()["native_lib_dir"]
    os.environ["FLEET_ENGINE_ROOT"] = R
    globals()["native_lib_dir"] = lambda: "/data/app/x/lib/arm64"
    real_pf = globals()["patch_for"]
    try:
        globals()["patch_for"] = lambda m, w, h: (
            None if (int(w) == 512 and int(h) == 512)
            else "%s/models/%s/%dx%d.patch" % (R, m, int(w), int(h)))
        s = _start_sh("absolutereality", 512, 512, 8082, "sd15npu")
        chk("--listen_all 必须有（否则只有手机自身能连）", "--listen_all" in s)
        # 注意：命令行里每个参数都被独立加引号（空格路径安全），所以断言按 token 比
        chk("--port 落进命令行", '"--port" "8082"' in s, s)
        chk("--model_dir 指向拷出来的模型而非 App 私有目录",
            '"--model_dir" "/tmp/ld/models/absolutereality"' in s, s)
        chk("--lib_dir 指向 runtime_libs（QNN 五个库在这）",
            '"--lib_dir" "/tmp/ld/runtime_libs"' in s, s)
        chk("LD_LIBRARY_PATH 含 App lib + runtime_libs + /vendor/lib64",
            "LD_LIBRARY_PATH=/data/app/x/lib/arm64:/tmp/ld/runtime_libs:"
            "/vendor/lib64" in s, s)
        chk("ADSP_LIBRARY_PATH 含 /vendor/dsp/cdsp（少它就是 0x36b1）",
            "/vendor/dsp/cdsp" in s)
        chk("LD_LIBRARY_PATH 也含 runtime_libs（自己抽的 skel 在这）",
            "runtime_libs" in s)
        chk("512x512 不带 --patch", "--patch" not in s)
        chk("用 exec（pid 即引擎自身，好杀干净）", s.count("exec ") == 1)

        s2 = _start_sh("anythingv5", 512, 768, 8082, "sd15npu")
        chk("非 512 自动带 --patch 512x768.patch",
            '"--patch" "/tmp/ld/models/anythingv5/512x768.patch"' in s2, s2)

        s3 = _start_sh("z-image", 512, 512, 8083, "zimage")
        chk("DiT 类型用 libdit_engine.so（不是同一个二进制）",
            EXEC_DIT in s3 and EXEC_SD not in s3)
    finally:
        globals()["patch_for"] = real_pf
        globals()["native_lib_dir"] = old_libdir
        if old_root:
            os.environ["FLEET_ENGINE_ROOT"] = old_root
        else:
            os.environ.pop("FLEET_ENGINE_ROOT", None)

    print("\n== endpoint 解析 ==")
    old_env = os.environ.get("FLEET_LOCAL_DREAM_ENGINE")
    try:
        os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "192.168.1.5:8082"
        chk("host:port 解析", endpoint() == ("192.168.1.5", 8082), str(endpoint()))
        chk("enabled() 为真", enabled() is True)
        os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "http://10.0.0.2"
        chk("裸 host 默认 8082", endpoint() == ("10.0.0.2", 8082), str(endpoint()))
        os.environ.pop("FLEET_LOCAL_DREAM_ENGINE", None)
        chk("没配时 enabled() 为假", enabled() is False)
    finally:
        if old_env is not None:
            os.environ["FLEET_LOCAL_DREAM_ENGINE"] = old_env

    print("\n== start() 热复用 / 冷启动（mock，不碰真机） ==")
    saved = {k: globals()[k] for k in (
        "read_state", "health", "_ensure_models", "stop_all",
        "write_device_file", "sh", "pid_of_engine", "tail_log", "_write_state",
        "native_lib_dir", "patch_for")}
    old_env = os.environ.get("FLEET_LOCAL_DREAM_ENGINE")
    os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "127.0.0.1:8082"
    calls = {"ensure_models": 0, "stop_all": 0, "state_written": 0}
    warm = {"model": "zimage", "width": 512, "height": 512,
            "type": "zimage", "pid": 4242, "port": 8082}
    try:
        globals()["_ensure_models"] = lambda *a, **k: (
            calls.__setitem__("ensure_models", calls["ensure_models"] + 1),
            ["m1"])[1]
        globals()["stop_all"] = lambda *a, **k: (
            calls.__setitem__("stop_all", calls["stop_all"] + 1), [])[1]
        globals()["health"] = lambda *a, **k: True
        globals()["read_state"] = lambda port: dict(warm)
        globals()["native_lib_dir"] = lambda: "/data/app/x/lib/arm64"
        globals()["patch_for"] = lambda m, w, h: (
            None if (int(w), int(h)) == (512, 512)
            else "/tmp/ld/models/%s/%dx%d.patch" % (m, int(w), int(h)))
        globals()["write_device_file"] = lambda *a, **k: None
        globals()["sh"] = lambda *a, **k: (0, "", "")
        globals()["pid_of_engine"] = lambda type_=None: [4242]
        globals()["tail_log"] = lambda port, n=8: "(mock log)"
        globals()["_write_state"] = lambda port, st: calls.__setitem__(
            "state_written", calls["state_written"] + 1)

        r = start("zimage", 512, 512, type_="zimage")
        chk("热复用：状态命中直接返回 reused", r.get("reused") is True and r["ok"], str(r))
        chk("热复用：不跑 _ensure_models（省 adb 往返）",
            calls["ensure_models"] == 0, str(calls))
        chk("热复用：不杀进程", calls["stop_all"] == 0)

        r = start(None, 512, 512, type_="zimage")
        chk("model 未指定：复用在跑模型而非强切目录首个",
            r.get("reused") is True and r["model"] == "zimage", str(r))

        calls.update(ensure_models=0, stop_all=0)
        r = start("zimage", 512, 512, type_="zimage", force=True)
        chk("force=True：跳过复用走冷启动", calls["ensure_models"] == 1, str(calls))

        calls.update(ensure_models=0, stop_all=0)
        r = start("m1", 768, 768, type_="sd15npu")
        chk("分辨率变了：走冷启动", calls["ensure_models"] == 1 and r["ok"], str(r))

        # 第三轮：pid 只是 state 里的记录值，不是活性判据。health 通就复用。
        # 引擎被重启换了 pid 时不再误判成冷启动（省几十秒权重重载 + 一次 adb）。
        calls.update(ensure_models=0, stop_all=0)
        globals()["read_state"] = lambda port: dict(warm, pid=99999)
        r = start("zimage", 512, 512, type_="zimage")
        chk("pid 换了但 health 通：仍复用，不误判冷启动",
            r.get("reused") is True and calls["ensure_models"] == 0, str(r))
        globals()["read_state"] = lambda port: dict(warm)

        # health 是唯一活性判据：state 命中但 health 不通，仍走冷启动。
        calls.update(ensure_models=0, stop_all=0)
        globals()["health"] = lambda *a, **k: False
        r = start("zimage", 512, 512, type_="zimage", timeout=1)
        chk("state 命中但 health 不通：走冷启动（health 是唯一判据）",
            calls["ensure_models"] == 1, str(calls))
        globals()["health"] = lambda *a, **k: True

        calls.update(ensure_models=0, stop_all=0, state_written=0)
        globals()["read_state"] = lambda port: None
        r = start("m1", 512, 512, type_="sd15npu", timeout=5)
        chk("冷启动成功：ok + pid + 落状态",
            r["ok"] and r["pid"] == 4242 and calls["state_written"] == 1, str(r))

        globals()["health"] = lambda *a, **k: False
        globals()["pid_of_engine"] = lambda type_=None: []
        r = start("m1", 512, 512, type_="sd15npu", timeout=1)
        chk("进程没起来：错误文案说「没起来」",
            not r["ok"] and "没起来" in r["err"], str(r))
        globals()["pid_of_engine"] = lambda type_=None: [4242]
        r = start("m1", 512, 512, type_="sd15npu", timeout=1)
        chk("进程在但没监听：错误文案说「没监听」",
            not r["ok"] and "没监听" in r["err"], str(r))
    finally:
        globals().update(saved)
        if old_env is not None:
            os.environ["FLEET_LOCAL_DREAM_ENGINE"] = old_env
        else:
            os.environ.pop("FLEET_LOCAL_DREAM_ENGINE", None)

    print("\n== stop_all / pid_of_engine 批处理（mock sh） ==")
    cmds = []
    saved_sh = globals()["sh"]
    try:
        _PS_ROWS = ("111 libstable_diffusion_core.so --type sd15npu\n"
                    "222 libdit_engine.so --type zimage\n"
                    "333 libstable_diffusion_core.so --upscaler_mode\n")

        def fake_sh(*a, **k):
            cmd = a[1] if len(a) > 1 else ""
            cmds.append(cmd)
            # 真机上过滤发生在 Android shell 侧；mock 必须照语义返回过滤后的行
            if "ps -A" in cmd:
                if "grep -F -- '--upscaler_mode'" in cmd:
                    return 0, "333 libstable_diffusion_core.so --upscaler_mode\n", ""
                if "--upscaler_mode" in cmd and "grep -v" in cmd:
                    return 0, ("111 libstable_diffusion_core.so --type sd15npu\n"
                               "222 libdit_engine.so --type zimage\n"), ""
                return 0, _PS_ROWS, ""
            return 0, "", ""
        globals()["sh"] = fake_sh
        pids = pid_of_engine()
        chk("pid_of_engine：一次 ps 查两种引擎、且排除放大进程",
            pids == [111, 222] and sum("ps -A" in c for c in cmds) == 1, str(cmds))
        chk("pid_of_engine：cmdline 带 --upscaler_mode 的 pid 被滤掉",
            333 not in pids, str(pids))
        cmds.clear()
        killed = stop_all()
        kills = [c for c in cmds if c.startswith("kill")]
        chk("stop_all：多 pid 合并成一次 kill、不碰放大进程",
            killed == [111, 222] and len(kills) == 1 and "333" not in kills[0],
            str(cmds))
        cmds.clear()
        upid = upscaler_pid()
        chk("upscaler_pid：只认 --upscaler_mode 那个", upid == 333, str((upid, cmds)))
    finally:
        globals()["sh"] = saved_sh

    print("\n== 放大服务端点解析（mock env） ==")
    old_up = os.environ.get("FLEET_LOCAL_DREAM_UPSCALE")
    try:
        os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "192.168.1.5:8082"
        os.environ.pop("FLEET_LOCAL_DREAM_UPSCALE", None)
        chk("未配 UPSCALE：同 host、默认 8083",
            upscaler_endpoint() == ("192.168.1.5", 8083), str(upscaler_endpoint()))
        os.environ["FLEET_LOCAL_DREAM_UPSCALE"] = "http://10.0.0.2:9090"
        chk("显式 UPSCALE 带协议+端口",
            upscaler_endpoint() == ("10.0.0.2", 9090), str(upscaler_endpoint()))
    finally:
        if old_up is not None:
            os.environ["FLEET_LOCAL_DREAM_UPSCALE"] = old_up
        else:
            os.environ.pop("FLEET_LOCAL_DREAM_UPSCALE", None)

    print("\n== generate() img2img + on_progress（假 HTTP） ==")
    import base64 as _b
    import json as _j
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen, progress = {}, []
    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.update(_j.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(("event: progress\ndata: %s\n\n"
                              % _j.dumps({"type": "progress", "step": 1})).encode())
            self.wfile.write(("event: complete\ndata: %s\n\n"
                              % _j.dumps({"type": "complete", "image": _b.b64encode(b"PNG").decode(),
                                          "seed": 7})).encode())
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old_env = os.environ.get("FLEET_LOCAL_DREAM_ENGINE")
    os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "127.0.0.1:%d" % srv.server_address[1]
    try:
        raw, meta = generate({"prompt": "a cat"}, image="aGVsbG8=",
                             denoise_strength=0.25, on_progress=progress.append)
        chk("payload 带 image/denoise_strength",
            seen.get("image") == "aGVsbG8=" and seen.get("denoise_strength") == 0.25,
            str(seen))
        chk("on_progress 逐条收到 progress 事件",
            len(progress) == 1 and progress[0].get("step") == 1, str(progress))
        chk("complete 解出 bytes 与 meta", raw == b"PNG" and meta.get("seed") == 7)
    finally:
        srv.shutdown()
        if old_env is not None:
            os.environ["FLEET_LOCAL_DREAM_ENGINE"] = old_env
        else:
            os.environ.pop("FLEET_LOCAL_DREAM_ENGINE", None)

    print("\n%d/%d 通过" % (n[0] - len(fails), n[0]))
    return 0 if not fails else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    if "--models" in sys.argv:
        for m in _ensure_models():
            print(m, " 支持分辨率:", ", ".join(
                "%dx%d" % k for k in sorted(patches(m))) or "512x512")
        raise SystemExit(0)
    if "--start" in sys.argv:
        i = sys.argv.index("--start")
        m = sys.argv[i + 1] if len(sys.argv) > i + 1 else None
        w = int(sys.argv[i + 2]) if len(sys.argv) > i + 2 else 512
        h = int(sys.argv[i + 3]) if len(sys.argv) > i + 3 else 512
        import json as _j
        print(_j.dumps(start(m, w, h), ensure_ascii=False))
        raise SystemExit(0)
    if "--stop" in sys.argv:
        print("killed:", stop_all())
        raise SystemExit(0)
    print(__doc__)
