# -*- coding: utf-8 -*-
"""统一刷流页（/shorts）：一个页面刷抖音 + 快手 + B站 + TikTok。

静态 HTML，不含数据；token 从 URL #t= 或 ?t= 读取（存 localStorage 复用）。
媒体标签无法带请求头，因此 <video>/<img> 走 /api/shorts/stream?t=..&u=.. 查询参数鉴权；
同时支持 Referer 较松的平台先试 no-referrer 直连、失败自动回退后端流代理。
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
  .sub { margin-top: 8px; font-size: 12px; color: #b7bcc8; display: flex; gap: 14px; flex-wrap: wrap; }
  .side { position: absolute; right: 16px; bottom: 110px; z-index: 4; display: flex;
    flex-direction: column; align-items: center; gap: 16px; }
  .ibtn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid rgba(255,255,255,.16);
    background: rgba(22,24,32,.55); backdrop-filter: blur(8px); color: #fff; font-size: 19px;
    display: flex; align-items: center; justify-content: center; cursor: pointer; user-select: none; }
  .ibtn:hover { background: rgba(50,54,70,.75); }
  .itxt { font-size: 11px; color: #d5d8e0; margin-top: -10px; }
  .topbar { position: fixed; top: 0; left: 0; right: 0; z-index: 20; display: flex;
    align-items: center; justify-content: space-between; padding: 12px 16px;
    background: linear-gradient(rgba(0,0,0,.55), transparent); gap: 10px; }
  .chips { display: flex; gap: 8px; overflow-x: auto; scrollbar-width: none; }
  .chips::-webkit-scrollbar { display: none; }
  .chip { white-space: nowrap; padding: 6px 14px; border-radius: 999px; font-size: 13px;
    background: rgba(30,32,42,.6); border: 1px solid rgba(255,255,255,.12); color: #cfd3dc;
    cursor: pointer; backdrop-filter: blur(8px); }
  .chip.on { background: #fff; color: #111; font-weight: 700; border-color: #fff; }
  .tools { display: flex; gap: 8px; align-items: center; flex-shrink: 0; }
  .tbtn { height: 34px; padding: 0 12px; border-radius: 999px; font-size: 12px;
    background: rgba(30,32,42,.65); border: 1px solid rgba(255,255,255,.16); color: #eee;
    cursor: pointer; backdrop-filter: blur(8px); }
  #hud { position: fixed; left: 50%; bottom: 14px; transform: translateX(-50%); z-index: 15;
    font-size: 12px; color: rgba(255,255,255,.72); background: rgba(16,18,26,.55);
    padding: 4px 12px; border-radius: 999px; pointer-events: none; opacity: 0; transition: opacity .3s; }
  #hud.show { opacity: 1; }
  #panel { position: fixed; top: 58px; right: 16px; width: 310px; max-width: 92vw; z-index: 30;
    background: rgba(18,20,28,.94); border: 1px solid rgba(255,255,255,.14); border-radius: 14px;
    padding: 12px 14px; font-size: 12px; display: none; backdrop-filter: blur(14px); }
  #panel.show { display: block; }
  #panel h4 { margin: 0 0 8px; font-size: 13px; color: #fff; }
  .prow { padding: 6px 0; border-top: 1px solid rgba(255,255,255,.07); line-height: 1.5; }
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
  <div class="chips" id="chips">
    <div class="chip on" data-p="all">全部</div>
    <div class="chip" data-p="douyin">抖音</div>
    <div class="chip" data-p="kuaishou">快手</div>
    <div class="chip" data-p="bilibili">B站</div>
    <div class="chip" data-p="tiktok">TikTok</div>
  </div>
  <div class="tools">
    <button class="tbtn" id="muteBtn">🔇 静音</button>
    <button class="tbtn" id="statBtn">池子</button>
    <button class="tbtn" id="refBtn" title="强制抓新一批 (R)">↻ 换批</button>
  </div>
</div>
<div id="feed"></div>
<div id="empty"><div id="emptyTxt">正在拉取四个平台的视频…</div>
  <button class="tbtn" id="retryBtn">立即重试</button></div>
<div id="hud"></div>
<div id="panel"><h4>各平台采集池状态</h4><div id="panelBody"></div></div>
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
  let items = [];
  let keys = new Set();
  let nodes = [];
  let activeIdx = -1;
  let loading = false;
  let muted = true;
  let globalErrs = '';

  function apiURL(path, params) {
    const u = new URL(path, location.origin);
    Object.entries(params || {}).forEach(([k, v]) => u.searchParams.set(k, v));
    if (TOKEN) u.searchParams.set('t', TOKEN);
    return u.toString();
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
    hudTimer = setTimeout(() => hud.classList.remove('show'), ms || 1800);
  }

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
    el.innerHTML =
      '<div class="bg" style="background-image:url(&quot;' + (it.cover ? mediaURL(it.cover) : '') + '&quot;)"></div>' +
      '<div class="stage">' +
        (it.cover ? '<img class="poster" referrerpolicy="no-referrer" src="' + esc(initCover) + '">' : '') +
        '<video playsinline webkit-playsinline loop preload="none" referrerpolicy="no-referrer"></video>' +
      '</div>' +
      '<div class="shade"></div>' +
      '<div class="meta">' +
        '<div class="author"><span class="badge b-' + esc(it.platform) + '">' + (LABELS[it.platform] || it.platform) + '</span><span>@' + esc(it.author || '佚名') + '</span></div>' +
        '<div class="desc">' + esc(it.title || '(无标题)') + '</div>' +
        '<div class="sub"><span>♥ ' + fmtNum(it.likes) + '</span>' + (dur ? '<span>⏱ ' + dur + '</span>' : '') + '<span>原始直链已就绪</span></div>' +
      '</div>' +
      '<div class="side">' +
        '<div class="ibtn playBtn" title="播放/暂停 (空格)">⏸</div>' +
        '<div class="ibtn openBtn" title="打开原站">↗</div><div class="itxt">原站</div>' +
      '</div>';

    const v = el.querySelector('video');
    const poster = el.querySelector('.poster');
    const bg = el.querySelector('.bg');
    const playBtn = el.querySelector('.playBtn');
    const desc = el.querySelector('.desc');
    const cands = streamCandidates(it);
    let ci = 0, tried = false, retrying = false;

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

    v.addEventListener('loadeddata', function () {
      if (poster && v.videoWidth > 0) poster.classList.add('hide');
    });
    v.addEventListener('playing', function () {
      if (poster && v.videoWidth > 0) poster.classList.add('hide');
      el.querySelector('.sub span:last-child').textContent = '播放中 · 源 ' + (ci === 0 ? '1' : '直连');
      playBtn.textContent = '⏸';
    });
    v.addEventListener('pause', function () { playBtn.textContent = '▶'; });
    v.addEventListener('click', function () {
      if (v.paused) v.play().catch(function () {}); else v.pause();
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
      el.querySelector('.sub span:last-child').textContent = '直链暂不可用（点原站看）';
      if (poster) { poster.style.display = ''; poster.classList.remove('hide'); }
      return false;
    }
    el._nextCand = nextCandidate;
    el._stallSince = 0;
    v.addEventListener('error', function () {
      if (!v.getAttribute('src')) return;
      nextCandidate();
    });

    playBtn.onclick = function (e) {
      e.stopPropagation();
      if (v.paused) { ensureLoaded(i); v.play().catch(function () {}); }
      else v.pause();
    };
    el.querySelector('.openBtn').onclick = function (e) {
      e.stopPropagation();
      if (it.share_url) window.open(it.share_url, '_blank', 'noopener');
    };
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
    const prev = activeIdx >= 0 ? nodes[activeIdx] : null;
    if (prev) {
      const pv = prev.querySelector('video');
      pv.pause();
    }
    activeIdx = idx;
    ensureLoaded(idx);
    const el = nodes[idx];
    if (!el) return;
    const v = el.querySelector('video');
    v.muted = muted;
    v.play().catch(function () {});
    if (idx >= items.length - 5) fetchMore(false);
  }

  async function fetchMore(refresh, waitSec) {
    if (loading) return;
    loading = true;
    if (!items.length) {
      emptyBox.style.display = 'flex';
      emptyTxt.textContent = '正在拉取视频（首次冷启动部分平台约需 15~30 秒）…';
    }
    try {
      const r = await fetch(apiURL('/api/shorts', { p: curPlat, n: 24, refresh: refresh ? 1 : 0, wait: waitSec || 0 }), {
        headers: TOKEN ? { 'X-Fleet-Token': TOKEN } : {}
      });
      if (r.status === 401) {
        document.getElementById('tokenBox').classList.add('show');
        emptyTxt.textContent = '缺少或错误的 token';
        loading = false;
        return;
      }
      const j = await r.json();
      if (j.stats) renderStats(j.stats, j.pending);
      const add = [];
      (j.items || []).forEach(function (it) {
        const k = it.platform + ':' + it.id;
        if (!keys.has(k) && it.video) { keys.add(k); add.push(it); }
      });
      if (add.length) {
        const base = items.length;
        add.forEach(function (it, k) {
          const el = makeCard(it, base + k);
          feed.appendChild(el);
          nodes.push(el);
          items.push(it);
          io.observe(el);
        });
      }
      if (!items.length) {
        emptyBox.style.display = 'flex';
        emptyTxt.textContent = (j.pending && j.pending.length)
          ? ('部分来源还在抓取：' + j.pending.map(p => LABELS[p]).join('、') + '，自动刷新中…')
          : ('暂未拿到视频，点「换批」或检查池子错误信息');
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

  let lastStats = {};
  function renderStats(stats, pending) {
    lastStats = stats || lastStats;
    const b = document.getElementById('panelBody');
    let html = '';
    ['douyin', 'kuaishou', 'bilibili', 'tiktok'].forEach(function (p) {
      const s = lastStats[p];
      if (!s) return;
      const st = s.err
        ? '<span class="bad">异常：' + esc(s.err) + '</span>'
        : (s.pool > 0 ? '<span class="ok">池内 ' + s.pool + ' 条 · 累计入池 ' + s.total + '</span>'
                      : '<span class="dim">' + (s.fetching ? '抓取中…' : '待抓取') + '</span>');
      html += '<div class="prow"><b>' + esc(s.label || p) + '</b> ' + st +
        (s.fetching ? ' <span class="dim">(抓取中)</span>' : '') + '</div>';
    });
    b.innerHTML = html;
    if (items.length && Object.values(lastStats).some(s => s.err)) {
      globalErrs = Object.entries(lastStats).filter(([, s]) => s.err).map(([p, s]) => LABELS[p]).join('、');
    } else globalErrs = '';
  }

  function switchPlat(p, firstBoot) {
    curPlat = p;
    document.querySelectorAll('.chip').forEach(c => c.classList.toggle('on', c.dataset.p === p));
    feed.innerHTML = '';
    items = []; keys = new Set(); nodes = []; activeIdx = -1;
    lastStats = {};
    fetchMore(true, firstBoot ? 25 : 0).then(function () {
      // 冷启动若还没货，每 3 秒自动补拉，最多 8 次
      let tries = 0;
      const t = setInterval(function () {
        tries++;
        if (items.length >= 6 || curPlat !== p || tries >= 10 || loading) {
          if (items.length || tries >= 10 || curPlat !== p) clearInterval(t);
          return;
        }
        fetchMore(false);
      }, 3000);
    });
  }

  document.querySelectorAll('.chip').forEach(function (c) {
    c.onclick = function () { switchPlat(c.dataset.p, false); };
  });

  document.getElementById('muteBtn').onclick = function () {
    muted = !muted;
    this.textContent = muted ? '🔇 静音' : '🔊 有声';
    document.querySelectorAll('video').forEach(v => { v.muted = muted; });
    if (!muted && activeIdx >= 0) nodes[activeIdx].querySelector('video').play().catch(function () {});
  };
  document.getElementById('statBtn').onclick = function () { panel.classList.toggle('show'); };
  document.getElementById('refBtn').onclick = function () {
    toast('正在换一批…');
    fetchMore(true).then(() => {
      if (items.length) { nodes[0].scrollIntoView(); }
      toast('已更新');
    });
  };
  document.getElementById('retryBtn').onclick = function () { fetchMore(true); };
  document.getElementById('tokenSave').onclick = function () {
    TOKEN = document.getElementById('tokenIn').value.trim();
    try { localStorage.setItem('skynet_token', TOKEN); } catch (e) {}
    document.getElementById('tokenBox').classList.remove('show');
    fetchMore(true);
  };

  document.addEventListener('keydown', function (e) {
    if (document.getElementById('tokenBox').classList.contains('show')) return;
    if (e.key === 'ArrowDown' || e.key === 'j') {
      e.preventDefault();
      const n = Math.min(nodes.length - 1, activeIdx + 1);
      if (n >= 0 && nodes[n]) nodes[n].scrollIntoView({ behavior: 'smooth' });
    } else if (e.key === 'ArrowUp' || e.key === 'k') {
      e.preventDefault();
      const n = Math.max(0, activeIdx - 1);
      if (nodes[n]) nodes[n].scrollIntoView({ behavior: 'smooth' });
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
    if (!items.length && !loading) fetchMore(false);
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
    // 后台静默看池子状态（只在池子面板打开时刷新详情）
    if (panel.classList.contains('show') && !loading) fetchMore(false);
  }, 15000);
})();
</script>
</body>
</html>
"""
