/* Agent & Inference Dashboard — frontend.
 * Polls /api/summary every 2s and renders hardware, llama.cpp,
 * OpenCode sessions, and notifications. Vanilla JS, no dependencies.
 */

"use strict";

const POLL_MS = 2000;
const HISTORY_POLL_MS = 15000;
const HISTORY_PAGE_SIZE = 25;
const HISTORY_SEARCH_DEBOUNCE_MS = 350;
const ALERT_PREFERENCE_KEY = "agent-dashboard.alerts-enabled";
const QUESTION_SOUND_PREFERENCE_KEY = "agent-dashboard.question-sound-enabled";
const COMPLETION_SOUND_PREFERENCE_KEY = "agent-dashboard.completion-sound-enabled";
const MUTED_COMPLETIONS_PREFERENCE_KEY = "agent-dashboard.muted-completions";
const CARD_STATE_PREFERENCE_KEY = "agent-dashboard.card-state";
const FONT_SIZE_PREFERENCE_KEY = "agent-dashboard.font-scale";
const THEME_PREFERENCE_KEY = "agent-dashboard.theme";
const VIEW_MODE_PREFERENCE_KEY = "agent-dashboard.view-mode";
const mobileLayout = window.matchMedia("(max-width: 700px), (max-width: 980px) and (pointer: coarse)");
const LAST_ACTIONED_PREFERENCE_KEY = "agent-dashboard.last-actioned";
const STATUS_BLOCK_COUNT = 15;
const TRANSCRIPT_PAGE_SIZE = 20; // messages per /messages proxy page
const TRANSCRIPT_TOOL_OUTPUT_MAX = 8000; // chars shown per expanded tool call
const TRANSCRIPT_REFRESH_MS = 4000; // live-follow poll while a transcript is open
const TRANSCRIPT_AGENT_REFRESH_MS = 15000; // sync agent selection with other OpenCode clients
const TRANSCRIPT_FOLLOW_PX = 32; // "at the end" tolerance for following new messages
const TRANSCRIPT_STATUS_NOTICE_MS = 4000; // keep success feedback brief
const TRANSCRIPT_IMAGE_COUNT_MAX = 4;
const TRANSCRIPT_IMAGE_BYTES_MAX = 5 * 1024 * 1024;
const TRANSCRIPT_IMAGES_BYTES_MAX = 10 * 1024 * 1024;
const TRANSCRIPT_IMAGE_MIMES = new Set(["image/jpeg", "image/png", "image/webp"]);
const THEMES = new Set([
  "green", "amber", "black", "dark-grey", "lavender", "mint", "rose", "sky",
]);
const FONT_SIZE_MIN = 0.8;
const FONT_SIZE_MAX = 1.5;
const FONT_SIZE_STEP = 0.1;
const BASE_FONT_SIZE_PX = 14;
const QUESTION_SOUND_COOLDOWN_MS = 60 * 1000;
const NOTIFICATION_DISPLAY_MS = 30 * 1000;
const NOTES_STATUS_CLEAR_MS = 5000;
const SESSION_COMPLETED_FRESH_MS = 10 * 60 * 1000;
const SESSION_DONE_AFTER_MS = 24 * 60 * 60 * 1000;

let lastFetchOk = 0;
let backendOnline = true;
let alertsEnabled = false;
let questionSoundEnabled = true;
let completionSoundEnabled = true;
let fontScale = 1;
let alertAudio = null;
let soundBlockReason = "";
let lastDesktopNotificationAt = null;
let attentionAlertsInitialized = false;
const seenAttentionNotes = new Set();
const mutedCompletionKeys = new Set();
let activeQuestion = null;
let questionRequest = 0;
const sessionHistory = { items: [], total: 0, offset: 0, status: "", query: "", available: false };
const noteHistory = { items: [], total: 0, offset: 0, available: false, remote: false };
const costs = { month: "" }; // "" = the current month
const newSessionState = { connected: false, submitting: false, projects: [], selected: null, activeIndex: -1 };
let liveOpencode = null; // latest /api/summary opencode section, for the overlay
let liveNotes = []; // latest /api/summary notifications, for the live page
let liveNotifications = []; // latest /api/summary notifications, for the 'n' shortcut
let notesStatusTimer = null;
let historySearchTimer = null;
let compactView = false; // true while the compact touch-display view shows
let mobileRoute = { screen: "sessions" };
let mobileSessionsScroll = 0;
let mobileSessionsFocus = "";
const answeredMobileForms = new Set();
let compactSessionRows = []; // merged rows currently listed, newest first
let pendingQuestionBySession = new Map(); // session id -> pending question note
let pendingQuestionNotes = []; // pending forms available to the compact question pager
let lastActioned = null; // { id, row } — session the user last acted on
let workspaceRestorePending = false; // reopen lastActioned's conversation once in full view
let lastTodayData = null; // { today, month } for the compact usage line
let questionSettleTimer = null;
let transcript = null; // open session transcript and its per-session composer state
const transcriptDrafts = new Map(); // per-tab drafts, keyed by session ID
const transcriptSendAttempts = new Map(); // retain idempotency IDs across session switches
const transcriptCompactAttempts = new Map();
const transcriptCompactions = new Map(); // session id -> { since, knownIds }
let sessionFeedbackTimer = null;
let sessionDrag = null;
let touchSessionDrag = null;
let suppressSessionClick = null;

/* ---------- helpers ---------- */

const $ = (id) => document.getElementById(id);

function applyTheme(theme) {
  const selectedTheme = THEMES.has(theme) ? theme : "green";
  document.documentElement.dataset.theme = selectedTheme;
  return selectedTheme;
}

function initializeThemeControls() {
  let theme = "green";
  try {
    const savedTheme = window.localStorage.getItem(THEME_PREFERENCE_KEY);
    if (THEMES.has(savedTheme)) theme = savedTheme;
  } catch (err) {
    // Keep the default theme when browser storage is unavailable.
  }
  const select = $("theme-select");
  select.value = applyTheme(theme);
  select.addEventListener("change", () => {
    const selectedTheme = applyTheme(select.value);
    select.value = selectedTheme;
    const authGate = $("auth-gate");
    if (!authGate || authGate.hidden) {
      try {
        window.localStorage.setItem(THEME_PREFERENCE_KEY, selectedTheme);
      } catch (err) {
        // Keep the selected theme for this page when browser storage is unavailable.
      }
    }
  });
}

function applyFontScale(scale) {
  fontScale = Math.min(FONT_SIZE_MAX, Math.max(FONT_SIZE_MIN, scale));
  fontScale = Math.round(fontScale * 10) / 10;
  document.documentElement.style.fontSize = `${BASE_FONT_SIZE_PX * fontScale}px`;
  $("font-reset").textContent = `${Math.round(fontScale * 100)}%`;
  $("font-decrease").disabled = fontScale <= FONT_SIZE_MIN;
  $("font-increase").disabled = fontScale >= FONT_SIZE_MAX;
  $("font-reset").disabled = fontScale === 1;
}

function saveFontScale() {
  try {
    window.localStorage.setItem(FONT_SIZE_PREFERENCE_KEY, String(fontScale));
  } catch (err) {
    // Keep the selected size for this page when browser storage is unavailable.
  }
}

function initializeFontControls() {
  try {
    const savedScale = Number(window.localStorage.getItem(FONT_SIZE_PREFERENCE_KEY));
    if (Number.isFinite(savedScale) && savedScale >= FONT_SIZE_MIN && savedScale <= FONT_SIZE_MAX) {
      fontScale = savedScale;
    }
  } catch (err) {
    // Use the default size when browser storage is unavailable.
  }
  applyFontScale(fontScale);
  $("font-decrease").addEventListener("click", () => {
    applyFontScale(fontScale - FONT_SIZE_STEP);
    saveFontScale();
  });
  $("font-increase").addEventListener("click", () => {
    applyFontScale(fontScale + FONT_SIZE_STEP);
    saveFontScale();
  });
  $("font-reset").addEventListener("click", () => {
    applyFontScale(1);
    saveFontScale();
  });
}

const esc = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

const fmtTok = (n) => {
  if (n == null) return "—";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e5 ? 0 : 1) + "k";
  return String(n);
};

const fmtNum = (n, digits = 0) =>
  n == null || Number.isNaN(n) ? "—" : Number(n).toFixed(digits);

const fmtCost = (c) => {
  if (c == null || Number.isNaN(Number(c))) return "—";
  const value = Number(c);
  return "$" + value.toFixed(value >= 0.01 ? 2 : 4);
};

const fmtGB = (mb) => (mb / 1024).toFixed(mb / 1024 >= 10 ? 0 : 1);

const ago = (ts) => {
  if (!ts) return "—";
  const s = Math.max(0, (Date.now() - ts) / 1000);
  if (s < 5) return "now";
  if (s < 60) return Math.floor(s) + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return fmtDate(ts);
};

const MONTHS = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];
const MONTHS_SHORT = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];
/* Absolute date for items older than a day. */
const fmtDate = (ts) => {
  if (!ts) return "—";
  const d = new Date(ts);
  const label = `${MONTHS[d.getMonth()].slice(0, 3)} ${d.getDate()}`;
  return d.getFullYear() === new Date().getFullYear() ? label : `${label}, ${d.getFullYear()}`;
};

/* Short absolute time for transcript message headers ("Dec 14, 21:42"). */
const fmtTime = (ts) => {
  if (!ts) return "";
  const d = new Date(ts);
  return (
    `${MONTHS_SHORT[d.getMonth()]} ${d.getDate()}, ` +
    `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`
  );
};

const monthLabel = (key) => {
  const [year, month] = key.split("-").map(Number);
  return month >= 1 && month <= 12 ? `${MONTHS[month - 1]} ${year}` : key;
};

/* Short month + year for the collapsed usage summary line. */
const shortMonthLabel = (key) => {
  const [year, month] = key.split("-").map(Number);
  return month >= 1 && month <= 12 ? `${MONTHS_SHORT[month - 1]} ${year}` : key;
};

/* A completed session reads as fresh (blue) until the user views it or ten
 * minutes pass after its last update. A new run resets viewed state server-side. */
const isAgedCompleted = (s) => {
  if (s.status !== "completed") return false;
  const updated = s.updated_ms || s.updated || 0;
  return Boolean(s.viewed_ms) || Date.now() - updated >= SESSION_COMPLETED_FRESH_MS;
};

function isSessionDone(s) {
  if (s && s.done_state != null) return Number(s.done_state) === 1;
  if (
    !s || s.status === "working" || s.has_question ||
    pendingQuestionBySession.has(s.id) || sessionDraftExists(s.id)
  ) return false;
  const updated = Number(s.updated_ms || s.updated || s.created_ms || s.created || 0);
  return updated > 0 && Date.now() - updated >= SESSION_DONE_AFTER_MS;
}

function sessionDraftExists(sessionId) {
  const draft = transcriptDrafts.get(sessionId);
  return Boolean(
    draft && (
      (typeof draft === "string" ? draft : draft.text || "").trim() ||
      (typeof draft === "object" && Array.isArray(draft.images) && draft.images.length)
    )
  );
}

function updateSessionDraftIndicator(sessionId, draft = transcriptDrafts.get(sessionId)) {
  if (!sessionId) return;
  const hasDraft = Boolean(
    draft && (
      (typeof draft === "string" ? draft : draft.text || "").trim() ||
      (typeof draft === "object" && Array.isArray(draft.images) && draft.images.length)
    )
  );
  document.querySelectorAll(".session-card[data-session-id]").forEach((card) => {
    if (card.dataset.sessionId !== sessionId) return;
    const title = card.querySelector(".title, strong");
    if (!title) return;
    let indicator = card.querySelector(".session-draft-indicator");
    if (hasDraft && !indicator) {
      indicator = document.createElement("span");
      indicator.className = "session-draft-indicator";
      indicator.textContent = "✎ Draft";
      indicator.setAttribute("aria-label", "Unsent draft");
      indicator.title = "Unsent draft";
      title.insertAdjacentElement("afterend", indicator);
    } else if (!hasDraft && indicator) {
      indicator.remove();
    }
  });
}

const levelClass = (pct) => (pct == null ? "" : pct >= 90 ? "hot" : pct >= 75 ? "warn" : "");

const DAILY_USAGE_TARGET = 13;
const MONTHLY_USAGE_TARGET = 300;
const DAILY_USAGE_AMBER_MIN = 11.7;
const DAILY_USAGE_RED_MIN = 14.3;
const MONTHLY_USAGE_AMBER_MIN = 270;
const MONTHLY_USAGE_RED_MIN = 285;

const dailyUsageTone = (cost) =>
  cost > DAILY_USAGE_RED_MIN ? "hot" : cost >= DAILY_USAGE_AMBER_MIN ? "warn" : "";

const monthlyUsageTone = (cost) =>
  cost >= MONTHLY_USAGE_RED_MIN ? "hot" : cost >= MONTHLY_USAGE_AMBER_MIN ? "warn" : "";

const monthlyUsageDetail = (cost) => {
  const amount = Number(cost) || 0;
  return amount <= MONTHLY_USAGE_TARGET
    ? `${fmtCost(MONTHLY_USAGE_TARGET - amount)} remaining`
    : `${fmtCost(amount - MONTHLY_USAGE_TARGET)} over budget`;
};

const dailyUsageThresholdDetail =
  `daily target ${fmtCost(DAILY_USAGE_TARGET)} · amber ${fmtCost(DAILY_USAGE_AMBER_MIN)}–` +
  `${fmtCost(DAILY_USAGE_RED_MIN)} · red above ${fmtCost(DAILY_USAGE_RED_MIN)}`;

const monthlyUsageThresholdDetail =
  `amber at ${fmtCost(MONTHLY_USAGE_AMBER_MIN)} spent (10% remaining) · ` +
  `red at ${fmtCost(MONTHLY_USAGE_RED_MIN)} spent (5% remaining)`;

const monthlyBudgetHtml = (cost) => {
  const amount = Number(cost) || 0;
  const detail =
    `${fmtCost(MONTHLY_USAGE_TARGET)} monthly allotment · ${monthlyUsageDetail(amount)}`;
  const tooltip = `${detail} · ${monthlyUsageThresholdDetail}`;
  return `<span class="cost-budget-label" title="${esc(tooltip)}">` +
    `${esc(detail)}</span>` +
    miniBar((100 * amount) / MONTHLY_USAGE_TARGET, monthlyUsageTone(amount));
};

const bar = (pct) => {
  const width = pct == null ? 0 : Math.min(100, Math.max(0, pct));
  return `<div class="track"><div class="fill ${levelClass(pct)}" style="width:${width}%"></div></div>`;
};

const setPill = (id, ok, label, offlineText) => {
  const el = $(id);
  el.classList.toggle("ok", ok);
  el.classList.toggle("err", !ok);
  el.querySelector(".label").textContent = ok ? label : (offlineText || label + " offline");
};

/* ---------- renderers ---------- */

/* One-line summaries shown while a card is collapsed (W3C disclosure-card
 * pattern: keep enough context visible to decide whether to expand). Each
 * summary is a row of small bar graphs that shares the heading's single
 * line with the card title and the always right-aligned chevron. */

const miniBar = (pct, tone = null) => {
  const width = pct == null ? 0 : Math.min(100, Math.max(0, pct));
  const color = tone == null ? levelClass(pct) : tone;
  return `<span class="mini-track"><span class="mini-fill ${color}" style="width:${width}%"></span></span>`;
};

const miniStat = (label, pct, title, tone = null) =>
  `<span class="mini-stat"${title ? ` title="${esc(title)}"` : ""}>` +
  `<span class="mini-label">${label}</span>${miniBar(pct, tone)}</span>`;

const miniText = (text, title) =>
  `<span class="mini-text"${title ? ` title="${esc(title)}"` : ""}>${esc(text)}</span>`;

function hardwareSummaryHtml(hw) {
  const parts = [];
  const cpu = (hw && hw.cpu) || {};
  if (cpu.percent != null) parts.push(miniStat(`CPU ${fmtNum(cpu.percent, 0)}%`, cpu.percent));
  const ram = (hw && hw.ram) || {};
  if (ram.total_mb) parts.push(miniStat(`RAM ${fmtGB(ram.used_mb)}/${fmtGB(ram.total_mb)} GB`, ram.percent));
  const gpus = (hw && hw.gpus) || [];
  for (const gpu of gpus) {
    const detail = [
      gpu.name || "",
      gpu.temp_c != null ? `${fmtNum(gpu.temp_c)}°C` : "",
      gpu.power_w != null ? `${fmtNum(gpu.power_w)} W` : "",
    ].filter(Boolean).join(" · ");
    parts.push(miniStat(`GPU${gpu.index} ${fmtNum(gpu.util)}%`, gpu.util, detail));
    if (gpu.mem_percent != null) {
      parts.push(miniStat(`GPU${gpu.index} VRAM ${fmtGB(gpu.mem_used_mb)}/${fmtGB(gpu.mem_total_mb)} GB`, gpu.mem_percent));
    }
  }
  if (!gpus.length && hw && hw.gpu_error) parts.push(miniText("GPU unavailable", hw.gpu_error));
  return parts.length ? parts.join("") : miniText("collecting…");
}

function llamaSummaryHtml(llm) {
  if (!llm || !llm.connected) {
    const url = llm && llm.url ? ` at ${llm.url}` : "";
    return `<span class="mini-text err">${esc(`unreachable${url}`)}</span>`;
  }
  const parts = [];
  const status = llm.sleeping ? "sleeping" : llm.status || "ok";
  const model = llm.alias || llm.model || "";
  parts.push(miniText(status));
  if (model) parts.push(miniText(model, llm.model || model));
  const slotsPct = llm.slots_total ? (100.0 * llm.slots_processing) / llm.slots_total : null;
  parts.push(miniStat(`slots ${llm.slots_processing}/${llm.slots_total}`, slotsPct));
  const ctxPct = llm.ctx_total ? (100.0 * llm.ctx_used) / llm.ctx_total : null;
  parts.push(miniStat(`ctx ${fmtTok(llm.ctx_used)}/${fmtTok(llm.ctx_total)}`, ctxPct, `cached ${fmtTok(llm.cached_tokens)}`));
  parts.push(miniText(`${fmtNum(llm.gen_tok_s, 1)} tok/s out`));
  return parts.join("");
}

function renderHardware(hw) {
  $("hw-summary").innerHTML = hardwareSummaryHtml(hw);
  const parts = [];

  const cpu = hw.cpu || {};
  const cpuPct = cpu.percent;
  parts.push(`
    <div class="row">
      <div class="row-label">CPU</div>
      <div class="row-main">
        <div class="barline">
          <span class="val">${fmtNum(cpuPct, 1)}%</span>
          ${bar(cpuPct)}
          <span class="meta">${cpu.cores || "?"} cores · load ${fmtNum(cpu.load1, 2)}</span>
        </div>
      </div>
    </div>`);

  const ram = hw.ram || {};
  parts.push(`
    <div class="row">
      <div class="row-label">RAM</div>
      <div class="row-main">
        <div class="barline">
          <span class="val">${fmtGB(ram.used_mb)} / ${fmtGB(ram.total_mb)} GB</span>
          ${bar(ram.percent)}
          <span class="meta">${fmtNum(ram.percent, 0)}%</span>
        </div>
      </div>
    </div>`);

  const gpus = hw.gpus || [];
  for (const gpu of gpus) {
    const util = gpu.util;
    const memPct = gpu.mem_percent;
    const metaBits = [];
    if (gpu.temp_c != null) metaBits.push(`${fmtNum(gpu.temp_c)}°C`);
    if (gpu.power_w != null) metaBits.push(`${fmtNum(gpu.power_w)} W`);
    parts.push(`
      <div class="row">
        <div class="row-label">GPU ${gpu.index}</div>
        <div class="row-main">
          <div class="gpu-name">${esc(gpu.name)}</div>
          <div class="barline">
            <span class="val">${fmtNum(util)}% util</span>
            ${bar(util)}
            <span class="meta">${metaBits.join(" · ")}</span>
          </div>
          <div class="barline">
            <span class="val">VRAM ${fmtGB(gpu.mem_used_mb)} / ${fmtGB(gpu.mem_total_mb)} GB</span>
            ${bar(memPct)}
            <span class="meta">${fmtNum(memPct)}%</span>
          </div>
        </div>
      </div>`);
  }
  if (gpus.length === 0 && hw.gpu_error) {
    parts.push(`
      <div class="row na">
        <div class="row-label">GPU monitoring</div>
        <div class="row-main">Unavailable — ${esc(hw.gpu_error)}</div>
      </div>`);
  }
  $("hw").innerHTML = parts.join("");
}

function renderLlama(llm) {
  const el = $("llm");
  $("llm-summary").innerHTML = llamaSummaryHtml(llm);
  if (!llm || !llm.connected) {
    const url = llm && llm.url ? llm.url : "";
    el.innerHTML =
      `<div class="offline">llama.cpp unreachable` +
      (url ? ` at <span class="url">${esc(url)}</span>` : "") +
      `</div>`;
    return;
  }

  const ctxPct = llm.ctx_total ? (100.0 * llm.ctx_used) / llm.ctx_total : null;
  const alias = llm.alias || "";
  const model = llm.model || "";
  const stat = (k, v, sub, extra) => `
    <div class="stat"${extra ? ' style="grid-column:1/-1"' : ""}>
      <div class="k">${k}</div>
      <div class="v" title="${esc(v)}">${esc(v)}</div>
      ${sub ? `<div class="sub" title="${esc(sub)}">${esc(sub)}</div>` : ""}
      ${extra || ""}
    </div>`;

  const status = llm.sleeping ? "sleeping" : llm.status || "ok";
  el.innerHTML = `
    <div class="llm-grid">
      ${stat("Model", alias || model || "—", model && alias ? model : (llm.build || ""))}
      ${stat("Slots", `${llm.slots_processing} / ${llm.slots_total}`, "processing")}
      ${stat("Prompt", fmtNum(llm.prompt_tok_s, 1), "tok/s")}
      ${stat("Output", fmtNum(llm.gen_tok_s, 1), "tok/s")}
      ${stat(
        "Context",
        `${fmtTok(llm.ctx_used)} / ${fmtTok(llm.ctx_total)} tokens`,
        `cached ${fmtTok(llm.cached_tokens)} · ${fmtNum(ctxPct)}%`,
        bar(ctxPct)
      )}
      ${stat("Status", status, llm.sleeping ? "server idle-sleeping" : "")}
    </div>`;
}

/* ---------- compact view (short, wide touch displays) ---------- */

/* The compact view shows system stats and Agents & Sessions by default,
 * replacing stats with the active transcript or question workspace. */

function questionKey(sessionId, formId) {
  return `${sessionId}\u0000${formId}`;
}

function updatePendingQuestionMap(notes) {
  pendingQuestionBySession = new Map();
  const uniqueQuestions = new Map();
  for (const note of notes || []) {
    if (
      note.kind !== "question"
      || note.form_status !== "pending"
      || !note.session_id
      || !note.form_id
    ) continue;
    const key = questionKey(note.session_id, note.form_id);
    if (answeredMobileForms.has(key)) continue;
    if (!uniqueQuestions.has(key)) uniqueQuestions.set(key, note);
    if (!pendingQuestionBySession.has(note.session_id)) {
      pendingQuestionBySession.set(note.session_id, note);
    }
  }
  pendingQuestionNotes = [...uniqueQuestions.values()];
  updateCompactQuestionNavigation();
}

function updateQuestionStatusLocally(sessionId, formId, formStatus) {
  liveNotifications = (liveNotifications || []).map((note) =>
    note.session_id === sessionId && note.form_id === formId
      ? { ...note, form_status: formStatus }
      : note
  );
  updatePendingQuestionMap(liveNotifications);
}

function markQuestionAnsweredLocally(sessionId, formId) {
  updateQuestionStatusLocally(sessionId, formId, "answered");
}

function statusBlockClass(row) {
  // A pending question takes precedence over the session's underlying state.
  if (pendingQuestionBySession.has(row.id)) return "question";
  const status = row.deleted ? "deleted" : row.status || "idle";
  if (status === "working") return "working";
  if (status === "failed") return "failed";
  if (status === "completed") return isAgedCompleted(row) ? "viewed" : "completed";
  return "idle";
}

function statusBlocksHtml(rows) {
  const blocks = rows.slice(0, STATUS_BLOCK_COUNT).map((row) => {
    const status = row.deleted ? "deleted" : row.status || "idle";
    const state = pendingQuestionBySession.has(row.id) ? "Question" : status;
    const label = `${row.title || "(untitled)"} · ${state}${row.agent ? ` · ${row.agent}` : ""}`;
    const selected = lastActioned && lastActioned.id === row.id ? " selected" : "";
    return (
      `<button type="button" class="status-block ${statusBlockClass(row)}${selected}"` +
      ` data-session-id="${esc(row.id)}" title="${esc(label)}" aria-label="${esc(label)}"></button>`
    );
  });
  while (blocks.length < STATUS_BLOCK_COUNT) {
    blocks.push('<span class="status-block empty" aria-hidden="true"></span>');
  }
  return blocks.join("");
}

function findSessionRow(sessionId) {
  for (const row of compactSessionRows) {
    if (row.id === sessionId) return row;
  }
  const liveRows = (liveOpencode && liveOpencode.sessions) || [];
  for (const row of liveRows) {
    if (row.id === sessionId) return row;
  }
  return null;
}

function compactQuestionEntries() {
  const sessionOrder = new Map(
    compactSessionRows.map((row, index) => [row.id, index])
  );
  return pendingQuestionNotes
    .filter((note) => sessionOrder.has(note.session_id))
    .slice()
    .sort((a, b) => {
      const rowOrder = sessionOrder.get(a.session_id) - sessionOrder.get(b.session_id);
      if (rowOrder) return rowOrder;
      return (a.ts || 0) - (b.ts || 0);
    });
}

function updateCompactQuestionNavigation() {
  const navigation = $("compact-question-navigation");
  if (!navigation) return;
  const groups = [...$("question-fields").querySelectorAll(".question-field:not([hidden])")];
  const currentIndex = activeQuestion && groups.length
    ? Math.min(activeQuestion.currentFieldIndex || 0, groups.length - 1)
    : -1;
  const available = Boolean(
    activeQuestion && activeQuestion.inline && !activeQuestion.settled && groups.length > 1
  );
  navigation.hidden = !available;
  $("compact-question-position").textContent = currentIndex >= 0
    ? `${currentIndex + 1} / ${groups.length}`
    : "";
  $("compact-question-prev").disabled = Boolean(
    !activeQuestion || activeQuestion.submitting || currentIndex <= 0
  );
  $("compact-question-next").disabled = Boolean(
    !activeQuestion || activeQuestion.submitting || currentIndex < 0 || currentIndex >= groups.length - 1
  );
}

function navigateCompactQuestion(direction) {
  if (!activeQuestion || !activeQuestion.inline || activeQuestion.submitting) return;
  const groups = [...$("question-fields").querySelectorAll(".question-field:not([hidden])")];
  const nextIndex = (activeQuestion.currentFieldIndex || 0) + direction;
  if (nextIndex < 0 || nextIndex >= groups.length) return;
  activeQuestion.currentFieldIndex = nextIndex;
  renderQuestionPage();
  focusQuestionPage(groups[nextIndex]);
}

function focusQuestionPage(group) {
  if (isMobileCompact()) {
    $("question-form").querySelector(".question-content").scrollTop = 0;
    return; // Wait for the user to tap a field before opening the keyboard.
  }
  const firstControl = group && group.querySelector(".answer-card, input");
  if (firstControl) firstControl.focus();
}

function setQuestionPresentation(inline) {
  const host = $("compact-question-host");
  host.hidden = !inline;
  document.body.classList.toggle("compact-question-active", Boolean(inline));
  renderQuestionPage();
}

