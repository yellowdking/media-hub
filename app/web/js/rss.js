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
        <button class="btn" onclick="pollAllFeedsNow()">全部抓取</button>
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
            <button class="btn btn-xs" style="flex:1" onclick="pollOneFeed(${f.id})">抓取</button>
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
  const hq = new URLSearchParams({ limit: "200" });
  if (rssHistFilter !== "all") hq.set("status", rssHistFilter);
  const hist = await api(`/api/rss/rule-history?${hq.toString()}`);
  const stMap = { pushed: ["已推送", "tag-ok"], dry_run: ["观察命中", "tag-warn"], skipped_dup: ["重复跳过", ""], failed: ["失败", "tag-err"] };
  const filterTabs = [
    ["all", "全部"],
    ["failed", "失败"],
  ].map(([k, lbl]) => `<span class="pill ${rssHistFilter === k ? "active" : ""}" onclick="setRssHistFilter('${k}')">${lbl}</span>`).join("");

  const histRows = hist.map((h) => {
    const [stLbl, stCls] = stMap[h.status] || [h.status, ""];
    const rawIso = h.updated_at || h.created_at || "";
    const tStr = fmtLocalTime(rawIso);
    const szTxt = h.enclosure_bytes > 0 ? ` · ${(h.enclosure_bytes / (1024 ** 3)).toFixed(2)}GB` : "";
    const errLine = h.error_msg ? `<div class="muted" style="font-size:11px;margin-top:2px;max-width:440px;white-space:normal">${esc(h.error_msg)}</div>` : "";
    return `<tr>
      <td class="mono muted nowrap" title="${esc(rawIso)}">${esc(tStr)}</td>
      <td class="nowrap"><span class="tag">${esc(h.rule_name || "-")}</span></td>
      <td class="mono" style="max-width:440px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(h.raw_title)}">${esc(h.raw_title)}<span class="muted">${esc(szTxt)}</span>${errLine}</td>
      <td class="nowrap"><span class="tag">${esc(h.qb_client || "-")}</span> ${h.category ? `<span class="tag">${esc(h.category)}</span>` : ""}</td>
      <td class="nowrap"><span class="tag ${stCls}" title="${esc(h.error_msg || "")}">${esc(stLbl)}</span></td>
    </tr>`;
  }).join("") || `<tr><td colspan="5" class="empty">暂无推送记录</td></tr>`;

  document.getElementById("viewContent").innerHTML = `
    ${subSeg}
    <div class="panel">
      <div class="panel-head"><div class="row" style="gap:6px">${filterTabs}</div></div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>时间</th><th>规则</th><th>标题</th><th>目标</th><th>状态</th></tr></thead>
          <tbody>${histRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

function setRssHistFilter(f) { rssHistFilter = f; renderRssView(); }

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

