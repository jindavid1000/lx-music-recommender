"use strict";

const SCOPE_LABELS = {
  discover: "发现新歌",
  mixed: "智能混合",
  library: "曲库重温",
};

const state = {
  mode: "personalized",
  scope: "mixed",
  seeds: [],                // [{id, title, singer}]
  lastBackendSeedSig: null,
  mix: null,
  mixStats: null,
  mixOpen: false,
  mixDragging: false,
  recs: [],
  browserItems: [],
  browserOrigin: "all",
  status: null,
  lastEventCount: -1,
  lastCatalogVersion: -1,
  lastQueueVersion: -1,
  lastQueueNoteHtml: "",
  queueSyncing: false,
  queueSyncPending: false,
  npProgress: 0,
  npDuration: 0,
  npPlaying: false,
  npTrackId: null,
  npTitle: "",
  npSinger: "",
  sse: null,
  pollTimer: null,
  player: null,
  playerMode: "lx",
  playerDragging: false,
  volumeDragging: false,
  playerSearchItems: [],
  audioSrcPlayId: "",
  playerHeartbeatBusy: false,
};

const api = async (method, path, body) => {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  if (!res.ok) {
    let msg = text;
    try { msg = JSON.parse(text).error || text; } catch (_e) {}
    throw new Error(msg);
  }
  return JSON.parse(text);
};

const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;" }[c]));

const fmtTime = (sec) => {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
};