function renderCompactStatus() {
  const questionActive = Boolean(activeQuestion && activeQuestion.inline);
  renderCompactBlocks();
  const transcriptHost = $("compact-transcript-host");
  const transcriptWasVisible = !transcriptHost.hidden;
  const transcriptActive = Boolean(transcript && !questionActive &&
    (!isMobileCompact() || mobileRoute.screen === "workspace"));
  // The full view always shows the workspace; without a conversation it
  // explains what to select instead.
  const emptyActive = Boolean(!compactView && !questionActive && !transcript);
  $("status-detail-heading").textContent = questionActive
    ? "Pending question"
    : "Conversation";
  transcriptHost.hidden = !transcriptActive;
  $("workspace-empty").hidden = !emptyActive;
  $("transcript-choice-controls").hidden = !transcriptActive;
  if (!transcriptActive && transcript) {
    transcript.agentMenuOpen = false;
    transcript.modelMenuOpen = false;
    $("transcript-agent-menu").hidden = true;
    $("transcript-agent-toggle").setAttribute("aria-expanded", "false");
    $("transcript-model-menu").hidden = true;
    $("transcript-model-toggle").setAttribute("aria-expanded", "false");
  }
  $("compact-transcript-navigation").hidden = !transcriptActive;
  $("compact-question-host").hidden = !questionActive;
  if (transcriptActive) {
    syncTranscriptQuestionMarker(transcript);
    renderTranscriptActivity(transcript);
    const body = $("transcript-body");
    if (transcript.following) body.scrollTop = body.scrollHeight;
    else if (!transcriptWasVisible) body.scrollTop = transcript.scrollTop;
  }
  updateCompactQuestionNavigation();
  if (isMobileCompact()) renderMobileWorkspace();
}

function renderCompactBlocks() {
  $("status-blocks").innerHTML = statusBlocksHtml(compactSessionRows);
}

function renderCompactSystem(hw, llm) {
  $("compact-hw").innerHTML = hardwareSummaryHtml(hw);
  const today = lastTodayData || {};
  $("compact-today").innerHTML = todaySummaryHtml(today.today, today.month);
  $("mobile-usage-summary-values").textContent = today.today
    ? `${fmtCost(today.today.cost)} · ${fmtTok(today.today.tokens_in)} in · ${fmtTok(today.today.tokens_out)} out`
    : "Usage unavailable";
  $("mobile-idle-usage").hidden = !today.today || pendingQuestionNotes.length > 0 ||
    ((liveOpencode && liveOpencode.sessions) || []).some((row) => row.status === "working");
  // llama.cpp earns space only while it is reachable; the whole section
  // drops out (no blank gap) when it is not.
  const connected = Boolean(llm && llm.connected);
  $("compact-llm-section").hidden = !connected;
  if (connected) $("compact-llm").innerHTML = llamaSummaryHtml(llm);
}

/* Remember the most recently opened session across reloads. */
function loadLastActioned() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(LAST_ACTIONED_PREFERENCE_KEY));
    if (saved && typeof saved.id === "string") lastActioned = saved;
  } catch (err) {
    // Storage may be unavailable; the card starts empty.
  }
}

function saveLastActioned() {
  try {
    window.localStorage.setItem(LAST_ACTIONED_PREFERENCE_KEY, JSON.stringify(lastActioned));
  } catch (err) {
    // Keep the selection for this page load only.
  }
}

function renderSessionSelection() {
  // Both lists bake the selection into their row HTML at render time; this
  // refreshes the highlight immediately after an explicit selection.
  for (const list of [$("sessions"), $("compact-sessions")]) {
    for (const item of list.querySelectorAll("li")) {
      const card = item.querySelector(".session-card[data-session-id]");
      item.classList.toggle(
        "selected",
        Boolean(card && lastActioned && card.dataset.sessionId === lastActioned.id)
      );
    }
  }
}

function selectLastActioned(sessionId) {
  if (!sessionId) return;
  workspaceRestorePending = false;
  const row = findSessionRow(sessionId);
  if (row) {
    lastActioned = { id: sessionId, row };
  } else if (!lastActioned || lastActioned.id !== sessionId) {
    lastActioned = { id: sessionId };
  }
  saveLastActioned();
  renderSessionSelection();
  renderCompactStatus();
}

/* One tap from either session-list affordance opens the question or
 * conversation in the shared workspace. Tapping the selected conversation
 * again returns to the empty workspace; completed sessions are marked viewed
 * consistently. */
function openSessionFromList(sessionId) {
  if (!sessionId) return;
  const note = pendingQuestionBySession.get(sessionId);
  if (note) {
    openQuestion(note.session_id, note.form_id);
    return;
  }
  if (document.body.classList.contains("compact-question-active")) closeQuestion();
  const row = findSessionRow(sessionId);
  if (transcript && transcript.sessionId === sessionId) {
    closeTranscript();
    return;
  }
  selectLastActioned(sessionId);
  if (row && !row.deleted && row.status === "completed") markSessionViewed(sessionId);
  if (row && row.deleted) {
    if (transcript) closeTranscript();
    return;
  }
  openTranscript(sessionId);
}

function handleCompactSessionSelectClick(event) {
  const card = event.target.closest(".session-card[data-session-id]");
  if (!card) return;
  event.preventDefault();
  const sessionId = card.dataset.sessionId;
  if (isMobileCompact()) {
    const pending = pendingQuestionBySession.get(sessionId);
    openMobileRoute({ screen: "workspace", sessionId, formId: pending && pending.form_id });
    return;
  }
  openSessionFromList(sessionId);
}

function handleStatusBlockClick(event) {
  const block = event.target.closest(".status-block[data-session-id]");
  if (!block) return;
  openSessionFromList(block.dataset.sessionId);
}

/* ---------- compact view: session transcript and reply composer ---------- */

/* Tapping a session row or status square opens its OpenCode conversation in
 * the left two-thirds (the same workspace used for inline questions).
 * Messages are fetched one page at a time through the dashboard proxy and
 * rendered as untrusted input; nothing is stored in the dashboard. Replies
 * and context actions also go through narrow authenticated proxies. Load
 * older pages back through history with the cursor OpenCode provides.
 * While a pending question is open the transcript merely hides — closing
 * the question restores it at the same scroll position. */

function transcriptEndpoint(sessionId) {
  return `/api/opencode/session/${encodeURIComponent(sessionId)}/messages`;
}

function transcriptActionEndpoint(sessionId, action) {
  return `/api/opencode/session/${encodeURIComponent(sessionId)}/${action}`;
}

function transcriptActionId() {
  const random = window.crypto && typeof window.crypto.randomUUID === "function"
    ? window.crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  return `msg_${random}`;
}

function transcriptDraft(t) {
  const draft = {
    text: $("transcript-prompt").value,
    images: t.images.slice(),
  };
  transcriptDrafts.set(t.sessionId, draft);
  updateSessionDraftIndicator(t.sessionId, draft);
}

function transcriptDraftMatchesAttempt(t, attempt) {
  return $("transcript-prompt").value === attempt.text &&
    t.images.length === attempt.files.length &&
    t.images.every((image, index) =>
      image.id === attempt.files[index].id &&
      image.data === attempt.files[index].data
    );
}

function readTranscriptImage(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve(reader.result));
    reader.addEventListener("error", () => reject(new Error("Could not read pasted screenshot.")));
    reader.readAsDataURL(file);
  });
}

function transcriptModelBlocksImages(t) {
  const ref = currentTranscriptModelRef(t);
  if (!ref || typeof ref.providerID !== "string" ||
      ref.providerID.toLocaleLowerCase() !== "enmaas") return false;
  const model = currentTranscriptModel(t);
  const identity = [ref.id, model && model.modelID, model && model.name]
    .filter((value) => typeof value === "string")
    .join(" ")
    .toLocaleLowerCase()
    .replace(/[^a-z0-9]+/g, "-");
  return identity.includes("glm-5-3");
}

async function pasteTranscriptImages(event) {
  const t = transcript;
  if (!t || t.sending || (t.sendAttempt && t.sendAttempt.uncertain)) return;
  const items = Array.from(event.clipboardData && event.clipboardData.items || []);
  const images = items
    .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
    .map((item) => item.getAsFile())
    .filter(Boolean);
  if (!images.length) return;
  event.preventDefault();
  if (t.pasting) {
    t.composeStatus = "Finishing the current screenshot paste…";
    renderTranscriptComposer(t);
    return;
  }
  const clipboardText = event.clipboardData.getData("text/plain");
  if (clipboardText) {
    const textarea = $("transcript-prompt");
    const start = textarea.selectionStart;
    const end = textarea.selectionEnd;
    textarea.setRangeText(clipboardText, start, end, "end");
    transcriptDraft(t);
  }

  if (transcriptModelBlocksImages(t)) {
    t.composeStatus =
      "EnMaaS GLM 5.3 does not support images. Choose a vision-capable model to paste a screenshot.";
    transcriptDraft(t);
    renderTranscriptComposer(t);
    return;
  }

  t.pasting = true;
  renderTranscriptComposer(t);
  try {
    for (const file of images) {
      if (!TRANSCRIPT_IMAGE_MIMES.has(file.type)) {
        t.composeStatus = "Paste a PNG, JPEG, or WebP screenshot.";
        continue;
      }
      if (file.size <= 0 || file.size > TRANSCRIPT_IMAGE_BYTES_MAX) {
        t.composeStatus = "Each screenshot must be 5 MiB or smaller.";
        continue;
      }
      if (t.images.length >= TRANSCRIPT_IMAGE_COUNT_MAX) {
        t.composeStatus = `Attach up to ${TRANSCRIPT_IMAGE_COUNT_MAX} screenshots per reply.`;
        break;
      }
      const total = t.images.reduce((sum, image) => sum + image.size, 0);
      if (total + file.size > TRANSCRIPT_IMAGES_BYTES_MAX) {
        t.composeStatus = "Screenshots must total 10 MiB or less.";
        break;
      }
      try {
        const data = await readTranscriptImage(file);
        if (transcript !== t) return;
        t.images.push({
          id: transcriptActionId(),
          data,
          mime: file.type,
          name: (file.name || `Screenshot.${file.type.split("/")[1]}`)
            .replace(/[\u0000-\u001f\u007f]/g, "")
            .slice(0, 200),
          size: file.size,
        });
        t.composeStatus = "Screenshot ready to send.";
      } catch (error) {
        t.composeStatus = error.message;
      }
    }
  } finally {
    t.pasting = false;
    if (transcript === t) {
      transcriptDraft(t);
      renderTranscriptComposer(t);
    }
  }
}

function openTranscript(sessionId, openUrl = "") {
  if (!sessionId) return;
  if (transcript) {
    if (transcript.refreshTimer) clearInterval(transcript.refreshTimer);
    clearTranscriptStatusTimers(transcript);
    if (transcript.sessionId !== sessionId) {
      transcriptDraft(transcript);
    }
  }
  const compactState = transcriptCompactions.get(sessionId);
  const draft = transcriptDrafts.get(sessionId) || { text: "", images: [] };
  const sendAttempt = transcriptSendAttempts.get(sessionId) || null;
  transcript = {
    sessionId,
    messages: [],
    olderCursor: null,
    loadingOlder: false,
    refreshing: false,
    following: true,
    scrollTop: 0,
    refreshTimer: null,
    error: "",
    agents: [],
    agentId: "",
    currentAgentId: "",
    models: [],
    modelRef: null,
    manualModelOverride: false,
    modelSyncError: "",
    agentLoading: true,
    agentError: "",
    modelError: "",
    agentStatus: "",
    modelStatus: "",
    statusErrors: {},
    agentMenuOpen: false,
    agentSwitching: false,
    modelSwitching: false,
    refreshingChoices: false,
    lastChoicesRefresh: 0,
    pendingAgentId: "",
    modelSearch: "",
    modelMenuOpen: false,
    modelActiveIndex: -1,
    sending: Boolean(sendAttempt && sendAttempt.inFlight),
    pasting: false,
    sendAttempt,
    images: Array.isArray(draft.images) ? draft.images.slice() : [],
    composeStatus: "",
    compacting: false,
    compactAttempt: transcriptCompactAttempts.get(sessionId) || null,
    compactQueuedSince: compactState ? compactState.since : 0,
    compactKnownIds: new Set(compactState ? compactState.knownIds : []),
    compactStatus: "",
  };
  const row = findSessionRow(sessionId);
  const openLink = $("transcript-open");
  if (openLink) {
    // Sessions without a web URL (e.g. deleted rows) keep the escape hatch
    // out of the header rather than pointing it at the dashboard root.
    const sessionUrl = (row && row.open_url) || openUrl;
    openLink.hidden = !sessionUrl;
    openLink.href = sessionUrl || "#";
  }
  $("transcript-body").innerHTML = '<div class="compact-hint">Loading conversation…</div>';
  $("transcript-prompt").value = typeof draft === "string" ? draft : draft.text || "";
  renderTranscriptComposer(transcript);
  document.body.classList.add("compact-transcript-active");
  renderCompactStatus();
  void fetchTranscriptPage(transcript, null);
  void fetchTranscriptChoices(transcript);
  transcript.refreshTimer = setInterval(
    () => void refreshTranscript(transcript),
    TRANSCRIPT_REFRESH_MS
  );
}

function closeTranscript() {
  if (!transcript) return;
  if (transcript.refreshTimer) clearInterval(transcript.refreshTimer);
  clearTranscriptStatusTimers(transcript);
  transcriptDraft(transcript);
  transcript.agentMenuOpen = false;
  transcript.modelMenuOpen = false;
  transcript = null;
  document.body.classList.remove("compact-transcript-active");
  renderCompactStatus();
}

function closeTranscriptFromControl() {
  closeTranscript();
  (compactView ? $("compact-sessions-title") : $("sessions-title")).focus();
}

function transcriptAgentModel(t, agentId = t.agentId) {
  const agent = t.agents.find((item) => item.id === agentId);
  return agent && agent.model && typeof agent.model.id === "string" &&
    typeof agent.model.providerID === "string"
    ? agent.model
    : null;
}

function sameTranscriptModel(first, second) {
  return Boolean(
    first && second && first.id === second.id && first.providerID === second.providerID &&
    (first.variant || "") === (second.variant || "")
  );
}

function currentTranscriptModelRef(t) {
  return t.modelRef || transcriptAgentModel(t);
}

function currentTranscriptModel(t) {
  const ref = currentTranscriptModelRef(t);
  if (!ref) return null;
  return t.models.find((model) =>
    model.id === ref.id && model.providerID === ref.providerID
  ) || null;
}

function renderTranscriptAgentOptions(t) {
  const list = $("transcript-agent-options");
  if (!list) return;
  if (!t.agents.length) {
    list.innerHTML = '<li class="transcript-choice-empty" role="option" aria-disabled="true">' +
      (t.agentLoading ? "Loading agents…" : t.agentError || "No agents available") +
      "</li>";
    return;
  }
  list.innerHTML = t.agents.map((agent, index) => {
    const selected = t.agentId === agent.id;
    const detail = agent.mode || "primary";
    return (
      `<li role="presentation"><button type="button" class="transcript-agent-option"` +
      ` role="option" aria-selected="${selected ? "true" : "false"}"` +
      ` data-agent-index="${index}"><span class="transcript-agent-option-name">` +
      `${esc(agent.name)}</span><span class="transcript-agent-option-detail">` +
      `${esc(detail)}</span></button></li>`
    );
  }).join("");
}

function renderTranscriptModelOptions(t) {
  const list = $("transcript-model-options");
  if (!list) return;
  const query = t.modelSearch.trim().toLocaleLowerCase();
  const matches = t.models
    .map((model, index) => ({ model, index }))
    .filter(({ model }) => {
      const haystack = `${model.name} ${model.providerID} ${model.modelID} ${model.id}`;
      return !query || haystack.toLocaleLowerCase().includes(query);
    });
  if (!matches.length) {
    list.innerHTML = '<li class="transcript-model-empty" role="option" aria-disabled="true">' +
      (t.models.length ? "No matching models" : "No models available") +
      "</li>";
    return;
  }
  const currentModel = currentTranscriptModelRef(t);
  list.innerHTML = matches.map(({ model, index }) => {
    const selected = currentModel &&
      currentModel.id === model.id && currentModel.providerID === model.providerID;
    const detail = `${model.providerID} · ${model.modelID || model.id}`;
    return (
      `<li role="presentation"><button type="button" class="transcript-model-option"` +
      ` role="option" aria-selected="${selected ? "true" : "false"}"` +
      ` data-model-index="${index}"><span class="transcript-model-option-name">` +
      `${esc(model.name)}</span><span class="transcript-model-option-detail">` +
      `${esc(detail)}</span></button></li>`
    );
  }).join("");
}

function renderTranscriptActivity(t) {
  if (transcript !== t) return;
  const spinner = $("transcript-activity-spinner");
  const using = $("transcript-using-status");
  if (!spinner || !using) return;
  if (!spinner.childElementCount) {
    const cells = [];
    for (let y = 0; y < 5; y += 1) {
      for (let x = 0; x < 5; x += 1) {
        const cell = document.createElement("span");
        const dx = x - 2;
        const dy = y - 2;
        if (dx || dy) {
          const angle = (Math.atan2(dx, -dy) / (2 * Math.PI) + 1) % 1;
          cell.style.setProperty("--delay", `${(angle * 1.8).toFixed(3)}s`);
        } else {
          cell.className = "transcript-spinner-center";
        }
        cells.push(cell);
      }
    }
    spinner.replaceChildren(...cells);
  }
  const row = findSessionRow(t.sessionId);
  const running = Boolean(
    row && row.status === "working" && !pendingQuestionBySession.has(t.sessionId)
  );
  const notice = transcriptNoticeMessage(t);
  const activity = running
    ? "OpenCode is working"
    : t.agentId
      ? "Ready to reply"
      : "Choose an agent";
  using.textContent = notice
    ? running
      ? `${activity} · ${notice}`
      : notice
    : activity;
  using.title = using.textContent;
  spinner.hidden = !running;
  spinner.title = running ? "OpenCode is working" : "";
}

function transcriptNoticeMessage(t) {
  return t.modelSyncError || t.agentError || t.modelError ||
    t.statusErrors.agentStatus || t.statusErrors.modelStatus ||
    t.statusErrors.compactStatus ||
    (t.modelSwitching && t.modelStatus) ||
    (t.agentSwitching && t.agentStatus) ||
    t.modelStatus || t.agentStatus || t.compactStatus || "";
}

function setTranscriptStatus(t, field, message, transient = false, error = false) {
  const timerField = `${field}Timer`;
  if (t[timerField]) clearTimeout(t[timerField]);
  t[timerField] = null;
  t[field] = message;
  t.statusErrors[field] = error && message ? message : "";
  if (!transient || !message) return;
  t[timerField] = setTimeout(() => {
    t[timerField] = null;
    if (transcript !== t || t[field] !== message) return;
    t[field] = "";
    renderTranscriptComposer(t);
  }, TRANSCRIPT_STATUS_NOTICE_MS);
}

function clearTranscriptStatusTimers(t) {
  ["agentStatus", "modelStatus", "compactStatus"].forEach((field) => {
    const timerField = `${field}Timer`;
    if (t[timerField]) clearTimeout(t[timerField]);
    t[timerField] = null;
  });
}

function renderTranscriptAttachments(t) {
  const host = $("transcript-attachments");
  if (!host || !t) return;
  host.replaceChildren();
  host.hidden = !t.images.length;
  t.images.forEach((image) => {
    const card = document.createElement("div");
    card.className = "transcript-attachment";
    const preview = document.createElement("img");
    preview.src = image.data;
    preview.alt = image.name || "Pasted screenshot";
    const detail = document.createElement("span");
    detail.className = "transcript-attachment-name";
    detail.textContent = `${image.name || "Screenshot"} · ${fmtTok(image.size)} bytes`;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "transcript-attachment-remove";
    remove.dataset.attachmentId = image.id;
    remove.textContent = "×";
    remove.setAttribute("aria-label", `Remove ${image.name || "pasted screenshot"}`);
    remove.disabled = t.sending || Boolean(t.sendAttempt && t.sendAttempt.uncertain);
    card.append(preview, detail, remove);
    host.append(card);
  });
}

function renderTranscriptComposer(t) {
  if (transcript !== t) return;
  const agentToggle = $("transcript-agent-toggle");
  const agentLabel = $("transcript-agent-label");
  const agentMenu = $("transcript-agent-menu");
  const modelToggle = $("transcript-model-toggle");
  const modelLabel = $("transcript-model-label");
  const modelMenu = $("transcript-model-menu");
  const modelSearch = $("transcript-model-search");
  const modelDefault = $("transcript-model-default");
  const modelMenuStatus = $("transcript-model-menu-status");
  const textarea = $("transcript-prompt");
  const resizeHandle = $("transcript-prompt-resize");
  const send = $("transcript-send");
  const compact = $("transcript-compact");
  if (
    !agentToggle || !agentLabel || !agentMenu || !modelToggle || !modelLabel ||
    !modelMenu || !modelDefault || !modelMenuStatus || !textarea || !resizeHandle ||
    !send || !compact
  ) return;

  const selectedAgent = t.agents.find(
    (agent) => agent.id === (t.agentId || t.currentAgentId)
  );
  if (t.agentSwitching) agentLabel.textContent = "Switching…";
  else if (selectedAgent) agentLabel.textContent = selectedAgent.name;
  else if (t.currentAgentId) agentLabel.textContent = t.currentAgentId;
  else if (t.agentLoading) agentLabel.textContent = "Loading…";
  else if (t.agentError) agentLabel.textContent = "Unavailable";
  else agentLabel.textContent = "Select agent";
  agentToggle.setAttribute("aria-label", `Session agent: ${agentLabel.textContent}. Choose agent`);
  agentToggle.title = selectedAgent
    ? `${selectedAgent.name} (${selectedAgent.id})`
    : agentLabel.textContent;
  agentToggle.disabled =
    t.agentLoading || Boolean(t.agentError) || !t.agents.length ||
    t.agentSwitching || t.modelSwitching || t.sending || t.compacting;
  agentToggle.setAttribute("aria-expanded", String(t.agentMenuOpen));
  agentMenu.hidden = !t.agentMenuOpen;
  renderTranscriptAgentOptions(t);

  const selectedModel = currentTranscriptModel(t);
  const agentDefaultModel = transcriptAgentModel(t);
  const modelRef = currentTranscriptModelRef(t);
  const canRestoreAgentModel = Boolean(
    agentDefaultModel && (t.manualModelOverride || t.modelSyncError)
  );
  const modelDisplay = selectedModel
    ? selectedModel.name
      : modelRef
        ? `${modelRef.providerID}/${modelRef.id}`
        : "No model selected";
  modelLabel.textContent = t.modelSwitching
    ? "Switching…"
    : modelDisplay;
  modelToggle.setAttribute("aria-label", `Session model: ${modelLabel.textContent}. Choose model`);
  const modelDetails = selectedModel
    ? `${selectedModel.providerID}/${selectedModel.modelID || selectedModel.id}`
    : modelDisplay;
  modelToggle.disabled =
    t.agentLoading ||
    ((Boolean(t.modelError) || !t.models.length) && !canRestoreAgentModel) ||
    t.agentSwitching || t.modelSwitching || t.sending || t.compacting;
  modelToggle.title = t.manualModelOverride
    ? `Model override: ${modelDetails}`
    : `Override model (currently ${modelDetails})`;
  modelToggle.setAttribute("aria-pressed", String(t.manualModelOverride));
  modelToggle.setAttribute("aria-expanded", String(t.modelMenuOpen));
  modelMenu.hidden = !t.modelMenuOpen;
  if (modelSearch && modelSearch.value !== t.modelSearch) modelSearch.value = t.modelSearch;
  if (modelDefault) {
    modelDefault.hidden = !canRestoreAgentModel;
    modelDefault.disabled = t.modelSwitching || t.agentSwitching || t.sending;
  }
  if (modelMenuStatus) {
    modelMenuStatus.textContent = t.modelStatus ||
      (t.manualModelOverride
        ? `Override active: ${modelDisplay}`
        : agentDefaultModel
          ? `Agent changes use their configured model when available. Current: ${modelDisplay}.`
          : `This agent has no configured model. Current: ${modelDisplay}; choose an override if needed.`);
  }
  renderTranscriptModelOptions(t);

  const uncertainSend = Boolean(t.sendAttempt && t.sendAttempt.uncertain);
  const canRetryUnchanged = !uncertainSend || transcriptDraftMatchesAttempt(t, t.sendAttempt);
  textarea.disabled = uncertainSend;
  resizeHandle.setAttribute("aria-disabled", String(textarea.disabled));
  resizeHandle.tabIndex = textarea.disabled ? -1 : 0;
  updateTranscriptPromptResizeValue();
  renderTranscriptSendLabel(t);
  send.disabled =
    t.agentLoading || Boolean(t.agentError) || Boolean(t.modelSyncError) ||
    !t.agents.length || !t.agentId || t.agentSwitching || t.modelSwitching ||
    t.sending || t.pasting ||
    (!textarea.value.trim() && !t.images.length) ||
    (uncertainSend && !canRetryUnchanged);
  renderTranscriptAttachments(t);
  compact.disabled = t.compacting || Boolean(t.compactQueuedSince);
  compact.textContent = t.compacting
    ? "Compacting…"
    : t.compactQueuedSince
      ? "Compaction queued"
      : t.compactAttempt && t.compactAttempt.uncertain
        ? "Retry compact"
        : "Compact";
  $("transcript-compose-status").textContent = t.composeStatus || "";
  renderTranscriptActivity(t);
  if (t.agentMenuOpen) positionTranscriptChoiceMenu("agent");
  if (t.modelMenuOpen) positionTranscriptChoiceMenu("model");
}

function transcriptPromptResizeBounds(textarea) {
  const style = window.getComputedStyle(textarea);
  const minHeight = Number.parseFloat(style.minHeight);
  const maxHeight = Number.parseFloat(style.maxHeight);
  const safeMin = Number.isFinite(minHeight) ? minHeight : 58;
  return {
    minHeight: safeMin,
    maxHeight: Number.isFinite(maxHeight) ? Math.max(safeMin, maxHeight) : 320,
  };
}

function clampTranscriptPromptHeight(height, minHeight, maxHeight) {
  return Math.min(Math.max(height, minHeight), Math.max(minHeight, maxHeight));
}

function transcriptPromptHeightAfterDrag(startHeight, startY, currentY, minHeight, maxHeight) {
  return clampTranscriptPromptHeight(
    startHeight + startY - currentY,
    minHeight,
    maxHeight,
  );
}

function updateTranscriptPromptResizeValue(clampCurrent = false) {
  const textarea = $("transcript-prompt");
  const handle = $("transcript-prompt-resize");
  if (!textarea || !handle) return;

  const { minHeight, maxHeight } = transcriptPromptResizeBounds(textarea);
  handle.setAttribute("aria-valuemin", String(Math.round(minHeight)));
  handle.setAttribute("aria-valuemax", String(Math.round(maxHeight)));

  const currentHeight = textarea.getBoundingClientRect().height;
  if (currentHeight <= 0) return;
  const height = clampTranscriptPromptHeight(currentHeight, minHeight, maxHeight);
  if (clampCurrent && Math.abs(height - currentHeight) > 1) {
    textarea.style.height = `${Math.round(height)}px`;
  }
  const value = Math.round(height);
  handle.setAttribute("aria-valuenow", String(value));
  handle.setAttribute("aria-valuetext", `${value} pixels high`);
}

function setTranscriptPromptHeight(height) {
  const textarea = $("transcript-prompt");
  if (!textarea) return;
  const { minHeight, maxHeight } = transcriptPromptResizeBounds(textarea);
  const value = Math.round(
    clampTranscriptPromptHeight(height, minHeight, maxHeight),
  );
  textarea.style.height = `${value}px`;
  updateTranscriptPromptResizeValue();
}

