let currentView = "home";
let wallCat = "all"; // all | tv | anime | variety | doc | movie
let wallSearch = "";

let followState = "active"; // active | completed
let followCat = "all";
let followSearch = "";

let rssSubTab = "feeds"; // feeds | rules | history
let rssHistFilter = "all"; // all | pushed | failed | exhausted | skipped_dup
let rssHistOffset = 0;
const RSS_HIST_PAGE_SIZE = 50;
let dlSubTab = "rules"; // rules | torrents | renamer | cd2
let libSubTab = "gaps"; // gaps | conn
let gapOffset = 0;
const GAP_PAGE_SIZE = 100;

let _cachedFeeds = [];
let _cachedRssRules = [];
let _cachedQbClients = [];
let _cachedDownloadTargets = [];
let _cachedQbRules = [];
let _cachedDeleteRules = [];
let _cachedRenameRules = [];
let _gapLibs = new Set();
let _gapConfigLoaded = false;
let _gapPollTimer = null;
let _lastWallData = null;
let _imeComposing = false;
let _cachedDvExclDefault = "DV";

function _syncCachedDvDefault(pol) {
  const tags = [...(pol?.exclude_tags || []), ...(pol?.anime_exclude_tags || [])];
  if (tags.includes("PURE_DV") && !(pol?.exclude_tags || []).includes("DV")) {
    _cachedDvExclDefault = "PURE_DV";
  } else if (tags.includes("PURE_DV")) {
    _cachedDvExclDefault = "PURE_DV";
  } else if (tags.includes("DV")) {
    _cachedDvExclDefault = "DV";
  } else {
    _cachedDvExclDefault = "";
  }
}

const VIEW_TITLES = {
  home: "首页",
  following: "已追更",
  rss: "RSS订阅源",
  downloader: "下载器管理",
  library: "媒体库管理",
};

const CAT_TABS = [
  ["all", "全部"],
  ["tv", "剧集"],
  ["anime", "番剧"],
  ["donghua", "国漫"],
  ["variety", "综艺"],
  ["doc", "纪录片"],
  ["movie", "电影"],
];
const CAT_LABEL = { tv: "剧集", anime: "番剧", donghua: "国漫", variety: "综艺", doc: "纪录片", movie: "电影" };
const JOB_NAMES = {
  emby_sync: "Emby 同步",
  rss_poll: "RSS 抓取",
  qb_watch: "新种即时重命名",
  qb_manager: "qBittorrent 巡检",
  renamer: "自动重命名",
  cd2_cleanup: "网盘清理",
  upgrade_cleanup: "旧种清理",
  hotlist_sync: "热播榜同步",
};

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), 2500);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const txt = await res.text();
  let data = null;
  try { data = txt ? JSON.parse(txt) : null; } catch { data = txt; }
  if (res.status === 401) {
    if (!path.startsWith("/api/auth/")) openLoginOverlay();
    throw new Error(data?.detail || "需要登录");
  }
  if (!res.ok) throw new Error(data?.detail || data?.message || `HTTP ${res.status}`);
  return data;
}

function openDrawer(title, html, wide = false) {
  const panel = document.getElementById("drawerPanel");
  panel.classList.toggle("drawer-wide", !!wide);
  document.getElementById("drawerTitle").textContent = title;
  document.getElementById("drawerBody").innerHTML = html;
  document.getElementById("drawerBackdrop").classList.remove("hidden");
  panel.classList.remove("hidden");
}

function closeDrawer() {
  document.getElementById("drawerBackdrop").classList.add("hidden");
  document.getElementById("drawerPanel").classList.add("hidden");
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.getElementById("drawerPanel")?.classList.contains("hidden")) {
    closeDrawer();
  }
});

function switchHtml(idOrCls, checked, attr = "") {
  return `<label class="switch"><input type="checkbox" ${idOrCls} ${checked ? "checked" : ""} ${attr}/><span class="switch-slider"></span></label>`;
}

function fmtLocalTime(isoStr, emptyText = "-") {
  if (!isoStr) return emptyText;
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr).replace("T", " ").slice(0, 16);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function updateModePill(mode) {
  const el = document.getElementById("sideModePill");
  if (!el) return;
  if (!mode || typeof mode !== "object") {
    el.textContent = "状态未知";
    el.className = "tag";
    return;
  }
  const allLive = !mode.auto_download_dry_run && !mode.qb_manager_dry_run && !mode.renamer_dry_run && !mode.cd2_cleanup_dry_run;
  const anyLive = !mode.auto_download_dry_run || !mode.qb_manager_dry_run || !mode.renamer_dry_run || !mode.cd2_cleanup_dry_run;
  if (allLive) { el.textContent = "自动运行"; el.className = "tag tag-ok"; }
  else if (anyLive) { el.textContent = "部分运行"; el.className = "tag tag-info"; }
  else { el.textContent = "观察模式"; el.className = "tag tag-warn"; }
}

document.getElementById("sideNav").addEventListener("click", (e) => {
  const btn = e.target.closest(".side-item");
  if (!btn) return;
  switchView(btn.dataset.view);
});

function switchView(view) {
  if (!VIEW_TITLES[view]) view = "home";
  currentView = view;
  document.getElementById("viewTitle").textContent = VIEW_TITLES[view] || view;
  document.querySelectorAll(".side-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  if (location.hash !== `#${view}`) history.replaceState(null, "", `#${view}`);
  renderCurrentView();
}

window.addEventListener("hashchange", () => {
  const h = (location.hash || "").replace(/^#/, "");
  if (VIEW_TITLES[h] && h !== currentView) switchView(h);
});

function goTmdbSettings() {
  libSubTab = "conn";
  switchView("library");
}

function openLoginOverlay() {
  openDrawer("登录", `
    <label class="field"><span class="field-lbl">访问密码</span><input type="password" id="loginPw" onkeydown="if(event.key==='Enter')submitLogin()" /></label>
    <button class="btn btn-primary" onclick="submitLogin()">登录</button>
  `);
  setTimeout(() => document.getElementById("loginPw")?.focus(), 50);
}

async function submitLogin() {
  const pw = document.getElementById("loginPw")?.value || "";
  try {
    await api("/api/auth/login", { method: "POST", body: JSON.stringify({ password: pw }) });
    closeDrawer();
    toast("登录成功");
    await bootApp();
  } catch (err) {
    toast(err.message || "登录失败");
  }
}

async function doLogout() {
  await api("/api/auth/logout", { method: "POST" });
  openLoginOverlay();
}

async function renderCurrentView() {
  try {
    if (currentView === "home") await renderHomeWall(false);
    else if (currentView === "following") await renderFollowingView(false);
    else if (currentView === "rss") await renderRssView();
    else if (currentView === "downloader") await renderDownloaderView();
    else if (currentView === "library") await renderLibraryView();
    refreshHealthDot();
  } catch (err) {
    toast(err.message);
  }
}

async function refreshHealthDot() {
  try {
    const s = await api("/api/library/status-summary");
    window._lastStatusSummary = s;
    const dot = document.getElementById("healthDot");
    const txt = document.getElementById("healthTxt");
    if (dot) dot.className = `dot dot-${s.level || "ok"}`;
    if (txt) txt.textContent = s.issue_count > 0 ? `${s.issue_count} 项提示` : "正常";
  } catch {
    /* ignore */
  }
}

async function openHealthDrawer() {
  await refreshHealthDot();
  const s = window._lastStatusSummary;
  if (!s) return;
  const rows = (s.items || []).map((it) => `
    <div class="spec-card" style="margin-bottom:8px">
      <div class="row" style="gap:8px">
        <span class="dot dot-${esc(it.status)}"></span>
        <strong>${esc(it.label)}</strong>
      </div>
      <div class="row" style="gap:8px">
        <span class="muted">${esc(it.detail)}</span>
        ${it.key === "tmdb" && it.status !== "ok" ? `<button class="btn btn-xs btn-primary" onclick="closeDrawer();goTmdbSettings()">去配置</button>` : ""}
        ${it.key === "rss" && it.status === "err" ? `<button class="btn btn-xs" onclick="closeDrawer();switchView('rss')">查看</button>` : ""}
        ${it.key === "qb" && it.status === "err" ? `<button class="btn btn-xs" onclick="closeDrawer();dlSubTab='rules';switchView('downloader')">查看</button>` : ""}
        ${it.key === "ident" ? `<button class="btn btn-xs btn-primary" onclick="closeDrawer();openPendingIdentListDrawer()">处理</button>` : ""}
      </div>
    </div>
  `).join("");
  openDrawer("系统状态", rows || `<div class="muted">全部正常</div>`);
}

function renderPosterCard(c, showWashCount = false) {
  const phCls = `poster-ph-${Math.abs(Number(c.tmdb_id || 0)) % 6}`;
  const posterImg = c.poster_url
    ? `<img src="${esc(c.poster_url)}" loading="lazy" alt="${esc(c.title)}" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'" /><div class="poster-placeholder ${phCls}" style="display:none">${esc(c.title)}</div>`
    : `<div class="poster-placeholder ${phCls}">${esc(c.title)}</div>`;
  const leftBadge = c.qb_status
    ? `<span class="poster-badge-dark poster-badge-qb">${esc(c.qb_status)}</span>`
    : c.sub_status === "completed"
    ? `<span class="poster-badge-dark poster-badge-done">已完结</span>`
    : c.missing_ep_count > 0
    ? `<span class="poster-badge-dark poster-badge-warn">缺 ${c.missing_ep_count} 集</span>`
    : c.subscribed
    ? `<span class="poster-badge-dark poster-badge-sub">追更中</span>`
    : c.in_emby
    ? `<span class="poster-badge-dark">库内</span>`
    : `<span></span>`;
  const rightBadge = c.best_spec_badge ? `<span class="poster-badge-dark">${esc(c.best_spec_badge)}</span>` : "";
  const progBar = c.progress_pct > 0
    ? `<div class="poster-prog ${c.progress_pct >= 100 ? "done" : ""}"><span style="width:${Math.min(100, c.progress_pct)}%"></span></div>`
    : "";
  const scrimLeft = c.aired_ep_count > 0 && c.subscribed
    ? `Emby ${c.emby_ep_count}/${c.aired_ep_count}`
    : (c.sub_spec_label || (c.in_emby ? `Emby ${c.emby_ep_count}集` : ""));
  const metaParts = [
    CAT_LABEL[c.category] || c.category,
    c.latest_ep_code || (c.year ? String(c.year) : ""),
    showWashCount && c.upgrade_count > 0 ? `洗版 ${c.upgrade_count}` : (c.spec_count > 0 ? `${c.spec_count} 规格` : ""),
  ].filter(Boolean).join(" · ");

  return `
    <div class="poster-card" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind)}" onclick="openMediaDetail(Number(this.dataset.tid), this.dataset.kind)">
      <div class="poster-media">
        ${posterImg}
        <div class="poster-badges-top">${leftBadge}${rightBadge}</div>
        <div class="poster-scrim">
          <span>${esc(scrimLeft)}</span>
          <span>${c.year || ""}</span>
        </div>
        ${progBar}
      </div>
      <div class="poster-info">
        <div class="poster-title" title="${esc(c.title)}">${esc(c.title)}</div>
        <div class="poster-meta">${esc(metaParts)}</div>
      </div>
    </div>
  `;
}

function renderTopModeBar(modeKey, modeLabel, mode, actionsHtml) {
  const isLive = modeKey && mode ? !mode[modeKey] : false;
  const sw = modeKey && mode
    ? `<label class="row" style="gap:6px;font-size:12px"><span>${esc(modeLabel)}</span>${switchHtml("", isLive, `data-mode-key="${esc(modeKey)}" onchange="toggleMode(this.dataset.modeKey, this.checked)"`)}<span class="tag ${isLive ? "tag-ok" : "tag-warn"}">${isLive ? "自动" : "观察"}</span></label>`
    : "";
  document.getElementById("topbarActions").innerHTML = `<div class="row" style="gap:10px">${sw}${actionsHtml}</div>`;
}

/* ==================== 1. 首页海报墙 ==================== */
async function renderHomeWall(refreshQb = false) {
  const data = await api(`/api/wall?category=${wallCat}&search=${encodeURIComponent(wallSearch)}&refresh_qb=${refreshQb}`);
  _lastWallData = data;
  updateModePill(data.mode);
  renderTopModeBar("auto_download_dry_run", "自动下载", data.mode, `
    <button class="btn" onclick="openHotlistDrawer()">热播榜</button>
    <button class="btn" onclick="openChasePolicyDrawer()">追更规则</button>
    <button class="btn" onclick="openManualSubDrawer()">+ 手动订阅</button>
    <button class="btn" onclick="renderHomeWall(true)">刷新</button>
    <button class="btn btn-primary" onclick="runAutoDownloadNow()">立即执行</button>
  `);

  const identBanner = data.pending_ident_count > 0 ? `
    <div class="panel alert-panel">
      <div class="alert-item">
        <div class="row" style="gap:8px">
          <span class="tag tag-warn">待识别 TMDB</span>
          <strong>${data.pending_ident_count} 项</strong>
        </div>
        <button class="btn btn-xs btn-primary" onclick="openPendingIdentListDrawer()">逐条处理</button>
      </div>
    </div>
  ` : "";

  const lowRatingBanner = (data.low_rating_count || 0) > 0 ? `
    <div class="panel alert-panel">
      <div class="alert-item">
        <div class="row" style="gap:8px">
          <span class="tag tag-err">低分剧集</span>
          <strong>${data.low_rating_count} 部</strong>
        </div>
        <button class="btn btn-xs btn-primary" onclick="openLowRatingDrawer()">逐条处理</button>
      </div>
    </div>
  ` : "";

  const cardsHtml = (data.cards || []).map((c) => renderPosterCard(c, false)).join("");
  const catBtnsHtml = CAT_TABS.map(([k, lbl]) => `<button class="seg-btn ${wallCat === k ? "active" : ""}" onclick="setWallCat('${k}')">${lbl} (${data.counts[k] ?? 0})</button>`).join("");
  const emptyWallHtml = data.has_tmdb_key === false && data.pending_ident_count === 0
    ? `<div class="panel"><div class="empty">未配置 TMDB API Key <button class="btn btn-xs btn-primary" style="margin-left:8px" onclick="goTmdbSettings()">去配置</button></div></div>`
    : wallSearch
    ? `<div class="panel"><div class="empty">暂无匹配海报 <button class="btn btn-xs btn-primary" style="margin-left:8px" data-q="${esc(wallSearch)}" onclick="openManualSubDrawer(this.dataset.q)">搜 TMDB 订阅</button></div></div>`
    : `<div class="panel"><div class="empty">暂无符合显示条件的海报</div></div>`;
  const resultsHtml = `
    ${identBanner}
    ${lowRatingBanner}
    ${cardsHtml ? `<div class="poster-grid">${cardsHtml}</div>` : emptyWallHtml}
  `;

  const existSeg = document.getElementById("wallCatSeg");
  const existRes = document.getElementById("wallResultsWrap");
  if (existSeg && existRes) {
    existSeg.innerHTML = catBtnsHtml;
    existRes.innerHTML = resultsHtml;
    return;
  }

  document.getElementById("viewContent").innerHTML = `
    <div class="panel">
      <div class="toolbar">
        <div class="row" style="gap:8px;flex-wrap:wrap">
          <div class="seg" id="wallCatSeg">${catBtnsHtml}</div>
          <button class="btn" onclick="openInspectCorrectDrawer()">识别纠错</button>
        </div>
        <div class="row">
          <input id="wallSearchIn" value="${esc(wallSearch)}" placeholder="搜索片名 / TMDB..." style="width:200px"
            oncompositionstart="_imeComposing=true"
            oncompositionend="_imeComposing=false;onWallSearch(this.value)"
            oninput="if(!_imeComposing)onWallSearch(this.value)" />
        </div>
      </div>
    </div>
    <div id="wallResultsWrap">${resultsHtml}</div>
  `;
}

function setWallCat(c) { wallCat = c; renderHomeWall(false); }
let _wsTimer = null;
function onWallSearch(v) {
  wallSearch = v;
  clearTimeout(_wsTimer);
  _wsTimer = setTimeout(() => renderHomeWall(false), 240);
}

/* ==================== 1B. 已追更（追更中 / 已完结继续洗版） ==================== */
async function renderFollowingView(refreshQb = false) {
  const data = await api(`/api/wall/following?state=${followState}&category=${followCat}&search=${encodeURIComponent(followSearch)}&refresh_qb=${refreshQb}`);
  updateModePill(data.mode);
  renderTopModeBar("auto_download_dry_run", "自动下载", data.mode, `
    <button class="btn" onclick="openHotlistDrawer()">热播榜</button>
    <button class="btn" onclick="openChasePolicyDrawer()">追更规则</button>
    <button class="btn" onclick="openManualSubDrawer()">+ 手动订阅</button>
    <button class="btn" onclick="renderFollowingView(true)">刷新</button>
    <button class="btn btn-primary" onclick="runAutoDownloadNow()">立即执行</button>
  `);

  const stateBtnsHtml = `
    <button class="seg-btn ${followState === "active" ? "active" : ""}" onclick="setFollowState('active')">追更中 (${data.state_counts?.active ?? 0})</button>
    <button class="seg-btn ${followState === "completed" ? "active" : ""}" onclick="setFollowState('completed')">已完结 (${data.state_counts?.completed ?? 0})</button>
  `;
  const catBtnsHtml = CAT_TABS.map(([k, lbl]) => `<button class="seg-btn ${followCat === k ? "active" : ""}" onclick="setFollowCat('${k}')">${lbl} (${data.counts[k] ?? 0})</button>`).join("");
  const cardsHtml = (data.cards || []).map((c) => renderPosterCard(c, true)).join("");
  const resultsHtml = cardsHtml ? `<div class="poster-grid">${cardsHtml}</div>` : `<div class="panel"><div class="empty">${followState === "completed" ? "暂无已完结订阅" : "暂无追更中订阅"}</div></div>`;

  const existState = document.getElementById("followStateSeg");
  const existCat = document.getElementById("followCatSeg");
  const existRes = document.getElementById("followResultsWrap");
  if (existState && existCat && existRes) {
    existState.innerHTML = stateBtnsHtml;
    existCat.innerHTML = catBtnsHtml;
    existRes.innerHTML = resultsHtml;
    return;
  }

  document.getElementById("viewContent").innerHTML = `
    <div class="panel">
      <div class="toolbar">
        <div class="row" style="gap:10px;flex-wrap:wrap">
          <div class="seg" id="followStateSeg">${stateBtnsHtml}</div>
          <div class="seg" id="followCatSeg">${catBtnsHtml}</div>
        </div>
        <input id="followSearchIn" value="${esc(followSearch)}" placeholder="搜索已追更片名..." style="width:190px"
          oncompositionstart="_imeComposing=true"
          oncompositionend="_imeComposing=false;onFollowSearch(this.value)"
          oninput="if(!_imeComposing)onFollowSearch(this.value)" />
      </div>
    </div>
    <div id="followResultsWrap">${resultsHtml}</div>
  `;
}

function setFollowState(s) { followState = s; renderFollowingView(false); }
function setFollowCat(c) { followCat = c; renderFollowingView(false); }
let _fsTimer = null;
function onFollowSearch(v) {
  followSearch = v;
  clearTimeout(_fsTimer);
  _fsTimer = setTimeout(() => renderFollowingView(false), 240);
}

const CHASE_RES_OPTS = [
  ["720p", "720p"],
  ["1080i", "1080i"],
  ["1080p", "1080p"],
  ["2160p", "2160p"],
  ["8k", "8K"],
];
const CHASE_TAG_OPTS = [
  ["SDR", "SDR"],
  ["HDR", "HDR"],
  ["HDR_60FPS", "HDR 60FPS"],
  ["DV", "DV"],
];

function _resOptionsHtml(selected) {
  const cur = String(selected || "2160p").toLowerCase();
  return CHASE_RES_OPTS.map(([v, lbl]) => `<option value="${v}" ${v === cur ? "selected" : ""}>${lbl}</option>`).join("");
}

function _tagOptionsHtml(selected) {
  const cur = String(selected || "HDR").toUpperCase();
  return CHASE_TAG_OPTS.map(([v, lbl]) => `<option value="${v}" ${v === cur ? "selected" : ""}>${lbl}</option>`).join("");
}

function _subToMinTag(sub) {
  if (!sub) return "HDR";
  if (sub.target_hfr) return "HDR_60FPS";
  const dr = String(sub.target_dr || "HDR").toUpperCase();
  return dr === "DV_HDR" ? "DV" : dr;
}

async function openChasePolicyDrawer() {
  const pol = await api("/api/wall/chase-policy");
  _syncCachedDvDefault(pol);
  const tvRaw = pol.exclude_tags || [];
  const anRaw = pol.anime_exclude_tags || [];
  const hasPureDv = (tvRaw.includes("PURE_DV") && !tvRaw.includes("DV")) || (anRaw.includes("PURE_DV") && !anRaw.includes("DV"));
  const tvExcl = new Set(tvRaw.filter((t) => t !== "PURE_DV"));
  const anExcl = new Set(anRaw.filter((t) => t !== "PURE_DV"));
  const mkPills = (id, activeSet) => CHASE_TAG_OPTS.map(
    ([v, lbl]) => `<span class="pill ${activeSet.has(v) ? "active" : ""}" data-tag="${v}" onclick="toggleChaseExclPill(this)">${lbl}</span>`
  ).join("");
  const hlOn = pol.hotlist_enabled === true;
  const ep1Tip = "热播榜已启用，关闭后可开启";
  const ep1RowHtml = hlOn
    ? `<div class="switch-row is-disabled" title="${ep1Tip}"><span>剧集首集自动追更</span>${switchHtml('id="cpAutoEp1"', false, `disabled title="${ep1Tip}"`)}</div>`
    : `<div class="switch-row"><span>剧集首集自动追更</span>${switchHtml('id="cpAutoEp1"', pol.auto_ep1_tv_donghua === true)}</div>`;
  openDrawer("默认追更规则", `
    <div class="field-lbl" style="margin-bottom:6px">剧集 / 国漫</div>
    <div class="grid-2" style="margin-bottom:8px">
      <label class="field" style="margin:0"><span class="field-lbl">最低分辨率</span><select id="cpMinRes">${_resOptionsHtml(pol.min_resolution)}</select></label>
      <label class="field" style="margin:0"><span class="field-lbl">最低规格</span><select id="cpMinTag">${_tagOptionsHtml(pol.min_tag)}</select></label>
    </div>
    <div class="field" style="margin-bottom:12px">
      <span class="field-lbl">排除标签</span>
      <div class="pill-group" id="cpExclPills">${mkPills("cpExclPills", tvExcl)}</div>
    </div>
    <div class="field-lbl" style="margin-bottom:6px">番剧</div>
    <div class="grid-2" style="margin-bottom:8px">
      <label class="field" style="margin:0"><span class="field-lbl">最低分辨率</span><select id="cpAnRes">${_resOptionsHtml(pol.anime_min_resolution || "1080p")}</select></label>
      <label class="field" style="margin:0"><span class="field-lbl">最低规格</span><select id="cpAnTag">${_tagOptionsHtml(pol.anime_min_tag || "SDR")}</select></label>
    </div>
    <div class="field" style="margin-bottom:10px">
      <span class="field-lbl">排除标签</span>
      <div class="pill-group" id="cpAnExclPills">${mkPills("cpAnExclPills", anExcl)}</div>
    </div>
    <div class="switch-row"><span>仅排除纯 DV</span>${switchHtml('id="cpPureDv"', hasPureDv, 'onchange="onChasePureDvChange(this)"')}</div>
    ${ep1RowHtml}
    <div class="switch-row"><span>番剧自动追更</span>${switchHtml('id="cpAutoAnime"', pol.auto_anime !== false)}</div>
    <div class="switch-row"><span>番剧 CR 优先</span>${switchHtml('id="cpAnCr"', pol.anime_require_cr !== false)}</div>
    <div class="switch-row"><span>低规格兜底</span>${switchHtml('id="cpSdrFb"', pol.sdr_fallback !== false)}</div>
    <div class="switch-row" style="margin-bottom:12px"><span>同步已订阅</span>${switchHtml('id="cpApplyAuto"', false)}</div>
    <button class="btn btn-primary" onclick="saveChasePolicyDrawer()">保存</button>
  `);
}

function _renderHotlistItemsHtml(st) {
  const actMap = {
    subscribed: ["新订", "tag-ok"],
    revived: ["续追", "tag-ok"],
    existing: ["追更中", ""],
    in_library: ["已在库", ""],
    ignored: ["已忽略", ""],
    paused: ["已暂停", ""],
    unmatched: ["未匹配", "tag-warn"],
  };
  const lastTxt = st?.last_synced_at ? st.last_synced_at.replace("T", " ").slice(5, 16) : "";
  const errHtml = st?.last_error ? `<div class="tag tag-warn" style="margin-bottom:8px">${esc(st.last_error)}</div>` : "";
  const summaryHtml = lastTxt
    ? `<div class="muted" style="font-size:12px;margin:12px 0 8px">${esc(lastTxt)} · 入选 ${st.qualified_count || 0} · 新订 ${st.subscribed_count || 0}</div>`
    : "";
  const rows = (st?.items || []).map((it) => {
    const [lbl, cls] = actMap[it.action] || [it.action || "", ""];
    const srcTxt = it.source_summary || `${it.list_label || ""} #${it.rank || 0}`;
    const scoreTxt = it.rating > 0 ? Number(it.rating).toFixed(1) : "未开分";
    const clickAttr = it.tmdb_id ? `style="cursor:pointer;margin-bottom:6px" onclick="openMediaDetail(${Number(it.tmdb_id)}, 'tv')"` : `style="margin-bottom:6px"`;
    return `
      <div class="spec-card" ${clickAttr}>
        <div>
          <strong style="font-size:13px">${esc(it.title)}</strong>
          <div class="muted" style="font-size:11px">${esc(srcTxt)} · ${esc(scoreTxt)}</div>
        </div>
        <span class="tag ${cls}">${esc(lbl)}</span>
      </div>
    `;
  }).join("");
  return `${errHtml}${summaryHtml}${rows}`;
}

async function openHotlistDrawer() {
  const data = await api("/api/wall/hotlist");
  const cfg = data.config || {};
  const activePlatSet = new Set(cfg.platforms || []);
  const platPillsHtml = (data.available_platforms || []).map(
    (x) => `<span class="pill ${activePlatSet.has(x.id) ? "active" : ""}" data-hl-plat="${esc(x.id)}" onclick="this.classList.toggle('active')">${esc(x.label)}</span>`
  ).join("");
  const activeSet = new Set(cfg.lists || []);
  const pillsHtml = (data.available_lists || []).map(
    (x) => `<span class="pill ${activeSet.has(x.id) ? "active" : ""}" data-hl="${esc(x.id)}" onclick="this.classList.toggle('active')">${esc(x.label)}</span>`
  ).join("");
  openDrawer("热播榜", `
    <div class="switch-row" style="margin-bottom:10px"><span>启用</span>${switchHtml('id="hlEnabled"', cfg.enabled !== false)}</div>
    <div class="field" style="margin-bottom:10px">
      <span class="field-lbl">视频平台</span>
      <div class="pill-group" id="hlPlatformPills">${platPillsHtml}</div>
    </div>
    <div class="field" style="margin-bottom:10px">
      <span class="field-lbl">豆瓣榜单</span>
      <div class="pill-group" id="hlListPills">${pillsHtml}</div>
    </div>
    <div class="grid-2" style="margin-bottom:8px">
      <label class="field" style="margin:0"><span class="field-lbl">每榜前 N 名</span><input type="number" id="hlTopN" min="1" max="50" value="${cfg.top_n ?? 20}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">最低评分</span><input type="number" id="hlMinRating" min="0" max="9.5" step="0.1" value="${cfg.min_rating ?? 6.5}" /></label>
    </div>
    <div class="grid-2" style="margin-bottom:10px">
      <label class="field" style="margin:0"><span class="field-lbl">未开分前 N 名</span><input type="number" id="hlUnratedTopN" min="0" max="50" value="${cfg.unrated_top_n ?? 5}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">同步间隔(小时)</span><input type="number" id="hlIntervalHours" min="1" max="24" value="${cfg.interval_hours ?? 6}" /></label>
    </div>
    <div class="switch-row" style="margin-bottom:12px"><span>新订自动搜种</span>${switchHtml('id="hlSearchRss"', cfg.search_rss_on_subscribe !== false)}</div>
    <div class="row" style="gap:8px">
      <button class="btn btn-primary" onclick="saveHotlistDrawer()">保存</button>
      <button class="btn" id="hlSyncBtn" onclick="syncHotlistNow()">立即同步</button>
    </div>
    <div id="hlStateWrap">${_renderHotlistItemsHtml(data.state)}</div>
  `);
}

function _collectHotlistPayload() {
  return {
    enabled: document.getElementById("hlEnabled")?.checked ?? true,
    platforms: [...document.querySelectorAll("#hlPlatformPills .pill.active")].map((el) => el.dataset.hlPlat).filter(Boolean),
    lists: [...document.querySelectorAll("#hlListPills .pill.active")].map((el) => el.dataset.hl).filter(Boolean),
    top_n: Math.max(1, Math.min(50, Number(document.getElementById("hlTopN")?.value || 20))),
    min_rating: Math.max(0, Math.min(9.5, Number(document.getElementById("hlMinRating")?.value || 6.5))),
    unrated_top_n: Math.max(0, Math.min(50, Number(document.getElementById("hlUnratedTopN")?.value ?? 5))),
    interval_hours: Math.max(1, Math.min(24, Number(document.getElementById("hlIntervalHours")?.value || 6))),
    search_rss_on_subscribe: document.getElementById("hlSearchRss")?.checked ?? true,
  };
}

async function saveHotlistDrawer() {
  await api("/api/wall/hotlist", { method: "PUT", body: JSON.stringify(_collectHotlistPayload()) });
  toast("已保存");
  refreshHealthDot();
}

async function syncHotlistNow() {
  const btn = document.getElementById("hlSyncBtn");
  if (btn) { btn.disabled = true; btn.textContent = "同步中..."; }
  try {
    await api("/api/wall/hotlist", { method: "PUT", body: JSON.stringify(_collectHotlistPayload()) });
    const res = await api("/api/wall/hotlist/sync", { method: "POST" });
    const wrap = document.getElementById("hlStateWrap");
    if (wrap && res.state) wrap.innerHTML = _renderHotlistItemsHtml(res.state);
    toast(`入选 ${res.qualified_count || 0} 部 · 新订 ${res.subscribed_count || 0} 部`);
    renderCurrentView();
  } catch (err) {
    toast(err.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "立即同步"; }
  }
}

function toggleChaseExclPill(el) {
  el.classList.toggle("active");
  if (el.dataset.tag === "DV" && el.classList.contains("active")) {
    const pureEl = document.getElementById("cpPureDv");
    if (pureEl) pureEl.checked = false;
  }
}

function onChasePureDvChange(el) {
  if (!el?.checked) return;
  document.querySelectorAll('#cpExclPills .pill[data-tag="DV"], #cpAnExclPills .pill[data-tag="DV"]').forEach((p) => p.classList.remove("active"));
}

async function saveChasePolicyDrawer() {
  const pureDv = document.getElementById("cpPureDv")?.checked ?? false;
  const getTags = (id) => {
    const base = [...document.querySelectorAll(`#${id} .pill.active`)].map((x) => x.dataset.tag).filter(Boolean);
    if (!pureDv) return base;
    const filtered = base.filter((t) => t !== "DV");
    if (!filtered.includes("PURE_DV")) filtered.push("PURE_DV");
    return filtered;
  };
  const tvTags = getTags("cpExclPills");
  const anTags = getTags("cpAnExclPills");
  _syncCachedDvDefault({ exclude_tags: tvTags, anime_exclude_tags: anTags });
  await api("/api/wall/chase-policy", {
    method: "PUT",
    body: JSON.stringify({
      min_resolution: document.getElementById("cpMinRes").value,
      min_tag: document.getElementById("cpMinTag").value,
      exclude_tags: tvTags,
      anime_min_resolution: document.getElementById("cpAnRes").value,
      anime_min_tag: document.getElementById("cpAnTag").value,
      anime_exclude_tags: anTags,
      anime_require_cr: document.getElementById("cpAnCr").checked,
      auto_ep1_tv_donghua: (() => {
        const el = document.getElementById("cpAutoEp1");
        return Boolean(el && !el.disabled && el.checked);
      })(),
      auto_anime: document.getElementById("cpAutoAnime").checked,
      sdr_fallback: document.getElementById("cpSdrFb").checked,
      apply_to_auto_subs: document.getElementById("cpApplyAuto").checked,
    }),
  });
  closeDrawer();
  toast("追更规则已保存");
  renderCurrentView();
}

function onDvSwitchLink(exclId, pureId, changedEl) {
  const exclEl = document.getElementById(exclId);
  const pureEl = document.getElementById(pureId);
  if (!exclEl || !pureEl || !changedEl) return;
  if (changedEl.id === pureId && pureEl.checked) exclEl.checked = false;
  else if (changedEl.id === exclId && exclEl.checked) pureEl.checked = false;
}

function _dvSwitchesToTags(exclDv, pureDv, minTag = "") {
  if (String(minTag || "").toUpperCase() === "DV") return [];
  if (pureDv) return ["PURE_DV"];
  if (exclDv) return ["DV"];
  return [];
}

function openManualSubDrawer(initialQuery = "") {
  openDrawer("手动添加订阅", `
    <div class="grid-2" style="margin-bottom:10px">
      <label class="field" style="margin:0"><span class="field-lbl">分类</span>
        <select id="msCategory" onchange="onManualSubCatChange(this.value)">
          <option value="">自动判断</option>
          <option value="tv">剧集</option>
          <option value="anime">番剧</option>
          <option value="donghua">国漫</option>
          <option value="variety">综艺</option>
          <option value="doc">纪录片</option>
          <option value="movie">电影</option>
        </select>
      </label>
      <label class="field" style="margin:0"><span class="field-lbl">平台</span>
        <select id="msPlat">
          <option value="">不限</option>
          <option value="CR">CR</option>
          <option value="Baha">Baha</option>
          <option value="B-Global">B-Global</option>
        </select>
      </label>
    </div>
    <div class="grid-2" style="margin-bottom:10px">
      <label class="field" style="margin:0"><span class="field-lbl">最低分辨率</span><select id="msRes">${_resOptionsHtml("2160p")}</select></label>
      <label class="field" style="margin:0"><span class="field-lbl">最低规格</span><select id="msTag">${_tagOptionsHtml("HDR")}</select></label>
    </div>
    <div class="row" style="gap:14px;flex-wrap:wrap;margin-bottom:12px">
      <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="msSdrFb"', true)}<span>低规格兜底</span></label>
      <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="msExclDv"', _cachedDvExclDefault === "DV", 'onchange="onDvSwitchLink(\'msExclDv\',\'msPureDv\',this)"')}<span>排除 DV</span></label>
      <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="msPureDv"', _cachedDvExclDefault === "PURE_DV", 'onchange="onDvSwitchLink(\'msExclDv\',\'msPureDv\',this)"')}<span>仅排除纯 DV</span></label>
      <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="msOnlyNew"', false)}<span>仅追新集</span></label>
    </div>
    <div class="field">
      <span class="field-lbl">搜索 TMDB</span>
      <div class="row">
        <input id="msSearchIn" value="${esc(initialQuery || "")}" placeholder="输入剧名或番剧名..." style="flex:1" onkeydown="if(event.key==='Enter')searchManualSub()" />
        <button class="btn btn-primary" onclick="searchManualSub()">搜索</button>
      </div>
    </div>
    <div id="msSearchRes"></div>
  `);
  if (initialQuery) searchManualSub();
}

function onManualSubCatChange(cat) {
  const onlyNew = document.getElementById("msOnlyNew");
  if (onlyNew) onlyNew.checked = cat === "variety";
  const resEl = document.getElementById("msRes");
  const tagEl = document.getElementById("msTag");
  const platEl = document.getElementById("msPlat");
  if (cat === "anime") {
    if (resEl) resEl.value = "1080p";
    if (tagEl) tagEl.value = "SDR";
    if (platEl) platEl.value = "CR";
  }
}

async function searchManualSub() {
  const q = document.getElementById("msSearchIn").value.trim();
  if (!q) return;
  const out = document.getElementById("msSearchRes");
  out.innerHTML = `<div class="muted">搜索中...</div>`;
  const rows = await api(`/api/wall/tmdb-search?q=${encodeURIComponent(q)}`);
  out.innerHTML = rows.map((c) => `
    <div class="cand-card">
      <div class="row" style="align-items:flex-start;gap:10px;flex-wrap:nowrap">
        ${c.poster_path ? `<img src="/api/wall/poster/tmdb?path=${encodeURIComponent(c.poster_path)}" style="width:44px;height:66px;object-fit:cover;border-radius:5px;flex-shrink:0" loading="lazy" />` : ""}
        <div style="min-width:0;flex:1">
          <div class="row" style="justify-content:space-between;margin-bottom:4px">
            <strong>${esc(c.name)} ${c.year ? `(${c.year})` : ""}</strong>
            <span class="mono muted">${esc(c.tmdb_kind)} · ${c.tmdb_id}</span>
          </div>
          <div class="muted" style="font-size:11px;margin-bottom:8px">${esc(c.original_name || c.overview || "")}</div>
          <button class="btn btn-xs btn-primary" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind)}" data-name="${esc(c.name)}" onclick="commitManualSub(Number(this.dataset.tid), this.dataset.kind, this.dataset.name)">订阅追更</button>
        </div>
      </div>
    </div>
  `).join("") || `<div class="muted">无结果</div>`;
}

async function commitManualSub(tmdbId, tmdbKind, title) {
  const res = document.getElementById("msRes")?.value || "2160p";
  const tag = document.getElementById("msTag")?.value || "HDR";
  const plat = document.getElementById("msPlat")?.value || "";
  const sdrFb = document.getElementById("msSdrFb")?.checked ?? true;
  const exclDv = document.getElementById("msExclDv")?.checked ?? false;
  const pureDv = document.getElementById("msPureDv")?.checked ?? false;
  const onlyNew = document.getElementById("msOnlyNew")?.checked ?? false;
  const catSel = (document.getElementById("msCategory")?.value || "").trim();
  const hfr = tag === "HDR_60FPS";
  const dr = tag === "HDR_60FPS" ? "HDR" : tag;
  const specKey = `${plat ? plat + ":" : ""}${res}:${hfr ? "HDR:60FPS" : dr}`;
  const exclTags = _dvSwitchesToTags(exclDv, pureDv, tag);
  await api("/api/wall/subscribe", {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: tmdbId,
      tmdb_kind: tmdbKind,
      category: catSel || (tmdbKind === "movie" ? "movie" : (plat ? "anime" : "")),
      title,
      target_spec_key: specKey,
      target_resolution: res,
      target_dr: dr,
      target_hfr: hfr,
      min_tag: tag,
      exclude_tags: exclTags,
      target_platform: plat,
      sdr_fallback: sdrFb,
      allow_dv: !exclTags.includes("DV"),
      only_new: onlyNew,
      run_now: true,
    }),
  });
  closeDrawer();
  toast(`已订阅：${title}`);
  renderCurrentView();
}

