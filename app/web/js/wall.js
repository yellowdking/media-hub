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

