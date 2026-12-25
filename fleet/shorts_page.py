# -*- coding: utf-8 -*-
"""统一刷流页（/shorts）：一个页面刷抖音 + 快手 + B站 + TikTok。

静态 HTML，不含数据；token 从 URL #t= 或 ?t= 读取（存 localStorage 复用）。
媒体标签无法带请求头，因此 <video>/<img> 走 /api/shorts/stream?t=..&u=.. 查询参数鉴权；
同时支持 Referer 较松的平台先试直连、失败自动回退后端流代理。

个性化与搜索（2026-12-25）：
- 搜索栏走 /api/shorts/search（四平台网页端搜索，游标分页），搜索结果不写推荐去重。
- 埋点：真实播放时长累计（watch）/ 秒划（skip）/ 点赞（like/unlike）/ 不感兴趣（dislike）/ 打开原站（open）
  上报 /api/shorts/event，驱动「刷哪类多推哪类」的隐式画像。
- 死链兜底：流候选全部失败后显示「重试新链」按钮，调 /api/shorts/refresh_item 重解析直链。
- 画像面板：/api/shorts/rec_stats 展示类别/标签/作者权重与计数，支持重置画像。
"""

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>天网刷流 · 抖音/快手/B站/TikTok</title>
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; height: 100%; background: #06070b; color: #f4f5f7;
    font-family: "PingFang SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
    overflow: hidden; }
  #feed { height: 100dvh; width: 100vw; overflow-y: scroll; overflow-x: hidden;
    scroll-snap-type: y mandatory; scrollbar-width: none; }
  #feed::-webkit-scrollbar { display: none; }
  .card { position: relative; height: 100dvh; width: 100vw; scroll-snap-align: start;
    scroll-snap-stop: always; overflow: hidden; background: #0b0d14; }
  .bg { position: absolute; inset: -40px; background-size: cover; background-position: center;
    filter: blur(32px) brightness(0.42); transform: scale(1.15); pointer-events: none; }
  .stage { position: relative; height: 100%; width: 100%; display: flex; align-items: center;
    justify-content: center; }
  video { height: 100%; width: 100%; object-fit: contain; background: transparent; }
  .poster { position: absolute; max-height: 86%; max-width: 92%; border-radius: 14px;
    object-fit: contain; transition: opacity .25s; pointer-events: none; z-index: 1; }
  .poster.hide { opacity: 0; }
  .shade { position: absolute; left: 0; right: 0; bottom: 0; height: 40%;
    background: linear-gradient(transparent, rgba(0,0,0,.78)); pointer-events: none; }
  .meta { position: absolute; left: 18px; right: 92px; bottom: 28px; z-index: 3;
    text-shadow: 0 1px 4px rgba(0,0,0,.6); }
  .author { font-weight: 700; font-size: 17px; margin-bottom: 8px; display: flex;
    align-items: center; gap: 8px; flex-wrap: wrap; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600;
    letter-spacing: .3px; }
  .b-douyin { background: rgba(254,44,85,.22); color: #ff6b8b; border: 1px solid rgba(254,44,85,.55); }
  .b-kuaishou { background: rgba(255,73,6,.22); color: #ff8a5c; border: 1px solid rgba(255,73,6,.55); }
  .b-bilibili { background: rgba(251,114,153,.22); color: #ff9ec0; border: 1px solid rgba(251,114,153,.55); }
  .b-tiktok { background: rgba(0,242,234,.18); color: #4ef7ef; border: 1px solid rgba(0,242,234,.5); }
  .desc { font-size: 14px; line-height: 1.55; color: #e7e9ee; display: -webkit-box;
    -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; cursor: pointer; }
  .desc.open { -webkit-line-clamp: unset; }
  .sub { margin-top: 8px; font-size: 12px; color: #b7bcc8; display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
  .miniBtn { padding: 3px 10px; border-radius: 999px; font-size: 12px; color: #fff;
    background: rgba(254,44,85,.85); border: none; cursor: pointer; }
  .side { position: absolute; right: 16px; bottom: 110px; z-index: 4; display: flex;
    flex-direction: column; align-items: center; gap: 16px; }
  .ibtn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid rgba(255,255,255,.16);
    background: rgba(22,24,32,.55); backdrop-filter: blur(8px); color: #fff; font-size: 19px;
    display: flex; align-items: center; justify-content: center; cursor: pointer; user-select: none; }
  .ibtn:hover { background: rgba(50,54,70,.75); }
  .ibtn.liked { color: #ff4d6d; border-color: rgba(255,77,109,.8); background: rgba(255,77,109,.2); }
  .itxt { font-size: 11px; color: #d5d8e0; margin-top: -10px; }
  .topbar { position: fixed; top: 0; left: 0; right: 0; z-index: 20; display: flex;
    flex-direction: column; gap: 8px; padding: 10px 16px 18px;
    background: linear-gradient(rgba(0,0,0,.72), rgba(0,0,0,.28), transparent); }
  .trow { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .chips { display: flex; gap: 8px; overflow-x: auto; scrollbar-width: none; }
  .chips::-webkit-scrollbar { display: none; }
  .chip { white-space: nowrap; padding: 6px 14px; border-radius: 999px; font-size: 13px;
    background: rgba(30,32,42,.65); border: 1px solid rgba(255,255,255,.12); color: #cfd3dc;
    cursor: pointer; backdrop-filter: blur(8px); }
  .chip.on { background: #fff; color: #111; font-weight: 700; border-color: #fff; }
  .tools { display: flex; gap: 8px; align-items: center; flex-shrink: 0; }
  .tbtn { height: 34px; padding: 0 12px; border-radius: 999px; font-size: 12px;
    background: rgba(30,32,42,.7); border: 1px solid rgba(255,255,255,.16); color: #eee;
    cursor: pointer; backdrop-filter: blur(8px); white-space: nowrap; }
  #searchForm { display: flex; gap: 8px; align-items: center; flex: 1; max-width: 640px; margin: 0 auto; width: 100%; }
  #searchIn { flex: 1; min-width: 0; height: 34px; padding: 0 14px; border-radius: 999px;
    border: 1px solid rgba(255,255,255,.2); background: rgba(18,20,28,.78); color: #fff;
    font-size: 13px; outline: none; backdrop-filter: blur(8px); }
  #searchIn:focus { border-color: rgba(78,247,239,.65); }
  #hud { position: fixed; left: 50%; bottom: 14px; transform: translateX(-50%); z-index: 35;
    font-size: 12px; color: rgba(255,255,255,.86); background: rgba(16,18,26,.78);
    padding: 5px 14px; border-radius: 999px; pointer-events: none; opacity: 0; transition: opacity .3s; }
  #hud.show { opacity: 1; }
  #panel { position: fixed; top: 104px; right: 16px; width: 330px; max-width: 92vw; max-height: 78dvh;
    overflow-y: auto; z-index: 30;
    background: rgba(18,20,28,.95); border: 1px solid rgba(255,255,255,.14); border-radius: 14px;
    padding: 12px 14px; font-size: 12px; display: none; backdrop-filter: blur(14px); }
  #panel.show { display: block; }
  #panel h4 { margin: 0 0 8px; font-size: 13px; color: #fff; }
  .prow { padding: 6px 0; border-top: 1px solid rgba(255,255,255,.07); line-height: 1.5; }
  .wtag { display: inline-block; margin: 2px 4px 2px 0; padding: 2px 8px; border-radius: 999px;
    background: rgba(255,255,255,.08); font-size: 11px; }
  .wtag.pos { background: rgba(94,234,212,.14); color: #5eead4; }
  .wtag.neg { background: rgba(255,138,138,.14); color: #ff9a9a; }
  .ok { color: #5eead4; } .bad { color: #ff8a8a; } .dim { color: #9aa1b0; }
  #empty { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center;
    flex-direction: column; gap: 14px; z-index: 5; pointer-events: none; color: #b8becb; font-size: 14px;
    text-align: center; padding: 20px; }
  #empty button { pointer-events: auto; }
  #tokenBox { position: fixed; inset: 0; background: rgba(0,0,0,.78); z-index: 50;
    display: none; align-items: center; justify-content: center; }
  #tokenBox.show { display: flex; }
  .tcard { width: 340px; max-width: 90vw; background: #171923; border-radius: 14px; padding: 20px;
    border: 1px solid rgba(255,255,255,.14); }
  .tcard input { width: 100%; margin: 12px 0; padding: 10px; border-radius: 8px;
    border: 1px solid #444; background: #0d0f16; color: #fff; font-size: 14px; }
</style>
</head>
<body>
<div class="topbar">
  <div class="trow">
    <div class="chips" id="chips">
      <div class="chip on" data-p="all">全部</div>
      <div class="chip" data-p="douyin">抖音</div>
      <div class="chip" data-p="kuaishou">快手</div>
      <div class="chip" data-p="bilibili">B站</div>
      <div class="chip" data-p="tiktok">TikTok</div>
    </div>
    <div class="tools">
      <button class="tbtn" id="muteBtn">🔇 静音</button>
      <button class="tbtn" id="statBtn" title="查看/重置推荐画像与采集池">画像</button>
      <button class="tbtn" id="refBtn" title="强制抓新一批 (R)">↻ 换批</button>
    </div>
  </div>
  <div class="trow">
    <form id="searchForm" autocomplete="off">
      <input id="searchIn" placeholder="搜视频（如：美女 / 萌宠 / 游戏），回车四平台一起搜">
      <button type="submit" class="tbtn" id="searchBtn">搜索</button>
      <button type="button" class="tbtn" id="backRecBtn" style="display:none">返回推荐</button>
    </form>
  </div>
</div>
<div id="feed"></div>
<div id="empty"><div id="emptyTxt">正在拉取四个平台的视频…</div>
  <button class="tbtn" id="retryBtn">立即重试</button></div>
<div id="hud"></div>
<div id="panel">
  <h4>推荐画像（刷得久/点赞的类别会多推）</h4>
  <div id="recBody" class="dim">加载中…</div>
  <div style="margin:8px 0 12px"><button class="tbtn" id="recResetBtn">重置画像</button></div>
  <h4>各平台采集池状态</h4>
  <div id="panelBody"></div>
</div>
<div id="tokenBox"><div class="tcard">
  <div style="font-weight:700">需要网关 token</div>
  <div class="dim" style="margin-top:6px;font-size:12px;color:#9aa1b0">与打开资源页 /resources 相同的 X-Fleet-Token</div>
  <input id="tokenIn" placeholder="粘贴 token">
  <button class="tbtn" id="tokenSave">保存</button>
</div></div>

<script>
(function () {
  const feed = document.getElementById('feed');
  const emptyBox = document.getElementById('empty');
  const emptyTxt = document.getElementById('emptyTxt');
  const hud = document.getElementById('hud');
  const panel = document.getElementById('panel');

  let TOKEN = '';
  const hm = (location.hash || '').match(/t=([^&]+)/);
  const qm = (location.search || '').match(/[?&]t=([^&]+)/);
  if (hm) TOKEN = decodeURIComponent(hm[1]);
  else if (qm) TOKEN = decodeURIComponent(qm[1]);
  if (!TOKEN) TOKEN = localStorage.getItem('skynet_token') || '';
  if (TOKEN) { try { localStorage.setItem('skynet_token', TOKEN); } catch (e) {} }

  let curPlat = 'all';
  let mode = 'feed';            // 'feed' | 'search'
  let searchQuery = '';
  let searchCursors = {};
  let items = [];
  let keys = new Set();
  let nodes = [];
  let activeIdx = -1;
  let loading = false;
  let muted = true;
  const likedMap = {};

  function apiURL(path, params) {
    const u = new URL(path, location.origin);
    Object.entries(params || {}).forEach(([k, v]) => u.searchParams.set(k, v));
    if (TOKEN) u.searchParams.set('t', TOKEN);
    return u.toString();
  }
  function authHeaders(extra) {
    const h = Object.assign({}, extra || {});
    if (TOKEN) h['X-Fleet-Token'] = TOKEN;
    return h;
  }
  function mediaURL(u) { return apiURL('/api/shorts/stream', { u: u }); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function fmtNum(n) {
    n = Number(n) || 0;
    if (n >= 100000000) return (n / 100000000).toFixed(1) + '亿';
    if (n >= 10000) return (n / 10000).toFixed(1) + '万';
    return String(n);
  }
  function fmtDur(d) {
    d = Math.round(Number(d) || 0);
    if (!d) return '';
    return Math.floor(d / 60) + ':' + String(d % 60).padStart(2, '0');
  }
  const LABELS = { douyin: '抖音', kuaishou: '快手', bilibili: 'B站', tiktok: 'TikTok' };

  let hudTimer = null;
  function toast(msg, ms) {
    hud.textContent = msg;
    hud.classList.add('show');
    clearTimeout(hudTimer);
    hudTimer = setTimeout(() => hud.classList.remove('show'), ms || 2200);
  }

  // ---------------- 行为上报（驱动隐式偏好画像） ----------------
  function sendEvent(type, it, watchMs, useBeacon) {
    if (!it || !it.id) return;
    const payload = {
      platform: it.platform, id: String(it.id), type: type,
      watch_ms: Math.round(Number(watchMs) || 0),
      duration: Number(it.duration) || 0,
      author: it.author || '', title: it.title || ''
    };
    if (useBeacon && navigator.sendBeacon) {
      try {
        const blob = new Blob([JSON.stringify(payload)], { type: 'application/json' });
        navigator.sendBeacon(apiURL('/api/shorts/event'), blob);
        return;
      } catch (e) {}
    }
    fetch(apiURL('/api/shorts/event'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload)
    }).catch(function () {});
  }

  function leaveCard(idx, beacon) {
    const el = nodes[idx];
    if (!el || !items[idx]) return;
    const w = el._watchMs || 0;
    const dw = w - (el._flushedW || 0);
    const dwell = Date.now() - (el._enterAt || Date.now());
    if (dw >= 4500) {
      sendEvent('watch', items[idx], dw, beacon);
    } else if (dw < 2500 && dwell < 3500) {
      sendEvent('skip', items[idx], dw, beacon);
    }
    el._flushedW = w;
  }

  // 每秒累计真实播放时长（视频在播、非暂停、页面可见才计），连续看满 12s 也补一条 watch
  setInterval(function () {
    if (document.visibilityState !== 'visible') return;
    if (activeIdx < 0 || !nodes[activeIdx]) return;
    const el = nodes[activeIdx];
    const v = el.querySelector('video');
    if (v && !v.paused && !v.ended && v.readyState >= 2) {
      el._watchMs = (el._watchMs || 0) + 1000;
      if (el._watchMs - (el._mileW || 0) >= 12000 && (el._miles || 0) < 5) {
        el._mileW = el._watchMs;
        el._miles = (el._miles || 0) + 1;
        el._flushedW = el._watchMs;
        sendEvent('watch', items[activeIdx], 12000, false);
      }
    }
  }, 1000);

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden' && activeIdx >= 0) leaveCard(activeIdx, true);
  });
  window.addEventListener('pagehide', function () {
    if (activeIdx >= 0) leaveCard(activeIdx, true);
  });

  // ---------------- 卡片与播放 ----------------
  function streamCandidates(it) {
    const prox = mediaURL(it.video);
    if (it.platform === 'bilibili') return [it.video, prox];
    return [prox, it.video];
  }

  function makeCard(it, i) {
    const el = document.createElement('section');
    el.className = 'card';
    el.dataset.idx = i;
    const coverProx = it.cover ? mediaURL(it.cover) : '';
    const initCover = (it.platform === 'tiktok' && coverProx) ? coverProx : it.cover;
    const dur = fmtDur(it.duration);
    const lk = likedMap[it.platform + ':' + it.id];
    el.innerHTML = `
      <div class="bg" style="background-image:url(&quot;${it.cover ? mediaURL(it.cover) : ''}&quot;)"></div>
      <div class="stage">
        ${it.cover ? `<img class="poster" referrerpolicy="no-referrer" src="${esc(initCover)}">` : ''}
        <video playsinline webkit-playsinline loop preload="none" referrerpolicy="no-referrer"></video>
      </div>
      <div class="shade"></div>
      <div class="meta">
        <div class="author"><span class="badge b-${esc(it.platform)}">${LABELS[it.platform] || it.platform}</span><span>@${esc(it.author || '佚名')}</span></div>
        <div class="desc">${esc(it.title || '(无标题)')}</div>
        <div class="sub"><span class="subState">${mode === 'search' ? '搜索结果' : '推荐流'}</span><span>♥ ${fmtNum(it.likes)}</span>${dur ? `<span>⏱ ${dur}</span>` : ''}<button class="miniBtn rlBtn" style="display:none">重试新链</button></div>
      </div>
      <div class="side">
        <div class="ibtn playBtn" title="播放/暂停 (空格)">⏸</div>
        <div class="ibtn likeBtn ${lk ? 'liked' : ''}" title="点赞/取消点赞（双击画面也可）">♥</div><div class="itxt likeTxt">${lk ? '已赞' : '点赞'}</div>
        <div class="ibtn disBtn" title="不感兴趣，少推此类">×</div><div class="itxt">少推</div>
        <div class="ibtn openBtn" title="打开原站">↗</div><div class="itxt">原站</div>
      </div>`;

    const v = el.querySelector('video');
    const poster = el.querySelector('.poster');
    const bg = el.querySelector('.bg');
    const playBtn = el.querySelector('.playBtn');
    const likeBtn = el.querySelector('.likeBtn');
    const likeTxt = el.querySelector('.likeTxt');
    const desc = el.querySelector('.desc');
    const subState = el.querySelector('.subState');
    const rlBtn = el.querySelector('.rlBtn');
    const cands = streamCandidates(it);
    let ci = 0, retrying = false;

    el._watchMs = 0;
    el._flushedW = 0;
    el._enterAt = Date.now();

    v.muted = muted;

    function setPoster(src) {
      if (!poster || !src) return;
      poster.src = src;
      poster.style.display = '';
      poster.classList.remove('hide');
      if (bg) bg.style.backgroundImage = 'url("' + src.replace(/"/g, '') + '")';
    }
    if (poster) {
      poster.onerror = function () {
        if (it.cover && poster.src !== coverProx && !poster.dataset.fell) {
          poster.dataset.fell = '1';
          poster.src = coverProx;
          if (bg) bg.style.backgroundImage = 'url("' + coverProx + '")';
        } else {
          poster.style.display = 'none';
        }
      };
    }

    function loadVideo(force) {
      if (nodes[i] !== el) return;
      if (!v.getAttribute('src') || force || retrying) {
        if (ci >= cands.length) ci = 0;
        v.src = cands[ci];
        v.load();
      }
    }

    function refreshLink() {
      if (rlBtn.disabled) return;
      rlBtn.disabled = true;
      rlBtn.textContent = '解析中…';
      subState.textContent = '正在重解析新直链';
      fetch(apiURL('/api/shorts/refresh_item', {
        p: it.platform, id: it.id, share_url: it.share_url || ''
      }), { headers: authHeaders() }).then(r => r.json()).then(function (j) {
        rlBtn.disabled = false;
        rlBtn.textContent = '重试新链';
        if (j && j.ok && j.video) {
          it.video = j.video;
          cands.length = 0;
          streamCandidates(it).forEach(function (u) { cands.push(u); });
          el._cands = cands;
          ci = 0;
          retrying = true;
          setTimeout(function () { retrying = false; }, 1500);
          rlBtn.style.display = 'none';
          loadVideo(true);
          if (i === activeIdx) v.play().catch(function () {});
          toast('已换到新直链');
        } else {
          subState.textContent = '重解析失败：' + ((j && j.err) || '未拿到直链');
          toast('新链解析失败：' + ((j && j.err) || '').slice(0, 40));
        }
      }).catch(function (e) {
        rlBtn.disabled = false;
        rlBtn.textContent = '重试新链';
        toast('重解析请求失败：' + e.message);
      });
    }

    v.addEventListener('loadeddata', function () {
      if (poster && v.videoWidth > 0) poster.classList.add('hide');
    });
    v.addEventListener('playing', function () {
      if (poster && v.videoWidth > 0) poster.classList.add('hide');
      subState.textContent = '播放中 · 源 ' + (ci === 0 ? '1' : '直连');
      playBtn.textContent = '⏸';
    });
    v.addEventListener('pause', function () { playBtn.textContent = '▶'; });
    v.addEventListener('click', function () {
      if (v.paused) v.play().catch(function () {}); else v.pause();
    });
    v.addEventListener('dblclick', function () {
      doLike(true);
    });

    function nextCandidate() {
      if (ci < cands.length - 1) {
        ci++;
        retrying = true;
        if (i === activeIdx || Math.abs(i - activeIdx) <= 1) {
          loadVideo(true);
          if (i === activeIdx) v.play().catch(function () {});
        }
        setTimeout(function () { retrying = false; }, 1000);
        return true;
      }
      subState.textContent = '直链暂不可用';
      rlBtn.style.display = '';
      if (poster) { poster.style.display = ''; poster.classList.remove('hide'); }
      return false;
    }
    el._nextCand = nextCandidate;
    el._stallSince = 0;
    v.addEventListener('error', function () {
      if (!v.getAttribute('src')) return;
      nextCandidate();
    });

    function doLike(forceLike) {
      const key = it.platform + ':' + it.id;
      const nowLiked = forceLike ? true : !likedMap[key];
      likedMap[key] = nowLiked;
      likeBtn.classList.toggle('liked', nowLiked);
      likeTxt.textContent = nowLiked ? '已赞' : '点赞';
      sendEvent(nowLiked ? 'like' : 'unlike', it, el._watchMs, false);
      if (nowLiked) toast('已点赞，会多推这类内容');
    }

    likeBtn.onclick = function (e) { e.stopPropagation(); doLike(false); };
    el.querySelector('.disBtn').onclick = function (e) {
      e.stopPropagation();
      sendEvent('dislike', it, el._watchMs, false);
      el._flushedW = el._watchMs; // 避免离开时再报一次 watch 抵消
      toast('已标记不感兴趣，将减少此类推荐');
      goNext();
    };
    playBtn.onclick = function (e) {
      e.stopPropagation();
      if (v.paused) { ensureLoaded(i); v.play().catch(function () {}); }
      else v.pause();
    };
    el.querySelector('.openBtn').onclick = function (e) {
      e.stopPropagation();
      sendEvent('open', it, el._watchMs, false);
      if (it.share_url) window.open(it.share_url, '_blank', 'noopener');
    };
    rlBtn.onclick = function (e) { e.stopPropagation(); refreshLink(); };
    desc.onclick = function (e) { e.stopPropagation(); desc.classList.toggle('open'); };
    el._load = loadVideo;
    el._cands = cands;
    return el;
  }

  function ensureLoaded(i) {
    for (let k = Math.max(0, i - 1); k <= Math.min(nodes.length - 1, i + 1); k++) {
      const el = nodes[k];
      if (!el) continue;
      const v = el.querySelector('video');
      if (!v.getAttribute('src')) el._load();
      v.preload = (k === i) ? 'auto' : 'metadata';
    }
  }

  function goNext() {
    const n = activeIdx + 1;
    if (n < nodes.length && nodes[n]) nodes[n].scrollIntoView({ behavior: 'smooth' });
    else fetchMore(false);
  }

  const io = new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      const el = en.target;
      const idx = Number(el.dataset.idx);
      const v = el.querySelector('video');
      if (en.intersectionRatio >= 0.6) {
        if (activeIdx !== idx) activate(idx);
      } else if (idx !== activeIdx && !v.paused) {
        v.pause();
      }
    });
  }, { root: feed, threshold: [0, 0.25, 0.6, 0.9] });

  function activate(idx) {
    const prevIdx = activeIdx;
    if (prevIdx !== idx) leaveCard(prevIdx, false);
    const prev = prevIdx >= 0 ? nodes[prevIdx] : null;
    if (prev) prev.querySelector('video').pause();
    activeIdx = idx;
    const el = nodes[idx];
    if (!el) return;
    el._enterAt = Date.now();
    ensureLoaded(idx);
    const v = el.querySelector('video');
    v.muted = muted;
    v.play().catch(function () {});
    if (idx >= items.length - 5) {
      if (mode === 'search') doSearch(searchQuery, true);
      else fetchMore(false);
    }
  }

  function appendItems(list) {
    const add = [];
    (list || []).forEach(function (it) {
      const k = it.platform + ':' + it.id;
      if (!keys.has(k) && it.video) { keys.add(k); add.push(it); }
    });
    if (!add.length) return 0;
    const base = items.length;
    add.forEach(function (it, k) {
      const el = makeCard(it, base + k);
      feed.appendChild(el);
      nodes.push(el);
      items.push(it);
      io.observe(el);
    });
    return add.length;
  }

  async function fetchMore(refresh, waitSec) {
    if (loading || mode !== 'feed') return;
    loading = true;
    if (!items.length) {
      emptyBox.style.display = 'flex';
      emptyTxt.textContent = '正在拉取视频（首次冷启动部分平台约需 15~30 秒）…';
    }
    try {
      const r = await fetch(apiURL('/api/shorts', { p: curPlat, n: 24, refresh: refresh ? 1 : 0, wait: waitSec || 0 }), {
        headers: authHeaders()
      });
      if (r.status === 401) {
        document.getElementById('tokenBox').classList.add('show');
        emptyTxt.textContent = '缺少或错误的 token';
        loading = false;
        return;
      }
      const j = await r.json();
      if (j.stats) renderStats(j.stats);
      appendItems(j.items);
      if (!items.length) {
        emptyBox.style.display = 'flex';
        emptyTxt.textContent = (j.pending && j.pending.length)
          ? ('部分来源还在抓取：' + j.pending.map(p => LABELS[p]).join('、') + '，自动刷新中…')
          : '暂未拿到视频，点「换批」或检查池子错误信息';
      } else {
        emptyBox.style.display = 'none';
      }
    } catch (e) {
      emptyTxt.textContent = '请求失败：' + e.message;
      emptyBox.style.display = items.length ? 'none' : 'flex';
    } finally {
      loading = false;
    }
  }

  async function doSearch(q, append) {
    q = String(q || '').trim();
    if (!q) return;
    if (loading) return;
    loading = true;
    mode = 'search';
    searchQuery = q;
    document.getElementById('backRecBtn').style.display = '';
    document.getElementById('searchBtn').textContent = '搜索中…';
    if (!append) {
      emptyBox.style.display = 'flex';
      emptyTxt.textContent = '正在搜索「' + q + '」（抖音/快手/B站较快，TikTok 首次约 20~30 秒）…';
    }
    try {
      const params = { q: q, p: curPlat, n: 8 };
      const curs = {};
      let hasCur = false;
      if (append) {
        Object.keys(searchCursors).forEach(function (k) {
          if (searchCursors[k]) { curs[k] = searchCursors[k]; hasCur = true; }
        });
      }
      if (hasCur) params.cursor = JSON.stringify(curs);
      const r = await fetch(apiURL('/api/shorts/search', params), { headers: authHeaders() });
      if (r.status === 401) {
        document.getElementById('tokenBox').classList.add('show');
        return;
      }
      const j = await r.json();
      if (j.cursors) {
        Object.keys(j.cursors).forEach(function (k) {
          if (j.cursors[k]) searchCursors[k] = j.cursors[k];
        });
      }
      const added = appendItems(j.items);
      const errs = j.errors ? Object.keys(j.errors).filter(k => j.errors[k]) : [];
      if (!items.length) {
        emptyBox.style.display = 'flex';
        if (errs.length) {
          emptyTxt.textContent = '部分平台搜索失败：' + errs.map(k => LABELS[k] || k).join('、') +
            '（' + String(j.errors[errs[0]]).slice(0, 60) + '），可点「搜索」重试或缩小平台';
        } else {
          const notes = j.notes || {};
          const nks = Object.keys(notes).filter(k => notes[k]);
          emptyTxt.textContent = nks.length
            ? ('暂未拿到可播结果：' + nks.map(k => (LABELS[k] || k) + '：' + String(notes[k]).slice(0, 45)).join('；'))
            : '没有搜到可播放结果，换个关键词试试';
        }
      } else {
        emptyBox.style.display = 'none';
        if (!append) toast('「' + q + '」找到 ' + items.length + ' 条，已同时加入推荐画像');
        else if (added) toast('加载更多搜索结果 +' + added);
        if (errs.length) toast('注意：' + errs.map(k => LABELS[k] || k).join('、') + '搜索暂不可用（其余正常）', 3200);
      }
    } catch (e) {
      if (!items.length) emptyTxt.textContent = '搜索请求失败：' + e.message;
      toast('搜索失败：' + e.message);
    } finally {
      loading = false;
      document.getElementById('searchBtn').textContent = '搜索';
    }
  }

  function clearFeed() {
    if (activeIdx >= 0) leaveCard(activeIdx, false);
    feed.innerHTML = '';
    items = []; keys = new Set(); nodes = []; activeIdx = -1;
    searchCursors = {};
    feed.scrollTop = 0;
  }

  let lastStats = {};
  function renderStats(stats) {
    lastStats = stats || lastStats;
    const b = document.getElementById('panelBody');
    let html = '';
    ['douyin', 'kuaishou', 'bilibili', 'tiktok'].forEach(function (p) {
      const s = lastStats[p];
      if (!s) return;
      const st = s.err
        ? '<span class="bad">异常：' + esc(String(s.err).slice(0, 70)) + '</span>'
        : (s.pool > 0 ? '<span class="ok">池内 ' + s.pool + ' 条 · 累计入池 ' + s.total + '</span>'
                      : '<span class="dim">' + (s.fetching ? '抓取中…' : '待抓取') + '</span>');
      html += '<div class="prow"><b>' + esc(s.label || p) + '</b> ' + st +
        (s.fetching ? ' <span class="dim">(抓取中)</span>' : '') + '</div>';
    });
    b.innerHTML = html;
  }

  async function refreshRecStats() {
    const rb = document.getElementById('recBody');
    try {
      const r = await fetch(apiURL('/api/shorts/rec_stats'), { headers: authHeaders() });
      const j = await r.json();
      if (!j || j.ok === false) { rb.innerHTML = '<span class="bad">读取失败：' + esc((j && j.err) || '') + '</span>'; return; }
      function tags(arr, nameKey) {
        if (!arr || !arr.length) return '<div class="dim" style="margin:4px 0">暂无</div>';
        return '<div style="margin:4px 0">' + arr.slice(0, 8).map(function (x) {
          const nm = x[nameKey] || '';
          const w = Number(x.weight) || 0;
          const cls = w >= 0.15 ? 'wtag pos' : (w < -0.15 ? 'wtag neg' : 'wtag');
          return '<span class="' + cls + '">' + esc(nm) + ' ' + (w >= 0 ? '+' : '') + w.toFixed(1) + '</span>';
        }).join('') + '</div>';
      }
      rb.innerHTML =
        '<div class="dim">行为事件 ' + (j.events || 0) + ' · 点赞 ' + (j.likes || 0) + ' · 点踩 ' + (j.dislikes || 0) + ' · 有效观看 ' + (j.watches || 0) + '</div>' +
        '<div class="prow"><b>偏好类别</b>' + tags(j.categories, 'cat') + '</div>' +
        '<div class="prow"><b>高频标签</b>' + tags(j.tags, 'tag') + '</div>' +
        '<div class="prow"><b>偏好作者</b>' + tags(j.authors, 'author') + '</div>';
    } catch (e) {
      rb.textContent = '画像读取失败：' + e.message;
    }
  }

  function switchPlat(p, firstBoot) {
    curPlat = p;
    document.querySelectorAll('.chip').forEach(c => c.classList.toggle('on', c.dataset.p === p));
    clearFeed();
    if (mode === 'search' && searchQuery) {
      doSearch(searchQuery, false);
      return;
    }
    mode = 'feed';
    searchQuery = '';
    document.getElementById('backRecBtn').style.display = 'none';
    lastStats = {};
    fetchMore(true, firstBoot ? 25 : 0).then(function () {
      let tries = 0;
      const t = setInterval(function () {
        tries++;
        if (items.length >= 6 || curPlat !== p || mode !== 'feed' || tries >= 10 || loading) {
          if (items.length || tries >= 10 || curPlat !== p || mode !== 'feed') clearInterval(t);
          return;
        }
        fetchMore(false);
      }, 3000);
    });
  }

  document.querySelectorAll('.chip').forEach(function (c) {
    c.onclick = function () { switchPlat(c.dataset.p, false); };
  });

  document.getElementById('searchForm').onsubmit = function (e) {
    e.preventDefault();
    const q = document.getElementById('searchIn').value.trim();
    if (!q) return;
    clearFeed();
    doSearch(q, false);
    document.getElementById('searchIn').blur();
  };
  document.getElementById('backRecBtn').onclick = function () {
    document.getElementById('searchIn').value = '';
    mode = 'feed';
    switchPlat(curPlat, false);
  };

  document.getElementById('muteBtn').onclick = function () {
    muted = !muted;
    this.textContent = muted ? '🔇 静音' : '🔊 有声';
    document.querySelectorAll('video').forEach(v => { v.muted = muted; });
    if (!muted && activeIdx >= 0) nodes[activeIdx].querySelector('video').play().catch(function () {});
  };
  document.getElementById('statBtn').onclick = function () {
    panel.classList.toggle('show');
    if (panel.classList.contains('show')) refreshRecStats();
  };
  let resetArmed = false;
  document.getElementById('recResetBtn').onclick = function () {
    if (!resetArmed) {
      resetArmed = true;
      this.textContent = '再点一次确认清空画像';
      const btn = this;
      setTimeout(function () { resetArmed = false; btn.textContent = '重置画像'; }, 3000);
      return;
    }
    resetArmed = false;
    this.textContent = '重置画像';
    fetch(apiURL('/api/shorts/rec_reset'), { method: 'POST', headers: authHeaders() })
      .then(r => r.json()).then(function () { refreshRecStats(); toast('推荐画像已重置'); })
      .catch(function (e) { toast('重置失败：' + e.message); });
  };
  document.getElementById('refBtn').onclick = function () {
    if (mode === 'search') { clearFeed(); doSearch(searchQuery, false); toast('重新搜索…'); return; }
    toast('正在换一批…');
    fetchMore(true).then(() => {
      if (items.length) nodes[0].scrollIntoView();
      toast('已更新');
    });
  };
  document.getElementById('retryBtn').onclick = function () {
    if (mode === 'search') { clearFeed(); doSearch(searchQuery, false); }
    else fetchMore(true);
  };
  document.getElementById('tokenSave').onclick = function () {
    TOKEN = document.getElementById('tokenIn').value.trim();
    try { localStorage.setItem('skynet_token', TOKEN); } catch (e) {}
    document.getElementById('tokenBox').classList.remove('show');
    if (mode === 'search') doSearch(searchQuery, false); else fetchMore(true);
  };

  document.addEventListener('keydown', function (e) {
    if (document.getElementById('tokenBox').classList.contains('show')) return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA') {
      if (e.key === 'Escape') document.activeElement.blur();
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'j') {
      e.preventDefault();
      goNext();
    } else if (e.key === 'ArrowUp' || e.key === 'k') {
      e.preventDefault();
      const n = Math.max(0, activeIdx - 1);
      if (nodes[n]) nodes[n].scrollIntoView({ behavior: 'smooth' });
    } else if (e.key === 'l' || e.key === 'L') {
      if (activeIdx >= 0 && nodes[activeIdx]) nodes[activeIdx].querySelector('.likeBtn').click();
    } else if (e.key === 'x' || e.key === 'X') {
      if (activeIdx >= 0 && nodes[activeIdx]) nodes[activeIdx].querySelector('.disBtn').click();
    } else if (e.key === ' ') {
      if (activeIdx >= 0 && nodes[activeIdx]) {
        e.preventDefault();
        const v = nodes[activeIdx].querySelector('video');
        if (v.paused) v.play().catch(function () {}); else v.pause();
      }
    } else if (e.key === 'm' || e.key === 'M') {
      document.getElementById('muteBtn').click();
    } else if (e.key === 'r' || e.key === 'R') {
      document.getElementById('refBtn').click();
    }
  });

  // 初始加载：首屏等首轮四平台汇聚，空池自动轮询直到来货
  switchPlat('all', true);
  setInterval(function () {
    if (mode === 'feed' && !items.length && !loading) fetchMore(false);
  }, 3000);
  // 卡流看门狗：当前活跃视频 12 秒还没出有效画面则自动切下一个候选源
  setInterval(function () {
    if (activeIdx < 0 || !nodes[activeIdx]) return;
    const v = nodes[activeIdx].querySelector('video');
    const now = Date.now();
    if (v.getAttribute('src') && !v.paused && (v.readyState < 2 || !v.videoWidth)) {
      if (!nodes[activeIdx]._stallSince) nodes[activeIdx]._stallSince = now;
      else if (now - nodes[activeIdx]._stallSince > 12000 && nodes[activeIdx]._nextCand) {
        nodes[activeIdx]._stallSince = 0;
        nodes[activeIdx]._nextCand();
      }
    } else {
      nodes[activeIdx]._stallSince = 0;
    }
  }, 3000);
  setInterval(function () {
    if (panel.classList.contains('show')) refreshRecStats();
  }, 15000);
})();
</script>
</body>
</html>
"""