function initializeTranscriptPromptResize() {
  const textarea = $("transcript-prompt");
  const handle = $("transcript-prompt-resize");
  if (!textarea || !handle || handle.dataset.resizeInitialized === "true") return;
  handle.dataset.resizeInitialized = "true";

  let drag = null;
  const stopDragging = (event) => {
    if (!drag || (event && event.pointerId !== drag.pointerId)) return;
    drag = null;
    window.removeEventListener("pointermove", onPointerMove);
    window.removeEventListener("pointerup", stopDragging);
    window.removeEventListener("pointercancel", stopDragging);
  };
  const onPointerMove = (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    event.preventDefault();
    const { minHeight, maxHeight } = transcriptPromptResizeBounds(textarea);
    setTranscriptPromptHeight(
      transcriptPromptHeightAfterDrag(
        drag.startHeight,
        drag.startY,
        event.clientY,
        minHeight,
        maxHeight,
      ),
    );
  };

  handle.addEventListener("pointerdown", (event) => {
    if (
      handle.getAttribute("aria-disabled") === "true" ||
      !event.isPrimary ||
      event.button !== 0
    ) {
      return;
    }
    event.preventDefault();
    handle.focus({ preventScroll: true });
    drag = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startHeight: textarea.getBoundingClientRect().height,
    };
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", stopDragging);
    window.addEventListener("pointercancel", stopDragging);
  });

  handle.addEventListener("keydown", (event) => {
    if (handle.getAttribute("aria-disabled") === "true") return;
    const { minHeight, maxHeight } = transcriptPromptResizeBounds(textarea);
    const currentHeight = textarea.getBoundingClientRect().height;
    let nextHeight;
    switch (event.key) {
      case "ArrowUp":
        nextHeight = currentHeight + 16;
        break;
      case "ArrowDown":
        nextHeight = currentHeight - 16;
        break;
      case "PageUp":
        nextHeight = currentHeight + 64;
        break;
      case "PageDown":
        nextHeight = currentHeight - 64;
        break;
      case "Home":
        nextHeight = minHeight;
        break;
      case "End":
        nextHeight = maxHeight;
        break;
      default:
        return;
    }
    event.preventDefault();
    setTranscriptPromptHeight(nextHeight);
  });

  updateTranscriptPromptResizeValue(true);
  window.addEventListener("resize", () => updateTranscriptPromptResizeValue(true));
  if (window.visualViewport) {
    window.visualViewport.addEventListener(
      "resize",
      () => updateTranscriptPromptResizeValue(true),
    );
  }
}

function renderTranscriptSendLabel(t) {
  const mobile = isMobileCompact();
  const row = findSessionRow(t.sessionId);
  const queue = mobile && row && row.status === "working" &&
    $("transcript-prompt").value.trim() !== "/compact";
  const uncertain = Boolean(t.sendAttempt && t.sendAttempt.uncertain);
  const label = t.sending ? "Sending…" : uncertain ? "Retry send" : queue ? "Queue reply" : "Send";
  const mobileLabel = $("transcript-send-label");
  if (mobileLabel.textContent !== label) mobileLabel.textContent = label;
  const button = $("transcript-send");
  button.setAttribute("aria-label", mobile ? label : t.sending ? "Sending reply" : uncertain ? "Retry reply" : "Send reply");
  button.title = t.sending
    ? "Sending reply to OpenCode…"
    : uncertain
      ? "Retry this reply with the same request ID"
      : mobile ? label : "Enter to send · Shift+Enter for a new line";
}

async function fetchTranscriptChoices(t) {
  try {
    const response = await fetch(
      transcriptActionEndpoint(t.sessionId, "choices"),
      { cache: "no-store" }
    );
    const payload = await response.json();
    if (transcript !== t) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(payload.error || "Could not load session choices.");
    t.agents = Array.isArray(payload.agents)
      ? payload.agents.filter((agent) =>
        agent && typeof agent.id === "string" && typeof agent.name === "string"
      )
      : [];
    t.currentAgentId = typeof payload.agent === "string" ? payload.agent : "";
    t.agentId =
      t.currentAgentId && t.agents.some((agent) => agent.id === t.currentAgentId)
        ? t.currentAgentId
        : "";
    t.models = Array.isArray(payload.models)
      ? payload.models.filter((model) =>
        model && typeof model.id === "string" &&
        typeof model.providerID === "string" && typeof model.name === "string"
      )
      : [];
    t.modelRef = payload.model &&
      typeof payload.model.id === "string" &&
      typeof payload.model.providerID === "string"
        ? payload.model
        : null;
    const configuredModel = transcriptAgentModel(t);
    t.manualModelOverride = Boolean(
      t.modelRef && configuredModel && !sameTranscriptModel(t.modelRef, configuredModel)
    );
    t.agentError = "";
    t.modelError = typeof payload.model_error === "string" ? payload.model_error : "";
    setTranscriptStatus(
      t,
      "agentStatus",
      t.agents.length
        ? t.agentId
          ? ""
          : "Choose an available primary agent before sending."
        : "OpenCode has no selectable primary agents for this project.",
      false,
      !t.agentId
    );
    const noSelectableModels = !t.modelError && !t.models.length;
    setTranscriptStatus(
      t,
      "modelStatus",
      noSelectableModels
        ? "No selectable models were found for this project."
        : "",
      false,
      noSelectableModels
    );
  } catch (error) {
    if (transcript !== t) return;
    t.agentError = error.message || "Could not load session choices.";
    t.modelError = t.agentError;
    setTranscriptStatus(t, "agentStatus", "");
  } finally {
    if (transcript === t) {
      t.agentLoading = false;
      t.lastChoicesRefresh = Date.now();
      renderTranscriptComposer(t);
    }
  }
}

async function refreshTranscriptChoices(t) {
  if (
    transcript !== t ||
    t.agentLoading ||
    t.agentSwitching ||
    t.modelSwitching ||
    t.refreshingChoices ||
    t.agentMenuOpen ||
    t.modelMenuOpen ||
    Date.now() - t.lastChoicesRefresh < TRANSCRIPT_AGENT_REFRESH_MS
  ) {
    return;
  }
  t.refreshingChoices = true;
  t.lastChoicesRefresh = Date.now();
  try {
    const response = await fetch(
      transcriptActionEndpoint(t.sessionId, "choices"),
      { cache: "no-store" }
    );
    const payload = await response.json();
    if (transcript !== t || handleAuthLoss(response) || !response.ok) return;
    if (Array.isArray(payload.agents)) {
      t.agents = payload.agents.filter((agent) =>
        agent && typeof agent.id === "string" && typeof agent.name === "string"
      );
    }
    if (Array.isArray(payload.models)) {
      t.models = payload.models.filter((model) =>
        model && typeof model.id === "string" &&
        typeof model.providerID === "string" && typeof model.name === "string"
      );
    }
    let agentChanged = false;
    if (typeof payload.agent === "string") {
      const previousCurrentAgentId = t.currentAgentId;
      t.currentAgentId = payload.agent;
      const selected = t.agents.find((agent) => agent.id === t.currentAgentId);
      if (
        t.currentAgentId !== previousCurrentAgentId ||
        (selected && t.agentId !== t.currentAgentId) ||
        (!selected && t.agentId)
      ) {
        t.agentId = selected ? t.currentAgentId : "";
        agentChanged = true;
        setTranscriptStatus(t, "modelStatus", "");
        setTranscriptStatus(
          t,
          "agentStatus",
          selected
            ? `Agent changed in OpenCode to ${selected.name}.`
            : "OpenCode switched to an unavailable agent; choose an available primary agent.",
          Boolean(selected),
          !selected
        );
      }
    }
    const hasModelRef = payload.model && typeof payload.model.id === "string" &&
      typeof payload.model.providerID === "string";
    const nextModelRef = hasModelRef ? payload.model : null;
    const modelChanged = Boolean(nextModelRef) !== Boolean(t.modelRef) ||
      (nextModelRef && !sameTranscriptModel(nextModelRef, t.modelRef));
    if (modelChanged) {
      t.modelRef = nextModelRef;
      const selected = currentTranscriptModel(t);
      setTranscriptStatus(
        t,
        "modelStatus",
        selected
          ? `Model changed in OpenCode to ${selected.name}.`
          : nextModelRef
            ? "Model changed in OpenCode."
            : "OpenCode cleared the session model.",
        true
      );
    }
    if (agentChanged || modelChanged) {
      const configuredModel = transcriptAgentModel(t);
      t.manualModelOverride = Boolean(
        t.modelRef && configuredModel && !sameTranscriptModel(t.modelRef, configuredModel)
      );
      t.modelSyncError = "";
    }
    t.modelError = typeof payload.model_error === "string" ? payload.model_error : "";
    renderTranscriptComposer(t);
  } catch (_error) {
    // Choice refresh is advisory; preserve the last confirmed selections.
  } finally {
    t.refreshingChoices = false;
  }
}

async function changeTranscriptAgent(agentId) {
  const t = transcript;
  if (!t || !agentId || t.agentSwitching || t.modelSwitching || t.sending) return;
  if (agentId === t.agentId) {
    closeTranscriptAgentMenu(true);
    return;
  }
  const previousAgent = t.agentId;
  const selected = t.agents.find((agent) => agent.id === agentId);
  const name = selected ? selected.name : agentId;
  t.agentMenuOpen = false;
  t.agentSwitching = true;
  t.pendingAgentId = agentId;
  setTranscriptStatus(t, "modelStatus", "");
  setTranscriptStatus(t, "agentStatus", `Switching to ${name}…`);
  renderTranscriptComposer(t);
  try {
    const response = await fetch(transcriptActionEndpoint(t.sessionId, "agent"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agent: agentId }),
    });
    const payload = await response.json();
    if (transcript !== t) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(payload.error || "Could not switch session agent.");
    t.agentId = agentId;
    t.currentAgentId = agentId;
    t.pendingAgentId = "";
    t.modelSyncError = "";
    setTranscriptStatus(t, "modelStatus", "");
    setTranscriptStatus(t, "agentStatus", `Agent switched to ${name}.`, true);
    const configuredModel = transcriptAgentModel(t, agentId);
    if (configuredModel) {
      t.manualModelOverride = false;
      t.modelSwitching = true;
      setTranscriptStatus(t, "modelStatus", `Applying ${name}'s configured model…`);
      renderTranscriptComposer(t);
      try {
        const modelResponse = await fetch(transcriptActionEndpoint(t.sessionId, "model"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            model: {
              id: configuredModel.id,
              providerID: configuredModel.providerID,
              ...(typeof configuredModel.variant === "string"
                ? { variant: configuredModel.variant }
                : {}),
            },
          }),
        });
        const modelPayload = await modelResponse.json();
        if (transcript !== t) return;
        if (handleAuthLoss(modelResponse)) return;
        if (!modelResponse.ok) {
          throw new Error(modelPayload.error || "Could not apply the agent's configured model.");
        }
        t.modelRef = { ...configuredModel };
        t.modelSyncError = "";
        setTranscriptStatus(t, "modelStatus", `Using ${name}'s configured model.`, true);
      } catch (error) {
        if (transcript !== t) return;
        t.modelSyncError =
          `Agent changed, but its configured model could not be applied. ${error.message || ""} ` +
          "Choose a model override before sending.";
        setTranscriptStatus(t, "modelStatus", "");
      } finally {
        if (transcript === t) t.modelSwitching = false;
      }
    }
    t.lastChoicesRefresh = 0;
  } catch (error) {
    if (transcript !== t) return;
    t.agentId = previousAgent;
    t.pendingAgentId = "";
    setTranscriptStatus(
      t,
      "agentStatus",
      error.message || "Could not switch session agent.",
      false,
      true
    );
  } finally {
    if (transcript === t) {
      t.agentSwitching = false;
      t.pendingAgentId = "";
      renderTranscriptComposer(t);
      $("transcript-agent-toggle").focus();
      if (t.agentId === agentId) void refreshTranscriptChoices(t);
    }
  }
}

async function changeTranscriptModel(model) {
  const t = transcript;
  if (!t || !model || t.modelSwitching || t.agentSwitching || t.sending) return;
  const configuredModel = transcriptAgentModel(t);
  const useAgentDefault = sameTranscriptModel(model, configuredModel);
  const currentModel = currentTranscriptModelRef(t);
  const unchanged = sameTranscriptModel(model, currentModel);
  if (unchanged && useAgentDefault === !t.manualModelOverride && !t.modelSyncError) {
    closeTranscriptModelMenu(true);
    return;
  }
  const previousModel = t.modelRef;
  const previousOverride = t.manualModelOverride;
  t.modelSwitching = true;
  t.modelMenuOpen = false;
  t.modelActiveIndex = -1;
  setTranscriptStatus(
    t,
    "modelStatus",
    useAgentDefault
      ? "Restoring the agent's configured model…"
      : `Switching to ${model.name || `${model.providerID}/${model.id}`}…`
  );
  renderTranscriptComposer(t);
  try {
    if (!unchanged || t.modelSyncError) {
      const response = await fetch(transcriptActionEndpoint(t.sessionId, "model"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: {
            id: model.id,
            providerID: model.providerID,
            ...(typeof model.variant === "string" ? { variant: model.variant } : {}),
          },
        }),
      });
      const payload = await response.json();
      if (transcript !== t) return;
      if (handleAuthLoss(response)) return;
      if (!response.ok) throw new Error(payload.error || "Could not switch session model.");
    }
    t.modelRef = { id: model.id, providerID: model.providerID };
    if (typeof model.variant === "string") t.modelRef.variant = model.variant;
    t.manualModelOverride = !useAgentDefault;
    t.modelSyncError = "";
    setTranscriptStatus(
      t,
      "modelStatus",
      useAgentDefault
        ? "Using the agent's configured model."
        : `Model override set to ${model.name || `${model.providerID}/${model.id}`}.`,
      true
    );
  } catch (error) {
    if (transcript !== t) return;
    t.modelRef = previousModel;
    t.manualModelOverride = previousOverride;
    setTranscriptStatus(
      t,
      "modelStatus",
      error.message || "Could not switch session model.",
      false,
      true
    );
  } finally {
    if (transcript === t) {
      t.modelSwitching = false;
      renderTranscriptComposer(t);
      $("transcript-model-toggle").focus();
    }
  }
}

function restoreTranscriptAgentModel() {
  if (!transcript) return;
  const model = transcriptAgentModel(transcript);
  if (model) void changeTranscriptModel(model);
}

function closeTranscriptModelMenu(restoreFocus = false) {
  if (!transcript || !transcript.modelMenuOpen) return;
  transcript.modelMenuOpen = false;
  renderTranscriptComposer(transcript);
  if (restoreFocus) $("transcript-model-toggle").focus();
}

function closeTranscriptAgentMenu(restoreFocus = false) {
  if (!transcript || !transcript.agentMenuOpen) return;
  transcript.agentMenuOpen = false;
  renderTranscriptComposer(transcript);
  if (restoreFocus) $("transcript-agent-toggle").focus();
}

function transcriptChoiceMenuPosition({
  anchor,
  menuWidth,
  menuHeight,
  viewportWidth,
  align = "left",
  gutter = 24,
  gap = 5,
}) {
  const safeGutter = Math.min(gutter, Math.max(0, viewportWidth / 2));
  const maxLeft = Math.max(safeGutter, viewportWidth - safeGutter - menuWidth);
  const preferredLeft = align === "right" ? anchor.right - menuWidth : anchor.left;
  return {
    left: Math.max(safeGutter, Math.min(preferredLeft, maxLeft)),
    top: Math.max(safeGutter, anchor.top - menuHeight - gap),
  };
}

function positionTranscriptChoiceMenu(kind) {
  const toggle = $(`transcript-${kind}-toggle`);
  const menu = $(`transcript-${kind}-menu`);
  if (!toggle || !menu || menu.hidden) return;

  const anchor = toggle.getBoundingClientRect();
  const viewportWidth = document.documentElement.clientWidth || window.innerWidth;
  const gutter = Math.min(24, Math.max(8, viewportWidth / 2));
  const gap = 5;
  menu.classList.add("transcript-choice-menu-viewport");
  menu.style.width = `${Math.min(320, Math.max(0, viewportWidth - gutter * 2))}px`;

  menu.style.removeProperty("--transcript-choice-menu-max-height");
  const defaultMaxHeight = Number.parseFloat(getComputedStyle(menu).maxHeight);
  const availableHeight = Math.max(0, anchor.top - gutter - gap);
  const maxHeight = Number.isFinite(defaultMaxHeight)
    ? Math.min(defaultMaxHeight, availableHeight)
    : availableHeight;
  menu.style.setProperty("--transcript-choice-menu-max-height", `${maxHeight}px`);

  const menuRect = menu.getBoundingClientRect();
  const position = transcriptChoiceMenuPosition({
    anchor,
    menuWidth: menuRect.width,
    menuHeight: menuRect.height,
    viewportWidth,
    align: kind === "model" ? "right" : "left",
    gutter,
    gap,
  });
  menu.style.left = `${position.left}px`;
  menu.style.top = `${position.top}px`;
}

function repositionOpenTranscriptChoiceMenus() {
  if (!transcript) return;
  if (transcript.agentMenuOpen) positionTranscriptChoiceMenu("agent");
  if (transcript.modelMenuOpen) positionTranscriptChoiceMenu("model");
}

function optionButtons(list) {
  return list ? [...list.querySelectorAll('button[role="option"]')] : [];
}

function focusOption(buttons, index) {
  if (!buttons.length) return;
  const next = Math.max(0, Math.min(buttons.length - 1, index));
  buttons[next].focus();
  buttons[next].scrollIntoView({ block: "nearest" });
}

function selectedOptionPosition(buttons) {
  const selected = buttons.findIndex((button) => button.getAttribute("aria-selected") === "true");
  return selected >= 0 ? selected : 0;
}

function openTranscriptAgentMenu() {
  if (!transcript || $("transcript-agent-toggle").disabled) return;
  transcript.modelMenuOpen = false;
  transcript.agentMenuOpen = true;
  renderTranscriptComposer(transcript);
  window.setTimeout(() => {
    if (!transcript || !transcript.agentMenuOpen) return;
    const buttons = optionButtons($("transcript-agent-options"));
    focusOption(buttons, selectedOptionPosition(buttons));
    positionTranscriptChoiceMenu("agent");
  }, 0);
}

function openTranscriptModelMenu() {
  if (!transcript || $("transcript-model-toggle").disabled) return;
  transcript.agentMenuOpen = false;
  transcript.modelMenuOpen = true;
  transcript.modelSearch = "";
  transcript.modelActiveIndex = -1;
  renderTranscriptComposer(transcript);
  window.setTimeout(() => {
    if (!transcript || !transcript.modelMenuOpen) return;
    $("transcript-model-search").focus();
    positionTranscriptChoiceMenu("model");
  }, 0);
}

function handleTranscriptAgentPickerKeydown(event) {
  if (!transcript || !transcript.agentMenuOpen) return;
  handleChoiceListKeydown(
    event,
    optionButtons($("transcript-agent-options")),
    (action) => {
      if (action === "close") closeTranscriptAgentMenu(true);
    },
  );
}

function handleTranscriptModelPickerKeydown(event) {
  if (!transcript || !transcript.modelMenuOpen) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeTranscriptModelMenu(true);
    return;
  }
  const buttons = optionButtons($("transcript-model-options"));
  if (event.target === $("transcript-model-search")) {
    if (event.key === "ArrowDown" && buttons.length) {
      event.preventDefault();
      focusOption(buttons, 0);
    } else if (event.key === "Enter" && buttons.length) {
      event.preventDefault();
      const match = buttons.find((button) =>
        Number(button.dataset.modelIndex) === transcript.modelActiveIndex
      );
      (match || buttons[0]).click();
    }
    return;
  }
  handleChoiceListKeydown(
    event,
    buttons,
    (action) => {
      if (action === "close") closeTranscriptModelMenu(true);
    },
  );
}

function handleChoiceListKeydown(event, buttons, onChoose) {
  if (event.key === "Escape") {
    event.preventDefault();
    onChoose("close");
    return true;
  }
  const current = buttons.indexOf(document.activeElement);
  let next = current;
  if (event.key === "ArrowDown") next = current < 0 ? 0 : current + 1;
  else if (event.key === "ArrowUp") next = current < 0 ? buttons.length - 1 : current - 1;
  else if (event.key === "Home") next = 0;
  else if (event.key === "End") next = buttons.length - 1;
  else if (event.key === "Enter" && current >= 0) {
    event.preventDefault();
    buttons[current].click();
    return true;
  } else {
    return false;
  }
  event.preventDefault();
  focusOption(buttons, next);
  return true;
}

function clearCompletedTranscriptCompactionNotice(t) {
  if (t.compactStatus !== "Context compacted in OpenCode.") return false;
  t.compactStatus = "";
  return true;
}

async function sendTranscriptPrompt() {
  const t = transcript;
  const textarea = $("transcript-prompt");
  if (!t || !textarea || t.sending || t.agentSwitching || t.modelSwitching) return;
  const text = textarea.value;
  if (!text.trim() && !t.images.length) return;
  if (!t.images.length && text.trim() === "/compact") {
    await compactTranscriptContext(text);
    return;
  }
  if (!t.agentId) return;
  if (t.sendAttempt && !transcriptDraftMatchesAttempt(t, t.sendAttempt)) {
    t.composeStatus = "Delivery is unconfirmed. Retry the unchanged draft before sending another reply.";
    renderTranscriptComposer(t);
    return;
  }
  if (!t.sendAttempt) {
    t.sendAttempt = {
      id: transcriptActionId(),
      text,
      files: t.images.slice(),
      uncertain: false,
    };
    transcriptSendAttempts.set(t.sessionId, t.sendAttempt);
  }
  const attempt = t.sendAttempt;
  attempt.inFlight = true;
  t.sending = true;
  t.composeStatus = "Sending to OpenCode…";
  renderTranscriptComposer(t);
  let definitiveFailure = false;
  let accepted = false;
  let status = "";
  try {
    const response = await fetch(transcriptActionEndpoint(t.sessionId, "prompt"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id: attempt.id,
        text: attempt.text,
        ...(attempt.files.length
          ? {
            files: attempt.files.map(({ data, mime, name }) => ({
              uri: data,
              mime,
              name,
            })),
          }
          : {}),
      }),
    });
    const payload = await response.json();
    if (handleAuthLoss(response)) return;
    if (!response.ok) {
      definitiveFailure = response.status !== 502;
      throw new Error(payload.error || "OpenCode could not accept this reply.");
    }
    accepted = true;
    status = "Reply accepted and queued in OpenCode.";
  } catch (error) {
    if (!definitiveFailure) {
      // A network failure has an ambiguous outcome. Keep this exact request ID
      // so the user can retry without creating a duplicate OpenCode turn.
      attempt.uncertain = true;
    }
    status = error.message || "Delivery is unconfirmed; retry this reply.";
  } finally {
    attempt.inFlight = false;
    if (accepted || definitiveFailure) transcriptSendAttempts.delete(t.sessionId);
    const current = transcript;
    if (current && current.sessionId === t.sessionId) {
      if (accepted) {
        clearCompletedTranscriptCompactionNotice(current);
        if (textarea.value === attempt.text) textarea.value = "";
        const sentIds = new Set(attempt.files.map((image) => image.id));
        current.images = current.images.filter((image) => !sentIds.has(image.id));
        transcriptDraft(current);
      }
      current.sending = false;
      current.sendAttempt = transcriptSendAttempts.get(t.sessionId) || null;
      current.composeStatus = status;
      renderTranscriptComposer(current);
      if (accepted) void refreshTranscript(current);
    } else if (accepted) {
      const draft = transcriptDrafts.get(t.sessionId);
      if (draft && typeof draft === "object") {
        const sentIds = new Set(attempt.files.map((image) => image.id));
        transcriptDrafts.set(t.sessionId, {
          text: draft.text === attempt.text ? "" : draft.text,
          images: draft.images.filter((image) => !sentIds.has(image.id)),
        });
        updateSessionDraftIndicator(t.sessionId);
      }
    }
  }
}

async function compactTranscriptContext(commandDraft = null) {
  const t = transcript;
  if (!t || t.compacting) return;
  if (!t.compactAttempt) {
    t.compactAttempt = { id: transcriptActionId(), uncertain: false };
    transcriptCompactAttempts.set(t.sessionId, t.compactAttempt);
    t.compactKnownIds = new Set(
      t.messages
        .filter((message) => message && message.type === "compaction" && message.id)
        .map((message) => message.id)
    );
    transcriptCompactions.set(t.sessionId, {
      since: 0,
      knownIds: Array.from(t.compactKnownIds),
    });
  }
  const attempt = t.compactAttempt;
  t.compacting = true;
  setTranscriptStatus(t, "compactStatus", "Requesting context compaction…");
  renderTranscriptComposer(t);
  let definitiveFailure = false;
  try {
    const response = await fetch(transcriptActionEndpoint(t.sessionId, "compact"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: attempt.id }),
    });
    const payload = await response.json();
    if (transcript !== t) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) {
      if (response.status === 502) {
        attempt.uncertain = true;
      } else {
        t.compactAttempt = null;
        transcriptCompactAttempts.delete(t.sessionId);
        transcriptCompactions.delete(t.sessionId);
        definitiveFailure = true;
      }
      throw new Error(payload.error || "OpenCode could not compact this session.");
    }
    t.compactAttempt = null;
    transcriptCompactAttempts.delete(t.sessionId);
    t.compactQueuedSince = Date.now();
    transcriptCompactions.set(t.sessionId, {
      since: t.compactQueuedSince,
      knownIds: Array.from(t.compactKnownIds),
    });
    setTranscriptStatus(t, "compactStatus", "Compaction queued in OpenCode.", true);
    if (commandDraft && $("transcript-prompt").value === commandDraft) {
      $("transcript-prompt").value = "";
      transcriptDrafts.set(t.sessionId, "");
      updateSessionDraftIndicator(t.sessionId, "");
    }
    void refreshTranscript(t);
  } catch (error) {
    if (transcript !== t) return;
    if (!definitiveFailure && t.compactAttempt) {
      t.compactAttempt.uncertain = true;
    }
    setTranscriptStatus(
      t,
      "compactStatus",
      error.message || "Compaction delivery is unconfirmed; retry to check.",
      false,
      true
    );
  } finally {
    if (transcript === t) {
      t.compacting = false;
      renderTranscriptComposer(t);
    }
  }
}

function acknowledgeTranscriptCompaction(t) {
  if (!t.compactQueuedSince) return;
  const completed = t.messages.some((message) => {
    if (!message || message.type !== "compaction") return false;
    const created = Number(message.time && message.time.created);
    return (
      Number.isFinite(created) &&
      created >= t.compactQueuedSince - 60000 &&
      (!message.id || !t.compactKnownIds.has(message.id))
    );
  });
  if (!completed) return;
  t.compactQueuedSince = 0;
  t.compactKnownIds = new Set();
  setTranscriptStatus(t, "compactStatus", "Context compacted in OpenCode.", true);
  transcriptCompactions.delete(t.sessionId);
  renderTranscriptComposer(t);
}

async function fetchTranscriptPage(t, cursor, mode = "page") {
  try {
    const params = new URLSearchParams({ limit: String(TRANSCRIPT_PAGE_SIZE) });
    if (cursor) params.set("cursor", cursor);
    const response = await fetch(
      `${transcriptEndpoint(t.sessionId)}?${params.toString()}`,
      { cache: "no-store" }
    );
    const payload = await response.json();
    if (transcript !== t) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(payload.error || "Could not load the conversation.");
    // OpenCode pages run newest-first; the transcript reads top-down.
    const page = (Array.isArray(payload.items) ? payload.items : [])
      .filter((msg) => msg && typeof msg === "object")
      .slice().reverse();
    if (mode === "refresh") {
      t.olderCursor = typeof payload.cursor === "string" && payload.cursor ? payload.cursor : null;
      if (mergeTranscriptMessages(t, page)) renderTranscript(t, "refresh");
      acknowledgeTranscriptCompaction(t);
    } else {
      t.loadingOlder = false;
      if (cursor) {
        const known = new Set(t.messages.map((message) => message.id).filter(Boolean));
        const older = page.filter((message) => !message.id || !known.has(message.id));
        t.messages = older.concat(t.messages);
      } else {
        t.messages = page;
      }
      t.olderCursor = typeof payload.cursor === "string" && payload.cursor ? payload.cursor : null;
      t.error = "";
      renderTranscript(t, cursor ? "prepend" : "initial");
    }
  } catch (error) {
    if (transcript !== t) return;
    if (mode === "refresh") return; // A transient poll failure should not disrupt reading.
    t.loadingOlder = false;
    t.error = error.message || "Could not load the conversation.";
    renderTranscript(t, cursor ? "prepend" : "initial");
  }
}

async function refreshTranscript(t) {
  if (transcript !== t || t.refreshing || t.loadingOlder) return;
  t.refreshing = true;
  void refreshTranscriptChoices(t);
  renderTranscriptActivity(t);
  try {
    await fetchTranscriptPage(t, null, "refresh");
  } finally {
    t.refreshing = false;
  }
}

/* A fresh newest-page response can include already-rendered messages whose
 * tool states have changed. Replace those in place and append genuinely new
 * messages, keeping the oldest-to-newest reading order. */
