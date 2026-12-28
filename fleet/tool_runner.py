# -*- coding: utf-8 -*-
"""天网 · 渗透工具调用层（工具优先，自研兜底）
====================================================
2026-11-02：先把现成开源工具（ProjectDiscovery 工具链 + ffuf）下载下来用，补齐
自研引擎的短板（nuclei 有几千模板 vs 自研规则引擎十几条）。工具统一落
`G:/DevTools/pentest/bin/*.exe`，模板库在 `G:/DevTools/pentest/nuclei-templates/`。

设计原则：
  · 工具优先：工具装好了就 subprocess 调工具（无窗启动、不弹窗）。
  · 自研兜底：工具不在场时回退 recon_engine（纯 Python，恒在线）。
  · 诚实 check：有工具就报「工具在线」，只有自研就报「自研兜底」，都没有才离线。

授权边界：仅对「已授权范围」目标使用；本层是侦察/测绘，不内置主动利用。
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import locate as _L

PENTEST_HOME = _L.dir_("pentest", hints=("DevTools/pentest",)) or os.path.join(
    os.path.expanduser("~"), "_tools", "pentest"
)
PENTEST_BIN = Path(os.environ.get("FLEET_PENTEST_BIN") or os.path.join(PENTEST_HOME, "bin"))
NUCLEI_TEMPLATES = Path(
    os.environ.get("FLEET_NUCLEI_TEMPLATES") or os.path.join(PENTEST_HOME, "nuclei-templates")
)

# 工具名 -> 能力名（用于 check 报告）
TOOLS = {
    "subfinder": "pentest.subdomain_enum",
    "dnsx": "pentest.dns_resolve",
    "httpx": "pentest.live_probe",
    "naabu": "pentest.port_scan",
    "nuclei": "pentest.vuln_scan",
    "ffuf": "pentest.content_discovery",
}

# 工具联网需走代理的开关（subfinder 很多源被墙；直连快的走直连，按需开）
PROXY = os.environ.get("PENTEST_PROXY", "")  # 形如 http://127.0.0.1:7890


def _hidden_startupinfo():
    """无窗启动三件套：SW_HIDE + CREATE_NO_WINDOW，照搬 netforce 范式，后台不弹窗。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def tool_path(name: str) -> str | None:
    """返回工具 exe 的绝对路径；未安装或名字非法（路径穿越等）返回 None。"""
    name = str(name or "").strip()
    if not _SAFE_NAME.fullmatch(name):
        return None
    base = PENTEST_BIN.resolve()
    p = (base / f"{name}.exe").resolve()
    if p.parent != base:
        return None
    return str(p) if p.is_file() else None


def has_tool(name: str) -> bool:
    return tool_path(name) is not None


def installed() -> dict[str, bool]:
    """全部工具安装状态。"""
    return {t: has_tool(t) for t in TOOLS}


def _kill_tree(p: subprocess.Popen) -> None:
    """超时后杀掉整棵进程树（仅当前拉起的子进程 PID），再兜底 p.kill()。"""
    if p.poll() is None and os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    if p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass
    try:
        p.wait(timeout=10)
    except Exception:
        pass


