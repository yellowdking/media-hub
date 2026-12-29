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

