/* ==========================================================================
   设备编队 · Windows 图形版 W1 的前端逻辑。

   设计约束（和后端 server.py 一套纪律）：
     · 纯原生 JS，不引框架、不引 CDN、不装 npm 包。断网可用。
     · **前端不直接调设备**。所有能力动作都 POST /api/call，由后端走
       registry.call —— 闸门在服务端，前端绕不过去。
     · token 只存在内存里。壳用 URL 片段把它带进来（片段不随 HTTP 请求
       发出，不会进日志），读出来立刻存进变量，**不写 localStorage**。
     · 失败要看得见：后端返回的 err 原样显示，不做「友好兜底」把原因吃掉。

   这个文件只管三件事：把后端的 JSON/SSE 变成界面、把界面动作变成请求、
   以及把「为什么没成」讲清楚。
   ========================================================================== */
(function () {
  "use strict";

  /* ------------------------------------------------------------------ 常量 */
  var TOKEN_HEADER = "X-Fleet-Token";
  var TOKEN = "";            // 运行时注入，内存里
  var SESSIONS = [];         // 本地会话列表（真数据：随对话追加）
  var BUSY = false;          // 有请求在飞时禁掉发送
  var VIEW_NOW = "voice";    // 当前视图名（手机端底部导航靠它回到高亮）

  /* ------------------------------------------------------------------ 小工具 */
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }
  function toast(msg, isErr) {
    var t = $("toast");
    t.textContent = msg;
    t.classList.toggle("err", !!isErr);
    t.hidden = false;
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.hidden = true; }, 3600);
  }

  /* ------------------------------------------------------------------ 鉴权 */
  function readTokenFromHash() {
    // 壳注入的形如：#t=<token>&theme=light
    var h = (location.hash || "").replace(/^#/, "");
    var out = { token: "", theme: "" };
    h.split("&").forEach(function (kv) {
      var i = kv.indexOf("=");
      if (i < 0) { return; }
      var k = decodeURIComponent(kv.slice(0, i));
      var v = decodeURIComponent(kv.slice(i + 1));
      if (k === "t") { out.token = v; }
      if (k === "theme") { out.theme = v; }
    });
    return out;
  }

  function requireToken() {
    if (!TOKEN) {
      // 没令牌就直接说清楚为什么，而不是发一个注定 401 的请求。
      toast("缺少访问令牌：请从设备编队启动的窗口里打开本页", true);
      return false;
    }
    return true;
  }

  /* ------------------------------------------------------------------ API */
  function api(path, opts) {
    opts = opts || {};
    var headers = { "X-Fleet-Token": TOKEN };
    if (opts.body) { headers["Content-Type"] = "application/json"; }
    return fetch(path, {
      method: opts.method || "GET",
      headers: headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      cache: "no-store"
    }).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        if (txt) { try { data = JSON.parse(txt); } catch (e) { data = { ok: false, err: "后端返回的不是 JSON：" + txt.slice(0, 200) }; } }
        if (!r.ok) {
          var why = (data && data.err) ? data.err : ("HTTP " + r.status);
          var e = new Error(why);
          e.status = r.status;
          e.data = data;
          throw e;
        }
        return data;
      });
    });
  }

  /* ------------------------------------------------------------------ 主题 */
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    // 手机浏览器的地址栏/状态栏底色跟着主题走：只换页面不换那条栏，
    // 深色主题下顶栏会是白的一条，像没加载完。
    var m = document.getElementById ? document.getElementById("themeColor") : null;
    if (m) { m.setAttribute("content", theme === "dark" ? "#15171a" : "#f7f8fa"); }
  }
  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  /* ------------------------------------------------------------------ 消息流 */
  function scrollBottom() {
    var s = $("stream");
    s.scrollTop = s.scrollHeight;
  }

  function addUserMsg(text) {
    var m = el("div", "msg user");
    m.appendChild(el("div", "bubble", text));
    $("streamIn").appendChild(m);
    scrollBottom();
  }

  function addBotMsg() {
    var m = el("div", "msg bot");
    m.appendChild(el("div", "ava", "F"));
    var body = el("div", "body");
    var who = el("div", "who");
    who.appendChild(el("b", null, personaName()));
    who.appendChild(el("span", "pill", "fleet"));
    body.appendChild(who);
    var txt = el("div", "txt");
    body.appendChild(txt);
    var act = el("div", "actbar");
    act.appendChild(el("i", null, "⧉"));
    act.appendChild(el("i", null, "👍"));
    act.appendChild(el("i", null, "👎"));
    act.appendChild(el("i", null, "↻"));
    body.appendChild(act);
    m.appendChild(body);
    $("streamIn").appendChild(m);
    scrollBottom();
    return { root: m, txt: txt, act: act };
  }

  function personaName() {
    var n = $("personaName").textContent;
    if (!n || n === "读取中…" || n === "无角色卡") { return "设备编队"; }
    return n;
  }

  function renderLines(node, lines) {
    node.textContent = "";
    if (!lines.length) { node.appendChild(el("p", null, "（后端没有吐出内容）")); return; }
    lines.forEach(function (ln) {
      node.appendChild(el("p", null, ln));
    });
  }

  /* ------------------------------------------------------------------ 会话列表 */
  function pushSession(title) {
    var s = { id: "s" + (SESSIONS.length + 1), title: title || "新会话" };
    SESSIONS.unshift(s);
    renderSessions();
    return s;
  }

  function renderSessions() {
    var box = $("sessionList");
    box.textContent = "";
    $("sessCount").textContent = "(" + SESSIONS.length + ")";
    if (!SESSIONS.length) {
      box.appendChild(el("div", "sb-conv", "（还没有会话）"));
      return;
    }
    SESSIONS.forEach(function (s, i) {
      var row = el("div", "sb-conv" + (i === 0 ? " on" : ""));
      row.appendChild(el("span", "dot" + (i === 0 ? "" : " off")));
      row.appendChild(el("span", "txt", s.title));
      row.addEventListener("click", function () {
        Array.prototype.forEach.call(box.children, function (c) { c.classList.remove("on"); });
        row.classList.add("on");
      });
      box.appendChild(row);
    });
  }

  /* ------------------------------------------------------------------ 设备列表 */
  function renderDevices(devices) {
    var box = $("deviceList");
    box.textContent = "";
    $("devCount").textContent = "(" + devices.length + ")";
    if (!devices.length) {
      box.appendChild(el("div", "sb-conv", "（没有可用设备）"));
      return;
    }
    devices.forEach(function (d) {
      var row = el("div", "sb-conv");
      var ok = d.available !== false && d.ok !== false;
      row.appendChild(el("span", "dot" + (ok ? "" : " off")));
      row.appendChild(el("span", "txt", d.name || d.kind || "(未命名)"));
      row.title = d.kind + " · " + (d.via || "");
      box.appendChild(row);
    });
  }

  /* ------------------------------------------------------------------ 能力面板 */
  function renderCaps(payload) {
    var body = $("capBody");
    body.textContent = "";
    ASSET_CACHE.caps = payload.caps || [];
    $("capCount").textContent = String(payload.count);
    var domains = payload.domains || {};
    Object.keys(domains).forEach(function (dom) {
      body.appendChild(el("div", "capdom", dom + " · " + domains[dom].length + " 项"));
      (payload.caps || []).filter(function (c) { return c.domain === dom; })
        .forEach(function (c) {
          var row = el("div", "caprow");
          row.appendChild(el("div", "nm", c.name));
          if (c.title) { row.appendChild(el("div", "tt", c.title)); }
          var tags = el("div", "tags");
          tags.appendChild(el("span", "badge", "approval:" + (c.approval || "?")));
          if (c.side_effect) { tags.appendChild(el("span", "badge se", "副作用")); }
          if (c.destructive) { tags.appendChild(el("span", "badge deny", "破坏性")); }
          if (c.devices && c.devices.length) {
            tags.appendChild(el("span", "badge", c.devices.length + " 个设备"));
          }
          row.appendChild(tags);
          // 「执行」按钮：点它 → POST /api/call → 后端走 registry.call。
          // 副作用/ask 档的能力会在闸门上挂起，等主人在审批弹窗里点确认
          // （前端只是把「点了确认」这个信号回传，判定权在注册表层）。
          var go = el("button", "hbtn go", "执行");
          go.addEventListener("click", function () {
            runCap(c.name, {}, (c.devices && c.devices[0]) || "");
          });
          row.appendChild(go);
          body.appendChild(row);
        });
    });
  }

  /* ==================================================================
     X1 · 专家 / 技能 / 连接器（三 Tab）

     语义（2026-10-21 定，取代旧计划书里「连接器 = 设备」的写法）：
       专家     = 角色卡（chara_card_v3）——人格 + 边界
       技能     = SKILL.md——「怎么做」的方法论，自己不动手
       连接器   = MCP server 清单——**设备也是 MCP**，
                  所以内建设备与外接 MCP server 是同一张表，
                  用 source 字段区分（builtin / external）

     🔴 前端零硬编码：能力名、设备名、技能名、连接器名全部来自后端接口。
     🔴 空状态不许装作有：拉不到就显示原因。
     ================================================================== */

  var ASSET_TAB = "fleet";
  var ASSET_CACHE = { fleet: null, cards: null, skills: null, conns: null, caps: null, audio: null };

  /* ------------------------------------------------------------------ Tab 数量徽标
     🔴 铁律：**前端不写死任何数量**。
     曾经出现的形态是「技能 18」「连接器 12」这种手填字符串 —— 后端加一个能力，
     界面上的数就永远停在旧值，而且没有任何东西会报错（总账 X1 就是这一条）。
     现在每个徽标的唯一来源是它自己那个接口：
       编队 = /api/fleet.devices.total   （后端算好的 total，不在前端重算）
       专家 = /api/cardstore.cards       （本地卡库张数）
       技能 = /api/skills.skills         （vendored + 用户级）
       连接器 = /api/connectors.connectors
       声音 = /api/audio/presets.presets
     拿不到就显示「·」而不是 0：0 会读成「一个都没有」，· 才读得懂「还没读到」。 */
  function _setTn(id, n) {
    var e = $(id);
    if (!e) { return; }
    if (n === null || n === undefined || (typeof n === "number" && isNaN(n))) {
      e.textContent = "";
      e.hidden = true;
    } else {
      e.textContent = String(n);
      e.hidden = false;
    }
  }

  function paintTabCounts() {
    var dev = ASSET_CACHE.fleet && ASSET_CACHE.fleet.devices;
    _setTn("tnFleet", dev ? (dev.total !== undefined ? dev.total : (dev.rows || []).length) : null);
    _setTn("tnCards", ASSET_CACHE.cards ? (ASSET_CACHE.cards.cards || []).length : null);
    _setTn("tnSkills", ASSET_CACHE.skills ? (ASSET_CACHE.skills.skills || []).length : null);
    _setTn("tnConns", ASSET_CACHE.conns ? (ASSET_CACHE.conns.connectors || []).length : null);
    _setTn("tnAudio", ASSET_CACHE.audio ? (ASSET_CACHE.audio.presets || []).length : null);
  }

  // 启动时把五个来源各拉一次，只为把徽标点亮（不点 Tab 也看得到规模）。
  // 只填空值，不覆盖已加载的缓存——避免把用户刚刷新的结果又盖回旧数据。
  function refreshTabCounts() {
    var jobs = [];
    // 谁先回来谁先亮：/api/fleet 在真机上要 7 秒（编队总览要扫设备），
    // 若等 Promise.all 再画，卡/技能/连接器/声音四个徽标会被它一起拖住。
    function grab(key, promise) {
      jobs.push(promise.then(function (d) {
        ASSET_CACHE[key] = d;
        paintTabCounts();
      }).catch(function () { /* 单源失败不连坐：其余徽标照常亮 */ }));
    }
    if (!ASSET_CACHE.fleet) { grab("fleet", api("/api/fleet")); }
    if (!ASSET_CACHE.cards) { grab("cards", api("/api/cardstore")); }
    if (!ASSET_CACHE.skills) { grab("skills", api("/api/skills")); }
    if (!ASSET_CACHE.conns) { grab("conns", api("/api/connectors")); }
    if (!ASSET_CACHE.audio) { grab("audio", api("/api/audio/presets")); }
    if (!jobs.length) { paintTabCounts(); return Promise.resolve(); }
    return Promise.all(jobs).then(paintTabCounts);
  }

  function setAssetTab(tab) {
    ASSET_TAB = tab;
    Array.prototype.forEach.call(document.querySelectorAll("#tabBar .tab"), function (b) {
      var on = b.getAttribute("data-tab") === tab;
      b.classList.toggle("on", on);
      // aria-selected 必须跟 .on 同步：只有 class 变了而 ARIA 没变，
      // 屏幕阅读器会一直念「第一个 tab 选中着」——视觉换了、语义没换。
      b.setAttribute("aria-selected", on ? "true" : "false");
      // 手机上的 tab 条是横向滚动的，记住的页签可能在屏幕外；切回资产页时
      // 只把高亮画在屏幕外，看起来就像「没选中」。滚到能看见为止。
      if (on && typeof b.scrollIntoView === "function") {
        try { b.scrollIntoView({ block: "nearest", inline: "nearest" }); } catch (e) { /* 老壳不支持参数就跳过 */ }
      }
    });
    loadAssetTab(tab);
  }

  // 页签渲染代号：**只认最后一次加载**，迟到的旧响应一律丢弃。
  // 为什么要它（2026-10-23 装上 playwright 后活线门禁第一次真跑就踩到）：
  // loadAssetTab 只是把 #tabBody 清空重画，在途的上一页请求并不会取消。
  // 于是「点技能页」之后，先前那个更慢的 /api/fleet 响应晚一步回来，
  // 照样往同一个 #tabBody 里画设备面板 —— 表现为
  // 「页签高亮在技能、内容却是设备面板」，或者技能页刚画好又被盖掉。
  // 这不是加载慢，是渲染写错了对象：每单渲染都得先问自己还算不算数。
  var ASSET_SEQ = 0;

  function loadAssetTab(tab) {
    var body = $("tabBody");
    var my = ++ASSET_SEQ;
    function stale() { return my !== ASSET_SEQ; }
    body.textContent = "";
    body.appendChild(el("div", "empty", "读取中…"));

    if (tab === "fleet") {
      // 两个端点并行：总览 + 配对。配对读不到不许拖垮总览——
      // 总览是「现在什么状态」，配对是「怎么让新设备进来」，两件事。
      var pPair = api("/api/pair/devices").catch(function (e) {
        return { ok: false, err: e.message, devices: [] };
      });
      Promise.all([api("/api/fleet"), pPair]).then(function (rs) {
        if (stale()) { return; }
        ASSET_CACHE.fleet = rs[0];
        ASSET_CACHE.pair = rs[1];
        renderFleetTab(rs[0]);
        renderPairBlock(rs[1]);
        paintTabCounts();
      }).catch(function (e) {
        if (stale()) { return; }
        renderTabErr(body, "读不到编队总览：" + e.message);
      });
      return;
    }
    if (tab === "cards") {
      api("/api/cardstore").then(function (d) {
        if (stale()) { return; }
        ASSET_CACHE.cards = d;
        renderCardsTab(d);
        paintTabCounts();
      }).catch(function (e) {
        if (stale()) { return; }
        renderTabErr(body, "读不到角色卡：" + e.message);
      });
      return;
    }
    if (tab === "skills") {
      // 两个端点并行：/api/skills 是 vendored+用户级（只读清单），
      // /api/skills/evolved 是自写技能（带动作）。后者失败不拖垮前者——
      // 自写区单独显示原因，上面两区照常出（空状态不许装作有，但也不许
      // 一个区读不到就整页白屏）。
      var pEvolved = api("/api/skills/evolved").catch(function (e) {
        return { ok: false, error: e.message, skills: [] };
      });
      Promise.all([api("/api/skills"), pEvolved]).then(function (rs) {
        if (stale()) { return; }
        ASSET_CACHE.skills = rs[0];
        ASSET_CACHE.evolved = rs[1];
        renderSkillsTab(rs[0], rs[1]);
        paintTabCounts();
      }).catch(function (e) {
        if (stale()) { return; }
        renderTabErr(body, "读不到技能清单：" + e.message);
      });
      return;
    }
    if (tab === "audio") {
      api("/api/audio/presets").then(function (d) {
        if (stale()) { return; }
        ASSET_CACHE.audio = d;
        renderAudioTab(d);
        paintTabCounts();
      }).catch(function (e) {
        if (stale()) { return; }
        renderTabErr(body, "读不到音频预设：" + e.message);
      });
      return;
    }
    if (tab === "doctor") {
      loadDoctorTab(false);
      return;
    }
    api("/api/connectors").then(function (d) {
      if (stale()) { return; }
      ASSET_CACHE.conns = d;
      renderConnsTab(d);
      paintTabCounts();
    }).catch(function (e) {
      if (stale()) { return; }
      renderTabErr(body, "读不到连接器清单：" + e.message);
    });
  }

  /* ==================================================================
     X2 · 编队总览

     一句话：把「谁在线 / 有没有活 / 活干成没干成」摊在一屏上，
     不用挨个接口点进去拼。

     口径跟后端保持一致，前端**不重算**：
       · 「成功率」分母是 done + failed，**取消不算失败**——主人主动取消
         不是系统出错，算进去只会天天假红。
       · 一个作业都没跑过时显示「未知」而不是 0%：0% 读起来像「全挂了」，
         真相是「还没数据」，这两件事不能糊在一起。
       · 网关那几条显示的是**上次探测的缓存**，不是此刻的实时结果；
         额度会自己刷新，所以写「等刷新」而不是「不可用」。
     ================================================================== */
  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1073741824) { return (n / 1073741824).toFixed(1) + " GB"; }
    if (n >= 1048576) { return (n / 1048576).toFixed(1) + " MB"; }
    if (n >= 1024) { return (n / 1024).toFixed(0) + " KB"; }
    return n + " B";
  }

  function fmtAgo(ts) {
    if (!ts) { return ""; }
    var s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (s < 60) { return s + " 秒前"; }
    if (s < 3600) { return Math.round(s / 60) + " 分钟前"; }
    if (s < 86400) { return Math.round(s / 3600) + " 小时前"; }
    return Math.round(s / 86400) + " 天前";
  }

  /* ------------------------------------------------------------------ 配对
     主人提的真问题：令牌每次启动都变，手机天天要重抄。
     所以这里不是"再显示一个令牌"，而是"把一次配对变成长期关系"：
     6 位码 → 手机拿去换成设备凭据 → 之后永久有效，电脑重启也不用再配。
     码只显示在这块屏上（屏幕上肉眼抄），HTTP 里没有任何接口吐它。
  */
  function renderPairBlock(p) {
    var body = $("tabBody");
    var sec = el("div", "dp-sec");
    sec.appendChild(el("div", "dp-sech", "配对 · 新设备"));

    if (!p || !p.ok) {
      sec.appendChild(el("div", "dpnote",
        "读不到配对状态：" + ((p && p.err) || "未知原因")));
      body.appendChild(sec);
      return;
    }

    var code = p.code || "";
    var st = p.code_state || {};
    var row = el("div", "pair-row");

    var codeBox = el("div", "pair-code" + (code ? "" : " off"));
    codeBox.textContent = code ? code.slice(0, 3) + " " + code.slice(3) : "······";
    row.appendChild(codeBox);

    var meta = el("div", "pair-meta");
    if (code) {
      var left = Math.max(0, Math.round(st.expires_in || 0));
      meta.appendChild(el("div", "pair-t",
        "还有 " + Math.floor(left / 60) + " 分 " + (left % 60) + " 秒过期"));
      meta.appendChild(el("div", "pair-s", "手机：天网 → 设置 → 配对，输这 6 位"));
    } else if ((st.locked_for || 0) > 0) {
      meta.appendChild(el("div", "pair-t warn",
        "已锁定 " + Math.round(st.locked_for) + " 秒（试错太多）"));
      meta.appendChild(el("div", "pair-s", "重新生成一枚即可解锁"));
    } else {
      meta.appendChild(el("div", "pair-t", "现在没有可用的码"));
      meta.appendChild(el("div", "pair-s", "点右边「生成」"));
    }
    row.appendChild(meta);

    var btn = el("button", "hbtn", code ? "换一枚" : "生成");
    btn.onclick = function () {
      btn.disabled = true;
      api("/api/pair/code", { method: "POST", body: {} })
        .then(loadAssetTab.bind(null, "fleet"))
        .catch(function (e) { alert("生成失败：" + e.message); btn.disabled = false; });
    };
    row.appendChild(btn);
    sec.appendChild(row);

    sec.appendChild(el("div", "dpnote",
      "配对一次就好：手机拿到的是长期设备凭据（存在电脑的 ~/.fleet/devices.json），"
      + "电脑重启也不会失效，以后不用再输码。"));

    var devs = p.devices || [];
    sec.appendChild(el("div", "dp-sech", "已配对设备 · " + devs.length));
    if (!devs.length) {
      sec.appendChild(el("div", "empty", "还没有设备配过对"));
    }
    devs.forEach(function (d) {
      var dr = el("div", "drow");
      dr.appendChild(el("span", "dot-ok"));
      dr.appendChild(el("span", "grow",
        (d.name || "未命名") + (d.platform ? " · " + d.platform : "")
        + " · " + (d.secret_head || "")));
      dr.appendChild(el("span", "badge",
        d.last_seen ? "上次 " + fmtAgo(d.last_seen) : "—"));
      var rv = el("button", "hbtn", "撤销");
      rv.onclick = function () {
        if (!confirm("撤销「" + (d.name || d.id) + "」？它下次请求就会被拒。")) { return; }
        api("/api/pair/devices/revoke", { method: "POST", body: { device_id: d.id } })
          .then(loadAssetTab.bind(null, "fleet"))
          .catch(function (e) { alert("撤销失败：" + e.message); });
      };
      dr.appendChild(rv);
      sec.appendChild(dr);
    });
    body.appendChild(sec);
  }

  function renderFleetTab(d) {
    var body = $("tabBody");
    body.textContent = "";
    if (!d || !d.ok) { renderTabErr(body, (d && d.err) || "后端没给编队数据"); return; }

    var dev = d.devices || { total: 0, online: 0, offline: 0, rows: [] };
    var jobs = d.jobs || {};
    var art = d.artifacts || {};
    var phone = d.phone || {};

    /* ---- 四格指标 ---- */
    var grid = el("div", "fl-grid");
    function kpi(label, value, sub, tone) {
      var c = el("div", "fl-kpi" + (tone ? " " + tone : ""));
      c.appendChild(el("div", "fl-k", label));
      c.appendChild(el("div", "fl-v", String(value)));
      c.appendChild(el("div", "fl-s", sub || ""));
      grid.appendChild(c);
    }
    kpi("设备在线", dev.online + " / " + dev.total,
        dev.offline ? dev.offline + " 台不可用" : "全部可用",
        dev.offline ? "warn" : "good");
    var pending = (jobs.running || 0) + (jobs.queued || 0);
    kpi("在跑 / 排队", (jobs.running || 0) + " / " + (jobs.queued || 0),
        pending ? "共 " + pending + " 个活没结" : "手上没活",
        jobs.stale ? "warn" : "");
    kpi("作业成功率",
        jobs.success_rate === null || jobs.success_rate === undefined
          ? "未知" : Math.round(jobs.success_rate * 100) + "%",
        (jobs.success_rate === null || jobs.success_rate === undefined)
          ? "还没跑过作业" : "成 " + jobs.done + " · 败 " + jobs.failed,
        (jobs.success_rate !== null && jobs.success_rate !== undefined
         && jobs.success_rate < 0.5) ? "bad" : "");
    kpi("产物", art.count || 0,
        fmtBytes(art.bytes) + (art.kinds && Object.keys(art.kinds).length
          ? " · " + Object.keys(art.kinds).join("/") : ""), "");
    body.appendChild(grid);

    /* ---- 手机 ---- */
    var ph = el("div", "dp-sec");
    ph.appendChild(el("div", "dp-sech", "手机"));
    var phRow = el("div", "drow");
    phRow.appendChild(el("span", phone.available ? "dot-ok" : "dot-off"));
    phRow.appendChild(el("span", "grow",
      phone.available
        ? (phone.device || "") + " · " + (phone.brief || "")
        : (phone.note || "没有手机类设备")));
    ph.appendChild(phRow);
    (phone.anomalies || []).forEach(function (a) {
      ph.appendChild(el("div", "dpnote", "⚠ " + a));
    });
    body.appendChild(ph);

    /* ---- 网关：一律显示「上次探测」，并说清额度会自己刷新 ---- */
    if (d.gateways) {
      var gw = el("div", "dp-sec");
      gw.appendChild(el("div", "dp-sech", "本机免费网关（缓存 · 额度会自己刷新）"));
      Object.keys(d.gateways).forEach(function (name) {
        var g = d.gateways[name] || {};
        var row = el("div", "drow");
        row.appendChild(el("span", g.live ? "dot-ok" : "dot-bad"));
        var txt = name + " · 活 " + (g.live || 0) + "/" + (g.total || 0);
        if (g.quota_waiting) {
          txt += " · " + g.quota_waiting + " 条等额度刷新";
          if (g.next_reprobe_in !== null && g.next_reprobe_in !== undefined) {
            txt += "（最快 " + g.next_reprobe_in + "s 后自动重探）";
          }
        }
        if (g.probed_at) { txt += " · 上次探测 " + fmtAgo(g.probed_at); }
        row.appendChild(el("span", "grow", txt));
        gw.appendChild(row);
      });
      body.appendChild(gw);
    }

    /* ---- 提示：出问题的地方必须能一眼看到 ---- */
    (d.notes || []).forEach(function (n) {
      body.appendChild(el("div", "dpnote", "⚠ " + n));
    });

    /* ---- 设备表：离线的排前面（有问题的先看见） ---- */
    var dv = el("div", "dp-sec");
    dv.appendChild(el("div", "dp-sech", "设备 · " + dev.total + " 台"));
    (dev.rows || []).forEach(function (r) {
      var row = el("div", "drow");
      row.appendChild(el("span", r.ok ? "dot-ok" : "dot-off"));
      row.appendChild(el("span", "grow", r.name));
      var tags = el("span", "tags");
      tags.appendChild(el("span", "badge", r.caps + " 项"));
      if (!r.ok && r.reason) {
        var b = el("span", "badge deny", r.reason.slice(0, 28));
        tags.appendChild(b);
      }
      row.appendChild(tags);
      dv.appendChild(row);
    });
    if (!(dev.rows || []).length) { dv.appendChild(el("div", "empty", "注册表里一台设备都没有")); }
    body.appendChild(dv);

    /* ---- 最近作业 ---- */
    var jb = el("div", "dp-sec");
    jb.appendChild(el("div", "dp-sech", "最近作业"));
    var recent = jobs.recent || [];
    if (!recent.length) {
      jb.appendChild(el("div", "empty", "还没提交过作业"));
    } else {
      recent.forEach(function (j) {
        var row = el("div", "drow");
        row.appendChild(el("span", j.state === "done" ? "dot-ok"
          : (j.state === "failed" ? "dot-bad" : "dot-off")));
        row.appendChild(el("span", "grow",
          j.cap + " · " + j.id + (j.node ? " @" + j.node : "")));
        var t = el("span", "tags");
        t.appendChild(el("span", "badge", j.state));
        if (j.attempts > 1) { t.appendChild(el("span", "badge", "试 " + j.attempts + "/" + j.max_attempts)); }
        if (j.artifacts) { t.appendChild(el("span", "badge", j.artifacts + " 产物")); }
        if (j.stale) { t.appendChild(el("span", "badge deny", "租约过期")); }
        row.appendChild(t);
        jb.appendChild(row);
        if (j.err) { jb.appendChild(el("div", "dpnote", j.id + "：" + j.err)); }
      });
    }
    body.appendChild(jb);
  }

  // ---- 体检面板（doctor）：依赖 / 网关 / 能力可用率，缺什么直接给按钮 ----
  // 浅扫（本地毫秒级）与深扫（探网关，1-2s）分开：打开面板不该卡在「体检中」。
  var DOC_SEQ = 0;
  function loadDoctorTab(deep) {
    var body = $("tabBody");
    var my = ++DOC_SEQ;
    body.textContent = "";
    body.appendChild(el("div", "empty",
      deep ? "深度体检中（探网关，约 1-2 秒）…" : "体检中…"));
    api("/api/doctor" + (deep ? "?deep=1" : "")).then(function (rep) {
      if (my !== DOC_SEQ) { return; }
      renderDoctor(body, rep, deep);
    }).catch(function (e) {
      if (my !== DOC_SEQ) { return; }
      renderTabErr(body, "体检失败：" + e.message);
    });
  }

  function renderDoctor(body, rep, deep) {
    var h = rep.health || {};
    var pips = rep.miss_pips || [];
    var exes = rep.miss_exes || [];
    var repos = rep.miss_repos || [];
    var fails = (rep.caps || []).filter(function (r) { return r.status === "fail"; });
    body.textContent = "";

    // 结论条：红黄绿 + 可用率 +（深扫时）网关
    var head = el("div", "doc-head");
    var v = h.verdict || "warn";
    head.appendChild(el("span", "badge " + (v === "ok" ? "ok" : (v === "fail" ? "deny" : "se")),
      v === "ok" ? "健康" : (v === "fail" ? "有问题" : "注意")));
    head.appendChild(el("span", "doc-line",
      "能力可用 " + (h.caps_usable_pct || 0) + "%（" + ((h.caps_ok || 0) + (h.caps_na || 0))
      + "/" + (h.caps_total || 0) + "）"));
    if (h.gateways && h.gateways.alive !== undefined) {
      head.appendChild(el("span", "doc-line",
        "网关 " + h.gateways.alive + "/" + h.gateways.total + " 活 · "
        + (h.gateways.models || 0) + " 模型"));
    }
    var bDeep = el("button", "hbtn", deep ? "重新浅扫" : "深度体检");
    bDeep.onclick = function () { loadDoctorTab(!deep); };
    head.appendChild(bDeep);
    body.appendChild(head);

    // 缺的 pip：一键装（后端只装白名单 pip，绝不碰 exe/repo）
    if (pips.length) {
      var sec = el("div", "doc-sec");
      sec.appendChild(el("div", "doc-sec-t", "缺的 pip 包（可一键装）"));
      var row = el("div", "doc-pips");
      pips.forEach(function (c) { row.appendChild(el("span", "badge se", c)); });
      var bFix = el("button", "hbtn", "一键装");
      bFix.onclick = function () {
        bFix.disabled = true;
        bFix.textContent = "安装中…";
        api("/api/doctor/fix", { method: "POST" }).then(function (d) {
          var ok = d.returncode === 0;
          toast(ok ? "装好了，重新体检" : ("安装返回码 " + d.returncode), !ok);
          loadDoctorTab(deep);
        }).catch(function (e) {
          toast("安装失败：" + e.message, true);
          bFix.disabled = false;
          bFix.textContent = "一键装";
        });
      };
      row.appendChild(bFix);
      sec.appendChild(row);
      body.appendChild(sec);
    }

    // 缺的 exe / repo：只给命令，不自动下（不乱下二进制）
    function cmdSec(title, items) {
      if (!items.length) { return; }
      var s = el("div", "doc-sec");
      s.appendChild(el("div", "doc-sec-t", title));
      items.forEach(function (d) {
        var r = el("div", "doc-row");
        r.appendChild(el("span", "doc-name", d.name));
        r.appendChild(el("span", "doc-fix", d.fix || ""));
        s.appendChild(r);
      });
      body.appendChild(s);
    }
    cmdSec("缺的外部程序（手动装，不自动下）", exes);
    cmdSec("缺的仓库（设环境变量 / 克隆）", repos);

    // 不可用的能力：名字 + 缺什么
    if (fails.length) {
      var s2 = el("div", "doc-sec");
      s2.appendChild(el("div", "doc-sec-t", "不可用的能力（" + fails.length + " 项）"));
      fails.forEach(function (r) {
        var line = el("div", "doc-row");
        line.appendChild(el("span", "badge deny", "✗"));
        line.appendChild(el("span", "doc-name", r.name));
        line.appendChild(el("span", "doc-fix",
          (r.missing || []).map(function (m) { return m.name; }).join("、")));
        s2.appendChild(line);
      });
      body.appendChild(s2);
    }

    if (!pips.length && !exes.length && !repos.length && !fails.length) {
      body.appendChild(el("div", "empty", "环境齐全，没有要装的。"));
    }
  }

  function renderTabErr(body, why) {    body.textContent = "";
    body.appendChild(el("div", "why", why));
  }

  /* ---------------- 专家（角色卡） ----------------
     两段：
       ① 我的卡库 —— cards/ 下已有的卡，**可以随时切换**（切 = 她是谁变了）
       ② 卡库商店 —— 联网搜卡、下载入库（写卡 = 副作用 ⇒ 会过审批闸门）

     🔴 切换不走 /api/call：切卡是**主人自己的决定**，不是「能力调用」，
        不该弹审批框。后端 /api/card/use 也不绕闸门（它改的是 active.json，
        不是外部世界）。但**下载会改 cards/ 目录**，那是往磁盘写东西 ⇒ 走闸门。
  */

  function renderCardsTab(d) {
    var body = $("tabBody");
    body.textContent = "";
    var cards = d.cards || [];

    body.appendChild(el("div", "sec", "我的卡库 · " + cards.length + " 张"));
    if (!cards.length) {
      body.appendChild(el("div", "empty",
        "还没有角色卡。往下从商店下几张，或把卡文件放进 cards/ 目录。"));
    } else {
      var wall = el("div", "wall");
      cards.forEach(function (c) {
        var card = el("div", "card");
        var top = el("div", "ctop");
        top.appendChild(el("span", c.ok ? "dot-ok" : "dot-bad"));
        top.appendChild(el("div", "cname", c.name || c.file));
        if (c.spec) { top.appendChild(el("span", "badge-role", c.spec)); }
        card.appendChild(top);
        if (c.ok) {
          card.appendChild(el("div", "cdesc", "角色卡 " + c.file + "（" + c.spec + " 格式）"));
        } else {
          card.appendChild(el("div", "creason err", c.error || "这张卡读不出来"));
        }
        var meta = el("div", "cmeta");
        meta.appendChild(el("span", "", c.file));
        if (c.ok) {
          var use = el("button", "hbtn go", "切换到这张");
          use.addEventListener("click", function () { useCard(c.file, c.name || c.file); });
          meta.appendChild(use);
        }
        card.appendChild(meta);
        wall.appendChild(card);
      });
      body.appendChild(wall);
    }

    body.appendChild(el("div", "sec", "卡库商店 · 联网搜与下载"));
    body.appendChild(renderStorePanel(d));
  }

  /* 切换角色卡：这是主人自己的决定，不走审批。 */
  function useCard(file, name) {
    if (!requireToken()) { return; }
    api("/api/card/use", { method: "POST", body: { file: file } })
      .then(function (r) {
        if (!r.ok) { toast("切卡失败：" + (r.err || "不知道原因"), true); return; }
        toast("已切到「" + (name || file) + "」");
        ASSET_CACHE.cards = null;
        loadAssetTab("cards");
        if (typeof refreshPersona === "function") { refreshPersona(); }
      })
      .catch(function (e) { toast("切卡失败：" + e.message, true); });
  }

  /* ---------------- 卡库商店面板 ---------------- */

  var STORE_STATE = { source: "aicc", query: "", items: [], total: 0, busy: false };

  function renderStorePanel(d) {
    var box = el("div", "store");

    // ---- 源选择 + 搜索框 ----
    var bar = el("div", "storebar");
    var srcs = d.sources || [];
    if (srcs.length) {
      var sel = el("select", "storesel");
      srcs.forEach(function (s) {
        var o = el("option", "", s.name + (s.note ? "　（" + s.note + "）" : ""));
        o.value = s.id;
        if (s.id === STORE_STATE.source) { o.selected = true; }
        sel.appendChild(o);
      });
      sel.addEventListener("change", function () {
        STORE_STATE.source = sel.value;
        STORE_STATE.query = "";
        doStoreSearch("");
      });
      bar.appendChild(sel);
    } else {
      bar.appendChild(el("div", "why", "没有可用的卡源（注册表里 card.sources 没答上来）"));
    }

    var inp = el("input", "storeinput");
    inp.type = "search";
    inp.placeholder = "搜卡（标题 / 作者 / 标签）· 回车搜索";
    inp.value = STORE_STATE.query;
    inp.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") { doStoreSearch(inp.value); }
    });
    bar.appendChild(inp);
    var go = el("button", "hbtn go", "搜索");
    go.addEventListener("click", function () { doStoreSearch(inp.value); });
    bar.appendChild(go);
    box.appendChild(bar);

    // ---- 投递口（手动下载的卡）----
    var inbox = el("div", "storeinbox");
    inbox.appendChild(el("span", "", "手动下载的卡放这里 → " + (d.inbox || "(未指定)")));
    var ing = el("button", "hbtn go", "体检并入库");
    ing.addEventListener("click", doIngest);
    inbox.appendChild(ing);
    box.appendChild(inbox);

    // ---- 结果区 ----
    var res = el("div", "storeres");
    if (STORE_STATE.busy) {
      res.appendChild(el("div", "why", "正在搜…"));
    } else if (STORE_STATE.items.length) {
      res.appendChild(el("div", "why", "共 " + STORE_STATE.total + " 张，显示 "
        + STORE_STATE.items.length + " 张"));
      var wall = el("div", "wall");
      STORE_STATE.items.forEach(function (it) {
        wall.appendChild(storeItem(it));
      });
      res.appendChild(wall);
    } else {
      res.appendChild(el("div", "empty",
        "搜点什么吧。上面输入关键词回车，或直接点「搜索」看全部。"));
    }
    box.appendChild(res);
    return box;
  }

  function storeItem(it) {
    var card = el("div", "card");
    var top = el("div", "ctop");
    top.appendChild(el("span", "dot-off"));
    top.appendChild(el("div", "cname", it.title || "(无名)"));
    if (it.nsfw) { top.appendChild(el("span", "badge deny", "NSFW")); }
    card.appendChild(top);
    if (it.excerpt) { card.appendChild(el("div", "cdesc", it.excerpt)); }
    var meta = el("div", "cmeta");
    if (it.author) { meta.appendChild(el("span", "", "作者 " + it.author)); }
    if (it.token_count) { meta.appendChild(el("span", "", it.token_count + " tok")); }
    (it.tags || []).slice(0, 4).forEach(function (t) {
      meta.appendChild(el("span", "badge-role", t));
    });
    var dl = el("button", "hbtn go", "下载");
    dl.addEventListener("click", function () { doStoreFetch(it, dl); });
    meta.appendChild(dl);
    card.appendChild(meta);
    return card;
  }

  function doStoreSearch(q) {
    if (!requireToken()) { return; }
    STORE_STATE.query = q || "";
    STORE_STATE.busy = true;
    var body = $("tabBody");
    var keep = body.textContent;   // 重绘整段 Tab
    void keep;
    api("/api/cardstore/search?source=" + encodeURIComponent(STORE_STATE.source)
        + "&query=" + encodeURIComponent(STORE_STATE.query) + "&limit=24")
      .then(function (r) {
        STORE_STATE.busy = false;
        if (!r.ok) {
          STORE_STATE.items = [];
          STORE_STATE.total = 0;
          toast("搜卡失败：" + (r.err || "不知道原因"), true);
        } else {
          STORE_STATE.items = r.items || [];
          STORE_STATE.total = r.total || 0;
        }
        loadAssetTab("cards");
      })
      .catch(function (e) {
        STORE_STATE.busy = false;
        STORE_STATE.items = [];
        toast("搜卡失败：" + e.message, true);
        loadAssetTab("cards");
      });
  }

  function doStoreFetch(it, btn) {
    if (!requireToken()) { return; }
    btn.disabled = true;
    btn.textContent = "下载中…";
    // 走 /api/call → registry.call → 副作用能力 ⇒ 会挂起等审批
    // 主人点确认后这次调用才继续，答复回来时卡已经入库了。
    fetchCardCap(it, btn);
  }

  /* 下载一张卡（走能力调用，副作用 ⇒ 要审批）。
     审批通过 ⇒ 后端把卡下到 cards/ ⇒ 刷新专家 Tab。 */
  function fetchCardCap(it, btn) {
    if (!requireToken()) { return; }
    APPR_TAG += 1;
    var tag = "cardfetch-" + APPR_TAG;
    var body = { cap: "card.fetch", device: "cards:store",
                 args: { source: STORE_STATE.source, id: String(it.id) },
                 tag: tag, session: SESSION };
    api("/api/call", { method: "POST", body: body }).then(function (res) {
      showResult(res);
      pollApprovals();
      if (res && res.ok) {
        var data = res.data || {};
        var lint = data.lint || {};
        toast("「" + (it.title || it.id) + "」已入库"
          + (lint.score !== undefined ? "（体检 " + lint.score + " 分）" : "")
          + "　切过去用「切换到这张」");
        ASSET_CACHE.cards = null;
        loadAssetTab("cards");
      } else if (res && res.code === "denied") {
        toast("没下载：" + (res.err || "被拒绝"), true);
      }
      if (btn) { btn.disabled = false; btn.textContent = "下载"; }
    }).catch(function (e) {
      showResult({ ok: false, cap: "card.fetch", code: "error", err: e.message });
      pollApprovals();
      if (btn) { btn.disabled = false; btn.textContent = "下载"; }
    });
  }

  function doIngest() {
    if (!requireToken()) { return; }
    APPR_TAG += 1;
    var tag = "cardingest-" + APPR_TAG;
    var body = { cap: "card.ingest", device: "cards:store", args: {},
                 tag: tag, session: SESSION };
    api("/api/call", { method: "POST", body: body }).then(function (res) {
      showResult(res);
      pollApprovals();
      if (res && res.ok) {
        var items = (res.data && res.data.items) || [];
        var good = items.filter(function (i) { return i.ok; }).length;
        toast("投递口入库完成：" + good + "/" + items.length + " 张通过体检");
        ASSET_CACHE.cards = null;
        loadAssetTab("cards");
      }
    }).catch(function (e) {
      showResult({ ok: false, cap: "card.ingest", code: "error", err: e.message });
      pollApprovals();
    });
  }

  /* ---------------- 技能（SKILL.md） ---------------- */

  function renderSkillsTab(d, ev) {
    var body = $("tabBody");
    body.textContent = "";
    if (d.error) { body.appendChild(el("div", "why", d.error)); }
    var skills = d.skills || [];
    ev = ev || { skills: [] };
    var evolved = ev.skills || [];

    // 按来源分组：仓内技能在前，用户级在后，自写最后（那边带动作）。
    var repo = skills.filter(function (s) { return s.source === "repo"; });
    var user = skills.filter(function (s) { return s.source !== "repo"; });

    body.appendChild(el("div", "sec",
      "技能 · " + skills.length + " 个（SKILL.md） + 自写 " + evolved.length + " 个"));
    if (!skills.length && !evolved.length && !ev.error) {
      body.appendChild(el("div", "empty",
        "还没读到任何技能。技能是带 frontmatter 的 <b>SKILL.md</b> 文件，"
        + "放在仓内 <b>skills/</b>、用户级 <b>~/.workbuddy/skills/</b> 目录下；"
        + "自写技能长在 <b>skills_evolved/</b>（见本页下方）。"));
      return;
    }
    if (repo.length) { body.appendChild(el("div", "sec", "本仓")); body.appendChild(skillWall(repo)); }
    if (user.length) { body.appendChild(el("div", "sec", "用户级")); body.appendChild(skillWall(user)); }
    renderEvolvedSkills(body, ev);
  }

  /* ---------------- 自写技能（skills_evolved/） ----------------
     与上面两区的区别：这边能**动作**。
       选用 —— 打点（note_use）：只证明「有人调用了这张卡」，
               不证明「被照着执行了」，后者本仓观测不到。
       记分 —— skill_stats：使用次数 / 逐能力影子成功率 / 证据充分性。
               「证据不足，分数不可信」是后端原话，照显，不粉饰。
       提交 —— 两步：先预览四闸（不落盘），人看了再确认落盘；
               服务端落盘前**重新过一遍闸**，前端只带 (trace,name,desc)。
       回滚 —— git 快照回到上一个**已提交**版本；自验三样
               （能加载/审计 clean/四闸过）在服务端做，不过就改回原样。
     四个动作全走 requireToken + 服务端裁决，前端不判定任何事。
  */
  function renderEvolvedSkills(body, ev) {
    var list = (ev && ev.skills) || [];
    body.appendChild(el("div", "sec",
      "自写 · " + list.length + " 个（从跑通过的执行里长出来，可提交/回滚）"));
    if (ev && ev.error) {
      body.appendChild(el("div", "why", "自写技能清单读不到：" + ev.error
        + "（上面两区不受影响；自写区在 skills_evolved/，"
        + "读不到通常是目录不存在或里有坏 SKILL.md）"));
    }
    if (!list.length && !(ev && ev.error)) {
      body.appendChild(el("div", "empty",
        "还没有自写技能。用下面这个面板从一条**跑通过的执行链**里长："
        + "填 trace 和名字 → 预览四闸 → 确认才落盘。"));
    }
    body.appendChild(evolvedForm());
    list.forEach(function (s) { body.appendChild(evolvedCard(s)); });
  }

  function evolvedForm() {
    var wrap = el("div", "esform");
    wrap.appendChild(el("div", "esform-t", "从执行链长出新技能（两步：预览四闸 → 确认落盘）"));

    var row1 = el("div", "esrow");
    var fTrace = el("input"); fTrace.id = "esTrace"; fTrace.type = "text";
    fTrace.placeholder = "trace，如 exec:巡检";
    fTrace.setAttribute("aria-label", "执行链 trace");
    var fName = el("input"); fName.id = "esName"; fName.type = "text";
    fName.placeholder = "技能名，如 wifi-reconnect";
    fName.setAttribute("aria-label", "新技能名");
    row1.appendChild(fTrace); row1.appendChild(fName);

    var row2 = el("div", "esrow");
    var fDesc = el("input"); fDesc.id = "esDesc"; fDesc.type = "text";
    fDesc.placeholder = "一句话说明（可空，留空按 trace 自动生成）";
    fDesc.setAttribute("aria-label", "技能说明");
    row2.appendChild(fDesc);

    var row3 = el("div", "esrow");
    var bPrev = el("button", "hbtn go", "预览四闸");
    bPrev.id = "esPreview";
    var bProm = el("button", "hbtn go", "确认落盘");
    bProm.id = "esPromote";
    bProm.disabled = true;
    bProm.title = "先预览，四闸全过才可点";
    row3.appendChild(bPrev); row3.appendChild(bProm);

    wrap.appendChild(row1); wrap.appendChild(row2); wrap.appendChild(row3);

    var gates = el("div", "esgates");
    gates.id = "esGates";
    wrap.appendChild(gates);

    bPrev.addEventListener("click", function () { doProposeSkill(bPrev); });
    bProm.addEventListener("click", function () { doPromoteSkill(bProm); });
    return wrap;
  }

  function showGates(d) {
    var box = $("esGates");
    var bProm = $("esPromote");
    box.textContent = "";
    if (d.err) {
      box.appendChild(el("div", "gate no", "✕ " + d.err));
      bProm.disabled = true;
      return;
    }
    (d.gates || []).forEach(function (g) {
      var row = el("div", "gate " + (g.ok ? "ok" : "no"),
        (g.ok ? "✓ " : "✕ ") + g.gate + " :: " + g.detail);
      box.appendChild(row);
    });
    var caps = el("div", "esnote",
      " caps " + (d.caps || []).length + " 个："
      + (d.caps || []).join("、") + "｜证据 " + (d.evolved_from || []).length + " 条");
    box.appendChild(caps);
    bProm.disabled = !d.ok;
    bProm.textContent = d.ok ? "确认落盘" : "四闸未过，不能落盘";
  }

  function doProposeSkill(btn) {
    if (!requireToken()) { return; }
    var trace = $("esTrace").value.trim();
    var name = $("esName").value.trim();
    var desc = $("esDesc").value.trim();
    if (!trace || !name) { toast("trace 和技能名都要填", true); return; }
    btn.disabled = true;
    btn.textContent = "过闸中…";
    api("/api/skill/propose", {
      method: "POST", body: { trace: trace, name: name, desc: desc }
    }).then(function (d) {
      showGates(d);
      if (d.err) { toast("预览没成：" + d.err, true); }
    }).catch(function (e) {
      toast("预览失败：" + e.message, true);
    }).then(function () {
      btn.disabled = false;
      btn.textContent = "预览四闸";
    });
  }

  function doPromoteSkill(btn, overwrite) {
    if (!requireToken()) { return; }
    var trace = $("esTrace").value.trim();
    var name = $("esName").value.trim();
    var desc = $("esDesc").value.trim();
    if (!trace || !name) { toast("trace 和技能名都要填", true); return; }
    btn.disabled = true;
    btn.textContent = overwrite ? "发布新版本中…" : "落盘中…";
    api("/api/skill/promote", {
      method: "POST",
      body: { trace: trace, name: name, desc: desc, overwrite: !!overwrite }
    }).then(function (d) {
      if (d.ok) {
        // git 提交是「版本=git」的一半：没提交就明说回滚不可用，不装作有快照。
        toast(d.git
          ? ("已落盘并提交 " + String(d.git).slice(0, 8) + "（可回滚）")
          : ("已落盘，但未提交：" + (d.commit_note || "?") + "——暂不能回滚"), !d.git);
        loadAssetTab("skills");
      } else if (d.can_overwrite && !overwrite) {
        // 同名已存在。**不自动覆盖**：覆盖是发布新版本，得人明确点头。
        // （allow_overwrite 只放开同名守卫，四闸服务端照样先跑。）
        btn.disabled = false;
        btn.textContent = "确认落盘";
        if (confirm("「" + name + "」已经存在。\n"
          + "把它发布为**新版本**（覆盖）？\n"
          + "四闸仍会在服务端重跑，不过就拒绝。")) {
          doPromoteSkill(btn, true);
        }
      } else {
        toast("落盘被拒：" + (d.err || "四闸不过"), true);
        showGates(d);
      }
    }).catch(function (e) {
      toast("落盘失败：" + e.message, true);
    }).then(function () {
      btn.disabled = false;
      btn.textContent = "确认落盘";
    });
  }

  function evolvedCard(s) {
    var card = el("div", "card eskill");
    var top = el("div", "ctop");
    top.appendChild(el("span", s.error ? "dot-bad" : "dot-ok"));
    top.appendChild(el("div", "cname", s.name));
    if (s.audit && s.audit !== "?") {
      top.appendChild(el("span", "badge-role " + (s.audit === "clean" ? "" : "err"),
        "审计 " + s.audit));
    }
    card.appendChild(top);
    if (s.error) {
      card.appendChild(el("div", "creason err", s.error));
      return card;
    }
    card.appendChild(el("div", "cdesc", s.description || s.heading || ""));

    var meta = el("div", "cmeta");
    meta.appendChild(el("span", "", "caps " + (s.caps || []).length));
    meta.appendChild(el("span", "", "证据 " + (s.evolved_from || []).length + " 条"));
    var last = s.ledger_last || {};
    meta.appendChild(el("span", "badge-role",
      (last.op || "?") + (last.ts ? " · " + String(last.ts).slice(5, 16) : "")));
    card.appendChild(meta);

    // 记分区（点了才拉：每张卡一次 stats，懒得每次都全量拉）
    var stat = el("div", "sstat");
    stat.id = "stat-" + s.name;
    card.appendChild(stat);

    var ops = el("div", "cops");
    var bOk = el("button", "hbtn go", "选用 ✓");
    var bNo = el("button", "hbtn go", "选用 ✗");
    var bSt = el("button", "hbtn go", "记分");
    var bRb = el("button", "hbtn go danger", "回滚");
    bOk.title = "记一条「这张技能被用了且跑成了」（打点，不是审批）";
    bNo.title = "记一条「用了但没成」——失败也是数据";
    bSt.title = "使用次数 / 逐能力影子成功率 / 证据充分性";
    bRb.title = "回到上一个已提交版本（git 快照）；服务端会重过四闸，不过就改回原样";
    bOk.addEventListener("click", function () { doUseSkill(s.name, true, bOk); });
    bNo.addEventListener("click", function () { doUseSkill(s.name, false, bNo); });
    bSt.addEventListener("click", function () { doSkillStats(s.name, stat, bSt); });
    bRb.addEventListener("click", function () { doRollbackSkill(s.name, bRb); });
    ops.appendChild(bOk); ops.appendChild(bNo); ops.appendChild(bSt); ops.appendChild(bRb);
    card.appendChild(ops);
    return card;
  }

  function doUseSkill(name, ok, btn) {
    if (!requireToken()) { return; }
    btn.disabled = true;
    api("/api/skill/use", {
      method: "POST", body: { name: name, ok: ok }
    }).then(function (d) {
      if (d.ok) {
        toast("已记：#" + d.event_id + " " + name + (ok ? " 用成" : " 没用成"));
      } else {
        toast("记不上：" + (d.err || "?"), true);
      }
    }).catch(function (e) {
      toast("记不上：" + e.message, true);
    }).then(function () { btn.disabled = false; });
  }

  function doSkillStats(name, box, btn) {
    if (!requireToken()) { return; }
    if (box._loaded) { box._loaded = false; box.textContent = ""; btn.textContent = "记分"; return; }
    btn.disabled = true;
    btn.textContent = "算…";
    api("/api/skill/stats?name=" + encodeURIComponent(name)).then(function (d) {
      box.textContent = "";
      if (!d.ok) {
        box.appendChild(el("div", "err", d.err || "算不出"));
        return;
      }
      // 🔴 found=false 必须和「0 次使用」分开说：后端对查无此技能返回
      //    ok=true + found=false（查询成功了，只是没找到）。直接显示
      //    「使用 0 次」会冒充一张存在的技能——那是界面骗人。
      if (d.found === false) {
        box._loaded = true;
        btn.textContent = "收起记分";
        box.appendChild(el("div", "err", "没有这张自写技能：" + name));
        return;
      }
      box._loaded = true;
      btn.textContent = "收起记分";
      box.appendChild(el("div", "",
        "使用 " + d.used + " 次（其中成功 " + d.used_done + "）"));
      (d.shadow || []).forEach(function (r) {
        var rate = r.rate === null || r.rate === undefined
          ? "证据不足" : Math.round(r.rate * 100) + "%";
        box.appendChild(el("div", "srow",
          "  " + r.cap + "（done " + r.done + " / open " + r.open + "）"));
        var v = el("span", r.rate === null || r.rate === undefined ? "" : "srate", rate);
        box.lastChild.appendChild(v);
      });
      // 「证据不足，分数不可信」是后端原话——照显，不许包装成百分比。
      box.appendChild(el("div", "sverdict", d.verdict || ""));
    }).catch(function (e) {
      box.appendChild(el("div", "err", "算不出：" + e.message));
    }).then(function () { btn.disabled = false; });
  }

  function doRollbackSkill(name, btn) {
    if (!requireToken()) { return; }
    // 回滚会改工作区文件，先问一句（界面侧的确认；服务端还有三道自验）。
    if (!confirm("回滚 " + name + " 到上一个已提交版本？\n"
      + "服务端会重过四闸，任何一项不过都会把工作区改回原样。")) {
      return;
    }
    btn.disabled = true;
    btn.textContent = "回滚中…";
    api("/api/skill/rollback", {
      method: "POST", body: { name: name }
    }).then(function (d) {
      if (d.ok) {
        toast("已回滚到 " + String(d.rolled_to || "").slice(0, 8));
        loadAssetTab("skills");
      } else {
        toast("回滚被拒：" + (d.err || "?"), true);
      }
    }).catch(function (e) {
      toast("回滚失败：" + e.message, true);
    }).then(function () { btn.disabled = false; btn.textContent = "回滚"; });
  }

  function skillWall(list) {
    var wall = el("div", "wall");
    list.forEach(function (s) {
      var card = el("div", "card");
      var top = el("div", "ctop");
      top.appendChild(el("span", s.error ? "dot-bad" : "dot-ok"));
      top.appendChild(el("div", "cname", s.name));
      card.appendChild(top);
      if (s.error) {
        card.appendChild(el("div", "creason err", s.error));
      } else {
        card.appendChild(el("div", "cdesc", s.description || s.heading || ""));
      }
      var meta = el("div", "cmeta");
      meta.appendChild(el("span", "", s.file || "SKILL.md"));
      if (s.body_len) { meta.appendChild(el("span", "", s.body_len + " 字符")); }
      if (s.agent_created) { meta.appendChild(el("span", "badge-role", "agent_created")); }
      card.appendChild(meta);
      wall.appendChild(card);
    });
    return wall;
  }

  /* ---------------- 声音（代码生成音频） ----------------
     这里的每个声音都是**代码算出来的波形**，不是采样库回放。
     合成会写 WAV 文件 ⇒ 走 /api/call ⇒ 会弹审批（闸门在服务端，绕不过去）。
  */

  function renderAudioTab(d) {
    var body = $("tabBody");
    body.textContent = "";
    if (d.error) { body.appendChild(el("div", "why", d.error)); }
    var list = d.presets || [];

    body.appendChild(el("div", "sec", "代码生成音频 · " + list.length + " 个预设"));
    body.appendChild(el("div", "why",
      "波形由代码算出来（纯标准库，零第三方依赖，RTF≈0.009）——"
      + "同一个种子逐字节可复现，不同设备用不同种子就有自己的声音。"
      + "这是**功能性声音**（上线/告警/确认），不是人声（人声走「语音」那条线）。"));

    if (!list.length) {
      body.appendChild(el("div", "empty", "没有可用的音频预设。"));
      return;
    }

    var wall = el("div", "wall");
    list.forEach(function (p) {
      var card = el("div", "card");
      var top = el("div", "ctop");
      top.appendChild(el("span", "dot-ok"));
      top.appendChild(el("div", "cname", p.id));
      card.appendChild(top);
      card.appendChild(el("div", "cdesc", p.desc || ""));
      var meta = el("div", "cmeta");
      var seed = el("input", "seedin");
      seed.type = "text";
      seed.value = "fleet";
      seed.title = "种子：决定音色。相同种子 = 同一条声音（重启后也一样）；换种子 = 换音色";
      seed.setAttribute("aria-label", "合成种子");
      var btn = el("button", "hbtn go", "合成");
      btn.addEventListener("click", function () { doSynth(p, btn, seed.value); });
      meta.appendChild(seed);
      meta.appendChild(btn);
      meta.appendChild(el("span", "", p.id));
      card.appendChild(meta);
      wall.appendChild(card);
    });
    body.appendChild(wall);
  }

  function doSynth(p, btn, seed) {
    if (!requireToken()) { return; }
    APPR_TAG += 1;
    var tag = "audio-" + p.id + "-" + APPR_TAG;
    btn.disabled = true;
    btn.textContent = "合成中…";
    api("/api/audio/synth", {
      method: "POST",
      // 🔴 seed 从卡片输入框来（默认 fleet）。空种子回落到 "fleet"，
      //    后端按 spec+seed 命名文件：同种子覆盖同路径（可复现），换种子换新文件。
      body: { spec: p.id, seed: (seed || "fleet").trim() || "fleet",
              tag: tag, session: SESSION }
    }).then(function (res) {
      showResult(res);
      pollApprovals();
      if (res && res.ok) {
        var d = res.data || {};
        toast("「" + p.id + "」合成好了：" + (d.seconds || "?") + " 秒 / "
          + (d.bytes || 0) + " 字节 → " + (d.path || ""));
      } else {
        // 🔴 不只判 denied：超时、闸门拒绝、能力报 error 都要显示原因。
        // 失败分支后端现在带 code/err（完整结果信封），所以这里取 res.err；
        // 兜底给一句明话，不许显示空字符串（静默失败最阴）。
        toast("没合成：" + ((res && res.err) || "原因未返回"), true);
      }
      btn.disabled = false;
      btn.textContent = "合成";
    }).catch(function (e) {
      showResult({ ok: false, cap: "audio.synth", code: "error", err: e.message });
      pollApprovals();
      btn.disabled = false;
      btn.textContent = "合成";
    });
  }

  /* ---------------- 连接器（MCP server 清单） ---------------- */

  function renderConnsTab(d) {
    var body = $("tabBody");
    body.textContent = "";
    if (d.error) { body.appendChild(el("div", "why", d.error)); }
    if (d.note) { body.appendChild(el("div", "why", d.note)); }

    var rows = d.connectors || [];
    var builtin = rows.filter(function (r) { return r.source === "builtin"; });
    var external = rows.filter(function (r) { return r.source === "external"; });

    body.appendChild(el("div", "sec",
      "连接器 · " + rows.length + " 个（内建 " + (d.builtin || builtin.length)
      + " / 外接 " + (d.external || external.length) + "）"));
    body.appendChild(el("div", "why",
      "设备也是 MCP：内建每一台设备都是一个 MCP server，"
      + "外接的是你自己挂的第三方 MCP server。它们在协议层是同一件事，"
      + "所以放在同一张表里。"));

    if (builtin.length) {
      body.appendChild(el("div", "sec", "内建（本仓设备）"));
      body.appendChild(connWall(builtin));
    }
    if (external.length) {
      body.appendChild(el("div", "sec", "外接（第三方 MCP server）"));
      body.appendChild(connWall(external));
    }
  }

  function connWall(list) {
    var wall = el("div", "wall");
    list.forEach(function (r) {
      var card = el("div", "card");
      var top = el("div", "ctop");
      top.appendChild(el("span", r.ok ? "dot-ok" : (r.reason ? "dot-bad" : "dot-off")));
      top.appendChild(el("div", "cname", r.name));
      top.appendChild(el("span", "badge-src" + (r.source === "external" ? " ext" : ""),
        r.source === "external" ? "external" : "builtin"));
      card.appendChild(top);
      var meta = el("div", "cmeta");
      if (r.kind) { meta.appendChild(el("span", "", r.kind)); }
      if (r.via) { meta.appendChild(el("span", "", r.via)); }
      meta.appendChild(el("span", "", r.tools + " 个只读工具"));
      card.appendChild(meta);
      if (r.reason) {
        card.appendChild(el("div", "creason" + (r.ok ? "" : " err"), r.reason));
      }
      wall.appendChild(card);
    });
    return wall;
  }

  /* ------------------------------------------------------------------ 聊天（SSE） */
  // curBot：当前正在灌流的那个 bot 气泡（同时只允许一个流，串行）。
  // 声明放在使用之前，免得读代码时要在文件里上上下下找。
  var curBot = null;

  function sendChat(prompt) {
    if (BUSY) { return; }
    if (!requireToken()) { return; }
    BUSY = true;
    $("sendBtn").disabled = true;
    $("sendBtn").textContent = "生成中…";

    addUserMsg(prompt);
    pushSession(prompt.slice(0, 18));
    var bot = addBotMsg();
    bot.lines = [];
    curBot = bot;
    renderLines(bot.txt, bot.lines);

    fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Fleet-Token": TOKEN },
      body: JSON.stringify({ prompt: prompt }),
      cache: "no-store"
    }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (txt) {
          var why = txt;
          try { why = JSON.parse(txt).err || txt; } catch (e) { /* 原样带出 */ }
          throw new Error(why || ("HTTP " + r.status));
        });
      }
      // 手动读流：EventSource 只能 GET，这里是 POST，所以自己解 SSE 帧。
      var reader = r.body.getReader();
      var dec = new TextDecoder("utf-8");
      var buf = "";
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) { return; }
          buf += dec.decode(chunk.value, { stream: true });
          var parts = buf.split("\n\n");
          buf = parts.pop();
          parts.forEach(handleFrame);
          scrollBottom();
          return pump();
        });
      }
      return pump().then(function () { handleFrame(buf); });
    }).then(function () {
      renderLines(bot.txt, bot.lines);
    }).catch(function (e) {
      bot.txt.textContent = "";
      bot.txt.appendChild(el("p", "err", "对话失败：" + e.message));
      toast("对话失败：" + e.message, true);
    }).then(function () {
      BUSY = false;
      curBot = null;
      $("sendBtn").disabled = !$("input").value.trim();
      $("sendBtn").textContent = "发送";
    });
  }

  function handleFrame(frame) {
    if (!frame) { return; }
    frame.split("\n").forEach(function (line) {
      if (line.indexOf("data:") !== 0) { return; }
      var payload = line.slice(5).trim();
      if (!payload) { return; }
      var ev;
      try { ev = JSON.parse(payload); } catch (e) { return; }
      if (ev.type === "line") {
        if (curBot) { curBot.lines.push(ev.text); renderLines(curBot.txt, curBot.lines); }
      } else if (ev.type === "web") {
        // 联网进度。搜索十几秒，不提示的话界面上就是一句话卡着不动。
        var wd = ev.data || {};
        if (wd.phase === "searching") {
          toast("正在联网查…");
        } else if (wd.used) {
          var n = (wd.sources && wd.sources.length) || 0;
          toast("已联网 · 引用了 " + n + " 个来源");
        } else if (wd.reason) {
          toast(wd.reason);
        }
      } else if (ev.type === "error") {
        toast(ev.err || "后端报了错但没给原因", true);
      } else if (ev.type === "done") {
        showResult(ev.result);
      }
    });
  }

  // handleFrame 需要知道当前是哪一个 bot 气泡：curBot 就是它（见上面的声明）。

  /* ------------------------------------------------------------------ 结果条 */
  function showResult(res) {
    if (!res) { return; }
    var head = res.ok ? "✓" : "✕";
    var txt = head + " " + (res.cap || "") + " · " + (res.code || "") +
      " · " + (res.ms !== undefined ? res.ms + "ms" : "");
    if (res.err) { txt += " · " + res.err; }
    if (res.via) { txt += " · via " + res.via; }
    // 🔴 更新所有结果条（聊天视图的 #resBar 与资产视图的 #resBarAssets）。
    // 每条所在视图不可见时是 display:none，那条即使 unhide 也看不见，
    // 所以「不重复显示」靠父容器可见性自动解决，这里统一写就行。
    var bars = document.querySelectorAll(".resbar");
    for (var i = 0; i < bars.length; i++) {
      var b = bars[i];
      b.hidden = false;
      b.classList.toggle("err", !res.ok);
      b.textContent = txt;
    }
  }

  /* ------------------------------------------------------------------ 审批（W2） */
  // 这一段只做一件事：把「主人点了确认/拒绝」这个信号回传给后端。
  //
  // **前端不判定要不要审批**——那是注册表层的活（side_effect / approval=ask
  // / destructive）。前端连「这项能力危不危险」都不自己算：
  // 后端把待审批清单推过来，前端原样显示，点确认就回传 request_id。
  // 这样换个前端、手敲一条 HTTP，也绕不过「要审批」的判定。
  var SESSION = "";        // 本页面会话标识（只在内存里；刷新即换）
  var APPR_TAG = 0;        // 自增标签：把待审批认领回自己发起的那次调用
  var APPR_STEP = {};      // request_id -> 破坏性操作已点过第一次确认
  var APPR_TIMER = null;   // 轮询待审批清单的定时器
  var APPR_ROWS = [];      // 最近一次拉到的待审批清单

  function newSession() {
    // 只是「这次页面会话」的标识，用来拒绝别的会话来回应我们的审批。
    // 它不是凭据（凭据是 X-Fleet-Token），也不落盘。
    return "ui-" + Math.random().toString(36).slice(2) +
      "-" + Date.now().toString(36);
  }

  function renderApprovals(payload) {
    var rows = (payload && payload.pending) || [];
    APPR_ROWS = rows;
    var list = $("apprList");
    var flag = $("apprFlag");
    var n = rows.length;
    $("apprCount").textContent = String(n);
    $("apprCount2").textContent = String(n);
    flag.hidden = n === 0;
    $("apprMask").hidden = n === 0;
    list.textContent = "";
    if (!n) {
      list.appendChild(el("div", "apprnone", "（没有能力在等审批）"));
      return;
    }
    rows.forEach(function (r) {
      var row = el("div", "apprrow");
      var head = el("div", "ah");
      head.appendChild(el("span", "nm", r.cap || "?"));
      if (r.title) { head.appendChild(el("span", "tt", r.title)); }
      if (r.level >= 2) { head.appendChild(el("span", "badge deny", "二级审批")); }
      if (r.destructive) { head.appendChild(el("span", "badge deny", "不可逆")); }
      if (r.device) { head.appendChild(el("span", "badge", r.device)); }
      if (r.session && r.session !== SESSION) {
        head.appendChild(el("span", "badge warn", "接管"));
      }
      row.appendChild(head);
      if (r.args_preview) { row.appendChild(el("div", "ap", r.args_preview)); }
      row.appendChild(el("div", "ap",
        "剩余 " + Math.max(0, Math.round(r.expires_in || 0)) + " 秒"));

      var acts = el("div", "acts");
      var no = el("button", "hbtn no", "拒绝");
      no.addEventListener("click", function () { respondApproval(r, false); });
      var ok = el("button", "hbtn yes",
        (r.destructive && !APPR_STEP[r.request_id]) ? "确认（不可逆）" : "确认执行");
      ok.addEventListener("click", function () { respondApproval(r, true); });
      acts.appendChild(no);
      acts.appendChild(ok);
      row.appendChild(acts);
      list.appendChild(row);
    });
    renderApprovalHistory((payload && payload.history) || []);
  }

  function respondApproval(r, approve) {
    if (!requireToken()) { return; }
    var double = false;
    // 这条审批不是本页面会话发起的（比如另一个窗口/页面发起的），
    // 带 takeover=true 让后端允许同 token 下的接管——收口 W2 已知限制 #2。
    var takeover = !!(r.session && r.session !== SESSION);
    if (approve && r.destructive) {
      if (!APPR_STEP[r.request_id]) {
        // 不可逆动作要点两次：第一次只是「我知道你要做什么」，
        // 第二次才真发出去。判定仍在后端（后端也要求 double=true），
        // 这里只是不把两次点击压成一次。
        APPR_STEP[r.request_id] = true;
        toast("这是不可逆动作，再点一次「确认执行」才生效");
        renderApprovals({ pending: APPR_ROWS });
        return;
      }
      double = true;
    }
    api("/api/approval/respond", {
      method: "POST",
      body: { request_id: r.request_id, approve: approve, double: double,
              takeover: takeover,
              session: SESSION, reason: approve ? "" : "主人拒绝了这次操作" }
    }).then(function () {
      delete APPR_STEP[r.request_id];
      toast(approve ? "已确认：这次调用继续往下走" : "已拒绝：这次调用不做了");
      pollApprovals();
    }).catch(function (e) {
      toast("回应没送达：" + e.message, true);
      pollApprovals();
    });
  }

  function renderApprovalHistory(hist) {
    var box = $("apprHistList");
    if (!box) { return; }
    box.textContent = "";
    if (!hist || !hist.length) {
      box.appendChild(el("div", "apprnone", "（还没有审批记录）"));
      return;
    }
    hist.forEach(function (h) {
      var row = el("div", "ahrrow");
      var dec = h.decision || "timeout";
      var cls = dec === "approved" ? "yes" : (dec === "denied" ? "no" : "warn");
      row.appendChild(el("span", "badge " + cls,
        dec === "approved" ? "已批准" : (dec === "denied" ? "已拒绝" : "超时")));
      row.appendChild(el("span", "nm", h.cap || "?"));
      if (h.title) { row.appendChild(el("span", "tt", h.title)); }
      if (h.device) { row.appendChild(el("span", "badge", h.device)); }
      if (h.args_preview) { row.appendChild(el("div", "ap", h.args_preview)); }
      if (h.closed_reason) { row.appendChild(el("div", "ap dim", h.closed_reason)); }
      box.appendChild(row);
    });
  }

  function pollApprovals() {
    if (!TOKEN) { return; }
    // 页面在后台就停表：浏览器会把定时器压到 1 次/分钟，但每压一次仍然
    // 发一趟请求；手机上那就是「锁屏一小时、无线还热着」。回前台补一次
    // （见 bind 里的 visibilitychange），这里只负责安静地停。
    if (typeof document !== "undefined" && document.hidden) {
      APPR_TIMER = null;
      return;
    }
    api("/api/approvals").then(function (d) {
      renderApprovals(d);
    }).catch(function (e) {
      // 拉不到清单要说清楚，但不许刷屏（轮询会一直重试）。
      if (!APPR_TIMER) { toast("读不到待审批清单：" + e.message, true); }
    });
    // 手机端放宽到 2.5 秒：审批本来就有 120 秒窗口，1 秒一次只是白烧
    // 手机的电和流量；桌面上仍保持 1 秒，主人盯着时不该变慢。
    APPR_TIMER = setTimeout(pollApprovals, isMob() ? 2500 : 1000);
  }

  // 发起一次能力调用。后端会在闸门上挂起（等审批），所以这里的 promise
  // 要过一会儿才 resolve —— 中间用户看到的是待审批弹窗。
  function runCap(cap, args, device) {
    if (!requireToken()) { return; }
    APPR_TAG += 1;
    var tag = "call-" + APPR_TAG;
    var body = { cap: cap, args: args || {}, device: device || "",
                 tag: tag, session: SESSION };
    api("/api/call", { method: "POST", body: body }).then(function (res) {
      showResult(res);
      pollApprovals();
    }).catch(function (e) {
      showResult({ ok: false, cap: cap, code: "error", err: e.message });
      pollApprovals();
    });
  }

  /* ------------------------------------------------------------------ 引导 */
  function bootstrap() {
    var info = readTokenFromHash();
    TOKEN = info.token;
    SESSION = newSession();
    if (info.theme === "dark" || info.theme === "light") { applyTheme(info.theme); }
    if (!TOKEN) {
      toast("这个页面必须从设备编队的窗口里打开（缺令牌）", true);
    }
    // 手机上没有 Enter / Shift+Enter：桌面那句提示既会被裁掉，也是错的。
    if (isMob() && $("input")) {
      $("input").placeholder = "在这里输入，或点麦克风说话…";
    }

    api("/api/health").then(function (h) {
      $("regStat").textContent = "registry: " + h.devices + " devices / " + h.caps_count + " caps";
      // 后台循环心跳：卡住要说出来，否则现象只是「点了没反应」。
      var lp = h.loops || {};
      if (lp.stale && lp.stale.length) {
        toast("后台循环卡住：" + lp.stale.join("、"), true);
      }
      if (h.backend) {
        $("modelName").textContent = h.backend.title || h.backend.id || "(未命名后端)";
        $("modelId").textContent = h.backend.model || h.backend.protocol || "";
      } else {
        $("modelName").textContent = "无可用后端";
        $("modelId").textContent = h.backend_reason ? "原因：" + h.backend_reason : "";
      }
      var p = h.persona || {};
      if (p.card_loaded && p.card && p.card.name) {
        $("personaName").textContent = p.card.name;
        $("personaAva").textContent = (p.card.name || "编").slice(0, 1);
        $("verline").textContent = "v0.1 · W1 · " + (p.card.spec || "");
      } else {
        $("personaName").textContent = "无角色卡";
        $("personaAva").textContent = "编";
      }
    }).catch(function (e) {
      $("regStat").textContent = "registry: 取不到（" + e.message + "）";
      toast("读取后端状态失败：" + e.message, true);
    });

    api("/api/devices").then(function (d) {
      renderDevices(d.devices || []);
    }).catch(function (e) {
      toast("读取设备列表失败：" + e.message, true);
    });

    api("/api/caps").then(renderCaps).catch(function (e) {
      toast("读取能力清单失败：" + e.message, true);
    });

    // Tab 徽标不点也要亮：五个只读端点各拉一次，数全部来自后端。
    // 手机上先不拉：开机在语音页，五个徽标一个都看不见，等真正进资产页再补
    // （见 .sb-item 的 assets 分支）——少 5 个请求，手机冷启动更快。
    if (!isMob()) { refreshTabCounts(); }

    // W3 设备页。手机上是右栏抽屉里的内容（默认看不见），开机就拉等于
    // 白花一次 /api/host 加一张屏幕大图 —— 第一次拉开抽屉时才取。
    if (!isMob()) { loadHost(); }

    // 待审批清单：轮询。这是「界面上能看出哪些能力在等审批」的实现。
    pollApprovals();

    renderSessions();
  }

  /* ------------------------------------------------------------------ 事件绑定 */
  function bind() {
    var input = $("input");

    // 回车发送 / Shift+Enter 换行
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        doSend();
      }
    });
    input.addEventListener("input", function () {
      $("sendBtn").disabled = !input.value.trim() || BUSY;
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    });

    $("sendBtn").addEventListener("click", doSend);

    // 麦克风：真录音。
    // 🔴 2026-10-26：以前这块是占位——点了只弹个条说「W4 才录」，而语音视图那边
    // 早就用 getUserMedia 录真音了。同一套能力两处待遇不一致，是典型的「点了像空气」。
    // 现在复用语音视图那套（getUserMedia → 48k 降 16k → wav → /api/voice/recognize），
    // 唯一区别：结果**填进输入框**而不是自动发出去——识别错了还能改，不许替主人发送。
    var MIC = { on: false, stream: null, ac: null, node: null, src: null, chunks: [], rate: 48000 };

    function micStop() {
      if (!MIC.on) { return; }
      MIC.on = false;
      try { MIC.node.disconnect(); } catch (e) { /* 已断 */ }
      try { MIC.src.disconnect(); } catch (e) { /* 已断 */ }
      try { MIC.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { /* 已停 */ }
      try { MIC.ac.close(); } catch (e) { /* 已关 */ }
      $("micBtn").classList.remove("on");
      $("voiceBar").hidden = true;

      var total = 0, i;
      for (i = 0; i < MIC.chunks.length; i++) { total += MIC.chunks[i].length; }
      var buf = new Float32Array(total), off = 0;
      for (i = 0; i < MIC.chunks.length; i++) { buf.set(MIC.chunks[i], off); off += MIC.chunks[i].length; }
      MIC.chunks = [];
      // 不到 0.1 秒当作没录到：别拿一段空气去问后端，省一趟也省一句误导
      if (total < 1600) { toast("没录到声音，再说一次", true); return; }

      var pcm = vvDown(buf, MIC.rate, 16000);
      var blob = new Blob([vvEncodeWav(pcm, 16000)], { type: "audio/wav" });
      $("voiceText").textContent = "识别中……";
      $("voiceBar").hidden = false;
      fetch("/api/voice/recognize", {
        method: "POST",
        headers: { "X-Fleet-Token": TOKEN, "Content-Type": "audio/wav" },
        body: blob, cache: "no-store"
      }).then(function (r) {
        return r.text().then(function (txt) {
          var d = null;
          try { d = JSON.parse(txt); } catch (e) { d = null; }
          $("voiceBar").hidden = true;
          if (!d || !d.ok) {
            toast("识别失败：" + ((d && d.err) || txt.slice(0, 80) || "无响应"), true);
            return;
          }
          var t = (d.text || "").trim();
          if (!t) { toast("没听清，再说一次", true); return; }
          var inp = $("input");
          inp.value = (inp.value.trim() ? inp.value.replace(/\s+$/, "") + " " : "") + t;
          $("sendBtn").disabled = !inp.value.trim();
          inp.focus();
          toast("已识别：" + t);
        });
      }).catch(function (e) {
        $("voiceBar").hidden = true;
        toast("识别失败：" + ((e && e.message) || e), true);
      });
    }

    $("micBtn").addEventListener("click", function () {
      if (MIC.on) { return micStop(); }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        return toast("这个窗口拿不到麦克风接口", true);
      }
      navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true }
      }).then(function (stream) {
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) {
          stream.getTracks().forEach(function (t) { t.stop(); });
          return toast("这个窗口没有 AudioContext，录不了音", true);
        }
        MIC.stream = stream;
        MIC.ac = new AC();
        MIC.rate = MIC.ac.sampleRate || 48000;
        MIC.src = MIC.ac.createMediaStreamSource(stream);
        MIC.node = MIC.ac.createScriptProcessor(4096, 1, 1);
        MIC.chunks = [];
        MIC.node.onaudioprocess = function (ev) {
          MIC.chunks.push(new Float32Array(ev.inputBuffer.getChannelData(0)));
        };
        MIC.src.connect(MIC.node);
        MIC.node.connect(MIC.ac.destination);
        MIC.on = true;
        $("micBtn").classList.add("on");
        $("voiceBar").hidden = false;
        $("voiceText").textContent = "正在听……（再点一下结束）";
      }).catch(function (e) {
        var n = (e && e.name) || "";
        toast("拿不到麦克风：" + (n === "NotAllowedError" ? "被拒绝，允许后重试（地址栏旁的权限图标）"
          : n === "NotFoundError" ? "系统里找不到麦克风设备"
            : n === "NotReadableError" ? "被别的程序占着"
              : ((e && e.message) || String(e))), true);
      });
    });

    // 主题切换
    $("themeBtn").addEventListener("click", function () {
      var next = currentTheme() === "dark" ? "light" : "dark";
      applyTheme(next);
    });

    // 能力面板开合
    $("capBtn").addEventListener("click", function () {
      var p = $("capPanel");
      p.classList.toggle("open");
      $("capBtn").classList.toggle("on", p.classList.contains("open"));
    });
    $("capClose").addEventListener("click", function () {
      $("capPanel").classList.remove("open");
      $("capBtn").classList.remove("on");
    });

    // 模型选择器：W1 只读，后端清单在 /api/health 里
    $("modelPick").addEventListener("click", function () {
      api("/api/health").then(function (h) {
        var list = (h.backends || []).map(function (b) {
          return (b.title || b.id) + (b.model ? " (" + b.model + ")" : "");
        });
        toast(list.length ? "当前后端：" + list.join(" · ") : "没有可用后端：" + (h.backend_reason || "未知"));
      }).catch(function (e) { toast("取后端清单失败：" + e.message, true); });
    });

    // 桌宠：点一下看看人格状态
    $("pet").addEventListener("click", function () {
      api("/api/persona").then(function (p) {
        var st = p.state || {};
        var txt = "角色卡：" + ((p.card && p.card.name) || "无") +
          " · 情绪 " + (st.mood || "?") +
          (st.catchphrase ? " · 口癖「" + st.catchphrase + "」" : "");
        toast(txt);
      }).catch(function (e) { toast("读取人格状态失败：" + e.message, true); });
    });

    // ---- W3 设备页 ----
    // 手机端：右栏是抽屉，头部这颗 ✕ 是唯一的显式关闭入口（桌面端 CSS 隐藏）。
    if ($("dpClose")) {
      $("dpClose").addEventListener("click", function () { openDev(false); });
    }
    $("dpRefresh").addEventListener("click", function () {
      // 🔴 点击必须**立刻**有反馈：loadHost() 是异步的，
      // 等它回来才 toast 的话，中间那几百毫秒页面毫无变化 ⇒
      // 真浏览器点审计会判它「点了页面无任何变化」（死链）。
      // 所以先转圈（同步可见变化），回来再落定。
      var btn = $("dpRefresh");
      btn.disabled = true;
      btn.textContent = "…";
      loadHost().then(function () {
        btn.disabled = false;
        btn.textContent = "↻";
        toast("设备页已刷新");
      }).catch(function (e) {
        btn.disabled = false;
        btn.textContent = "↻";
        toast("刷新失败：" + e.message, true);
      });
    });
    $("dpShotBtn").addEventListener("click", function () {
      $("dpShotBtn").disabled = true;
      $("dpShotBtn").textContent = "截图中…";
      loadHost().then(function () {
        $("dpShotBtn").disabled = false;
        $("dpShotBtn").textContent = "截屏";
      });
    });

    // ---- 左栏导航：切视图 ----
    // 规矩：每个导航项点进去必须**有反应**——要么切到真视图，
    // 要么明确说「这个还没做」。摆着不响应就是界面骗人。
    Array.prototype.forEach.call(document.querySelectorAll(".sb-item"), function (item) {
      item.addEventListener("click", function () {
        var view = item.getAttribute("data-view");
        var act = item.getAttribute("data-act");
        // 手机端：选了导航项就把抽屉收回去，否则主区被抽屉盖着，点了像没反应。
        if (isMob()) { openSide(false); }
        Array.prototype.forEach.call(document.querySelectorAll(".sb-item"), function (o) {
          o.classList.toggle("on", o === item);
        });
        if (view === "voice") {
          showView("voice", "语音对话");
          vvHint(VV.hands ? "免手已开" : "");
          return;
        }
        if (view === "assets") {
          showView("assets", "专家 · 技能 · 连接器");
          // 手机上徽标是延迟到这一刻才拉的（见 bootstrap）：进资产页先补一次，
          // 否则除当前页外其余徽标会一直是空的。桌面开机已拉过，这里直接返回缓存。
          if (isMob()) { refreshTabCounts(); }
          setAssetTab(ASSET_TAB);
          return;
        }
        if (view === "crew") {
          showView("crew", "助理 · 角色编队");
          loadCrew();
          return;
        }
        if (view === "compute") {
          showView("compute", "算力 · 谁来算这件事");
          loadCompute();
          return;
        }
        if (view === "phone") {
          showView("phone", "遥控手机");
          loadPhoneRemote();
          // 回来接着看：离开时只是停了连播，连接还在。
          if (PHONE.connected) { phoneStream(true); }
          return;
        }
        if (view === "chat") {
          showView("chat", "设备编队");
          if (act === "new") { newTask(); }
          return;
        }
        // 还没建的视图：明说，不假装
        showView("chat", "设备编队");
        toast("「" + item.textContent.trim() + "」这一页还没做（不假装）", true);
      });
    });

    // ---- 助理（角色编队） ----
    $("crewRefresh").addEventListener("click", function () {
      loadCrew();
      toast("已刷新名册");
    });

    // ---- 新建任务：清场，不是假按钮 ----
    // 「新建任务」和「助理」以前都指向 chat ⇒ 点了没区别（死链）。
    // 现在「新建任务」真的清空当前会话并聚焦输入框。
    function newTask() {
      var box = $("streamIn");
      if (box) { box.textContent = ""; }
      addUserMsg("（新任务开始）");
      var inp = $("input");
      if (inp) { inp.focus(); inp.value = ""; }
      toast("新任务已开（上一段对话清掉了）");
    }

    // ---- 三 Tab ----
    Array.prototype.forEach.call(document.querySelectorAll("#tabBar .tab"), function (b) {
      b.addEventListener("click", function () {
        setAssetTab(b.getAttribute("data-tab"));
      });
    });
    $("assetsRefresh").addEventListener("click", function () {
      loadAssetTab(ASSET_TAB);
      toast("已刷新");
    });

    // ---- 顶栏按钮 ----
    // 搜索：以前用 window.prompt —— headless 下浏览器会自动 dismiss 它，
    // 于是真浏览器点一遍判它「没反应」。而且 prompt 也谈不上好交互。
    // 现在改成**内联输入框**（真元素、真能输入、真出结果）。
    $("searchBtn").addEventListener("click", function () {
      var box = $("searchInput");
      box.hidden = !box.hidden;
      if (!box.hidden) { box.focus(); box.value = ""; runSearch(""); }
      else { $("searchResults").hidden = true; }
    });
    $("searchInput").addEventListener("input", function () {
      runSearch(this.value);
    });
    $("searchInput").addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        this.hidden = true;
        $("searchResults").hidden = true;
      }
      if (e.key === "Enter") { e.preventDefault(); runSearch(this.value); }
    });
    $("shareBtn").addEventListener("click", function () {
      var st = $("regStat").textContent || "";
      toast("本机状态：" + st + "（导出功能还没做，不假装）", true);
    });
    $("attachBtn").addEventListener("click", function () {
      toast("附件上传还没做（不假装）", true);
    });
    $("permBtn").addEventListener("click", function () {
      toast("权限设置还没做（不假装）", true);
    });

    // ---- 人格抽屉（X2） ----
    $("personaFoot").addEventListener("click", openDrawer);
    $("personaFoot").addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDrawer(); }
    });
    $("drawerClose").addEventListener("click", closeDrawer);
    $("drawerRefresh").addEventListener("click", function () {
      loadDrawer();
      toast("已刷新");
    });
    $("drawerMask").addEventListener("click", function (e) {
      if (e.target === this) { closeDrawer(); }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !$("drawerMask").hidden) { closeDrawer(); }
    });

    // ---- 窗口三键：给真反应，不许摆着 ----
    // 以前这三个是纯装饰的死链。现在：
    //   最小化 = 收起左栏（真布局变化）
    //   最大化 = 真全屏（requestFullscreen，真 API）
    //   关闭   = 关不掉浏览器页 ⇒ 明说，不假装
    function bindWinBtn(id, fn) {
      var b = $(id);
      b.addEventListener("click", fn);
      b.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fn(); }
      });
    }
    bindWinBtn("tbMin", function () {
      var side = document.querySelector(".sidebar");
      if (!side) { return; }
      var hidden = side.classList.toggle("collapsed");
      toast(hidden ? "左栏已收起（再点一次展开）" : "左栏已展开");
    });
    bindWinBtn("tbMax", function () {
      if (document.fullscreenElement) {
        if (document.exitFullscreen) { document.exitFullscreen(); }
        toast("已退出全屏");
        return;
      }
      var el = document.documentElement;
      if (el.requestFullscreen) {
        el.requestFullscreen().then(function () { toast("已全屏"); })
          .catch(function (e) { toast("进不了全屏：" + e.message, true); });
      } else {
        toast("这个浏览器不支持全屏（不假装）", true);
      }
    });
    bindWinBtn("tbClose", function () {
      toast("浏览器里关不掉这一页（关标签页才行）——真桌面版才有真关闭", true);
    });

    // ---- 手机端：抽屉、底部导航、后台暂停轮询 ----
    // 桌面上这些按钮被 CSS 藏起来了，但必须照样绑好：同一份页面转屏/缩窗
    // 就变成手机形态，不需要刷新（也不需要两套前端）。
    if ($("mobMenu")) {
      $("mobMenu").addEventListener("click", function () {
        openSide(!drawerOpen("side"));
      });
    }
    if ($("sbClose")) {
      $("sbClose").addEventListener("click", function () { openSide(false); });
    }
    if ($("scrim")) {
      $("scrim").addEventListener("click", closeDrawers);
    }
    if ($("mobNav")) {
      Array.prototype.forEach.call($("mobNav").querySelectorAll(".mb"), function (b) {
        b.addEventListener("click", function () {
          var v = b.getAttribute("data-view");
          if (v === "device") { openDev(!drawerOpen("dev")); return; }
          // 复用左栏那条既有逻辑（.click() 触发它），不复制一份视图切换：
          // 复制出来的第二份迟早跟第一份走岔，而这里的分支（语音/资产/算力/
          // 遥控/未做页面）已经写了 40 行。
          var item = sbItemFor(v);
          if (item) { item.click(); }
          else { toast("「" + b.textContent.trim() + "」还没做（不假装）", true); }
        });
      });
    }
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { closeDrawers(); }
    });
    // 页面进后台就停审批轮询：手机放口袋里还在每秒发请求，纯耗电耗流量，
    // 而且没人看得见。回到前台立刻补一次 —— 等下一个间隔会白等 2.5 秒。
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) { return; }   // 光球下一帧会自己停，审批表也停
      orbKick();                          // 回到前台，语音页若可见就续画
      if (!TOKEN) { return; }
      clearTimeout(APPR_TIMER);
      pollApprovals();
    });
    // 跨断点（转屏 / 桌面缩窗）：桌面留下的「左栏已收起」在手机上是一条空抽屉。
    if (typeof window !== "undefined" && window.matchMedia) {
      try {
        var mq = window.matchMedia(MOB_MQ);
        var onMq = function () {
          var side = qSide();
          if (side) { side.classList.remove("collapsed"); }
          if (!mq.matches) { closeDrawers(); }
        };
        if (mq.addEventListener) { mq.addEventListener("change", onMq); }
        else if (mq.addListener) { mq.addListener(onMq); }
      } catch (e) { /* 没有 matchMedia 的壳：跳过，不影响主流程 */ }
    }
  }

  /* ==================================================================
     助理 · 角色编队

     真读 `cards/` 下的角色卡名册（/api/roster），
     当前激活的那个高亮。**零硬编码**——角色名来自后端。
     ================================================================== */

  function loadCrew() {
    var body = $("crewBody");
    body.textContent = "";
    body.appendChild(el("div", "empty", "读取中…"));
    api("/api/roster").then(function (d) {
      renderCrew(d);
    }).catch(function (e) {
      body.textContent = "";
      body.appendChild(el("div", "why", "读不到名册：" + e.message));
    });
  }

  function renderCrew(d) {
    var body = $("crewBody");
    body.textContent = "";
    if (d.error) { body.appendChild(el("div", "why", d.error)); }
    var roles = d.roles || [];
    body.appendChild(el("div", "sec", "名册 · " + roles.length + " 个角色"));
    if (!roles.length) {
      body.appendChild(el("div", "empty",
        "cards/ 目录下还没有角色卡。放 JSON 进去（chara_card_v3 格式）就有。"));
      return;
    }
    body.appendChild(el("div", "why",
      "当前激活：" + (d.active || "（读不到）")
      + (d.reason ? "　—— " + d.reason : "")
      + "。激活角色就是「谁在跟你说话」；其余是子角色（exec 角色）。"));
    var wall = el("div", "wall");
    roles.forEach(function (r) {
      var card = el("div", "card");
      var top = el("div", "ctop");
      var on = r.name === d.active;
      top.appendChild(el("span", on ? "dot-ok" : "dot-off"));
      top.appendChild(el("div", "cname", r.name));
      if (on) { top.appendChild(el("span", "badge-role", "激活")); }
      card.appendChild(top);
      var meta = el("div", "cmeta");
      meta.appendChild(el("span", "", r.provider || "(默认)"));
      meta.appendChild(el("span", "", "深度 " + (r.max_depth === undefined ? "—" : r.max_depth)));
      meta.appendChild(el("span", "",
        "可用能力 " + (r.cap_allow === "全部" ? "全部" : r.cap_allow + " 项")));
      if (r.source) { meta.appendChild(el("span", "", r.source)); }
      card.appendChild(meta);
      if (r.unknown_caps && r.unknown_caps.length) {
        card.appendChild(el("div", "creason err",
          "这张卡点了不存在的能力：" + r.unknown_caps.join("、")));
      }
      wall.appendChild(card);
    });
    body.appendChild(wall);
  }

  /* ==================================================================
     人格抽屉（X2）

     点侧栏底部的 .sb-foot 弹出来。三块内容，全部真读：
       ① 角色卡名 + 情绪三值（persona_state.json）
       ② 记忆条目（fleet_context.db），**逐条可删**（E-7）
       ③ 名册（哪个角色在跟你说话）
     🔴 拿不到就显示原因，不显示假的 0 或空列表。
     ================================================================== */

  function openDrawer() {
    $("drawerMask").hidden = false;
    loadDrawer();
  }

  function closeDrawer() {
    $("drawerMask").hidden = true;
  }

  function loadDrawer() {
    var body = $("drawerBody");
    body.textContent = "";
    body.appendChild(el("div", "empty", "读取中…"));

    var jobs = [
      api("/api/persona").then(function (d) { return { kind: "persona", d: d }; }),
      api("/api/memory").then(function (d) { return { kind: "memory", d: d }; }),
      api("/api/roster").then(function (d) { return { kind: "roster", d: d }; })
    ];
    Promise.all(jobs).then(function (res) {
      body.textContent = "";
      res.forEach(function (r) {
        if (r.kind === "persona") { drawerPersona(body, r.d); }
        else if (r.kind === "memory") { drawerMemory(body, r.d); }
        else { drawerRoster(body, r.d); }
      });
    }).catch(function (e) {
      body.textContent = "";
      body.appendChild(el("div", "why", "读不到人格信息：" + e.message));
    });
  }

  function drawerPersona(body, d) {
    body.appendChild(el("div", "sec", "她是谁"));
    if (d.error) {
      body.appendChild(el("div", "why", d.error));
      return;
    }
    var card = d.card || {};
    var st = d.state || {};
    body.appendChild(el("div", "drow",
      "角色卡：" + (card.name || "（没加载到）")
      + (card.spec ? "（" + card.spec + "）" : "")));
    if (!d.card_loaded) {
      body.appendChild(el("div", "creason err",
        "没有角色卡：现在是「没有人格的裸助手」，不会假装有设定。"));
    }
    var mood = st.mood || {};
    body.appendChild(el("div", "drow",
      "口癖：" + (st.catchphrase || "（没有）")
      + "　情绪：" + (st.name || "她")));
    body.appendChild(el("dmood"));
    var bars = body.lastChild;
    [["valence", "心情"], ["energy", "精力"], ["cling", "黏人"]].forEach(function (p) {
      var v = mood[p[0]];
      var line = el("div", "dmoodrow");
      line.appendChild(el("span", "dml", p[1]));
      var track = el("span", "dmtrack");
      var bar = el("i");
      var pct = (typeof v === "number") ? Math.max(0, Math.min(1, v)) : 0;
      bar.style.width = (pct * 100).toFixed(0) + "%";
      track.appendChild(bar);
      line.appendChild(track);
      line.appendChild(el("span", "dmv",
        (typeof v === "number") ? v.toFixed(2) : "—"));
      bars.appendChild(line);
    });
    if (st.obsessions && st.obsessions.length) {
      body.appendChild(el("div", "drow", "执念 " + st.obsessions.length + " 条"));
    }
  }

  function drawerMemory(body, d) {
    body.appendChild(el("div", "sec", "她记得什么 · " + (d.count || 0) + " 条"));
    if (d.error) {
      body.appendChild(el("div", "why", d.error));
      return;
    }
    body.appendChild(el("div", "why",
      "记忆是个人数据：只进可寻址可删的记忆层，不进任何被训练的参数。"
      + "每条都能单独删。"));
    var items = d.items || [];
    if (!items.length) {
      body.appendChild(el("div", "empty", "还没有记忆条目。"));
      return;
    }
    items.forEach(function (it) {
      var row = el("div", "drow");
      row.appendChild(el("span", "grow", it.key));
      row.appendChild(el("span", "dmemo", String(it.val || "").slice(0, 60)));
      var del = el("button", "hbtn", "删");
      del.title = "删掉这一条（" + it.ns + "/" + it.key + "）";
      del.addEventListener("click", function () {
        if (!window.confirm("删掉这条记忆？\n" + it.ns + "/" + it.key)) { return; }
        api("/api/memory/delete", { method: "POST", body: { ns: it.ns, key: it.key } })
          .then(function () { toast("已删：" + it.key); loadDrawer(); })
          .catch(function (e) { toast("删不掉：" + e.message, true); });
      });
      row.appendChild(del);
      body.appendChild(row);
    });
  }

  function drawerRoster(body, d) {
    body.appendChild(el("div", "sec", "名册 · " + (d.count || 0) + " 个角色"));
    if (d.error) {
      body.appendChild(el("div", "why", d.error));
      return;
    }
    var roles = d.roles || [];
    if (!roles.length) {
      body.appendChild(el("div", "empty", "cards/ 目录下没有角色卡。"));
      return;
    }
    roles.forEach(function (r) {
      body.appendChild(el("div", "drow",
        (r.name === d.active ? "● " : "○ ") + r.name
        + "（深度 " + r.max_depth + "，能力 "
        + (r.cap_allow === "全部" ? "全部" : r.cap_allow) + "）"));
    });
  }

  /* ================================================================ 语音对话（光球）
     与 chat 视图的分工：chat 是「打字聊天 + 设备工作台」，这里是「张嘴就聊」。
     光球不是装饰，它是状态机本身——语音交互最大的焦虑是「它到底收到没有」，
     呼吸、波纹、脉冲就是在回答这个焦虑。形态照 desktop.py 的独立语音模式。

     后端两个接口（server.py 新增；内部走**仓库根**的 voice.py，不是
     fleet/gui/voice.py 那套命令式语音）：
       POST /api/voice/recognize   裸 wav 进 → {ok, text} 出
       POST /api/voice/say         {text} 进 → 音频出（格式看 X-Voice-Format，音色随当前角色卡）

     录音走 getUserMedia + AudioContext 采 PCM 再自己封 WAV：不用 MediaRecorder，
     是因为它给的是 webm/opus，后端还得 ffmpeg 转一道；能省一次转码就省，
     也少一个失败点。

     🔴 失败一律写进字幕位并说清原因（权限 / 设备 / 超时 / HTTP 码），
        不许「转圈到底」——那是最难查的那种坏。
  */

  var VV = {
    state: "idle",        // idle | listen | think | speak
    hands: false,         // 免手连续
    ac: null, src: null, stream: null, node: null,
    chunks: [], sampleRate: 48000, t0: 0, timer: 0,
    audio: null, raf: 0, busy: false
  };

  var ORB_LABEL = { idle: "空闲", listen: "在听", think: "在想", speak: "在说" };

  function hexA(hex, a) {
    var h = String(hex || "").trim();
    if (h.charAt(0) === "#" && h.length === 4) {
      h = "#" + h.charAt(1) + h.charAt(1) + h.charAt(2) + h.charAt(2) + h.charAt(3) + h.charAt(3);
    }
    if (h.charAt(0) !== "#" || h.length !== 7) { return "rgba(47,107,216," + a + ")"; }
    var n = parseInt(h.slice(1), 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }

  function orbAccent() {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue("--accent");
      return (v || "").trim() || "#2f6bd8";
    } catch (e) { return "#2f6bd8"; }
  }

  function orbDraw() {
    var cv = $("orbCanvas");
    if (!cv || !cv.getContext) { return; }
    var ctx = cv.getContext("2d");
    // DPR 封顶 2：3x 屏上画布像素是 3×3 倍，手机上每帧要填 780×780 个点，
    // 而光球本身只有 240px 大 —— 封顶到 2 肉眼看不出差别，填充量少一半以上。
    var dpr = Math.min((typeof window !== "undefined" && window.devicePixelRatio) || 1, 2);
    var w = cv.clientWidth || 260, h = cv.clientHeight || 260;
    var pw = Math.round(w * dpr), ph = Math.round(h * dpr);
    // 只在尺寸真变了才重设（重设会清空画布，每帧都设会闪）
    if (cv.width !== pw || cv.height !== ph) { cv.width = pw; cv.height = ph; }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    var cx = w / 2, cy = h / 2;
    var base = Math.min(w, h) * 0.24;      // 核心球基准半径
    var t = performance.now() / 1000;
    var col = orbAccent();

    // 底光晕：让球"发光"，不是贴纸
    var glow = ctx.createRadialGradient(cx, cy, base * 0.2, cx, cy, base * 2.6);
    glow.addColorStop(0, hexA(col, 0.28));
    glow.addColorStop(1, hexA(col, 0));
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(cx, cy, base * 2.6, 0, Math.PI * 2); ctx.fill();

    // 听：波纹一圈圈往外扩，扩到边就淡掉
    if (VV.state === "listen") {
      for (var i = 0; i < 3; i++) {
        var p = (t * 0.55 + i / 3) % 1;
        ctx.strokeStyle = hexA(col, 0.40 * (1 - p));
        ctx.lineWidth = 2;
        ctx.beginPath(); ctx.arc(cx, cy, base + p * base * 1.9, 0, Math.PI * 2); ctx.stroke();
      }
    }

    // 想：两段弧反向转
    if (VV.state === "think") {
      for (var k = 0; k < 2; k++) {
        var a0 = t * 2.2 + k * Math.PI;
        ctx.strokeStyle = hexA(col, 0.75 - k * 0.35);
        ctx.lineWidth = 3;
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.arc(cx, cy, base + 10 + k * 9, a0, a0 + Math.PI * 0.55);
        ctx.stroke();
      }
    }

    // 核心球：呼吸节奏随状态变（idle 慢而浅 / speak 快而深）
    var amp = 0.06, speed = 0.8;
    if (VV.state === "speak") { amp = 0.20; speed = 5.2; }
    else if (VV.state === "listen") { amp = 0.10; speed = 2.4; }
    else if (VV.state === "think") { amp = 0.04; speed = 1.6; }
    var r0 = base * (1 + Math.sin(t * speed) * amp);

    var core = ctx.createRadialGradient(
      cx - r0 * 0.30, cy - r0 * 0.35, r0 * 0.15, cx, cy, r0);
    core.addColorStop(0, hexA(col, 0.95));
    core.addColorStop(0.65, hexA(col, 0.55));
    core.addColorStop(1, hexA(col, 0.22));
    ctx.fillStyle = core;
    ctx.beginPath(); ctx.arc(cx, cy, r0, 0, Math.PI * 2); ctx.fill();
  }

  // 系统开「减少动态效果」时不要空转 60 帧/秒：手机上有这类设置的人不少，
  // 而连续呼吸/波纹正是最该让的那一类动画。问一次就记住（这个值不常变）。
  var ORB_MOTION = null;

  function orbMotionOK() {
    if (ORB_MOTION !== null) { return ORB_MOTION; }
    var reduce = false;
    try {
      reduce = !!(typeof window !== "undefined" && window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion:reduce)").matches);
    } catch (e) { reduce = false; }
    ORB_MOTION = !reduce;
    return ORB_MOTION;
  }

  function orbKick() {
    // 只在「语音视图可见 + 页面在前台」时才让 rAF 转起来。
    // 以前是永远 60 帧/秒地空转（视图不可见时只是不画），手机上等于切到
    // 别的 tab 后还在后台叫醒渲染器 —— 看不见的动画不该继续吃电。
    var v = $("viewVoice");
    var on = !!(v && v.classList.contains("on"));
    var hidden = typeof document !== "undefined" && document.hidden;
    if (!on || hidden) { return; }
    if (typeof requestAnimationFrame !== "function" || !orbMotionOK()) {
      try { orbDraw(); } catch (e) { /* 画布不可用就只画这一帧 */ }
      return;
    }
    if (!VV.raf) { VV.raf = requestAnimationFrame(orbLoop); }
  }

  function orbLoop() {
    VV.raf = 0;
    var v = $("viewVoice");
    var on = !!(v && v.classList.contains("on"));
    var hidden = typeof document !== "undefined" && document.hidden;
    // 不可见就停在最后一帧；切回语音页 / 回到前台由 orbKick 重新点火。
    if (!on || hidden) { return; }
    // 画布不可用（离线 canvas mock / 极小窗口）时只跳过这一帧，
    // 绝不让光球把整个视图带崩——语音功能不依赖它。
    try { orbDraw(); } catch (e) { /* 跳过本帧 */ }
    // 门禁的模拟 DOM 里没有 requestAnimationFrame：不循环，也不抛
    if (typeof requestAnimationFrame === "function" && orbMotionOK()) {
      VV.raf = requestAnimationFrame(orbLoop);
    }
  }

  function setOrbState(s) {
    VV.state = s;
    var hint = $("vvHint");
    if (hint && !hint.dataset.err) { hint.textContent = ORB_LABEL[s] || s; }
    // 静态模式下状态变了要补画一帧：否则「听/想/说」的弧线永远停在第一帧。
    if (!orbMotionOK()) { try { orbDraw(); } catch (e) { /* 画布不可用 */ } }
  }

  function vvSub(text) {
    var n = $("vvSub");
    if (n) { n.textContent = text || ""; }
  }

  function vvHint(text, isErr) {
    var n = $("vvHint");
    if (!n) { return; }
    n.textContent = text || "";
    n.style.color = isErr ? "var(--danger)" : "";
    if (isErr) { n.dataset.err = "1"; } else { delete n.dataset.err; }
  }

  function vvFail(msg) {
    vvHint("✕ " + msg, true);
    setOrbState("idle");
    $("vvMic").classList.remove("rec");
    VV.busy = false;
  }

  /* ---- 录音 ---- */

  function vvCloseRec() {
    try { if (VV.node) { VV.node.disconnect(); } } catch (e) { /* 已断 */ }
    try { if (VV.src) { VV.src.disconnect(); } } catch (e) { /* 已断 */ }
    try { if (VV.stream) { VV.stream.getTracks().forEach(function (tr) { tr.stop(); }); } } catch (e) { /* 已停 */ }
    try { if (VV.ac && VV.ac.close) { VV.ac.close(); } } catch (e) { /* 已关 */ }
    VV.node = VV.src = VV.stream = VV.ac = null;
  }

  function vvStartRec() {
    if (VV.state === "listen") { return vvStopRec(); }
    if (VV.busy) { return; }
    if (!requireToken()) { return; }
    // 正在说话就打断——语音交互里「不想听了」必须立刻生效
    if (VV.audio) { try { VV.audio.pause(); } catch (e) { /* 已停 */ } VV.audio = null; }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      return vvFail("这个窗口拿不到麦克风接口（navigator.mediaDevices 缺失）");
    }
    navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true }
    }).then(function (stream) {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) {
        stream.getTracks().forEach(function (tr) { tr.stop(); });
        return vvFail("这个窗口没有 AudioContext，录不了音");
      }
      VV.stream = stream;
      VV.ac = new AC();
      VV.sampleRate = VV.ac.sampleRate || 48000;
      VV.src = VV.ac.createMediaStreamSource(stream);
      VV.node = VV.ac.createScriptProcessor(4096, 1, 1);
      VV.chunks = [];
      VV.node.onaudioprocess = function (ev) {
        VV.chunks.push(new Float32Array(ev.inputBuffer.getChannelData(0)));
      };
      VV.src.connect(VV.node);
      VV.node.connect(VV.ac.destination);
      VV.t0 = Date.now();
      setOrbState("listen");
      vvSub("在听……说完点一下麦克风。");
      vvHint("麦克风已开（采样率 " + VV.sampleRate + " Hz）");
      $("vvMic").classList.add("rec");
      // 60 秒兜底：忘了停就一直录会吃满内存
      clearTimeout(VV.timer);
      VV.timer = setTimeout(function () {
        if (VV.state === "listen") { vvStopRec(); }
      }, 60000);
    }).catch(function (e) {
      var n = (e && e.name) || "Error";
      var why = n === "NotAllowedError"
        ? "麦克风被拒绝：允许后重试（地址栏旁的权限图标）"
        : n === "NotFoundError" ? "系统里找不到麦克风设备"
          : n === "NotReadableError" ? "麦克风被别的程序占着"
            : ((e && e.message) || String(e));
      vvFail("拿不到麦克风：" + why);
    });
  }

  // 48k → 16k：取平均而不是抽点，避免混叠
  function vvDown(buf, from, to) {
    if (!to || to >= from) { return buf; }
    var ratio = from / to;
    var n = Math.floor(buf.length / ratio);
    var out = new Float32Array(n);
    for (var i = 0; i < n; i++) {
      var a = Math.floor(i * ratio);
      var b = Math.min(Math.floor((i + 1) * ratio), buf.length);
      var s = 0;
      for (var j = a; j < b; j++) { s += buf[j]; }
      out[i] = s / Math.max(1, b - a);
    }
    return out;
  }

  function vvEncodeWav(samples, rate) {
    var n = samples.length;
    var ab = new ArrayBuffer(44 + n * 2);
    var dv = new DataView(ab);
    function ws(off, s) {
      for (var i = 0; i < s.length; i++) { dv.setUint8(off + i, s.charCodeAt(i)); }
    }
    ws(0, "RIFF"); dv.setUint32(4, 36 + n * 2, true); ws(8, "WAVE");
    ws(12, "fmt "); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true);
    dv.setUint16(22, 1, true); dv.setUint32(24, rate, true);
    dv.setUint32(28, rate * 2, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
    ws(36, "data"); dv.setUint32(40, n * 2, true);
    for (var i = 0; i < n; i++) {
      var v = Math.max(-1, Math.min(1, samples[i]));
      dv.setInt16(44 + i * 2, v < 0 ? v * 0x8000 : v * 0x7fff, true);
    }
    return new Blob([ab], { type: "audio/wav" });
  }

  function vvStopRec() {
    if (VV.state !== "listen") { return Promise.resolve(null); }
    clearTimeout(VV.timer);
    var total = 0;
    VV.chunks.forEach(function (c) { total += c.length; });
    var sr = VV.sampleRate || 48000;
    var pcm = new Float32Array(total);
    var off = 0;
    VV.chunks.forEach(function (c) { pcm.set(c, off); off += c.length; });
    VV.chunks = [];
    vvCloseRec();
    $("vvMic").classList.remove("rec");
    var durMs = Date.now() - VV.t0;

    if (!total) { vvFail("没录到声音（0 个采样点）：检查系统默认输入设备"); return Promise.resolve(null); }
    if (durMs < 400) { vvFail("录得太短（" + durMs + "ms），再说一次"); return Promise.resolve(null); }

    vvHint("录到 " + (durMs / 1000).toFixed(1) + " 秒，送回本机识别……");
    return Promise.resolve(vvEncodeWav(vvDown(pcm, sr, 16000), 16000)).then(function (blob) {
      return vvRecognize(blob);
    }).then(function (d) {
      var text = (d.text || "").trim();
      if (!text) { throw new Error("识别结果为空（后端没听出字来）"); }
      vvSub(text);
      vvHint("识别：" + (d.meta && d.meta.backend ? d.meta.backend : "whisper"));
      return vvAsk(text);
    }).catch(function (e) {
      vvFail(e.message || String(e));
    });
  }

  /* ---- 后端三趟：识别 → 对话(SSE) → 合成 ---- */

  function vvRecognize(blob) {
    setOrbState("think");
    vvSub("……");
    return fetch("/api/voice/recognize", {
      method: "POST",
      headers: { "X-Fleet-Token": TOKEN, "Content-Type": "audio/wav" },
      body: blob,
      cache: "no-store"
    }).then(function (r) {
      return r.text().then(function (txt) {
        var d = null;
        try { d = JSON.parse(txt); } catch (e) { d = null; }
        if (!r.ok || !d || !d.ok) {
          throw new Error("识别失败（HTTP " + r.status + "）："
            + ((d && d.err) || txt.slice(0, 160) || "无响应体"));
        }
        return d;
      });
    });
  }

  // 收集 SSE 的完整回答文本（不往 chat 视图渲染，两个视图互不污染）
  function vvAsk(prompt) {
    VV.busy = true;
    setOrbState("think");
    return fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Fleet-Token": TOKEN },
      body: JSON.stringify({ prompt: prompt }),
      cache: "no-store"
    }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          var why = t;
          try { why = JSON.parse(t).err || t; } catch (e) { /* 原样带出 */ }
          throw new Error(why || ("HTTP " + r.status));
        });
      }
      var reader = r.body.getReader();
      var dec = new TextDecoder("utf-8");
      var buf = "", text = "", err = "";
      function handle(frame) {
        if (!frame) { return; }
        frame.split("\n").forEach(function (line) {
          if (line.indexOf("data:") !== 0) { return; }
          var payload = line.slice(5).trim();
          if (!payload) { return; }
          var ev = null;
          try { ev = JSON.parse(payload); } catch (e) { return; }
          if (ev.type === "line" && ev.text) {
            text += ev.text;
            vvSub(text);              // 边收边显示，不等全说完
          } else if (ev.type === "error") {
            err = ev.err || "后端报了错但没给原因";
          }
        });
      }
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) { handle(buf); return; }
          buf += dec.decode(chunk.value, { stream: true });
          var parts = buf.split("\n\n");
          buf = parts.pop();
          parts.forEach(handle);
          return pump();
        });
      }
      return pump().then(function () {
        if (err) { throw new Error(err); }
        if (!text.trim()) { throw new Error("模型没返回任何文字"); }
        return text.trim();
      });
    });
  }

  function vvSpeak(text) {
    setOrbState("speak");
    return fetch("/api/voice/say", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Fleet-Token": TOKEN },
      body: JSON.stringify({ text: text }),
      cache: "no-store"
    }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          var why = t;
          try { why = JSON.parse(t).err || t; } catch (e) { /* 原样带出 */ }
          throw new Error("合成失败（HTTP " + r.status + "）：" + (why || "").slice(0, 160));
        });
      }
      var backend = r.headers.get("X-Voice-Backend") || "?";
      var card = r.headers.get("X-Voice-Card") || "默认";
      vvHint("出声：" + backend + " · 卡 " + card);
      return r.blob();
    }).then(function (blob) {
      return new Promise(function (resolve, reject) {
        var url = URL.createObjectURL(blob);
        var a = new Audio(url);
        VV.audio = a;
        a.onended = function () {
          URL.revokeObjectURL(url);
          VV.audio = null;
          resolve(true);
        };
        a.onerror = function () {
          URL.revokeObjectURL(url);
          VV.audio = null;
          reject(new Error("播放失败：音频解不开（格式 " + (blob.type || "未知") + "）"));
        };
        var p = a.play();
        if (p && p.catch) {
          p.catch(function (e) {
            reject(new Error("播放被拦：" + ((e && e.message) || "浏览器要求先有一次用户操作")));
          });
        }
      });
    });
  }

  // 一轮完整对话：文字进 → 文字 + 出声
  function vvTurn(text) {
    if (VV.busy) { return; }
    vvFail("");                    // 清掉上一条错误提示
    vvHint(ORB_LABEL.think || "");
    vvAsk(text).then(function (answer) {
      vvSub(answer);
      return vvSpeak(answer);
    }).then(function () {
      VV.busy = false;
      setOrbState("idle");
      if (VV.hands) {
        // 免手：说完自动回到听
        setTimeout(function () { if (VV.hands && VV.state === "idle") { vvStartRec(); } }, 260);
      }
    }).catch(function (e) {
      vvFail(e.message || String(e));
    });
  }

  function initVoice() {
    if (!$("viewVoice")) { return; }
    $("vvMic").addEventListener("click", function () { vvStartRec(); });
    $("vvSend").addEventListener("click", function () {
      var inp = $("vvInput");
      var t = (inp.value || "").trim();
      if (!t) { vvHint("输入框是空的", true); return; }
      inp.value = "";
      vvSub(t);
      vvTurn(t);
    });
    $("vvInput").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        $("vvSend").click();
      }
    });
    $("vvHands").addEventListener("click", function () {
      VV.hands = !VV.hands;
      $("vvHands").classList.toggle("on", VV.hands);
      vvHint(VV.hands ? "免手已开：说完自动再听" : "免手已关");
      if (VV.hands && VV.state === "idle") { vvStartRec(); }
    });
    orbKick();
  }

  /* ------------------------------------------------------------------ 视图切换 */
  function showView(name, title) {
    VIEW_NOW = name;
    $("viewChat").classList.toggle("on", name === "chat");
    $("viewAssets").classList.toggle("on", name === "assets");
    $("viewCrew").classList.toggle("on", name === "crew");
    if ($("viewCompute")) { $("viewCompute").classList.toggle("on", name === "compute"); }
    if ($("viewVoice")) { $("viewVoice").classList.toggle("on", name === "voice"); }
    if ($("viewPhone")) { $("viewPhone").classList.toggle("on", name === "phone"); }
    // 离开遥控页就停连播：没人看的页面不该每秒向手机要一次截图。
    // 连接本身保留（不动 PHONE.connected），回来接着用。
    if (name !== "phone") { phoneStream(false); }
    if (title) { $("viewTitle").textContent = title; }
    mobNavMark(name);
    // 光球在离开语音页时会停表（见 orbLoop），切回来要重新点火。
    if (name === "voice") { orbKick(); }
  }

  /* ==================================================================
     手机端外壳（2026-12-15）
     ------------------------------------------------------------------
     这一页会被手机浏览器直接打开（`--lan` 局域网模式、`--link` 的 adb reverse
     都是给手机用的入口）。三栏在 412px 宽的手机上装不下，CSS 只能决定
     「装不下时怎么摆」，决定不了「什么时候拉开、点哪里收回」。这一层管这件事：

       · ☰ 拉出左栏抽屉；遮罩 / ✕ / 选中某个导航项 —— 三种都能收回
       · 底部导航「设备」拉出右栏抽屉，再点一下收回
       · 抽屉开着时遮罩挡住主区（手机上误触主区比多一次点击难受得多）
       · 转屏 / 桌面缩窗跨过断点时把抽屉状态清干净，不留半开的栏

     状态全落在 CSS 类（.mob-open / hidden）上，没有内联样式：样式仍只有一份。
     桌面上这些类不产生任何效果（位移规则写在媒体查询里），所以不用分支判断。
     ================================================================== */
  // 与 app.css 的手机壳断点保持一致：横屏手机（844×390）宽度超过 820，
  // 但 app.css 用「(max-height:520px) and (pointer:coarse)」也进了手机壳；
  // 这里若只认宽度，CSS 已成手机形态、JS 却仍按桌面跑（不省 /api/host、
  // 跨断点也不收抽屉）。两处必须同一条件。
  var MOB_MQ = "(max-width:820px), (max-height:520px) and (pointer:coarse)";

  function isMob() {
    // 门禁的假 DOM 里没有 window：这里自己判存在，不靠调用方兜底。
    if (typeof window === "undefined" || !window.matchMedia) { return false; }
    try { return !!window.matchMedia(MOB_MQ).matches; } catch (e) { return false; }
  }

  function qSide() { return document.querySelector(".sidebar"); }

  function drawerOpen(which) {
    var n = (which === "dev") ? $("devPanel") : qSide();
    return !!(n && n.classList.contains("mob-open"));
  }

  function mobScrim() {
    var s = $("scrim");
    if (!s) { return; }
    s.hidden = !(drawerOpen("side") || drawerOpen("dev"));
  }

  function mobNavMark(view) {
    var nav = $("mobNav");
    if (!nav) { return; }
    Array.prototype.forEach.call(nav.querySelectorAll(".mb"), function (b) {
      var on = !!view && b.getAttribute("data-view") === view;
      b.classList.toggle("on", on);
      if (on) { b.setAttribute("aria-current", "page"); }
      else { b.removeAttribute("aria-current"); }
    });
  }

  function openSide(on) {
    var side = qSide();
    if (!side) { return; }
    side.classList.toggle("mob-open", !!on);
    // 手机上的「收起左栏」就是抽屉本身：桌面留下的 collapsed 必须清掉，
    // 否则抽屉拉开是一条空栏（collapsed 把所有子元素 display:none 了）。
    if (on) { side.classList.remove("collapsed"); }
    var menu = $("mobMenu");
    if (menu) { menu.setAttribute("aria-expanded", on ? "true" : "false"); }
    mobScrim();
  }

  function openDev(on) {
    var d = $("devPanel");
    if (!d) { return; }
    d.classList.toggle("mob-open", !!on);
    if (on) {
      // 手机开机时不拉设备页（见 bootstrap）：第一次拉开抽屉才去取真数据，
      // 省一次 /api/host 和一张屏幕大图。
      loadHost();
      mobNavMark("device");
    } else {
      mobNavMark(VIEW_NOW);
    }
    mobScrim();
  }

  function closeDrawers() {
    var side = qSide();
    if (side) { side.classList.remove("mob-open"); }
    if ($("devPanel")) { $("devPanel").classList.remove("mob-open"); }
    var menu = $("mobMenu");
    if (menu) { menu.setAttribute("aria-expanded", "false"); }
    mobScrim();
    mobNavMark(VIEW_NOW);
  }

  function sbItemFor(view) {
    var all = document.querySelectorAll(".sb-item"), i;
    for (i = 0; i < all.length; i++) {
      if (all[i].getAttribute("data-view") === view) { return all[i]; }
    }
    return null;
  }

  /* ------------------------------------------------------------------ 算力
     谁来算这件事。

     为什么它配得上一个独立页面：在这之前「算力」是散在四个环境变量里的
     实现细节（决策 `AT_DECIDER_URL` / 对话 `ai_backends` / 看图 `providers` /
     语音另有一处），桌面上一个都看不见、改不了。于是「本地小模型 58 选 1
     要 52.9 秒」这个**物理限制**被当成**能力上限**，一路去抠模型、抠分域。

     实测对照（同一句问句、同样 58 个工具）：
       本地 Qwen3.5-2B · 核显 CPU   2874 tokens / 52.9 秒 / 超时
       外接 zen-gate（本机 8787）   3249 tokens /  1.9 秒 / 选对
     ⇒ 差的不是模型智力，是算力选错了。这一页就是让「选算力」这件事可见、可改。

     三条界面纪律：
       ① 每个按钮都真发请求，没有一个是装饰；
       ② 「测一下」显示的是**真耗时和真模型名**（网关会把模型名重映射，
          所以要把实际跑的那个也显示出来，否则用户以为自己在用另一个模型）；
       ③ key 只显示末四位，输入框永远不预填真 key —— 能看见就等于落进了
          浏览器缓存和截图。 */
  var COMPUTE = { data: null, busy: "" };

  function loadCompute() {
    var body = $("computeBody");
    if (!body) { return; }
    body.textContent = "";
    body.appendChild(el("div", "creason", "读取中…"));
    api("/api/compute").then(function (d) {
      if (!d || !d.ok) { renderTabErr(body, (d && d.err) || "读不到算力配置"); return; }
      COMPUTE.data = d;
      renderCompute(body, d);
    }).catch(function (e) {
      renderTabErr(body, "读取算力配置失败：" + e);
    });
  }

  function computeBadge(ep) {
    // 四种状态必须区分开：「没测过」不等于「不通」。
    // 把没测过画成红的，用户会以为坏了；画成绿的，用户会以为好了。
    if (COMPUTE.busy === ep.id) { return el("span", "cpill wait", "测试中…"); }
    if (ep.ok === true && ep.err) { return el("span", "cpill warn", "通了但可疑"); }
    if (ep.ok === true) { return el("span", "cpill ok", "通 " + (ep.ms || 0) + "ms"); }
    if (ep.ok === false) { return el("span", "cpill bad", "不通"); }
    return el("span", "cpill idle", "没测过");
  }

  function renderCompute(body, d) {
    body.textContent = "";

    /* ---- ① 用途路由：每个用途现在走哪个 ---- */
    var routeBox = el("div", "croute");
    routeBox.appendChild(el("div", "crtitle",
      "现在谁在算什么（点一下可以换）"));
    var eps = d.endpoints || [];
    var usable = eps.filter(function (e) { return e.ready; });

    Object.keys(d.routes || {}).forEach(function (p) {
      var r = d.routes[p];
      var line = el("div", "crline");
      line.appendChild(el("span", "crname", r.label || p));
      var sel = document.createElement("select");
      sel.className = "crsel";
      // axe 要求表单控件有可访问名称：紧挨着的 .crname 是视觉标签，
      // 但它跟 select 没有关联（没有 label/for，也没包在一起），所以在
      // 屏幕阅读器里这四个下拉全是「组合框」。用 aria-label 绑上用途名。
      sel.setAttribute("aria-label", (r.label || p) + " —— 走哪个算力");
      var optAuto = document.createElement("option");
      optAuto.value = "";
      optAuto.textContent = "自动（免 key 优先）";
      sel.appendChild(optAuto);
      usable.forEach(function (e) {
        var o = document.createElement("option");
        o.value = e.id;
        o.textContent = e.title;
        sel.appendChild(o);
      });
      sel.value = r.pinned || "";
      sel.addEventListener("change", function () {
        api("/api/compute/route", { method: "POST",
          body: { purpose: p, id: sel.value } }).then(function (res) {
          if (!res || !res.ok) { toast((res && res.err) || "切换失败", true); return; }
          COMPUTE.data.routes = res.routes;
          toast("「" + (r.label || p) + "」已改走 " +
            (sel.value || "自动"));
          renderCompute(body, COMPUTE.data);
        }).catch(function (e) { toast("切换失败：" + e, true); });
      });
      line.appendChild(sel);
      // 「实际会走谁」要说出来：用户选了 A、但 A 没 key 时路由会退回自动，
      // 只显示选中的值会让人以为已经生效了。
      var actual = el("span", "crnow",
        r.endpoint ? ("→ " + r.title) : "→ （没有可用端点）");
      if (!r.endpoint) { actual.className = "crnow bad"; }
      line.appendChild(actual);
      routeBox.appendChild(line);
    });
    body.appendChild(routeBox);

    /* ---- ② 端点清单 ---- */
    var list = el("div", "cgrid");
    eps.forEach(function (ep) {
      var card = el("div", "card ccard");
      if (!ep.ready) { card.classList.add("off"); }

      var top = el("div", "ctop");
      top.appendChild(el("span", "cname", ep.title));
      if (ep.builtin) { top.appendChild(el("span", "ctag", "内置")); }
      if (ep.need_key && !ep.has_key) { top.appendChild(el("span", "ctag warn", "缺 key")); }
      top.appendChild(el("span", "grow"));
      top.appendChild(computeBadge(ep));
      card.appendChild(top);

      card.appendChild(el("div", "curl", ep.base_url));
      if (ep.model) {
        card.appendChild(el("div", "cmeta2", "配置模型：" + ep.model));
      }
      // 网关会把模型名重映射（实测：配 flint-40b-free，实际跑 reflection/beam-free）。
      // 不显示出来的话，用户以为自己在用一个模型，其实在跑另一个。
      if (ep.seen_model && ep.seen_model !== ep.model) {
        card.appendChild(el("div", "cmeta2 warn",
          "实际跑的是：" + ep.seen_model));
      }
      if (ep.note) { card.appendChild(el("div", "cdesc", ep.note)); }
      if (ep.err) { card.appendChild(el("div", "creason", ep.err)); }

      var ops = el("div", "cops");

      var btnProbe = el("button", "hbtn",
        ep.ok === null ? "测一下" : "再测");
      btnProbe.addEventListener("click", function () {
        COMPUTE.busy = ep.id;
        renderCompute(body, COMPUTE.data);
        api("/api/compute/probe", { method: "POST", body: { id: ep.id } })
          .then(function (res) {
            COMPUTE.busy = "";
            var r = (res && res.result) || {};
            // 外层 ok 是「请求处理成功」，内层 r.ok 才是「端点真算出了东西」。
            // 混起来会变成：端点 401，界面却弹「成功」。
            if (!res || !res.ok) { toast((res && res.err) || "探测请求失败", true); }
            else if (r.ok && !r.err) {
              toast(ep.title + " 通了：" + (r.ms || 0) + "ms，模型 " +
                (r.model || "未报") + "，" + (r.prompt_tokens || 0) + " tokens");
            } else if (r.ok) {
              toast(ep.title + " 通了但可疑：" + (r.err || ""), true);
            } else {
              toast(ep.title + " 不通：" + (r.err || "原因未知"), true);
            }
            loadCompute();
          }).catch(function (e) {
            COMPUTE.busy = ""; toast("探测失败：" + e, true); loadCompute();
          });
      });
      ops.appendChild(btnProbe);

      // key：需要鉴权的端点才出现输入框。**不预填**，只提示已有末四位。
      if (ep.need_key) {
        var kin = document.createElement("input");
        kin.className = "ckey";
        kin.type = "password";
        kin.setAttribute("aria-label", ep.title + " 的密钥（只回末四位）");
        kin.placeholder = ep.has_key ? ("已存 " + ep.key_hint + "，改就重填")
          : "填 key（sk-… / ofm-…）";
        kin.autocomplete = "off";
        ops.appendChild(kin);

        var btnSave = el("button", "hbtn", "保存");
        btnSave.addEventListener("click", function () {
          var v = kin.value.trim();
          if (!v) { toast("输入框是空的；要清掉 key 请点「清空 key」", true); return; }
          api("/api/compute/save", { method: "POST",
            body: { id: ep.id, base_url: ep.base_url, need_key: true, key: v } })
            .then(function (res) {
              if (!res || !res.ok) { toast((res && res.err) || "保存失败", true); return; }
              kin.value = "";
              toast("已保存（key 落在本机 keys 文件里，不回传界面）");
              loadCompute();
            }).catch(function (e) { toast("保存失败：" + e, true); });
        });
        ops.appendChild(btnSave);

        if (ep.has_key) {
          var btnClear = el("button", "hbtn danger", "清空 key");
          btnClear.addEventListener("click", function () {
            api("/api/compute/save", { method: "POST",
              body: { id: ep.id, base_url: ep.base_url, need_key: true, key: "" } })
              .then(function (res) {
                if (!res || !res.ok) { toast((res && res.err) || "清空失败", true); return; }
                toast("已清空");
                loadCompute();
              }).catch(function (e) { toast("清空失败：" + e, true); });
          });
          ops.appendChild(btnClear);
        }
      }

      if (!ep.builtin) {
        var btnDel = el("button", "hbtn danger", "删除");
        btnDel.addEventListener("click", function () {
          api("/api/compute/delete", { method: "POST", body: { id: ep.id } })
            .then(function (res) {
              if (!res || !res.ok) { toast((res && res.err) || "删除失败", true); return; }
              toast("已删除");
              loadCompute();
            }).catch(function (e) { toast("删除失败：" + e, true); });
        });
        ops.appendChild(btnDel);
      }

      card.appendChild(ops);
      list.appendChild(card);
    });
    body.appendChild(list);

    /* ---- ③ 加一个自己的端点 ---- */
    var addBox = el("div", "cadd");
    addBox.appendChild(el("div", "crtitle",
      "接一个别的算力（任何 OpenAI 兼容端点都行）"));
    var f1 = document.createElement("input");
    f1.className = "cin"; f1.placeholder = "id（英文，如 relay）";
    f1.setAttribute("aria-label", "新端点 id");
    var f2 = document.createElement("input");
    // placeholder 里刻意不写完整绝对 URL：门禁 ⑥「前端不许有外链」
    // 是拿字符串字面量判的（只剔注释，不剔属性值）。那是一道**对的**防线
    // （断网可用、不偷偷外传），所以要么别写 URL，要么改门禁——改门禁更坏。
    f2.className = "cin grow"; f2.placeholder = "base_url（写到 /v1 为止，例如 api.deepseek.com/v1）";
    f2.setAttribute("aria-label", "新端点 base_url");
    var f3 = document.createElement("input");
    f3.className = "cin"; f3.placeholder = "模型名（可留空）";
    f3.setAttribute("aria-label", "新端点模型名");
    var f4 = document.createElement("input");
    f4.className = "cin"; f4.type = "password"; f4.placeholder = "key（免 key 就留空）";
    f4.setAttribute("aria-label", "新端点密钥");
    var f5 = document.createElement("input");
    f5.className = "cin"; f5.type = "checkbox"; f5.id = "addNeedKey";
    var f5lab = el("label", "clab");
    f5lab.htmlFor = "addNeedKey";
    f5lab.appendChild(f5);
    f5lab.appendChild(document.createTextNode("需要 key"));
    var btnAdd = el("button", "hbtn go", "添加并测试");
    btnAdd.addEventListener("click", function () {
      var id = f1.value.trim();
      var base = f2.value.trim();
      if (!id || !base) { toast("id 和 base_url 必填", true); return; }
      api("/api/compute/save", { method: "POST", body: {
        id: id, title: id, base_url: base, model: f3.value.trim(),
        need_key: f5.checked, key: f4.value.trim()
      } }).then(function (res) {
        if (!res || !res.ok) { toast((res && res.err) || "添加失败", true); return; }
        // 加完立刻测一次：让「加进来了」和「它能用」在同一秒里见分晓，
        // 否则用户加完以为能用了，等真用的时候才发现 401。
        return api("/api/compute/probe", { method: "POST", body: { id: id } })
          .then(function (pr) {
            var r = (pr && pr.result) || {};
            if (r.ok && !r.err) { toast(id + " 已添加并接通：" + (r.ms || 0) + "ms"); }
            else { toast(id + " 已添加，但没通：" + (r.err || "原因未知"), true); }
            loadCompute();
          });
      }).catch(function (e) { toast("添加失败：" + e, true); });
    });
    addBox.appendChild(f1);
    addBox.appendChild(f2);
    addBox.appendChild(f3);
    addBox.appendChild(f4);
    addBox.appendChild(f5lab);
    addBox.appendChild(btnAdd);
    body.appendChild(addBox);

    /* ---- ④ 坦白 key 存在哪 ---- */
    // 用户的 key 是真落盘的。藏这个事实比说清楚更危险 ——
    // `snapshot()` 那次「注释写不落盘、实际落盘」的教训就在这个仓库里。
    var foot = el("div", "creason",
      "key 存在本机：" + (d.keys_path || "?") +
      "（配置在 " + (d.conf_path || "?") + "）。只在本机使用，不上传；" +
      "界面只显示末四位，回包从不含完整 key。");
    body.appendChild(foot);
  }

  /* ------------------------------------------------------------------ 遥控手机
     主人直接把第二台手机当显示屏用：这边看画面，点哪算哪。

     为什么走 /pair 中继而不是 adb：adb 要数据线、要开调试、换台机器还得重配；
     配对通道是手机自己出站连中继，电脑只要地址 / 房间 / 密钥。

     三条界面纪律（和算力页同一套）：
       ① 画面必须是手机真的截出来的：取不到就报错，不拿上一帧假装还活着；
       ② 坐标**按当前实际渲染尺寸换算**（图片显示尺寸 ≠ 手机分辨率），
          所以窗口怎么缩放都对得上；
       ③ 连播只负责刷新画面，绝不替你点 —— 点、键位、打字都是显式动作。
  */
  var PHONE = {
    cfg: { url: "", room: "", secret: "" },
    scr: { w: 0, h: 0 },
    connected: false,
    connecting: false,
    streaming: false,
    busy: false,
    fail: 0,
    ms: 0,
    timer: null,
    built: false,
    fromStore: false
  };
  var PHONE_CFG_KEY = "fleet.phone.cfg";

  function phoneLoadCfg() {
    try {
      var raw = localStorage.getItem(PHONE_CFG_KEY);
      if (!raw) { return false; }
      var o = JSON.parse(raw);
      PHONE.cfg.url = o.url || "";
      PHONE.cfg.room = o.room || "";
      PHONE.cfg.secret = o.secret || "";
      return true;
    } catch (e) { return false; }   // 本地配置坏了就当没有，不拿坏值去连
  }

  function phoneSaveCfg() {
    try { localStorage.setItem(PHONE_CFG_KEY, JSON.stringify(PHONE.cfg)); }
    catch (e) { /* 存不了不影响本次连接，只是下次要重填 */ }
  }

  function phoneStat(msg, isErr) {
    var s = $("phoneStat");
    if (!s) { return; }
    s.textContent = msg || "";
    s.classList.toggle("err", !!isErr);
  }

  function loadPhoneRemote() {
    var body = $("phoneBody");
    if (!body || PHONE.built) { return; }
    PHONE.fromStore = phoneLoadCfg();
    phoneBuild(body);
    PHONE.built = true;
    var rf = $("phoneRefresh");
    if (rf) {
      rf.addEventListener("click", function () {
        if (!PHONE.connected) { phoneStat("还没连上手机", true); return; }
        phoneShotNow();
      });
    }
  }

  function phoneBuild(body) {
    body.textContent = "";

    var cfg = el("div", "phone-cfg");
    var iUrl = document.createElement("input");
    iUrl.className = "cin"; iUrl.id = "phoneUrl";
    iUrl.placeholder = "中继地址（wss://主机，路径空着会自动补 /pair）";
    iUrl.setAttribute("aria-label", "中继地址");
    iUrl.value = PHONE.cfg.url;
    var iRoom = document.createElement("input");
    iRoom.className = "cin"; iRoom.id = "phoneRoom";
    iRoom.placeholder = "房间号（room）";
    iRoom.setAttribute("aria-label", "配对房间号");
    iRoom.value = PHONE.cfg.room;
    var iSec = document.createElement("input");
    iSec.className = "cin"; iSec.id = "phoneSecret"; iSec.type = "password";
    iSec.placeholder = "配对密钥（secret）";
    iSec.setAttribute("aria-label", "配对密钥");
    iSec.value = PHONE.cfg.secret;
    var bConn = el("button", "hbtn go", "连接");
    bConn.addEventListener("click", phoneConnect);
    var bDisc = el("button", "hbtn", "断开");
    bDisc.addEventListener("click", phoneDisconnect);
    var bAuto = el("button", "hbtn", "连播：关");
    bAuto.id = "phoneAuto";
    bAuto.addEventListener("click", function () {
      if (!PHONE.connected) { phoneStat("先连上手机再开连播", true); return; }
      phoneStream(!PHONE.streaming);
    });
    cfg.appendChild(iUrl);
    cfg.appendChild(iRoom);
    cfg.appendChild(iSec);
    cfg.appendChild(bConn);
    cfg.appendChild(bDisc);
    cfg.appendChild(bAuto);
    body.appendChild(cfg);

    var stat = el("div", "phone-stat", "还没连。填好后点「连接」。");
    stat.id = "phoneStat";
    body.appendChild(stat);

    var screen = el("div", "phone-screen");
    screen.id = "phoneScreen";
    var hint = el("div", "empty",
      "连上后这里显示手机当前画面：点一下=点屏幕，按住=长按，拖动=滑动。");
    hint.id = "phoneEmpty";
    var img = document.createElement("img");
    img.id = "phoneImg";
    img.alt = "手机当前画面";
    img.hidden = true;
    screen.appendChild(hint);
    screen.appendChild(img);
    body.appendChild(screen);
    phoneBindGesture(img);

    var row = el("div", "phone-row");
    [["返回", "back"], ["桌面", "home"], ["任务", "recents"], ["通知", "notifications"]]
      .forEach(function (k) {
        var b = el("button", "hbtn", k[0]);
        b.addEventListener("click", function () { phoneAct("self_ui_key", { key: k[1] }); });
        row.appendChild(b);
      });
    var tInp = document.createElement("input");
    tInp.className = "cin"; tInp.id = "phoneText";
    tInp.placeholder = "往手机当前输入框打字…";
    tInp.setAttribute("aria-label", "发送到手机的文字");
    tInp.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") { phoneSendText(); }
    });
    var bSend = el("button", "hbtn go", "发送文字");
    bSend.addEventListener("click", phoneSendText);
    row.appendChild(tInp);
    row.appendChild(bSend);
    body.appendChild(row);

    body.appendChild(el("div", "phone-legend",
      "点击 = 点屏幕 · 按住 ≥0.6 秒 = 长按 · 拖动 = 滑动。" +
      " 画面来自手机自己的无障碍截图（Android 11+），每帧重新取。"));

    // 没存过本地配置时，用后端读到的环境变量预填一次。
    // 拿不到不算错：用户自己填也一样能用。
    api("/api/phone/config").then(function (d) {
      if (!d || PHONE.fromStore) { return; }
      if (!iUrl.value && d.url) { iUrl.value = d.url; }
      if (!iRoom.value && d.room) { iRoom.value = d.room; }
      if (!iSec.value && d.secret) { iSec.value = d.secret; }
      if (iUrl.value) { phoneStat("已按中继配置预填，点「连接」即可。"); }
    }).catch(function () { /* 没有默认值不算错 */ });
  }

  function phoneCall(tool, args) {
    return api("/api/phone/mcp", {
      method: "POST",
      body: {
        url: PHONE.cfg.url, room: PHONE.cfg.room, secret: PHONE.cfg.secret,
        tool: tool, args: args || {}
      }
    });
  }

  function phoneParseScreen(text) {
    var m = /屏幕\s*[:：]\s*(\d+)\s*[×x]\s*(\d+)/.exec(text || "");
    if (!m) { return null; }
    var w = parseInt(m[1], 10), h = parseInt(m[2], 10);
    if (!w || !h) { return null; }
    return { w: w, h: h };
  }

  function phoneConnect() {
    if (PHONE.connecting) { return; }
    var url = $("phoneUrl").value.trim();
    var room = $("phoneRoom").value.trim();
    var secret = $("phoneSecret").value.trim();
    if (!url || !room || !secret) {
      phoneStat("中继地址 / 房间 / 密钥三项都要填（手机「远程控制台」里是同一组）", true);
      return;
    }
    PHONE.cfg = { url: url, room: room, secret: secret };
    phoneSaveCfg();
    phoneStream(false);
    PHONE.connected = false;
    PHONE.connecting = true;
    phoneStat("正在连手机（首次要握手，约 1–3 秒）…");
    phoneCall("self_status", {}).then(function (r) {
      PHONE.connecting = false;
      if (!r || !r.ok) { throw new Error((r && r.err) || "手机没回状态"); }
      var scr = phoneParseScreen(r.text);
      if (!scr) {
        throw new Error("读不出屏幕分辨率：" + String(r.text || "").slice(0, 120));
      }
      PHONE.scr = scr;
      PHONE.connected = true;
      PHONE.fail = 0;
      phoneStat("已连接 · 屏幕 " + scr.w + "×" + scr.h);
      phoneStream(true);
    }).catch(function (e) {
      PHONE.connecting = false;
      PHONE.connected = false;
      phoneStat("连接失败：" + (e.message || e), true);
    });
  }

  function phoneDisconnect() {
    phoneStream(false);
    PHONE.connected = false;
    PHONE.connecting = false;
    PHONE.fail = 0;
    // 真把中继那头关掉：只改界面状态会让手机侧白挂一条到电脑的链路。
    api("/api/phone/mcp", {
      method: "POST",
      body: {
        url: PHONE.cfg.url, room: PHONE.cfg.room, secret: PHONE.cfg.secret,
        close: true
      }
    }).catch(function () { /* 断开失败无处可退：本地状态已经清了 */ });
    var img = $("phoneImg");
    if (img) { img.hidden = true; img.removeAttribute("src"); }
    var hint = $("phoneEmpty");
    if (hint) { hint.hidden = false; }
    phoneStat("已断开");
  }

  function phoneShotNow() {
    if (!PHONE.connected || PHONE.busy) { return; }
    PHONE.busy = true;
    var t0 = Date.now();
    phoneCall("self_ui_screenshot", { max: 1080 }).then(function (r) {
      PHONE.busy = false;
      if (!r || !r.ok) { throw new Error((r && r.err) || "手机没给画面"); }
      if (!r.image) {
        throw new Error("回包里没有图片（手机需 Android 11+ 且无障碍通道在线）");
      }
      var img = $("phoneImg");
      img.src = "data:" + (r.mime || "image/jpeg") + ";base64," + r.image;
      img.hidden = false;
      var hint = $("phoneEmpty");
      if (hint) { hint.hidden = true; }
      PHONE.fail = 0;
      PHONE.ms = Date.now() - t0;
      phoneStat("已连接 · " + PHONE.scr.w + "×" + PHONE.scr.h +
        " · 上一帧 " + PHONE.ms + "ms" + (PHONE.streaming ? " · 连播 1.2s" : ""));
    }).catch(function (e) {
      PHONE.busy = false;
      PHONE.fail += 1;
      var why = e.message || String(e);
      if (PHONE.fail >= 3 && PHONE.streaming) {
        phoneStream(false);
        phoneStat("连续 3 次取不到画面，已停连播：" + why, true);
      } else {
        phoneStat("取画面失败（第 " + PHONE.fail + " 次）：" + why, true);
      }
    });
  }

  function phoneStream(on) {
    PHONE.streaming = !!on;
    if (PHONE.timer) { clearTimeout(PHONE.timer); PHONE.timer = null; }
    var btn = $("phoneAuto");
    if (btn) {
      btn.textContent = "连播：" + (PHONE.streaming ? "开" : "关");
      btn.classList.toggle("on", PHONE.streaming);
    }
    if (!PHONE.streaming) { return; }
    (function tick() {
      if (!PHONE.streaming || !PHONE.connected) { return; }
      phoneShotNow();
      PHONE.timer = setTimeout(tick, 1200);
    })();
  }

  function phoneAct(tool, args) {
    if (!PHONE.connected) { phoneStat("还没连上手机", true); return; }
    phoneCall(tool, args).then(function (r) {
      if (!r || !r.ok) { throw new Error((r && r.err) || "手机没执行"); }
      // 动作后稍等一拍再回帧：点完界面才刚切过去，抓太快还是旧画面。
      setTimeout(phoneShotNow, 180);
    }).catch(function (e) {
      phoneStat("操作失败：" + (e.message || e), true);
    });
  }

  function phoneSendText() {
    var inp = $("phoneText");
    if (!inp) { return; }
    var t = inp.value;
    if (!t) { return; }
    inp.value = "";
    phoneAct("self_ui_text", { text: t });
  }

  /* 屏幕像素换算：图片是等比缩放的，所以用**实际渲染矩形**做归一化，
     再乘手机分辨率。窗口缩放、letterbox 都不会错位。 */
  function phoneMap(clientX, clientY) {
    var img = $("phoneImg");
    if (!img || !PHONE.scr.w) { return null; }
    var r = img.getBoundingClientRect();
    if (!r.width || !r.height) { return null; }
    var nx = (clientX - r.left) / r.width;
    var ny = (clientY - r.top) / r.height;
    if (nx < 0 || nx > 1 || ny < 0 || ny > 1) { return null; }
    return {
      x: Math.round(nx * (PHONE.scr.w - 1)),
      y: Math.round(ny * (PHONE.scr.h - 1))
    };
  }

  function phoneBindGesture(img) {
    var down = null;
    img.addEventListener("pointerdown", function (ev) {
      if (!PHONE.connected) { return; }
      ev.preventDefault();
      if (img.setPointerCapture) { img.setPointerCapture(ev.pointerId); }
      down = { x: ev.clientX, y: ev.clientY, t: Date.now() };
    });
    img.addEventListener("pointerup", function (ev) {
      if (!down) { return; }
      var d = down;
      down = null;
      var dx = ev.clientX - d.x, dy = ev.clientY - d.y;
      var held = Date.now() - d.t;
      var p1 = phoneMap(d.x, d.y);
      var p2 = phoneMap(ev.clientX, ev.clientY);
      if (!p1) { return; }
      if (Math.abs(dx) > 10 || Math.abs(dy) > 10) {
        if (!p2) { return; }
        phoneAct("self_ui_swipe", {
          x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
          duration: Math.max(120, Math.min(1200, held))
        });
      } else {
        phoneAct("self_ui_tap_at", { x: p1.x, y: p1.y, long: held >= 600 });
      }
    });
    img.addEventListener("pointercancel", function () { down = null; });
  }

  /* ------------------------------------------------------------------ 搜索
     搜四个真实来源：能力、设备、技能、角色卡。
     全部来自后端接口的结果缓存，前端不硬编码任何名字。 */
  function searchAll(kw) {
    var out = [];
    (ASSET_CACHE.caps || []).forEach(function (c) {
      if ((c.name || "").toLowerCase().indexOf(kw) >= 0
        || (c.title || "").toLowerCase().indexOf(kw) >= 0) {
        out.push("能力 " + c.name);
      }
    });
    (ASSET_CACHE.conns && ASSET_CACHE.conns.connectors || []).forEach(function (r) {
      if ((r.name || "").toLowerCase().indexOf(kw) >= 0) { out.push("连接器 " + r.name); }
    });
    (ASSET_CACHE.skills && ASSET_CACHE.skills.skills || []).forEach(function (s) {
      if ((s.name || "").toLowerCase().indexOf(kw) >= 0
        || (s.description || "").toLowerCase().indexOf(kw) >= 0) {
        out.push("技能 " + s.name);
      }
    });
    (ASSET_CACHE.cards && ASSET_CACHE.cards.cards || []).forEach(function (c) {
      if ((c.name || "").toLowerCase().indexOf(kw) >= 0
        || (c.file || "").toLowerCase().indexOf(kw) >= 0) {
        out.push("专家 " + c.name);
      }
    });
    return out;
  }

  /* 搜索结果面板：真输入、真出结果。
     数据可能还没拉（用户没点过三 Tab）⇒ 先把四类源都拉一遍再搜。 */
  function runSearch(raw) {
    var panel = $("searchResults");
    panel.hidden = false;
    panel.textContent = "";
    var kw = (raw || "").trim().toLowerCase();
    var need = [];
    if (!ASSET_CACHE.caps) { need.push(api("/api/caps").then(function (d) { ASSET_CACHE.caps = d.caps || []; })); }
    if (!ASSET_CACHE.conns) { need.push(api("/api/connectors").then(function (d) { ASSET_CACHE.conns = d; })); }
    if (!ASSET_CACHE.skills) { need.push(api("/api/skills").then(function (d) { ASSET_CACHE.skills = d; })); }
    if (!ASSET_CACHE.cards) { need.push(api("/api/cards").then(function (d) { ASSET_CACHE.cards = d; })); }
    if (!need.length) { paintSearch(kw); return; }
    panel.appendChild(el("div", "why", "正在拉取可搜的内容…"));
    Promise.all(need).then(function () { paintSearch(kw); })
      .catch(function (e) {
        panel.textContent = "";
        panel.appendChild(el("div", "why", "搜索失败：" + e.message));
      });
  }

  function paintSearch(kw) {
    var panel = $("searchResults");
    panel.textContent = "";
    if (!kw) {
      panel.appendChild(el("div", "why",
        "搜能力 / 设备 / 技能 / 角色卡。输入即搜。"));
      return;
    }
    var hits = searchAll(kw);
    panel.appendChild(el("div", "why", "命中 " + hits.length + " 条"));
    if (!hits.length) {
      panel.appendChild(el("div", "empty", "没找到「" + kw + "」"));
      return;
    }
    hits.slice(0, 40).forEach(function (h) {
      panel.appendChild(el("div", "srow", h));
    });
  }

  /* ------------------------------------------------------------------ 设备页（W3）
     数据全部来自后端 /api/host（它走 registry.call，闸门在服务端）。
     🔴 界面不许自己算一套状态 —— 「这台设备现在能不能用」只有注册表知道。
     🔴 拿不到就显示原因，不显示假的 0 或空表格。 */
  var PROC_SORT = { key: "cpu", dir: -1 };     // 默认按 CPU 降序
  var PROC_ROWS = [];

  function fmtBytes(n) {
    if (n === undefined || n === null) { return "—"; }
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0, v = Number(n);
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(1)) + " " + u[i];
  }

  function setBar(barId, valId, pct, text) {
    var bar = $(barId);
    if (bar) { bar.style.width = Math.max(0, Math.min(100, pct)) + "%"; }
    if (valId) { $(valId).textContent = text; }
  }

  function renderNotes(notes) {
    var box = $("dpNotes");
    box.textContent = "";
    (notes || []).forEach(function (n) {
      box.appendChild(el("div", "dpnote", n));
    });
  }

  function renderProcs(rows) {
    PROC_ROWS = rows || [];
    var box = $("dpProcs");
    box.textContent = "";
    if (!PROC_ROWS.length) {
      $("dpProcHint").textContent = "（空）";
      box.appendChild(el("div", "hint", "没有进程数据"));
      return;
    }
    var key = PROC_SORT.key, dir = PROC_SORT.dir;
    var sorted = PROC_ROWS.slice().sort(function (a, b) {
      if (key === "name") {
        return String(a.name || "").localeCompare(String(b.name || "")) * dir;
      }
      if (key === "pid") { return (Number(a.pid) - Number(b.pid)) * dir; }
      return (Number(a.cpu) - Number(b.cpu)) * dir;
    });
    $("dpProcHint").textContent = sorted.length + " 个";
    sorted.forEach(function (p) {
      var row = el("div", "prow");
      row.appendChild(el("span", "sortarrow",
        key === "cpu" ? (dir < 0 ? "▼" : "▲") : ""));
      var name = el("span", "pname", p.name || "?");
      name.title = (p.name || "?") + "（pid " + p.pid + "）";
      row.appendChild(name);
      row.appendChild(el("span", "ppid", p.pid));
      row.appendChild(el("span", "pcpu", (p.cpu === undefined ? "" : p.cpu + "%")));
      // 点表头区域排序：点名字按名字，点 CPU 按 CPU
      row.addEventListener("click", function () { procSort("name"); });
      box.appendChild(row);
    });
  }

  function procSort(key) {
    if (PROC_SORT.key === key) {
      PROC_SORT.dir = -PROC_SORT.dir;            // 再点一次换方向
    } else {
      PROC_SORT.key = key; PROC_SORT.dir = (key === "name") ? 1 : -1;
    }
    renderProcs(PROC_ROWS);
  }

  function renderHost(d) {
    $("dpDevice").textContent = d.device || "—";
    renderNotes(d.notes || []);

    var m = d.monitor;
    if (m) {
      setBar("barCpu", "valCpu", m.cpu, (m.cpu === undefined ? "—" : m.cpu + "%"));
      setBar("barMem", "valMem", m.mem,
        (m.mem === undefined ? "—" : m.mem + "% · " + fmtBytes(m.mem_used) + "/" + fmtBytes(m.mem_total)));
      setBar("barDisk", "valDisk", m.disk, (m.disk === undefined ? "—" : m.disk + "%"));
      // 网络：上下行各画一条，宽度按 KB/s 归一（1000KB/s 满格）
      var up = $( "barUp"), down = $("barDown");
      if (up) { up.style.width = Math.min(100, (m.net_up || 0) / 10) + "%"; }
      if (down) { down.style.width = Math.min(100, (m.net_down || 0) / 10) + "%"; }
      $("valNet").textContent = "↑" + (m.net_up || 0) + " ↓" + (m.net_down || 0) + " KB/s";
      renderProcs(m.procs || []);
    } else {
      setBar("barCpu", "valCpu", 0, "—");
      setBar("barMem", "valMem", 0, "—");
      setBar("barDisk", "valDisk", 0, "—");
      setBar("barUp", "valNet", 0, "—");
      renderProcs([]);
    }

    if (d.apps && d.apps.length) {
      // 应用清单（host.apps）；进程表优先用 monitor 里的（带 CPU）
      if (!(m && m.procs && m.procs.length)) {
        renderProcs(d.apps.map(function (a) { return { pid: a.pid, name: a.name }; }));
      }
    }

    var s = d.screen;
    var box = $("dpShotBox");
    if (s && s.shot_id) {
      box.textContent = "";
      var img = new Image();
      img.alt = "屏幕预览";
      // 鉴权头：图片走 <img src> 没法带自定义头 ⇒ 用 fetch + blob
      fetch("/api/shot?id=" + encodeURIComponent(s.shot_id), {
        headers: { "X-Fleet-Token": TOKEN }, cache: "no-store"
      }).then(function (r) {
        if (!r.ok) { throw new Error("HTTP " + r.status); }
        return r.blob();
      }).then(function (blob) {
        box.textContent = "";
        var im = new Image();
        im.src = URL.createObjectURL(blob);
        im.alt = "屏幕预览";
        box.appendChild(im);
      }).catch(function (e) {
        box.textContent = "";
        box.appendChild(el("span", "hint", "取图失败：" + e.message));
      });
    } else {
      box.textContent = "";
      box.appendChild(el("span", "hint", "点「截屏」看真图"));
    }
  }

  function loadHost() {
    return api("/api/host").then(renderHost).catch(function (e) {
      $("dpDevice").textContent = "—";
      renderNotes(["设备页取不到数据：" + e.message]);
    });
  }

  function doSend() {
    var input = $("input");
    var text = input.value.trim();
    if (!text) { return; }
    input.value = "";
    input.style.height = "auto";
    $("sendBtn").disabled = true;
    sendChat(text);
  }

  /* ------------------------------------------------------------------ 起 */
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      bind(); bootstrap(); initVoice();
    });
  } else {
    bind();
    bootstrap();
    initVoice();
  }
})();