async function toggleMode(key, live) {
  const m = await api("/api/library/mode", { method: "PUT", body: JSON.stringify({ [key]: !live }) });
  updateModePill(m);
  toast(live ? "已切换为自动运行" : "已切换为观察模式");
  renderCurrentView();
}

async function openPendingIdentListDrawer() {
  if (!_lastWallData) _lastWallData = await api("/api/wall?category=all");
  const data = _lastWallData || { pending_qb: [], pending_rss: [] };
  const identQb = (data.pending_qb || []).map((p) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <div class="row" style="gap:6px">
          <span class="tag tag-warn">${esc(p.qb_client || "qBittorrent")}</span>
          <span class="tag">${esc(CAT_LABEL[p.category] || p.category || "剧集")}</span>
          <strong>${esc(p.title_guess)}</strong>
        </div>
        <div class="row-nowrap">
          <button class="btn btn-xs btn-primary" onclick="openIdentDrawer('qb', ${p.id})">手动识别</button>
          <button class="btn btn-xs" onclick="dismissPendingQb(${p.id});closeDrawer()">忽略</button>
        </div>
      </div>
      <div class="mono muted" style="font-size:11px;word-break:break-all">${esc(p.raw_title)}</div>
    </div>
  `).join("");

  const identRss = (data.pending_rss || []).map((r, idx) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <div class="row" style="gap:6px">
          <span class="tag tag-info">${esc(r.feed_name || "RSS")}</span>
          <span class="tag">${esc(CAT_LABEL[r.category] || r.category || "剧集")}</span>
          <strong>${esc(r.title_guess)}</strong>
          ${r.year ? `<span class="muted">${r.year}</span>` : ""}
          <span class="muted">${r.count} 条</span>
        </div>
        <button class="btn btn-xs btn-primary" onclick="openIdentDrawer('rss', ${idx})">手动识别</button>
      </div>
      <div class="mono muted" style="font-size:11px;word-break:break-all">${esc(r.sample_raw_title)}</div>
    </div>
  `).join("");

  openDrawer(`待识别 TMDB (${data.pending_ident_count || 0})`, `${identQb}${identRss}` || `<div class="muted">暂无待识别</div>`, true);
}

async function runAutoDownloadNow() {
  const r = await api("/api/wall/run", { method: "POST" });
  toast(`${r.dry_run ? "观察推演" : "执行完成"}：新订阅 ${r.auto_subscribed}，推送 ${r.pushed}，洗版 ${r.upgraded}`);
  renderCurrentView();
}