function mergeTranscriptMessages(t, page) {
  const indexes = new Map(
    t.messages.map((message, index) => [message.id, index]).filter(([id]) => id)
  );
  let changed = false;
  for (const message of page) {
    const index = message.id ? indexes.get(message.id) : undefined;
    if (index !== undefined) {
      if (JSON.stringify(t.messages[index]) !== JSON.stringify(message)) {
        t.messages[index] = message;
        changed = true;
      }
    } else {
      if (message.id) indexes.set(message.id, t.messages.length);
      t.messages.push(message);
      changed = true;
    }
  }
  return changed;
}

async function loadTranscriptOlder() {
  if (!transcript || !transcript.olderCursor || transcript.loadingOlder) return;
  const t = transcript;
  t.loadingOlder = true;
  const button = $("transcript-body").querySelector(".transcript-older");
  if (button) {
    button.disabled = true;
    button.textContent = "Loading…";
  }
  await fetchTranscriptPage(t, t.olderCursor);
}

function renderTranscript(t, mode = "initial") {
  const body = $("transcript-body");
  const previousHeight = body.scrollHeight;
  const previousTop = body.scrollTop;
  const wasAtEnd = t.following;
  const parts = [];
  if (t.olderCursor) {
    parts.push(
      `<button type="button" class="transcript-older pager-button"${t.loadingOlder ? " disabled" : ""}>` +
      `${t.loadingOlder ? "Loading…" : "Load older…"}</button>`
    );
  }
  if (t.error) parts.push(`<div class="compact-hint">${esc(t.error)}</div>`);
  if (t.messages.length) {
    parts.push(...transcriptMessagesHtml(t.messages));
  } else if (!t.error) {
    parts.push('<div class="compact-hint">No messages in this session yet.</div>');
  }
  const openDetails = mode === "refresh"
    ? new Set(
      Array.from(body.querySelectorAll("details[open][data-transcript-key]"))
        .map((detail) => detail.dataset.transcriptKey)
    )
    : null;
  body.innerHTML = parts.join("");
  if (openDetails && openDetails.size) {
    body.querySelectorAll("details[data-transcript-key]").forEach((detail) => {
      detail.open = openDetails.has(detail.dataset.transcriptKey);
    });
  }
  // Opening lands at the newest turn. Older pages preserve the current view;
  // live updates follow only when the reader was already at the end.
  if (mode === "prepend") {
    body.scrollTop = body.scrollHeight - previousHeight + previousTop;
  } else if (mode === "refresh" && !wasAtEnd) {
    body.scrollTop = previousTop;
  } else {
    body.scrollTop = body.scrollHeight;
  }
  syncTranscriptQuestionMarker(t);
  if (body.clientHeight) t.scrollTop = body.scrollTop;
}

function transcriptQuestionMarkerHtml(t, note) {
  return (
    `<button type="button" class="transcript-question-marker"` +
    ` data-session-id="${esc(t.sessionId)}" data-form-id="${esc(note.form_id)}"` +
    ` aria-label="Open pending question for this session">` +
    `<span class="transcript-question-marker-icon" aria-hidden="true">?</span>` +
    `<span>Question needs your input</span><span class="transcript-question-marker-action">Open</span>` +
    `</button>`
  );
}

function syncTranscriptQuestionMarker(t) {
  if (!t || transcript !== t) return;
  const body = $("transcript-body");
  if (!body) return;
  const existing = body.querySelector(".transcript-question-marker");
  const note = pendingQuestionBySession.get(t.sessionId);
  if (isMobileCompact() || !note || !note.form_id) {
    if (existing) existing.remove();
    return;
  }
  if (existing && existing.dataset.formId === note.form_id) return;
  if (existing) existing.remove();
  body.insertAdjacentHTML("beforeend", transcriptQuestionMarkerHtml(t, note));
  if (t.following) body.scrollTop = body.scrollHeight;
}

/* ---------- transcript message rendering ---------- */

/* Only reading-flow message types render. Agent/model switches and step
 * bookkeeping stay out of the transcript; system-ish types become slim
 * divider rows. */
const TRANSCRIPT_SYSTEM_TYPES = new Set(["system", "synthetic", "skill", "compaction"]);

function transcriptMessageHtml(msg) {
  if (msg.type === "user") return transcriptUserHtml(msg);
  if (msg.type === "assistant") return transcriptAssistantHtml(msg);
  if (TRANSCRIPT_SYSTEM_TYPES.has(msg.type)) return transcriptSystemHtml(msg);
  return "";
}

/* An OpenCode assistant turn may span many assistant messages and bookkeeping
 * events. Keep the whole turn together until the next user message so every
 * tool call in that turn shares exactly one collapsible section. */
function transcriptMessagesHtml(messages) {
  const rendered = [];
  for (let index = 0; index < messages.length;) {
    const first = messages[index];
    if (first.type === "user") {
      rendered.push(transcriptMessageHtml(first));
      index += 1;
      continue;
    }
    const turn = [];
    while (index < messages.length && messages[index].type !== "user") {
      if (messages[index].type === "assistant" ||
          TRANSCRIPT_SYSTEM_TYPES.has(messages[index].type)) {
        turn.push(messages[index]);
      }
      index += 1;
    }
    const assistantMessages = turn.filter((msg) => msg.type === "assistant");
    if (assistantMessages.length) {
      rendered.push(transcriptAssistantRunHtml(turn));
    } else {
      rendered.push(...turn.map(transcriptMessageHtml));
    }
  }
  return rendered;
}

function transcriptAssistantRunHtml(turn) {
  const messages = turn.filter((msg) => msg.type === "assistant");
  const last = messages[messages.length - 1];
  const parts = turn.flatMap((message) => {
    if (message.type === "assistant") {
      return Array.isArray(message.content) ? message.content : [];
    }
    return [{ type: "transcript-system", message }];
  });
  const toolParts = parts.filter((part) => part && part.type === "tool");
  const questionAnswers = new Map(
    toolParts
      .map((part) => [part, transcriptQuestionAnswersHtml(part)])
      .filter(([, html]) => html)
  );
  const otherToolParts = toolParts.filter((part) => !questionAnswers.has(part));
  let groupedTools = false;
  const body = parts.map((part) => {
    if (part && part.type === "tool") {
      if (questionAnswers.has(part)) return questionAnswers.get(part);
      if (groupedTools || !otherToolParts.length) return "";
      groupedTools = true;
      return transcriptToolGroupHtml(otherToolParts);
    }
    if (part && part.type === "transcript-system") {
      return transcriptSystemHtml(part.message);
    }
    return transcriptPartHtml(part);
  }).join("");
  return (
    `<div class="tmsg tmsg-assistant">` +
    `<div class="tmsg-head"><span class="tmsg-role">${esc(last.agent || "Assistant")}</span>` +
    `${transcriptTimeHtml(last)}</div>` +
    `<div class="tmsg-content">${body}</div>` +
    `${transcriptUsageHtml(messages)}</div>`
  );
}

function transcriptQuestionAnswersHtml(part) {
  if (!part || (part.name || part.tool) !== "question") return "";
  const state = part.state || {};
  if (state.status !== "completed") return "";
  const questions = state.input && state.input.questions;
  if (!Array.isArray(questions) || !questions.length) return "";

  let answers = state.metadata && state.metadata.answers;
  if (!Array.isArray(answers) && state.output != null) {
    let output = state.output;
    if (typeof output === "string") {
      try {
        output = JSON.parse(output);
      } catch (err) {
        output = null;
      }
    }
    if (output && typeof output === "object") answers = output.answers;
  }
  if (!Array.isArray(answers)) return "";

  const answerHtml = questions.map((question, index) => {
    if (!question || typeof question !== "object") return "";
    const prompt = question.question || question.header || "Question";
    const rawAnswer = answers[index];
    const values = Array.isArray(rawAnswer)
      ? rawAnswer
      : rawAnswer == null || rawAnswer === ""
        ? []
        : [rawAnswer];
    const options = Array.isArray(question.options) ? question.options : [];
    const labels = values.map((value) => {
      const text = typeof value === "string" ? value : String(value);
      const option = options.find((item) =>
        item && typeof item === "object" &&
        (String(item.value) === text || String(item.label) === text)
      );
      return option && typeof option.label === "string" ? option.label : text;
    });
    const response = labels.length > 1
      ? `<ul class="tquestion-response-list">${labels.map((label) =>
        `<li>${renderMarkdown(label)}</li>`
      ).join("")}</ul>`
      : `<div class="tquestion-response-value">${labels.length
        ? renderMarkdown(labels[0])
        : "No answer provided"}</div>`;
    const header = question.header && question.question
      ? `<div class="tquestion-header">${esc(question.header)}</div>`
      : "";
    return (
      `<article class="tquestion-answer">` +
      `${header}<div class="tquestion-prompt">${renderMarkdown(prompt)}</div>` +
      `<div class="tquestion-response"><span class="tquestion-response-label">You answered</span>` +
      `${response}</div></article>`
    );
  }).filter(Boolean).join("");
  if (!answerHtml) return "";
  return (
    `<section class="tquestion-answers" data-transcript-key="question:${esc(part.id || "form")}">` +
    `<div class="tquestion-answers-title">Question answered</div>${answerHtml}</section>`
  );
}

/* OpenCode supplies usage and cost on assistant messages. A dashboard turn
 * can contain multiple assistant messages around tool calls, so aggregate
 * only the response-level fields that were actually returned. */
function transcriptUsageHtml(messages) {
  const sum = (select) => {
    let found = false;
    let total = 0;
    messages.forEach((message) => {
      const value = select(message);
      if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return;
      found = true;
      total += value;
    });
    return found ? total : null;
  };
  const tokenValue = (message, key) => {
    const tokens = message.tokens || {};
    if (key === "cacheRead") return tokens.cache && tokens.cache.read;
    if (key === "cacheWrite") return tokens.cache && tokens.cache.write;
    return tokens[key];
  };
  const fields = [
    ["in", "input", true],
    ["out", "output", true],
    ["reasoning", "reasoning", false],
    ["cache read", "cacheRead", false],
    ["cache write", "cacheWrite", false],
  ];
  const metrics = fields.flatMap(([label, key, showZero]) => {
    const value = sum((message) => tokenValue(message, key));
    if (value == null || (!showZero && value === 0)) return [];
    return [`<span>${esc(fmtTok(value))} ${label}</span>`];
  });
  const cost = sum((message) => message.cost);
  if (cost != null) metrics.push(`<span>cost ${esc(fmtCost(cost))}</span>`);
  if (!metrics.length) return "";
  return `<div class="tmsg-usage" aria-label="Response usage">` +
    `<span class="tmsg-usage-label">Usage</span>${metrics.join("")}</div>`;
}

function transcriptTimeHtml(msg) {
  const created = (msg.time && msg.time.created) || 0;
  return created ? `<span class="tmsg-time">${esc(fmtTime(created))}</span>` : "";
}

function transcriptUserHtml(msg) {
  const parts = Array.isArray(msg.content)
    ? msg.content
    : Array.isArray(msg.parts)
      ? msg.parts
      : [];
  const files = Array.isArray(msg.files)
    ? msg.files
    : parts.filter((part) => part && part.type === "file");
  const text = (msg.metadata && msg.metadata.displayText) ||
    msg.text ||
    parts.filter((part) => part && part.type === "text").map((part) => part.text || "").join("");
  const images = files.flatMap((file) => {
    if (!file || typeof file !== "object") return [];
    const mime = file.mime || "";
    const uri = file.uri ||
      (typeof file.data === "string" ? `data:${mime};base64,${file.data}` : "");
    if (
      typeof uri !== "string" ||
      !["image/jpeg", "image/png", "image/webp"].includes(mime) ||
      uri.length > 16 * 1024 * 1024 ||
      !new RegExp(`^data:${mime.replace("/", "\\/")};base64,[A-Za-z0-9+/]*={0,2}$`).test(uri)
    ) return [];
    return [`<img class="tmsg-image" src="${esc(uri)}" alt="Attached screenshot">`];
  }).join("");
  return (
    `<div class="tmsg tmsg-user">` +
    `<div class="tmsg-head"><span class="tmsg-role">You</span>${transcriptTimeHtml(msg)}</div>` +
    `<div class="tmsg-content">${renderMarkdown(text)}${images}</div>` +
    `</div>`
  );
}

function transcriptAssistantHtml(msg) {
  return transcriptAssistantRunHtml([msg]);
}

/* OpenCode presents the tools from an assistant turn as one collapsible
 * section. Keep individual calls available inside that section. */
function transcriptToolGroupHtml(parts) {
  if (!parts.length) return "";
  const count = parts.length;
  const label = count === 1 ? "Tool call" : "Tool calls";
  const key = `group:${parts[0].id || parts[0].name || "tool"}`;
  return (
    `<details class="ttool-group" data-transcript-key="${esc(key)}">` +
    `<summary><span class="ttool-group-chevron" aria-hidden="true">▸</span>` +
    `<span>${label}</span><span class="ttool-count">${count}</span></summary>` +
    `<div class="ttool-group-body">${parts.map(transcriptToolHtml).join("")}</div>` +
    `</details>`
  );
}

function transcriptSystemHtml(msg) {
  const label = msg.type === "compaction"
    ? "Context compacted"
    : msg.type === "skill"
      ? `Skill: ${msg.metadata && msg.metadata.skillID ? msg.metadata.skillID : "activated"}`
      : "System";
  return (
    `<div class="tmsg tmsg-system"><span>${esc(label)}</span>${transcriptTimeHtml(msg)}</div>`
  );
}

function transcriptPartHtml(part) {
  if (!part || typeof part !== "object") return "";
  if (part.type === "text") return renderMarkdown(part.text || "");
  if (part.type === "reasoning") {
    if (!part.text) return "";
    return (
      `<details class="treasoning"><summary>Thinking</summary>` +
      `<div class="treasoning-body">${renderMarkdown(part.text)}</div></details>`
    );
  }
  if (part.type === "tool") return transcriptToolHtml(part);
  return "";
}

/* Tool calls read as one collapsed row: name, status, and the primary input
 * on the summary line; the full input and output expand underneath. */
function transcriptToolHtml(part) {
  const name = part.name || part.tool || "tool";
  const state = part.state || {};
  const status = state.status || "";
  const icon = status === "error" ? "✗" : status === "completed" ? "✓" : "…";
  const summary = toolInputSummary(state.input);
  const key = `call:${part.id || `${name}:${summary}`}`;
  const input = toolInputText(state.input);
  const output = toolOutputText(state.content);
  const classes = status === "error" ? " error" : status === "running" ? " running" : "";
  const body = [
    input ? `<pre class="ttool-input">${esc(input)}</pre>` : "",
    output ? `<pre class="ttool-output">${esc(output)}</pre>` : "",
  ].filter(Boolean).join("");
  return (
    `<details class="ttool${classes}" data-transcript-key="${esc(key)}">` +
    `<summary><span class="ttool-icon" aria-hidden="true">${icon}</span>` +
    `<span class="ttool-name">${esc(name)}</span>` +
    (summary ? `<code class="ttool-summary">${esc(summary)}</code>` : "") +
    `</summary>` +
    (body ? `<div class="ttool-body">${body}</div>` : "") +
    `</details>`
  );
}

/* Prefer the field that names what the tool worked on; fall back to the
 * first string value, then a short JSON dump. */
const TOOL_INPUT_KEYS = ["command", "path", "file_path", "filePath", "pattern", "query", "url"];

function toolInputSummary(input) {
  const text = toolInputText(input);
  if (!text) return "";
  const firstLine = text.split("\n", 1)[0];
  return firstLine.length > 120 ? `${firstLine.slice(0, 117)}…` : firstLine;
}

function toolInputText(input) {
  if (input == null) return "";
  if (typeof input === "string") return input;
  if (Array.isArray(input)) return input.length ? JSON.stringify(input) : "";
  if (typeof input === "object") {
    for (const key of TOOL_INPUT_KEYS) {
      const value = input[key];
      if (typeof value === "string" && value) return value;
    }
    const firstString = Object.values(input).find((value) => typeof value === "string" && value);
    if (firstString) return firstString;
    const keys = Object.keys(input);
    // Compact one-line dump so the summary line stays meaningful.
    return keys.length ? JSON.stringify(input) : "";
  }
  return "";
}

function toolOutputText(content) {
  if (!Array.isArray(content)) return "";
  const text = content
    .map((item) => (item && item.type === "text" ? item.text || "" : ""))
    .filter(Boolean)
    .join("\n");
  if (!text) return "";
  return text.length > TRANSCRIPT_TOOL_OUTPUT_MAX
    ? `${text.slice(0, TRANSCRIPT_TOOL_OUTPUT_MAX)}\n… (output truncated)`
    : text;
}

/* ---------- dependency-free markdown for read-only transcripts ---------- */

/* User and assistant content is untrusted. Parse a useful CommonMark/GFM
 * subset into a small set of semantic elements; escape text before inserting
 * generated markup, and only make http(s) or dashboard-local links clickable.
 * Keeping this local avoids a runtime CDN or package dependency. */

function renderMarkdown(raw) {
  const text = String(raw || "").replace(/\u0000/g, "").replace(/\r\n?/g, "\n");
  return text ? renderMarkdownBlocks(text.split("\n")) : "";
}

function markdownListMarker(line) {
  const match = line.match(/^(\s{0,})((?:[-+*])|(?:\d+[.)]))\s+(.*)$/);
  if (!match) return null;
  return {
    indent: match[1].length,
    marker: match[2],
    ordered: /^\d/.test(match[2]),
    content: match[3],
  };
}

function markdownTableCells(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return null;
  return trimmed.replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
}

function isMarkdownTable(lines, index) {
  if (index + 1 >= lines.length) return false;
  const header = markdownTableCells(lines[index]);
  const separator = markdownTableCells(lines[index + 1]);
  return Boolean(
    header && separator && header.length === separator.length &&
    separator.every((cell) => /^:?-{3,}:?$/.test(cell))
  );
}

function isMarkdownBlockStart(lines, index) {
  const line = lines[index] || "";
  return (
    /^ {0,3}(?:`{3,}|~{3,})/.test(line) ||
    /^ {0,3}#{1,6}\s+/.test(line) ||
    /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line) ||
    /^ {0,3}>/.test(line) ||
    Boolean(markdownListMarker(line)) ||
    isMarkdownTable(lines, index)
  );
}

function renderMarkdownBlocks(lines) {
  const blocks = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }

    const fence = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (fence) {
      const marker = fence[1];
      const languageMatch = fence[2].trim().match(/^([^\s{]+)/);
      const code = [];
      index += 1;
      while (index < lines.length && !new RegExp(`^ {0,3}${marker[0]}{${marker.length},}\\s*$`).test(lines[index])) {
        code.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1;
      const languageClass = languageMatch ? ` class="language-${esc(languageMatch[1])}"` : "";
      blocks.push(`<pre class="tcode"><code${languageClass}>${esc(code.join("\n"))}</code></pre>`);
      continue;
    }

    const heading = line.match(/^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (heading) {
      const level = heading[1].length;
      blocks.push(`<h${level} class="tmd-h">${renderMarkdownInline(heading[2])}</h${level}>`);
      index += 1;
      continue;
    }
    if (index + 1 < lines.length && /^ {0,3}(?:=+|-+)\s*$/.test(lines[index + 1])) {
      const level = lines[index + 1].trim()[0] === "=" ? 1 : 2;
      blocks.push(`<h${level} class="tmd-h">${renderMarkdownInline(line.trim())}</h${level}>`);
      index += 2;
      continue;
    }
    if (/^ {0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      blocks.push('<hr class="tmd-hr">');
      index += 1;
      continue;
    }
    if (isMarkdownTable(lines, index)) {
      const header = markdownTableCells(lines[index]);
      const separator = markdownTableCells(lines[index + 1]);
      const alignments = separator.map((cell) => (
        cell.startsWith(":") && cell.endsWith(":")
          ? "center"
          : cell.endsWith(":")
            ? "right"
            : cell.startsWith(":")
              ? "left"
              : ""
      ));
      const cellsHtml = (cells, tag) => cells.map((cell, cellIndex) => {
        const alignment = alignments[cellIndex];
        const style = alignment ? ` style="text-align:${alignment}"` : "";
        return `<${tag}${style}>${renderMarkdownInline(cell)}</${tag}>`;
      }).join("");
      const rows = [];
      index += 2;
      while (index < lines.length && lines[index].trim() && lines[index].includes("|")) {
        const cells = markdownTableCells(lines[index]);
        rows.push(`<tr>${cells.map((cell, cellIndex) => {
          const alignment = alignments[cellIndex] || "";
          const style = alignment ? ` style="text-align:${alignment}"` : "";
          return `<td${style}>${renderMarkdownInline(cell || "")}</td>`;
        }).join("")}</tr>`);
        index += 1;
      }
      blocks.push(
        `<div class="tmd-table-wrap"><table class="tmd-table"><thead><tr>` +
        `${cellsHtml(header, "th")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`
      );
      continue;
    }
    if (/^ {0,3}>/.test(line)) {
      const quote = [];
      while (index < lines.length) {
        const quoteLine = lines[index].match(/^ {0,3}> ?(.*)$/);
        if (quoteLine) {
          quote.push(quoteLine[1]);
          index += 1;
        } else if (!lines[index].trim() && index + 1 < lines.length && /^ {0,3}>/.test(lines[index + 1])) {
          quote.push("");
          index += 1;
        } else {
          break;
        }
      }
      blocks.push(`<blockquote class="tmd-quote">${renderMarkdownBlocks(quote)}</blockquote>`);
      continue;
    }
    if (markdownListMarker(line)) {
      const list = renderMarkdownList(lines, index);
      blocks.push(list.html);
      index = list.next;
      continue;
    }

    const paragraph = [line];
    index += 1;
    while (index < lines.length && lines[index].trim()) {
      if (/^ {0,3}(?:=+|-+)\s*$/.test(lines[index])) break;
      if (isMarkdownBlockStart(lines, index)) break;
      paragraph.push(lines[index]);
      index += 1;
    }
    if (index < lines.length && /^ {0,3}(?:=+|-+)\s*$/.test(lines[index])) {
      const level = lines[index].trim()[0] === "=" ? 1 : 2;
      blocks.push(`<h${level} class="tmd-h">${renderMarkdownInline(paragraph.join(" "))}</h${level}>`);
      index += 1;
    } else {
      blocks.push(`<p>${renderMarkdownInline(paragraph.join("\n"))}</p>`);
    }
  }
  return blocks.join("");
}

function renderMarkdownList(lines, start) {
  const first = markdownListMarker(lines[start]);
  const baseIndent = first.indent;
  const ordered = first.ordered;
  const tag = ordered ? "ol" : "ul";
  const startNumber = ordered ? Number(first.marker.match(/\d+/)[0]) : 1;
  const startAttribute = ordered && startNumber !== 1 ? ` start="${startNumber}"` : "";
  const items = [];
  let index = start;

  while (index < lines.length) {
    const marker = markdownListMarker(lines[index]);
    if (!marker || marker.indent !== baseIndent || marker.ordered !== ordered) break;
    const contentIndent = marker.indent + marker.marker.length + 1;
    const itemLines = [marker.content];
    index += 1;
    while (index < lines.length) {
      const nextMarker = markdownListMarker(lines[index]);
      if (nextMarker && nextMarker.indent === baseIndent) break;
      if (!lines[index].trim()) {
        const followingMarker = index + 1 < lines.length ? markdownListMarker(lines[index + 1]) : null;
        if (
          followingMarker &&
          followingMarker.indent === baseIndent &&
          followingMarker.ordered === ordered
        ) {
          index += 1;
          break;
        }
        if (followingMarker && followingMarker.indent === baseIndent) break;
        if (index + 1 >= lines.length || lines[index + 1].trimStart().length <= baseIndent) break;
        itemLines.push("");
        index += 1;
        continue;
      }
      const leadingSpaces = lines[index].length - lines[index].trimStart().length;
      if (leadingSpaces <= baseIndent) break;
      itemLines.push(lines[index].slice(Math.min(contentIndent, leadingSpaces)));
      index += 1;
    }

    const task = itemLines[0].match(/^\[([ xX])\]\s+(.*)$/);
    if (task) itemLines[0] = task[2];
    let itemHtml = renderMarkdownBlocks(itemLines);
    let itemClass = "";
    if (task) {
      const checkbox = task[1].toLowerCase() === "x"
        ? '<input type="checkbox" disabled checked aria-label="Completed">'
        : '<input type="checkbox" disabled aria-label="Not completed">';
      itemHtml = itemHtml.replace(/^<p>/, `<p>${checkbox} `);
      itemClass = ' class="tmd-task"';
    }
    items.push(`<li${itemClass}>${itemHtml}</li>`);
  }

  return { html: `<${tag}${startAttribute} class="tmd-list">${items.join("")}</${tag}>`, next: index };
}

function safeMarkdownHref(href) {
  if (/^https?:\/\/[^\s<>]+$/i.test(href)) return href;
  if (/^(?:\/(?!\/)|\.{1,2}\/|#)[^\s<>]*$/.test(href) && !href.includes("\\")) return href;
  return "";
}

function renderMarkdownInline(raw, spans = []) {
  const hold = (html) => {
    spans.push(html);
    return `\u0000I${spans.length - 1}\u0000`;
  };
  let text = String(raw || "");

  text = text.replace(/(`+)([\s\S]*?)\1/g, (match, ticks, code) => {
    let contents = code.replace(/\n/g, " ");
    if (contents.length > 1 && contents[0] === " " && contents[contents.length - 1] === " ") {
      contents = contents.slice(1, -1);
    }
    return hold(`<code class="tinline">${esc(contents)}</code>`);
  });
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+["']([^"']*)["'])?\)/g, (match, label, rawHref, title) => {
    const href = safeMarkdownHref(rawHref);
    if (!href) return match;
    const titleAttr = title == null ? "" : ` title="${esc(title)}"`;
    return hold(
      `<a href="${esc(href)}"${titleAttr} target="_blank" rel="noopener noreferrer">` +
      `${renderMarkdownInline(label, spans)}</a>`
    );
  });
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<>()]+[^\s<>().,!?:;])/gi, (match, prefix, url) => (
    hold(`${esc(prefix)}<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a>`)
  ));
  text = text.replace(/\\\n| {2,}\n/g, () => hold("<br>"));

  let html = esc(text).replace(/\n/g, " ");
  html = html
    .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>")
    .replace(/__(?=\S)([\s\S]*?\S)__/g, "<strong>$1</strong>")
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>")
    .replace(/(^|[^\w*])\*([^\s*](?:[^*]*?[^\s*])?)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|[^\w_])_([^\s_](?:[^_]*?[^\s_])?)_(?!\w)/g, "$1<em>$2</em>")
    .replace(/\u0000I(\d+)\u0000/g, (match, index) => spans[Number(index)] || "");
  return html;
}

// Priority affects order, not which dividers are visible.
const SESSION_GROUP_RANK = new Map([
  ["questions", 0],
  ["completed-unviewed", 1],
  ["working", 2],
  ["completed-viewed", 3],
  ["other", 4],
  ["done", 5],
]);

function sessionGroupKey(s) {
  const question = Boolean(s.has_question || pendingQuestionBySession.has(s.id));
  if (question) return "questions";
  const done = isSessionDone(s);
  if (s.status === "completed" && !s.viewed_ms && !done) return "completed-unviewed";
  if (s.status === "working") return "working";
  if (!["working", "completed"].includes(s.status) && !done) return "other";
  if (s.status === "completed" && s.viewed_ms && !done) return "completed-viewed";
  return "done";
}

const sessionUpdatedMs = (row) =>
  Number(row.updated_ms || row.updated || row.created_ms || row.created || 0);

function sortSessionRows(rows) {
  return rows.slice().sort((a, b) => {
    const groupDiff =
      SESSION_GROUP_RANK.get(sessionGroupKey(a)) - SESSION_GROUP_RANK.get(sessionGroupKey(b));
    if (groupDiff) return groupDiff;
    return sessionUpdatedMs(b) - sessionUpdatedMs(a) || String(a.id).localeCompare(String(b.id));
  });
}

