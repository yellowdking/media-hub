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
      ? `<div class="mono muted" style="font-size:11px;margin:4px 0 8px;word-break:break-all">${esc(it.cloud_path)}</div>`
      : (!it.media_library_dir ? `<div class="muted" style="font-size:11px;margin:4px 0 8px">未配置媒体库目录</div>` : "");
    const errHtml = it.last_error ? `<div class="tag tag-err" style="margin-bottom:8px">${esc(it.last_error)}</div>` : "";
    const primaryLabel = it.last_error ? "重试清理" : "弃剧并删盘";
    return `
      <div class="cand-card">
        <div class="row" style="align-items:flex-start;gap:10px;flex-wrap:nowrap">
          ${it.poster_url ? `<img src="${esc(it.poster_url)}" style="width:46px;height:69px;object-fit:cover;border-radius:6px;flex-shrink:0" />` : ""}
          <div style="min-width:0;flex:1">
            <div class="row" style="justify-content:space-between;gap:6px;margin-bottom:4px">
              <strong>${esc(it.title)}</strong>
              <span class="tag tag-err">${esc(scoreTxt)}</span>
            </div>
            <div class="row" style="gap:6px;margin-bottom:6px">
              <span class="tag mono">tmdb=${it.tmdb_id}</span>
              ${epTag}
            </div>
            ${pathHtml}
            ${errHtml}
            <div class="row" style="gap:6px">
              <button class="btn btn-xs btn-danger" onclick="dropLowRatingItem(${it.id}, true)">${primaryLabel}</button>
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

async function dropLowRatingItem(alertId, deleteCloud) {
  const it = (window._lowRatingCache || []).find((x) => x.id === alertId);
  const title = it?.title || `#${alertId}`;
  let payload;
  if (deleteCloud) {
    const deleteQb = it?.delete_qb_default !== false;
    const parts = [`确认弃剧《${title}》`];
    if (it?.cloud_path) parts.push(`删除网盘目录：${it.cloud_path}`);
    if (deleteQb) parts.push("同时删除 qB 追更任务与文件");
    if (!confirm(parts.join("\n"))) return;
    payload = { delete_cloud: true, delete_qb: deleteQb };
  } else {
    if (!confirm(`确认取消《${title}》追更？`)) return;
    payload = { delete_cloud: false, delete_qb: false };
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