async function openMediaDetail(tmdbId, tmdbKind) {
  const d = await api(`/api/wall/media/${tmdbKind}/${tmdbId}`);
  const sub = d.subscription;
  const isMovie = d.category === "movie" || tmdbKind === "movie";

  const specsHtml = (d.specs || []).map((sp) => `
    <div class="spec-card ${sp.is_subscribed ? "active" : ""}">
      <div>
        <div class="row" style="gap:6px">
          <strong>${esc(sp.label)}</strong>
          ${sp.is_dv ? (sp.dynamic_range === "DV_HDR" ? `<span class="tag tag-info">DV+HDR</span>` : `<span class="tag tag-warn">纯DV</span>`) : ""}
          ${sp.is_subscribed ? `<span class="tag tag-ok">当前订阅</span>` : ""}
        </div>
        <div class="muted" style="font-size:11px;margin-top:2px">
          ${sp.avg_gb > 0 ? `均 ${sp.avg_gb} GB · ` : ""}${esc((sp.sites || []).join(" / "))} · ${sp.ep_count} 条资源${sp.latest_ep_code ? ` · 最新 ${esc(sp.latest_ep_code)}` : ""}
        </div>
      </div>
      <div class="row-nowrap">
        ${isMovie
          ? `<button class="btn btn-xs btn-primary" data-guid="${esc(sp.sample_guid_key)}" onclick="downloadSingleRelease(this.dataset.guid)">下载</button>`
          : `<button class="btn btn-xs ${sp.is_subscribed ? "" : "btn-primary"}" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" data-cat="${esc(d.category)}" data-title="${esc(d.title)}" data-spec="${esc(sp.spec_key)}" data-res="${esc(sp.resolution)}" data-dr="${esc(sp.dynamic_range)}" data-hfr="${sp.is_hfr ? "1" : "0"}" data-plat="${esc(sp.platform)}" data-dv="${sp.is_dv ? "1" : "0"}" onclick="subscribeSpecBtn(this)">${sp.is_subscribed ? "已订阅" : "按此规格追更"}</button>`
        }
      </div>
    </div>
  `).join("") || `<div class="muted">当前 RSS 缓存暂无资源</div>`;

  const epsHtml = (d.episodes || []).slice(0, 60).map((ep) => {
    const stTag = ep.in_emby
      ? `<span class="tag tag-ok">Emby ${esc(ep.emby_resolution || "已有")}</span>`
      : ep.qb_state
      ? `<span class="tag tag-info">qBittorrent ${Math.round((ep.qb_progress || 0) * 100)}%</span>`
      : ep.pushed_history
      ? `<span class="tag">已推送</span>`
      : ep.ignored
      ? `<span class="tag">已忽略</span>`
      : ep.episode > 0
      ? `<span class="tag tag-warn">缺失</span>`
      : "";
    const epOp = ep.ignore_id
      ? `<button class="btn btn-xs" data-id="${ep.ignore_id}" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" onclick="unignoreSingleEpBtn(this)">恢复</button>`
      : (!ep.in_emby && !ep.qb_state && !ep.ignored && ep.episode > 0)
      ? `<button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" data-title="${esc(d.title)}" data-s="${ep.season}" data-e="${ep.episode}" onclick="ignoreSingleEpBtn(this)">忽略</button>`
      : "";
    const rels = (ep.releases || []).slice(0, 4).map((r) => `
      <div class="row" style="justify-content:space-between;margin-top:4px;font-size:12px">
        <div class="row" style="gap:5px;min-width:0;flex:1">
          <span class="tag">${esc(r.feed_name)}</span>
          <span class="tag tag-info">${esc(r.label)}</span>
          <span class="muted">${r.size_gb}GB</span>
        </div>
        <button class="btn btn-xs" data-guid="${esc(r.guid_key)}" onclick="downloadSingleRelease(this.dataset.guid)">下载</button>
      </div>
    `).join("");
    return `
      <div class="cand-card">
        <div class="row" style="justify-content:space-between">
          <strong class="mono">${esc(ep.code)}</strong>
          <div class="row-nowrap" style="gap:6px">${stTag}${epOp}</div>
        </div>
        ${rels}
      </div>
    `;
  }).join("");

  const curRes = (sub?.target_resolution || "2160p").toLowerCase();
  const curTag = _subToMinTag(sub);
  const curPlat = sub?.target_platform || "";
  const subExcl = Array.isArray(sub?.exclude_tags) ? sub.exclude_tags : null;
  const pureDvInit = sub
    ? !!(subExcl && subExcl.includes("PURE_DV") && !subExcl.includes("DV"))
    : (_cachedDvExclDefault === "PURE_DV");
  const exclDvInit = sub
    ? (!pureDvInit && (subExcl ? subExcl.includes("DV") : !sub.allow_dv))
    : (_cachedDvExclDefault === "DV");
  const platOpts = ["", "CR", "Baha", "B-Global"]
    .map((p) => `<option value="${esc(p)}" ${p === curPlat ? "selected" : ""}>${p || "不限"}</option>`)
    .join("");
  const subBarDataAttr = `data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" data-cat="${esc(sub?.category || d.category)}" data-title="${esc(sub?.title || d.title)}"`;

  const subBar = sub && (sub.status === "active" || sub.status === "completed") ? `
    <div style="padding:10px;background:${sub.status === "completed" ? "var(--surface-2)" : "var(--ok-soft)"};border-radius:7px;margin-bottom:12px">
      <div class="row" style="justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <div class="row" style="gap:6px;flex-wrap:wrap">
          <span>${sub.status === "completed" ? "已完结" : "追更中"}</span>
          <select id="detSubRes" style="width:auto" ${subBarDataAttr} onchange="updateDetailSubBar(this)">${_resOptionsHtml(curRes)}</select>
          <select id="detSubTag" style="width:auto" ${subBarDataAttr} onchange="updateDetailSubBar(this)">${_tagOptionsHtml(curTag)}</select>
          <select id="detSubPlat" style="width:auto" ${subBarDataAttr} onchange="updateDetailSubBar(this)">${platOpts}</select>
        </div>
        <div class="row-nowrap">
          <button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" onclick="unsubscribePoster(Number(this.dataset.tid), this.dataset.kind, false)">取消订阅</button>
          <button class="btn btn-xs btn-danger" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" onclick="unsubscribePoster(Number(this.dataset.tid), this.dataset.kind, true)">忽略</button>
        </div>
      </div>
      <div class="row" style="gap:14px;flex-wrap:wrap">
        <label class="row" style="gap:5px;font-size:12px">
          ${switchHtml('id="detSdrFallback"', !!sub.sdr_fallback, `${subBarDataAttr} onchange="updateDetailSubBar(this)"`)}
          <span>低规格兜底</span>
        </label>
        <label class="row" style="gap:5px;font-size:12px">
          ${switchHtml('id="detExclDv"', exclDvInit, `${subBarDataAttr} onchange="updateDetailSubBar(this)"`)}
          <span>排除 DV</span>
        </label>
        <label class="row" style="gap:5px;font-size:12px">
          ${switchHtml('id="detPureDv"', pureDvInit, `${subBarDataAttr} onchange="updateDetailSubBar(this)"`)}
          <span>仅排除纯 DV</span>
        </label>
        <label class="row" style="gap:5px;font-size:12px">
          ${switchHtml('id="detOnlyNew"', !!sub.only_new, `${subBarDataAttr} onchange="updateDetailSubBar(this)"`)}
          <span>仅追新集</span>
        </label>
      </div>
    </div>
  ` : `
    <div class="row" style="justify-content:space-between;margin-bottom:12px;gap:10px;flex-wrap:wrap">
      <div class="row" style="gap:12px;flex-wrap:wrap">
        <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="detSdrFallback"', sub ? !!sub.sdr_fallback : true)}<span>低规格兜底</span></label>
        <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="detExclDv"', exclDvInit, 'onchange="onDvSwitchLink(\'detExclDv\',\'detPureDv\',this)"')}<span>排除 DV</span></label>
        <label class="row" style="gap:6px;font-size:12px">${switchHtml('id="detPureDv"', pureDvInit, 'onchange="onDvSwitchLink(\'detExclDv\',\'detPureDv\',this)"')}<span>仅排除纯 DV</span></label>
      </div>
      <button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" onclick="unsubscribePoster(Number(this.dataset.tid), this.dataset.kind, true)">忽略此片</button>
    </div>
  `;

  openDrawer(d.title, `
    <div class="row" style="align-items:flex-start;gap:14px;flex-wrap:nowrap;margin-bottom:14px">
      ${d.poster_url ? `<img src="${esc(d.poster_url)}" style="width:88px;height:132px;object-fit:cover;border-radius:7px;flex-shrink:0" />` : ""}
      <div style="min-width:0;flex:1">
        <div class="row" style="gap:6px;margin-bottom:4px">
          <span class="tag tag-info">${esc(CAT_LABEL[d.category] || d.category)}</span>
          ${d.year ? `<span class="tag">${d.year}</span>` : ""}
          <span class="tag mono">tmdb=${d.tmdb_id}</span>
          ${d.emby_ep_count ? `<span class="tag tag-ok">Emby ${d.emby_ep_count} 集</span>` : ""}
        </div>
        ${d.original_title ? `<div class="muted" style="font-size:12px;margin-bottom:6px">${esc(d.original_title)}</div>` : ""}
        <div class="muted" style="font-size:12px">${esc((d.overview || "").slice(0, 140))}</div>
        <div class="row" style="gap:6px;margin-top:8px">
          ${!isMovie ? `<button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" onclick="searchMediaRssBtn(this)">补搜</button>` : ""}
          <button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" data-title="${esc(d.title)}" onclick="openRebindDrawer(Number(this.dataset.tid), this.dataset.kind, this.dataset.title)">换绑 TMDB</button>
          <button class="btn btn-xs" data-tid="${d.tmdb_id}" data-kind="${esc(d.tmdb_kind)}" data-title="${esc(d.title)}" onclick="openMediaOffsetDrawer(Number(this.dataset.tid), this.dataset.kind, this.dataset.title)">季集偏移</button>
        </div>
      </div>
    </div>
    ${subBar}
    <div class="field-lbl" style="margin-bottom:6px">可选规格</div>
    ${specsHtml}
    ${epsHtml ? `<div class="field-lbl" style="margin:14px 0 6px">分集状态与资源</div>${epsHtml}` : ""}
  `, true);
}

async function searchMediaRssBtn(btn) {
  const tid = Number(btn.dataset.tid);
  const kind = btn.dataset.kind;
  btn.disabled = true;
  toast("补搜中...");
  try {
    const r = await api(`/api/wall/media/${kind}/${tid}/search-rss`, { method: "POST" });
    toast(`已检索 ${r.searched_feeds || 0} 源 · 新增 ${r.fetched || 0} 条`);
    openMediaDetail(tid, kind);
  } catch (err) {
    toast(err.message);
    btn.disabled = false;
  }
}

async function ignoreSingleEpBtn(btn) {
  const tid = Number(btn.dataset.tid);
  const kind = btn.dataset.kind;
  await api("/api/library/gaps/ignore", {
    method: "POST",
    body: JSON.stringify({
      show_key: `tmdb:${tid}`,
      tmdb_id: tid,
      title: btn.dataset.title || "",
      season: Number(btn.dataset.s),
      episode: Number(btn.dataset.e),
      reason: "单集忽略",
    }),
  });
  toast("已忽略该集");
  openMediaDetail(tid, kind);
  renderCurrentView();
}

async function unignoreSingleEpBtn(btn) {
  await api(`/api/library/gaps/ignore/${Number(btn.dataset.id)}`, { method: "DELETE" });
  toast("已恢复");
  openMediaDetail(Number(btn.dataset.tid), btn.dataset.kind);
  renderCurrentView();
}

async function updateDetailSubBar(el) {
  onDvSwitchLink("detExclDv", "detPureDv", el);
  const res = document.getElementById("detSubRes")?.value || "2160p";
  const tag = document.getElementById("detSubTag")?.value || "HDR";
  const plat = document.getElementById("detSubPlat")?.value || "";
  const sdrFb = document.getElementById("detSdrFallback")?.checked ?? true;
  const exclDv = document.getElementById("detExclDv")?.checked ?? false;
  const pureDv = document.getElementById("detPureDv")?.checked ?? false;
  const onlyNew = document.getElementById("detOnlyNew")?.checked ?? false;
  const hfr = tag === "HDR_60FPS";
  const dr = tag === "HDR_60FPS" ? "HDR" : tag;
  const specKey = `${plat ? plat + ":" : ""}${res}:${hfr ? "HDR:60FPS" : dr}`;
  const exclTags = _dvSwitchesToTags(exclDv, pureDv, tag);
  const tid = Number(el.dataset.tid);
  const kind = el.dataset.kind;
  await api("/api/wall/subscribe", {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: tid,
      tmdb_kind: kind,
      category: el.dataset.cat,
      title: el.dataset.title,
      target_spec_key: specKey,
      target_resolution: res,
      target_dr: dr,
      target_hfr: hfr,
      min_tag: tag,
      exclude_tags: exclTags,
      target_platform: plat,
      sdr_fallback: sdrFb,
      allow_dv: !exclTags.includes("DV"),
      only_new: onlyNew,
      run_now: false,
    }),
  });
  toast("已更新订阅设置");
  renderCurrentView();
}

function subscribeSpecBtn(btn) {
  const exclDv = document.getElementById("detExclDv")?.checked ?? false;
  const pureDv = document.getElementById("detPureDv")?.checked ?? false;
  const dr = btn.dataset.dr || "";
  let excludeTags = [];
  if (dr === "DV") {
    excludeTags = [];
  } else if (dr === "DV_HDR") {
    excludeTags = (pureDv || exclDv) ? ["PURE_DV"] : [];
  } else {
    excludeTags = _dvSwitchesToTags(exclDv, pureDv, dr);
  }
  subscribeSpec(
    Number(btn.dataset.tid),
    btn.dataset.kind,
    btn.dataset.cat,
    btn.dataset.title,
    btn.dataset.spec,
    btn.dataset.res,
    btn.dataset.dr,
    btn.dataset.hfr === "1",
    btn.dataset.plat,
    excludeTags
  );
}

async function openMediaOffsetDrawer(tmdbId, tmdbKind, title) {
  const rules = await api("/api/downloader/rename-rules");
  const tLow = String(title || "").toLowerCase();
  const matched = rules.filter((r) => {
    const p = String(r.match_pattern || "").toLowerCase();
    const n = String(r.name || "").toLowerCase();
    return Number(r.tmdb_id) === Number(tmdbId) || (tLow && (p.includes(tLow) || n.includes(tLow) || (p && tLow.includes(p)))) || p.includes(`tmdb=${tmdbId}`);
  });
  const first = matched[0] || null;
  const ss = first?.source_season ?? 4;
  const ts = first?.target_season ?? 1;
  const off = first?.episode_offset ?? 0;
  const pad = first?.episode_pad_width ?? 3;
  const srcCode = first ? `S${String(ss).padStart(2, "0")}E01` : "S04E01";
  const dstCode = first ? `S${String(ts).padStart(2, "0")}E${String(1 + off).padStart(pad, "0")}` : "S01E186";
  const existHtml = matched.map((r) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between">
        <div>
          <strong>${esc(r.name)}</strong>
          <div class="mono muted" style="font-size:11px">S${r.source_season}→S${r.target_season} 集${r.episode_offset >= 0 ? "+" + r.episode_offset : r.episode_offset}${r.max_source_ep > 0 ? ` · ≤E${r.max_source_ep}` : ""}</div>
        </div>
        <div class="row-nowrap">
          <button class="btn btn-xs" data-id="${r.id}" data-pat="${esc(r.match_pattern)}" data-ss="${r.source_season}" data-ts="${r.target_season}" data-off="${r.episode_offset}" data-pad="${r.episode_pad_width || 3}" data-maxep="${r.max_source_ep || 0}" onclick="fillMediaOffsetFormBtn(this)">编辑</button>
          <button class="btn btn-xs btn-danger" data-id="${r.id}" data-tid="${tmdbId}" data-kind="${esc(tmdbKind)}" data-title="${esc(title)}" onclick="deleteMediaOffset(Number(this.dataset.id), Number(this.dataset.tid), this.dataset.kind, this.dataset.title)">删除</button>
        </div>
      </div>
    </div>
  `).join("");

  openDrawer(`季集偏移 · ${title}`, `
    ${existHtml ? `<div class="row" style="justify-content:space-between;margin-bottom:6px"><span class="field-lbl">已关联规则</span><button class="btn btn-xs" data-title="${esc(title)}" onclick="resetMediaOffsetForm(this.dataset.title)">+ 新增一季</button></div>${existHtml}` : ""}
    <input type="hidden" id="moRuleId" value="${first?.id ?? ""}" />
    <label class="field"><span class="field-lbl">匹配关键字（默认已绑定 TMDB）</span><input id="moPattern" value="${esc(first?.match_pattern || title)}" /></label>
    <div class="grid-3">
      <label class="field"><span class="field-lbl">源季集</span><input id="moSrc" value="${esc(srcCode)}" oninput="updateMediaOffsetPreview()" /></label>
      <label class="field"><span class="field-lbl">目标季集</span><input id="moDst" value="${esc(dstCode)}" oninput="updateMediaOffsetPreview()" /></label>
      <label class="field"><span class="field-lbl">源集上限</span><input id="moMaxEp" type="number" min="0" value="${first?.max_source_ep ?? 0}" placeholder="0 不限" /></label>
    </div>
    <div id="moPreview" class="mono muted" style="font-size:12px;margin-bottom:10px"></div>
    <div class="row" style="gap:8px">
      <button class="btn btn-primary" data-tid="${tmdbId}" data-kind="${esc(tmdbKind)}" data-title="${esc(title)}" onclick="saveMediaOffset(this)">保存</button>
      <button class="btn" data-tid="${tmdbId}" data-kind="${esc(tmdbKind)}" onclick="openMediaDetail(Number(this.dataset.tid), this.dataset.kind)">返回</button>
    </div>
  `);
  updateMediaOffsetPreview();
}

function resetMediaOffsetForm(title) {
  document.getElementById("moRuleId").value = "";
  document.getElementById("moPattern").value = title || "";
  document.getElementById("moSrc").value = "";
  document.getElementById("moDst").value = "";
  document.getElementById("moMaxEp").value = "0";
  updateMediaOffsetPreview();
}

function fillMediaOffsetFormBtn(btn) {
  fillMediaOffsetForm(
    Number(btn.dataset.id),
    btn.dataset.pat || "",
    Number(btn.dataset.ss || 1),
    Number(btn.dataset.ts || 1),
    Number(btn.dataset.off || 0),
    Number(btn.dataset.pad || 3),
    Number(btn.dataset.maxep || 0)
  );
}

function fillMediaOffsetForm(id, pat, ss, ts, off, pad, maxEp) {
  document.getElementById("moRuleId").value = String(id);
  document.getElementById("moPattern").value = pat || "";
  document.getElementById("moSrc").value = `S${String(ss).padStart(2, "0")}E01`;
  document.getElementById("moDst").value = `S${String(ts).padStart(2, "0")}E${String(1 + off).padStart(pad || 3, "0")}`;
  document.getElementById("moMaxEp").value = String(maxEp || 0);
  updateMediaOffsetPreview();
}

function updateMediaOffsetPreview() {
  const el = document.getElementById("moPreview");
  if (!el) return;
  const reSe = /^\s*S(\d{1,2})E(\d{1,4})\s*$/i;
  const m1 = reSe.exec(document.getElementById("moSrc")?.value || "");
  const m2 = reSe.exec(document.getElementById("moDst")?.value || "");
  if (!m1 || !m2) { el.textContent = "输入格式如 S04E01 与 S01E186"; return; }
  const s1 = Number(m1[1]), e1 = Number(m1[2]), s2 = Number(m2[1]), e2 = Number(m2[2]);
  const off = e2 - e1, pad = Math.max(2, m2[2].length);
  el.textContent = `S${String(s1).padStart(2, "0")}→S${String(s2).padStart(2, "0")} · 集数${off >= 0 ? "+" + off : off}（S${String(s1).padStart(2, "0")}E${String(e1 + 1).padStart(2, "0")} → S${String(s2).padStart(2, "0")}E${String(e2 + 1).padStart(pad, "0")}）`;
}

async function saveMediaOffset(btn) {
  const ridRaw = document.getElementById("moRuleId")?.value || "";
  const ruleId = ridRaw ? Number(ridRaw) : null;
  const tmdbId = Number(btn.dataset.tid);
  const tmdbKind = btn.dataset.kind;
  const title = btn.dataset.title;
  const pat = (document.getElementById("moPattern")?.value || "").trim() || title;
  const src = (document.getElementById("moSrc")?.value || "").trim().toUpperCase();
  const dst = (document.getElementById("moDst")?.value || "").trim().toUpperCase();
  const maxEp = Number(document.getElementById("moMaxEp")?.value || 0);
  if (!src || !dst) return toast("请填写源季集与目标季集");
  const sPrefix = src.split("E")[0] || "S";
  const payload = {
    name: ruleId ? undefined : `${title}-${sPrefix}-${tmdbId}`,
    enabled: true,
    scan_dir: "",
    match_pattern: pat,
    mode: "offset",
    source_code: src,
    target_code: dst,
    tmdb_id: tmdbId,
    max_source_ep: maxEp,
  };
  if (ruleId) {
    delete payload.name;
    await api(`/api/downloader/rename-rules/${ruleId}`, { method: "PATCH", body: JSON.stringify(payload) });
  } else {
    await api("/api/downloader/rename-rules", { method: "POST", body: JSON.stringify(payload) });
  }
  toast("偏移规则已保存");
  openMediaOffsetDrawer(tmdbId, tmdbKind, title);
}

async function deleteMediaOffset(ruleId, tmdbId, tmdbKind, title) {
  await api(`/api/downloader/rename-rules/${ruleId}`, { method: "DELETE" });
  toast("已删除偏移规则");
  openMediaOffsetDrawer(tmdbId, tmdbKind, title);
}

async function subscribeSpec(tmdbId, tmdbKind, category, title, specKey, res, dr, hfr, platform, excludeTags = ["DV"]) {
  const sdrFb = document.getElementById("detSdrFallback")?.checked ?? true;
  const exclList = Array.isArray(excludeTags) ? excludeTags : (excludeTags ? [] : ["DV"]);
  await api("/api/wall/subscribe", {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: tmdbId,
      tmdb_kind: tmdbKind,
      category,
      title,
      target_spec_key: specKey,
      target_resolution: res,
      target_dr: dr,
      target_hfr: hfr,
      target_platform: platform,
      sdr_fallback: sdrFb,
      exclude_tags: exclList,
      allow_dv: !exclList.includes("DV"),
      run_now: true,
    }),
  });
  toast(`已订阅：${title} (${specKey})`);
  openMediaDetail(tmdbId, tmdbKind);
  renderCurrentView();
}

async function unsubscribePoster(tmdbId, tmdbKind, ignore) {
  await api(`/api/wall/subscribe/${tmdbKind}/${tmdbId}?ignore=${ignore}`, { method: "DELETE" });
  closeDrawer();
  toast(ignore ? "已忽略" : "已取消订阅");
  renderCurrentView();
}

async function downloadSingleRelease(guidKey) {
  const r = await api("/api/wall/download", { method: "POST", body: JSON.stringify({ guid_key: guidKey }) });
  toast(r.dry_run ? "已记录（观察模式）" : "已推送到下载器");
}

function openIdentDrawer(kind, ref) {
  let item = null;
  if (kind === "qb") item = (_lastWallData?.pending_qb || []).find((x) => x.id === ref);
  else item = (_lastWallData?.pending_rss || [])[ref];
  if (!item) return;

  const extraPayload = kind === "qb"
    ? { ident_id: item.id, norm_key: item.norm_key }
    : { norm_key: item.norm_key, guid_keys: item.guid_keys };

  window._activeIdentCtx = { ...extraPayload, kind, title: item.title_guess };
  const candsHtml = (item.candidates || []).map((c) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <strong>${esc(c.name)} ${c.year ? `(${c.year})` : ""}</strong>
        <span class="mono muted">${esc(c.tmdb_kind || "tv")} · ${c.tmdb_id}</span>
      </div>
      <div class="muted" style="font-size:11px;margin-bottom:8px">${esc(c.original_name || c.overview || "")}</div>
      <button class="btn btn-xs btn-primary" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind || "tv")}" data-cat="${esc(c.category || "")}" onclick="commitIdentResolve(Number(this.dataset.tid), this.dataset.kind, this.dataset.cat, true)">确认绑定</button>
    </div>
  `).join("");

  openDrawer("手动识别 TMDB", `
    <div style="margin-bottom:10px">
      <strong>${esc(item.title_guess)}</strong>
      <div class="mono muted" style="font-size:11px;margin-top:3px;word-break:break-all">${esc(item.raw_title || item.sample_raw_title || "")}</div>
    </div>
    ${candsHtml ? `<div class="field-lbl">候选匹配</div>${candsHtml}` : ""}
    <div class="field" style="margin-top:10px">
      <span class="field-lbl">搜索 TMDB</span>
      <div class="row">
        <input id="idSearchIn" value="${esc(item.title_guess)}" style="flex:1" onkeydown="if(event.key==='Enter')searchTmdbIdent()" />
        <button class="btn" onclick="searchTmdbIdent()">查询</button>
      </div>
    </div>
    <div id="idSearchRes"></div>
    <div class="field" style="margin-top:12px">
      <span class="field-lbl">或直接输入 TMDB ID</span>
      <div class="row">
        <input type="number" id="idDirectNum" style="flex:1" />
        <select id="idDirectKind" style="width:90px"><option value="tv">剧/番/综</option><option value="movie">电影</option></select>
        <button class="btn btn-primary" onclick="commitDirectIdent()">绑定</button>
      </div>
    </div>
  `);
}

function openRebindDrawer(oldTmdbId, oldKind, title) {
  window._activeIdentCtx = { old_tmdb_id: oldTmdbId, old_tmdb_kind: oldKind, title };
  openDrawer(`换绑 TMDB · ${title}`, `
    <div class="field">
      <span class="field-lbl">搜索正确 TMDB 条目</span>
      <div class="row">
        <input id="idSearchIn" value="${esc(title)}" style="flex:1" onkeydown="if(event.key==='Enter')searchTmdbIdent()" />
        <button class="btn btn-primary" onclick="searchTmdbIdent()">查询</button>
      </div>
    </div>
    <div id="idSearchRes"></div>
    <div class="field" style="margin-top:12px">
      <span class="field-lbl">或直接输入 TMDB ID</span>
      <div class="row">
        <input type="number" id="idDirectNum" style="flex:1" />
        <select id="idDirectKind" style="width:90px"><option value="tv">剧/番/综</option><option value="movie">电影</option></select>
        <button class="btn btn-primary" onclick="commitDirectIdent()">换绑</button>
      </div>
    </div>
  `);
}

async function searchTmdbIdent() {
  const q = document.getElementById("idSearchIn").value.trim();
  if (!q) return;
  const out = document.getElementById("idSearchRes");
  out.innerHTML = `<div class="muted">查询中...</div>`;
  const rows = await api(`/api/wall/tmdb-search?q=${encodeURIComponent(q)}`);
  out.innerHTML = rows.map((c) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <strong>${esc(c.name)} ${c.year ? `(${c.year})` : ""}</strong>
        <span class="mono muted">${esc(c.tmdb_kind)} · ${c.tmdb_id}</span>
      </div>
      <div class="muted" style="font-size:11px;margin-bottom:8px">${esc(c.original_name || c.overview || "")}</div>
      <button class="btn btn-xs btn-primary" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind)}" onclick="commitIdentResolve(Number(this.dataset.tid), this.dataset.kind, '', true)">选择绑定</button>
    </div>
  `).join("") || `<div class="muted">无结果</div>`;
}

async function commitDirectIdent() {
  const tid = Number(document.getElementById("idDirectNum").value || 0);
  const kind = document.getElementById("idDirectKind").value;
  if (!tid) return toast("请输入有效 TMDB ID");
  await commitIdentResolve(tid, kind, "", true);
}

async function commitIdentResolve(tmdbId, tmdbKind, category, resumeNow) {
  const ctx = window._activeIdentCtx || {};
  const r = await api("/api/wall/identify/resolve", {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: tmdbId,
      tmdb_kind: tmdbKind,
      category,
      ident_id: ctx.ident_id ?? null,
      norm_key: ctx.norm_key || "",
      guid_keys: ctx.guid_keys || [],
      old_tmdb_id: ctx.old_tmdb_id ?? null,
      old_tmdb_kind: ctx.old_tmdb_kind || "",
      resume_now: resumeNow,
    }),
  });
  closeDrawer();
  toast(`已绑定：${r.title} (tmdb=${r.tmdb_id})`);
  renderCurrentView();
}

async function dismissPendingQb(id) {
  await api(`/api/wall/identify/${id}/dismiss`, { method: "POST" });
  renderCurrentView();
}

window._lowRatingCache = [];

async function openLowRatingDrawer() {
  const res = await api("/api/wall/low-rating");
  const items = res.items || [];
  window._lowRatingCache = items;
  const rows = items.map((it) => {
    const scoreTxt = it.douban_rating > 0 ? `豆瓣 ${Number(it.douban_rating).toFixed(1)}` : "低分";
    const epTag = it.emby_ep_count > 0 ? `<span class="tag">Emby ${it.emby_ep_count} 集</span>` : "";
    const pathHtml = it.cloud_path
      ? `<div class="mono muted" style="font-size:11px;margin:4px 0 6px;word-break:break-all">${esc(it.cloud_path)}</div>`
      : (!it.media_library_dir ? `<div class="muted" style="font-size:11px;margin:4px 0 6px">未配置媒体库目录</div>` : "");
    const errHtml = it.last_error ? `<div class="tag tag-err" style="margin-bottom:6px">${esc(it.last_error)}</div>` : "";
    const qbDone = it.drop_requested && it.qb_cleanup_status === "done";
    const cloudDone = it.drop_requested && it.cloud_cleanup_status === "done";
    const defQb = !qbDone && it.delete_qb_default !== false;
    const defCloud = !cloudDone && !!it.cloud_path;
    const scopeHtml = `
      <div class="row" style="gap:10px;margin:6px 0 8px;font-size:12px">
        <label class="row" style="gap:4px"><input type="checkbox" id="lrQb_${it.id}" ${defQb ? "checked" : ""} ${qbDone ? "disabled" : ""} onchange="syncLrQbFiles(${it.id})" /><span>删 qB 任务${qbDone ? "（已完成）" : ""}</span></label>
        <label class="row" style="gap:4px"><input type="checkbox" id="lrQbFiles_${it.id}" ${defQb ? "checked" : ""} ${!defQb || qbDone ? "disabled" : ""} /><span>含本地文件</span></label>
        <label class="row" style="gap:4px"><input type="checkbox" id="lrCloud_${it.id}" ${defCloud ? "checked" : ""} ${cloudDone || !it.cloud_path ? "disabled" : ""} /><span>删网盘目录${cloudDone ? "（已完成）" : ""}</span></label>
      </div>
    `;
    const primaryBtn = it.drop_requested
      ? `<button class="btn btn-xs btn-danger" onclick="dropLowRatingItem(${it.id}, true)">重试清理</button>`
      : `<button class="btn btn-xs btn-danger" onclick="dropLowRatingItem(${it.id}, true)">弃剧并清理</button>`;
    return `
      <div class="cand-card">
        <div class="row" style="align-items:flex-start;gap:10px;flex-wrap:nowrap">
          ${it.poster_url ? `<img src="${esc(it.poster_url)}" style="width:46px;height:69px;object-fit:cover;border-radius:6px;flex-shrink:0" />` : ""}
          <div style="min-width:0;flex:1">
            <div class="row" style="justify-content:space-between;gap:6px;margin-bottom:4px">
              <strong>${esc(it.title)}</strong>
              <span class="tag tag-err">${esc(scoreTxt)}</span>
            </div>
            <div class="row" style="gap:6px;margin-bottom:4px">
              <span class="tag mono">tmdb=${it.tmdb_id}</span>
              ${epTag}
            </div>
            ${pathHtml}
            ${errHtml}
            ${scopeHtml}
            <div class="row" style="gap:6px">
              ${primaryBtn}
              <button class="btn btn-xs" onclick="dropLowRatingItem(${it.id}, false)">仅弃剧</button>
              <button class="btn btn-xs" onclick="keepLowRatingItem(${it.id})">保留</button>
            </div>
          </div>
        </div>
      </div>
    `;
  }).join("");
  openDrawer("低分剧集", rows || `<div class="muted">暂无低分剧集</div>`);
}

function syncLrQbFiles(alertId) {
  const qbEl = document.getElementById(`lrQb_${alertId}`);
  const fEl = document.getElementById(`lrQbFiles_${alertId}`);
  if (!qbEl || !fEl) return;
  if (!qbEl.checked) {
    fEl.checked = false;
    fEl.disabled = true;
  } else {
    fEl.disabled = false;
  }
}