function sessionDoneToggleHtml(s) {
  const done = isSessionDone(s);
  const action = done ? "Reopen" : "Mark done";
  const direction = done ? "up" : "down";
  const position = sessionGroupKey(s) === "done" ? "below-done" : "above-done";
  return `<button class="session-done-toggle session-done-toggle--${position}" type="button" draggable="true" data-session-done-toggle` +
    ` data-session-id="${esc(s.id)}" aria-label="${action} ${esc(s.title || "session")}"` +
    ` title="${action}; drag anywhere on the row to move">` +
    `<svg aria-hidden="true" focusable="false" viewBox="0 0 20 28" data-direction="${direction}">` +
    '<path class="done-chevron-up" d="M4 8l6-6 6 6"/>' +
    '<path class="done-check" d="M6 14l3 3 5-6"/>' +
    '<path class="done-chevron-down" d="M4 20l6 6 6-6"/>' +
    '</svg></button>';
}

/* One session card, shared by the merged panel. Pending questions outrank all
 * other groups; execution status remains separate from the dashboard's Done state. */
function sessionCardContentHtml(s) {
  const status = s.deleted ? "deleted" : (s.status || "idle");
  const updatedTs = s.updated_ms || s.updated || 0;
  const dir = (s.directory || "").split("/").filter(Boolean).pop() || "";
  const bits = [
    `${fmtTok(s.tokens_in)} in`,
    `${fmtTok(s.tokens_out)} out`,
    fmtCost(s.cost),
    dir,
    s.created_ms ? `started ${ago(s.created_ms)}` : "",
  ].filter(Boolean);
  const aged = isAgedCompleted({ ...s, updated: updatedTs });
  const hasQuestion = Boolean(s.has_question || pendingQuestionBySession.has(s.id));
  const statusText = hasQuestion
    ? "Needs answer"
    : status === "completed" && !s.viewed_ms && !isSessionDone(s)
      ? "Completed · not viewed"
      : status.charAt(0).toUpperCase() + status.slice(1);
  const draft = sessionDraftExists(s.id);
  const draftMark = draft
    ? '<span class="session-draft-indicator" aria-label="Unsent draft" title="Unsent draft">✎ Draft</span>'
    : "";
  const dot = hasQuestion
    ? '<span class="sdot" aria-hidden="true">?</span>'
    : '<span class="sdot"></span>';
  const content = `
      <div class="line1">
        ${dot}
        <span class="status">${statusText}</span>
        <span class="agent">${esc(s.agent || "")}</span>
        <span class="model">${esc(s.model || "")}</span>
        <span class="ago">${ago(updatedTs)}</span>
      </div>
      <div class="session-title-line">
        <div class="title" title="${esc(s.title)}">${esc(s.title)}</div>
        ${draftMark}
        ${s.open_url ? '<span class="session-open-hint" aria-hidden="true">↗</span>' : ""}
      </div>
      <div class="sess-meta">${bits.map(esc).join(" · ")}</div>`;
  const card = s.open_url
    ? `<a class="session-card" draggable="true" data-session-id="${esc(s.id)}" href="${esc(s.open_url)}" target="_blank" rel="noopener noreferrer" aria-label="Session: ${esc(s.title)}">${content}</a>`
    : `<div class="session-card" draggable="true" data-session-id="${esc(s.id)}">${content}</div>`;
  return card;
}

function sessionCardHtml(s) {
  const status = s.deleted ? "deleted" : (s.status || "idle");
  const updatedTs = s.updated_ms || s.updated || 0;
  const aged = isAgedCompleted({ ...s, updated: updatedTs });
  const hasQuestion = Boolean(s.has_question || pendingQuestionBySession.has(s.id));
  const selected = lastActioned && lastActioned.id === s.id ? " selected" : "";
  const group = sessionGroupKey(s);
  const done = isSessionDone(s);
  return (
    `<li class="${status}${aged ? " aged" : ""}${done ? " done" : ""}${hasQuestion ? " has-question" : ""}${selected}"` +
    ` data-session-group="${group}" data-session-id="${esc(s.id)}">` +
    `${sessionCardContentHtml(s)}${sessionDoneToggleHtml(s)}</li>`
  );
}

function mobileSessionRowHtml(row) {
  const status = row.deleted ? "deleted" : row.status || "idle";
  const pending = Boolean(row.has_question || pendingQuestionBySession.has(row.id));
  const selected = lastActioned && lastActioned.id === row.id ? " selected" : "";
  const done = isSessionDone(row);
  const draft = sessionDraftExists(row.id);
  const statusLabel = pending
    ? "Needs answer"
    : status === "completed" && !row.viewed_ms && !done
      ? "Completed · not viewed"
      : status.charAt(0).toUpperCase() + status.slice(1);
  const action = pending ? "Answer ›" : row.deleted ? "" : "Chat ›";
  const draftMark = draft
    ? '<span class="session-draft-indicator" aria-label="Unsent draft" title="Unsent draft">✎ Draft</span>'
    : "";
  return (
    `<li class="${esc(status)}${done ? " done" : ""}${pending ? " has-question" : ""}${selected}"` +
    ` data-session-group="${sessionGroupKey(row)}" data-session-id="${esc(row.id)}">` +
    `<button type="button" draggable="true" class="session-card mobile-session-row" data-session-id="${esc(row.id)}"` +
    `${row.deleted && !pending ? " disabled" : ""}>` +
    `<strong>${esc(row.title || "OpenCode session")}</strong>` +
    `${draftMark}` +
    `<span class="status">${esc(statusLabel)}</span>` +
    `${row.agent ? `<span class="agent">${esc(row.agent)}</span>` : ""}` +
    `${action ? `<span class="mobile-row-action">${action}</span>` : ""}</button>` +
    `${row.missing ? "" : sessionDoneToggleHtml(row)}</li>`
  );
}

function doneAgeMarkers() {
  return [
    { label: "Last month", olderThan: 30 * 24 * 60 * 60 * 1000 },
    { label: "Last week", olderThan: 7 * 24 * 60 * 60 * 1000 },
    { label: "Yesterday", olderThan: SESSION_DONE_AFTER_MS },
  ];
}

function renderGroupedSessions(rows, mobile = false, now = new Date()) {
  const ordered = sortSessionRows(rows);
  if (!ordered.length) return "";
  const doneRule = '<li class="rule session-group-rule" data-drop-group="done"><span>Done / older</span></li>';
  const markers = doneAgeMarkers();
  let html = "";
  let shownDone = false;
  let previousAge = "";
  if (sessionGroupKey(ordered[0]) === "done") {
    html += '<li class="rule session-group-rule reopen-drop-empty" data-drop-group="active">' +
      "<span>Drop here to reopen</span></li>";
  }
  for (const row of ordered) {
    if (sessionGroupKey(row) === "done") {
      if (!shownDone) {
        html += doneRule;
        shownDone = true;
      }
      const updatedMs = sessionUpdatedMs(row);
      const ageMs = now.getTime() - updatedMs;
      const age = updatedMs && markers.find((marker) => ageMs >= marker.olderThan);
      if (age && age.label !== previousAge) {
        html += `<li class="rule session-age-rule" data-drop-group="done"><span>${age.label}</span></li>`;
        previousAge = age.label;
      }
    }
    html += mobile ? mobileSessionRowHtml(row) : sessionCardHtml(row);
  }
  return shownDone ? html : html + doneRule;
}

function renderMobileSessions(list, rows, liveRows) {
  const sessions = new Map(rows.map((row) => [row.id, row]));
  for (const row of liveRows) {
    if (!sessions.has(row.id)) sessions.set(row.id, row);
  }
  for (const sessionId of pendingQuestionBySession.keys()) {
    if (!sessions.has(sessionId)) {
      sessions.set(sessionId, { id: sessionId, status: "idle", has_question: true, missing: true });
    }
  }
  const html = renderGroupedSessions([...sessions.values()], true)
    || '<li class="compact-hint">No sessions yet.</li>';
  if (list.dataset.mobileRows === html) return;
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.sessionId : "";
  const scrollTop = list.scrollTop;
  list.innerHTML = html;
  list.dataset.mobileRows = html;
  if (mobileRoute.screen === "sessions") {
    list.scrollTop = scrollTop;
    if (focused) focusMobileSession(focused);
  }
}

/* The main Agents & Sessions table pages through stored history, newest
 * first; page 0 is the live view, since the store holds every session the
 * collector sees. Live rows from /api/summary overlay the stored ones so
 * status, tokens, and cost stay fresh between history refreshes. When the
 * history store is unreachable the panel falls back to live-only rows. */
function renderSessions(oc) {
  liveOpencode = oc || null;
  renderMergedSessions();
}

function liveSessionMap() {
  const rows = (liveOpencode && liveOpencode.sessions) || [];
  return new Map(rows.map((row) => [row.id, row]));
}

function mergeLiveRow(row, live) {
  if (!live) return row;
  return {
    ...row,
    status: live.status || row.status,
    title: live.title || row.title,
    agent: live.agent || row.agent,
    model: live.model || row.model,
    tokens_in: live.tokens_in,
    tokens_out: live.tokens_out,
    cost: live.cost,
    directory: live.directory || row.directory,
    open_url: live.open_url || row.open_url,
    updated_ms: live.updated || row.updated_ms,
    done_state: live.done_state != null ? live.done_state : row.done_state,
    has_question: Boolean(live.has_question || row.has_question),
  };
}

function renderMergedSessions() {
  const el = $("sessions");
  const compactEl = $("compact-sessions");
  const live = liveOpencode;
  const pending = (live && live.pending_permissions) || 0;
  const headerBits = [];
  if (pending) headerBits.push(`· ${pending} permission${pending > 1 ? "s" : ""} pending`);
  if (sessionHistory.total) headerBits.push(`· ${sessionHistory.total} recorded`);
  const countText = headerBits.join(" ");
  $("agent-count").textContent = countText;
  $("compact-agent-count").textContent = countText;

  const { items, offset } = sessionHistory;
  const liveRows = (live && live.sessions) || [];
  let html = "";
  const rows = [];

  if (!sessionHistory.available) {
    // History store unreachable: show the live rows alone.
    rows.push(...liveRows);
    if (!liveRows.length) {
      const reason = live && live.error ? ` — ${live.error}` : "";
      html = `<li class="idle"><div class="ntext" style="margin-left:16px">No sessions${esc(reason)}</div></li>`;
    }
  } else if (!items.length) {
    const filtered = sessionHistory.status || sessionHistory.query;
    if (offset > 0) {
      // A page past the end of the recorded list — the notifications list
      // can page deeper than sessions. Wait here instead of falling back
      // to live rows, so the shared pager keeps both lists in step.
      const emptyText = filtered ? "No matching sessions on this page" : "No sessions on this page";
      html = `<li class="idle"><div class="ntext" style="margin-left:16px">${esc(emptyText)}</div></li>`;
    } else if (!filtered && liveRows.length) {
      // Fresh store: fall back to live rows until the history catches up.
      rows.push(...liveRows);
    } else {
      const emptyText = filtered ? "No sessions match" : "No sessions recorded";
      html = `<li class="idle"><div class="ntext" style="margin-left:16px">${esc(emptyText)}</div></li>`;
    }
  } else {
    const liveById = liveSessionMap();
    items.forEach((row) => {
      const s = mergeLiveRow(row, liveById.get(row.id));
      rows.push(s);
    });
  }

  if (rows.length) html = renderGroupedSessions(rows);
  el.innerHTML = html;
  compactSessionRows = rows;
  // The full view reopens the last-viewed conversation once its row is
  // available; any explicit selection cancels the pending restore.
  if (workspaceRestorePending && !compactView && !isMobileCompact() &&
      lastActioned && lastActioned.id && findSessionRow(lastActioned.id) &&
      !transcript && !activeQuestion) {
    selectLastActioned(lastActioned.id);
    openTranscript(lastActioned.id);
  }
  if (isMobileCompact()) {
    renderMobileSessions(compactEl, rows, liveRows);
  } else {
    delete compactEl.dataset.mobileRows;
    compactEl.innerHTML = html;
  }
  updateHistoryPager();
  renderCompactStatus();
}

const NOTE_ICONS = {
  warn: "⚠", question: "?", err: "✗", ok: "✓", gpu: "▲", system: "●",
};

function noteRowHtml(n, interactive) {
  const icon = NOTE_ICONS[n.kind] || "·";
  const meta = [n.detail, ago(n.ts)].filter(Boolean).map(esc).join(" · ");
  const status = n.form_status || "";
  const statusLabel = status ? `<span class="form-status ${esc(status)}">${esc(status)}</span>` : "";
  const openable = Boolean(
    interactive && n.kind === "question" && n.session_id && n.form_id && status === "pending",
  );
  const openAttrs = openable
    ? ` data-session-id="${esc(n.session_id)}" data-form-id="${esc(n.form_id)}" tabindex="0" role="button"`
    : "";
  const sessionLink = interactive && n.kind === "err" && n.text === "Session failed" && n.open_url;
  const completionLink = Boolean(
    interactive && n.kind === "ok" && n.text === "Session completed" && n.open_url,
  );
  const started = n.kind === "system" && n.text === "Dashboard started";
  // Linked rows mark their session viewed (aging it and its whole trail).
  const viewAttrs = (sessionLink || completionLink) && n.session_id
    ? ` data-view-session-id="${esc(n.session_id)}"`
    : "";
  // Settled questions and attended completions drop their attention colors;
  // a viewed session dims its notification rows server-side as well.
  const settled = Boolean(status) && status !== "pending";
  const attended = completionLink && mutedCompletionKeys.has(completionNoteKey(n));
  const viewed = Boolean(n.viewed_ms);
  const classes = [
    n.kind,
    status,
    started ? "started" : "",
    settled || attended ? "muted" : "",
    viewed ? "viewed" : "",
  ]
    .filter(Boolean)
    .map(esc)
    .join(" ");
  const content = `
    <span class="icon">${icon}</span>
    <div style="min-width:0">
      <div class="notification-title"><div class="ntext">${esc(n.text)}</div>${statusLabel}</div>
      ${meta ? `<div class="nmeta">${meta}</div>` : ""}
    </div>`;
  if (completionLink) {
    return `<li class="${classes}" data-note-key="${esc(completionNoteKey(n))}"${viewAttrs}><a class="notification-session-link" href="${esc(n.open_url)}" target="_blank" rel="noopener noreferrer" aria-label="Open completed session conversation">${content}</a></li>`;
  }
  const link = sessionLink
    ? `<a class="notification-session-link" href="${esc(n.open_url)}" target="_blank" rel="noopener noreferrer" aria-label="Open failed session conversation">${content}</a>`
    : content;
  return `<li class="${classes}"${openAttrs}${viewAttrs}>${link}</li>`;
}

function renderNotifications(notes) {
  liveNotes = Array.isArray(notes) ? notes : [];
  renderNotesPanel();
  syncActiveQuestionStatus(liveNotes);
}

/* The notifications area doubles as the front page of recorded history:
 * live rows while on the newest page, stored pages from
 * /api/history/notifications when paging back. Stored rows are read-only —
 * only the live page carries question answering, session links, and
 * viewed marking. */
function renderNotesPanel() {
  const el = $("notes");
  if (!noteHistory.remote || !noteHistory.available) {
    const items = liveNotes.slice(-HISTORY_PAGE_SIZE).reverse();
    if (!items.length) {
      el.innerHTML = `<li class="empty">Nothing yet — events will appear here.</li>`;
    } else {
      el.innerHTML = items.map((n) => noteRowHtml(n, true)).join("");
    }
  } else if (!noteHistory.items.length) {
    const emptyText = noteHistory.total ? "No notifications on this page." : "No notifications recorded.";
    el.innerHTML = `<li class="empty">${emptyText}</li>`;
  } else {
    el.innerHTML = noteHistory.items.map((n) => noteRowHtml(n, false)).join("");
  }
  updateHistoryPager();
}

/* Filter changes return the notifications area to the live front page. */
function resetNotesToLivePage() {
  noteHistory.remote = false;
  noteHistory.offset = 0;
  renderNotesPanel();
}

/* ---------- notification bell and drawer (full view) ---------- */

/* The header bell carries the attention count: pending questions plus
 * completions not yet opened. */
function actionableNoteCount() {
  let count = 0;
  for (const note of liveNotifications) {
    if (isActionableQuestion(note) || isActionableCompletion(note)) count += 1;
  }
  return count;
}

function updateBellCount() {
  const badge = $("bell-count");
  if (!badge) return;
  const count = actionableNoteCount();
  badge.textContent = String(count);
  badge.hidden = count === 0;
  $("notifications-bell").setAttribute(
    "aria-label",
    count ? `Notifications — ${count} need attention` : "Notifications"
  );
}

/* The drawer is the full view's only notifications surface: live feed,
 * stored history, sound controls, and shortcut help. */
function setNotificationsDrawer(open) {
  const drawer = $("notifications-drawer");
  if (!drawer) return;
  drawer.hidden = !open;
  $("notifications-bell").setAttribute("aria-expanded", String(open));
  if (open) {
    // Opening always lands on the newest events.
    resetNotesToLivePage();
  }
}

function closeNotificationsDrawer({ focus = true } = {}) {
  if ($("notifications-drawer").hidden) return;
  setNotificationsDrawer(false);
  if (focus) $("notifications-bell").focus();
}

function initializeNotificationsDrawer() {
  $("notifications-bell").addEventListener("click", () => {
    const opening = $("notifications-drawer").hidden;
    setNotificationsDrawer(opening);
    if (!opening) $("notifications-bell").focus();
  });
  $("notifications-drawer-close").addEventListener("click", () => closeNotificationsDrawer());
  document.addEventListener("click", (event) => {
    if ($("notifications-drawer").hidden) return;
    if (event.target.closest("#notifications-control")) return;
    closeNotificationsDrawer({ focus: false });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || $("notifications-drawer").hidden) return;
    event.preventDefault();
    closeNotificationsDrawer();
  });
}

function isAttentionNote(note) {
  return (note.kind === "question" && note.text === "Question needs response")
    || (note.kind === "ok" && note.text === "Session completed");
}

function attentionNoteKey(note) {
  return note.event_id || [note.ts, note.kind, note.text, note.detail].join("|");
}

function completionNoteKey(note) {
  // Persisted notes keep their database id across restarts; live notes
  // without a store fall back to the attention-tracking composite.
  return note.id ? `id:${note.id}` : attentionNoteKey(note);
}

function loadMutedCompletionKeys() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(MUTED_COMPLETIONS_PREFERENCE_KEY));
    if (Array.isArray(saved)) {
      for (const key of saved) mutedCompletionKeys.add(String(key));
    }
  } catch (err) {
    // Muting lasts for this page when browser storage is unavailable.
  }
}

function saveMutedCompletionKeys() {
  try {
    window.localStorage.setItem(
      MUTED_COMPLETIONS_PREFERENCE_KEY,
      JSON.stringify([...mutedCompletionKeys]),
    );
  } catch (err) {
    // Storage may be unavailable in private browsing or restricted contexts.
  }
}

function markCompletionMuted(key) {
  if (!key || mutedCompletionKeys.has(key)) return;
  mutedCompletionKeys.add(key);
  while (mutedCompletionKeys.size > 200) {
    mutedCompletionKeys.delete(mutedCompletionKeys.values().next().value);
  }
  saveMutedCompletionKeys();
  for (const item of $("notes").querySelectorAll("li[data-note-key]")) {
    if (item.dataset.noteKey === key) item.classList.add("muted");
  }
}

function playChime() {
  if (!alertsEnabled || !alertAudio || alertAudio.state !== "running") return;

  const start = alertAudio.currentTime;
  const oscillator = alertAudio.createOscillator();
  const volume = alertAudio.createGain();
  oscillator.type = "sine";
  oscillator.frequency.setValueAtTime(880, start);
  oscillator.frequency.setValueAtTime(1175, start + 0.14);
  volume.gain.setValueAtTime(0.0001, start);
  volume.gain.exponentialRampToValueAtTime(0.12, start + 0.02);
  volume.gain.setValueAtTime(0.12, start + 0.12);
  volume.gain.exponentialRampToValueAtTime(0.0001, start + 0.3);
  oscillator.connect(volume);
  volume.connect(alertAudio.destination);
  oscillator.start(start);
  oscillator.stop(start + 0.31);
}

function playCompletionChime() {
  if (!completionSoundEnabled) return;
  playChime();
}

function playQuestionFallbackChime() {
  if (!questionSoundEnabled) return;
  playChime();
}

function recordDesktopNotification() {
  const now = Date.now();
  const questionSoundAllowed = lastDesktopNotificationAt === null
    || now - lastDesktopNotificationAt >= QUESTION_SOUND_COOLDOWN_MS;
  lastDesktopNotificationAt = now;
  return questionSoundAllowed;
}

function openSessionInCurrentView(sessionId, openUrl = "") {
  // Both views share the conversation workspace: notifications, shortcuts,
  // and new sessions open the conversation in place. Modified clicks on
  // linked rows keep the OpenCode Web UI handoff.
  if (!sessionId) return;
  if (activeQuestion) closeQuestion(false, true);
  if (isMobileCompact()) {
    openMobileRoute({ screen: "workspace", sessionId, openUrl });
    return;
  }
  if (transcript && transcript.sessionId === sessionId) return;
  selectLastActioned(sessionId);
  const row = findSessionRow(sessionId);
  if (row && !row.deleted && row.status === "completed") markSessionViewed(sessionId);
  if (row && row.deleted) return;
  openTranscript(sessionId, openUrl || "");
}

function showDesktopNotification(title, options) {
  // Ask the OS to keep the notification visible, then close it ourselves so it
  // cannot linger indefinitely. The OS may still dismiss it earlier.
  const notification = new Notification(title, { ...options, requireInteraction: true });
  window.setTimeout(() => notification.close(), NOTIFICATION_DISPLAY_MS);
  return notification;
}

function alertForCompletedSession(note) {
  if (!alertsEnabled) return;
  recordDesktopNotification();
  const detail = note.detail || "An OpenCode session has completed.";
  try {
    const notification = showDesktopNotification("Session complete", {
      body: detail,
      icon: "/notification-moose.svg",
      tag: `session-complete-${note.ts}`,
      silent: true,
    });
    notification.onclick = () => {
      notification.close();
      window.focus();
      markCompletionMuted(completionNoteKey(note));
      openSessionInCurrentView(note.session_id, note.open_url);
    };
  } catch (err) {
    // Keep the chime useful even if the browser blocks the desktop notification.
  }
  playCompletionChime();
}

function alertForQuestion(note) {
  if (!alertsEnabled) return;
  const questionSoundAllowed = recordDesktopNotification();
  const detail = note.detail
    ? `${note.detail} is waiting for your answer.`
    : "An OpenCode session is waiting for your answer.";
  try {
    const notification = showDesktopNotification("OpenCode needs you", {
      body: detail,
      icon: "/notification-beaver.svg",
      tag: `question-${note.event_id || note.ts}`,
      silent: true,
    });
    notification.onclick = () => {
      notification.close();
      window.focus();
      if (note.session_id && note.form_id) openQuestion(note.session_id, note.form_id);
    };
  } catch (err) {
    // The spoken alert still helps if the browser blocks desktop notifications.
  }

  if (!questionSoundEnabled || !questionSoundAllowed) return;
  if ("speechSynthesis" in window && "SpeechSynthesisUtterance" in window) {
    const utterance = new SpeechSynthesisUtterance("Huh?");
    utterance.rate = 0.9;
    utterance.pitch = 1.2;
    utterance.volume = 0.8;
    utterance.onerror = () => playQuestionFallbackChime();
    window.speechSynthesis.speak(utterance);
  } else {
    playQuestionFallbackChime();
  }
}

function questionEndpoint(sessionId, formId) {
  return `/api/opencode/session/${encodeURIComponent(sessionId)}/form/${encodeURIComponent(formId)}`;
}

function sessionViewedEndpoint(sessionId) {
  return `/api/opencode/session/${encodeURIComponent(sessionId)}/viewed`;
}

function sessionDoneEndpoint(sessionId) {
  return `/api/opencode/session/${encodeURIComponent(sessionId)}/done`;
}

function updateSessionDoneCopies(sessionId, doneState) {
  const rows = [
    ...compactSessionRows,
    ...sessionHistory.items,
    ...((liveOpencode && liveOpencode.sessions) || []),
  ];
  const seen = new Set();
  for (const row of rows) {
    if (!row || row.id !== sessionId || seen.has(row)) continue;
    seen.add(row);
    if (doneState == null) delete row.done_state;
    else row.done_state = doneState ? 1 : 0;
  }
}

function sessionActionMessage(message, sessionId = "", undoState = undefined) {
  const region = $("session-action-feedback");
  if (!region) return;
  if (sessionFeedbackTimer) clearTimeout(sessionFeedbackTimer);
  region.replaceChildren();
  const text = document.createElement("span");
  text.textContent = message;
  region.append(text);
  if (sessionId && undoState !== undefined) {
    const undo = document.createElement("button");
    undo.type = "button";
    undo.className = "session-undo-button";
    undo.textContent = "Undo";
    undo.addEventListener("click", () => {
      void setSessionDone(sessionId, undoState, {
        message: undoState === null ? "Restored automatic status" : undoState ? "Marked done" : "Reopened",
        allowUndo: false,
      });
    }, { once: true });
    region.append(undo);
  }
  region.hidden = false;
  sessionFeedbackTimer = setTimeout(() => {
    region.hidden = true;
    region.replaceChildren();
  }, 6000);
}

async function setSessionDone(sessionId, doneState, options = {}) {
  if (!sessionId || (doneState !== null && typeof doneState !== "boolean")) return;
  const row = findSessionRow(sessionId) ||
    sessionHistory.items.find((item) => item.id === sessionId);
  if (!row) return;
  const activeControl = document.activeElement && document.activeElement.closest
    ? document.activeElement.closest(
      ".session-card[data-session-id], [data-session-done-toggle][data-session-id]"
    )
    : null;
  const restoreFocus = Boolean(activeControl && activeControl.dataset.sessionId === sessionId);
  const focusToggle = Boolean(activeControl && activeControl.matches("[data-session-done-toggle]"));
  const refocus = () => {
    if (!restoreFocus) return;
    const selector = focusToggle ? "[data-session-done-toggle]" : ".session-card";
    const target = [...document.querySelectorAll(`${selector}[data-session-id]`)]
      .find((element) => element.dataset.sessionId === sessionId && element.getClientRects().length);
    if (target) target.focus({ preventScroll: true });
  };
  const previous = row.done_state == null ? null : Number(row.done_state) === 1;
  updateSessionDoneCopies(sessionId, doneState);
  renderMergedSessions();
  refocus();
  if (options.announce !== false) {
    sessionActionMessage(
      options.message || (
        doneState === null ? "Restored automatic session status"
          : doneState ? "Marked done" : "Reopened"
      ),
      sessionId,
      options.allowUndo === false ? undefined : previous
    );
  }
  try {
    const response = await fetch(sessionDoneEndpoint(sessionId), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ done: doneState }),
    });
    if (handleAuthLoss(response)) throw new Error("Dashboard session expired.");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
  } catch (error) {
    updateSessionDoneCopies(sessionId, previous);
    renderMergedSessions();
    refocus();
    sessionActionMessage("Could not update this session's Done state.");
  }
}

function clearSessionDrag(list) {
  if (!list) return;
  list.classList.remove("session-dragging");
  list.querySelectorAll(".dragging, .drop-target").forEach((element) => {
    element.classList.remove("dragging", "drop-target");
  });
}

function sessionDropTarget(list, target) {
  const item = target && target.closest("li[data-drop-group], li[data-session-group]");
  if (!item || !list.contains(item)) return null;
  const group = item.dataset.dropGroup || item.dataset.sessionGroup;
  return group ? { item, done: group === "done" } : null;
}

function selectSessionDropTarget(list, target) {
  list.querySelectorAll(".drop-target").forEach((item) => item.classList.remove("drop-target"));
  const drop = sessionDropTarget(list, target);
  if (!drop) return null;
  drop.item.classList.add("drop-target");
  return drop;
}

function finishSessionDrag(id, list, done) {
  clearSessionDrag(list);
  sessionDrag = null;
  touchSessionDrag = null;
  suppressSessionClick = { id, until: Date.now() + 350 };
  const row = findSessionRow(id) || sessionHistory.items.find((item) => item.id === id);
  if (row && isSessionDone(row) !== done) void setSessionDone(id, done);
}

