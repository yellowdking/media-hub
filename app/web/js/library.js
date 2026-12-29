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
          <label class="field"><span class="field-lbl">同步间隔（分钟）</span><input type="number" min="5" id="cEmbyInt" value="${Number(st.emby.sync_interval_minutes || 15)}" /></label>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head"><h3 class="panel-title">后台调度</h3></div>
      <div class="table-wrap"><table><thead><tr><th>任务</th><th class="nowrap">周期</th><th class="nowrap">状态</th><th class="nowrap">上次运行</th><th class="nowrap">操作</th></tr></thead><tbody>${jobRows}</tbody></table></div>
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
  const q = new URLSearchParams({ library_codes: libs, only_missing: String(onlyMissing), only_in_rss: String(onlyRss), include_ignored: String(includeIgnored), search });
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
  document.getElementById("gapTableWrap").innerHTML = `<table><thead><tr><th>剧名</th><th>媒体库</th><th>入库进度</th><th>缺失集数</th><th>RSS 补全</th><th class="nowrap">操作</th></tr></thead><tbody>${rows}</tbody></table>`;
}

function toggleGapFlag(id) { document.getElementById(id).classList.toggle("active"); refreshGapsTable(); }
async function toggleGapLib(code) {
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
