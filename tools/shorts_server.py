#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""天网刷流服务守护（127.0.0.1:18889 /shorts，固定 token，跨会话常驻，无窗口）。

借鉴 tools/gw_up.py 的两条实测教训：
1. DETACHED_PROCESS 只脱离 shell 没脱离会话，会话收尾时进程可能被连坐杀掉；
   所以支持注册 Windows 计划任务（父进程在 svchost 链上，跨会话存活 + 每 5 分钟自愈）。
2. pythonw 下 sys.stdout/stderr 是 None，任何 print 都会炸 → 启动先重定向到日志文件。

用法：
    python  tools/shorts_server.py                确保活着（没在跑就拉起），打印 URL
    python  tools/shorts_server.py --restart      重启（代码更新后加载新代码）
    python  tools/shorts_server.py --check        只检查不拉起
    python  tools/shorts_server.py --stop         停掉
    python  tools/shorts_server.py --install      注册计划任务并立即拉起（推荐常驻）
    python  tools/shorts_server.py --uninstall    删除计划任务
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PORT = 18889
VAR_DIR = os.path.join(ROOT, "var")
STATE_PATH = os.path.join(VAR_DIR, "shorts_server.json")
LOG = os.path.join(VAR_DIR, "shorts_server.log")
LEGACY_URL_FILE = os.path.join(os.path.splitdrive(ROOT)[0] + os.sep, "Temp", "skynet_shorts_url.txt")
LEGACY_PID_FILE = os.path.join(os.path.splitdrive(ROOT)[0] + os.sep, "Temp", "skynet_shorts_server.pid")
TASK_NAME = "TianWang-shorts-server"

_DETACHED = 0x00000008 | 0x00000200 | subprocess.CREATE_NEW_PROCESS_GROUP  # DETACHED | NO_WINDOW