def run_tool(name: str, args: list[str], timeout: int = 180,
             proxy: bool = False) -> dict:
    """无窗跑一个工具，返回 {ok, returncode, stdout, stderr, err}。

    stdout/stderr 落临时文件而非 PIPE：孙进程继承句柄也不会让读取端死等；
    超时后 taskkill /T 回收整棵子进程树，并保留超时前已产出的输出。
    """
    exe = tool_path(name)
    if not exe:
        return {"ok": False, "err": f"{name} 未安装（缺 {PENTEST_BIN}/{name}.exe）"}
    try:
        tmo = float(timeout)
    except (TypeError, ValueError):
        return {"ok": False, "err": f"非法 timeout：{timeout!r}", "stdout": "", "stderr": ""}
    if tmo <= 0:
        return {"ok": False, "err": f"timeout 必须为正数（{timeout}）", "stdout": "", "stderr": ""}
    full = [exe] + [str(a) for a in args]
    env = dict(os.environ)
    if proxy and PROXY:
        # 各工具的代理参数由调用方显式传入 args，这里只在需要时兜底 http_proxy
        env.setdefault("HTTPS_PROXY", PROXY)
        env.setdefault("HTTP_PROXY", PROXY)
        env.setdefault("https_proxy", PROXY)
        env.setdefault("http_proxy", PROXY)
    out_path = err_path = None
    p = None
    timed_out = False
    err_msg = ""
    try:
        with tempfile.NamedTemporaryFile("w+b", suffix=".out", delete=False) as fo:
            out_path = fo.name
        with tempfile.NamedTemporaryFile("w+b", suffix=".err", delete=False) as fe:
            err_path = fe.name
        with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
            p = subprocess.Popen(
                full, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
                startupinfo=_hidden_startupinfo(), env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                p.wait(timeout=tmo)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_tree(p)
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        if p is not None:
            _kill_tree(p)
    finally:
        out = err = ""
        for path, is_out in ((out_path, True), (err_path, False)):
            if not path:
                continue
            try:
                with open(path, "rb") as f:
                    data = f.read().decode("utf-8", errors="replace")
                if is_out:
                    out = data
                else:
                    err = data
            except Exception:
                pass
            try:
                os.unlink(path)
            except Exception:
                pass
    if err_msg:
        return {"ok": False, "returncode": p.returncode if p else None,
                "stdout": out, "stderr": err, "err": err_msg}
    if timed_out:
        return {"ok": False, "returncode": p.returncode if p else None,
                "err": f"{name} 超时（>{timeout}s）", "stdout": out, "stderr": err}
    return {"ok": p.returncode == 0, "returncode": p.returncode,
            "stdout": out, "stderr": err}


# ---------------------------------------------------------------- 工具封装

def subfinder_enum(domain: str, limit: int = 0) -> dict:
    """subfinder 被动子域枚举。"""
    args = ["-d", domain, "-silent"]
    if limit and limit > 0:
        args += ["-max-time", "120"]
    r = run_tool("subfinder", args, timeout=240, proxy=True)
    subs = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    subs = list(dict.fromkeys(subs))
    if limit and limit > 0:
        subs = subs[:limit]
    r["subdomains"] = subs
    r["count"] = len(subs)
    return r


def dnsx_resolve(domain: str) -> dict:
    """dnsx 解析 A/AAAA/CNAME/MX/NS/TXT。"""
    r = run_tool("dnsx", ["-d", domain, "-a", "-aaaa", "-cname", "-mx", "-ns", "-txt",
                          "-resp", "-silent"], timeout=120, proxy=True)
    r["records"] = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    return r


def httpx_probe(targets: list[str]) -> dict:
    """httpx 存活探测 + 状态码/标题/技术栈（-l 临时清单文件喂目标）。"""
    cleaned = [str(t).strip() for t in (targets or []) if str(t or "").strip()]
    if not cleaned:
        return {"ok": True, "alive": [], "lines": [], "count": 0}
    payload = "\n".join(cleaned)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8", newline="\n") as f:
        f.write(payload)
        tmp = f.name
    try:
        r = run_tool("httpx", ["-l", tmp, "-silent", "-status-code", "-title",
                               "-tech-detect", "-follow-redirects"],
                     timeout=240, proxy=True)
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass
    r["lines"] = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    r["alive"] = r["lines"]
    r["count"] = len(r["lines"])
    return r


def naabu_scan(host: str, ports: str = "") -> dict:
    """naabu 端口扫描。"""
    args = ["-host", host, "-silent"]
    if ports:
        args += ["-p", ports]
    else:
        args += ["-top-ports", "1000"]
    r = run_tool("naabu", args, timeout=300)
    r["ports"] = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    return r


def nuclei_scan(target: str, tags: str = "") -> dict:
    """nuclei 漏洞扫描（需要模板库）。"""
    if not NUCLEI_TEMPLATES.exists():
        return {"ok": False, "err": f"模板库缺失：{NUCLEI_TEMPLATES}"}
    args = ["-u", target, "-silent", "-nc",
            "-t", str(NUCLEI_TEMPLATES)]
    if tags:
        args += ["-tags", tags]
    r = run_tool("nuclei", args, timeout=600, proxy=False)
    r["findings"] = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    return r


def ffuf_fuzz(url: str, wordlist: str, match_codes: str = "",
              threads: int = 40) -> dict:
    """ffuf 目录 fuzz。wordlist 必须是本地字典文件路径。"""
    args = ["-u", url, "-w", wordlist, "-t", str(threads), "-mc",
            match_codes or "200,204,301,302,307,401,403,405,500"]
    r = run_tool("ffuf", args, timeout=300)
    r["lines"] = [ln.strip() for ln in r.get("stdout", "").splitlines() if ln.strip()]
    return r


# ---------------------------------------------------------------- 离线自测

def _selftest() -> int:
    ok = fail = 0

    def check(cond, name):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print(f"    [失败] {name}")

    check(isinstance(PENTEST_BIN, Path), "PENTEST_BIN 路径对象")
    st = installed()
    print(f"    工具安装状态：{st}（未装时由 recon_engine 兜底，不算失败）")
    check(isinstance(st, dict) and set(st) == set(TOOLS), "installed() 返回全部工具布尔状态")
    check(tool_path("../escape") is None and tool_path("a/b") is None, "tool_path 拒绝路径穿越")
    # 离线验证封装参数拼装（不依赖外部工具是否安装）
    orig_run = run_tool
    try:
        calls = []
        def fake_run(name, args, **kw):
            calls.append((name, args))
            return {"ok": True, "returncode": 0, "stdout": "a.com\nb.com\na.com\n", "stderr": ""}
        globals()["run_tool"] = fake_run
        r_sub = subfinder_enum("example.com", limit=1)
        check(r_sub["subdomains"] == ["a.com"] and r_sub["count"] == 1, "subfinder 去重并按正 limit 截断")
        r_sub0 = subfinder_enum("example.com", limit=-1)
        check(len(r_sub0["subdomains"]) == 2, "负 limit 不做反向切片")
        calls.clear()
        r_h0 = httpx_probe([])
        check(r_h0["alive"] == [] and not calls, "httpx 空目标不起子进程")
        r_h1 = httpx_probe(["http://a"])
        check(len(calls) == 1 and "-l" in calls[0][1] and r_h1["alive"] == ["a.com", "b.com", "a.com"], "httpx 单次 -l 调用并返回 alive/lines")
    finally:
        globals()["run_tool"] = orig_run

    # 工具版本探测（有就测，无就跳过）
    for name in TOOLS:
        p = tool_path(name)
        if not p:
            continue
        r = run_tool(name, ["-version"], timeout=30)
        # 有的工具用 -version，有的打印 banner 但 returncode 非 0，也算「能跑」
        ran = r.get("ok") or bool(r.get("stdout")) or bool(r.get("stderr"))
        check(ran, f"{name} 能启动（{p}）")

    print(f"[tool_runner] 自测：{ok} 通过 / {fail} 失败")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