async function dropLowRatingItem(alertId, withCleanup) {
  const it = (window._lowRatingCache || []).find((x) => x.id === alertId);
  const title = it?.title || `#${alertId}`;
  let payload;
  if (withCleanup) {
    const deleteQb = !!document.getElementById(`lrQb_${alertId}`)?.checked;
    const deleteQbFiles = deleteQb && !!document.getElementById(`lrQbFiles_${alertId}`)?.checked;
    const deleteCloud = !!document.getElementById(`lrCloud_${alertId}`)?.checked;
    const parts = [`确认弃剧《${title}》`];
    if (deleteQb) parts.push(deleteQbFiles ? "删除 qB 任务及本地文件" : "仅删除 qB 任务（保留本地文件）");
    if (deleteCloud && it?.cloud_path) parts.push(`删除网盘目录：${it.cloud_path}`);
    if (!confirm(parts.join("\n"))) return;
    payload = { delete_cloud: deleteCloud, delete_qb: deleteQb, delete_qb_files: deleteQbFiles };
  } else {
    if (!confirm(`确认仅取消《${title}》追更？（不删除任务和文件）`)) return;
    payload = { delete_cloud: false, delete_qb: false, delete_qb_files: false };
  }
  const r = await api(`/api/wall/low-rating/${alertId}/drop`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!r.ok) {
    toast((r.errors || []).join("；") || r.cloud_error || "清理未完全成功");
  } else {
    const bits = ["已弃剧"];
    if (r.qb_deleted > 0) bits.push(`删 qB ${r.qb_deleted} 项`);
    if (r.cloud_status === "deleted") bits.push("已删网盘目录");
    else if (r.cloud_status === "already_absent") bits.push("网盘目录已不存在");
    toast(bits.join(" · "));
  }
  await openLowRatingDrawer();
  renderCurrentView();
}

async function keepLowRatingItem(alertId) {
  await api(`/api/wall/low-rating/${alertId}/keep`, { method: "POST" });
  toast("已保留");
  await openLowRatingDrawer();
  renderCurrentView();
}

let _activeInspectRaw = "";

function openInspectCorrectDrawer() {
  _activeInspectRaw = "";
  openDrawer("识别纠错", `
    <div class="field">
      <span class="field-lbl">文件名 / 种子标题</span>
      <div class="row">
        <input id="icRawInput" placeholder="输入文件名或种子标题..." style="flex:1" onkeydown="if(event.key==='Enter')runInspectFilename()" />
        <button class="btn btn-primary" onclick="runInspectFilename()">识别</button>
      </div>
    </div>
    <div id="icResultBox"></div>
    <div id="icCorrectBox" class="hidden" style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border)">
      <div class="field">
        <span class="field-lbl">修正分类</span>
        <select id="icCatSel">
          <option value="">自动判断</option>
          <option value="tv">剧集</option>
          <option value="anime">番剧</option>
          <option value="donghua">国漫</option>
          <option value="variety">综艺</option>
          <option value="doc">纪录片</option>
          <option value="movie">电影</option>
        </select>
      </div>
      <div class="field">
        <span class="field-lbl">搜索正确 TMDB</span>
        <div class="row">
          <input id="icSearchIn" placeholder="输入剧名、番剧或电影名..." style="flex:1" onkeydown="if(event.key==='Enter')searchCorrectTmdb()" />
          <button class="btn" onclick="searchCorrectTmdb()">查询</button>
        </div>
      </div>
      <div id="icSearchRes"></div>
      <div class="field" style="margin-top:12px">
        <span class="field-lbl">或直接输入 TMDB ID</span>
        <div class="row">
          <input type="number" id="icDirectId" style="flex:1" />
          <select id="icDirectKind" style="width:90px"><option value="tv">剧/番/综</option><option value="movie">电影</option></select>
          <button class="btn btn-primary" onclick="commitDirectCorrection()">纠错保存</button>
        </div>
      </div>
    </div>
    <div id="icMappingsWrap" style="margin-top:14px"></div>
  `, true);
  loadInspectMappings();
}

async function loadInspectMappings() {
  const wrap = document.getElementById("icMappingsWrap");
  if (!wrap) return;
  try {
    const rows = await api("/api/downloader/tmdb-mappings");
    if (!rows.length) { wrap.innerHTML = ""; return; }
    const listHtml = rows.slice(0, 80).map((m) => `
      <div class="row" style="justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--border);font-size:12px">
        <div style="min-width:0;flex:1">
          <strong>${esc(m.tmdb_name || m.title_cn || m.title_en || m.norm_key)}</strong>
          <span class="mono muted" style="margin-left:6px">tmdb=${m.tmdb_id}</span>
          <div class="mono muted" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(m.norm_key)}</div>
        </div>
        <button class="btn btn-xs btn-danger" onclick="delTmdbMappingInInspector(${m.id})">删除</button>
      </div>
    `).join("");
    wrap.innerHTML = `<details><summary class="muted" style="cursor:pointer;font-size:12px">已绑定纠错记录 (${rows.length})</summary><div style="margin-top:6px">${listHtml}</div></details>`;
  } catch {
    wrap.innerHTML = "";
  }
}

async function delTmdbMappingInInspector(id) {
  await api(`/api/downloader/tmdb-mappings/${id}`, { method: "DELETE" });
  toast("已删除纠错记录");
  loadInspectMappings();
}

async function runInspectFilename() {
  const raw = (document.getElementById("icRawInput")?.value || "").trim();
  if (!raw) return toast("请输入文件名或种子标题");
  _activeInspectRaw = raw;
  const out = document.getElementById("icResultBox");
  const cbox = document.getElementById("icCorrectBox");
  out.innerHTML = `<div class="muted">识别中...</div>`;
  try {
    const r = await api("/api/wall/identify/inspect", {
      method: "POST",
      body: JSON.stringify({ raw_text: raw }),
    });
    const p = r.parsed || {};
    const parsedTitle = p.title_cn || p.title_en || p.main_title || "";
    const chips = [
      parsedTitle ? `<span class="tag">${esc(parsedTitle)}</span>` : "",
      p.year ? `<span class="tag">${p.year}</span>` : "",
      p.ep_code ? `<span class="tag mono">${esc(p.ep_code)}</span>` : "",
      p.spec_label ? `<span class="tag">${esc(p.spec_label)}</span>` : "",
    ].filter(Boolean).join("");

    const srcLabels = {
      "mapping:manual": "人工纠错",
      catalog: "本地缓存",
      emby: "Emby",
      tmdb_api: "TMDB",
      no_tmdb: "未配置 TMDB",
      none: "未提取片名",
    };
    const srcText = srcLabels[r.source] || r.source || "";
    const isManual = (r.source || "").startsWith("mapping:");

    let matchHtml = "";
    if (r.matched && r.tmdb_id) {
      matchHtml = `
        <div class="cand-card">
          <div class="row" style="align-items:flex-start;gap:12px;flex-wrap:nowrap">
            ${r.poster_url ? `<img src="${esc(r.poster_url)}" style="width:54px;height:81px;object-fit:cover;border-radius:6px;flex-shrink:0" />` : ""}
            <div style="min-width:0;flex:1">
              <div class="row" style="gap:6px;margin-bottom:4px">
                <span class="tag tag-ok">已识别</span>
                <span class="tag tag-info">${esc(CAT_LABEL[r.category] || r.category)}</span>
                <span class="tag mono">tmdb=${r.tmdb_id}</span>
                ${srcText ? `<span class="tag">${esc(srcText)}</span>` : ""}
              </div>
              <div><strong>${esc(r.title)}</strong>${r.year ? ` <span class="muted">(${r.year})</span>` : ""}</div>
              ${r.original_title ? `<div class="muted" style="font-size:11px;margin-top:2px">${esc(r.original_title)}</div>` : ""}
              ${r.rename_preview ? `<div class="mono muted" style="font-size:11px;margin-top:6px;word-break:break-all">${esc(r.rename_preview)}</div>` : ""}
            </div>
            ${isManual ? `<button class="btn btn-xs" onclick="clearInspectCorrection()">撤销</button>` : ""}
          </div>
        </div>
      `;
    } else {
      const cands = (r.candidates || []).map((c) => `
        <div class="cand-card">
          <div class="row" style="justify-content:space-between;margin-bottom:4px">
            <strong>${esc(c.name)} ${c.year ? `(${c.year})` : ""}</strong>
            <span class="mono muted">${esc(c.tmdb_kind || "tv")} · ${c.tmdb_id}</span>
          </div>
          <div class="muted" style="font-size:11px;margin-bottom:8px">${esc(c.original_name || c.overview || "")}</div>
          <button class="btn btn-xs btn-primary" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind || "tv")}" onclick="commitCorrection(Number(this.dataset.tid), this.dataset.kind)">设为正确</button>
        </div>
      `).join("");
      matchHtml = `
        <div class="cand-card">
          <div class="row" style="gap:6px">
            <span class="tag tag-warn">未识别</span>
            <span>${esc(r.reason || "无匹配结果")}</span>
          </div>
        </div>
        ${cands ? `<div class="field-lbl" style="margin-top:8px">候选条目</div>${cands}` : ""}
      `;
    }

    out.innerHTML = `<div class="row" style="gap:6px;margin-bottom:10px">${chips}</div>${matchHtml}`;
    if (cbox) {
      cbox.classList.remove("hidden");
      const searchEl = document.getElementById("icSearchIn");
      if (searchEl) searchEl.value = parsedTitle || raw;
      const catEl = document.getElementById("icCatSel");
      if (catEl && r.category) catEl.value = "";
    }
  } catch (err) {
    out.innerHTML = `<div class="cand-card"><span class="tag tag-err">失败</span> ${esc(err.message)}</div>`;
  }
}

async function searchCorrectTmdb() {
  const q = (document.getElementById("icSearchIn")?.value || "").trim();
  if (!q) return;
  const out = document.getElementById("icSearchRes");
  out.innerHTML = `<div class="muted">查询中...</div>`;
  const rows = await api(`/api/wall/tmdb-search?q=${encodeURIComponent(q)}`);
  out.innerHTML = rows.map((c) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <strong>${esc(c.name)} ${c.year ? `(${c.year})` : ""}</strong>
        <span class="mono muted">${esc(c.tmdb_kind)} · ${c.tmdb_id}</span>
      </div>
      <div class="muted" style="font-size:11px;margin-bottom:8px">${esc(c.original_name || c.overview || "")}</div>
      <button class="btn btn-xs btn-primary" data-tid="${c.tmdb_id}" data-kind="${esc(c.tmdb_kind)}" onclick="commitCorrection(Number(this.dataset.tid), this.dataset.kind)">设为正确</button>
    </div>
  `).join("") || `<div class="muted">无结果</div>`;
}

async function commitDirectCorrection() {
  const tid = Number(document.getElementById("icDirectId")?.value || 0);
  const kind = document.getElementById("icDirectKind")?.value || "tv";
  if (!tid) return toast("请输入有效 TMDB ID");
  await commitCorrection(tid, kind);
}

async function commitCorrection(tmdbId, tmdbKind) {
  if (!_activeInspectRaw) return;
  const cat = document.getElementById("icCatSel")?.value || "";
  const r = await api("/api/wall/identify/resolve", {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: tmdbId,
      tmdb_kind: tmdbKind,
      category: cat,
      raw_text: _activeInspectRaw,
      override_existing: true,
      resume_now: true,
    }),
  });
  toast(`已纠错：${r.title} (tmdb=${r.tmdb_id})`);
  await runInspectFilename();
  renderCurrentView();
}

async function clearInspectCorrection() {
  if (!_activeInspectRaw) return;
  await api("/api/wall/identify/clear-mapping", {
    method: "POST",
    body: JSON.stringify({ raw_text: _activeInspectRaw }),
  });
  toast("已撤销纠错");
  await runInspectFilename();
  renderCurrentView();
}

/* ==================== 2. RSS 订阅源 & 下载规则 ==================== */
function setRssSub(t) { rssSubTab = t; renderRssView(); }

function feedIconUrl(f) {
  return `/api/rss/feeds/${f.id}/icon?v=${encodeURIComponent(f.icon_ver || f.site_origin || f.id)}`;
}

async function renderRssView() {
  const feeds = await api("/api/rss/feeds");
  _cachedFeeds = feeds;

  const subSeg = `
    <div class="seg" style="margin-bottom:14px">
      <button class="seg-btn ${rssSubTab === "feeds" ? "active" : ""}" onclick="setRssSub('feeds')">订阅源</button>
      <button class="seg-btn ${rssSubTab === "rules" ? "active" : ""}" onclick="setRssSub('rules')">下载规则</button>
      <button class="seg-btn ${rssSubTab === "history" ? "active" : ""}" onclick="setRssSub('history')">推送记录</button>
    </div>
  `;

  if (rssSubTab === "feeds") {
    document.getElementById("topbarActions").innerHTML = `
      <div class="row">
        <button class="btn" onclick="setAllFeedsProxy(true)">全开代理</button>
        <button class="btn" onclick="setAllFeedsProxy(false)">全直连</button>
        <button class="btn" onclick="pollAllFeedsNow()">抓取并执行</button>
        <button class="btn btn-primary" onclick="openFeedDrawer(null)">新增订阅源</button>
      </div>
    `;

    const cards = feeds.map((f) => {
      const stCls = f.last_status === "ok" ? "tag-ok" : f.last_status === "error" ? "tag-err" : "";
      const stTxt = f.last_status === "ok" ? `ok · ${f.last_item_count}` : (f.last_status || "未抓取");
      const credTag = f.has_cookie ? (f.site_type === "mteam" ? " · API Key" : " · Cookie") : "";
      const subTxt = `${f.interval_seconds}s${credTag}${f.rule_count ? ` · 规则 ${f.rule_count}` : ""}`;
      return `
        <div class="rss-card">
          <div class="rss-card-head">
            <img class="rss-icon" src="${esc(feedIconUrl(f))}" alt="" />
            <div style="min-width:0;flex:1">
              <div class="row" style="justify-content:space-between;flex-wrap:nowrap">
                <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.name)}</strong>
                <span class="tag ${stCls} nowrap">${esc(stTxt)}</span>
              </div>
              <div class="muted" style="font-size:11px;margin-top:2px">${esc(subTxt)}</div>
            </div>
          </div>
          <div class="rss-card-toggles">
            <label class="row" style="gap:5px"><span>追更</span>${switchHtml("", f.for_chase !== false, `onchange="toggleFeedChase(${f.id}, this.checked)"`)}</label>
            <label class="row" style="gap:5px"><span>补搜</span>${switchHtml("", f.for_backfill !== false, `onchange="toggleFeedBackfill(${f.id}, this.checked)"`)}</label>
            <label class="row" style="gap:5px"><span>代理</span>${switchHtml("", f.use_proxy, `onchange="toggleFeedProxy(${f.id}, this.checked)"`)}</label>
            <label class="row" style="gap:5px"><span>启用</span>${switchHtml("", f.enabled, `onchange="toggleFeedEnabled(${f.id}, this.checked)"`)}</label>
          </div>
          <div class="rss-card-actions">
            <button class="btn btn-xs" style="flex:1" onclick="pollOneFeed(${f.id})">抓取并执行</button>
            <button class="btn btn-xs" onclick="openRssRuleDrawer(null, ${f.id})">+规则</button>
            <button class="btn btn-xs" onclick="openFeedDrawer(${f.id})">编辑</button>
            <button class="btn btn-xs btn-danger" onclick="delFeed(${f.id})">删除</button>
          </div>
        </div>
      `;
    }).join("");

    document.getElementById("viewContent").innerHTML = `${subSeg}${cards
      ? `<div class="rss-grid">${cards}</div>`
      : `<div class="panel"><div class="empty">暂无 RSS 订阅源</div></div>`}`;
    return;
  }

  if (rssSubTab === "rules") {
    const [rules, clients, ov] = await Promise.all([
      api("/api/rss/rules"),
      api("/api/downloader/clients"),
      api("/api/library/overview"),
    ]);
    _cachedRssRules = rules;
    _cachedQbClients = clients;
    updateModePill(ov.mode);
    renderTopModeBar("auto_download_dry_run", "自动下载", ov.mode, `
      <button class="btn" onclick="runRssRulesNow()">立即执行</button>
      <button class="btn btn-primary" onclick="openRssRuleDrawer(null)">新增规则</button>
    `);

    const feedMap = new Map(feeds.map((f) => [f.id, f.name]));
    const ruleRows = rules.map((r) => {
      const fNames = (r.feed_ids || []).map((id) => feedMap.get(id)).filter(Boolean);
      const feedTags = fNames.slice(0, 2).map((n) => `<span class="tag">${esc(n)}</span>`).join(" ")
        + (fNames.length > 2 ? ` <span class="tag">+${fNames.length - 2}</span>` : "");
      const filterParts = [];
      if (r.must_contain) filterParts.push(`<span class="tag">含 ${esc(r.must_contain.slice(0, 24))}</span>`);
      if (r.must_not_contain) filterParts.push(`<span class="tag">排 ${esc(r.must_not_contain.slice(0, 18))}</span>`);
      if (r.use_regex) filterParts.push(`<span class="tag tag-info">正则</span>`);
      if (r.min_size_gb > 0 || r.max_size_gb > 0) filterParts.push(`<span class="tag">${r.min_size_gb || 0}-${r.max_size_gb || "∞"}GB</span>`);
      const filterHtml = filterParts.length ? `<div class="row" style="gap:4px">${filterParts.join("")}</div>` : `<span class="muted">全部</span>`;
      const targetHtml = `<div class="row" style="gap:4px"><span class="tag">${esc(r.qb_client)}</span>${r.category ? `<span class="tag">${esc(r.category)}</span>` : ""}${r.save_path ? `<span class="mono muted">${esc(r.save_path)}</span>` : ""}${r.add_paused ? `<span class="tag">暂停</span>` : ""}</div>`;
      const countTxt = r.pushed_count > 0 ? `已推 ${r.pushed_count}` : (r.dry_run_count > 0 ? `命中 ${r.dry_run_count}` : "0");
      return `<tr>
        <td><strong>${esc(r.name)}</strong></td>
        <td><div class="row" style="gap:4px">${feedTags || `<span class="muted">-</span>`}</div></td>
        <td>${filterHtml}</td>
        <td>${targetHtml}</td>
        <td class="mono muted nowrap">${esc(countTxt)}</td>
        <td>${switchHtml("", r.enabled, `onchange="toggleRssRuleEnabled(${r.id}, this.checked)"`)}</td>
        <td class="nowrap"><div class="row-nowrap"><button class="btn btn-xs" onclick="previewSavedRssRule(${r.id})">预览</button><button class="btn btn-xs" onclick="openRssRuleDrawer(${r.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="delRssRule(${r.id})">删除</button></div></td>
      </tr>`;
    }).join("") || `<tr><td colspan="7" class="empty">暂无下载规则</td></tr>`;

    document.getElementById("viewContent").innerHTML = `
      ${subSeg}
      <div class="panel">
        <div class="table-wrap">
          <table>
            <thead><tr><th>名称</th><th>订阅源</th><th>过滤</th><th>目标</th><th>计数</th><th>启用</th><th class="nowrap">操作</th></tr></thead>
            <tbody>${ruleRows}</tbody>
          </table>
        </div>
      </div>
    `;
    return;
  }

  document.getElementById("topbarActions").innerHTML = `<button class="btn" onclick="renderRssView()">刷新</button>`;
  const hq = new URLSearchParams({
    limit: String(RSS_HIST_PAGE_SIZE),
    offset: String(rssHistOffset),
    with_meta: "true",
  });
  if (rssHistFilter !== "all") hq.set("status", rssHistFilter);
  const histRes = await api(`/api/rss/rule-history?${hq.toString()}`);
  const hist = histRes.items || [];
  const histTotal = Number(histRes.total || hist.length);
  const stMap = { pushed: ["已推送", "tag-ok"], dry_run: ["观察命中", "tag-warn"], skipped_dup: ["重复跳过", ""], failed: ["失败", "tag-err"] };
  const filterTabs = [
    ["all", "全部"],
    ["pushed", "已推送"],
    ["failed", "失败"],
    ["exhausted", "重试耗尽"],
    ["skipped_dup", "重复跳过"],
  ].map(([k, lbl]) => `<span class="pill ${rssHistFilter === k ? "active" : ""}" onclick="setRssHistFilter('${k}')">${lbl}</span>`).join("");

  const histRows = hist.map((h) => {
    const [stLbl, stCls] = stMap[h.status] || [h.status, ""];
    const rawIso = h.updated_at || h.created_at || "";
    const tStr = fmtLocalTime(rawIso);
    const szTxt = h.enclosure_bytes > 0 ? ` · ${(h.enclosure_bytes / (1024 ** 3)).toFixed(2)}GB` : "";
    const retryInfo = h.status === "failed" ? ` (${h.retry_count || 0}次)` : "";
    const errLine = h.error_msg ? `<div class="muted" style="font-size:11px;margin-top:2px;max-width:440px;white-space:normal">${esc(h.error_msg)}</div>` : "";
    const opHtml = h.status === "failed"
      ? `<button class="btn btn-xs" onclick="retryRssHistoryItem(${h.id})">重置重试</button>`
      : `<span class="muted">-</span>`;
    return `<tr>
      <td class="mono muted nowrap" title="${esc(rawIso)}">${esc(tStr)}</td>
      <td class="nowrap"><span class="tag">${esc(h.rule_name || "-")}</span></td>
      <td class="mono" style="max-width:440px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(h.raw_title)}">${esc(h.raw_title)}<span class="muted">${esc(szTxt)}</span>${errLine}</td>
      <td class="nowrap"><span class="tag">${esc(h.qb_client || "-")}</span> ${h.category ? `<span class="tag">${esc(h.category)}</span>` : ""}</td>
      <td class="nowrap"><span class="tag ${stCls}" title="${esc(h.error_msg || "")}">${esc(stLbl + retryInfo)}</span></td>
      <td class="nowrap">${opHtml}</td>
    </tr>`;
  }).join("") || `<tr><td colspan="6" class="empty">暂无推送记录</td></tr>`;

  const pagerHtml = histTotal > RSS_HIST_PAGE_SIZE ? `
    <div class="row" style="justify-content:space-between;padding:10px 14px;border-top:1px solid var(--border)">
      <span class="muted" style="font-size:12px">显示 ${rssHistOffset + 1}-${rssHistOffset + hist.length} / 共 ${histTotal} 条</span>
      <div class="row" style="gap:6px">
        <button class="btn btn-xs" ${rssHistOffset <= 0 ? "disabled" : ""} onclick="pageRssHist(-1)">上一页</button>
        <button class="btn btn-xs" ${!histRes.has_more ? "disabled" : ""} onclick="pageRssHist(1)">下一页</button>
      </div>
    </div>
  ` : `<div class="row" style="padding:8px 14px;border-top:1px solid var(--border)"><span class="muted" style="font-size:12px">共 ${histTotal} 条</span></div>`;

  document.getElementById("viewContent").innerHTML = `
    ${subSeg}
    <div class="panel">
      <div class="panel-head"><div class="row" style="gap:6px">${filterTabs}</div></div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>时间</th><th>规则</th><th>标题</th><th>目标</th><th>状态</th><th class="nowrap">操作</th></tr></thead>
          <tbody>${histRows}</tbody>
        </table>
      </div>
      ${pagerHtml}
    </div>
  `;
}

function setRssHistFilter(f) { rssHistFilter = f; rssHistOffset = 0; renderRssView(); }
function pageRssHist(dir) { rssHistOffset = Math.max(0, rssHistOffset + dir * RSS_HIST_PAGE_SIZE); renderRssView(); }
async function retryRssHistoryItem(id) {
  await api(`/api/rss/rule-history/${id}/retry`, { method: "POST" });
  toast("已重置重试次数");
  renderRssView();
}

function openFeedDrawer(feedId) {
  const f = feedId ? _cachedFeeds.find((x) => x.id === feedId) : null;
  const isMteam = f?.site_type === "mteam";
  const credName = isMteam ? "API Key" : "站点 Cookie";
  openDrawer(f ? "编辑订阅源" : "新增订阅源", `
    <label class="field"><span class="field-lbl">站点名称</span><input id="mfName" value="${esc(f?.name || "")}" /></label>
    <label class="field"><span class="field-lbl">RSS 链接${f ? "（留空保持不变）" : ""}</span><input id="mfUrl" placeholder="https://..." oninput="syncFeedCredLabel(${f?.has_cookie ? "true" : "false"})" /></label>
    <label class="field"><span class="field-lbl" id="mfCredLbl">${credName}${f?.has_cookie ? "（已配置，留空保持不变）" : "（可选）"}</span><input type="password" id="mfCookie" placeholder="可选" autocomplete="off" /></label>
    <label class="field"><span class="field-lbl">刷新时间（秒，最小 300）</span><input type="number" min="300" id="mfInt" value="${f?.interval_seconds || 600}" /></label>
    <div class="switch-row"><span>参与追更</span>${switchHtml('id="mfForChase"', f ? f.for_chase !== false : true)}</div>
    <div class="switch-row"><span>参与补搜</span>${switchHtml('id="mfForBackfill"', f ? f.for_backfill !== false : true)}</div>
    <div class="switch-row"><span>走全局代理</span>${switchHtml('id="mfProxy"', f ? !!f.use_proxy : true)}</div>
    <div class="switch-row" style="margin-bottom:14px"><span>启用</span>${switchHtml('id="mfEnabled"', f ? !!f.enabled : true)}</div>
    <div class="row">
      <button class="btn btn-primary" onclick="saveFeedDrawer(${feedId ?? "null"})">保存</button>
      ${f?.has_cookie ? `<button class="btn" onclick="testFeedSearch(${f.id})">测试搜索</button><button class="btn btn-danger" onclick="clearFeedCookie(${f.id})">${isMteam ? "清除Key" : "清除Cookie"}</button>` : ""}
      ${f ? `<button class="btn" onclick="refreshFeedIcon(${f.id})">重抓图标</button>` : ""}
    </div>
  `);
}

function syncFeedCredLabel(hasCred) {
  const url = (document.getElementById("mfUrl")?.value || "").toLowerCase();
  const lbl = document.getElementById("mfCredLbl");
  if (!lbl || !url) return;
  const name = url.includes("m-team.") ? "API Key" : "站点 Cookie";
  lbl.textContent = `${name}${hasCred ? "（已配置，留空保持不变）" : "（可选）"}`;
}

async function saveFeedDrawer(feedId) {
  const payload = {
    name: document.getElementById("mfName").value.trim(),
    interval_seconds: Math.max(300, Number(document.getElementById("mfInt").value || 600)),
    for_chase: document.getElementById("mfForChase").checked,
    for_backfill: document.getElementById("mfForBackfill").checked,
    use_proxy: document.getElementById("mfProxy").checked,
    enabled: document.getElementById("mfEnabled").checked,
  };
  const url = document.getElementById("mfUrl").value.trim();
  if (url) payload.url = url;
  const cookie = document.getElementById("mfCookie").value.trim();
  if (cookie) payload.site_cookie = cookie;
  if (feedId) await api(`/api/rss/feeds/${feedId}`, { method: "PATCH", body: JSON.stringify(payload) });
  else await api("/api/rss/feeds", { method: "POST", body: JSON.stringify(payload) });
  closeDrawer();
  renderRssView();
}

async function testFeedSearch(id) {
  try {
    const r = await api(`/api/rss/feeds/${id}/test-search`, { method: "POST", body: JSON.stringify({}) });
    toast(`命中 ${r.count} 条（有种 ${r.live_count}）`);
  } catch (err) {
    toast(err.message);
  }
}

async function clearFeedCookie(id) {
  await api(`/api/rss/feeds/${id}`, { method: "PATCH", body: JSON.stringify({ site_cookie: "" }) });
  toast("已清除");
  closeDrawer();
  renderRssView();
}

async function refreshFeedIcon(id) {
  const r = await api(`/api/rss/feeds/${id}/refresh-icon`, { method: "POST" });
  toast(r.has_icon ? "已更新站点图标" : "未能获取远程图标，已使用默认图标");
  renderRssView();
}
async function pollOneFeed(id) {
  try {
    const r = await api(`/api/rss/feeds/${id}/poll`, { method: "POST" });
    const pushed = (r.auto_download?.pushed || 0) + (r.auto_download?.upgraded || 0) + (r.rss_rules?.pushed || 0);
    const failed = (r.auto_download?.errors?.length || 0) + (r.rss_rules?.failed || 0);
    const parts = [`${r.feed}：${r.fetched} 条`];
    if (pushed > 0) parts.push(`推送 ${pushed}`);
    if (failed > 0) parts.push(`失败 ${failed}`);
    toast(parts.join(" · "));
    renderRssView();
  } catch (err) { toast(err.message); }
}
async function pollAllFeedsNow() {
  const r = await api("/api/rss/poll-all", { method: "POST" });
  const pushed = (r.auto_download?.pushed || 0) + (r.auto_download?.upgraded || 0) + (r.rss_rules?.pushed || 0);
  const failed = (r.errors?.length || 0) + (r.auto_download?.errors?.length || 0) + (r.rss_rules?.failed || 0);
  const parts = [`已抓取 ${r.feeds_polled} 站（${r.fetched_total} 条）`];
  if (pushed > 0) parts.push(`推送 ${pushed}`);
  if (failed > 0) parts.push(`失败 ${failed}`);
  toast(parts.join(" · "));
  renderRssView();
}
async function toggleFeedChase(id, fc) { await api(`/api/rss/feeds/${id}`, { method: "PATCH", body: JSON.stringify({ for_chase: fc }) }); }
async function toggleFeedBackfill(id, fb) { await api(`/api/rss/feeds/${id}`, { method: "PATCH", body: JSON.stringify({ for_backfill: fb }) }); }
async function toggleFeedProxy(id, en) { await api(`/api/rss/feeds/${id}`, { method: "PATCH", body: JSON.stringify({ use_proxy: en }) }); }
async function toggleFeedEnabled(id, en) { await api(`/api/rss/feeds/${id}`, { method: "PATCH", body: JSON.stringify({ enabled: en }) }); }
async function setAllFeedsProxy(enabled) { await api("/api/rss/proxy-all", { method: "POST", body: JSON.stringify({ enabled }) }); renderRssView(); }
async function delFeed(id) { if (!confirm("确认删除？")) return; await api(`/api/rss/feeds/${id}`, { method: "DELETE" }); renderRssView(); }

async function openRssRuleDrawer(ruleId, preselectFeedId = null) {
  if (!_cachedQbClients.length) _cachedQbClients = await api("/api/downloader/clients");
  const r = ruleId ? _cachedRssRules.find((x) => x.id === ruleId) : null;
  const selFeeds = new Set(r?.feed_ids || (preselectFeedId ? [Number(preselectFeedId)] : []));
  const feedPills = _cachedFeeds.map((f) => `
    <span class="pill ${selFeeds.has(f.id) ? "active" : ""}" data-fid="${f.id}" data-fname="${esc(f.name)}" onclick="toggleRuleFeedPill(this)">
      <img src="${esc(feedIconUrl(f))}" style="width:14px;height:14px;border-radius:3px;vertical-align:middle;margin-right:4px" alt="" />${esc(f.name)}
    </span>
  `).join("") || `<span class="muted">请先添加订阅源</span>`;
  const preFeedName = preselectFeedId ? (_cachedFeeds.find((x) => x.id === Number(preselectFeedId))?.name || "") : "";
  const cliOpts = _cachedQbClients.length
    ? _cachedQbClients.map((c) => `<option value="${esc(c.name)}" ${(r ? r.qb_client === c.name : c === _cachedQbClients[0]) ? "selected" : ""}>${esc(c.name)}</option>`).join("")
    : `<option value="">请先添加客户端</option>`;

  openDrawer(r ? "编辑下载规则" : "新增下载规则", `
    <label class="field"><span class="field-lbl">规则名称</span><input id="rrName" value="${esc(r?.name || preFeedName)}" placeholder="规则名称" /></label>
    <div class="field">
      <span class="field-lbl">订阅源</span>
      <div class="pill-group" id="rrFeedPills">${feedPills}</div>
    </div>
    <label class="field"><span class="field-lbl">包含词</span><input id="rrMustContain" value="${esc(r?.must_contain || "")}" placeholder="留空全下，支持 * ? 与 |" /></label>
    <label class="field"><span class="field-lbl">排除词</span><input id="rrMustNotContain" value="${esc(r?.must_not_contain || "")}" placeholder="选填，多个用 | 分隔" /></label>
    <div class="grid-2" style="margin-bottom:10px">
      <label class="field" style="margin:0"><span class="field-lbl">最小体积 (GB)</span><input type="number" step="0.1" min="0" id="rrMinGb" value="${r?.min_size_gb || 0}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">最大体积 (GB)</span><input type="number" step="0.1" min="0" id="rrMaxGb" value="${r?.max_size_gb || 0}" /></label>
    </div>
    <label class="field"><span class="field-lbl">qBittorrent 客户端</span><select id="rrClient" onchange="loadRssRuleCategories()">${cliOpts}</select></label>
    <div class="field">
      <span class="field-lbl">分类</span>
      <div class="row">
        <select id="rrCatSel" style="width:140px" onchange="if(this.value)document.getElementById('rrCat').value=this.value"><option value="">选择分类</option></select>
        <input id="rrCat" style="flex:1" value="${esc(r?.category || "")}" placeholder="或输入分类" />
      </div>
    </div>
    <label class="field"><span class="field-lbl">保存路径</span><input id="rrPath" value="${esc(r?.save_path || "")}" placeholder="留空使用分类默认路径" /></label>
    <div class="switch-row"><span>正则匹配</span>${switchHtml('id="rrRegex"', !!r?.use_regex)}</div>
    <div class="switch-row"><span>添加暂停</span>${switchHtml('id="rrPaused"', r ? !!r.add_paused : false)}</div>
    ${!r ? `<div class="switch-row"><span>跳过已有缓存</span>${switchHtml('id="rrSkipExisting"', true)}</div>` : ""}
    <div class="switch-row" style="margin-bottom:12px"><span>启用</span>${switchHtml('id="rrEnabled"', r ? !!r.enabled : true)}</div>
    <div class="row" style="margin-bottom:10px">
      <button class="btn btn-primary" onclick="saveRssRuleDrawer(${ruleId ?? "null"})">保存</button>
      <button class="btn" onclick="previewDraftRssRule(${ruleId ?? "null"})">预览匹配</button>
    </div>
    <div id="rssRulePreviewOut"></div>
  `, true);
  await loadRssRuleCategories();
}

function toggleRuleFeedPill(el) {
  el.classList.toggle("active");
  const nameIn = document.getElementById("rrName");
  if (el.classList.contains("active") && nameIn && !nameIn.value.trim()) {
    nameIn.value = el.dataset.fname || "";
  }
}

async function loadRssRuleCategories() {
  const cname = document.getElementById("rrClient")?.value || "";
  const sel = document.getElementById("rrCatSel");
  if (!sel || !cname) return;
  try {
    const r = await api(`/api/downloader/clients/${encodeURIComponent(cname)}/categories`);
    sel.innerHTML = `<option value="">选择分类</option>` + (r.categories || []).map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  } catch {
    sel.innerHTML = `<option value="">选择分类</option>`;
  }
}

function _readRssRuleForm(ruleId) {
  const feed_ids = [...document.querySelectorAll("#rrFeedPills .pill.active")].map((el) => Number(el.dataset.fid)).filter((n) => n > 0);
  const payload = {
    name: document.getElementById("rrName").value.trim(),
    feed_ids,
    must_contain: document.getElementById("rrMustContain").value.trim(),
    must_not_contain: document.getElementById("rrMustNotContain").value.trim(),
    min_size_gb: Number(document.getElementById("rrMinGb").value || 0),
    max_size_gb: Number(document.getElementById("rrMaxGb").value || 0),
    qb_client: document.getElementById("rrClient").value.trim(),
    category: document.getElementById("rrCat").value.trim(),
    save_path: document.getElementById("rrPath").value.trim(),
    use_regex: document.getElementById("rrRegex").checked,
    add_paused: document.getElementById("rrPaused").checked,
    enabled: document.getElementById("rrEnabled").checked,
  };
  const skipEl = document.getElementById("rrSkipExisting");
  if (skipEl && !ruleId) payload.skip_existing = skipEl.checked;
  return payload;
}

async function saveRssRuleDrawer(ruleId) {
  const payload = _readRssRuleForm(ruleId);
  if (!payload.name) return toast("请输入规则名称");
  if (!payload.feed_ids.length) return toast("请至少选择一个订阅源");
  if (!payload.qb_client) return toast("请选择客户端");
  try {
    if (ruleId) await api(`/api/rss/rules/${ruleId}`, { method: "PATCH", body: JSON.stringify(payload) });
    else await api("/api/rss/rules", { method: "POST", body: JSON.stringify(payload) });
    closeDrawer();
    rssSubTab = "rules";
    toast("下载规则已保存");
    renderRssView();
  } catch (err) {
    toast(err?.message || "保存失败");
  }
}

function _renderRulePreviewHtml(res) {
  if (!res.items || !res.items.length) {
    return `<div class="muted" style="font-size:12px">当前缓存无匹配项（共扫描 ${res.total_cached} 条）</div>`;
  }
  const rows = res.items.map((it) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;gap:8px;margin-bottom:2px">
        <span class="tag">${esc(it.feed_name)}</span>
        <div class="row" style="gap:6px">
          ${it.size_gb > 0 ? `<span class="muted" style="font-size:11px">${it.size_gb} GB</span>` : ""}
          <span class="tag ${it.handled ? "" : "tag-ok"}">${it.handled ? "已处理" : "待推"}</span>
        </div>
      </div>
      <div class="mono" style="font-size:12px;word-break:break-all">${esc(it.raw_title)}</div>
    </div>
  `).join("");
  return `<div class="row" style="margin-bottom:8px"><span class="tag tag-info">匹配 ${res.matched_count} / ${res.total_cached}</span></div>${rows}`;
}

