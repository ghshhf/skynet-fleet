"""本机端点自适应：给每个写死的地址/端口留一个环境变量覆盖入口。

约定（NAME 大写，如 DECIDER）：
  FLEET_<NAME>_URL    整条 URL 优先
  FLEET_<NAME>_PORT   只改端口

都不设时用默认值——默认值是方便，不是硬约束。这样换机器、换端口、
端口被占用时不必改代码。协议标准端口（ADB 5555 / NAT-PMP 5351 / WoL 9）
属于协议规定值，不走这一层。
"""
import os


def url(name, default):
    """整条 URL 覆盖。"""
    return os.environ.get("FLEET_" + name.upper() + "_URL") or default


def port_num(name, default):
    """只要一个整数端口。"""
    v = os.environ.get("FLEET_" + name.upper() + "_PORT")
    if not v:
        return int(default)
    try:
        return int(v)
    except (TypeError, ValueError):
        return int(default)


def _selftest():
    """离线自测：只动临时环境变量，结束恢复，不碰系统设置。"""
    fails, n = [], 0

    def ck(cond, label):
        nonlocal n
        n += 1
        if not cond:
            fails.append(label)

    keys = [k for k in os.environ if k.startswith("FLEET_ST_")]
    saved = {k: os.environ[k] for k in keys}
    try:
        for k in keys:
            del os.environ[k]
        ck(url("ST_A", "http://127.0.0.1:1") == "http://127.0.0.1:1", "url 默认值")
        ck(port_num("ST_A", 8790) == 8790, "port_num 默认值")

        os.environ["FLEET_ST_A_URL"] = "http://10.0.0.9:7001"
        ck(url("ST_A", "http://127.0.0.1:1") == "http://10.0.0.9:7001", "URL 覆盖")
        del os.environ["FLEET_ST_A_URL"]

        os.environ["FLEET_ST_A_PORT"] = "9998"
        ck(port_num("ST_A", 8790) == 9998, "PORT 覆盖")
        os.environ["FLEET_ST_A_PORT"] = "not-a-number"
        ck(port_num("ST_A", 8790) == 8790, "非法端口回退默认值")
        del os.environ["FLEET_ST_A_PORT"]
    finally:
        for k in [k for k in os.environ if k.startswith("FLEET_ST_")]:
            del os.environ[k]
        os.environ.update(saved)

    print("endpoints 自测 %d/%d 通过" % (n - len(fails), n))
    for f in fails:
        print("  FAIL", f)
    return 1 if fails else 0


if __name__ == "__main__":
    import sys
    sys.exit(_selftest() if "--selftest" in sys.argv else 0)