function showNote(msg, level = "") {
  const box = document.getElementById("note-box");
  if (!msg) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="note ${level}">${esc(msg)}</div>`;
}

// ---------- Unified View (Mode / Scope / Seeds) ----------
function syncViewButtons() {
  document.getElementById("mode-personalized").classList.toggle("active", state.mode === "personalized");
  document.getElementById("mode-similar").classList.toggle("active", state.mode === "similar");
  for (const k of ["discover", "mixed", "library"]) {
    const el = document.getElementById(`scope-${k}`);
    if (el) el.classList.toggle("active", state.scope === k);
  }
}

function hydrateViewFromAutoDJ(dj) {
  if (!dj) return;
  const prevMode = state.mode;
  if (dj.mode === "personalized" || dj.mode === "similar") {
    state.mode = dj.mode;
  }
  if (dj.scope === "discover" || dj.scope === "mixed" || dj.scope === "library") {
    state.scope = dj.scope;
  }
  let seedsUpdated = false;
  const backendSeeds = Array.isArray(dj.seed_labels) ? dj.seed_labels : [];
  const sig = backendSeeds.map((s) => s.id).join(",");
  if (state.lastBackendSeedSig === null || sig !== state.lastBackendSeedSig) {
    state.lastBackendSeedSig = sig;
    if (backendSeeds.length > 0 || state.mode === "similar" || sig === "") {
      state.seeds = backendSeeds.map((s) => ({ id: s.id, title: s.title, singer: s.singer || "" }));
      seedsUpdated = true;
    }
  }
  if (seedsUpdated || prevMode !== state.mode) {
    renderSeeds();
  }
  syncViewButtons();
}

async function applyUnifiedView(patch, noteMsg = "") {
  try {
    const dj = await api("POST", "/api/autodj", patch);
    if (state.status) state.status.autodj = dj;
    hydrateViewFromAutoDJ(dj);
    renderAutoDJ(dj);
    await syncQueueFromServer(true);
    if (noteMsg) showNote(noteMsg, "ok");
  } catch (e) {
    showNote(e.message, "bad");
  }
}

function setMode(mode) {
  if (mode === "similar") {
    if (!state.seeds.length) {
      showNote("请先选择至少 1 首种子歌（可点顶部正在播放的“找相似”，或在推荐队列/曲库点“+ 种子”）。", "warn");
      return;
    }
    applyUnifiedView({ mode: "similar", seed_ids: state.seeds.map((s) => s.id) });
    return;
  }
  applyUnifiedView({ mode: "personalized" });
}

function setScope(scope) {
  applyUnifiedView({ scope });
}

function renderSeeds() {
  const bar = document.getElementById("seed-bar");
  if (!state.seeds.length) {
    bar.innerHTML = '<span class="muted">未选择种子：点上方“找相似 / + 设为种子”或在下方曲库点选多首歌曲</span>';
    return;
  }
  const chips = state.seeds.map((s, i) =>
    `<span class="seed-chip">${esc(s.title)}${s.singer ? ` - ${esc(s.singer)}` : ""} <button onclick="removeSeedAt(${i})" title="移除">×</button></span>`
  ).join("");
  if (state.mode === "similar") {
    bar.innerHTML =
      '<span class="muted">当前队列种子：</span>' +
      chips +
      ' <button class="sm" onclick="clearSeeds()">清空并回归按偏好</button>';
  } else {
    bar.innerHTML =
      '<span class="muted">待应用种子：</span>' +
      chips +
      ' <button class="sm primary" onclick="applySeedsToQueue()">用这些种子驱动连播队列</button>' +
      ' <button class="sm" onclick="clearSeeds()">清空种子</button>';
  }
}

function applySeedsToQueue() {
  if (!state.seeds.length) return;
  applyUnifiedView(
    { mode: "similar", seed_ids: state.seeds.map((s) => s.id) },
    `推荐连播队列与 Auto-DJ 已同步切换为围绕 ${state.seeds.length} 首种子续播。`
  );
}

function addSeed(id, title, singer, runNow = false) {
  if (!id) return;
  const existed = state.seeds.some((s) => s.id === id);
  if (!existed) {
    state.seeds.push({ id, title: title || id, singer: singer || "" });
    renderSeeds();
  }
  if (runNow) {
    applyUnifiedView({ mode: "similar", seed_ids: state.seeds.map((s) => s.id) });
  } else if (state.mode === "similar" && !existed) {
    applyUnifiedView({ mode: "similar", seed_ids: state.seeds.map((s) => s.id) });
  }
}

function similarFromTrack(id, title, singer) {
  if (!id) return;
  state.seeds = [{ id, title: title || id, singer: singer || "" }];
  renderSeeds();
  applyUnifiedView(
    { mode: "similar", seed_ids: [id] },
    `已切换推荐连播队列与 Auto-DJ 围绕《${title || id}》找相似续播。`
  );
}

function removeSeedAt(idx) {
  if (idx < 0 || idx >= state.seeds.length) return;
  state.seeds.splice(idx, 1);
  renderSeeds();
  if (state.mode === "similar") {
    if (state.seeds.length > 0) {
      applyUnifiedView({ mode: "similar", seed_ids: state.seeds.map((s) => s.id) });
    } else {
      applyUnifiedView({ mode: "personalized", seed_ids: [] });
    }
  }
}

function clearSeeds() {
  state.seeds = [];
  renderSeeds();
  applyUnifiedView({ mode: "personalized", seed_ids: [] });
}

// ---------- Now Playing ----------
function renderNowPlaying(np) {
  const stEl = document.getElementById("np-status");
  const titleEl = document.getElementById("np-title");
  const singerEl = document.getElementById("np-singer");
  const metaEl = document.getElementById("np-meta");

  if (!np || !np.name) {
    state.npPlaying = false;
    state.npTrackId = null;
    state.npTitle = "";
    state.npSinger = "";
    state.npProgress = 0;
    state.npDuration = 0;
    stEl.className = "pill";
    stEl.textContent = "空闲";
    titleEl.textContent = "洛雪当前没有正在播放的歌曲";
    singerEl.textContent = "";
    metaEl.textContent = "在洛雪中播放任意歌曲后，这里会实时同步进度并支持一键找相似 / 反馈。";
    updateProgressBar();
    setNowPlayingButtons(false);
    return;
  }

  state.npTitle = np.name;
  state.npSinger = np.singer || "";
  state.npTrackId = np.track_id || null;
  state.npProgress = Number(np.progress) || 0;
  state.npDuration = Number(np.duration) || 0;
  state.npPlaying = np.status === "playing";

  const statusMap = {
    playing: ["ok", "播放中"],
    paused: ["warn", "已暂停"],
    error: ["bad", "音源错误"],
    stoped: ["", "已停止"],
  };
  const [cls, label] = statusMap[np.status] || ["", np.status || "未知"];
  stEl.className = `pill ${cls}`;
  stEl.textContent = label;
  titleEl.textContent = np.name;
  singerEl.textContent = np.singer ? `— ${np.singer}` : "";
  const bits = [];
  if (np.albumName) bits.push(`专辑：${np.albumName}`);
  if (np.collect) bits.push("♥ 已收藏");
  if (np.mute) bits.push("🔇 静音（不计收听）");
  metaEl.textContent = bits.join(" · ") || "实时同步自洛雪开放 API";
  updateProgressBar();
  setNowPlayingButtons(Boolean(state.npTrackId));
}

function setNowPlayingButtons(enabled) {
  for (const id of ["np-similar-btn", "np-seed-btn", "np-like-btn", "np-dislike-btn"]) {
    document.getElementById(id).disabled = !enabled;
  }
}

function updateProgressBar() {
  const pct = state.npDuration > 0 ? Math.min(100, Math.max(0, (state.npProgress / state.npDuration) * 100)) : 0;
  document.getElementById("np-progress").style.width = `${pct.toFixed(1)}%`;
  document.getElementById("np-time").textContent = `${fmtTime(state.npProgress)} / ${fmtTime(state.npDuration)}`;
}

setInterval(() => {
  if (state.npPlaying && state.npDuration > 0 && state.npProgress < state.npDuration) {
    state.npProgress = Math.min(state.npDuration, state.npProgress + 1);
    updateProgressBar();
  }
}, 1000);

function similarFromNowPlaying() {
  if (!state.npTrackId) return;
  similarFromTrack(state.npTrackId, state.npTitle, state.npSinger);
}

function addNowPlayingSeed() {
  if (!state.npTrackId) return;
  addSeed(state.npTrackId, state.npTitle, state.npSinger, false);
}

async function feedbackNowPlaying(type) {
  if (!state.npTrackId) return;
  try {
    await api("POST", "/api/feedback", { track_id: state.npTrackId, type });
    showNote(`已标记《${state.npTitle}》为${type === "like" ? "喜欢" : "不喜欢（硬排除）"}`, "ok");
    await Promise.all([loadPrefs(), syncQueueFromServer(true)]);
  } catch (e) { showNote(e.message, "bad"); }
}

// ---------- Auto-DJ & Unified Queue Strip ----------
function renderAutoDJ(dj) {
  if (!dj) return;
  const card = document.getElementById("autodj-card");
  const toggleBtn = document.getElementById("autodj-toggle");
  const toggleTxt = document.getElementById("autodj-toggle-text");
  const phaseEl = document.getElementById("autodj-phase");
  const viewPill = document.getElementById("autodj-view-pill");
  const clearSeedsBtn = document.getElementById("autodj-clear-seeds");
  const statsEl = document.getElementById("autodj-stats");
  const nextEl = document.getElementById("autodj-nextup");
  const subEl = document.getElementById("queue-subtitle");

  const on = Boolean(dj.enabled);
  card.classList.toggle("on", on);
  toggleBtn.classList.toggle("on", on);
  toggleTxt.textContent = on ? "自动续播 Auto-DJ：已开启" : "自动续播 Auto-DJ：已关闭";

  const phaseCls = {
    prequeued: "ok",
    standby: "accent",
    recovering: "warn",
    paused: "warn",
    idle_noise: "warn",
    waiting_playback: "",
    off: "",
  }[dj.phase] || "";
  phaseEl.className = `pill ${phaseCls}`;
  phaseEl.textContent = dj.phase_label || (on ? "待命中" : "已关闭");

  const scopeLabel = SCOPE_LABELS[dj.scope] || dj.scope || "智能混合";
  const seeds = dj.seed_labels || [];
  const inSeedMode = dj.mode === "similar" && seeds.length > 0;
  if (inSeedMode) {
    const names = seeds.map((s) => s.title).slice(0, 2).join(" / ") + (seeds.length > 2 ? ` 等${seeds.length}首` : "");
    viewPill.className = "pill purple";
    viewPill.textContent = `统一队列：种子相似（${names}）· ${scopeLabel}`;
    clearSeedsBtn.style.display = "inline-block";
  } else {
    viewPill.className = "pill accent";
    viewPill.textContent = `统一队列：按偏好 · ${scopeLabel}`;
    clearSeedsBtn.style.display = "none";
  }

  if (subEl) {
    subEl.textContent = on
      ? "Auto-DJ 已开启 · 将严格按此列表从第 1 首顺序无感续播（新歌开播即静默预排下一首；可在任意曲目点“设为下一首”或跳过）"
      : "开启上方 Auto-DJ 后，将严格按此列表从第 1 首顺序自动续播（所见即所播）";
  }

  renderRecentArtists(dj);

  const statBits = [];
  if (dj.queued_count) statBits.push(`已预排 ${dj.queued_count} 首`);
  if (dj.takeover_count) statBits.push(`自动接管 ${dj.takeover_count} 次`);
  if (dj.manual_next_takeover_count) statBits.push(`下一首兜底 ${dj.manual_next_takeover_count} 次`);
  if (dj.prequeue_miss_count) statBits.push(`预排未命中 ${dj.prequeue_miss_count} 次`);
  if (dj.same_song_rescued_count) statBits.push(`同歌换源 ${dj.same_song_rescued_count} 次`);
  if (dj.recovered_count) statBits.push(`切歌补推 ${dj.recovered_count} 次`);
  statsEl.textContent = statBits.join(" · ");

  const nxt = dj.next_up;
  if (!nxt) {
    nextEl.innerHTML = `<div class="muted">${esc(dj.last_action || "当前队列暂无候选歌曲，请在下方切换范围或扩展发现池。")}</div>`;
    return;
  }

  const isLib = nxt.playable_sources && nxt.playable_sources.length > 0;
  const originBadge = isLib
    ? `<span class="tag lib">曲库直推 ${esc(nxt.playable_sources.join("/"))}</span>`
    : '<span class="tag discover">发现新歌</span>';
  const pinnedBadge = nxt.pinned ? '<span class="pill purple">📌 已置顶</span>' : "";
  const preqLead = Number(dj.prequeue_on_start_seconds || 0);
  const preqHint = preqLead > 0
    ? `开播稳定 ${Math.round(preqLead)}s 后静默预排`
    : `剩余 ≤ ${Math.round(Number(dj.prequeue_seconds || 35))}s 静默预排`;
  const queueBadge = nxt.prequeued
    ? '<span class="pill ok">✓ 已预排进洛雪</span>'
    : (on
      ? `<span class="pill accent">⏭ 即将自动续播（${preqHint}）</span>`
      : '<span class="pill">队列第 1 首（开启后自动续播）</span>');
  const reasons = (nxt.reasons || []).join("；");
  const alertHtml = dj.source_alert
    ? `<div class="nextup-reasons" style="color:var(--warn)">⚠ ${esc(dj.source_alert)}</div>`
    : "";
  nextEl.innerHTML = `
    <div class="nextup-info">
      <div class="nextup-row">
        <span class="nextup-label">队列第 1 首</span>
        <span class="nextup-title">${esc(nxt.title)}</span>
        <span class="nextup-singer">— ${esc(nxt.singer)}</span>
        ${originBadge}
        ${pinnedBadge}
        ${queueBadge}
      </div>
      <div class="nextup-reasons">
        ${reasons ? `推荐理由：${esc(reasons)}` : "与下方「推荐连播队列」第 1 首完全一致"}
        ${dj.last_action ? ` · <span>${esc(dj.last_action)}</span>` : ""}
      </div>
      ${alertHtml}
    </div>
    <div class="nextup-ops">
      <button class="sm" onclick="autodjAction('reroll')" title="跳过当前队首并顺延到队列下一首">跳过 / 换一首</button>
      <button class="sm primary" onclick="autodjAction('play_now')" title="立即在洛雪切到这首歌并前进队列">▶ 立即播放</button>
      <button class="sm danger" onclick="autodjAction('dislike')" title="标记不想听（硬排除），移出队列并顺延下一首">✕ 不想听</button>
    </div>
  `;
}

function renderRecentArtists(dj) {
  const el = document.getElementById("autodj-artists");
  if (!el) return;
  const recent = Array.isArray(dj.recent_artists) ? dj.recent_artists : [];
  if (!recent.length) {
    el.innerHTML = '<span class="muted">最近已播歌手：暂无播放 / 预排记录（听几首后这里会显示同歌手滚动窗口）</span>';
    return;
  }
  const win = dj.artist_window || {};
  const capped = new Set(win.capped || []);
  const cooling = new Set(win.cooldown || []);
  const chips = recent.map((a) => {
    const names = Array.isArray(a.artists) && a.artists.length ? a.artists : [a.artist];
    const isCapped = names.some((n) => capped.has(n));
    const isCooling = !isCapped && names.some((n) => cooling.has(n));
    const cls = isCapped ? "capped" : (isCooling ? "cooling" : "");
    const title = isCapped
      ? "滚动窗口内已达到同歌手上限，暂不进入推荐连播队列"
      : (isCooling ? "刚播完 / 刚预排：冷却中，不领衔下一首" : "");
    return `<span class="artist-chip ${cls}" title="${esc(title)}">${esc(a.artist)}${a.count > 1 ? ` <b>×${a.count}</b>` : ""}</span>`;
  }).join("");
  const rule = win.enabled
    ? `同歌手上限跨刷新生效：最近 ${win.window_tracks} 首已播 / 已预排 + 当前队列内同一歌手 ≤ ${win.max_per_artist}` +
      (Number(win.cooldown_slots) > 0 ? `；刚播完 / 刚预排的歌手 ${win.cooldown_slots} 首内不再出现在队首` : "")
    : "";
  el.innerHTML = `<span class="artist-strip-label">最近已播歌手</span>${chips}` +
    (rule ? `<span class="muted rule">${esc(rule)}</span>` : "");
}

async function toggleAutoDJ() {
  const cur = Boolean(state.status && state.status.autodj && state.status.autodj.enabled);
  try {
    const r = await api("POST", "/api/autodj", { enabled: !cur });
    if (state.status) state.status.autodj = r;
    renderAutoDJ(r);
    renderRecs();
    showNote(
      r.enabled
        ? "已开启「无感自动续播 Auto-DJ」：新歌稳定开播即静默预排下方「推荐连播队列」队首，手动「下一首」或播完都会自然接播；改主意时以新队首立即顶替，平时不打断当前播放。"
        : "已关闭自动续播 Auto-DJ。",
      r.enabled ? "ok" : ""
    );
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

async function autodjAction(action, trackId) {
  try {
    const payload = trackId ? { action, track_id: trackId } : { action };
    const r = await api("POST", "/api/autodj/action", payload);
    if (state.status) state.status.autodj = r;
    hydrateViewFromAutoDJ(r);
    renderAutoDJ(r);
    if (r.last_action) showNote(r.last_action, "ok");
    await syncQueueFromServer(true);
    if (action === "dislike") await loadPrefs();
  } catch (e) { showNote(e.message, "bad"); }
}

// ---------- Unified Recommendation Queue ----------
async function syncQueueFromServer(force = false) {
  if (state.queueSyncing) {
    state.queueSyncPending = true;
    return;
  }
  state.queueSyncing = true;
  try {
    const r = await api("GET", "/api/recommendations");
    applyQueueResponse(r);
  } catch (e) {
    if (force) showNote(e.message, "bad");
  } finally {
    state.queueSyncing = false;
    if (state.queueSyncPending) {
      state.queueSyncPending = false;
      syncQueueFromServer(false);
    }
  }
}

async function refreshQueue() {
  try {
    const r = await api("GET", "/api/recommendations?refresh=1");
    applyQueueResponse(r);
    showNote("已刷新推荐连播队列，上方 Auto-DJ 下一首预告已同步更新。", "ok");
    await Promise.all([loadStatus(), loadPrefs()]);
  } catch (e) {
    showNote(e.message, "bad");
  }
}

// ---------- MixProfile (Custom Mix Controls) ----------
function toggleMixPanel() {
  state.mixOpen = !state.mixOpen;
  const panel = document.getElementById("mix-panel");
  const btn = document.getElementById("mix-toggle-btn");
  if (panel) panel.style.display = state.mixOpen ? "block" : "none";
  if (btn) btn.textContent = state.mixOpen ? "收起配方 ▴" : "调配比例 ▾";
}

function formatMixReadouts(discPct, maxArt, newArtPct, expPct) {
  const libPct = Math.max(0, 100 - discPct);
  const elDisc = document.getElementById("mix-val-discover");
  const elArt = document.getElementById("mix-val-artist");
  const elNew = document.getElementById("mix-val-newartist");
  const elExp = document.getElementById("mix-val-explore");
  if (elDisc) elDisc.textContent = `${discPct}% 新歌 / ${libPct}% 老歌`;
  if (elArt) elArt.textContent = `≤ ${maxArt} 首`;
  if (elNew) elNew.textContent = `${newArtPct}%`;
  if (elExp) elExp.textContent = `${expPct}%`;
}

function renderMix(mix) {
  if (!mix) return;
  state.mix = mix;
  const discPct = Math.round(Number(mix.discover_ratio ?? 0.7) * 100);
  const maxArt = Math.max(1, Math.min(5, Math.round(Number(mix.max_per_artist ?? 2))));
  const newArtPct = Math.round(Number(mix.new_artist_ratio ?? 0.4) * 100);
  const expPct = Math.round(Number(mix.explore_ratio ?? 0.2) * 100);
  const preset = mix.preset || "custom";
  const label = mix.preset_label || (preset === "custom" ? "自定义" : preset);

  const pill = document.getElementById("mix-preset-pill");
  if (pill) {
    pill.className = `pill ${preset === "custom" ? "purple" : "accent"}`;
    pill.textContent = label;
  }
  const summary = document.getElementById("mix-summary-text");
  if (summary) {
    summary.textContent = `${discPct}%新歌 · 同歌手≤${maxArt} · 陌生歌手${newArtPct}% · 探索${expPct}%`;
  }

  for (const name of ["balanced", "less_familiar", "fresh", "nostalgia"]) {
    const btn = document.getElementById(`mix-preset-${name}`);
    if (btn) btn.classList.toggle("active", preset === name);
  }

  if (!state.mixDragging) {
    const sDisc = document.getElementById("mix-slider-discover");
    const sArt = document.getElementById("mix-slider-artist");
    const sNew = document.getElementById("mix-slider-newartist");
    const sExp = document.getElementById("mix-slider-explore");
    if (sDisc) sDisc.value = String(discPct);
    if (sArt) sArt.value = String(maxArt);
    if (sNew) sNew.value = String(newArtPct);
    if (sExp) sExp.value = String(expPct);
    formatMixReadouts(discPct, maxArt, newArtPct, expPct);
  }
}

function renderMixStats(stats) {
  const el = document.getElementById("mix-stats-bar");
  if (!el) return;
  state.mixStats = stats || null;
  if (!stats || !stats.total) {
    el.innerHTML = "";
    return;
  }
  const topNote = stats.max_artist_count
    ? `（单歌手最高 <b>${stats.max_artist_count}</b> 首${stats.top_artist ? ` · ${esc(stats.top_artist)}` : ""}）`
    : "";
  const expPart = stats.explore ? ` · 探索 <b>${stats.explore}</b>` : "";
  el.innerHTML =
    `本批 <b>${stats.total}</b> 首：新歌 <b>${stats.discover}</b> · 曲库 <b>${stats.library}</b> · ` +
    `陌生歌手 <b>${stats.new_artists}</b>${expPart} · <b>${stats.unique_artists}</b> 位歌手${topNote}`;
}

function previewMixSliders() {
  state.mixDragging = true;
  const discPct = Number(document.getElementById("mix-slider-discover")?.value ?? 70);
  const maxArt = Number(document.getElementById("mix-slider-artist")?.value ?? 2);
  const newArtPct = Number(document.getElementById("mix-slider-newartist")?.value ?? 40);
  const expPct = Number(document.getElementById("mix-slider-explore")?.value ?? 20);
  formatMixReadouts(discPct, maxArt, newArtPct, expPct);
}

async function commitMixSliders() {
  state.mixDragging = false;
  const discPct = Number(document.getElementById("mix-slider-discover")?.value ?? 70);
  const maxArt = Number(document.getElementById("mix-slider-artist")?.value ?? 2);
  const newArtPct = Number(document.getElementById("mix-slider-newartist")?.value ?? 40);
  const expPct = Number(document.getElementById("mix-slider-explore")?.value ?? 20);
  await updateMixPayload({
    discover_ratio: Number((discPct / 100).toFixed(2)),
    max_per_artist: maxArt,
    new_artist_ratio: Number((newArtPct / 100).toFixed(2)),
    explore_ratio: Number((expPct / 100).toFixed(2)),
  });
}

async function applyMixPreset(preset) {
  await updateMixPayload({ preset });
}

async function resetMix() {
  await updateMixPayload({ reset: true });
}

async function updateMixPayload(payload) {
  try {
    const r = await api("POST", "/api/mix", payload);
    if (r.scope === "discover" || r.scope === "mixed" || r.scope === "library") {
      state.scope = r.scope;
      syncViewButtons();
    }
    renderMix(r);
    if (r.mix_stats) renderMixStats(r.mix_stats);
    await Promise.all([syncQueueFromServer(true), loadStatus()]);
    showNote(`推荐配方已切换为「${r.preset_label || r.preset}」，连播队列与 Auto-DJ 已同步更新。`, "ok");
  } catch (e) {
    showNote(e.message, "bad");
  }
}

function applyQueueResponse(r) {
  state.recs = r.items || [];
  if (typeof r.queue_version === "number") {
    state.lastQueueVersion = r.queue_version;
  }
  const prevMode = state.mode;
  if (r.mode === "personalized" || r.mode === "similar") state.mode = r.mode;
  if (r.scope === "discover" || r.scope === "mixed" || r.scope === "library") state.scope = r.scope;
  let seedsUpdated = false;
  if (Array.isArray(r.seed_labels)) {
    const sig = r.seed_labels.map((s) => s.id).join(",");
    if (state.lastBackendSeedSig === null || sig !== state.lastBackendSeedSig) {
      state.lastBackendSeedSig = sig;
      state.seeds = r.seed_labels.map((s) => ({ id: s.id, title: s.title, singer: s.singer || "" }));
      seedsUpdated = true;
    }
  }
  if (seedsUpdated || prevMode !== state.mode) renderSeeds();
  syncViewButtons();
  if (r.mix) renderMix(r.mix);
  if (r.mix_stats) renderMixStats(r.mix_stats);

  const notes = [];
  if (r.note) notes.push(`<div class="note">${esc(r.note)}</div>`);
  if (r.degraded) notes.push(`<div class="note warn">音频层说明：${esc(r.degraded)}</div>`);
  const noteHtml = notes.join("");
  const box = document.getElementById("note-box");
  if (noteHtml) {
    box.innerHTML = noteHtml;
    state.lastQueueNoteHtml = noteHtml;
  } else if (state.lastQueueNoteHtml && box.innerHTML === state.lastQueueNoteHtml) {
    box.innerHTML = "";
    state.lastQueueNoteHtml = "";
  }

  renderRecs();
  updatePlayerQueueHead();
}

function renderRecs() {
  const el = document.getElementById("rec-list");
  const countPill = document.getElementById("queue-count-pill");
  if (countPill) countPill.textContent = `${state.recs.length} 首待播`;

  if (!state.recs.length) {
    el.innerHTML = '<div class="muted" style="padding:12px 0">当前范围下没有候选：试试点击右侧“扩展中文发现池”或切换至“智能混合”。</div>';
    return;
  }

  const dj = (state.status && state.status.autodj) || {};
  const djOn = Boolean(dj.enabled);
  const nextId = (dj.next_up && dj.next_up.track_id) || (state.recs[0] && state.recs[0].track_id) || "";
  const preqId = dj.prequeued_track_id || "";

  el.innerHTML = state.recs.map((x, idx) => {
    const isHead = Boolean(x.is_next_up || (nextId && x.track_id === nextId));
    const isPrequeued = Boolean(x.prequeued || (isHead && preqId && x.track_id === preqId));
    const isPinned = Boolean(x.pinned || (dj.pinned_track_id && x.track_id === dj.pinned_track_id));

    const rowCls = isPrequeued ? "rec-item is-prequeued" : (isHead ? "rec-item is-next" : "rec-item");
    const rankHtml = isPrequeued
      ? '<div class="rec-rank prequeued-badge" title="已预排进洛雪稍后播放">✓ #1</div>'
      : (isHead
        ? '<div class="rec-rank next-badge" title="队列第 1 首（下一首）">NEXT</div>'
        : `<div class="rec-rank">${x.rank}</div>`);

    let queueBadge = "";
    if (isPrequeued) {
      queueBadge = '<span class="pill ok">✓ 已预排进洛雪</span>';
    } else if (isHead && djOn) {
      queueBadge = '<span class="pill accent">⏭ 即将自动续播（下一首）</span>';
    } else if (isHead) {
      queueBadge = '<span class="pill">队列第 1 首</span>';
    }
    const pinnedBadge = isPinned ? '<span class="pill purple">📌 已置顶</span>' : "";

    const isLib = x.playable_sources && x.playable_sources.length > 0;
    const originBadge = isLib
      ? `<span class="tag lib" title="曲库内条目，按 ID 精确播放">曲库直推 ${esc(x.playable_sources.join("/"))}</span>`
      : '<span class="tag discover" title="库外发现新歌，经洛雪跨源搜索播放">发现新歌</span>';
    const newArtistBadge = x.is_new_artist
      ? '<span class="tag" title="不在当前曲库与已收藏/完播熟人歌手中的新面孔">陌生歌手</span>' : "";
    const genreBadge = x.subgenre || x.genre
      ? `<span class="tag neutral">${esc(x.subgenre || x.genre)}</span>` : "";
    const srcWarn = x.source_warning ? `<span class="tag warn">${esc(x.source_warning)}</span>` : "";
    const parts = Object.entries(x.parts || {})
      .filter(([, v]) => v > 0.001)
      .map(([k, v]) => `${k}:${v.toFixed(2)}`)
      .join(" · ");
    const reasons = (x.reasons || []).join("；");

    const opsHtml = isHead
      ? `
          <button class="sm primary" onclick="autodjAction('play_now')" title="立即在洛雪播放并顺延队列">▶</button>
          <button class="sm" onclick="skipRecAt(${idx})" title="跳过当前队首，顺延到下一首">跳过</button>
          <button class="sm" onclick="similarRecAt(${idx})" title="以这首歌为种子生成相似连播队列">找相似</button>
          <button class="sm" onclick="fbRecAt(${idx},'like')" title="喜欢">♥</button>
          <button class="sm danger" onclick="dislikeRecAt(${idx})" title="不喜欢（硬排除，移出队列并顺延）">✕</button>
          <button class="sm" onclick="seedRecAt(${idx})" title="加入多种子">+ 种子</button>
        `
      : `
          <button class="sm pin-btn" onclick="pinRecAt(${idx})" title="置顶为 Auto-DJ 的下一首">设为下一首</button>
          <button class="sm primary" onclick="playRecAt(${idx})" title="立即在洛雪播放">▶</button>
          <button class="sm" onclick="pushOneAt(${idx})" title="手动加入洛雪稍后播放队列">+ 稍后</button>
          <button class="sm" onclick="similarRecAt(${idx})" title="以这首歌为种子生成相似连播队列">找相似</button>
          <button class="sm" onclick="fbRecAt(${idx},'like')" title="喜欢">♥</button>
          <button class="sm danger" onclick="dislikeRecAt(${idx})" title="不喜欢（硬排除，立即移出队列并顺延）">✕</button>
          <button class="sm" onclick="seedRecAt(${idx})" title="加入多种子">+ 种子</button>
        `;

    return `
      <div class="${rowCls}">
        ${rankHtml}
        <div style="min-width:0">
          <div class="rec-title-row">
            <span class="rec-title">${esc(x.title)}</span>
            <span class="rec-singer">${esc(x.singer)}</span>
            ${queueBadge}
            ${pinnedBadge}
            ${originBadge}
            ${newArtistBadge}
            ${genreBadge}
            ${srcWarn}
          </div>
          <div class="rec-sub">
            ${x.album ? `<span>专辑：${esc(x.album)}</span>` : ""}
            <span class="num">得分 ${Number(x.score).toFixed(3)}</span>
            ${parts ? `<span class="num">(${esc(parts)})</span>` : ""}
            <span>来源：${esc(x.recommend_source)}</span>
          </div>
          ${reasons ? `<div class="rec-reasons">${esc(reasons)}</div>` : ""}
        </div>
        <div class="rec-ops">${opsHtml}</div>
      </div>`;
  }).join("");
}

function pinRecAt(idx) {
  const x = state.recs[idx];
  if (x) autodjAction("pin_next", x.track_id);
}

function skipRecAt(idx) {
  const x = state.recs[idx];
  if (x) autodjAction("reroll", x.track_id);
}

function dislikeRecAt(idx) {
  const x = state.recs[idx];
  if (x) autodjAction("dislike", x.track_id);
}

function similarRecAt(idx) {
  const x = state.recs[idx];
  if (x) similarFromTrack(x.track_id, x.title, x.singer);
}

function seedRecAt(idx) {
  const x = state.recs[idx];
  if (x) addSeed(x.track_id, x.title, x.singer, false);
}

async function fbRecAt(idx, type) {
  const x = state.recs[idx];
  if (!x) return;
  try {
    await api("POST", "/api/feedback", { track_id: x.track_id, type });
    showNote(`已反馈《${x.title}》：${type === "like" ? "喜欢" : "不喜欢（硬排除）"}`, "ok");
    await Promise.all([loadPrefs(), syncQueueFromServer(true)]);
  } catch (e) { showNote(e.message, "bad"); }
}

async function playRecAt(idx) {
  const x = state.recs[idx];
  if (!x) return;
  try {
    const r = await api("POST", "/api/push", {
      items: [{ track_id: x.track_id, recommend_source: x.recommend_source, strategy_id: x.strategy_id, rank_position: x.rank }],
      play_later: false,
    });
    const y = (r.results || [])[0] || {};
    showNote(y.opened ? `已发送到洛雪立即播放：《${x.title} - ${x.singer}》` : `发送失败：${y.error || "未知错误"}`, y.opened ? "ok" : "bad");
    if (y.opened) await syncQueueFromServer(false);
  } catch (e) { showNote(e.message, "bad"); }
}

async function pushOneAt(idx) {
  const x = state.recs[idx];
  if (!x) return;
  try {
    const r = await api("POST", "/api/push", {
      items: [{ track_id: x.track_id, recommend_source: x.recommend_source, strategy_id: x.strategy_id, rank_position: x.rank }],
      play_later: true,
    });
    const y = (r.results || [])[0] || {};
    showNote(y.opened ? `已加入稍后播放：《${x.title} - ${x.singer}》` : `推送失败：${y.error || "未知错误"}`, y.opened ? "ok" : "bad");
  } catch (e) { showNote(e.message, "bad"); }
}

async function pushAll() {
  if (!state.recs.length) return;
  try {
    const r = await api("POST", "/api/push", {
      items: state.recs.map((x) => ({
        track_id: x.track_id, recommend_source: x.recommend_source, strategy_id: x.strategy_id, rank_position: x.rank,
      })),
      play_later: true,
    });
    const ok = (r.results || []).filter((y) => y.opened).length;
    showNote(`已推送 ${ok}/${r.results.length} 首到洛雪“稍后播放”队列。`, ok ? "ok" : "bad");
  } catch (e) { showNote(e.message, "bad"); }
}

async function startUnifiedAutoDJ() {
  const radioOn = Boolean(state.status && state.status.radio && state.status.radio.on);
  try {
    if (radioOn) {
      await api("POST", "/api/radio", { on: false });
      showNote("已停止旧版电台模式，现由 Auto-DJ 统一接管自动续播。", "ok");
      await loadStatus();
      return;
    }
    const djOn = Boolean(state.status && state.status.autodj && state.status.autodj.enabled);
    if (!djOn) {
      const dj = await api("POST", "/api/autodj", { enabled: true });
      if (state.status) state.status.autodj = dj;
      renderAutoDJ(dj);
    }
    const act = await api("POST", "/api/autodj/action", { action: "play_now" });
    if (state.status) state.status.autodj = act;
    renderAutoDJ(act);
    showNote(act.last_action || "已开启 Auto-DJ 并开始按推荐连播队列播放。", "ok");
    await Promise.all([syncQueueFromServer(true), loadStatus()]);
  } catch (e) { showNote(e.message, "bad"); }
}

async function stopLegacyRadio() {
  try {
    await api("POST", "/api/radio", { on: false });
    showNote("已停止旧版电台模式。", "");
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

// ---------- Catalog Browser ----------
function setBrowserFilter(origin) {
  state.browserOrigin = origin;
  for (const k of ["all", "library", "discover"]) {
    document.getElementById(`bf-${k}`).classList.toggle("active", origin === k);
  }
  browseCatalog();
}

async function browseCatalog() {
  const q = document.getElementById("q").value.trim();
  const params = new URLSearchParams({ q, limit: "60" });
  if (state.browserOrigin !== "all") params.set("origin", state.browserOrigin);
  try {
    const r = await api("GET", `/api/catalog?${params.toString()}`);
    const items = r.items || [];
    state.browserItems = items;
    document.getElementById("browser-summary").textContent =
      `共匹配 ${r.total ?? items.length} 首（显示前 ${items.length} 首）`;
    const box = document.getElementById("browser-list");
    if (!items.length) {
      box.innerHTML = '<div class="muted" style="padding:12px">没有匹配的歌曲</div>';
      return;
    }
    box.innerHTML = items.map((t, idx) => {
      const badge = t.playable_sources && t.playable_sources.length
        ? `<span class="tag lib">${esc(t.playable_sources.join("/"))}</span>`
        : '<span class="tag discover">发现</span>';
      return `
        <div class="browser-row">
          <div style="min-width:0">
            <b>${esc(t.title)}</b> <span class="muted">- ${esc(t.singer)}</span>
            ${badge}
            ${t.subgenre ? `<span class="tag neutral">${esc(t.subgenre)}</span>` : ""}
          </div>
          <div style="display:flex;gap:4px;flex-shrink:0">
            <button class="sm pin-btn" onclick="pinCatalogAt(${idx})" title="直接置顶为 Auto-DJ 下一首">设为下一首</button>
            <button class="sm" onclick="seedCatalogAt(${idx}, false)">+ 种子</button>
            <button class="sm primary" onclick="seedCatalogAt(${idx}, true)">找相似</button>
          </div>
        </div>`;
    }).join("");
  } catch (e) {
    document.getElementById("browser-summary").textContent = e.message;
  }
}

function seedCatalogAt(idx, runNow) {
  const t = state.browserItems[idx];
  if (!t) return;
  if (runNow) {
    similarFromTrack(t.id, t.title, t.singer);
  } else {
    addSeed(t.id, t.title, t.singer, false);
  }
}

function pinCatalogAt(idx) {
  const t = state.browserItems[idx];
  if (t) autodjAction("pin_next", t.id);
}

// ---------- Preferences & Exclusions ----------
const SIGNAL_META = {
  like:             { label: "♥ 收藏/喜欢",   cls: "ok",      tip: "红心收藏或曲库新增收藏（+5.0，并撤销排除）" },
  playlist_add:     { label: "＋ 加入歌单",   cls: "ok",      tip: "加入自建歌单（+4.0）" },
  listen_complete:  { label: "✓ 完播",       cls: "ok",      tip: "收听 ≥ 90% 且 ≥ 30 秒（+3.0）" },
  listen_effective: { label: "◐ 有效收听",   cls: "accent",  tip: "收听 50%–90%（+1.5）" },
  listen_shallow:   { label: "◔ 半听",       cls: "neutral", tip: "收听 15%–50%（+0.5）" },
  loop:             { label: "↻ 单曲重播",   cls: "purple",  tip: "单曲循环或连续重播（+4.0 起）" },
  seek_back:        { label: "↺ 回听片段",   cls: "accent",  tip: "拉进度条回退 ≥ 10 秒重听（+2.0）" },
  manual_play:      { label: "▶ 主动点播",   cls: "accent",  tip: "主动发起的立即播放（+4.0）" },
  mid_switch:       { label: "⏭ 中途切歌",   cls: "warn",    tip: "听 15–60 秒后切走（单次/曲库曲仅短期冷却；库外曲跨会话 ≥ 3 次才软排除）" },
  quick_skip:       { label: "⚡ 快切跳过",   cls: "warn",    tip: "主动快切（单次与翻歌连切仅冷却或过滤；库外曲跨会话 ≥ 3 次才软排除）" },
  unlike:           { label: "♡ 取消收藏",   cls: "warn",    tip: "取消红心收藏（-3.0）" },
  dislike:          { label: "✕ 不喜欢",     cls: "bad",     tip: "显式不喜欢（-6.0，立即硬排除，可随时撤销）" },
};
const SIGNAL_ORDER = [
  "like", "playlist_add", "listen_complete", "listen_effective", "listen_shallow",
  "loop", "seek_back", "manual_play", "mid_switch", "quick_skip", "unlike", "dislike",
];

async function loadPrefs() {
  try {
    const p = await api("GET", "/api/preferences");
    const counts = p.signal_counts || {};
    const activeSignals = Object.entries(counts)
      .filter(([k, v]) => k !== "impression" && Number(v) > 0);
    const totalFeedback = activeSignals.reduce((acc, [, v]) => acc + Number(v), 0);
    document.getElementById("pref-meta").textContent = `${totalFeedback} 条有效行为 · ${p.sessions} 个会话`;
    const listHtml = (arr) => arr && arr.length
      ? `<ul class="kv-list">${arr.slice(0, 6).map(([k, v]) => `<li><span>${esc(k)}</span><span class="muted num">${Number(v).toFixed(1)}</span></li>`).join("")}</ul>`
      : '<div class="muted" style="margin:4px 0 8px">暂无</div>';

    const orderedKeys = [
      ...SIGNAL_ORDER.filter((k) => Number(counts[k] || 0) > 0),
      ...activeSignals.map(([k]) => k).filter((k) => !SIGNAL_ORDER.includes(k)),
    ];
    const excl = p.excluded || [];
    const chips = orderedKeys.map((k) => {
      const m = SIGNAL_META[k] || { label: k, cls: "neutral", tip: k };
      return `<span class="sig-chip ${m.cls}" title="${esc(m.tip)}">${esc(m.label)} <b>${counts[k]}</b></span>`;
    });
    if (excl.length) {
      chips.push(`<span class="sig-chip bad" title="当前生效的软/硬排除曲目数">🚫 已排除 <b>${excl.length}</b></span>`);
    }
    const sigHtml = chips.length
      ? `<div class="signal-grid">${chips.join("")}</div>`
      : '<div class="muted" style="margin-top:4px">等待你的听歌完播、快切或收藏行为自动累积…</div>';

    document.getElementById("pref-body").innerHTML = `
      <b>常听艺人</b>${listHtml(p.top_artists)}
      <b>偏好流派 / 子流派</b>${listHtml(p.top_subgenres)}
      <b>偏好标签</b>
      <div style="margin:4px 0 10px">${(p.top_tags || []).slice(0, 10).map(([k]) => `<span class="tag">${esc(k)}</span>`).join(" ") || '<span class="muted">暂无</span>'}</div>
      <b>已生效的行为反馈</b>
      ${sigHtml}
      <div class="muted" style="margin-top:6px">每次完播、半听、快切、回听、红心收藏与新增歌单都会实时更新口味权重与统一推荐队列。</div>
    `;

    const hardList = excl.filter((x) => x.hard);
    const softList = excl.filter((x) => !x.hard);
    document.getElementById("excl-count").textContent = excl.length
      ? `硬 ${hardList.length} · 软 ${softList.length}`
      : "0 首";
    const clearSoftBtn = document.getElementById("clear-soft-btn");
    if (clearSoftBtn) {
      clearSoftBtn.style.display = softList.length ? "" : "none";
    }
    const renderExclRow = (x) => `
      <div class="excl-row">
        <div>
          <span class="tag ${x.hard ? "bad" : "warn"}">${x.hard ? "硬排除" : "软排除"}</span>
          <span>${esc(x.name)}</span>
          <span class="muted">${x.disliked ? "明确不喜欢" : `跨会话跳过 ${x.skip_count} 次`}</span>
        </div>
        <button class="sm" onclick='revokeTrack(${JSON.stringify(x.track_id)})'>撤销</button>
      </div>`;
    const parts = [];
    if (hardList.length) {
      parts.push(`<div class="excl-group-title">明确不喜欢（硬排除 · ${hardList.length} 首）</div>`);
      parts.push(hardList.map(renderExclRow).join(""));
    }
    if (softList.length) {
      parts.push(`<div class="excl-group-title">多次跳过暂避（软排除 · ${softList.length} 首）</div>`);
      parts.push(softList.map(renderExclRow).join(""));
    }
    const cooldownNote = p.cooldown_count
      ? `<div class="muted" style="margin-top:6px">另有 ${p.cooldown_count} 首处于短期冷却（约 2 小时内暂不重推，未进排除）</div>`
      : "";
    document.getElementById("excl-body").innerHTML = parts.length
      ? `${parts.join("")}${cooldownNote}`
      : `<div class="muted">暂无排除歌曲</div>${cooldownNote}`;
  } catch (_e) {}
}

async function revokeTrack(trackId) {
  try {
    await api("POST", "/api/revoke", { track_id: trackId });
    showNote("已撤销排除并持久化写入本地事件库。", "ok");
    await Promise.all([loadPrefs(), syncQueueFromServer(false)]);
  } catch (e) { showNote(e.message, "bad"); }
}

async function clearSoftExclusions() {
  try {
    const res = await api("POST", "/api/revoke-soft", {});
    const n = Number((res && res.cleared) || 0);
    showNote(`已一键清空 ${n} 首软排除（保留明确「不喜欢」硬排除）并持久化写入事件库。`, "ok");
    await Promise.all([loadPrefs(), syncQueueFromServer(false)]);
  } catch (e) { showNote(e.message, "bad"); }
}

// ---------- 一体化播放器（server 网页播放器 / lx 远程控制） ----------
function playerMsg(msg, level = "") {
  const el = document.getElementById("player-msg");
  if (!el) return;
  el.className = `player-msg ${level}`;
  el.textContent = msg || "";
}

function normVolumePct(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return 65;
  return Math.max(0, Math.min(100, n <= 1 ? Math.round(n * 100) : Math.round(n)));
}

function updatePlayerQueueHead() {
  const el = document.getElementById("player-queue-head");
  if (!el) return;
  const head = state.recs && state.recs.length ? state.recs[0] : null;
  el.textContent = head ? `${head.title}${head.singer ? " - " + head.singer : ""}` : "推荐队列为空";
}

function applyPlayer(data) {
  if (!data) return;
  state.player = data;
  const mode = data.mode || state.playerMode || "lx";
  state.playerMode = mode;
  const isServer = mode === "server";
  const running = Boolean(data.running);
  const st = data.state || {};
  const modePill = document.getElementById("player-mode-pill");
  const pill = document.getElementById("player-pill");
  if (modePill) {
    modePill.className = "pill accent";
    modePill.textContent = isServer ? "网页播放器 · 无头解析" : "洛雪桌面远程控制";
  }
  if (pill) {
    if (isServer) {
      const srcOk = !data.source_host || data.source_host.reachable;
      pill.className = `pill ${srcOk ? "ok" : "warn"}`;
      pill.textContent = srcOk ? "网页播放器已就绪" : "解析服务未就绪";
    } else {
      pill.className = `pill ${running ? "ok" : "bad"}`;
      pill.textContent = running ? (st.status === "playing" ? "播放中" : (st.status === "paused" ? "已暂停" : "已连接")) : "洛雪未运行";
    }
  }
  const titleEl = document.getElementById("player-title");
  const singerEl = document.getElementById("player-singer");
  if (titleEl) titleEl.textContent = st.name || (isServer ? "当前没有播放歌曲" : (running ? "当前没有播放歌曲" : "洛雪未运行"));
  if (singerEl) singerEl.textContent = st.singer ? `— ${st.singer}` : (data.message && !running ? data.message : "");
  const duration = Number(st.duration) || 0;
  const progress = Number(st.progress) || 0;
  state.playerDuration = duration;
  state.playerProgress = progress;
  const seek = document.getElementById("player-seek");
  if (seek) {
    seek.max = String(Math.max(duration, 0.1));
    if (!state.playerDragging) seek.value = String(Math.max(0, Math.min(duration || 0.1, progress)));
    seek.disabled = !isServer && !st.name && !running;
  }
  if (!state.playerDragging) {
    document.getElementById("player-time").textContent = `${fmtTime(progress)} / ${fmtTime(duration)}`;
  }
  const playBtn = document.getElementById("player-play-btn");
  if (playBtn) {
    const playing = st.status === "playing";
    playBtn.textContent = playing ? "⏸ 暂停" : "▶ 播放";
    playBtn.disabled = false;
  }
  const volPct = normVolumePct(st.volume);
  const volInput = document.getElementById("player-volume");
  if (volInput && !state.volumeDragging) volInput.value = String(volPct);
  document.getElementById("player-volume-label").textContent = `${volPct}%`;
  document.getElementById("player-mute-btn").textContent = st.mute ? "🔇" : "🔊";
  const qCount = (st.queue || []).length;
  document.getElementById("player-queue-count").textContent = qCount ? `待播 ${qCount} 首` : "";
  const launchBtn = document.getElementById("player-launch-btn");
  if (launchBtn) {
    const showLaunch = (!isServer && !running) || (isServer && data.source_host && !data.source_host.reachable);
    launchBtn.style.display = showLaunch ? "" : "none";
    launchBtn.textContent = isServer ? "启动解析服务" : "启动洛雪";
  }
  updatePlayerQueueHead();
  if (isServer) syncAudioToState();
}

function syncAudioToState(forcePlay = false) {
  if (state.playerMode !== "server") return;
  const audio = document.getElementById("player-audio");
  const st = (state.player && state.player.state) || {};
  const playId = st.play_id || "";
  if (!audio) return;
  if (playId && playId !== state.audioSrcPlayId) {
    state.audioSrcPlayId = playId;
    audio.src = `/api/player/audio?v=${encodeURIComponent(playId)}`;
    audio.load();
  }
  if (!playId) {
    if (!audio.paused) audio.pause();
    return;
  }
  const desiredVol = normVolumePct(st.volume) / 100;
  if (!state.volumeDragging) audio.volume = Math.max(0, Math.min(1, desiredVol));
  audio.muted = Boolean(st.mute);
  if (st.status === "playing" && (audio.paused || forcePlay)) {
    const p = audio.play();
    if (p && p.catch) p.catch((e) => playerMsg(`浏览器阻止自动播放：${e.message}（点一下播放按钮即可）`, "warn"));
  } else if (st.status === "paused" && !audio.paused) {
    audio.pause();
  }
}

async function loadPlayer() {
  try {
    const data = await api("GET", "/api/player");
    applyPlayer(data);
  } catch (e) {
    playerMsg(`读取播放器失败：${e.message}`, "bad");
  }
}

async function playerControl(action, value) {
  try {
    const payload = value === undefined ? { action } : { action, value };
    const r = await api("POST", "/api/player/action", payload);
    if (r.player) applyPlayer(r.player);
    if (r.message) playerMsg(r.message, "ok");
    if (r.action === "seek") playerMsg("已跳转进度", "ok");
    if (r.action === "volume") playerMsg("已调整音量", "ok");
    if (r.action === "mute") playerMsg(document.getElementById("player-mute-btn").textContent === "🔇" ? "已静音" : "已取消静音", "ok");
    if (r.action === "play") playerMsg("▶ 播放", "ok");
    if (r.action === "pause") playerMsg("⏸ 已暂停", "ok");
    await loadStatus();
  } catch (e) {
    playerMsg(e.message, "bad");
    await loadPlayer();
  }
}

async function playerToggle() {
  if (state.playerMode === "server") {
    const audio = document.getElementById("player-audio");
    if (!audio || !audio.src) { playerMsg("当前没有可播放的歌曲，请先从推荐队列或搜索中播放一首。", "warn"); return; }
    if (audio.paused) {
      try { await audio.play(); } catch (e) { playerMsg(`播放失败：${e.message}`, "bad"); }
    } else {
      audio.pause();
    }
    return;
  }
  const st = (state.player && state.player.state) || {};
  await playerControl(st.status === "playing" ? "pause" : "play");
}

function previewPlayerSeek(val) {
  state.playerDragging = true;
  const dur = Number(state.playerDuration) || 0;
  document.getElementById("player-time").textContent = `${fmtTime(val)} / ${fmtTime(dur)}`;
}

async function commitPlayerSeek(val) {
  state.playerDragging = false;
  const offset = Number(val) || 0;
  if (state.playerMode === "server") {
    const audio = document.getElementById("player-audio");
    if (audio && audio.src) audio.currentTime = offset;
  }
  await playerControl("seek", offset);
}

function previewPlayerVolume(val) {
  state.volumeDragging = true;
  document.getElementById("player-volume-label").textContent = `${Math.round(Number(val) || 0)}%`;
  if (state.playerMode === "server") {
    const audio = document.getElementById("player-audio");
    if (audio) audio.volume = Math.max(0, Math.min(1, Number(val) / 100));
  }
}

async function commitPlayerVolume(val) {
  state.volumeDragging = false;
  const pct = Math.max(0, Math.min(100, Math.round(Number(val) || 0)));
  if (state.playerMode === "server") {
    const audio = document.getElementById("player-audio");
    if (audio) audio.volume = pct / 100;
  }
  await playerControl("volume", pct);
}

async function playerToggleMute() {
  const st = (state.player && state.player.state) || {};
  const nextMute = !(state.playerMode === "server"
    ? Boolean(document.getElementById("player-audio").muted)
    : Boolean(st.mute));
  if (state.playerMode === "server") document.getElementById("player-audio").muted = nextMute;
  await playerControl("mute", nextMute);
}

async function launchPlayerSource() {
  playerMsg("正在尝试启动…", "warn");
  try {
    const r = await api("POST", "/api/player/launch", {});
    playerMsg(r.message || "已尝试启动，请稍候…", r.ok === false ? "bad" : "ok");
    setTimeout(loadPlayer, 2500);
    setTimeout(loadPlayer, 6000);
  } catch (e) { playerMsg(e.message, "bad"); }
}

async function playerQueueAction(kind) {
  const head = state.recs && state.recs.length ? state.recs[0] : null;
  if (!head) { playerMsg("推荐队列为空，请先刷新队列或切换推荐范围。", "warn"); return; }
  try {
    if (kind === "play") {
      const r = await api("POST", "/api/push", {
        items: [{ track_id: head.track_id, recommend_source: head.recommend_source, strategy_id: head.strategy_id, rank_position: head.rank }],
        play_later: false,
      });
      const y = (r.results || [])[0] || {};
      playerMsg(y.opened ? `已播放：《${head.title} - ${head.singer}》` : `播放失败：${y.error || "未知错误"}`, y.opened ? "ok" : "bad");
    } else {
      const map = { reroll: "reroll", next: "pin_next", dislike: "dislike" };
      const action = map[kind] || kind;
      const r = await api("POST", "/api/autodj/action", { action, track_id: head.track_id });
      if (state.status) state.status.autodj = r;
      hydrateViewFromAutoDJ(r);
      renderAutoDJ(r);
      playerMsg(r.last_action || "已更新推荐队列", "ok");
      if (action === "dislike") await loadPrefs();
    }
    await Promise.all([syncQueueFromServer(true), loadStatus(), loadPlayer()]);
  } catch (e) {
    playerMsg(e.message, "bad");
  }
}

function renderPlayerSearchItems() {
  const el = document.getElementById("player-search-results");
  if (!el) return;
  if (!state.playerSearchItems.length) {
    el.innerHTML = '<div class="muted">没有搜索结果</div>';
    return;
  }
  el.innerHTML = state.playerSearchItems.map((x, i) => `
    <div class="search-hit">
      <div class="search-hit-main">
        <div class="search-hit-title">${esc(x.name)}${x.singer ? ` <span class="muted">— ${esc(x.singer)}</span>` : ""}</div>
        <div class="search-hit-sub">${esc(x.albumName || "")}${x.interval ? ` · ${esc(x.interval)}` : ""} · 音源 ${esc(x.source || "")}</div>
      </div>
      <div class="search-hit-ops">
        <button class="sm primary" onclick="playerPlaySearch(${i}, false)" title="解析并立即播放">▶ 播放</button>
        <button class="sm" onclick="playerPlaySearch(${i}, true)" title="加入待播队列末尾">+ 稍后</button>
      </div>
    </div>`).join("");
}

async function playerSearch() {
  const qEl = document.getElementById("player-search-q");
  const srcEl = document.getElementById("player-search-source");
  const q = (qEl.value || "").trim();
  if (!q) { playerMsg("请输入歌名或歌手再搜索。", "warn"); return; }
  if (state.playerMode !== "server") { playerMsg("搜歌播放仅 server（一体化网页音乐服务）模式可用。", "warn"); return; }
  playerMsg("正在搜索…", "");
  try {
    const params = new URLSearchParams({ q, limit: "15" });
    if (srcEl.value) params.set("source", srcEl.value);
    const r = await api("GET", `/api/player/search?${params.toString()}`);
    state.playerSearchItems = r.items || [];
    renderPlayerSearchItems();
    const via = r.fallback && r.requested_source
      ? `（请求的 ${r.requested_source} 不可用，已自动降级到 ${r.source}）`
      : "";
    playerMsg(`找到 ${state.playerSearchItems.length} 首（音源 ${r.source || srcEl.value || "自动"}）${via}`,
      state.playerSearchItems.length ? "ok" : "warn");
  } catch (e) {
    state.playerSearchItems = [];
    renderPlayerSearchItems();
    playerMsg(e.message, "bad");
  }
}

async function playerPlaySearch(idx, playLater) {
  const item = state.playerSearchItems[idx];
  if (!item) return;
  playerMsg(playLater ? "正在加入待播队列…" : "正在解析并开始播放…", "");
  try {
    const r = await api("POST", "/api/player/play", { item, play_later: Boolean(playLater) });
    if (r.player) applyPlayer(r.player);
    playerMsg(playLater ? `已加入待播：《${item.name}》` : `已开始播放：《${item.name}》`, "ok");
    await Promise.all([loadStatus(), loadPlayer()]);
  } catch (e) {
    playerMsg(e.message, "bad");
  }
}

let playerHeartbeatBusy = false;
async function sendPlayerState(eventName) {
  if (state.playerMode !== "server" || playerHeartbeatBusy) return;
  const audio = document.getElementById("player-audio");
  if (!audio || !audio.src) return;
  const st = (state.player && state.player.state) || {};
  const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : Number(st.duration || 0);
  const body = {
    event: eventName || "state",
    status: audio.ended ? "stoped" : (audio.paused ? "paused" : "playing"),
    progress: Number.isFinite(audio.currentTime) ? audio.currentTime : 0,
    duration: dur,
    volume: Math.round((audio.volume || 0) * 100),
    mute: Boolean(audio.muted),
    playbackRate: audio.playbackRate || 1,
    track_id: st.track_id || "",
    name: st.name || "",
    singer: st.singer || "",
  };
  if (eventName === "ended") { body.status = "playing"; body.progress = dur; }
  playerHeartbeatBusy = true;
  try {
    const r = await api("POST", "/api/player/state", body);
    if (r.player) applyPlayer(r.player);
  } catch (_e) {
    // 心跳失败不刷屏；下一轮轮询/用户操作会重新同步
  } finally {
    playerHeartbeatBusy = false;
  }
}

function wirePlayerAudio() {
  const audio = document.getElementById("player-audio");
  if (!audio) return;
  audio.addEventListener("play", () => sendPlayerState("play_start"));
  audio.addEventListener("pause", () => { if (!audio.ended) sendPlayerState("pause"); });
  audio.addEventListener("seeked", () => sendPlayerState("seek"));
  audio.addEventListener("ended", () => sendPlayerState("ended"));
  audio.addEventListener("error", () => { if (audio.src) { playerMsg("音频加载失败，正在等待 Auto-DJ / 下一首…", "bad"); sendPlayerState("error"); } });
  audio.addEventListener("loadedmetadata", () => sendPlayerState("state"));
  document.getElementById("player-search-q").addEventListener("keydown", (e) => { if (e.key === "Enter") playerSearch(); });
  setInterval(() => {
    if (state.playerMode !== "server") return;
    const a = document.getElementById("player-audio");
    if (!a || !a.src) return;
    if (!a.paused || Math.floor(Date.now() / 1000) % 3 === 0) sendPlayerState("state");
  }, 1000);
  setInterval(loadPlayer, 1500);
}

// ---------- Status / Health / Jobs ----------
function applyStatus(s) {
  const prevDj = state.status && state.status.autodj;
  state.status = s;
  const modePill = document.getElementById("mode-pill");
  modePill.className = `pill ${s.mode === "demo" ? "warn" : "accent"}`;
  modePill.textContent = s.mode === "demo" ? "演示模式" : "真实模式";

  state.playerMode = s.server_mode || s.player_mode || state.playerMode || "lx";
  const isServerMode = state.playerMode === "server";
  const lxPill = document.getElementById("lx-pill");
  lxPill.className = `pill ${s.lx_open_api && s.lx_open_api.reachable ? "ok" : "bad"}`;
  lxPill.innerHTML = `<span class="dot"></span>${isServerMode
    ? (s.lx_open_api && s.lx_open_api.reachable ? "解析已连" : "解析未连")
    : (s.lx_open_api && s.lx_open_api.reachable ? "洛雪已连" : "洛雪未连")}`;
  document.title = isServerMode ? "lxrec 音乐服务" : "lxrec 推荐看板";
  const h1 = document.querySelector(".brand h1");
  if (h1) h1.textContent = isServerMode ? "lxrec 一体化音乐服务" : "lxrec 推荐看板";

  const colPill = document.getElementById("collect-pill");
  colPill.className = `pill ${s.collecting ? "ok" : "warn"}`;
  colPill.innerHTML = `<span class="dot"></span>${s.collecting ? "采集中" : "采集未开"}`;
  document.getElementById("collect-btn").textContent = s.collecting ? "停止采集" : "开始采集";

  const libN = s.library ? (s.library.library_tracks ?? s.library.tracks_with_entries ?? 0) : 0;
  const discN = s.library ? (s.library.discover_tracks ?? 0) : 0;
  document.getElementById("catalog-pill").textContent = `曲库 ${libN} · 发现 ${discN}`;

  // Unified Auto-DJ continuous play button & legacy radio banner (only shown if legacy /api/radio is active)
  const radio = s.radio || {};
  const radioBtn = document.getElementById("radio-btn");
  if (radioBtn) {
    if (radio.on) {
      radioBtn.textContent = `■ 停止旧电台 (${radio.played || 0}/${radio.n || 0})`;
      radioBtn.classList.add("danger");
    } else {
      const djOn = Boolean(s.autodj && s.autodj.enabled);
      radioBtn.textContent = djOn ? "▶ 从队首连播" : "▶ 开始连播";
      radioBtn.classList.remove("danger");
    }
  }
  document.getElementById("radio-banner").innerHTML = radio.on
    ? `<div class="note warn">旧版电台运行中（${esc(radio.note || "进行中")}），Auto-DJ 暂让位 <button class="sm" style="margin-left:8px" onclick="stopLegacyRadio()">停止并切回 Auto-DJ</button></div>`
    : "";

  // Now playing & Auto-DJ & Mix
  if (s.now_playing !== undefined) renderNowPlaying(s.now_playing);
  if (s.mix) renderMix(s.mix);
  if (s.autodj) {
    hydrateViewFromAutoDJ(s.autodj);
    renderAutoDJ(s.autodj);

    // 当队列版本变化（消费队首、预排状态变化、置顶、跳过、新听歌行为触发更新）时自动平滑同步底部列表
    const qVer = typeof s.autodj.queue_version === "number" ? s.autodj.queue_version : -1;
    if (state.lastQueueVersion !== -1 && qVer !== -1 && qVer !== state.lastQueueVersion) {
      syncQueueFromServer(false);
    } else if (
      prevDj &&
      (prevDj.enabled !== s.autodj.enabled || prevDj.prequeued_track_id !== s.autodj.prequeued_track_id)
    ) {
      renderRecs();
    }
  }

  // Source health
  renderSourceHealth(s.source_health || {}, s.retry_stats || {});

  // Background jobs
  renderJobs(s.jobs || {});

  // System details
  const L = s.layers || {};
  const col = s.collector || {};
  const sync = s.auto_sync || {};
  const noise = s.external_noise || [];
  document.getElementById("noise-btn").textContent = noise.includes("unfocused") ? "关闭失焦噪音" : "开启失焦噪音";
  document.getElementById("sys-body").innerHTML = `
    <div>洛雪 API：${esc((s.lx_open_api || {}).message || "未知")}</div>
    <div>采集统计：${s.collecting ? `采样 ${(col.stats || {}).samples || 0} 次 · 识别 ${(col.stats || {}).plays || 0} 次播放 · 重连 ${(col.stats || {}).reconnects || 0} 次 · 音源报错 ${s.source_errors || 0} 次` : "未运行"}</div>
    <div>曲库监听：${sync.enabled ? `已启用（已同步 ${sync.sync_count || 0} 次）` : "关闭"} · 空闲检测：${s.idle_watch ? "已启用" : "关闭"}${noise.length ? ` · 当前噪音：${esc(noise.join(", "))}` : ""}</div>
    <div>三层引擎：音频 ${esc((L.audio || {}).provider || "-")}（覆盖 ${(L.audio || {}).coverage || 0}）· 标签 ${(L.tag || {}).n_tags || 0} 个 · 协同 ${L.cf ? `${L.cf.n_items} 条目` : "智能跳过（零重合）"}</div>
    ${s.startup_seconds != null ? `<div>服务启动耗时：${Number(s.startup_seconds).toFixed(2)}s</div>` : ""}
    ${(col.last_error || s.last_error) ? `<div style="color:var(--bad)">最近错误：${esc(col.last_error || s.last_error)}</div>` : ""}
  `;

  // Auto-refresh preferences / catalog when data changes
  if (state.lastEventCount !== -1 && s.n_events !== state.lastEventCount) {
    loadPrefs();
  }
  state.lastEventCount = s.n_events;
  if (state.lastCatalogVersion !== -1 && s.catalog_version !== state.lastCatalogVersion) {
    browseCatalog();
  }
  state.lastCatalogVersion = s.catalog_version;
}

function renderSourceHealth(health, retryStats) {
  document.getElementById("retry-meta").textContent =
    retryStats.retried ? `自动换源 ${retryStats.switched_source || 0}/${retryStats.retried} 次` : "";
  const names = { wy: "网易云", tx: "QQ音乐", kg: "酷狗", mg: "咪咕", kw: "酷我" };
  const keys = ["wy", "tx", "kg", "mg", "kw"];
  const badges = keys.map((k) => {
    const h = health[k] || { ok: 0, fail: 0, status: "unknown" };
    const total = (h.ok || 0) + (h.fail || 0);
    const label = total ? `${h.ok}✓/${h.fail}✕` : "待测";
    return `<span class="src-badge ${esc(h.status || "")}" title="${esc(h.last_error_title ? "最近失败：" + h.last_error_title : names[k])}"><b>${esc(names[k] || k)}</b> (${esc(k)}) ${label}</span>`;
  });
  document.getElementById("health-body").innerHTML =
    `<div class="health-grid">${badges.join("")}</div>` +
    '<div class="muted" style="margin-top:6px">推送曲库歌曲时会自动优先健康度更高的音源，并绕开连续报错的坏源。</div>';
}

function renderJobs(jobs) {
  const entries = Object.entries(jobs).filter(([, j]) => j && (j.running || j.message));
  const box = document.getElementById("job-box");
  if (!entries.length) { box.innerHTML = ""; return; }
  box.innerHTML = entries.map(([name, j]) => {
    const pct = j.total > 0 ? Math.round((j.done / j.total) * 100) : (j.running ? 30 : 100);
    const title = name === "discover" ? "发现新歌" : (name === "enrich" ? "标签补全" : name);
    return `
      <div class="job-box">
        <div style="display:flex;justify-content:space-between">
          <b>${esc(title)}：${j.running ? "后台运行中…" : (j.error ? "失败" : "已完成")}</b>
          <span class="muted num">${j.total ? `${j.done}/${j.total}` : ""}</span>
        </div>
        <div class="muted" style="margin-top:2px">${esc(j.error || j.message || "")}</div>
        ${j.running ? `<div class="progress-track" style="margin-top:6px"><div class="progress-fill" style="width:${pct}%"></div></div>` : ""}
      </div>`;
  }).join("");
}

async function loadStatus() {
  try {
    const s = await api("GET", "/api/status");
    applyStatus(s);
  } catch (_e) {}
}

// ---------- Actions ----------
async function toggleCollect() {
  const cur = Boolean(state.status && state.status.collecting);
  try {
    const r = await api("POST", "/api/collect", { on: !cur });
    showNote(`采集${r.collecting ? "已开始" : "已停止"}：${r.message}`, "ok");
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

async function syncLibrary() {
  try {
    const r = await api("POST", "/api/import", {});
    const src = Object.entries(r.sources || {}).map(([k, v]) => `${k} ${v}`).join("、");
    showNote(`已同步洛雪曲库：${r.tracks} 首、${r.playable} 条可精确播放（${src || "无"}）。`, "ok");
    await Promise.all([loadStatus(), browseCatalog(), syncQueueFromServer(false)]);
  } catch (e) { showNote(e.message, "bad"); }
}

async function triggerDiscover() {
  try {
    const r = await api("POST", "/api/discover", { async: true });
    showNote(r.started ? "已启动后台发现任务，完成后将自动刷新发现候选池。" : (r.message || "发现任务已在运行中。"), "ok");
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

async function triggerEnrich() {
  try {
    const r = await api("POST", "/api/enrich", { async: true });
    showNote(r.started ? "已启动后台艺人标签补全（不会卡顿页面）。" : (r.message || "标签补全任务已在运行中。"), "ok");
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

async function toggleNoise(kind) {
  const active = Boolean(state.status && (state.status.external_noise || []).includes(kind));
  try {
    await api("POST", "/api/noise", { kind, active: !active });
    await loadStatus();
  } catch (e) { showNote(e.message, "bad"); }
}

function exportEvents() { location.href = "/api/export"; }

// ---------- Real-time SSE with fallback polling ----------
function connectStream() {
  const pill = document.getElementById("sse-pill");
  if (typeof EventSource === "undefined") {
    pill.textContent = "轮询刷新";
    startPolling();
    return;
  }
  try {
    const es = new EventSource("/api/stream");
    state.sse = es;
    es.onopen = () => {
      pill.className = "pill ok";
      pill.innerHTML = '<span class="dot"></span>实时已连';
      stopPolling();
    };
    es.addEventListener("status", (ev) => {
      try { applyStatus(JSON.parse(ev.data)); } catch (_e) {}
    });
    es.onerror = () => {
      pill.className = "pill warn";
      pill.innerHTML = '<span class="dot"></span>重连中…';
      startPolling();
    };
  } catch (_e) {
    startPolling();
  }
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(loadStatus, 5000);
}

function stopPolling() {
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
}

// ---------- Boot ----------
document.getElementById("q").addEventListener("keydown", (e) => { if (e.key === "Enter") browseCatalog(); });
(async () => {
  // 带令牌链接打开后已经种下 HttpOnly Cookie，顺手把地址栏里的 token 去掉
  if (location.search && new URLSearchParams(location.search).has("token") && window.history && history.replaceState) {
    history.replaceState({}, "", location.pathname + location.hash);
  }
  renderSeeds();
  wirePlayerAudio();
  await loadStatus();
  await Promise.all([loadPrefs(), browseCatalog(), syncQueueFromServer(true), loadPlayer()]);
  connectStream();
})();
