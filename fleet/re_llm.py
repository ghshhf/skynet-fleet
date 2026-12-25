# -*- coding: utf-8 -*-
"""逆向工程的 LLM 桥：让「拆解」有人话假设层。

为什么单独一层
--------------
逆向管线是「确定性拆解 + 概率性假设」两段：
  - 拆解（脉冲聚类、AD 结构遍历、strings 分类）是纯计算，答案唯一，不需要模型；
  - 假设（这是什么协议/这是什么设备/这串字符像什么）需要模型读结构化事实再说话。
所以模型只在第二段上场，且**只读事实、不碰决策**——和 webtool.py 那条
「服务端先搜后排，模型只负责读资料+回答」是同一条纪律。

链路：项目自带 `llm.complete()` 免费多端链（pollinations/ovh/llm7 + 本地兜底）。
旧链 `~/.workbuddy/models.json` 的生成方 gateway_pool.py 早已不存在；
`providers.snapshot()` 落盘时会剔除密钥、只保留模型元数据，无法直接当可调用端点用，
因此这里直接走 llm.complete()。全断时报错必须说清是**暂时状态会自己恢复**
（额度按窗口滚动），别写成永久不通。
"""
from . import ai_backends as AB


def _strip_think(txt):
    """剥思考模型漏进正文的 <think>…</think>（与 acquire._strip_think 同规）。"""
    txt = (txt or "").strip()
    while True:
        t = txt.lstrip()
        if t.startswith("</think>"):
            txt = t[len("</think>"):]
            continue
        if t.startswith("<think>"):
            e = txt.find("</think>")
            if e < 0:
                break
            txt = txt[e + len("</think>"):]
            continue
        break
    return txt.strip()


def available():
    """现在有没有可用的 LLM。返回 (ok, 说明)。

    **探活不许自己抛**：它给上层提供的只是「有没有额度」这个事实，
    抛异常会连「确定性拆解可用、只是没有假设层」这个判断一起吞掉。
    """
    try:
        bs = AB.healthy_backends()
    except Exception as e:                 # 防御：任何意外形状都降级成「不可用 + 原因」
        return False, "读免费后端状态出错：%s: %s" % (type(e).__name__, e)
    if bs:
        return True, "%d 个免费后端可用（优先：%s）" % (len(bs), bs[0]["id"])
    return False, ("当前无可用免费后端（可能全在冷却中，按窗口滚动会自己恢复，"
                   "别当成永久不通）")


def ask(prompt, system="", n_try=3):
    """问一句，返回 (text, used_name)。全断抛 RuntimeError（带自愈说明）。"""
    from llm import complete
    tries = max(1, n_try)
    last = ""
    for _ in range(tries):
        try:
            txt, _bk = complete(prompt, system=system)
            txt = _strip_think(txt)
            if txt:
                return txt, "llm.complete"
            last = "空内容"
        except Exception as e:             # noqa: BLE001
            last = "%s: %s" % (type(e).__name__, str(e)[:80])
    ok, why = available()
    raise RuntimeError(
        "LLM 桥这轮没出字（试了 %d 次）。最后：%s。"
        "这多半是额度窗口打满——按窗口滚动会自己恢复，不是永久不通。%s"
        % (tries, last, why))


# ---------------------------------------------------------------- 自测
def _selftest():
    ok = fail = 0

    def chk(cond, what):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  [X] %s" % what)

    # 1) available() 永不抛，且返回 (bool, 非空说明)
    okav, why = available()
    chk(isinstance(okav, bool) and isinstance(why, str) and why,
        "available() 返回 (bool, 非空说明)")

    # 2) 全不可用时的说法要带「会自己恢复」
    orig_hb = AB.healthy_backends
    AB.healthy_backends = lambda: []
    try:
        okav2, why2 = available()
        chk((not okav2) and "自己恢复" in why2, "无可用后端时说明带自愈提示")
    finally:
        AB.healthy_backends = orig_hb

    # 3) ask() 走 llm.complete 并剥 <think>
    import llm
    real_complete = llm.complete
    llm.complete = lambda prompt, model=None, system=None: (
        "<think>先想一下</think>这是假设：NEC 协议。", "mock")
    try:
        txt, used = ask("这像什么协议", system="你是逆向工程师")
        chk(txt == "这是假设：NEC 协议。" and used == "llm.complete",
            "ask() 走 llm.complete 并剥掉 <think> 标签")
    finally:
        llm.complete = real_complete

    # 4) 全断时必须抛带自愈说明的 RuntimeError
    llm.complete = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        try:
            ask("x", n_try=1)
            chk(False, "全断时应抛 RuntimeError")
        except RuntimeError as e:
            chk("自己恢复" in str(e), "全断异常带自愈提示")
    finally:
        llm.complete = real_complete

    print("re_llm 自测：%d 过 %d 挂" % (ok, fail))
    return fail == 0


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        sys.exit(0 if _selftest() else 1)
    ok, why = available()
    print("LLM 桥：%s —— %s" % ("可用" if ok else "不可用", why))
    if ok and len(sys.argv) > 1:
        t, used = ask(" ".join(sys.argv[1:]))
        print("[%s] %s" % (used, t))