function initializeSessionDoneInteractions() {
  const lists = [$("sessions"), $("compact-sessions")].filter(Boolean);
  document.addEventListener("click", (event) => {
    if (!suppressSessionClick || Date.now() > suppressSessionClick.until) {
      suppressSessionClick = null;
      return;
    }
    const card = event.target.closest &&
      event.target.closest(
        ".session-card[data-session-id], [data-session-done-toggle][data-session-id]"
      );
    if (!card || card.dataset.sessionId !== suppressSessionClick.id) return;
    event.preventDefault();
    event.stopPropagation();
    suppressSessionClick = null;
  }, true);
  for (const list of lists) {
    list.addEventListener("click", (event) => {
      const button = event.target.closest("[data-session-done-toggle]");
      if (!button) return;
      event.preventDefault();
      event.stopPropagation();
      const row = findSessionRow(button.dataset.sessionId) ||
        sessionHistory.items.find((item) => item.id === button.dataset.sessionId);
      if (row) void setSessionDone(button.dataset.sessionId, !isSessionDone(row));
    });
    list.addEventListener("dragstart", (event) => {
      const card = event.target.closest(
        ".session-card[data-session-id], [data-session-done-toggle][data-session-id]"
      );
      if (!card) return;
      const row = findSessionRow(card.dataset.sessionId) ||
        sessionHistory.items.find((item) => item.id === card.dataset.sessionId);
      if (!row) {
        event.preventDefault();
        return;
      }
      sessionDrag = { id: card.dataset.sessionId, list };
      list.classList.add("session-dragging");
      card.classList.add("dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", card.dataset.sessionId);
    });
    list.addEventListener("dragover", (event) => {
      if (!sessionDrag || sessionDrag.list !== list) return;
      const drop = selectSessionDropTarget(list, event.target);
      if (!drop) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
    });
    list.addEventListener("drop", (event) => {
      if (!sessionDrag || sessionDrag.list !== list) return;
      const drop = sessionDropTarget(list, event.target);
      if (!drop) return;
      event.preventDefault();
      finishSessionDrag(sessionDrag.id, list, drop.done);
    });
    list.addEventListener("dragend", () => {
      clearSessionDrag(list);
      sessionDrag = null;
    });
    list.addEventListener("touchstart", (event) => {
      if (event.touches.length !== 1) return;
      const card = event.target.closest(
        ".session-card[data-session-id], [data-session-done-toggle][data-session-id]"
      );
      if (!card) return;
      const touch = event.touches[0];
      const state = {
        id: card.dataset.sessionId,
        list,
        card,
        x: touch.clientX,
        y: touch.clientY,
        xNow: touch.clientX,
        yNow: touch.clientY,
        dragging: false,
        timer: null,
      };
      touchSessionDrag = state;
      state.timer = setTimeout(() => {
        if (touchSessionDrag !== state) return;
        state.dragging = true;
        list.classList.add("session-dragging");
        card.classList.add("dragging");
      }, 450);
    }, { passive: true });
  }
  document.addEventListener("touchmove", (event) => {
    const state = touchSessionDrag;
    if (!state || event.touches.length !== 1) return;
    const touch = event.touches[0];
    state.xNow = touch.clientX;
    state.yNow = touch.clientY;
    if (!state.dragging) {
      if (Math.hypot(touch.clientX - state.x, touch.clientY - state.y) > 10) {
        clearTimeout(state.timer);
        touchSessionDrag = null;
      }
      return;
    }
    event.preventDefault();
    selectSessionDropTarget(
      state.list,
      document.elementFromPoint(touch.clientX, touch.clientY)
    );
  }, { passive: false });
  document.addEventListener("touchend", (event) => {
    const state = touchSessionDrag;
    if (!state) return;
    clearTimeout(state.timer);
    if (state.dragging) {
      const target = document.elementFromPoint(state.xNow, state.yNow);
      const drop = sessionDropTarget(state.list, target);
      if (drop) finishSessionDrag(state.id, state.list, drop.done);
      else {
        suppressSessionClick = { id: state.id, until: Date.now() + 350 };
        clearSessionDrag(state.list);
        touchSessionDrag = null;
      }
    } else {
      touchSessionDrag = null;
    }
  }, { passive: true });
  document.addEventListener("touchcancel", () => {
    if (!touchSessionDrag) return;
    clearTimeout(touchSessionDrag.timer);
    clearSessionDrag(touchSessionDrag.list);
    touchSessionDrag = null;
  }, { passive: true });
  document.addEventListener("keydown", (event) => {
    if (!doneShortcutShouldFire(event)) return;
    const focusedCard = event.target.closest &&
      event.target.closest(".session-card[data-session-id], [data-session-done-toggle][data-session-id]");
    const sessionId = focusedCard && focusedCard.dataset.sessionId
      ? focusedCard.dataset.sessionId
      : lastActioned && lastActioned.id;
    if (!sessionId) return;
    const row = findSessionRow(sessionId) ||
      sessionHistory.items.find((item) => item.id === sessionId);
    if (!row) return;
    event.preventDefault();
    void setSessionDone(sessionId, !isSessionDone(row));
  });
}

/* Viewing a session — from its block, card, linked notification, or the
 * completion pop-up — ages it immediately and dims its notification rows. */
function markSessionViewed(sessionId) {
  if (!sessionId) return;
  const viewedAt = Date.now();
  for (const row of compactSessionRows) {
    if (row.id === sessionId) row.viewed_ms = viewedAt;
  }
  for (const row of sessionHistory.items) {
    if (row.id === sessionId) row.viewed_ms = viewedAt;
  }
  const liveRows = (liveOpencode && liveOpencode.sessions) || [];
  for (const row of liveRows) {
    if (row.id === sessionId) row.viewed_ms = viewedAt;
  }
  if (lastActioned && lastActioned.id === sessionId && lastActioned.row) {
    lastActioned.row.viewed_ms = viewedAt;
  }
  // Refresh the compact detail pane immediately; the next poll re-syncs both views.
  renderCompactStatus();
  fetch(sessionViewedEndpoint(sessionId), { method: "POST" })
    .then(() => tick())
    .catch(() => {
      // The next poll picks the change up once the server is reachable.
    });
}

/* ---------- open the latest active notification ('n' / Open latest) ---------- */

function isActionableQuestion(note) {
  // Pending questions keep a usable form; the dialog itself reports questions
  // that another OpenCode client settles between polls.
  return Boolean(
    note.kind === "question"
      && note.form_status === "pending"
      && note.session_id
      && note.form_id
  );
}

function isActionableCompletion(note) {
  // Linked completions stay actionable until they are opened; viewed or
  // locally muted ones are skipped, so repeated presses walk down the list.
  return Boolean(
    note.kind === "ok"
      && note.text === "Session completed"
      && note.open_url
      && note.session_id
      && !note.viewed_ms
      && !mutedCompletionKeys.has(completionNoteKey(note))
  );
}

function latestActionableNote(notes) {
  // The feed arrives oldest-first; walk it newest-first so the newest action
  // item wins whatever kind it is — a fresh completion outranks an older
  // pending question. Warnings, failures, and settled or attended rows are
  // never picked up on the way.
  const list = notes || [];
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const note = list[i];
    if (isActionableQuestion(note)) return { type: "question", note };
    if (isActionableCompletion(note)) return { type: "completion", note };
  }
  return null;
}

function setNotesStatus(message) {
  // Quiet, screen-reader-announced feedback where the shortcut does something
  // other than opening a dialog or a tab.
  const status = $("notes-status");
  status.textContent = message;
  if (notesStatusTimer) {
    window.clearTimeout(notesStatusTimer);
    notesStatusTimer = null;
  }
  if (message) {
    notesStatusTimer = window.setTimeout(() => {
      status.textContent = "";
      notesStatusTimer = null;
    }, NOTES_STATUS_CLEAR_MS);
  }
}

function openLatestActiveNotification() {
  // Refuse to act on stale data: backendOnline drops as soon as a poll fails
  // and lastFetchOk stays 0 until the first poll succeeds.
  if (!backendOnline || !lastFetchOk) {
    setNotesStatus(
      backendOnline
        ? "Connecting to the dashboard backend…"
        : "Backend offline — notifications may be stale."
    );
    // Show the drawer so the spoken feedback is visible too.
    if (!compactView) setNotificationsDrawer(true);
    return;
  }
  const latest = latestActionableNote(liveNotifications);
  if (!latest) {
    setNotesStatus("No active notifications.");
    // Show the drawer so the spoken feedback is visible too.
    if (!compactView) setNotificationsDrawer(true);
    return;
  }
  setNotesStatus("");
  const note = latest.note;
  if (latest.type === "question") {
    openQuestion(note.session_id, note.form_id);
    return;
  }
  // Same semantics as clicking the completion row in the drawer: open the
  // conversation, then age the card and dim its rows.
  markCompletionMuted(completionNoteKey(note));
  openSessionInCurrentView(note.session_id, note.open_url);
}

function isTypingTarget(target) {
  // Text-entry controls keep their keystrokes; a focused button, link, or
  // notification row is not typing, and 'n' still works from there.
  if (!target || target === document || target === window) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable === true;
}

function notificationShortcutShouldFire(event) {
  if (activeQuestion) return false; // never steal keys mid-answer
  if (event.ctrlKey || event.altKey || event.metaKey) return false;
  if (event.repeat || event.isComposing) return false;
  if (typeof event.key !== "string" || event.key.toLowerCase() !== "n") return false;
  return !isTypingTarget(event.target);
}

function doneShortcutShouldFire(event) {
  if (activeQuestion || document.querySelector("dialog[open]")) return false;
  if (transcript && (transcript.agentMenuOpen || transcript.modelMenuOpen)) return false;
  if (event.ctrlKey || event.altKey || event.metaKey) return false;
  if (event.repeat || event.isComposing || event.keyCode === 229) return false;
  if (typeof event.key !== "string" || event.key.toLowerCase() !== "d") return false;
  return !isTypingTarget(event.target);
}

function initializeNotificationShortcut() {
  document.addEventListener("keydown", (event) => {
    if (!notificationShortcutShouldFire(event)) return;
    event.preventDefault();
    openLatestActiveNotification();
  });
}

function setQuestionStatus(message, error = false) {
  const status = $("question-status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

function syncActiveQuestionStatus(notes) {
  if (!activeQuestion || !activeQuestion.fields) return;
  const note = notes.find((item) =>
    item.session_id === activeQuestion.sessionId && item.form_id === activeQuestion.formId
  );
  if (!note || !["answered", "cancelled", "closed"].includes(note.form_status)) return;
  const status = note.form_status;
  activeQuestion.settled = true;
  $("question-submit").disabled = true;
  $("question-title").textContent =
    status === "cancelled" ? "Question cancelled"
      : status === "closed" ? "Question closed"
        : "Question answered";
  setQuestionStatus(
    status === "cancelled"
      ? "This question was cancelled in another OpenCode client."
      : status === "closed"
        ? "This question is no longer pending."
        : "This question was answered in another OpenCode client."
  );
  $("question-fields").querySelectorAll("input, button").forEach((element) => {
    element.disabled = true;
  });
  updateCompactQuestionNavigation();
  window.clearTimeout(questionSettleTimer);
  questionSettleTimer = window.setTimeout(closeQuestion, 1400);
}

function appendQuestionField(container, field, index) {
  const key = typeof field.key === "string" ? field.key : `field${index}`;
  const labelText = field.title || field.label || key;
  const group = document.createElement("div");
  group.className = "question-field";
  group.dataset.fieldKey = key;
  group.hidden = Boolean(field.hidden);
  group.__fieldSpec = field;

  const label = document.createElement("label");
  label.textContent = labelText;
  group.appendChild(label);

  if (field.description) {
    const description = document.createElement("div");
    description.className = "field-description";
    description.textContent = field.description;
    group.appendChild(description);
  }

  if (field.type === "external") {
    let externalUrl;
    try {
      externalUrl = new URL(field.url);
    } catch (error) {
      externalUrl = null;
    }
    if (externalUrl && ["http:", "https:"].includes(externalUrl.protocol)) {
      const link = document.createElement("a");
      link.href = externalUrl.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = field.url;
      group.appendChild(link);
    } else {
      const warning = document.createElement("span");
      warning.className = "field-description";
      warning.textContent = "This external step has an invalid URL.";
      group.appendChild(warning);
    }
    container.appendChild(group);
    return;
  }

  if (field.type === "multiselect") {
    group.appendChild(buildAnswerCards(field, key, labelText, "multiselect"));
    container.appendChild(group);
    return;
  }

  const options = Array.isArray(field.options) ? field.options : [];
  if (options.length || field.type === "boolean") {
    group.appendChild(buildAnswerCards(field, key, labelText, "single"));
    if (field.custom && options.length) {
      const customInput = document.createElement("input");
      customInput.type = "text";
      customInput.className = "custom-option";
      customInput.placeholder = "Enter a custom value";
      customInput.dataset.fieldKey = key;
      customInput.hidden = true;
      customInput.disabled = true;
      customInput.addEventListener("input", updateQuestionVisibility);
      group.appendChild(customInput);
    }
    container.appendChild(group);
    return;
  }

  label.htmlFor = `question-field-${index}`;
  const input = document.createElement("input");
  input.type = ["number", "integer"].includes(field.type) ? "number" : "text";
  if (input.type === "number") input.step = field.type === "integer" ? "1" : "any";
  if (input.type === "number" && field.minimum != null) input.min = field.minimum;
  if (input.type === "number" && field.maximum != null) input.max = field.maximum;
  if (field.format === "email") input.type = "email";
  if (field.format === "uri") input.type = "url";
  if (field.format === "date") input.type = "date";
  if (field.format === "date-time") input.type = "datetime-local";
  if (field.minLength != null) input.minLength = field.minLength;
  if (field.maxLength != null) input.maxLength = field.maxLength;
  if (field.pattern) input.pattern = field.pattern;
  if (field.placeholder) input.placeholder = field.placeholder;
  input.id = `question-field-${index}`;
  input.dataset.fieldKey = key;
  input.dataset.fieldType = field.type || "string";
  if (field.default != null) input.value = String(field.default);
  if (field.required) input.required = true;
  group.appendChild(input);
  input.addEventListener("input", updateQuestionVisibility);
  container.appendChild(group);
}

function answerCardOptions(field) {
  if (field.type === "boolean" && !(Array.isArray(field.options) && field.options.length)) {
    return [{ value: "true", label: "Yes" }, { value: "false", label: "No" }];
  }
  return Array.isArray(field.options) ? field.options : [];
}

function buildAnswerCards(field, key, labelText, mode) {
  const cards = document.createElement("div");
  cards.className = "answer-cards";
  cards.dataset.fieldKey = key;
  cards.dataset.fieldType = mode;
  if (mode === "single") {
    cards.setAttribute("role", "radiogroup");
    cards.setAttribute("aria-label", labelText);
  }

  const addCard = (value, text, description = "") => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "answer-card" + (mode === "multiselect" ? " toggle" : "");
    card.dataset.value = value;
    const title = document.createElement("span");
    title.className = "answer-card-title";
    title.textContent = text;
    card.appendChild(title);
    if (description.trim()) {
      const detail = document.createElement("span");
      detail.className = "answer-card-description";
      detail.textContent = description;
      card.appendChild(detail);
    }
    card.tabIndex = cards.querySelector(".answer-card") ? -1 : 0;
    if (mode === "single") {
      card.setAttribute("role", "radio");
      card.setAttribute("aria-checked", "false");
      card.addEventListener("click", () => chooseSingleCard(card));
    } else {
      card.setAttribute("aria-pressed", "false");
      card.addEventListener("click", () => {
        const pressed = card.getAttribute("aria-pressed") !== "true";
        card.setAttribute("aria-pressed", String(pressed));
        card.classList.toggle("selected", pressed);
        updateQuestionVisibility();
      });
    }
    cards.appendChild(card);
    return card;
  };

  for (const option of answerCardOptions(field)) {
    const optionObject = typeof option === "object" && option !== null;
    const value = String(optionObject ? option.value : option);
    const text = String(optionObject ? option.label || option.value : option);
    const description = optionObject && typeof option.description === "string"
      ? option.description
      : "";
    const card = addCard(value, text, description);
    if (mode === "single") {
      if (field.default != null && String(field.default) === value) selectAnswerCard(cards, card);
    } else if (Array.isArray(field.default) && field.default.map(String).includes(value)) {
      card.setAttribute("aria-pressed", "true");
      card.classList.add("selected");
    }
  }

  if (field.custom && mode === "single") {
    addCard("__custom__", "Enter a custom value…");
  }

  return cards;
}

function selectAnswerCard(cards, card) {
  cards.dataset.value = card.dataset.value;
  for (const item of cards.querySelectorAll(".answer-card")) {
    const selected = item === card;
    item.classList.toggle("selected", selected);
    if (item.getAttribute("role") === "radio") item.setAttribute("aria-checked", String(selected));
  }
}

function chooseSingleCard(card) {
  if (card.disabled) return;
  const cards = card.closest(".answer-cards");
  const group = card.closest(".question-field");
  selectAnswerCard(cards, card);
  updateQuestionVisibility();
  if (card.dataset.value === "__custom__") {
    const custom = group.querySelector(".custom-option");
    if (custom) custom.focus();
    setQuestionStatus("");
    return;
  }
  if (activeQuestion && activeQuestion.inline) {
    const pages = [...$("question-fields").querySelectorAll(".question-field:not([hidden])")];
    const currentIndex = pages.indexOf(group);
    if (currentIndex >= 0 && currentIndex < pages.length - 1) {
      activeQuestion.currentFieldIndex = currentIndex + 1;
      renderQuestionPage();
      focusQuestionPage(pages[currentIndex + 1]);
      setQuestionStatus("");
      return;
    }
    if (isMobileCompact()) {
      setQuestionStatus("");
      return;
    }
    if (questionFormComplete()) {
      submitCurrentQuestion();
      return;
    }
    setQuestionStatus("Complete or correct the highlighted answers before submitting.");
    return;
  }
  const complete = questionFormComplete();
  if (!questionNeedsSubmitCard() && complete) {
    submitCurrentQuestion();
    return;
  }
  setQuestionStatus(complete ? "" : "Answer the remaining fields to submit.");
}

function focusAnswerCard(card) {
  for (const item of card.closest(".answer-cards").querySelectorAll(".answer-card")) {
    item.tabIndex = item === card ? 0 : -1;
  }
  card.focus();
}

function currentQuestionAnswers() {
  const answer = {};
  const fields = activeQuestion && activeQuestion.fields ? activeQuestion.fields : [];
  const groups = $("question-fields").querySelectorAll(".question-field");
  for (const [index, field] of fields.entries()) {
    const group = groups[index];
    if (!group || field.type === "external") continue;
    if (field.hidden && field.default !== undefined) {
      answer[field.key] = field.default;
      continue;
    }
    if (group.hidden) continue;
    if (field.type === "multiselect") {
      answer[field.key] = [...group.querySelectorAll('.answer-card[aria-pressed="true"]')]
        .map((card) => card.dataset.value);
      continue;
    }
    const cards = group.querySelector(".answer-cards");
    if (cards) {
      let value = cards.dataset.value || "";
      if (value === "__custom__") {
        const custom = group.querySelector(".custom-option");
        value = custom ? custom.value : "";
      }
      if (field.type === "boolean" && value !== "") {
        answer[field.key] = value === "true";
      } else if (["number", "integer"].includes(field.type) && value !== "") {
        answer[field.key] = Number(value);
      } else {
        answer[field.key] = value;
      }
      continue;
    }
    const input = group.querySelector("input[data-field-key]");
    if (!input) continue;
    if (["number", "integer"].includes(field.type) && input.value !== "") {
      answer[field.key] = Number(input.value);
    } else {
      answer[field.key] = input.value;
    }
  }
  return answer;
}

function questionFormComplete() {
  return firstIncompleteQuestionIndex() < 0;
}

function firstIncompleteQuestionIndex() {
  const fields = activeQuestion && activeQuestion.fields ? activeQuestion.fields : [];
  const groups = $("question-fields").querySelectorAll(".question-field");
  for (const [index, field] of fields.entries()) {
    const group = groups[index];
    if (!group || field.type === "external" || field.hidden || group.hidden) continue;
    if (field.type === "multiselect") {
      const minimum = field.minItems != null ? field.minItems : (field.required ? 1 : 0);
      const selected = group.querySelectorAll('.answer-card[aria-pressed="true"]').length;
      if (selected < minimum) return index;
      continue;
    }
    const cards = group.querySelector(".answer-cards");
    if (cards) {
      const value = cards.dataset.value || "";
      if (field.required && value === "") return index;
      if (value === "__custom__") {
        const custom = group.querySelector(".custom-option");
        if (!custom || !custom.value.trim()) return index;
      }
      continue;
    }
    const input = group.querySelector("input[data-field-key]");
    if (input && !input.checkValidity()) return index;
  }
  return -1;
}

function questionNeedsSubmitCard() {
  const fields = activeQuestion && activeQuestion.fields ? activeQuestion.fields : [];
  const answerable = fields.filter((field) => field.type !== "external" && !field.hidden);
  if (answerable.length > 1) return true;
  return [...$("question-fields").querySelectorAll(".question-field")].some((group) => {
    if (group.hidden) return false;
    if (group.querySelector('.answer-cards[data-field-type="multiselect"]')) return true;
    return [...group.querySelectorAll("input")].some((input) => !input.hidden);
  });
}

function renderQuestionPage() {
  if (!activeQuestion || !activeQuestion.inline) {
    $("question-fields").querySelectorAll(".question-field").forEach((group) => {
      group.classList.remove("question-page-inactive");
    });
    $("question-submit").hidden = !activeQuestion || !questionNeedsSubmitCard();
    updateCompactQuestionNavigation();
    return;
  }

  const allGroups = [...$("question-fields").querySelectorAll(".question-field")];
  const visibleGroups = allGroups.filter((group) => !group.hidden);
  if (visibleGroups.length) {
    activeQuestion.currentFieldIndex = Math.min(
      activeQuestion.currentFieldIndex || 0,
      visibleGroups.length - 1
    );
  } else {
    activeQuestion.currentFieldIndex = 0;
  }
  const currentGroup = visibleGroups[activeQuestion.currentFieldIndex];
  allGroups.forEach((group) => {
    group.classList.toggle(
      "question-page-inactive",
      !group.hidden && group !== currentGroup
    );
  });
  const onLastPage = visibleGroups.length <= 1
    || activeQuestion.currentFieldIndex >= visibleGroups.length - 1;
  const hasExternalStep = visibleGroups.some(
    (group) => group.__fieldSpec && group.__fieldSpec.type === "external"
  );
  $("question-submit").hidden =
    !(isMobileCompact() || questionNeedsSubmitCard() || hasExternalStep) || !onLastPage;
  updateCompactQuestionNavigation();
}

function updateQuestionVisibility() {
  const answers = currentQuestionAnswers();
  for (const group of $("question-fields").querySelectorAll(".question-field")) {
    const field = group.__fieldSpec || {};
    if (field.hidden) {
      group.hidden = true;
      continue;
    }
    group.hidden = Array.isArray(field.when) && field.when.some((condition) => {
      const value = answers[condition.key];
      if (value === undefined) return true;
      const matches = Array.isArray(value)
        ? value.includes(condition.value)
        : value === condition.value || String(value) === String(condition.value);
      return condition.op === "neq" ? matches : !matches;
    });
    for (const input of group.querySelectorAll("input")) {
      if (group.hidden) {
        input.disabled = true;
      } else if (input.classList.contains("custom-option")) {
        const cards = group.querySelector(".answer-cards");
        const customSelected = cards && cards.dataset.value === "__custom__";
        input.hidden = !customSelected;
        input.disabled = !customSelected;
        input.required = Boolean(customSelected && field.required);
      } else {
        input.disabled = false;
      }
    }
    for (const card of group.querySelectorAll(".answer-card")) {
      card.disabled = group.hidden;
    }
  }
  // Multi-question forms get numbered headings and dividers between the
  // visible questions (see #question-fields.has-multiple in style.css);
  // single-question forms keep the compact layout.
  const container = $("question-fields");
  container.classList.toggle(
    "has-multiple",
    container.querySelectorAll(".question-field:not([hidden])").length > 1
  );
  renderQuestionPage();
}

async function openQuestion(sessionId, formId) {
  // Questions always present inline in the shared workspace panel.
  if (isMobileCompact() &&
      (mobileRoute.sessionId !== sessionId || mobileRoute.formId !== formId)) {
    openMobileRoute({ screen: "workspace", sessionId, formId });
    return;
  }
  if (questionSettleTimer) {
    window.clearTimeout(questionSettleTimer);
    questionSettleTimer = null;
  }
  const request = ++questionRequest;
  activeQuestion = { sessionId, formId, inline: true };
  // Keep any covered transcript mounted so dismissing without an answer can
  // restore the exact view. A successful answer explicitly opens this
  // question's session conversation instead.
  selectLastActioned(sessionId);
  setQuestionPresentation(true);
  $("question-title").textContent = "Loading OpenCode question…";
  $("question-description").textContent = "";
  $("question-fields").replaceChildren();
  updateCompactQuestionNavigation();
  $("question-submit").hidden = true;
  $("question-submit").disabled = true;
  setQuestionStatus("Loading question…");

  try {
    const response = await fetch(questionEndpoint(sessionId, formId), { cache: "no-store" });
    const payload = await response.json();
    if (request !== questionRequest) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(payload.error || "Could not load this question.");
    let form = payload;
    while (form && form.data && typeof form.data === "object") form = form.data;
    const settledStatus =
      form && form.state && form.state.status && form.state.status !== "pending"
        ? form.state.status
        : "";
    if (settledStatus) {
      updateQuestionStatusLocally(sessionId, formId, settledStatus);
      // OpenCode can still serve settled forms; show the final state briefly.
      $("question-title").textContent =
        settledStatus === "cancelled" ? "Question cancelled"
          : settledStatus === "answered" ? "Question answered"
            : "Question closed";
      setQuestionStatus(
        settledStatus === "cancelled"
          ? "This question was cancelled in another OpenCode client."
          : settledStatus === "answered"
            ? "This question was answered in another OpenCode client."
            : "This question is no longer pending.",
        true
      );
      $("question-submit").disabled = true;
      activeQuestion.settled = true;
      updateCompactQuestionNavigation();
      questionSettleTimer = window.setTimeout(() => {
        if (settledStatus === "answered") {
          if (!isMobileCompact() && (!transcript || transcript.sessionId !== sessionId)) {
            openTranscript(sessionId);
          }
          closeQuestion(true);
        } else {
          closeQuestion();
        }
      }, 1400);
      return;
    }
    if (!form || !Array.isArray(form.fields) || !form.fields.length) {
      throw new Error("OpenCode returned an invalid or empty form.");
    }
    activeQuestion.fields = form.fields;
    $("question-title").textContent = form.title || "OpenCode question";
    $("question-description").textContent = form.description || "";
    form.fields.forEach((field, index) => appendQuestionField($("question-fields"), field, index));
    $("question-submit").disabled = false;
    updateQuestionVisibility();
    setQuestionStatus("");
    focusQuestionPage($("question-fields").querySelector(".question-field:not([hidden])"));
  } catch (error) {
    if (request !== questionRequest) return;
    $("question-title").textContent = "OpenCode question unavailable";
    setQuestionStatus(error.message || "Could not load this question.", true);
  }
}

function setQuestionInteractive(disabled) {
  $("question-fields").querySelectorAll("input, button").forEach((element) => {
    element.disabled = disabled;
  });
  $("question-submit").disabled = disabled;
}

async function submitCurrentQuestion() {
  if (!activeQuestion || activeQuestion.submitting || activeQuestion.settled) return;
  const submittedQuestion = activeQuestion;
  const form = $("question-form");
  const incompleteIndex = firstIncompleteQuestionIndex();
  if (incompleteIndex >= 0) {
    const visibleGroups = [
      ...$("question-fields").querySelectorAll(".question-field:not([hidden])"),
    ];
    submittedQuestion.currentFieldIndex = visibleGroups.findIndex(
      (group) => group === $("question-fields").querySelectorAll(".question-field")[incompleteIndex]
    );
    renderQuestionPage();
    const currentGroup = visibleGroups[submittedQuestion.currentFieldIndex];
    const control = currentGroup ? currentGroup.querySelector(".answer-card, input") : null;
    if (control) control.focus();
    setQuestionStatus("Complete or correct the highlighted answers before submitting.", true);
    return;
  }
  if (!form.reportValidity()) return;

  for (const field of submittedQuestion.fields || []) {
    if (field.type !== "multiselect" || field.hidden) continue;
    const group = [...$("question-fields").querySelectorAll(".question-field")]
      .find((item) => item.dataset.fieldKey === field.key);
    if (!group || group.hidden) continue;
    const selected = group.querySelectorAll('.answer-card[aria-pressed="true"]').length;
    const minimum = field.minItems != null ? field.minItems : (field.required ? 1 : 0);
    if (selected < minimum) {
      setQuestionStatus(`Select at least ${minimum} option${minimum === 1 ? "" : "s"}.`, true);
      return;
    }
    if (field.maxItems != null && selected > field.maxItems) {
      setQuestionStatus(`Select no more than ${field.maxItems} option${field.maxItems === 1 ? "" : "s"}.`, true);
      return;
    }
  }

  const answer = currentQuestionAnswers();

  submittedQuestion.submitting = true;
  updateCompactQuestionNavigation();
  setQuestionInteractive(true);
  setQuestionStatus("Submitting answer…");
  try {
    const response = await fetch(
      `${questionEndpoint(submittedQuestion.sessionId, submittedQuestion.formId)}/reply`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ answer }),
      }
    );
    const payload = await response.json();
    if (activeQuestion !== submittedQuestion) return;
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(payload.error || "OpenCode could not accept this answer.");
    const answeredId = submittedQuestion.sessionId;
    const answeredFormId = submittedQuestion.formId;
    const wasMobile = isMobileCompact();
    const transcriptWasOpen = Boolean(transcript && transcript.sessionId === answeredId);
    markSessionViewed(answeredId);
    if (wasMobile) {
      answeredMobileForms.add(questionKey(answeredId, answeredFormId));
      renderMergedSessions();
      submittedQuestion.settled = true;
    }
    markQuestionAnsweredLocally(answeredId, answeredFormId);
    // A transcript already open for this session stays mounted beneath the
    // question pane, preserving its scroll and draft. Questions opened from
    // the session list, notifications, or an alert open that same session's
    // conversation instead of returning to the empty workspace.
    if (!isMobileCompact() && !transcriptWasOpen) {
      openTranscript(answeredId);
    }
    closeQuestion(true);
    if (transcriptWasOpen && transcript && transcript.sessionId === answeredId) {
      void refreshTranscript(transcript);
    }
  } catch (error) {
    if (activeQuestion !== submittedQuestion) return;
    submittedQuestion.submitting = false;
    setQuestionStatus(error.message || "Could not submit this answer.", true);
    $("question-submit").disabled = false;
    updateCompactQuestionNavigation();
    updateQuestionVisibility();
  }
}

