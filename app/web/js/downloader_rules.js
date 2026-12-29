/* ==================== 3. 下载器管理 ==================== */
function _renderDlRulesTab(clients, targets, rules, delRules) {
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
  return `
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
}

function _renderDlTorrentsTab(clients, torrents) {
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
  return `${errBanner}<div class="panel"><div class="table-wrap"><table><thead><tr><th>客户端</th><th>分类</th><th>名称</th><th>大小</th><th>进度 / 状态</th><th>做种计时</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
}

function _renderDlRenamerTab(renameRules, tmdbRen) {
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

  return `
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
}

function _renderDlCd2Tab(clients, cd2Status) {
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
  return `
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
  if (dlSubTab === "rules") body = _renderDlRulesTab(clients, targets, rules, delRules);
  else if (dlSubTab === "torrents") body = _renderDlTorrentsTab(clients, torrents);
  else if (dlSubTab === "renamer") body = _renderDlRenamerTab(renameRules, tmdbRen);
  else body = _renderDlCd2Tab(clients, cd2Status);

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