async function previewDraftRssRule(ruleId) {
  const out = document.getElementById("rssRulePreviewOut");
  if (!out) return;
  const f = _readRssRuleForm(ruleId);
  out.innerHTML = `<div class="muted">匹配中...</div>`;
  try {
    const res = await api("/api/rss/rules/preview", {
      method: "POST",
      body: JSON.stringify({
        id: ruleId,
        feed_ids: f.feed_ids,
        must_contain: f.must_contain,
        must_not_contain: f.must_not_contain,
        use_regex: f.use_regex,
        min_size_gb: f.min_size_gb,
        max_size_gb: f.max_size_gb,
      }),
    });
    out.innerHTML = _renderRulePreviewHtml(res);
  } catch (err) {
    const msg = err?.message || "匹配失败";
    out.innerHTML = `<div class="muted" style="font-size:12px">${esc(msg)}</div>`;
    toast(msg);
  }
}

async function previewSavedRssRule(ruleId) {
  const r = _cachedRssRules.find((x) => x.id === ruleId);
  if (!r) return;
  const res = await api("/api/rss/rules/preview", {
    method: "POST",
    body: JSON.stringify({
      id: r.id,
      feed_ids: r.feed_ids,
      must_contain: r.must_contain,
      must_not_contain: r.must_not_contain,
      use_regex: r.use_regex,
      min_size_gb: r.min_size_gb,
      max_size_gb: r.max_size_gb,
    }),
  });
  openDrawer(`匹配预览 · ${r.name}`, _renderRulePreviewHtml(res), true);
}

async function runRssRulesNow() {
  const r = await api("/api/rss/rules/run", { method: "POST" });
  toast(r.dry_run ? `观察模式：命中 ${r.dry_hits} 条` : `已推送 ${r.pushed} 条${r.failed ? ` · 失败 ${r.failed}` : ""}`);
  renderRssView();
}
async function toggleRssRuleEnabled(id, en) { await api(`/api/rss/rules/${id}`, { method: "PATCH", body: JSON.stringify({ enabled: en }) }); }
async function delRssRule(id) { if (!confirm("确认删除？")) return; await api(`/api/rss/rules/${id}`, { method: "DELETE" }); renderRssView(); }

