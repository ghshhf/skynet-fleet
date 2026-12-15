"""stdio MCP client 门禁：读线程不串包 / _start 不重复起进程 / stderr 不阻塞 / id 校验。

为什么要单开一份：`fleet/mcp/client.py` 以前有三个只在真跑时才会发作的问题——
  ① 每次读响应都新起一条线程阻塞在同一个 stdout 上，超时后线程还挂着，
     下一次的响应该它读走 ⇒ 「A 请求的回包喂给 B」；
  ② `_start` 无锁，两个线程同时要工具表就会起两个子进程；
  ③ stderr 管道从不读，子进程写满 4KB 就卡死在启动阶段。
任何一条都表现为「MCP 连上了但偶尔没反应」，极难复现。

本门禁用**假 stdio server**（脚本内生成，零外部依赖）把这些行为钉死：
  · 响应前先推一条通知 ⇒ 必须跳过通知、拿到自己的结果；
  · 回一个错 id ⇒ 必须报错（不许静默错配）；
  · 故意慢回 + 短超时 ⇒ 超时后下一次请求仍要成功（遗留行必须清掉）；
  · 启动时往 stderr 灌 64KB ⇒ 不许把子进程卡死；
  · 4 个线程同时要工具表 ⇒ 只能起 1 个子进程。

跑法：python evals/test_mcp_stdio_client.py
"""
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fleet.mcp.client import StdioMCPClient, MCPError        # noqa: E402

FAIL = []
TMP = tempfile.mkdtemp(prefix="mcp_client_")

FAKE_SERVER = r'''
import json, os, sys, threading, time

pid_file = os.environ.get("FAKE_PID_FILE", "")
if pid_file:
    with open(pid_file, "a", encoding="utf-8") as f:
        f.write(str(os.getpid()) + "\n")

# 64KB：远大于管道缓冲。父进程若不读 stderr，子进程会卡在这一行。
sys.stderr.write("x" * 65536 + "\n")
sys.stderr.flush()

_out_lk = threading.Lock()


def send(obj):
    with _out_lk:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    rid = req.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "serverInfo": {"name": "fake-stdio", "version": "1"}}})
    elif m == "notifications/initialized":
        continue
    elif m == "tools/list":
        # 先推一条服务端通知：客户端必须跳过它而不是拿它当回包。
        send({"jsonrpc": "2.0", "method": "notifications/progress",
              "params": {"n": 1}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "pid", "description": "报进程号",
             "inputSchema": {"type": "object"}},
            {"name": "slow", "description": "慢回",
             "inputSchema": {"type": "object"}},
            {"name": "wrongid", "description": "回错 id",
             "inputSchema": {"type": "object"}},
        ]}})
    elif m == "tools/call":
        name = (req.get("params") or {}).get("name")
        if name == "pid":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": str(os.getpid())}]}})
        elif name == "slow":
            # 延迟回包必须异步：否则串行 stdin 循环会阻塞后续 pid 请求，
            # 门禁就测不到「超时遗留行不许串到下一次」这件事（两边都超时）。
            def _late(rid=rid):
                time.sleep(1.0)
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "slow"}]}})
            threading.Thread(target=_late, daemon=True).start()
        elif name == "wrongid":
            send({"jsonrpc": "2.0", "id": "bogus", "result": {
                "content": [{"type": "text", "text": "错 id"}]}})
        else:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32602, "message": "没有这个工具"}})
'''


def check(cond, msg):
    print(("  [ok] " if cond else "  [X]  ") + msg)
    if not cond:
        FAIL.append(msg)


def _write_server():
    path = os.path.join(TMP, "fake_stdio_server.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(FAKE_SERVER)
    return path


def _pid_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [x for x in f.read().splitlines() if x.strip()]
    except OSError:
        return []


def main():
    server = _write_server()

    print("① 响应前的服务端通知必须被跳过")
    pid_file = os.path.join(TMP, "pid1.txt")
    c = StdioMCPClient("fake", sys.executable, [server],
                       env={"FAKE_PID_FILE": pid_file}, timeout=8.0)
    tools = c.list_tools()
    check([t["name"] for t in tools] == ["pid", "slow", "wrongid"],
          f"tools/list 跳过通知拿到真工具表（{tools}）")
    check(c.server_info().get("serverInfo", {}).get("name") == "fake-stdio",
          "initialize 拿到 serverInfo")
    check(len(_pid_lines(pid_file)) == 1, "只起了 1 个子进程")

    print("② 错 id 必须报错（非通知）")
    try:
        c.call_tool("wrongid")
        check(False, "错 id 居然被当成成功结果")
    except MCPError as e:
        check("回错了 id" in str(e), f"错 id 报错且说清（{e}）")

    print("③ 超时后的遗留行不许串到下一次请求")
    slow_file = os.path.join(TMP, "pid2.txt")
    c2 = StdioMCPClient("fake-slow", sys.executable, [server],
                        env={"FAKE_PID_FILE": slow_file}, timeout=0.4)
    try:
        c2.call_tool("slow")
        check(False, "慢回居然在 0.4s 内成功")
    except MCPError as e:
        check("没有回应" in str(e) or "超时" in str(e), f"慢回超时（{e}）")
    # 旧实现：那条读线程会在 0.6s 后抢走 pid 的回包 ⇒ 这里会超时/错配。
    res = c2.call_tool("pid")
    text = ((res or {}).get("content") or [{}])[0].get("text", "")
    check(text.isdigit(), f"超时之后下一次请求仍成功（pid={text!r}）")

    print("④ stderr 灌 64KB 不许把子进程卡死")
    # 若父进程不读 stderr，initialize 都等不到（子进程卡在写 stderr）。
    check(c.server_info().get("protocolVersion") == "2025-06-18"
          or c.server_info().get("serverInfo", {}).get("name") == "fake-stdio",
          "子进程写满 stderr 之后仍能正常握手")

    print("⑤ 并发请求只起一个子进程")
    pid_file3 = os.path.join(TMP, "pid3.txt")
    c3 = StdioMCPClient("fake-par", sys.executable, [server],
                        env={"FAKE_PID_FILE": pid_file3}, timeout=8.0)
    got = []
    errs = []

    def _work():
        try:
            got.append([t["name"] for t in c3.list_tools()])
        except Exception as e:      # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=_work) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    lines = _pid_lines(pid_file3)
    check(not errs, f"并发请求都成功（errs={errs[:1]}）")
    check(len(lines) == 1, f"并发只起了 1 个子进程（实际 {len(lines)}）")
    check(len(got) == 4 and all(g == ["pid", "slow", "wrongid"] for g in got),
          f"每个线程都拿到完整工具表（{got[:1]}…）")

    for cli in (c, c2, c3):
        cli.close()
    shutil.rmtree(TMP, ignore_errors=True)
    print("test_mcp_stdio_client:", "PASS" if not FAIL else "FAIL (%d 项)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
