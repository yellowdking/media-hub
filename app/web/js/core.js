let currentView = "home";
let wallCat = "all"; // all | tv | anime | variety | doc | movie
let wallSearch = "";

let followState = "active"; // active | completed
let followCat = "all";
let followSearch = "";

let rssSubTab = "feeds"; // feeds | rules | history
let rssHistFilter = "all"; // all | failed
let dlSubTab = "rules"; // rules | torrents | renamer | cd2
let libSubTab = "gaps"; // gaps | conn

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