def _ensure_streams():
    if sys.stdout is None or sys.stderr is None:
        os.makedirs(VAR_DIR, exist_ok=True)
        f = open(LOG, "a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_ensure_streams()


def _pythonw():
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return exe if os.path.exists(exe) else sys.executable


def load_state():
    st = {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            st = json.load(f) or {}
    except Exception:
        st = {}
    if not st.get("token"):
        # 首次沿用之前会话发给主人的 URL token，保证书签不失效
        tok = ""
        try:
            raw = open(LEGACY_URL_FILE, "r", encoding="utf-8").read()
            m = re.search(r"[?&]t=([A-Za-z0-9_\-]+)", raw)
            if m:
                tok = m.group(1)
        except Exception:
            pass
        st["token"] = tok or secrets.token_urlsafe(24)
        st["port"] = PORT
        save_state(st)
    return st


def save_state(st):
    os.makedirs(VAR_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def page_url(port=PORT, token=""):
    return "http://127.0.0.1:%d/shorts?t=%s" % (port, token)


def _write_mirror_files(st):
    url = page_url(st.get("port", PORT), st["token"])
    try:
        with open(LEGACY_URL_FILE, "w", encoding="utf-8") as f:
            f.write(url)
    except Exception:
        pass
    return url


def port_open(port=PORT, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def healthy(port=PORT, token="", timeout=4.0):
    req = urllib.request.Request(
        "http://127.0.0.1:%d/api/health" % port,
        headers={"X-Fleet-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            return bool(d.get("ok", True)) if r.status == 200 else False, d
    except Exception as e:
        return False, {"err": str(e)[:120]}


def _run_text(cmd, timeout=20):
    r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                       creationflags=0x08000000 if os.name == "nt" else 0)  # NO_WINDOW
    raw = (r.stdout or b"") + (r.stderr or b"")
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def find_pids(port=PORT):
    pids = []
    out = _run_text(["netstat", "-ano"])
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" \
                and parts[1].endswith(":%d" % port) and parts[3].upper() == "LISTENING":
            if parts[4].isdigit():
                pids.append(int(parts[4]))
    return sorted(set(pids))


def kill_pids(pids):
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=20,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        except Exception as e:
            print("  结束 %s 失败：%s" % (pid, e))


def task_query():
    out = _run_text(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"])
    return ("找不到" not in out and "ERROR" not in out.upper()), out.strip()[:600]


def task_install(port=PORT, interval_min=5):
    os.makedirs(VAR_DIR, exist_ok=True)
    path = os.path.join(VAR_DIR, TASK_NAME + ".xml")
    user = ((os.environ.get("USERDOMAIN") + "\\") if os.environ.get("USERDOMAIN") else "") \
        + (os.environ.get("USERNAME") or "")
    start = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 60))
    script = os.path.join(ROOT, "tools", "shorts_server.py")
    xml = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>天网刷流服务 127.0.0.1:%d（固定 token，无窗口）</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>%s</UserId></LogonTrigger>
    <TimeTrigger><Repetition><Interval>PT%dM</Interval></Repetition>
      <StartBoundary>%s</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>%s</UserId><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun><ExecutionTimeLimit>PT2M</ExecutionTimeLimit>
    <Priority>7</Priority></Settings>
  <Actions Context="Author"><Exec><Command>%s</Command><Arguments>"%s" --from-task --port %d</Arguments>
    <WorkingDirectory>%s</WorkingDirectory></Exec></Actions>
</Task>
""" % (port, user, interval_min, start, user, _pythonw(), script, port, ROOT)
    with open(path, "w", encoding="utf-16", newline="\r\n") as f:
        f.write(xml)
    out = _run_text(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", path, "/F"])
    ok = "成功" in out or "SUCCESS" in out.upper()
    if ok:
        _run_text(["schtasks", "/Run", "/TN", TASK_NAME])
    return ok, out.strip()[:300]


def task_delete():
    out = _run_text(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    return ("成功" in out or "SUCCESS" in out.upper()), out.strip()[:300]


def spawn(port, token):
    os.makedirs(VAR_DIR, exist_ok=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    f = open(LOG, "a", encoding="utf-8", errors="replace")
    f.write("\n===== 启动于 %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    f.flush()
    try:
        return subprocess.Popen(
            [_pythonw(), "-m", "fleet.agent_server", "--host", "127.0.0.1",
             "--port", str(port), "--token", token],
            cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env=env, creationflags=_DETACHED, close_fds=True)
    finally:
        f.close()


def ensure(port=PORT, token="", wait=25.0, prefer_task=True):
    st = load_state()
    if token:
        st["token"] = token
    st["port"] = port
    save_state(st)
    token = st["token"]

    if port_open(port):
        ok, _info = healthy(port, token)
        if ok:
            _write_mirror_files(st)
            return True, "已在运行（固定 token 未变）", st
        print("  端口 %d 开着但鉴权健康检查不通（旧实例 token 不同或僵尸），杀掉重拉" % port)
        kill_pids(find_pids(port))
        time.sleep(1.5)

    by_task = False
    if os.name == "nt" and prefer_task and task_query()[0]:
        out = _run_text(["schtasks", "/Run", "/TN", TASK_NAME])
        if not ("拒绝" in out or "refused" in out.lower() or "ERROR" in out.upper()):
            by_task = True

    if by_task:
        p = None
        print("  交给计划任务 %s 拉起（跨会话存活）" % TASK_NAME)
    else:
        p = spawn(port, token)
        if p:
            st["pid"] = p.pid
            save_state(st)
            try:
                with open(LEGACY_PID_FILE, "w", encoding="utf-8") as f:
                    f.write(str(p.pid))
            except Exception:
                pass
            print("  已拉起 pid=%s（建议 --install 交计划任务跨会话托管）" % p.pid)

    deadline = time.time() + wait
    while time.time() < deadline:
        if port_open(port):
            ok, info = healthy(port, token)
            if ok:
                _write_mirror_files(st)
                return True, "已就绪", st
        time.sleep(0.6)
    return False, "拉起后 %.0fs 未就绪（见 %s）" % (wait, LOG), st


def main(argv=None):
    ap = argparse.ArgumentParser(description="天网刷流服务守护")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--token", default="", help="指定 token（默认沿用固定 token）")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--from-task", action="store_true")
    a = ap.parse_args(argv)

    if a.uninstall:
        ok, txt = task_delete()
        print(("✅ " if ok else "❌ ") + txt)
        return 0 if ok else 1

    if a.install:
        # 先停掉旧监听进程（避免同 token 的健康检查让 ensure 误判“已在运行”而沿用旧代码）
        old_pids = find_pids(a.port)
        if old_pids:
            kill_pids(old_pids)
            time.sleep(1.5)
        ok, txt = task_install(a.port)
        print(("✅ 计划任务已注册并触发：" if ok else "❌ 注册失败：") + txt)
        if not ok:
            return 1
        st = load_state()
        deadline = time.time() + 25
        while time.time() < deadline:
            if healthy(a.port, st["token"])[0]:
                break
            time.sleep(0.6)
        ok2, msg, st = ensure(a.port, st["token"], prefer_task=False)
        print("URL: " + page_url(a.port, st["token"]))
        return 0 if ok2 else 1

    if a.stop:
        pids = find_pids(a.port)
        if pids:
            kill_pids(pids)
            time.sleep(1.2)
        print("已停：%s" % pids)
        return 0

    if a.restart:
        pids = find_pids(a.port)
        if pids:
            print("停掉旧实例：%s" % pids)
            kill_pids(pids)
            time.sleep(1.5)

    if a.check:
        st = load_state()
        ok, info = healthy(a.port, st["token"]) if port_open(a.port) else (False, {})
        print(("OK " if ok else "DOWN ") + str(info.get("err") or ""))
        print("URL: " + page_url(a.port, st["token"]))
        return 0 if ok else 1

    ok, msg, st = ensure(a.port, a.token, prefer_task=not a.from_task)
    print(("✅ " if ok else "❌ ") + msg)
    print("URL: " + page_url(a.port, st["token"]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
