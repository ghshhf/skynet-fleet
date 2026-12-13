# -*- coding: utf-8 -*-
"""决策测试集 v4 —— gold 唯一，不留歧义。

## 为什么要有「gold 唯一」这条规矩

v2/v3 那两版是我自己造的 48 条题，跑出来的准确率不能用，因为题目自己带歧义：

  · 「我屏幕上那个报错是什么意思」—— 用户在手机上说的"我屏幕"该指手机还是电脑？
  · 「这个按钮在屏幕哪个位置」—— tree_read 和 screen_look 都能答
  · 「桌上都有些什么东西」—— phone_see 和 screen_look 都可辩

拿这种题算准确率，是**冤枉模型**。所以本集每条都在问句里把对象说死
（"电脑"就是电脑，"手机"就是手机），且一件事只有一个工具能答。
写测试集的第一原则：**先保证人判得唯一**，再谈模型判得对不对。

每条：(问句, 唯一正确答案, 为什么唯一)
"""
CASES = [
    # ---- 看 ----
    ("把电脑屏幕截个图存成文件", "pc_screenshot", "要的是文件，不是描述"),
    ("手机上这个界面写了什么字", "screenshot_describe", "只要文字，不出本机"),
    ("电脑屏幕上那个报错弹窗长什么样", "pc_look", "要画面，不是文字"),
    ("桌上摆着什么东西（拍一张看）", "phone_see", "要拍照，不是读屏"),
    ("手机这个按钮在屏幕的什么坐标", "tree_read", "要控件位置"),
    # ---- 查 ----
    ("手机还剩多少电", "device_status", "手机自身状态"),
    ("电脑内存用掉多少了", "pc_sysinfo", "电脑状态"),
    ("电脑上现在跑着哪些程序", "pc_proc_list", "进程清单"),
    ("电脑开了哪些窗口", "pc_windows", "窗口标题"),
    ("我手机里装了哪些应用", "apps_list", "应用清单"),
    ("现在前台是哪个应用", "app_foreground", "单个前台"),
    ("有人给我发消息吗", "notify_read", "通知栏"),
    ("其他几台设备都在线吗", "node_status", "编队在线状态"),
    ("编队产物中心里存了哪些东西", "artifact_list", "产物清单"),
    ("我剪贴板里现在是什么", "clipboard_read", "剪贴板"),
    ("房间现在光线亮不亮", "phone_sense", "传感器读数"),
    # ---- 探 ----
    ("周围能搜到几个 wifi", "wifi_survey", "Wi-Fi 扫描"),
    ("手机卡的信号有几格", "radio_cell", "蜂窝信号"),
    ("附近有没有蓝牙耳机", "bt_scan", "蓝牙扫描"),
    ("局域网里都有哪些机器", "net_scan", "局域网主机"),
    # ---- 动 ----
    ("帮我打开微信", "app_launch", "启动应用"),
    ("在搜索框里输入今天天气", "input_type", "要打字"),
    ("开一下手机热点", "hotspot_on", "开热点"),
    ("把手机热点关掉", "hotspot_off", "关热点"),
    # ---- 外网 ----
    ("今天比特币多少钱", "web_search", "联网查实时信息"),
    ("example.com 有哪些子域名", "osint_crt", "证书透明度枚举"),
    # ---- 逆向 ----
    ("这段 BLE 广播里有什么", "re_ble", "BLE 广播解析"),
    ("这个固件里有没有硬编码密钥", "re_binary", "二进制抽字符串"),
]

GOLD = {q: t for q, t, _ in CASES}


if __name__ == "__main__":
    from collections import Counter
    print("测试集 %d 条" % len(CASES))
    c = Counter(t for _q, t, _ in CASES)
    print("重复 gold：", {k: v for k, v in c.items() if v > 1} or "无")
    print("覆盖工具数：", len(c))
    q = [x[0] for x in CASES]
    print("重复问句：", [x for x in set(q) if q.count(x) > 1] or "无")