async function submitQuestion(event) {
  event.preventDefault();
  if (isMobileCompact() && event.type === "submit") return;
  await submitCurrentQuestion();
}

function closeQuestion(returnToChat = false, force = false) {
  if (!force && isMobileCompact() && mobileRoute.formId) {
    if (returnToChat || mobileRoute.fromChat) {
      showMobileChat();
    } else if (mobileRoute.fromSessions) {
      window.history.back();
    } else if (mobileRoute.questionOrigin) {
      openMobileRoute(mobileRoute.questionOrigin);
    } else {
      openMobileRoute({ screen: "sessions" });
    }
    return;
  }
  questionRequest += 1;
  window.clearTimeout(questionSettleTimer);
  questionSettleTimer = null;
  activeQuestion = null;
  $("question-submit").hidden = true;
  setQuestionPresentation(false);
  renderCompactStatus();
}

function processAttentionAlerts(notes) {
  const attentionNotes = (notes || []).filter(isAttentionNote);
  if (!attentionAlertsInitialized) {
    attentionNotes.forEach((note) => seenAttentionNotes.add(attentionNoteKey(note)));
    attentionAlertsInitialized = true;
    return;
  }

  for (const note of attentionNotes) {
    const key = attentionNoteKey(note);
    if (seenAttentionNotes.has(key)) continue;
    seenAttentionNotes.add(key);
    if (note.kind === "question") {
      alertForQuestion(note);
    } else {
      alertForCompletedSession(note);
    }
  }
  while (seenAttentionNotes.size > 100) {
    seenAttentionNotes.delete(seenAttentionNotes.values().next().value);
  }
}

function setSoundButton(id, enabled, category) {
  const button = $(id);
  const state = button.querySelector(".sound-state");
  const blocked = Boolean(soundBlockReason);
  button.classList.toggle("is-muted", !enabled);
  button.classList.toggle("is-blocked", blocked);
  button.disabled = blocked;
  button.setAttribute("aria-pressed", String(enabled && !blocked));
  button.setAttribute(
    "aria-label",
    blocked ? `${category} sound blocked: ${soundBlockReason}` : `${category} sound ${enabled ? "on" : "muted"}`,
  );
  button.title = blocked
    ? soundBlockReason
    : !alertsEnabled
      ? `${enabled ? "Mute" : "Enable"} ${category.toLowerCase()} sound. Click to grant browser alert permission.`
      : `${enabled ? "Mute" : "Enable"} ${category.toLowerCase()} sound`;
  state.textContent = blocked ? "Blocked" : enabled ? "On" : "Off";
}

function updateSoundButtons() {
  setSoundButton("question-sound", questionSoundEnabled, "Question");
  setSoundButton("completion-sound", completionSoundEnabled, "Completion");
}

function saveSoundPreference(key, enabled) {
  try {
    window.localStorage.setItem(key, String(enabled));
  } catch (err) {
    // Storage may be unavailable in private browsing or restricted contexts.
  }
}

function initializeSoundPreferences() {
  try {
    questionSoundEnabled = window.localStorage.getItem(QUESTION_SOUND_PREFERENCE_KEY) !== "false";
    completionSoundEnabled = window.localStorage.getItem(COMPLETION_SOUND_PREFERENCE_KEY) !== "false";
  } catch (err) {
    // Sounds default to enabled when browser storage is unavailable.
  }
  soundBlockReason = getSoundBlockReason();
  updateSoundButtons();
}

function getSoundBlockReason() {
  if (!("Notification" in window)) return "This browser does not support desktop notifications.";
  if (!(window.AudioContext || window.webkitAudioContext)) return "This browser does not support audio alerts.";
  if (Notification.permission === "denied") {
    return "Notifications are blocked. Allow them for this site in browser settings.";
  }
  return "";
}

async function enableAlertsFromGesture() {
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!("Notification" in window) || !AudioContextClass) {
    soundBlockReason = getSoundBlockReason();
    updateSoundButtons();
    return false;
  }

  if (alertsEnabled && alertAudio) {
    try {
      await alertAudio.resume();
      return true;
    } catch (err) {
      return false;
    }
  }

  let candidateAudio = null;
  try {
    // Request permission and activate audio directly from the sound-control gesture.
    const permissionPromise = Notification.permission === "default"
      ? Notification.requestPermission()
      : Promise.resolve(Notification.permission);
    candidateAudio = new AudioContextClass();
    const resumePromise = candidateAudio.resume();
    const permission = await permissionPromise;
    if (permission !== "granted") {
      candidateAudio.close();
      soundBlockReason = getSoundBlockReason() || "Allow notifications for this site to enable alerts.";
      updateSoundButtons();
      return false;
    }
    await resumePromise;
    alertAudio = candidateAudio;
    alertsEnabled = true;
    saveAlertPreference(true);
    soundBlockReason = "";
    updateSoundButtons();
    return true;
  } catch (err) {
    if (candidateAudio) candidateAudio.close();
    return false;
  }
}

function saveAlertPreference(enabled) {
  try {
    window.localStorage.setItem(ALERT_PREFERENCE_KEY, String(enabled));
  } catch (err) {
    // Storage may be unavailable in private browsing or restricted contexts.
  }
}

function initializeSavedAlerts() {
  let savedPreference = false;
  try {
    savedPreference = window.localStorage.getItem(ALERT_PREFERENCE_KEY) === "true";
  } catch (err) {
    // Keep alerts opt-in when browser storage is unavailable.
  }

  soundBlockReason = getSoundBlockReason();
  if (soundBlockReason || !savedPreference || Notification.permission !== "granted") {
    updateSoundButtons();
    return;
  }

  try {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    alertsEnabled = true;
    alertAudio = new AudioContextClass();
    // A browser may require another gesture to resume audio after reload.
    alertAudio.resume().catch(() => updateSoundButtons());
  } catch (err) {
    alertsEnabled = false;
  }
  updateSoundButtons();
}

async function toggleSoundPreference(category) {
  if (soundBlockReason) return;
  if (!alertsEnabled && !(await enableAlertsFromGesture())) return;
  if (alertAudio && alertAudio.state !== "running") {
    try {
      await alertAudio.resume();
    } catch (err) {
      // Keep the selected preference; the browser may require another gesture.
    }
  }

  if (category === "question") {
    questionSoundEnabled = !questionSoundEnabled;
    saveSoundPreference(QUESTION_SOUND_PREFERENCE_KEY, questionSoundEnabled);
    if (!questionSoundEnabled && "speechSynthesis" in window) window.speechSynthesis.cancel();
  } else {
    completionSoundEnabled = !completionSoundEnabled;
    saveSoundPreference(COMPLETION_SOUND_PREFERENCE_KEY, completionSoundEnabled);
  }
  updateSoundButtons();
}

/* ---------- collapsible cards ---------- */

/* W3C APG disclosure-card pattern: the whole card is clickable, the chevron
 * button is the keyboard/screen-reader control, and clicks that select text
 * or hit nested interactive elements do not toggle. Cards start expanded on
 * the first load after a dashboard restart; each card's choice persists
 * across refreshes, keyed to the server run id from /api/summary. */

const COLLAPSIBLE_CARDS = [
  { key: "today", card: "card-today", toggle: "today-toggle", body: "today-body", summary: "today-summary" },
  { key: "hw", card: "card-hw", toggle: "hw-toggle", body: "hw-body", summary: "hw-summary" },
  { key: "llm", card: "card-llm", toggle: "llm-toggle", body: "llm-body", summary: "llm-summary" },
];

const cardState = { run: null, today: true, hw: true, llm: true };

function saveCardState() {
  try {
    window.localStorage.setItem(CARD_STATE_PREFERENCE_KEY, JSON.stringify(cardState));
  } catch (err) {
    // Storage may be unavailable in private browsing or restricted contexts.
  }
}

function loadCardState() {
  let saved = null;
  try {
    saved = JSON.parse(window.localStorage.getItem(CARD_STATE_PREFERENCE_KEY));
  } catch (err) {
    // Fall back to expanded cards when browser storage is unavailable.
  }
  if (!saved || typeof saved !== "object") return;
  if (saved.run != null) cardState.run = saved.run;
  if (typeof saved.today === "boolean") cardState.today = saved.today;
  if (typeof saved.hw === "boolean") cardState.hw = saved.hw;
  if (typeof saved.llm === "boolean") cardState.llm = saved.llm;
}

function applyCardState() {
  for (const cfg of COLLAPSIBLE_CARDS) {
    const expanded = cardState[cfg.key] !== false;
    $(cfg.card).classList.toggle("collapsed", !expanded);
    $(cfg.toggle).setAttribute("aria-expanded", String(expanded));
    $(cfg.body).hidden = !expanded;
    $(cfg.summary).hidden = expanded;
  }
  // Re-measure the capped breakdown tables while the usage card is visible;
  // offsetHeight reads as 0 while its body is display:none.
  if (cardState.today !== false) sizeCostTables();
}

function toggleCard(key) {
  const expanded = cardState[key] !== false;
  cardState[key] = !expanded;
  saveCardState();
  applyCardState();
}

function handleCardClick(event, cfg) {
  if (event.defaultPrevented) return;
  // Buttons (the month pager lives inside the Today's usage card) count as
  // nested interactive elements, so they act without toggling the card.
  const nested = event.target.closest("a, button, input, select, textarea, label, [role='button']");
  if (nested && !nested.closest(".card-toggle")) return;
  const selection = window.getSelection();
  if (selection && selection.type === "Range") return;
  const fromPointer = event.detail > 0;
  toggleCard(cfg.key);
  if (fromPointer) $(cfg.toggle).focus();
}

function syncCardRun(summary) {
  const run = summary && summary.server && summary.server.started_ms;
  if (run == null || cardState.run === run) return;
  cardState.run = run;
  cardState.today = true;
  cardState.hw = true;
  cardState.llm = true;
  saveCardState();
  applyCardState();
}

function initializeCollapsibleCards() {
  loadCardState();
  for (const cfg of COLLAPSIBLE_CARDS) {
    $(cfg.card).addEventListener("click", (event) => handleCardClick(event, cfg));
  }
  applyCardState();
}

/* ---------- history & costs (persistent) ---------- */

/* Each list pages independently: ‹ Older / Newer › on the sessions panel
 * steps session history, and the drawer's pair steps notification history.
 * A button disables only when its own list cannot move that way, so a list
 * that runs out holds its empty state at its own boundary. */
function pagerRangeText(offset, shown, total) {
  if (!total) return "0 recorded";
  if (!shown) return `${total} recorded`;
  return `${offset + 1}–${offset + shown} of ${total}`;
}

function sessionsCanGoOlder() {
  return sessionHistory.available && sessionHistory.offset + sessionHistory.items.length < sessionHistory.total;
}

function sessionsCanGoNewer() {
  return sessionHistory.available && sessionHistory.offset > 0;
}

function liveNoteCount() {
  return Math.min(liveNotes.length, HISTORY_PAGE_SIZE);
}

function notesCanGoOlder() {
  if (!noteHistory.available) return false;
  if (noteHistory.remote) {
    return noteHistory.offset + noteHistory.items.length < noteHistory.total;
  }
  return noteHistory.total > liveNoteCount();
}

function notesCanGoNewer() {
  return noteHistory.available && noteHistory.remote;
}

function updateHistoryPager() {
  $("history-prev").disabled = !sessionsCanGoOlder();
  $("history-next").disabled = !sessionsCanGoNewer();
  $("history-range").textContent = sessionHistory.available
    ? pagerRangeText(sessionHistory.offset, sessionHistory.items.length, sessionHistory.total)
    : "unavailable";
  $("notes-prev").disabled = !notesCanGoOlder();
  $("notes-next").disabled = !notesCanGoNewer();
  $("notes-range").textContent = !noteHistory.available
    ? "unavailable"
    : noteHistory.remote
      ? pagerRangeText(noteHistory.offset, noteHistory.items.length, noteHistory.total)
      : "live";
  updateBellCount();
}

async function fetchSessionHistory(offset = sessionHistory.offset) {
  try {
    const params = new URLSearchParams({
      limit: String(HISTORY_PAGE_SIZE),
      offset: String(offset),
    });
    if (sessionHistory.status) params.set("status", sessionHistory.status);
    if (sessionHistory.query) params.set("q", sessionHistory.query);
    const draftIds = [...transcriptDrafts.keys()].filter(sessionDraftExists);
    if (draftIds.length) params.set("drafts", draftIds.slice(0, 50).join(","));
    const response = await fetch(`/api/history/sessions?${params}`, { cache: "no-store" });
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const payload = await response.json();
    sessionHistory.items = payload.items || [];
    sessionHistory.total = payload.total || 0;
    sessionHistory.offset = typeof payload.offset === "number" ? payload.offset : offset;
    sessionHistory.available = true;
    renderMergedSessions();
  } catch (err) {
    // The merged panel falls back to live-only rows until history returns.
    sessionHistory.available = false;
    sessionHistory.items = [];
    sessionHistory.total = 0;
    renderMergedSessions();
  }
}

async function fetchNoteHistory(offset = noteHistory.offset) {
  try {
    const params = new URLSearchParams({
      limit: String(HISTORY_PAGE_SIZE),
      offset: String(offset),
    });
    const response = await fetch(`/api/history/notifications?${params}`, { cache: "no-store" });
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const payload = await response.json();
    noteHistory.items = payload.items || [];
    noteHistory.total = payload.total || 0;
    noteHistory.offset = typeof payload.offset === "number" ? payload.offset : offset;
    noteHistory.available = true;
    renderNotesPanel();
  } catch (err) {
    // The area falls back to the live feed until history returns.
    noteHistory.available = false;
    renderNotesPanel();
  }
}

function costBreakdown(title, rows) {
  if (!rows || !rows.length) return "";
  return `
    <div class="cost-group">
      <h3>${esc(title)}</h3>
      <div class="cost-rows" tabindex="0" role="region" aria-label="${esc(title)} breakdown">
        ${rows.map((row) => `
        <div class="cost-row">
          <span class="cost-label" title="${esc(row.label)}">${esc(row.label)}</span>
          <span class="cost-value">${esc(fmtCost(row.cost))}</span>
          <span class="cost-detail">${fmtTok(row.tokens_in)} in · ${fmtTok(row.tokens_out)} out · ${row.sessions} session${row.sessions === 1 ? "" : "s"}</span>
        </div>`).join("")}
      </div>
    </div>`;
}

/* ---------- today's usage (daily totals card) ---------- */

/* Daily totals come from /api/costs' `today` section: per-message usage
 * metadata synced from OpenCode and attributed to local calendar days, so
 * the numbers include usage from earlier today before the dashboard began
 * observing (as long as the sessions still exist upstream). */

const dayLabel = (iso) => {
  const parsed = new Date(`${iso}T00:00:00`);
  return Number.isNaN(parsed.getTime())
    ? iso
    : ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][parsed.getDay()];
};

const weekPeakCost = (today) =>
  Math.max(
    0,
    ...((today && today.recent_days) || []).map((d) => Number(d.cost) || 0),
  );

function todaySummaryHtml(today, month) {
  if (!today) return miniText("usage unavailable");
  const peak = weekPeakCost(today);
  const cost = Number(today.cost) || 0;
  const pct = peak > 0 ? (100 * cost) / peak : null;
  const parts = [
    miniStat(
      fmtCost(cost),
      pct,
      `today · ${dailyUsageThresholdDetail} · 7-day high ${fmtCost(peak)}`,
      dailyUsageTone(cost),
    ),
    miniText(`${fmtTok(today.tokens_in)} in`),
    miniText(`${fmtTok(today.tokens_out)} out`),
    miniText(`${today.sessions} session${today.sessions === 1 ? "" : "s"}`),
  ];
  // The collapsed line also carries the selected month's spend, labeled
  // with that month so paging back reads correctly.
  if (month && month.label) {
    const monthCost = Number(month.cost) || 0;
    const monthPct = (100 * monthCost) / MONTHLY_USAGE_TARGET;
    parts.push(
      miniStat(
        `${month.label} ${fmtCost(monthCost)}`,
        monthPct,
        `monthly allotment ${fmtCost(MONTHLY_USAGE_TARGET)} · ${monthlyUsageDetail(monthCost)} · ` +
        `${monthlyUsageThresholdDetail} · ${month.title || month.label}`,
        monthlyUsageTone(monthCost),
      ),
    );
  }
  if (!today.complete) parts.push(miniText("syncing history…"));
  return parts.join("");
}

function renderToday(today, month) {
  lastTodayData = { today, month };
  $("today-summary").innerHTML = todaySummaryHtml(today, month);
  const el = $("today");
  if (!today) {
    el.innerHTML = `<div class="offline">Usage history unavailable.</div>`;
    return;
  }
  const peak = weekPeakCost(today);
  const spark = (today.recent_days || [])
    .map((d) => {
      const cost = Number(d.cost) || 0;
      const pct = peak > 0 ? (100 * cost) / peak : 0;
      const tone = dailyUsageTone(cost);
      const title =
        `${d.day} · ${fmtCost(cost)} · ${dailyUsageThresholdDetail} · ` +
        `${fmtTok(d.tokens_in)} in · ` +
        `${fmtTok(d.tokens_out)} out · ${d.sessions} session${d.sessions === 1 ? "" : "s"}`;
      return (
        `<span class="usage-day${d.day === today.day ? " today" : ""}${tone ? ` ${tone}` : ""}" ` +
        `title="${esc(title)}">${miniStat(dayLabel(d.day), pct, null, tone)}</span>`
      );
    })
    .join("");
  const stat = (k, v, sub) => `
    <div class="stat">
      <div class="k">${esc(k)}</div>
      <div class="v" title="${esc(v)}">${esc(v)}</div>
      ${sub ? `<div class="sub" title="${esc(sub)}">${esc(sub)}</div>` : ""}
    </div>`;
  const sessions = today.sessions || 0;
  const monthToDate = today.month;
  const monthCost = Number(monthToDate && monthToDate.cost) || 0;
  const monthHtml = monthToDate
    ? `<span class="usage-month" title="${esc(
        `month to date · ${fmtCost(monthCost)} of ${fmtCost(MONTHLY_USAGE_TARGET)} · ` +
        `${monthlyUsageDetail(monthCost)} · ${monthlyUsageThresholdDetail} · ` +
        `${monthToDate.sessions} session` +
        `${monthToDate.sessions === 1 ? "" : "s"} · ${fmtTok(monthToDate.tokens_in)} in · ` +
        `${fmtTok(monthToDate.tokens_out)} out · resets on the 1st`,
      )}">Month · <span class="usage-month-cost">${esc(fmtCost(monthCost))}</span></span>`
    : "";
  el.innerHTML = `
    <div class="llm-grid">
      ${stat("Cost", fmtCost(today.cost), `today · ${sessions} session${sessions === 1 ? "" : "s"} active`)}
      ${stat("Tokens in", fmtTok(today.tokens_in), `incl. ${fmtTok(today.tokens_reasoning)} reasoning`)}
      ${stat("Tokens out", fmtTok(today.tokens_out), "generated today")}
      ${stat("Context", fmtTok(today.cache_read), `cache read · ${fmtTok(today.cache_write)} write`)}
    </div>
    <div class="usage-row">
      <span class="usage-row-label">Last 7 days</span>
      <span class="usage-days">${spark}</span>
      ${monthHtml}
    </div>
    ${today.complete ? "" : `<div class="usage-note">collecting message history — today's numbers may be incomplete</div>`}`;
}

/* ---------- monthly costs & usage (a section of the Today's usage card) ---------- */

/* Step a 'YYYY-MM' key by the given number of months. */
const shiftMonth = (month, delta) => {
  const [year, monthIndex] = month.split("-").map(Number);
  const total = year * 12 + (monthIndex - 1) + delta;
  const nextYear = Math.floor(total / 12);
  const nextMonth = total % 12;
  return `${nextYear}-${String(nextMonth + 1).padStart(2, "0")}`;
};

function renderCosts(summary) {
  const ok = Boolean(summary) && typeof summary === "object";
  // The collapsed summary carries the selected month's spend; the server
  // echoes the requested month (defaulting to the current one).
  const selected = ok && summary.month ? summary.month : costs.month;
  renderToday(
    ok ? summary.today : null,
    ok && selected
      ? { label: shortMonthLabel(selected), cost: summary.total_cost, title: monthLabel(selected) }
      : null,
  );
  const el = $("costs");
  if (!summary || typeof summary !== "object") {
    el.innerHTML = `<div class="offline">Cost history unavailable.</div>`;
    $("cost-month").textContent = "";
    $("cost-prev").disabled = true;
    $("cost-next").disabled = true;
    return;
  }
  // Adopt the server's month (it defaults to the current one) and keep the
  // pager honest: no stepping into the future or before recorded history.
  if (summary.month) costs.month = summary.month;
  const label = costs.month ? monthLabel(costs.month) : "";
  $("cost-month").textContent = label;
  $("cost-prev").disabled = !summary.earliest_month || costs.month <= summary.earliest_month;
  $("cost-next").disabled = costs.month >= (summary.current_month || costs.month);
  const count = summary.session_count || 0;
  // The headline reads "this month", so it only makes sense while the pager
  // sits on the current month; past months show their totals without it.
  const isCurrentMonth = Boolean(summary.current_month) && costs.month === summary.current_month;
  $("cost-sessions").textContent =
    count && isCurrentMonth ? `· ${count} session${count === 1 ? "" : "s"} this month` : "";
  const totalCost = Number(summary.total_cost) || 0;
  const cards = [
    ["Total cost", fmtCost(summary.total_cost), label],
    ["Tokens in", fmtTok(summary.total_tokens_in), "input incl. reasoning"],
    ["Tokens out", fmtTok(summary.total_tokens_out), "generated"],
  ];
  el.innerHTML = `
    <div class="llm-grid">
      ${cards.map(([k, v, sub]) => `
        <div class="stat${k === "Total cost" ? " cost-budget-stat" : ""}">
          <div class="k">${esc(k)}</div>
          <div class="v">${esc(v)}</div>
          <div class="sub">${esc(sub)}</div>
          ${k === "Total cost" ? monthlyBudgetHtml(totalCost) : ""}
        </div>`).join("")}
    </div>
    <div class="cost-cols">
      ${costBreakdown("By agent", summary.by_agent)}
      ${costBreakdown("By model", summary.by_model)}
      ${costBreakdown("By project", summary.by_project)}
    </div>`;
  sizeCostTables();
}

/* Cap each breakdown list at COST_TABLE_VISIBLE_ROWS rows: measure one
 * row and size the scroll region to exactly that many, so the header stays
 * pinned and every row remains reachable by scroll and keyboard. The
 * measurement reads 0 while the card body is display:none, so
 * applyCardState re-runs it whenever the usage card is expanded. */
const COST_TABLE_VISIBLE_ROWS = 8;

function sizeCostTables() {
  for (const list of $("costs").querySelectorAll(".cost-rows")) {
    const first = list.querySelector(".cost-row");
    if (!first) continue;
    const rowHeight = first.offsetHeight;
    if (rowHeight > 0) list.style.maxHeight = `${rowHeight * COST_TABLE_VISIBLE_ROWS}px`;
  }
}

async function fetchCosts() {
  try {
    const params = new URLSearchParams();
    if (costs.month) params.set("month", costs.month);
    const suffix = params.toString() ? `?${params}` : "";
    const response = await fetch(`/api/costs${suffix}`, { cache: "no-store" });
    if (handleAuthLoss(response)) return;
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    renderCosts(await response.json());
  } catch (err) {
    renderToday(null);
    $("costs").innerHTML = `<div class="offline">Cost history unavailable.</div>`;
    $("cost-sessions").textContent = "";
    $("cost-month").textContent = "";
    $("cost-prev").disabled = true;
    $("cost-next").disabled = true;
  }
}

function refreshHistory() {
  fetchCosts();
  fetchSessionHistory();
  fetchNoteHistory();
}

/* ---------- create and open an OpenCode session ---------- */

const PROJECT_OPTION_ID_PREFIX = "new-session-option-";