/* ==================== 3. 下载器管理 ==================== */
async function renderDownloaderView() {
  const torrents = dlSubTab === "torrents" ? await api("/api/downloader/torrents") : [];
  const [clients, rules, delRules, targets, dtGlobal, renameRules, tmdbRen, cd2Status, ov] = await Promise.all([
    api("/api/downloader/clients"),
    api("/api/downloader/rules"),
    dlSubTab === "rules" ? api("/api/downloader/delete-rules") : Promise.resolve([]),
    api("/api/downloader/targets"),
    api("/api/downloader/target"),
    dlSubTab === "renamer" ? api("/api/downloader/rename-rules") : Promise.resolve([]),
    dlSubTab === "renamer" ? api("/api/downloader/tmdb-rename") : Promise.resolve({}),
    dlSubTab === "cd2" ? api("/api/downloader/cd2/status") : Promise.resolve(null),
    api("/api/library/overview"),
  ]);
  window._cachedMinFreeDiskGb = dtGlobal?.min_free_disk_gb ?? 50;
  window._cachedBalanceMode = dtGlobal?.balance_mode || "load_balance";
  window._cachedLargeTorrentGb = dtGlobal?.large_torrent_gb ?? 15;
  _cachedQbClients = clients;
  _cachedQbRules = rules;
  _cachedDeleteRules = delRules;
  _cachedDownloadTargets = targets;
  _cachedRenameRules = renameRules;
  updateModePill(ov.mode);

  if (dlSubTab === "renamer") {
    renderTopModeBar("renamer_dry_run", "自动重命名", ov.mode, `<button class="btn btn-primary" onclick="runAllRenamers()">立即重命名</button>`);
  } else if (dlSubTab === "cd2") {
    renderTopModeBar("cd2_cleanup_dry_run", "自动清理", ov.mode, `
      <button class="btn" onclick="openCd2ConfigDrawer()">连接设置</button>
      <button class="btn" onclick="renderDownloaderView()">检测秒传</button>
      <button class="btn btn-primary" onclick="runCd2CleanupNow()">执行清理</button>
    `);
  } else {
    renderTopModeBar("qb_manager_dry_run", "qBittorrent 巡检", ov.mode, `<button class="btn btn-primary" onclick="runQbCycle()">立即巡检</button>`);
  }

  const subSeg = `
    <div class="seg" style="margin-bottom:14px">
      <button class="seg-btn ${dlSubTab === "rules" ? "active" : ""}" onclick="setDlSub('rules')">客户端与规则</button>
      <button class="seg-btn ${dlSubTab === "torrents" ? "active" : ""}" onclick="setDlSub('torrents')">实时任务</button>
      <button class="seg-btn ${dlSubTab === "renamer" ? "active" : ""}" onclick="setDlSub('renamer')">重命名与编号</button>
      <button class="seg-btn ${dlSubTab === "cd2" ? "active" : ""}" onclick="setDlSub('cd2')">网盘清理</button>
    </div>
  `;

  let body = "";
  if (dlSubTab === "rules") {
    const clientCards = clients.map((c) => `
      <div class="kpi">
        <div class="row" style="justify-content:space-between">
          <strong>${esc(c.name)}</strong>
          <div class="row" style="gap:4px">
            ${c.free_space_gb != null ? `<span class="tag">${c.free_space_gb} GB</span>` : ""}
            <span class="tag ${c.last_status === "ok" ? "tag-ok" : "tag-warn"}">${esc(c.last_status || "未检")}</span>
          </div>
        </div>
        <div class="mono muted" style="font-size:11px;margin:4px 0 8px">${esc(c.host)}</div>
        <div class="row-nowrap">
          <button class="btn btn-xs" data-name="${esc(c.name)}" onclick="testQbClient(this.dataset.name)">测试</button>
          <button class="btn btn-xs" data-name="${esc(c.name)}" onclick="openQbClientDrawer(this.dataset.name)">编辑</button>
          <button class="btn btn-xs btn-danger" data-name="${esc(c.name)}" onclick="delQbClient(this.dataset.name)">删除</button>
        </div>
      </div>
    `).join("");

    const ROLE_LABEL = { any: "自动均衡", small: "单集 / 小体积", large: "全集 / 大体积", pack: "仅全集" };
    const targetRows = targets.map((t) => {
      const mTypes = (t.media_types || []).length
        ? t.media_types.map((m) => `<span class="tag">${esc(CAT_LABEL[m] || m)}</span>`).join(" ")
        : `<span class="tag">全部</span>`;
      const roleTxt = ROLE_LABEL[t.size_role || "any"] || "自动均衡";
      const spaceTxt = t.free_space_gb != null ? `<span class="tag">${t.free_space_gb} GB</span>` : "";
      return `<tr>
        <td><strong>${esc(t.qb_client)}</strong></td>
        <td><span class="tag">${esc(t.category || "-")}</span></td>
        <td class="mono muted">${esc(t.save_path || "默认")}</td>
        <td><div class="row" style="gap:4px"><span class="tag tag-info">${roleTxt}</span>${spaceTxt}</div></td>
        <td><div class="row" style="gap:4px">${mTypes}</div></td>
        <td class="nowrap"><div class="row-nowrap"><button class="btn btn-xs" onclick="openDownloadTargetDrawer(${t.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="delDownloadTarget(${t.id})">删除</button></div></td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="empty">暂无追更配置</td></tr>`;

    const ruleRows = rules.map((r) => {
      const seedTxt = r.seed_mode === "fixed" ? `固定 ${r.seed_fixed_minutes} 分` : r.seed_mode === "random" ? `随机 ${r.seed_random_min}-${r.seed_random_max} 分` : "不限";
      return `<tr>
        <td><strong>${esc(r.client_name)}</strong></td>
        <td><span class="tag">${esc(r.category)}</span></td>
        <td>${r.delay_start_hours} 小时</td>
        <td>${esc(seedTxt)}</td>
        <td class="mono">${r.move_after_hours > 0 ? `${r.move_after_hours}h → ${esc(r.move_target_dir)}` : "-"}</td>
        <td class="nowrap"><div class="row-nowrap"><button class="btn btn-xs" onclick="openQbRuleDrawer(${r.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="delQbRule(${r.id})">删除</button></div></td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="empty">暂无分类规则</td></tr>`;

    const delRuleRows = delRules.map((r) => {
      const durMin = Math.round((Number(r.duration_seconds || 0)) / 60);
      return `<tr>
        <td><strong>${esc(r.name)}</strong></td>
        <td>${esc(r.client_name || "全部")}</td>
        <td><span class="tag">${esc(r.categories || "-")}</span></td>
        <td class="mono muted" style="font-size:12px">${esc(_fmtDeleteConds(r.conditions || []))}</td>
        <td class="nowrap">${durMin > 0 ? `${durMin} 分` : "即时"}</td>
        <td class="nowrap"><span class="tag ${r.enabled ? "tag-ok" : ""}">${r.enabled ? "启用" : "停用"}</span></td>
        <td class="nowrap"><div class="row-nowrap"><button class="btn btn-xs" onclick="previewSavedDeleteRule(${r.id})">预览</button><button class="btn btn-xs" onclick="openDeleteRuleDrawer(${r.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="delDeleteRule(${r.id})">删除</button></div></td>
      </tr>`;
    }).join("") || `<tr><td colspan="7" class="empty">暂无删种规则</td></tr>`;

    const modeLbl = window._cachedBalanceMode === "order"
      ? "按序优先"
      : (window._cachedLargeTorrentGb > 0 ? `负载均衡 · ≥${window._cachedLargeTorrentGb}GB大盘` : "负载均衡");
    body = `
      <div class="cols-2" style="margin-bottom:14px">
        <div class="panel" style="margin-bottom:0">
          <div class="panel-head"><h3 class="panel-title">qBittorrent 客户端</h3><button class="btn btn-xs" onclick="openQbClientDrawer(null)">新增客户端</button></div>
          <div class="panel-body"><div class="grid-2">${clientCards || `<div class="kpi muted">暂无客户端</div>`}</div></div>
        </div>
        <div class="panel" style="margin-bottom:0">
          <div class="panel-head"><h3 class="panel-title">追更下载路径与分类</h3><div class="row" style="gap:6px"><span class="tag tag-info">${esc(modeLbl)}</span><span class="tag">留空 ${window._cachedMinFreeDiskGb ?? 50} GB</span><button class="btn btn-xs" onclick="openBalanceStrategyDrawer()">分配策略</button><button class="btn btn-xs btn-primary" onclick="openDownloadTargetDrawer(null)">新增</button></div></div>
          <div class="table-wrap"><table><thead><tr><th>客户端</th><th>分类</th><th>保存路径</th><th>分流 / 空间</th><th>类型</th><th class="nowrap">操作</th></tr></thead><tbody>${targetRows}</tbody></table></div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">分类规则</h3><button class="btn btn-xs btn-primary" onclick="openQbRuleDrawer(null)">新增规则</button></div>
        <div class="table-wrap"><table><thead><tr><th>客户端</th><th>分类</th><th>延迟启动</th><th>做种限时</th><th>完成后移动</th><th class="nowrap">操作</th></tr></thead><tbody>${ruleRows}</tbody></table></div>
      </div>
      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">删种规则</h3><button class="btn btn-xs btn-primary" onclick="openDeleteRuleDrawer(null)">新增规则</button></div>
        <div class="table-wrap"><table><thead><tr><th>名称</th><th>客户端</th><th>分类</th><th>触发条件</th><th class="nowrap">持续</th><th class="nowrap">状态</th><th class="nowrap">操作</th></tr></thead><tbody>${delRuleRows}</tbody></table></div>
      </div>
    `;
  } else if (dlSubTab === "torrents") {
    const errClients = clients.filter((c) => c.enabled && c.last_status === "error");
    const errBanner = errClients.length
      ? `<div class="panel alert-panel">${errClients.map((c) => `<div class="alert-item"><span class="tag tag-err">${esc(c.name)} 连接异常</span><span class="muted">${esc(c.last_error || "无法连接")}</span></div>`).join("")}</div>`
      : "";
    const rows = torrents.map((t) => {
      const pct = Math.round((t.progress || 0) * 100);
      const timerTxt = t.elapsed_minutes !== null ? (t.target_minutes ? `${t.elapsed_minutes} / ${t.target_minutes} 分` : `已播 ${t.elapsed_minutes} 分`) : "-";
      const trkBadge = t.tracker_error ? `<span class="tag tag-err" style="margin-left:6px">${esc(t.tracker_error)}</span>` : "";
      return `<tr>
        <td><span class="tag">${esc(t.client_name)}</span></td>
        <td><span class="tag">${esc(t.category || "-")}</span></td>
        <td class="mono" style="max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(t.name)}">${esc(t.name)}</td>
        <td class="nowrap">${t.size_gb} GB</td>
        <td style="min-width:130px"><div class="mono" style="font-size:11px;margin-bottom:3px">${pct}% · ${esc(t.state)}${trkBadge}</div><div class="prog ${pct >= 100 ? "prog-ok" : ""}"><span style="width:${pct}%"></span></div></td>
        <td class="mono muted nowrap">${esc(timerTxt)}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="empty">${errClients.length ? "qBittorrent 连接异常" : "暂无任务"}</td></tr>`;
    body = `${errBanner}<div class="panel"><div class="table-wrap"><table><thead><tr><th>客户端</th><th>分类</th><th>名称</th><th>大小</th><th>进度 / 状态</th><th>做种计时</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
  } else if (dlSubTab === "renamer") {
    const ruleRows = renameRules.map((r) => `
      <tr>
        <td><strong>${esc(r.name)}</strong></td>
        <td class="mono">${esc(r.match_pattern)}</td>
        <td>${r.mode === "replace" ? `${esc(r.replace_find)} → ${esc(r.replace_with)}` : `S${r.source_season}→S${r.target_season} 集+${r.episode_offset}`}</td>
        <td class="nowrap"><span class="tag ${r.enabled ? "tag-ok" : ""}">${r.enabled ? "启用" : "停用"}</span></td>
        <td class="nowrap"><div class="row-nowrap"><button class="btn btn-xs" onclick="previewRenameRule(${r.id})">预览</button><button class="btn btn-xs" onclick="openRenameRuleDrawer(${r.id})">编辑</button><button class="btn btn-xs btn-danger" onclick="deleteRenameRule(${r.id})">删除</button></div></td>
      </tr>
    `).join("") || `<tr><td colspan="5" class="empty">暂无偏移规则</td></tr>`;

    window._trScanDirs = [...(tmdbRen.scan_dirs || [])];
    const dirPills = window._trScanDirs.length
      ? window._trScanDirs.map((d) => `<span class="pill active mono">${esc(d)} <span style="margin-left:4px" data-dir="${esc(d)}" onclick="removeTmdbScanDir(this.dataset.dir)">×</span></span>`).join("")
      : `<span class="muted">默认仅追更目录</span>`;
    const candDirs = (tmdbRen.candidate_dirs || []).filter((d) => !window._trScanDirs.includes(d));
    const candOpts = `<option value="">选择目录</option>${candDirs.map((d) => `<option value="${esc(d)}">${esc(d)}</option>`).join("")}`;

    body = `
      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">TMDB 自动编号（-[tmdb=编号]）</h3><div class="row">${switchHtml('id="trEnabled"', tmdbRen.enabled)}<button class="btn btn-xs btn-primary" onclick="saveTmdbRenameCfg()">保存</button></div></div>
        <div class="panel-body">
          <div class="cols-2">
            <div>
              <div class="switch-row"><span>无法确认时阻止启动下载</span>${switchHtml('id="trBlockUnident"', tmdbRen.block_unidentified_start)}</div>
              <div class="switch-row"><span>重命名文件夹</span>${switchHtml('id="trFolder"', tmdbRen.rename_folder)}</div>
              <div class="switch-row"><span>重命名视频与字幕文件</span>${switchHtml('id="trFiles"', tmdbRen.rename_files)}</div>
              <div class="switch-row"><span>优先通过 qBittorrent API 重命名</span>${switchHtml('id="trQbFirst"', tmdbRen.use_qb_api_first)}</div>
            </div>
            <div>
              <label class="field"><span class="field-lbl">编号格式</span>
                <div class="seg" id="trStyleSeg">
                  <button class="seg-btn ${tmdbRen.tag_style !== "hyphen_append" ? "active" : ""}" data-st="replace_group" onclick="selectTagStyle('replace_group')">替换官组 -[tmdb=编号]</button>
                  <button class="seg-btn ${tmdbRen.tag_style === "hyphen_append" ? "active" : ""}" data-st="hyphen_append" onclick="selectTagStyle('hyphen_append')">末尾追加 -[tmdb=编号]</button>
                </div>
              </label>
              <div class="field">
                <span class="field-lbl">扫描目录</span>
                <div id="trDirPills" class="pill-group" style="margin-bottom:8px">${dirPills}</div>
                <div class="row" style="gap:6px">
                  <select id="trDirSelect" style="min-width:135px">${candOpts}</select>
                  <input id="trDirInput" placeholder="或输入路径" style="flex:1;min-width:120px" />
                  <button class="btn btn-xs btn-primary" type="button" onclick="addTmdbScanDir()">添加</button>
                </div>
              </div>
            </div>
          </div>
          <div class="row" style="margin-top:8px">
            <button class="btn" onclick="previewTmdbTagList()">扫描预览</button>
            <button class="btn" onclick="openInspectCorrectDrawer()">识别纠错</button>
          </div>
          <div id="tmdbTestOut" class="mono muted" style="margin-top:8px"></div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">季集偏移 / 替换规则</h3><button class="btn btn-xs btn-primary" onclick="openRenameRuleDrawer(null)">新增规则</button></div>
        <div class="table-wrap"><table><thead><tr><th>名称</th><th>关键字</th><th>变换</th><th class="nowrap">状态</th><th class="nowrap">操作</th></tr></thead><tbody>${ruleRows}</tbody></table></div>
        <div id="renamePreviewWrap" style="padding:12px 14px" class="hidden"></div>
      </div>
    `;
  } else {
    const targets = cd2Status?.cleanup_targets || [];
    window._cd2Targets = targets;
    const cliOpts = clients.length
      ? clients.map((c) => `<option value="${esc(c.name)}">${esc(c.name)}</option>`).join("")
      : `<option value="">暂无客户端</option>`;
    const targetPills = targets.length
      ? targets.map((t) => `<span class="pill active">${esc(t.client_name)} · ${esc(t.category)} <span style="margin-left:4px" data-client="${esc(t.client_name)}" data-cat="${esc(t.category)}" onclick="removeCd2CleanupTarget(this.dataset.client, this.dataset.cat)">×</span></span>`).join("")
      : `<span class="muted">未选择清理目标</span>`;

    const cd2Rows = !cd2Status?.enabled
      ? `<tr><td colspan="5" class="empty"><button class="btn btn-xs btn-primary" onclick="openCd2ConfigDrawer()">配置 CloudDrive2</button></td></tr>`
      : !targets.length
      ? `<tr><td colspan="5" class="empty">请先在上方添加要清理的下载器与分类</td></tr>`
      : (cd2Status.items || []).map((it) => {
          const cls = it.status === "deleted" ? "tag-ok" : it.status === "verified_dry_run" ? "tag-warn" : (it.status === "seeding" || it.status === "cooling" || it.status === "waiting_move" || it.status === "moving") ? "tag-info" : "tag-warn";
          const statusTxt = it.status === "verified_dry_run" ? `已秒传 · 观察中 (${it.file_count} 文件)` : it.detail;
          return `<tr><td><span class="tag">${esc(it.client_name)}</span></td><td><span class="tag">${esc(it.category || "-")}</span></td><td class="mono">${esc(it.name)}</td><td class="mono muted">${esc(it.save_path)}</td><td class="nowrap"><span class="tag ${cls}">${esc(statusTxt)}</span></td></tr>`;
        }).join("") || `<tr><td colspan="5" class="empty">暂无已完成任务</td></tr>`;
    body = `
      <div class="panel">
        <div class="panel-head">
          <h3 class="panel-title">清理范围</h3>
          <div class="row" style="gap:6px">
            <select id="cd2TgtClient" onchange="loadCd2ClientCategories()">${cliOpts}</select>
            <select id="cd2TgtCat" style="min-width:110px"><option value="">选择分类</option></select>
            <input id="cd2TgtCatManual" placeholder="或输入分类" style="width:110px" />
            <button class="btn btn-xs btn-primary" onclick="addCd2CleanupTarget()">添加</button>
          </div>
        </div>
        <div class="panel-body"><div class="pill-group">${targetPills}</div></div>
      </div>
      <div class="panel">
        <div class="panel-head">
          <h3 class="panel-title">低分剧清理</h3>
          <div class="row" style="gap:8px">
            ${switchHtml('id="cd2LrEnabled"', cd2Status?.low_rating_enabled !== false)}
            <button class="btn btn-xs" onclick="scanLowRatingNow()">立即检测</button>
            <button class="btn btn-xs btn-primary" onclick="saveCd2LowRatingSettings()">保存</button>
          </div>
        </div>
        <div class="panel-body">
          <div class="cols-2">
            <label class="field" style="margin:0">
              <span class="field-lbl">媒体库目录</span>
              <input id="cd2LrMediaDir" class="mono" value="${esc(cd2Status?.media_library_dir || "")}" placeholder="/115open/embymedia" />
            </label>
            <div class="row" style="gap:12px;align-items:flex-end">
              <label class="field" style="margin:0;width:130px">
                <span class="field-lbl">最低评分</span>
                <input id="cd2LrMinScore" type="number" step="0.1" min="0" max="9.5" value="${cd2Status?.low_rating_min_score ?? ""}" placeholder="跟随热播榜" />
              </label>
              <label class="row" style="gap:6px;padding-bottom:8px">
                <span>联动清理 qB 任务</span>
                ${switchHtml('id="cd2LrDeleteQb"', cd2Status?.low_rating_delete_qb !== false)}
              </label>
            </div>
          </div>
        </div>
      </div>
      <div class="panel"><div class="table-wrap"><table><thead><tr><th>客户端</th><th>分类</th><th>任务名称</th><th>本地目录</th><th>秒传状态</th></tr></thead><tbody>${cd2Rows}</tbody></table></div></div>
    `;
  }

  document.getElementById("viewContent").innerHTML = `${subSeg}${body}`;
  if (dlSubTab === "cd2" && clients.length) {
    loadCd2ClientCategories();
  }
}

function setDlSub(t) { dlSubTab = t; renderDownloaderView(); }
function selectTagStyle(val) { document.querySelectorAll("#trStyleSeg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.st === val)); }

function openBalanceStrategyDrawer() {
  const bm = window._cachedBalanceMode || "load_balance";
  openDrawer("追更分配策略", `
    <label class="field"><span class="field-lbl">多客户端分配模式</span>
      <div class="seg" id="bsModeSeg">
        <button class="seg-btn ${bm !== "order" ? "active" : ""}" data-bm="load_balance" onclick="selectBalanceMode('load_balance')">负载均衡</button>
        <button class="seg-btn ${bm === "order" ? "active" : ""}" data-bm="order" onclick="selectBalanceMode('order')">按序优先</button>
      </div>
    </label>
    <label class="field"><span class="field-lbl">大小体积界限（GB，0 不限）</span><input id="bsLargeGb" type="number" min="0" value="${window._cachedLargeTorrentGb ?? 15}" /></label>
    <label class="field"><span class="field-lbl">最低剩余空间（GB，0 不限）</span><input id="bsMinFreeGb" type="number" min="0" value="${window._cachedMinFreeDiskGb ?? 50}" /></label>
    <button class="btn btn-primary" onclick="saveBalanceStrategy()">保存</button>
  `);
}

function selectBalanceMode(val) {
  document.querySelectorAll("#bsModeSeg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.bm === val));
}

async function saveBalanceStrategy() {
  const bm = document.querySelector("#bsModeSeg .seg-btn.active")?.dataset.bm || "load_balance";
  const largeGb = Math.max(0, Number(document.getElementById("bsLargeGb")?.value ?? 15));
  const minFreeGb = Math.max(0, Number(document.getElementById("bsMinFreeGb")?.value ?? 50));
  await api("/api/downloader/target", {
    method: "PUT",
    body: JSON.stringify({ qb_client: "", balance_mode: bm, large_torrent_gb: largeGb, min_free_disk_gb: minFreeGb }),
  });
  closeDrawer();
  toast("分配策略已保存");
  renderDownloaderView();
}

async function openDownloadTargetDrawer(targetId) {
  const t = targetId ? _cachedDownloadTargets.find((x) => x.id === targetId) : null;
  const opts = _cachedQbClients.length
    ? _cachedQbClients.map((c) => `<option value="${esc(c.name)}" ${t?.qb_client === c.name ? "selected" : ""}>${esc(c.name)}</option>`).join("")
    : `<option value="">请先新增客户端</option>`;
  const selectedTypes = new Set(t?.media_types || []);
  const typePills = CAT_TABS.filter(([k]) => k !== "all").map(
    ([k, lbl]) => `<span class="pill ${selectedTypes.has(k) ? "active" : ""}" data-mtype="${k}" onclick="this.classList.toggle('active')">${lbl}</span>`
  ).join("");
  openDrawer(t ? "编辑追更目标" : "新增追更目标", `
    <label class="field"><span class="field-lbl">qBittorrent 客户端</span><select id="dtClient" onchange="loadDtClientCategories()">${opts}</select></label>
    <div class="field">
      <span class="field-lbl">分类</span>
      <div class="row">
        <select id="dtCatSel" style="width:140px" onchange="if(this.value)document.getElementById('dtCat').value=this.value"><option value="">选择分类</option></select>
        <input id="dtCat" style="flex:1" value="${esc(t?.category || "")}" placeholder="或输入分类" />
      </div>
    </div>
    <label class="field"><span class="field-lbl">保存路径</span><input id="dtPath" value="${esc(t?.save_path || "")}" placeholder="留空使用分类默认路径" /></label>
    <label class="field"><span class="field-lbl">大小分流</span>
      <select id="dtSizeRole">
        <option value="any" ${(t?.size_role || "any") === "any" ? "selected" : ""}>自动均衡</option>
        <option value="small" ${t?.size_role === "small" ? "selected" : ""}>单集 / 小体积</option>
        <option value="large" ${t?.size_role === "large" ? "selected" : ""}>全集 / 大体积</option>
        <option value="pack" ${t?.size_role === "pack" ? "selected" : ""}>仅全集</option>
      </select>
    </label>
    <div class="field">
      <span class="field-lbl">适用类型（不选为全部）</span>
      <div class="pill-group" id="dtTypePills">${typePills}</div>
    </div>
    <div class="switch-row" style="margin-bottom:12px"><span>添加暂停</span>${switchHtml('id="dtPaused"', t ? t.add_paused !== false : true)}</div>
    <button class="btn btn-primary" onclick="saveDownloadTargetDrawer(${targetId ?? "null"})">保存</button>
  `);
  await loadDtClientCategories();
}

async function loadDtClientCategories() {
  const cname = document.getElementById("dtClient")?.value || "";
  const sel = document.getElementById("dtCatSel");
  if (!sel || !cname) return;
  try {
    const r = await api(`/api/downloader/clients/${encodeURIComponent(cname)}/categories`);
    const cats = r.categories || [];
    sel.innerHTML = `<option value="">选择分类</option>` + cats.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  } catch {
    sel.innerHTML = `<option value="">选择分类</option>`;
  }
}

async function saveDownloadTargetDrawer(targetId) {
  const qb_client = document.getElementById("dtClient").value.trim();
  if (!qb_client) return toast("请先选择客户端");
  const media_types = [...document.querySelectorAll("#dtTypePills .pill.active")].map((el) => el.dataset.mtype).filter(Boolean);
  const payload = {
    qb_client,
    category: document.getElementById("dtCat").value.trim(),
    save_path: document.getElementById("dtPath").value.trim(),
    media_types,
    size_role: document.getElementById("dtSizeRole")?.value || "any",
    add_paused: document.getElementById("dtPaused").checked,
  };
  if (targetId) await api(`/api/downloader/targets/${targetId}`, { method: "PATCH", body: JSON.stringify(payload) });
  else await api("/api/downloader/targets", { method: "POST", body: JSON.stringify(payload) });
  closeDrawer();
  toast("已保存");
  renderDownloaderView();
}

async function delDownloadTarget(targetId) {
  await api(`/api/downloader/targets/${targetId}`, { method: "DELETE" });
  toast("已删除");
  renderDownloaderView();
}

async function testQbClient(name) {
  const r = await api(`/api/downloader/clients/${encodeURIComponent(name)}/test`, { method: "POST" });
  toast(r.ok ? `${name} 已连通 ${r.latency_ms}ms` : `${name} 失败: ${r.message}`);
  renderDownloaderView();
}
async function runQbCycle() {
  const r = await api("/api/downloader/run-cycle", { method: "POST" });
  const dead = (r.actions || []).filter((a) => a.action === "delete_dead_tracker").length;
  const byRule = (r.actions || []).filter((a) => a.action === "delete_by_rule").length;
  const parts = [];
  if (dead) parts.push(`失效 ${dead}`);
  if (byRule) parts.push(`删种 ${byRule}`);
  toast(`${r.dry_run ? "观察模式" : "正式"}：动作 ${r.actions.length} 条${parts.length ? `（${parts.join(" · ")}）` : ""}`);
  if (dlSubTab === "torrents") renderDownloaderView();
}

const DELETE_FIELD_META = {
  progress: { label: "进度 (%)", type: "num", defOp: "<", defVal: 100 },
  added_hours: { label: "添加时长 (h)", type: "num", defOp: ">=", defVal: 12 },
  active_hours: { label: "活动时长 (h)", type: "num", defOp: ">=", defVal: 12 },
  completed_hours: { label: "完成时长 (h)", type: "num", defOp: ">=", defVal: 24 },
  dlspeed_kb: { label: "下载速度 (KB/s)", type: "num", defOp: "<", defVal: 50 },
  upspeed_kb: { label: "上传速度 (KB/s)", type: "num", defOp: "<", defVal: 50 },
  size_gb: { label: "体积 (GB)", type: "num", defOp: ">", defVal: 50 },
  ratio: { label: "分享率", type: "num", defOp: ">=", defVal: 1 },
  free_space_gb: { label: "剩余空间 (GB)", type: "num", defOp: "<", defVal: 50 },
  state: { label: "任务状态", type: "state", defOp: "==", defVal: "downloading" },
  name_contains: { label: "名称关键字", type: "text", defOp: "contains", defVal: "" },
};
const DELETE_STATE_OPTS = {
  incomplete: "未完成",
  downloading: "下载中",
  stalled_dl: "下载等待",
  paused_dl: "下载暂停",
  seeding: "做种中",
  paused_up: "做种暂停",
};

function _fmtDeleteConds(conds) {
  return (conds || []).map((c) => {
    const meta = DELETE_FIELD_META[c.field] || { label: c.field };
    if (c.field === "state") return `${meta.label} ${c.op === "!=" ? "≠" : "="} ${DELETE_STATE_OPTS[c.value] || c.value}`;
    if (c.field === "name_contains") return `${c.op === "not_contains" ? "不含" : "含"} "${c.value}"`;
    return `${meta.label} ${c.op} ${c.value}`;
  }).join(" 且 ");
}

function _renderDeleteCondRowHtml(cond) {
  const f = cond.field || "progress";
  const meta = DELETE_FIELD_META[f] || DELETE_FIELD_META.progress;
  const op = cond.op || meta.defOp;
  const val = cond.value ?? meta.defVal;
  const fieldOpts = Object.entries(DELETE_FIELD_META)
    .map(([k, m]) => `<option value="${k}" ${k === f ? "selected" : ""}>${esc(m.label)}</option>`)
    .join("");
  let opOpts = "";
  let valHtml = "";
  if (meta.type === "state") {
    opOpts = `<option value="==" ${op === "==" ? "selected" : ""}>是</option><option value="!=" ${op === "!=" ? "selected" : ""}>不是</option>`;
    valHtml = `<select class="dr-val">${Object.entries(DELETE_STATE_OPTS).map(([k, lbl]) => `<option value="${k}" ${k === String(val) ? "selected" : ""}>${lbl}</option>`).join("")}</select>`;
  } else if (meta.type === "text") {
    opOpts = `<option value="contains" ${op === "contains" ? "selected" : ""}>包含</option><option value="not_contains" ${op === "not_contains" ? "selected" : ""}>不包含</option>`;
    valHtml = `<input class="dr-val" value="${esc(val)}" placeholder="多个用 | 分隔" />`;
  } else {
    opOpts = ["<", "<=", ">", ">=", "==", "!="].map((o) => `<option value="${o}" ${o === op ? "selected" : ""}>${o}</option>`).join("");
    valHtml = `<input type="number" step="0.1" class="dr-val" value="${esc(val)}" />`;
  }
  return `<div class="row dr-cond-row" style="gap:6px;margin-bottom:6px;flex-wrap:nowrap">
    <select class="dr-field" style="width:140px" onchange="onDeleteCondFieldChange(this)">${fieldOpts}</select>
    <select class="dr-op" style="width:82px">${opOpts}</select>
    <div style="flex:1;min-width:90px">${valHtml}</div>
    <button class="btn btn-xs btn-danger" type="button" onclick="this.closest('.dr-cond-row').remove()">×</button>
  </div>`;
}

function onDeleteCondFieldChange(sel) {
  const row = sel.closest(".dr-cond-row");
  if (!row) return;
  const meta = DELETE_FIELD_META[sel.value] || DELETE_FIELD_META.progress;
  row.outerHTML = _renderDeleteCondRowHtml({ field: sel.value, op: meta.defOp, value: meta.defVal });
}

function addDeleteCondRow(cond = null) {
  const list = document.getElementById("drCondList");
  if (!list) return;
  list.insertAdjacentHTML("beforeend", _renderDeleteCondRowHtml(cond || { field: "dlspeed_kb", op: "<", value: 50 }));
}

function applyDeletePreset(kind) {
  const nameIn = document.getElementById("drName");
  const durIn = document.getElementById("drDurMin");
  const maxIn = document.getElementById("drMaxCnt");
  const sortIn = document.getElementById("drSortBy");
  const list = document.getElementById("drCondList");
  if (!list) return;
  let conds = [];
  if (kind === "12h") {
    if (nameIn && !nameIn.value.trim()) nameIn.value = "12h未完删种";
    if (durIn) durIn.value = 0;
    if (maxIn) maxIn.value = 0;
    if (sortIn) sortIn.value = "added_asc";
    conds = [{ field: "progress", op: "<", value: 100 }, { field: "added_hours", op: ">=", value: 12 }];
  } else if (kind === "slow") {
    if (nameIn && !nameIn.value.trim()) nameIn.value = "死种慢车";
    if (durIn) durIn.value = 30;
    if (maxIn) maxIn.value = 0;
    if (sortIn) sortIn.value = "dlspeed_asc";
    conds = [{ field: "state", op: "==", value: "downloading" }, { field: "dlspeed_kb", op: "<", value: 50 }];
  } else if (kind === "space") {
    if (nameIn && !nameIn.value.trim()) nameIn.value = "空间不足";
    if (durIn) durIn.value = 0;
    if (maxIn) maxIn.value = 1;
    if (sortIn) sortIn.value = "added_asc";
    conds = [{ field: "free_space_gb", op: "<", value: 50 }];
  }
  list.innerHTML = conds.map(_renderDeleteCondRowHtml).join("");
}

function _renderDeleteSelectedCats() {
  const box = document.getElementById("drSelectedCats");
  const sel = document.getElementById("drCatSel");
  const chosen = Array.isArray(window._drSelectedCats) ? window._drSelectedCats : [];
  if (box) {
    box.style.display = chosen.length ? "flex" : "none";
    box.innerHTML = chosen.map((c) => `
      <span class="pill active">${esc(c)} <span style="margin-left:4px" data-cat="${esc(c)}" onclick="removeDeleteRuleCat(this.dataset.cat)">×</span></span>
    `).join("");
  }
  if (sel) {
    const cname = document.getElementById("drClient")?.value || "";
    if (!cname) {
      sel.disabled = true;
      sel.innerHTML = `<option value="">请先选择客户端</option>`;
      return;
    }
    const chosenLow = new Set(chosen.map((x) => x.toLowerCase()));
    const avail = (Array.isArray(window._drClientCats) ? window._drClientCats : []).filter((c) => !chosenLow.has(c.toLowerCase()));
    sel.disabled = false;
    sel.innerHTML = `<option value="">选择分类</option>` + avail.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  }
}

function onPickDeleteRuleCat(cat) {
  const val = String(cat || "").trim();
  if (!val) return;
  const list = Array.isArray(window._drSelectedCats) ? window._drSelectedCats : [];
  if (!list.some((x) => x.toLowerCase() === val.toLowerCase())) {
    list.push(val);
    window._drSelectedCats = list;
  }
  _renderDeleteSelectedCats();
}

function addManualDeleteRuleCat() {
  const inp = document.getElementById("drCatManual");
  if (!inp) return;
  const parts = inp.value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
  if (!parts.length) return;
  const list = Array.isArray(window._drSelectedCats) ? window._drSelectedCats : [];
  for (const p of parts) {
    if (!list.some((x) => x.toLowerCase() === p.toLowerCase())) list.push(p);
  }
  window._drSelectedCats = list;
  inp.value = "";
  _renderDeleteSelectedCats();
}

function removeDeleteRuleCat(cat) {
  const target = String(cat || "").toLowerCase();
  window._drSelectedCats = (Array.isArray(window._drSelectedCats) ? window._drSelectedCats : []).filter((x) => x.toLowerCase() !== target);
  _renderDeleteSelectedCats();
}

async function loadDeleteRuleCategories() {
  const cname = document.getElementById("drClient")?.value || "";
  const sel = document.getElementById("drCatSel");
  window._drClientCats = [];
  if (!cname) {
    _renderDeleteSelectedCats();
    return;
  }
  if (sel) {
    sel.disabled = true;
    sel.innerHTML = `<option value="">读取中...</option>`;
  }
  try {
    const r = await api(`/api/downloader/clients/${encodeURIComponent(cname)}/categories`);
    window._drClientCats = r.categories || [];
  } catch {
    window._drClientCats = [];
  }
  _renderDeleteSelectedCats();
}

function openDeleteRuleDrawer(ruleId) {
  const r = ruleId ? _cachedDeleteRules.find((x) => x.id === ruleId) : null;
  window._drSelectedCats = (r?.categories || "").split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
  window._drClientCats = [];
  const cliOpts = `<option value="">请选择客户端</option>` + _cachedQbClients.map((c) => `<option value="${esc(c.name)}" ${r?.client_name === c.name ? "selected" : ""}>${esc(c.name)}</option>`).join("");
  const conds = (r?.conditions && r.conditions.length)
    ? r.conditions
    : [{ field: "progress", op: "<", value: 100 }, { field: "added_hours", op: ">=", value: 12 }];
  const durMin = Math.round((Number(r?.duration_seconds || 0)) / 60);
  const sortOpts = [
    ["added_asc", "最早添加"],
    ["dlspeed_asc", "下载最慢"],
    ["progress_asc", "进度最低"],
    ["size_desc", "体积最大"],
    ["upspeed_asc", "上传最慢"],
    ["added_desc", "最新添加"],
  ].map(([v, lbl]) => `<option value="${v}" ${(r?.sort_by || "added_asc") === v ? "selected" : ""}>${lbl}</option>`).join("");

  openDrawer(r ? "编辑删种规则" : "新增删种规则", `
    <div class="row" style="gap:6px;margin-bottom:10px;flex-wrap:wrap">
      <span class="muted" style="font-size:12px">模板：</span>
      <button class="btn btn-xs" type="button" onclick="applyDeletePreset('12h')">12h未完删种</button>
      <button class="btn btn-xs" type="button" onclick="applyDeletePreset('slow')">死种慢车</button>
      <button class="btn btn-xs" type="button" onclick="applyDeletePreset('space')">空间不足</button>
    </div>
    <div class="grid-2" style="margin-bottom:8px">
      <label class="field" style="margin:0"><span class="field-lbl">规则名称</span><input id="drName" value="${esc(r?.name || "")}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">客户端</span><select id="drClient" onchange="loadDeleteRuleCategories()">${cliOpts}</select></label>
    </div>
    <div class="field">
      <span class="field-lbl">作用分类</span>
      <div class="pill-group" id="drSelectedCats" style="margin-bottom:6px;display:none"></div>
      <div class="row" style="gap:6px">
        <select id="drCatSel" style="flex:1" onchange="onPickDeleteRuleCat(this.value)"><option value="">请先选择客户端</option></select>
        <input id="drCatManual" style="width:130px" placeholder="或手动输入" onkeydown="if(event.key==='Enter'){event.preventDefault();addManualDeleteRuleCat();}" />
        <button class="btn btn-xs" type="button" onclick="addManualDeleteRuleCat()">添加</button>
      </div>
    </div>
    <div class="field">
      <div class="row" style="justify-content:space-between;margin-bottom:6px">
        <span class="field-lbl" style="margin:0">触发条件（全部满足）</span>
        <button class="btn btn-xs" type="button" onclick="addDeleteCondRow()">+ 添加条件</button>
      </div>
      <div id="drCondList">${conds.map(_renderDeleteCondRowHtml).join("")}</div>
    </div>
    <div class="grid-3" style="margin-bottom:10px">
      <label class="field" style="margin:0"><span class="field-lbl">持续（分钟）</span><input type="number" min="0" id="drDurMin" value="${durMin}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">单次上限（0 不限）</span><input type="number" min="0" id="drMaxCnt" value="${r?.max_delete_count ?? 0}" /></label>
      <label class="field" style="margin:0"><span class="field-lbl">删除顺序</span><select id="drSortBy">${sortOpts}</select></label>
    </div>
    <div class="switch-row"><span>同时删除本地文件</span>${switchHtml('id="drDelFiles"', r ? !!r.delete_files : true)}</div>
    <div class="switch-row" style="margin-bottom:12px"><span>启用</span>${switchHtml('id="drEnabled"', r ? !!r.enabled : true)}</div>
    <div class="row" style="gap:8px;margin-bottom:10px">
      <button class="btn btn-primary" onclick="saveDeleteRule(${ruleId ?? "null"})">保存</button>
      <button class="btn" onclick="previewDraftDeleteRule()">预览命中</button>
    </div>
    <div id="drPreviewOut"></div>
  `, true);
  loadDeleteRuleCategories();
}

function _readDeleteRuleForm() {
  const chosen = [...(Array.isArray(window._drSelectedCats) ? window._drSelectedCats : [])];
  const pendingManual = (document.getElementById("drCatManual")?.value || "").trim();
  if (pendingManual) {
    for (const p of pendingManual.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean)) {
      if (!chosen.some((x) => x.toLowerCase() === p.toLowerCase())) chosen.push(p);
    }
  }
  const conditions = [...document.querySelectorAll("#drCondList .dr-cond-row")].map((row) => {
    const field = row.querySelector(".dr-field")?.value || "progress";
    const op = row.querySelector(".dr-op")?.value || "<";
    const rawVal = row.querySelector(".dr-val")?.value ?? "";
    const meta = DELETE_FIELD_META[field] || { type: "num" };
    const trimmed = String(rawVal).trim();
    return { field, op, value: meta.type === "num" ? (trimmed === "" ? "" : Number(trimmed)) : trimmed };
  });
  return {
    name: document.getElementById("drName").value.trim(),
    client_name: document.getElementById("drClient").value.trim(),
    categories: chosen.join(","),
    duration_seconds: Math.max(0, Math.round(Number(document.getElementById("drDurMin").value || 0) * 60)),
    max_delete_count: Math.max(0, Number(document.getElementById("drMaxCnt").value || 0)),
    sort_by: document.getElementById("drSortBy").value || "added_asc",
    delete_files: document.getElementById("drDelFiles").checked,
    enabled: document.getElementById("drEnabled").checked,
    conditions,
  };
}

async function saveDeleteRule(ruleId) {
  const payload = _readDeleteRuleForm();
  if (!payload.name) return toast("请输入规则名称");
  if (!payload.client_name) return toast("请先选择客户端");
  if (!payload.categories) return toast("请选择作用分类");
  try {
    if (ruleId) await api(`/api/downloader/delete-rules/${ruleId}`, { method: "PATCH", body: JSON.stringify(payload) });
    else await api("/api/downloader/delete-rules", { method: "POST", body: JSON.stringify(payload) });
    closeDrawer();
    toast("删种规则已保存");
    renderDownloaderView();
  } catch (err) {
    toast(err?.message || "保存失败");
  }
}

async function delDeleteRule(ruleId) {
  if (!confirm("确认删除？")) return;
  try {
    await api(`/api/downloader/delete-rules/${ruleId}`, { method: "DELETE" });
    renderDownloaderView();
  } catch (err) {
    toast(err?.message || "操作失败");
  }
}

function _renderDeletePreviewHtml(res) {
  const rows = (res.items || []).map((it) => `
    <div class="cand-card">
      <div class="row" style="justify-content:space-between;gap:8px;margin-bottom:2px">
        <div class="row" style="gap:6px"><span class="tag">${esc(it.client_name)}</span><span class="tag">${esc(it.category || "-")}</span><span class="muted" style="font-size:11px">${it.size_gb} GB</span></div>
        <span class="tag tag-warn">${esc(it.summary)}</span>
      </div>
      <div class="mono" style="font-size:12px;word-break:break-all">${esc(it.name)}</div>
    </div>
  `).join("");
  return `<div class="row" style="margin-bottom:8px"><span class="tag tag-info">命中 ${res.matched_count} / ${res.total_scanned}</span></div>` + (rows || `<div class="muted" style="font-size:12px">当前无命中任务</div>`);
}

async function previewDraftDeleteRule() {
  const out = document.getElementById("drPreviewOut");
  if (!out) return;
  const payload = _readDeleteRuleForm();
  if (!payload.client_name) return toast("请先选择客户端");
  if (!payload.categories) return toast("请选择作用分类");
  out.innerHTML = `<div class="muted">检测中...</div>`;
  try {
    const res = await api("/api/downloader/delete-rules/preview", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    out.innerHTML = _renderDeletePreviewHtml(res);
  } catch (err) {
    const msg = err?.message || "检测失败";
    out.innerHTML = `<div class="muted" style="font-size:12px">${esc(msg)}</div>`;
    toast(msg);
  }
}

async function previewSavedDeleteRule(ruleId) {
  const r = _cachedDeleteRules.find((x) => x.id === ruleId);
  if (!r) return;
  try {
    const res = await api("/api/downloader/delete-rules/preview", { method: "POST", body: JSON.stringify(r) });
    openDrawer(`命中预览 · ${r.name}`, _renderDeletePreviewHtml(res), true);
  } catch (err) {
    toast(err?.message || "操作失败");
  }
}
async function runCd2CleanupNow() {
  const r = await api("/api/downloader/cd2/cleanup", { method: "POST" });
  if (r.message && !(r.cleanup_targets || []).length) {
    toast(r.message);
  } else {
    toast(`${r.dry_run ? "观察模式" : "清理完成"}：已秒传 ${r.verified}，已删 ${r.deleted}`);
  }
  renderDownloaderView();
}

async function loadCd2ClientCategories() {
  const cname = document.getElementById("cd2TgtClient")?.value || "";
  const sel = document.getElementById("cd2TgtCat");
  if (!sel || !cname) return;
  try {
    const r = await api(`/api/downloader/clients/${encodeURIComponent(cname)}/categories`);
    const cats = r.categories || [];
    sel.innerHTML = cats.length
      ? cats.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("")
      : `<option value="">暂无分类</option>`;
  } catch {
    sel.innerHTML = `<option value="">读取失败</option>`;
  }
}

async function addCd2CleanupTarget() {
  const client_name = (document.getElementById("cd2TgtClient")?.value || "").trim();
  const manualCat = (document.getElementById("cd2TgtCatManual")?.value || "").trim();
  const selectCat = (document.getElementById("cd2TgtCat")?.value || "").trim();
  const category = manualCat || selectCat;
  if (!client_name || !category) return toast("请选择下载器与分类");
  const cur = Array.isArray(window._cd2Targets) ? [...window._cd2Targets] : [];
  if (!cur.some((t) => t.client_name === client_name && t.category.toLowerCase() === category.toLowerCase())) {
    cur.push({ client_name, category });
  }
  await api("/api/library/settings", { method: "PUT", body: JSON.stringify({ clouddrive2: { cleanup_targets: cur } }) });
  toast("已添加清理范围");
  renderDownloaderView();
}

async function removeCd2CleanupTarget(clientName, category) {
  const cur = (Array.isArray(window._cd2Targets) ? window._cd2Targets : []).filter(
    (t) => !(t.client_name === clientName && t.category.toLowerCase() === category.toLowerCase())
  );
  await api("/api/library/settings", { method: "PUT", body: JSON.stringify({ clouddrive2: { cleanup_targets: cur } }) });
  toast("已移除");
  renderDownloaderView();
}

async function saveCd2LowRatingSettings() {
  const low_rating_enabled = !!document.getElementById("cd2LrEnabled")?.checked;
  const media_library_dir = (document.getElementById("cd2LrMediaDir")?.value || "").trim();
  const rawScore = (document.getElementById("cd2LrMinScore")?.value || "").trim();
  const low_rating_min_score = rawScore ? Number(rawScore) : null;
  const low_rating_delete_qb = !!document.getElementById("cd2LrDeleteQb")?.checked;
  await api("/api/library/settings", {
    method: "PUT",
    body: JSON.stringify({
      clouddrive2: {
        low_rating_enabled,
        media_library_dir,
        low_rating_min_score,
        low_rating_delete_qb,
      },
    }),
  });
  toast("已保存");
  renderDownloaderView();
}

async function scanLowRatingNow() {
  toast("检测中...");
  const r = await api("/api/wall/low-rating/scan", { method: "POST" });
  toast(r.count > 0 ? `发现 ${r.count} 部低分剧集` : "暂无低分剧集");
  if (r.count > 0) await openLowRatingDrawer();
}

function openQbClientDrawer(name) {
  const c = name ? _cachedQbClients.find((x) => x.name === name) : null;
  window._editingQbName = c ? c.name : "";
  openDrawer(c ? "编辑 qBittorrent 客户端" : "新增 qBittorrent 客户端", `
    <label class="field"><span class="field-lbl">名称</span><input id="mqName" value="${esc(c?.name || "")}" /></label>
    <label class="field"><span class="field-lbl">地址</span><input id="mqHost" value="${esc(c?.host || "")}" placeholder="http://127.0.0.1:8080" /></label>
    <label class="field"><span class="field-lbl">用户名</span><input id="mqUser" value="${esc(c?.username || "")}" /></label>
    <label class="field"><span class="field-lbl">密码${c ? "（留空不改）" : ""}</span><input type="password" id="mqPass" /></label>
    <button class="btn btn-primary" onclick="saveQbClient()">保存</button>
  `);
}
async function saveQbClient() {
  const name = document.getElementById("mqName").value.trim();
  const host = document.getElementById("mqHost").value.trim();
  if (!name || !host) {
    toast("请填写名称和地址");
    return;
  }
  await api("/api/downloader/clients", {
    method: "POST",
    body: JSON.stringify({
      name,
      original_name: window._editingQbName || "",
      host,
      username: document.getElementById("mqUser").value.trim(),
      password: document.getElementById("mqPass").value,
      enabled: true,
    }),
  });
  window._editingQbName = "";
  closeDrawer();
  toast("已保存");
  renderDownloaderView();
}

async function delQbClient(name) {
  if (!confirm(`确认删除客户端 ${name}？`)) return;
  await api(`/api/downloader/clients/${encodeURIComponent(name)}`, { method: "DELETE" });
  toast("已删除");
  renderDownloaderView();
}

function openQbRuleDrawer(ruleId) {
  const r = ruleId ? _cachedQbRules.find((x) => x.id === ruleId) : null;
  const opts = _cachedQbClients.map((c) => `<option value="${esc(c.name)}" ${r?.client_name === c.name ? "selected" : ""}>${esc(c.name)}</option>`).join("");
  openDrawer(r ? "编辑分类规则" : "新增分类规则", `
    <label class="field"><span class="field-lbl">客户端</span><select id="mrClient" onchange="loadQbRuleCategories()">${opts}</select></label>
    <div class="field">
      <span class="field-lbl">分类</span>
      <div class="row">
        <select id="mrCatSel" style="width:140px" onchange="if(this.value)document.getElementById('mrCat').value=this.value"><option value="">已有分类</option></select>
        <input id="mrCat" value="${esc(r?.category || "")}" style="flex:1" />
      </div>
    </div>
    <label class="field"><span class="field-lbl">延迟启动（小时）</span><input type="number" step="0.5" id="mrDelay" value="${r?.delay_start_hours ?? 0}" /></label>
    <label class="field"><span class="field-lbl">做种模式</span>
      <select id="mrSeedMode"><option value="none" ${r?.seed_mode === "none" ? "selected" : ""}>不限制</option><option value="fixed" ${r?.seed_mode === "fixed" ? "selected" : ""}>固定分钟</option><option value="random" ${r?.seed_mode === "random" ? "selected" : ""}>随机分钟</option></select>
    </label>
    <div class="grid-3">
      <label class="field"><span class="field-lbl">固定分</span><input type="number" id="mrSeedFixed" value="${r?.seed_fixed_minutes ?? 0}" /></label>
      <label class="field"><span class="field-lbl">随机最小</span><input type="number" id="mrSeedMin" value="${r?.seed_random_min ?? 1}" /></label>
      <label class="field"><span class="field-lbl">随机最大</span><input type="number" id="mrSeedMax" value="${r?.seed_random_max ?? 30}" /></label>
    </div>
    <div class="grid-2">
      <label class="field"><span class="field-lbl">完成后移动（小时）</span><input type="number" step="0.5" id="mrMoveH" value="${r?.move_after_hours ?? 0}" /></label>
      <label class="field"><span class="field-lbl">目标目录</span><input id="mrMoveDir" value="${esc(r?.move_target_dir || "")}" /></label>
    </div>
    <button class="btn btn-primary" onclick="saveQbRule(${ruleId ?? "null"})">保存</button>
  `);
  loadQbRuleCategories();
}

async function loadQbRuleCategories() {
  const cname = document.getElementById("mrClient")?.value || "";
  const sel = document.getElementById("mrCatSel");
  if (!sel || !cname) return;
  try {
    const r = await api(`/api/downloader/clients/${encodeURIComponent(cname)}/categories`);
    const cats = r.categories || [];
    sel.innerHTML = `<option value="">已有分类</option>` + cats.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  } catch {
    sel.innerHTML = `<option value="">已有分类</option>`;
  }
}

async function openCd2ConfigDrawer() {
  const st = await api("/api/library/settings");
  const cd2 = st.clouddrive2 || {};
  openDrawer("CloudDrive2 连接设置", `
    <div class="switch-row" style="margin-bottom:10px"><span>启用网盘清理</span>${switchHtml('id="cd2CfgEn"', cd2.enabled)}</div>
    <label class="field"><span class="field-lbl">服务地址</span><input id="cd2CfgUrl" value="${esc(cd2.url || "")}" placeholder="http://127.0.0.1:19798" /></label>
    <label class="field"><span class="field-lbl">API Token (${esc(cd2.api_token_masked || "未配置")})</span><input id="cd2CfgTok" placeholder="${cd2.has_api_token ? "留空不改" : ""}" /></label>
    <div class="switch-row" style="margin-bottom:10px"><span>做种停止后再清理</span>${switchHtml('id="cd2CfgStop"', cd2.require_seeding_stopped !== false)}</div>
    <label class="field"><span class="field-lbl">完成后等待（分钟）</span><input type="number" id="cd2CfgWait" value="${cd2.min_completed_minutes ?? 1}" /></label>
    <div class="row" style="gap:8px">
      <button class="btn" onclick="testCd2InDrawer()">测试</button>
      <button class="btn btn-primary" onclick="saveCd2ConfigDrawer()">保存</button>
    </div>
  `);
}

async function testCd2InDrawer() {
  const r = await api("/api/library/test-cd2", {
    method: "POST",
    body: JSON.stringify({
      url: (document.getElementById("cd2CfgUrl")?.value || "").trim(),
      api_token: (document.getElementById("cd2CfgTok")?.value || "").trim(),
    }),
  });
  toast(r.ok ? `${r.message} (${r.latency_ms}ms)` : r.message);
}

async function saveCd2ConfigDrawer() {
  const rawWait = document.getElementById("cd2CfgWait").value;
  const cd2 = {
    enabled: document.getElementById("cd2CfgEn").checked,
    url: document.getElementById("cd2CfgUrl").value.trim(),
    require_seeding_stopped: document.getElementById("cd2CfgStop").checked,
    min_completed_minutes: Math.max(0, Number(rawWait === "" ? 1 : rawWait)),
  };
  const tok = document.getElementById("cd2CfgTok").value.trim();
  if (tok) cd2.api_token = tok;
  await api("/api/library/settings", { method: "PUT", body: JSON.stringify({ clouddrive2: cd2 }) });
  closeDrawer();
  toast("CloudDrive2 设置已保存");
  renderDownloaderView();
}
async function saveQbRule(ruleId) {
  const payload = {
    client_name: document.getElementById("mrClient").value,
    category: document.getElementById("mrCat").value.trim(),
    delay_start_hours: Number(document.getElementById("mrDelay").value || 0),
    seed_mode: document.getElementById("mrSeedMode").value,
    seed_fixed_minutes: Number(document.getElementById("mrSeedFixed").value || 0),
    seed_random_min: Number(document.getElementById("mrSeedMin").value || 1),
    seed_random_max: Number(document.getElementById("mrSeedMax").value || 30),
    move_after_hours: Number(document.getElementById("mrMoveH").value || 0),
    move_target_dir: document.getElementById("mrMoveDir").value.trim(),
    enabled: true,
  };
  if (ruleId) await api(`/api/downloader/rules/${ruleId}`, { method: "PATCH", body: JSON.stringify(payload) });
  else await api("/api/downloader/rules", { method: "POST", body: JSON.stringify(payload) });
  closeDrawer();
  renderDownloaderView();
}
async function delQbRule(id) { await api(`/api/downloader/rules/${id}`, { method: "DELETE" }); renderDownloaderView(); }

function collectTmdbScanDirs() {
  const dirs = [];
  const seen = new Set();
  const addOne = (raw) => {
    const clean = String(raw || "").trim().replace(/\/+$/, "");
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      dirs.push(clean);
    }
  };
  (Array.isArray(window._trScanDirs) ? window._trScanDirs : []).forEach(addOne);
  const manualRaw = (document.getElementById("trDirInput")?.value || "").trim();
  if (manualRaw) manualRaw.split(/[,，]/).forEach(addOne);
  const selRaw = (document.getElementById("trDirSelect")?.value || "").trim();
  if (selRaw) addOne(selRaw);
  return dirs;
}

async function addTmdbScanDir() {
  const manualVal = (document.getElementById("trDirInput")?.value || "").trim();
  const selectVal = (document.getElementById("trDirSelect")?.value || "").trim();
  if (!manualVal && !selectVal) return toast("请选择或输入目录");
  window._trScanDirs = collectTmdbScanDirs();
  await saveTmdbRenameCfg("已添加扫描目录");
  renderDownloaderView();
}

async function removeTmdbScanDir(dir) {
  window._trScanDirs = (Array.isArray(window._trScanDirs) ? window._trScanDirs : []).filter((d) => d !== dir);
  const inp = document.getElementById("trDirInput");
  if (inp) inp.value = "";
  const sel = document.getElementById("trDirSelect");
  if (sel) sel.value = "";
  await saveTmdbRenameCfg("已移除扫描目录");
  renderDownloaderView();
}

async function saveTmdbRenameCfg(customToast) {
  const prevLen = (Array.isArray(window._trScanDirs) ? window._trScanDirs : []).length;
  const dirs = collectTmdbScanDirs();
  window._trScanDirs = dirs;
  const style = document.querySelector("#trStyleSeg .seg-btn.active")?.dataset.st || "replace_group";
  await api("/api/downloader/tmdb-rename", {
    method: "PUT",
    body: JSON.stringify({
      enabled: document.getElementById("trEnabled").checked,
      block_unidentified_start: document.getElementById("trBlockUnident").checked,
      rename_folder: document.getElementById("trFolder").checked,
      rename_files: document.getElementById("trFiles").checked,
      use_qb_api_first: document.getElementById("trQbFirst").checked,
      tag_style: style,
      scan_dirs: dirs,
    }),
  });
  toast(typeof customToast === "string" ? customToast : "TMDB 编号设置已保存");
  if (typeof customToast !== "string" && dirs.length !== prevLen) {
    renderDownloaderView();
  }
}

async function previewTmdbTagList() {
  const ops = await api("/api/downloader/tmdb-rename/preview");
  document.getElementById("tmdbTestOut").innerHTML = ops.length
    ? ops.map((o) => `<div>${esc(o.title)} [tmdb=${o.tmdb_id}]：${esc(o.old_path)} → ${esc(o.new_path)}</div>`).join("")
    : "扫描目录暂无待编号项目";
}

function openRenameRuleDrawer(ruleId) {
  const r = ruleId ? _cachedRenameRules.find((x) => x.id === ruleId) : null;
  const ss = r?.source_season ?? 4, ts = r?.target_season ?? 1, off = r?.episode_offset ?? 0, pad = r?.episode_pad_width ?? 3;
  const srcCode = r ? `S${String(ss).padStart(2, "0")}E01` : "S04E01";
  const dstCode = r ? `S${String(ts).padStart(2, "0")}E${String(1 + off).padStart(pad, "0")}` : "S01E186";
  const mode = r?.mode || "offset";
  openDrawer(r ? "编辑重命名规则" : "新增重命名规则", `
    <label class="field"><span class="field-lbl">名称</span><input id="rnName" value="${esc(r?.name || "")}" /></label>
    <label class="field"><span class="field-lbl">扫描目录</span><input id="rnDir" value="${esc(r?.scan_dir || "")}" placeholder="/downloads" /></label>
    <label class="field"><span class="field-lbl">匹配关键字</span><input id="rnPat" value="${esc(r?.match_pattern || "")}" /></label>
    <label class="field"><span class="field-lbl">模式</span><select id="rnMode" onchange="toggleRenameModeFields()"><option value="offset" ${mode !== "replace" ? "selected" : ""}>季集自动偏移</option><option value="replace" ${mode === "replace" ? "selected" : ""}>文本/正则替换</option></select></label>
    <div id="rnOffsetBox" class="${mode === "replace" ? "hidden" : ""}">
      <div class="grid-3">
        <label class="field"><span class="field-lbl">原始起始季集</span><input id="rnSrcCode" value="${esc(srcCode)}" oninput="updateOffsetCalcPreview()" /></label>
        <label class="field"><span class="field-lbl">目标起始季集</span><input id="rnDstCode" value="${esc(dstCode)}" oninput="updateOffsetCalcPreview()" /></label>
        <label class="field"><span class="field-lbl">源集上限</span><input type="number" min="0" id="rnMaxEp" value="${r?.max_source_ep ?? 0}" placeholder="0 不限" /></label>
      </div>
      <div id="rnOffsetPreview" class="mono muted" style="font-size:12px;margin-bottom:10px"></div>
      <div class="grid-2">
        <label class="field"><span class="field-lbl">原年份</span><input id="rnSY" value="${esc(r?.source_year || "")}" /></label>
        <label class="field"><span class="field-lbl">目标年份</span><input id="rnTY" value="${esc(r?.target_year || "")}" /></label>
      </div>
    </div>
    <div id="rnReplaceBox" class="${mode === "replace" ? "" : "hidden"}">
      <div class="grid-2">
        <label class="field"><span class="field-lbl">查找文本</span><input id="rnFind" value="${esc(r?.replace_find || "")}" /></label>
        <label class="field"><span class="field-lbl">替换为</span><input id="rnRep" value="${esc(r?.replace_with || "")}" /></label>
      </div>
    </div>
    <button class="btn btn-primary" onclick="saveRenameRule(${ruleId ?? "null"})">保存</button>
  `);
  updateOffsetCalcPreview();
}
function toggleRenameModeFields() {
  const m = document.getElementById("rnMode").value;
  document.getElementById("rnOffsetBox").classList.toggle("hidden", m === "replace");
  document.getElementById("rnReplaceBox").classList.toggle("hidden", m !== "replace");
}
function updateOffsetCalcPreview() {
  const el = document.getElementById("rnOffsetPreview");
  if (!el) return;
  const reSe = /^\s*S(\d{1,2})E(\d{1,4})\s*$/i;
  const m1 = reSe.exec(document.getElementById("rnSrcCode").value || "");
  const m2 = reSe.exec(document.getElementById("rnDstCode").value || "");
  if (!m1 || !m2) { el.textContent = "输入格式如 S04E01 与 S01E186"; return; }
  const s1 = Number(m1[1]), e1 = Number(m1[2]), s2 = Number(m2[1]), e2 = Number(m2[2]);
  const off = e2 - e1, pad = Math.max(2, m2[2].length);
  el.textContent = `自动计算：S${String(s1).padStart(2, "0")}→S${String(s2).padStart(2, "0")}，集数 ${off >= 0 ? "+" + off : off}（${pad} 位） · 示例 S${String(s1).padStart(2, "0")}E23 → S${String(s2).padStart(2, "0")}E${String(23 + off).padStart(pad, "0")}`;
}
async function saveRenameRule(ruleId) {
  const mode = document.getElementById("rnMode").value;
  const payload = {
    name: document.getElementById("rnName").value.trim(),
    scan_dir: document.getElementById("rnDir").value.trim(),
    match_pattern: document.getElementById("rnPat").value.trim(),
    mode,
    source_code: mode === "offset" ? document.getElementById("rnSrcCode").value.trim() : null,
    target_code: mode === "offset" ? document.getElementById("rnDstCode").value.trim() : null,
    max_source_ep: mode === "offset" ? Math.max(0, Number(document.getElementById("rnMaxEp")?.value || 0)) : 0,
    source_year: document.getElementById("rnSY")?.value.trim() || "",
    target_year: document.getElementById("rnTY")?.value.trim() || "",
    replace_find: document.getElementById("rnFind")?.value || "",
    replace_with: document.getElementById("rnRep")?.value || "",
    enabled: true,
  };
  if (ruleId) await api(`/api/downloader/rename-rules/${ruleId}`, { method: "PATCH", body: JSON.stringify(payload) });
  else await api("/api/downloader/rename-rules", { method: "POST", body: JSON.stringify(payload) });
  closeDrawer();
  renderDownloaderView();
}
async function deleteRenameRule(id) { await api(`/api/downloader/rename-rules/${id}`, { method: "DELETE" }); renderDownloaderView(); }
async function previewRenameRule(id) {
  const ops = await api(`/api/downloader/rename-rules/${id}/preview`);
  const wrap = document.getElementById("renamePreviewWrap");
  wrap.classList.remove("hidden");
  wrap.innerHTML = ops.length ? ops.map((o) => `<div class="mono" style="margin-bottom:4px">${esc(o.old_path)} → ${esc(o.new_path)}</div>`).join("") : `<span class="muted">无匹配文件</span>`;
}
async function runAllRenamers() {
  const r = await api("/api/downloader/rename-run", { method: "POST" });
  toast(`${r.dry_run ? "观察模式" : "已重命名"}：匹配 ${r.matched}，执行 ${r.executed}`);
}
async function delTmdbMapping(id) { await api(`/api/downloader/tmdb-mappings/${id}`, { method: "DELETE" }); renderDownloaderView(); }

/* ==================== 4. 媒体库管理 ==================== */
async function renderLibraryView() {
  if (libSubTab !== "gaps" && libSubTab !== "conn") libSubTab = "gaps";
  const subSeg = `
    <div class="seg" style="margin-bottom:14px">
      <button class="seg-btn ${libSubTab === "gaps" ? "active" : ""}" onclick="setLibSub('gaps')">缺集核对</button>
      <button class="seg-btn ${libSubTab === "conn" ? "active" : ""}" onclick="setLibSub('conn')">连接与代理</button>
    </div>
  `;

  if (libSubTab === "gaps") {
    document.getElementById("topbarActions").innerHTML = `<div class="row"><button class="btn" onclick="syncEmbyLib()">同步 Emby</button><button class="btn btn-primary" onclick="scanTmdbGaps(false)">扫描缺集</button><button class="btn" onclick="scanTmdbGaps(true)">全量重扫</button></div>`;
    document.getElementById("viewContent").innerHTML = `
      ${subSeg}
      <div id="gapProgressBarWrap" class="panel hidden" style="padding:10px 14px">
        <div class="row" style="justify-content:space-between;margin-bottom:6px"><span id="gapProgressTxt"></span><span id="gapProgressPct" class="mono muted"></span></div>
        <div class="prog"><span id="gapProgressFill" style="width:0%"></span></div>
      </div>
      <div class="panel">
        <div class="toolbar">
          <div id="gapLibPills" class="pill-group"></div>
          <div class="row">
            <span class="pill active" id="gapOnlyMissingPill" onclick="toggleGapFlag('gapOnlyMissingPill')">仅缺集</span>
            <span class="pill" id="gapOnlyRssPill" onclick="toggleGapFlag('gapOnlyRssPill')">RSS 有源</span>
            <span class="pill" id="gapShowIgnoredPill" onclick="toggleGapFlag('gapShowIgnoredPill')">已忽略</span>
            <input id="gapSearchInput" placeholder="搜索剧名 / TMDB..." style="width:170px" oninput="refreshGapsTable()" />
          </div>
        </div>
        <div id="gapSummaryStrip" style="padding:9px 14px;border-bottom:1px solid var(--border)" class="row"></div>
        <div id="gapTableWrap" class="table-wrap"></div>
      </div>
    `;
    await refreshGapsTable();
    return;
  }

  const [st, ov] = await Promise.all([api("/api/library/settings"), api("/api/library/overview")]);
  updateModePill(ov.mode);
  document.getElementById("topbarActions").innerHTML = `<div class="row"><a class="btn" href="/api/library/backup/db" download="media_hub.db">备份数据库</a><button class="btn btn-primary" onclick="saveLibSettings()">保存设置</button></div>`;
  const jobRows = (ov.jobs || []).map((j) => {
    const cls = j.last_status === "ok" ? "tag-ok" : j.last_status === "error" ? "tag-err" : j.last_status === "warn" ? "tag-warn" : "";
    const errLine = j.last_error ? `<div class="muted" style="font-size:11px;margin-top:2px;max-width:340px;word-break:break-all">${esc(j.last_error)}</div>` : "";
    const opHtml = j.manual_triggerable === false
      ? `<span class="muted">定时</span>`
      : `<button class="btn btn-xs" data-job="${esc(j.name)}" onclick="runLibJob(this.dataset.job)">执行</button>`;
    return `
      <tr>
        <td>${esc(JOB_NAMES[j.name] || j.name)}</td>
        <td class="nowrap">${j.interval_seconds} 秒</td>
        <td><span class="tag ${cls}">${j.running ? "运行中" : esc(j.last_status || "等待")}</span>${errLine}</td>
        <td class="mono muted nowrap" title="${esc(j.last_run_at || "")}">${esc(fmtLocalTime(j.last_run_at, "未运行"))}</td>
        <td class="mono muted nowrap" title="${esc(j.last_success_at || "")}">${esc(fmtLocalTime(j.last_success_at, "-"))}</td>
        <td class="nowrap">${opHtml}</td>
      </tr>
    `;
  }).join("");

  document.getElementById("viewContent").innerHTML = `
    ${subSeg}
    <div class="cols-2">
      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">全局代理与 TMDB</h3><button class="btn btn-xs" onclick="testLibConn('tmdb')">测试 TMDB</button></div>
        <div class="panel-body">
          <label class="field"><span class="field-lbl">全局代理</span><input id="cProxyUrl" value="${esc(st.proxy.url || "")}" placeholder="http://127.0.0.1:7890" /></label>
          <label class="field"><span class="field-lbl">TMDB API Key (${esc(st.tmdb.api_key_masked || "未配置")})</span><input id="cTmdbKey" placeholder="${st.tmdb.has_api_key ? "留空不改" : ""}" /></label>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h3 class="panel-title">Emby 服务</h3><button class="btn btn-xs" onclick="testLibConn('emby')">测试 Emby</button></div>
        <div class="panel-body">
          <label class="field"><span class="field-lbl">Emby 地址</span><input id="cEmbyUrl" value="${esc(st.emby.url || "")}" placeholder="http://127.0.0.1:8096" /></label>
          <label class="field"><span class="field-lbl">Emby API Key (${esc(st.emby.api_key_masked || "未配置")})</span><input id="cEmbyKey" placeholder="${st.emby.has_api_key ? "留空不改" : ""}" /></label>
          <label class="field"><span class="field-lbl">同步间隔（分钟，最小 5）</span><input type="number" min="5" id="cEmbyInt" value="${Number(st.emby.sync_interval_minutes || 15)}" /></label>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head"><h3 class="panel-title">后台调度</h3></div>
      <div class="table-wrap"><table><thead><tr><th>任务</th><th class="nowrap">周期</th><th class="nowrap">状态</th><th class="nowrap">上次检查</th><th class="nowrap">上次成功</th><th class="nowrap">操作</th></tr></thead><tbody>${jobRows}</tbody></table></div>
    </div>
  `;
}

function setLibSub(t) { libSubTab = t; renderLibraryView(); }

async function refreshGapsTable() {
  const libs = [..._gapLibs].join(",");
  const onlyMissing = document.getElementById("gapOnlyMissingPill")?.classList.contains("active") ?? true;
  const onlyRss = document.getElementById("gapOnlyRssPill")?.classList.contains("active") ?? false;
  const includeIgnored = document.getElementById("gapShowIgnoredPill")?.classList.contains("active") ?? false;
  const search = document.getElementById("gapSearchInput")?.value || "";
  const q = new URLSearchParams({
    library_codes: libs,
    only_missing: String(onlyMissing),
    only_in_rss: String(onlyRss),
    include_ignored: String(includeIgnored),
    search,
    limit: String(GAP_PAGE_SIZE),
    offset: String(gapOffset),
  });
  const data = await api(`/api/library/gaps/report?${q.toString()}`);

  document.getElementById("gapLibPills").innerHTML = (data.libraries || []).map((l) =>
    `<span class="pill ${_gapLibs.has(l.library_code) ? "active" : ""}" data-lib="${esc(l.library_code)}" onclick="toggleGapLib(this.dataset.lib)">${esc(l.library_name || l.library_code)} · ${l.series_count ?? 0}</span>`
  ).join("");
  const s = data.summary;
  const ignPill = document.getElementById("gapShowIgnoredPill");
  if (ignPill) ignPill.textContent = `已忽略 (${s.ignored_count || 0})`;
  syncGapProgressBar(data.scan_progress);

  if (_gapLibs.size === 0) {
    document.getElementById("gapSummaryStrip").innerHTML = `<span class="muted">未选择媒体库</span>`;
    document.getElementById("gapTableWrap").innerHTML = `<div class="empty">请选择上方媒体库</div>`;
    return;
  }

  const compTag = s.completed_shows > 0 ? `<span class="tag tag-ok">完结免扫 ${s.completed_shows} 部</span>` : "";
  document.getElementById("gapSummaryStrip").innerHTML = `<span class="tag">已查 TMDB ${s.synced_shows} / ${s.total_shows}</span>${compTag}<span class="tag tag-warn">缺集 ${s.shows_with_gaps} 部 · 共 ${s.total_missing_eps} 集</span><span class="tag tag-ok">RSS 可补 ${s.rss_available_shows} 部</span>`;

  const rows = (data.items || []).map((it) => {
    const pct = it.tmdb_synced && it.aired_count > 0 ? Math.min(100, Math.round((it.emby_count / it.aired_count) * 100)) : 0;
    const rssHtml = (it.rss_matches || []).slice(0, 3).map((m) => `
      <div class="row" style="gap:6px;margin-bottom:3px"><span class="tag tag-ok">${esc(m.code)}</span><span class="muted">${esc(m.label)} · ${esc(m.feed_name)}</span><button class="btn btn-xs" data-guid="${esc(m.guid_key)}" onclick="downloadSingleRelease(this.dataset.guid)">补下</button></div>
    `).join("") || `<span class="muted">-</span>`;
    const searchBtn = !it.is_ignored && it.missing_count > 0 && it.tmdb_id
      ? `<button class="btn btn-xs" data-tid="${it.tmdb_id}" data-title="${esc(it.title)}" onclick="searchGapViaRssBtn(this)">补搜</button>`
      : "";
    const opBtn = it.is_ignored
      ? `<button class="btn btn-xs" onclick="unignoreGap(${it.ignore_id})">恢复</button>`
      : `<div class="row-nowrap">${searchBtn}<button class="btn btn-xs" data-show="${esc(it.show_key)}" data-tid="${it.tmdb_id ?? ""}" data-sid="${esc(it.emby_series_id)}" data-title="${esc(it.title)}" onclick="ignoreGapBtn(this)">忽略</button></div>`;
    return `<tr>
      <td><strong>${esc(it.title)}</strong>${it.tmdb_id ? `<div class="mono muted" style="font-size:11px">tmdb=${it.tmdb_id}</div>` : ""}</td>
      <td>${esc((it.library_names || []).join(", "))}</td>
      <td style="min-width:110px"><div class="mono" style="font-size:12px;margin-bottom:4px">${it.emby_count} / ${it.tmdb_synced ? it.aired_count : "未查"}</div><div class="prog ${pct >= 100 ? "prog-ok" : "prog-warn"}"><span style="width:${pct}%"></span></div></td>
      <td>${it.missing_count ? `<span class="tag tag-warn">缺 ${it.missing_count}</span> <span class="mono">${esc(it.missing_summary)}</span>` : '<span class="tag tag-ok">完整</span>'}</td>
      <td>${rssHtml}</td>
      <td class="nowrap">${opBtn}</td>
    </tr>`;
  }).join("") || `<tr><td colspan="6" class="empty">暂无缺集记录</td></tr>`;
  const totalItems = Number(data.total_items ?? (data.items || []).length);
  const gapPager = totalItems > GAP_PAGE_SIZE ? `
    <div class="row" style="justify-content:space-between;padding:10px 14px;border-top:1px solid var(--border)">
      <span class="muted" style="font-size:12px">显示 ${gapOffset + 1}-${gapOffset + (data.items || []).length} / 共 ${totalItems} 部</span>
      <div class="row" style="gap:6px">
        <button class="btn btn-xs" ${gapOffset <= 0 ? "disabled" : ""} onclick="pageGaps(-1)">上一页</button>
        <button class="btn btn-xs" ${!data.has_more ? "disabled" : ""} onclick="pageGaps(1)">下一页</button>
      </div>
    </div>
  ` : "";
  document.getElementById("gapTableWrap").innerHTML = `<table><thead><tr><th>剧名</th><th>媒体库</th><th>入库进度</th><th>缺失集数</th><th>RSS 补全</th><th class="nowrap">操作</th></tr></thead><tbody>${rows}</tbody></table>${gapPager}`;
}

function pageGaps(dir) { gapOffset = Math.max(0, gapOffset + dir * GAP_PAGE_SIZE); refreshGapsTable(); }
function toggleGapFlag(id) { document.getElementById(id).classList.toggle("active"); gapOffset = 0; refreshGapsTable(); }
async function toggleGapLib(code) {
  gapOffset = 0;
  if (_gapLibs.has(code)) _gapLibs.delete(code);
  else _gapLibs.add(code);
  try {
    await api("/api/library/gaps/config", { method: "PUT", body: JSON.stringify({ libraries: [..._gapLibs] }) });
  } catch {
    /* ignore */
  }
  refreshGapsTable();
}
function ignoreGapBtn(btn) {
  const tid = btn.dataset.tid ? Number(btn.dataset.tid) : null;
  ignoreGap(btn.dataset.show, tid, btn.dataset.sid, btn.dataset.title);
}
async function searchGapViaRssBtn(btn) {
  const tmdbId = Number(btn.dataset.tid);
  const title = btn.dataset.title || "";
  if (!tmdbId) return;
  toast("RSS 补搜中...");
  const r = await api("/api/library/gaps/search-rss", { method: "POST", body: JSON.stringify({ tmdb_id: tmdbId, title }) });
  if (r.skipped_cooldown) toast("24h 冷却中");
  else toast(`已检索 ${r.searched_feeds} 源 · 新增 ${r.fetched} 条`);
  refreshGapsTable();
}
async function ignoreGap(showKey, tmdbId, embySeriesId, title) {
  await api("/api/library/gaps/ignore", { method: "POST", body: JSON.stringify({ show_key: showKey, tmdb_id: tmdbId, emby_series_id: embySeriesId, title }) });
  toast("已忽略");
  refreshGapsTable();
}
async function unignoreGap(id) { await api(`/api/library/gaps/ignore/${id}`, { method: "DELETE" }); refreshGapsTable(); }
async function syncEmbyLib() { toast("同步中..."); const r = await api("/api/library/gaps/sync-emby", { method: "POST" }); toast(`已同步 ${r.series_count} 部 · ${r.episode_count} 集`); refreshGapsTable(); }
async function scanTmdbGaps(force) {
  if (_gapLibs.size === 0) return toast("请先选择媒体库");
  await api("/api/library/gaps/config", { method: "PUT", body: JSON.stringify({ libraries: [..._gapLibs] }) });
  const r = await api("/api/library/gaps/scan-tmdb", { method: "POST", body: JSON.stringify({ library_codes: [..._gapLibs], force_refresh: force }) });
  syncGapProgressBar(r.scan_progress);
}
function syncGapProgressBar(prog) {
  const wrap = document.getElementById("gapProgressBarWrap");
  if (!wrap || !prog) return;
  if (prog.running) {
    wrap.classList.remove("hidden");
    document.getElementById("gapProgressTxt").textContent = `扫描：${prog.current || "准备中"}`;
    document.getElementById("gapProgressPct").textContent = `${prog.done} / ${prog.total}${prog.skipped_completed ? ` · 免扫 ${prog.skipped_completed}` : ""}`;
    document.getElementById("gapProgressFill").style.width = `${prog.total > 0 ? Math.round((prog.done / prog.total) * 100) : 0}%`;
    if (!_gapPollTimer) {
      _gapPollTimer = setInterval(async () => {
        if (currentView !== "library" || libSubTab !== "gaps") { clearInterval(_gapPollTimer); _gapPollTimer = null; return; }
        try {
          const p = await api("/api/library/gaps/scan-progress");
          syncGapProgressBar(p);
          if (!p.running) {
            clearInterval(_gapPollTimer);
            _gapPollTimer = null;
            if (p.status === "error") toast(`扫描失败：${p.error || "未知错误"}`);
            else if (p.status === "skipped") toast(p.error || "未执行扫描");
            else if (p.status === "partial") toast(`扫描部分完成 · 核对 ${p.synced || 0} 部 · 失败 ${p.errors || 0} 部`);
            else toast(`扫描完成 · 核对 ${p.synced || 0} 部${p.skipped_completed ? ` · 免扫 ${p.skipped_completed} 部` : ""}`);
            refreshGapsTable();
          }
        } catch (err) {
          clearInterval(_gapPollTimer);
          _gapPollTimer = null;
          toast(`扫描进度查询失败：${err.message}`);
        }
      }, 1800);
    }
  } else if (prog.status === "error" || prog.status === "partial" || prog.status === "skipped") {
    wrap.classList.remove("hidden");
    document.getElementById("gapProgressTxt").textContent = prog.error || (prog.status === "error" ? "扫描失败" : "扫描未完全成功");
    document.getElementById("gapProgressPct").textContent = prog.status === "partial" ? `成功 ${prog.synced || 0} · 失败 ${prog.errors || 0}` : "";
    document.getElementById("gapProgressFill").style.width = prog.status === "partial" ? "100%" : "0%";
  } else wrap.classList.add("hidden");
}

async function saveLibSettings() {
  const body = {
    proxy: { url: document.getElementById("cProxyUrl").value.trim() },
    tmdb: {},
    emby: {
      url: document.getElementById("cEmbyUrl").value.trim(),
      sync_interval_minutes: Math.max(5, Number(document.getElementById("cEmbyInt")?.value || 15)),
    },
  };
  const tk = document.getElementById("cTmdbKey").value.trim(); if (tk) body.tmdb.api_key = tk;
  const ek = document.getElementById("cEmbyKey").value.trim(); if (ek) body.emby.api_key = ek;
  await api("/api/library/settings", { method: "PUT", body: JSON.stringify(body) });
  toast("设置已保存");
  renderLibraryView();
}

async function testLibConn(kind) {
  let payload = {};
  if (kind === "tmdb") {
    payload = {
      proxy_url: (document.getElementById("cProxyUrl")?.value || "").trim(),
      api_key: (document.getElementById("cTmdbKey")?.value || "").trim(),
    };
  } else if (kind === "emby") {
    payload = {
      url: (document.getElementById("cEmbyUrl")?.value || "").trim(),
      api_key: (document.getElementById("cEmbyKey")?.value || "").trim(),
    };
  } else if (kind === "cd2") {
    payload = {
      url: (document.getElementById("cCd2Url")?.value || "").trim(),
      api_token: (document.getElementById("cCd2Tok")?.value || "").trim(),
    };
  }
  const r = await api(`/api/library/test-${kind}`, { method: "POST", body: JSON.stringify(payload) });
  toast(r.ok ? `${r.message} (${r.latency_ms}ms)` : r.message);
}
async function runLibJob(name) { await api(`/api/library/trigger/${name}`, { method: "POST" }); toast("执行完成"); renderLibraryView(); }

async function bootApp() {
  const initHash = (location.hash || "").replace(/^#/, "");
  if (VIEW_TITLES[initHash]) currentView = initHash;
  try {
    const auth = await api("/api/auth/status");
    const verEl = document.getElementById("sideVersion");
    if (verEl && auth.version) verEl.textContent = `v${auth.version}`;
    const outBtn = document.getElementById("sideLogoutBtn");
    if (outBtn) outBtn.classList.toggle("hidden", !auth.auth_enabled);
    if (auth.auth_enabled && !auth.authenticated) {
      openLoginOverlay();
      return;
    }
    try {
      const [pol, ov] = await Promise.all([
        api("/api/wall/chase-policy").catch(() => null),
        api("/api/library/overview").catch(() => null),
      ]);
      if (pol) _syncCachedDvDefault(pol);
      updateModePill(ov?.mode || null);
    } catch {
      updateModePill(null);
    }
  } catch {
    updateModePill(null);
  }
  switchView(currentView);
}

bootApp();
