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