function setNewSessionStatus(message, error = false) {
  const status = $("new-session-status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

/* Case-insensitive substring match over the project name and its path. */
function filterProjects(projects, query) {
  const needle = String(query || "").trim().toLowerCase();
  const list = Array.isArray(projects) ? projects : [];
  if (!needle) return list;
  return list.filter(
    (project) =>
      (typeof project.name === "string" && project.name.toLowerCase().includes(needle)) ||
      (typeof project.directory === "string" &&
        project.directory.toLowerCase().includes(needle)),
  );
}

function projectLabel(project) {
  return `${project.name || project.directory} — ${project.directory}`;
}

function projectMatches() {
  return filterProjects(newSessionState.projects, $("new-session-project").value);
}

function projectListOpen() {
  return !$("new-session-project-list").hidden;
}

function closeProjectList() {
  $("new-session-project-list").hidden = true;
  $("new-session-project").setAttribute("aria-expanded", "false");
  $("new-session-project").removeAttribute("aria-activedescendant");
  newSessionState.activeIndex = -1;
}

function openProjectList() {
  $("new-session-project-list").hidden = false;
  $("new-session-project").setAttribute("aria-expanded", "true");
}

function setActiveProject(index) {
  const options = $("new-session-project-list").querySelectorAll("li[role='option']");
  newSessionState.activeIndex = index;
  options.forEach((option, position) => {
    const active = position === index;
    option.classList.toggle("active", active);
    if (active) {
      option.setAttribute("aria-selected", "true");
      $("new-session-project").setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    } else {
      option.removeAttribute("aria-selected");
    }
  });
}

function renderProjectList() {
  const list = $("new-session-project-list");
  const matches = projectMatches();
  const total = newSessionState.projects.length;
  list.replaceChildren(
    ...matches.map((project, index) => {
      const option = document.createElement("li");
      option.setAttribute("role", "option");
      option.id = `${PROJECT_OPTION_ID_PREFIX}${index}`;
      option.textContent = projectLabel(project);
      // mousedown (with focus kept on the input) so blur never eats the click
      option.addEventListener("mousedown", (event) => {
        event.preventDefault();
        selectProject(project);
      });
      return option;
    }),
  );
  if (!matches.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.setAttribute("aria-hidden", "true");
    empty.textContent = "No matching projects";
    list.replaceChildren(empty);
  }
  setActiveProject(-1);
  if (matches.length === total) {
    setNewSessionStatus(`Type to filter ${total} project folders, then pick one.`);
  } else if (matches.length) {
    setNewSessionStatus(`${matches.length} of ${total} project folders match.`);
  } else {
    setNewSessionStatus("No matching project folders.", true);
  }
}

function selectProject(project) {
  newSessionState.selected = project;
  $("new-session-project").value = projectLabel(project);
  closeProjectList();
  setNewSessionStatus(`Selected ${project.name || project.directory}.`);
  updateNewSessionSubmit();
}

function updateNewSessionSubmit() {
  $("new-session-submit").disabled =
    !newSessionState.connected ||
    newSessionState.submitting ||
    !newSessionState.selected;
}

async function loadNewSessionProjects() {
  const input = $("new-session-project");
  newSessionState.connected = false;
  newSessionState.selected = null;
  newSessionState.submitting = false;
  input.value = "";
  input.disabled = true;
  $("new-session-submit").disabled = true;
  closeProjectList();
  setNewSessionStatus("Loading available project folders…");
  try {
    const response = await fetch("/api/opencode/projects", { cache: "no-store" });
    if (handleAuthLoss(response)) return;
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "Could not load project folders.");
    newSessionState.projects = (Array.isArray(payload.projects) ? payload.projects : []).filter(
      (project) => project && typeof project.directory === "string",
    );
    newSessionState.connected = payload.connected === true;
    input.disabled = !(newSessionState.connected && newSessionState.projects.length > 0);
    if (!newSessionState.connected) {
      setNewSessionStatus(
        payload.error || "OpenCode is unavailable. You can’t start a session right now.",
        true,
      );
    } else if (!newSessionState.projects.length) {
      setNewSessionStatus("No project folders were found. Check the project root setting.", true);
    } else {
      openProjectList();
      renderProjectList();
      input.focus();
    }
  } catch (err) {
    newSessionState.projects = [];
    input.disabled = true;
    setNewSessionStatus(err.message || "Could not load project folders.", true);
  }
  updateNewSessionSubmit();
}

function handleProjectKeydown(event) {
  const matches = projectMatches();
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    if (!projectListOpen()) {
      openProjectList();
      renderProjectList();
    }
    if (!matches.length) return;
    const delta = event.key === "ArrowDown" ? 1 : -1;
    const next = Math.max(0, Math.min(matches.length - 1, newSessionState.activeIndex + delta));
    setActiveProject(next);
    return;
  }
  if (event.key === "Enter") {
    if (projectListOpen() && matches.length && newSessionState.activeIndex >= 0) {
      event.preventDefault();
      selectProject(matches[newSessionState.activeIndex]);
      return;
    }
    if (!newSessionState.selected) {
      event.preventDefault();
      setNewSessionStatus("Type to filter, then choose a project from the list.", true);
      return;
    }
    return; // a selection exists with the list closed: let the form submit
  }
  if (event.key === "Escape" && projectListOpen()) {
    event.preventDefault();
    closeProjectList();
  }
}

async function createAndOpenSession(event) {
  event.preventDefault();
  if (newSessionState.submitting) return;
  const selected = newSessionState.selected;
  if (!selected || !newSessionState.connected) {
    setNewSessionStatus("Choose a project from the list first.", true);
    return;
  }

  newSessionState.submitting = true;
  $("new-session-project").disabled = true;
  updateNewSessionSubmit();
  setNewSessionStatus("Creating the session…");
  try {
    const response = await fetch("/api/opencode/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ directory: selected.directory }),
    });
    if (handleAuthLoss(response)) return;
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "Could not create the OpenCode session.");
    if (
      typeof payload.session_id !== "string" ||
      typeof payload.open_url !== "string" ||
      !payload.open_url
    ) {
      throw new Error("OpenCode created the session but did not return a session link.");
    }
    $("new-session-dialog").close();
    fetchSessionHistory(0);
    // Both views carry the shared workspace, so the new Plan-agent session
    // opens its conversation in place.
    openSessionInCurrentView(payload.session_id, payload.open_url);
  } catch (err) {
    setNewSessionStatus(err.message || "Could not create the OpenCode session.", true);
  } finally {
    newSessionState.submitting = false;
    $("new-session-project").disabled = false;
    updateNewSessionSubmit();
  }
}

function initializeNewSession() {
  const dialog = $("new-session-dialog");
  const input = $("new-session-project");
  // Both views carry their own button; the picker dialog is shared.
  for (const button of [$("new-session-button"), $("compact-new-session-button")]) {
    button.addEventListener("click", () => {
      dialog.showModal();
      loadNewSessionProjects();
    });
  }
  $("new-session-close").addEventListener("click", () => dialog.close());
  $("new-session-cancel").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => {
    // Escape first dismisses the open project list, not the dialog.
    if (projectListOpen()) {
      event.preventDefault();
      closeProjectList();
    }
  });
  input.addEventListener("input", () => {
    newSessionState.selected = null; // typing always requires a fresh pick
    openProjectList();
    renderProjectList();
    updateNewSessionSubmit();
  });
  input.addEventListener("focus", () => {
    if (!newSessionState.selected && !projectListOpen()) {
      openProjectList();
      renderProjectList();
    }
  });
  input.addEventListener("blur", closeProjectList);
  input.addEventListener("keydown", handleProjectKeydown);
  $("new-session-form").addEventListener("submit", createAndOpenSession);
}

/* ---------- main loop ---------- */

/* ---------- session (8-hour sign-in) ---------- */

/* A session lasts 8 hours from sign-in. When any request comes back 401
 * (session expired) or 423 (dashboard locked), reload: auth.js then shows
 * the sign-in screen again. */
function handleAuthLoss(response) {
  if (response && (response.status === 401 || response.status === 423)) {
    window.location.reload();
    return true;
  }
  return false;
}

function remainingSessionText(ms) {
  const minutes = Math.max(1, Math.round(ms / 60000));
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/* The header logoff button keeps the remaining session time visible. */
function updateSessionLock(expiresMs) {
  const button = $("session-lock");
  if (!button || !expiresMs) return;
  const remaining = expiresMs - Date.now();
  if (remaining <= 0) return;
  $("session-lock-label").textContent = remainingSessionText(remaining);
  button.title = `Log off now — access ends at ${new Date(expiresMs).toLocaleTimeString()}`;
}

async function lockDashboard() {
  const button = $("session-lock");
  const error = $("session-logout-error");
  error.hidden = true;
  error.textContent = "";
  button.disabled = true;

  try {
    const response = await fetch("/api/auth/logout", { method: "POST" });
    if (response.ok || response.status === 401 || response.status === 423) {
      window.location.reload();
      return;
    }
  } catch (err) {
    // Keep the dashboard available so the user can retry.
  }

  error.textContent = "Could not log off. Please try again.";
  error.hidden = false;
  button.disabled = false;
}

function render(summary) {
  const hw = summary.hardware || {};
  const llm = summary.llamacpp || {};
  const oc = summary.opencode || {};

  if (summary.session && summary.session.expires_ms) {
    updateSessionLock(summary.session.expires_ms);
  }
  syncCardRun(summary);
  setPill("pill-opencode", !!oc.connected, "OpenCode");
  setPill("pill-llama", !!llm.connected, "llama.cpp");

  updatePendingQuestionMap(summary.notifications);
  renderHardware(hw);
  renderLlama(llm);
  renderSessions(oc);
  liveNotifications = summary.notifications || [];
  renderNotifications(summary.notifications);
  processAttentionAlerts(summary.notifications);
  renderCompactSystem(hw, llm);
}

async function tick() {
  try {
    const resp = await fetch("/api/summary", { cache: "no-store" });
    if (handleAuthLoss(resp)) return;
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    render(await resp.json());
    lastFetchOk = Date.now();
    backendOnline = true;
  } catch (err) {
    backendOnline = false;
  }
}

function updateClock() {
  const el = $("pill-updated");
  el.classList.remove("ok", "err");
  if (!backendOnline) {
    el.classList.add("err");
    el.querySelector(".label").textContent = "backend offline";
    return;
  }
  if (!lastFetchOk) {
    el.classList.add("ok");
    el.querySelector(".label").textContent = "connecting…";
    return;
  }
  el.classList.add("ok");
  el.querySelector(".label").textContent = `updated ${ago(lastFetchOk)}`;
}

/* ---------- view toggle (main <-> compact) ---------- */

function isMobileCompact() {
  return compactView && mobileLayout.matches;
}

function focusMobileSession(sessionId) {
  const button = [...$("compact-sessions").querySelectorAll("button[data-session-id]")]
    .find((row) => row.dataset.sessionId === sessionId && !row.disabled);
  if (button) button.focus({ preventScroll: true });
  return Boolean(button);
}

function nextMobileQuestion() {
  return pendingQuestionNotes.find((note) => note.session_id !== mobileRoute.sessionId);
}

function renderMobileWorkspace() {
  if (mobileRoute.screen !== "workspace") return;
  const row = findSessionRow(mobileRoute.sessionId);
  const sessionTranscript = transcript && transcript.sessionId === mobileRoute.sessionId
    ? transcript : null;
  $("mobile-session-title").textContent = (row && row.title) || "OpenCode session";
  $("mobile-session-agent").textContent =
    (sessionTranscript && sessionTranscript.agentId) || (row && row.agent) || "";
  const showingQuestion = Boolean(mobileRoute.formId);
  $("mobile-view-chat").hidden = !showingQuestion;
  $("mobile-answer-question").hidden =
    showingQuestion || !pendingQuestionBySession.has(mobileRoute.sessionId);
  $("mobile-next-question").hidden =
    showingQuestion || !$("mobile-answer-question").hidden || !nextMobileQuestion();
  $("mobile-pending-actions").hidden =
    $("mobile-answer-question").hidden && $("mobile-next-question").hidden;
  if (sessionTranscript) renderTranscriptSendLabel(sessionTranscript);
}

function applyMobileRoute(route, focus = true) {
  const list = $("compact-sessions");
  const leavingList = mobileRoute.screen === "sessions" && route.screen !== "sessions";
  if (leavingList) {
    mobileSessionsScroll = list.scrollTop;
    mobileSessionsFocus = list.contains(document.activeElement)
      ? document.activeElement.dataset.sessionId : "";
  }
  mobileRoute = route;
  $("compact-view").dataset.screen = route.screen;
  const onUsage = route.screen === "usage";
  $("mobile-nav-sessions").setAttribute("aria-current", onUsage ? "false" : "page");
  $("mobile-nav-usage").setAttribute("aria-current", onUsage ? "page" : "false");

  if (activeQuestion && (!route.formId || activeQuestion.formId !== route.formId ||
      activeQuestion.sessionId !== route.sessionId)) closeQuestion(false, true);
  if (route.screen === "workspace") {
    if (route.formId) {
      if (!activeQuestion) void openQuestion(route.sessionId, route.formId);
    } else {
      selectLastActioned(route.sessionId);
      const needsTranscript = !transcript || transcript.sessionId !== route.sessionId;
      if (leavingList || needsTranscript) markSessionViewed(route.sessionId);
      if (needsTranscript) openTranscript(route.sessionId, route.openUrl || "");
    }
  }
  renderCompactStatus();
  if (route.screen === "sessions") list.scrollTop = mobileSessionsScroll;
  if (!focus) return;
  if (route.screen === "workspace") $("mobile-session-title").focus({ preventScroll: true });
  else if (onUsage) $("mobile-usage-title").focus({ preventScroll: true });
  else if (!focusMobileSession(mobileSessionsFocus)) $("compact-sessions-title").focus({ preventScroll: true });
}

function openMobileRoute(route) {
  if (route.screen === mobileRoute.screen && route.sessionId === mobileRoute.sessionId &&
      route.formId === mobileRoute.formId) return;
  const fromSessions = mobileRoute.screen === "sessions";
  const fromChat = Boolean(route.formId && route.sessionId === mobileRoute.sessionId && !mobileRoute.formId);
  const push = fromSessions || fromChat;
  const next = {
    ...route,
    fromChat,
    fromSessions: Boolean(route.formId && fromSessions),
    questionOrigin: route.formId ? { ...mobileRoute } : undefined,
    depth: (mobileRoute.depth || 0) + Number(push),
  };
  window.history[push ? "pushState" : "replaceState"]({ ...window.history.state, dashboardMobile: next }, "");
  applyMobileRoute(next);
}

function showMobileChat() {
  if (mobileRoute.fromChat) {
    window.history.back();
    return;
  }
  openMobileRoute({ screen: "workspace", sessionId: mobileRoute.sessionId });
}

function initializeMobileNavigation() {
  // The mobile history belongs to this page load; chats and drafts are not
  // deep links. Chrome handles keyboard dismissal before delivering Back.
  window.history.replaceState({ ...window.history.state, dashboardMobile: mobileRoute }, "");
  window.addEventListener("popstate", (event) => {
    const route = event.state && event.state.dashboardMobile;
    if (!route) return;
    if (!isMobileCompact()) {
      mobileRoute = route;
    } else if (route.formId && answeredMobileForms.has(questionKey(route.sessionId, route.formId))) {
      applyMobileRoute({ ...route, formId: undefined, fromChat: false });
    } else {
      applyMobileRoute(route);
    }
  });
  const showUsage = () => openMobileRoute({ screen: "usage" });
  const showSessions = () => {
    if (mobileRoute.depth) window.history.go(-mobileRoute.depth);
  };
  $("mobile-nav-sessions").addEventListener("click", showSessions);
  $("mobile-workspace-back").addEventListener("click", showSessions);
  $("mobile-nav-usage").addEventListener("click", showUsage);
  $("mobile-usage-summary").addEventListener("click", showUsage);
  $("mobile-view-chat").addEventListener("click", showMobileChat);
  $("mobile-answer-question").addEventListener("click", () => {
    const note = pendingQuestionBySession.get(mobileRoute.sessionId);
    if (note) void openQuestion(note.session_id, note.form_id);
  });
  $("mobile-next-question").addEventListener("click", () => {
    const note = nextMobileQuestion();
    if (note) void openQuestion(note.session_id, note.form_id);
  });
}

/* One workspace panel serves both views: applyViewMode moves it into the
 * active view's grid so compact layout rules and the full view's
 * stats-plus-workspace grid each own it in turn. */
function mountWorkspacePanel() {
  const panel = $("workspace-panel");
  const grid = compactView
    ? document.querySelector("#compact-view .compact-grid")
    : $("main-cols");
  if (!panel || !grid || panel.parentElement === grid) return;
  grid.insertBefore(panel, grid.firstChild);
}

/* The floating button switches between the main dashboard and the compact
 * strip. Its icon mirrors the active view: one horizontal line while the
 * main view shows, two while the compact view shows; the choice persists
 * across reloads. */
function applyViewMode(compact) {
  compactView = Boolean(compact);
  document.body.classList.toggle("compact-view", compactView);
  mountWorkspacePanel();
  const mobile = isMobileCompact();
  document.body.classList.toggle("mobile-compact", mobile);
  $("transcript-send").type = mobile ? "button" : "submit";
  $("transcript-keyboard-help").textContent = mobile
    ? "Return inserts a new line. Use the reply button to send."
    : "Enter to send. Shift plus Enter inserts a new line.";
  $("question-submit").type = mobile ? "button" : "submit";
  $("question-submit").textContent = mobile ? "Submit answer" : "Submit answer ↵";
  if (mobile) $("transcript-prompt").enterKeyHint = "enter";
  else $("transcript-prompt").removeAttribute("enterkeyhint");
  // The conversation workspace is shared: an open transcript or question
  // stays with its session across the view switch.
  if (activeQuestion) {
    setQuestionPresentation(true);
  } else if (document.body.classList.contains("compact-question-active")) {
    closeQuestion();
  }
  renderMergedSessions();
  if (mobile) applyMobileRoute(mobileRoute, false);
  else if (transcript) renderTranscriptComposer(transcript);
  const button = $("view-toggle");
  const label = compactView ? "Switch to full dashboard view" : "Switch to compact dashboard view";
  button.setAttribute("aria-pressed", String(compactView));
  button.setAttribute("aria-label", label);
  button.title = label;
  try {
    const key = mobileLayout.matches ? `${VIEW_MODE_PREFERENCE_KEY}.mobile` : VIEW_MODE_PREFERENCE_KEY;
    window.localStorage.setItem(key, compactView ? "compact" : "main");
  } catch (err) {
    // Storage may be unavailable; the toggle still works for this load.
  }
  // The cost tables measure 0 while the main view is hidden.
  sizeCostTables();
}

function initializeViewToggle() {
  const loadViewMode = () => {
    let saved = "";
    try {
      const key = mobileLayout.matches ? `${VIEW_MODE_PREFERENCE_KEY}.mobile` : VIEW_MODE_PREFERENCE_KEY;
      saved = window.localStorage.getItem(key) || "";
    } catch (err) {
      // Fall back to the default for the current viewport.
    }
    applyViewMode(saved ? saved === "compact" : mobileLayout.matches);
  };
  initializeMobileNavigation();
  loadViewMode();
  mobileLayout.addEventListener("change", loadViewMode);
  $("view-toggle").addEventListener("click", () => applyViewMode(!compactView));
}

initializeTranscriptPromptResize();
tick();
setInterval(tick, POLL_MS);
setInterval(updateClock, 1000);
initializeFontControls();
initializeThemeControls();
$("session-lock").addEventListener("click", lockDashboard);
refreshHistory();
setInterval(refreshHistory, HISTORY_POLL_MS);
$("question-sound").addEventListener("click", () => toggleSoundPreference("question"));
$("completion-sound").addEventListener("click", () => toggleSoundPreference("completion"));
$("history-status").addEventListener("change", () => {
  sessionHistory.status = $("history-status").value;
  fetchSessionHistory(0);
});
$("history-search").addEventListener("input", () => {
  window.clearTimeout(historySearchTimer);
  historySearchTimer = window.setTimeout(() => {
    const value = $("history-search").value.trim();
    if (value === sessionHistory.query) return;
    sessionHistory.query = value;
    fetchSessionHistory(0);
  }, HISTORY_SEARCH_DEBOUNCE_MS);
});
/* Each pager steps only its own list: the sessions panel pages session
 * history, and the drawer's pair steps notification history. Each list
 * stops at its own boundary. */
$("history-prev").addEventListener("click", () => {
  if (sessionsCanGoOlder()) fetchSessionHistory(sessionHistory.offset + HISTORY_PAGE_SIZE);
});
$("history-next").addEventListener("click", () => {
  if (sessionsCanGoNewer()) fetchSessionHistory(sessionHistory.offset - HISTORY_PAGE_SIZE);
});
$("notes-prev").addEventListener("click", () => {
  if (!notesCanGoOlder()) return;
  const target = noteHistory.remote ? noteHistory.offset + HISTORY_PAGE_SIZE : 0;
  noteHistory.remote = true;
  fetchNoteHistory(target);
});
$("notes-next").addEventListener("click", () => {
  if (!notesCanGoNewer()) return;
  if (noteHistory.offset > 0) {
    fetchNoteHistory(noteHistory.offset - HISTORY_PAGE_SIZE);
  } else {
    // One step forward from the newest stored page is the live view.
    resetNotesToLivePage();
  }
});
$("cost-prev").addEventListener("click", () => {
  if (!costs.month) return;
  costs.month = shiftMonth(costs.month, -1);
  fetchCosts();
});
$("cost-next").addEventListener("click", () => {
  if (!costs.month) return;
  costs.month = shiftMonth(costs.month, 1);
  fetchCosts();
});
loadMutedCompletionKeys();
initializeSoundPreferences();
initializeNotificationShortcut();
initializeSessionDoneInteractions();
initializeSavedAlerts();
initializeCollapsibleCards();
loadLastActioned();
workspaceRestorePending = Boolean(lastActioned && lastActioned.id);
initializeViewToggle();
initializeNotificationsDrawer();
$("compact-sessions").addEventListener("click", handleCompactSessionSelectClick);
$("status-blocks").addEventListener("click", handleStatusBlockClick);
$("compact-question-prev").addEventListener("click", () => navigateCompactQuestion(-1));
$("compact-question-next").addEventListener("click", () => navigateCompactQuestion(1));
$("transcript-close").addEventListener("click", closeTranscriptFromControl);
$("transcript-agent-toggle").addEventListener("click", () => {
  if (!transcript) return;
  if (transcript.agentMenuOpen) closeTranscriptAgentMenu();
  else openTranscriptAgentMenu();
});
$("transcript-agent-picker").addEventListener("keydown", handleTranscriptAgentPickerKeydown);
$("transcript-agent-options").addEventListener("click", (event) => {
  const option = event.target.closest(".transcript-agent-option[data-agent-index]");
  if (!transcript || !option) return;
  const agent = transcript.agents[Number(option.dataset.agentIndex)];
  if (agent) void changeTranscriptAgent(agent.id);
});
$("transcript-model-toggle").addEventListener("click", () => {
  if (!transcript || $("transcript-model-toggle").disabled) return;
  if (transcript.modelMenuOpen) closeTranscriptModelMenu();
  else openTranscriptModelMenu();
});
$("transcript-model-default").addEventListener("click", restoreTranscriptAgentModel);
$("transcript-model-search").addEventListener("input", (event) => {
  if (!transcript) return;
  transcript.modelSearch = event.currentTarget.value;
  renderTranscriptModelOptions(transcript);
  positionTranscriptChoiceMenu("model");
  const first = optionButtons($("transcript-model-options"))[0];
  transcript.modelActiveIndex = first ? Number(first.dataset.modelIndex) : -1;
});
$("transcript-model-picker").addEventListener("keydown", handleTranscriptModelPickerKeydown);
$("transcript-model-options").addEventListener("click", (event) => {
  const option = event.target.closest(".transcript-model-option[data-model-index]");
  if (!transcript || !option) return;
  const model = transcript.models[Number(option.dataset.modelIndex)];
  if (model) void changeTranscriptModel(model);
});
document.addEventListener("click", (event) => {
  if (
    transcript && transcript.modelMenuOpen &&
    !event.target.closest("#transcript-model-picker")
  ) {
    closeTranscriptModelMenu();
  }
  if (
    transcript && transcript.agentMenuOpen &&
    !event.target.closest("#transcript-agent-picker")
  ) {
    closeTranscriptAgentMenu();
  }
});
window.addEventListener("resize", repositionOpenTranscriptChoiceMenus);
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", repositionOpenTranscriptChoiceMenus);
  window.visualViewport.addEventListener("scroll", repositionOpenTranscriptChoiceMenus);
}
$("transcript-compact").addEventListener("click", () => {
  void compactTranscriptContext();
});
$("transcript-prompt").addEventListener("input", (event) => {
  if (!transcript) return;
  transcriptDraft(transcript);
  renderTranscriptComposer(transcript);
});
$("transcript-prompt").addEventListener("paste", (event) => {
  void pasteTranscriptImages(event);
});
$("transcript-attachments").addEventListener("click", (event) => {
  const remove = event.target.closest("[data-attachment-id]");
  if (!transcript || !remove || remove.disabled) return;
  transcript.images = transcript.images.filter((image) => image.id !== remove.dataset.attachmentId);
  transcriptDraft(transcript);
  renderTranscriptComposer(transcript);
});
$("transcript-prompt").addEventListener("keydown", (event) => {
  if (
    isMobileCompact() ||
    event.key !== "Enter" ||
    event.shiftKey ||
    event.isComposing ||
    event.keyCode === 229
  ) {
    return;
  }
  event.preventDefault();
  $("transcript-prompt-form").requestSubmit();
});
$("transcript-prompt-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (isMobileCompact()) return;
  void sendTranscriptPrompt();
});
$("transcript-send").addEventListener("click", () => {
  if (isMobileCompact()) void sendTranscriptPrompt();
});
$("transcript-body").addEventListener("click", (event) => {
  const marker = event.target.closest(".transcript-question-marker");
  if (marker) {
    const note = pendingQuestionBySession.get(marker.dataset.sessionId);
    if (note && note.form_id === marker.dataset.formId) {
      void openQuestion(note.session_id, note.form_id);
    }
    return;
  }
  if (event.target.closest(".transcript-older")) loadTranscriptOlder();
});
$("transcript-body").addEventListener("scroll", (event) => {
  if (!transcript) return;
  const body = event.currentTarget;
  if (body.clientHeight <= 0) return; // Keep the reader's state while covered by a question.
  transcript.scrollTop = body.scrollTop;
  transcript.following =
    body.scrollHeight - body.scrollTop - body.clientHeight <= TRANSCRIPT_FOLLOW_PX;
});
initializeNewSession();
$("sessions").addEventListener("click", (event) => {
  const card = event.target.closest(".session-card[data-session-id]");
  if (!card) return;
  // Modified clicks keep the OpenCode Web UI handoff via the row link.
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    return;
  }
  event.preventDefault();
  openSessionFromList(card.dataset.sessionId);
});
$("notes").addEventListener("click", (event) => {
  const completion = event.target.closest("li[data-note-key]");
  if (completion) markCompletionMuted(completion.dataset.noteKey);
  const linked = event.target.closest("li[data-view-session-id]");
  if (linked) {
    if (event.target.closest("a")) {
      if (event.button !== 0 || event.metaKey || event.ctrlKey ||
          event.shiftKey || event.altKey) {
        return; // Modified clicks keep the OpenCode Web UI handoff.
      }
      event.preventDefault();
    }
    // Linked rows open the session's conversation in the workspace and
    // highlight it in Agents & Sessions.
    markSessionViewed(linked.dataset.viewSessionId);
    closeNotificationsDrawer({ focus: false });
    openSessionInCurrentView(linked.dataset.viewSessionId);
    return;
  }
  const item = event.target.closest("li[data-session-id]");
  if (item) {
    closeNotificationsDrawer({ focus: false });
    openQuestion(item.dataset.sessionId, item.dataset.formId);
  }
});
$("notes").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const linked = event.target.closest("li[data-view-session-id]");
  if (linked) {
    event.preventDefault();
    markSessionViewed(linked.dataset.viewSessionId);
    closeNotificationsDrawer({ focus: false });
    openSessionInCurrentView(linked.dataset.viewSessionId);
    return;
  }
  const item = event.target.closest("li[data-session-id]");
  if (!item) return;
  event.preventDefault();
  closeNotificationsDrawer({ focus: false });
  openQuestion(item.dataset.sessionId, item.dataset.formId);
});
$("question-fields").addEventListener("keydown", (event) => {
  const card = event.target.closest(".answer-card");
  if (!card || card.disabled) return;
  const cards = [...card.closest(".answer-cards").querySelectorAll(".answer-card")];
  const index = cards.indexOf(card);
  if (event.key === "ArrowDown" || event.key === "ArrowRight") {
    event.preventDefault();
    focusAnswerCard(cards[(index + 1) % cards.length]);
  } else if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
    event.preventDefault();
    focusAnswerCard(cards[(index - 1 + cards.length) % cards.length]);
  } else if (event.key === "Home") {
    event.preventDefault();
    focusAnswerCard(cards[0]);
  } else if (event.key === "End") {
    event.preventDefault();
    focusAnswerCard(cards[cards.length - 1]);
  } else if (!isMobileCompact() && event.key === "Enter" && card.classList.contains("toggle")) {
    event.preventDefault();
    submitCurrentQuestion();
  }
});
$("question-form").addEventListener("submit", submitQuestion);
$("question-submit").addEventListener("click", (event) => {
  if (isMobileCompact()) void submitQuestion(event);
});
$("question-close").addEventListener("click", closeQuestion);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !activeQuestion || !activeQuestion.inline) return;
  event.preventDefault();
  closeQuestion();
});
