/* Agent & Inference Dashboard — frontend.
 * Polls /api/summary every 2s and renders hardware, llama.cpp,
 * OpenCode sessions, and notifications. Vanilla JS, no dependencies.
 */

"use strict";

const POLL_MS = 2000;
const ALERT_PREFERENCE_KEY = "agent-dashboard.alerts-enabled";
const QUESTION_SOUND_PREFERENCE_KEY = "agent-dashboard.question-sound-enabled";
const COMPLETION_SOUND_PREFERENCE_KEY = "agent-dashboard.completion-sound-enabled";
const CARD_STATE_PREFERENCE_KEY = "agent-dashboard.card-state";
const QUESTION_SOUND_COOLDOWN_MS = 60 * 1000;

let lastFetchOk = 0;
let backendOnline = true;
let alertsEnabled = false;
let questionSoundEnabled = true;
let completionSoundEnabled = true;
let alertAudio = null;
let soundBlockReason = "";
let lastDesktopNotificationAt = null;
let attentionAlertsInitialized = false;
const seenAttentionNotes = new Set();
let activeQuestion = null;
let questionRequest = 0;

/* ---------- helpers ---------- */

const $ = (id) => document.getElementById(id);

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

const fmtGB = (mb) => (mb / 1024).toFixed(mb / 1024 >= 10 ? 0 : 1);

const ago = (ts) => {
  if (!ts) return "—";
  const s = Math.max(0, (Date.now() - ts) / 1000);
  if (s < 5) return "now";
  if (s < 60) return Math.floor(s) + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
};

const levelClass = (pct) => (pct == null ? "" : pct >= 90 ? "hot" : pct >= 75 ? "warn" : "");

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
 * pattern: keep enough context visible to decide whether to expand). */

function hardwareSummaryText(hw) {
  const bits = [];
  const cpu = (hw && hw.cpu) || {};
  if (cpu.percent != null) bits.push(`CPU ${fmtNum(cpu.percent, 0)}%`);
  const ram = (hw && hw.ram) || {};
  if (ram.total_mb) bits.push(`RAM ${fmtGB(ram.used_mb)}/${fmtGB(ram.total_mb)} GB`);
  const gpus = (hw && hw.gpus) || [];
  for (const gpu of gpus) bits.push(`GPU${gpu.index} ${fmtNum(gpu.util)}%`);
  if (!gpus.length && hw && hw.gpu_error) bits.push("GPU unavailable");
  return bits.length ? bits.join(" · ") : "collecting…";
}

function llamaSummaryText(llm) {
  if (!llm || !llm.connected) {
    const url = llm && llm.url ? ` at ${llm.url}` : "";
    return `unreachable${url}`;
  }
  const status = llm.sleeping ? "sleeping" : llm.status || "ok";
  const bits = [status];
  const model = llm.alias || llm.model || "";
  if (model) bits.push(model);
  bits.push(`${llm.slots_processing} / ${llm.slots_total} slots`);
  bits.push(`${fmtNum(llm.gen_tok_s, 1)} tok/s out`);
  return bits.join(" · ");
}

function renderHardware(hw) {
  $("hw-summary").textContent = hardwareSummaryText(hw);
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
  $("llm-summary").textContent = llamaSummaryText(llm);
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

function renderSessions(oc) {
  const el = $("sessions");
  const countEl = $("agent-count");
  const pending = oc && oc.pending_permissions ? oc.pending_permissions : 0;
  countEl.textContent = pending ? `· ${pending} permission${pending > 1 ? "s" : ""} pending` : "";

  const rows = (oc && oc.sessions) || [];
  if (!rows.length) {
    const reason = oc && oc.error ? ` — ${oc.error}` : "";
    el.innerHTML = `<li class="idle"><div class="ntext" style="margin-left:16px">No sessions${esc(reason)}</div></li>`;
    return;
  }

  el.innerHTML = rows
    .map((s) => {
      const status = s.status || "idle";
      const bits = [
        `${fmtTok(s.tokens_in)} in`,
        `${fmtTok(s.tokens_out)} out`,
        s.cost ? "$" + s.cost.toFixed(2) : "",
        s.directory ? s.directory : "",
      ].filter(Boolean);
      const openLink = s.open_url
        ? `<a class="session-open-link" href="${esc(s.open_url)}" target="_blank" rel="noopener noreferrer" aria-label="Open ${esc(s.title)} in OpenCode">Open in OpenCode ↗</a>`
        : "";
      return `
        <li class="${status}">
          <div class="line1">
            <span class="sdot"></span>
            <span class="status">${status.charAt(0).toUpperCase() + status.slice(1)}</span>
            <span class="agent">${esc(s.agent || "")}</span>
            <span class="model">${esc(s.model || "")}</span>
            <span class="ago">${ago(s.updated)}</span>
          </div>
          <div class="session-title-line">
            <div class="title" title="${esc(s.title)}">${esc(s.title)}</div>
            ${openLink}
          </div>
          <div class="sess-meta">${bits.map(esc).join(" · ")}</div>
        </li>`;
    })
    .join("");
}

const NOTE_ICONS = {
  warn: "⚠", question: "?", err: "✗", ok: "✓", gpu: "▲", system: "●",
};

function renderNotifications(notes) {
  const el = $("notes");
  const items = (notes || []).slice(-20).reverse();
  if (!items.length) {
    el.innerHTML = `<li class="empty">Nothing yet — events will appear here.</li>`;
    syncActiveQuestionStatus(notes || []);
    return;
  }
  el.innerHTML = items
    .map((n) => {
      const icon = NOTE_ICONS[n.kind] || "·";
      const meta = [n.detail, ago(n.ts)].filter(Boolean).map(esc).join(" · ");
      const status = n.form_status || "";
      const statusLabel = status ? `<span class="form-status ${esc(status)}">${esc(status)}</span>` : "";
      const openable = n.kind === "question" && n.session_id && n.form_id && status === "pending";
      const openAttrs = openable
        ? ` data-session-id="${esc(n.session_id)}" data-form-id="${esc(n.form_id)}" tabindex="0" role="button"`
        : "";
      return `
        <li class="${esc(n.kind)}${status ? ` ${esc(status)}` : ""}"${openAttrs}>
          <span class="icon">${icon}</span>
          <div style="min-width:0">
            <div class="notification-title"><div class="ntext">${esc(n.text)}</div>${statusLabel}</div>
            ${meta ? `<div class="nmeta">${meta}</div>` : ""}
          </div>
        </li>`;
    })
    .join("");
  syncActiveQuestionStatus(notes || []);
}

function isAttentionNote(note) {
  return (note.kind === "question" && note.text === "Question needs response")
    || (note.kind === "ok" && note.text === "Session completed");
}

function attentionNoteKey(note) {
  return note.event_id || [note.ts, note.kind, note.text, note.detail].join("|");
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

function alertForCompletedSession(note) {
  if (!alertsEnabled) return;
  recordDesktopNotification();
  const detail = note.detail || "An OpenCode session has completed.";
  try {
    const notification = new Notification("Session complete", {
      body: detail,
      icon: "/notification-moose.svg",
      tag: `session-complete-${note.ts}`,
      silent: true,
    });
    notification.onclick = () => window.focus();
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
    const notification = new Notification("OpenCode needs you", {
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
  if (!note || !["answered", "cancelled"].includes(note.form_status)) return;
  const wasCancelled = note.form_status === "cancelled";
  activeQuestion = null;
  $("question-submit").disabled = true;
  $("question-title").textContent = wasCancelled ? "Question cancelled" : "Question answered";
  setQuestionStatus(
    wasCancelled
      ? "This question was cancelled in another OpenCode client."
      : "This question was answered in another OpenCode client."
  );
  $("question-fields").querySelectorAll("input, button").forEach((element) => {
    element.disabled = true;
  });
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

  const addCard = (value, text) => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "answer-card" + (mode === "multiselect" ? " toggle" : "");
    card.dataset.value = value;
    card.textContent = text;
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
    const value = String(typeof option === "object" ? option.value : option);
    const text = String(typeof option === "object" ? option.label || option.value : option);
    const card = addCard(value, text);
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
  if (questionFormComplete()) {
    submitCurrentQuestion();
  } else {
    setQuestionStatus("Answer the remaining fields to submit.");
  }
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
  const fields = activeQuestion && activeQuestion.fields ? activeQuestion.fields : [];
  const groups = $("question-fields").querySelectorAll(".question-field");
  for (const [index, field] of fields.entries()) {
    const group = groups[index];
    if (!group || field.type === "external" || field.hidden || group.hidden) continue;
    if (field.type === "multiselect") {
      const minimum = field.minItems != null ? field.minItems : (field.required ? 1 : 0);
      const selected = group.querySelectorAll('.answer-card[aria-pressed="true"]').length;
      if (selected < minimum) return false;
      continue;
    }
    const cards = group.querySelector(".answer-cards");
    if (cards) {
      const value = cards.dataset.value || "";
      if (field.required && value === "") return false;
      if (value === "__custom__") {
        const custom = group.querySelector(".custom-option");
        if (!custom || !custom.value.trim()) return false;
      }
      continue;
    }
    const input = group.querySelector("input[data-field-key]");
    if (input && field.required && !input.checkValidity()) return false;
  }
  return true;
}

function questionNeedsSubmitCard() {
  return [...$("question-fields").querySelectorAll(".question-field")].some((group) => {
    if (group.hidden) return false;
    if (group.querySelector('.answer-cards[data-field-type="multiselect"]')) return true;
    return [...group.querySelectorAll("input")].some((input) => !input.hidden);
  });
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
  $("question-submit").hidden = !activeQuestion || !questionNeedsSubmitCard();
}

async function openQuestion(sessionId, formId) {
  const dialog = $("question-dialog");
  const request = ++questionRequest;
  activeQuestion = { sessionId, formId };
  $("question-title").textContent = "Loading OpenCode question…";
  $("question-description").textContent = "";
  $("question-fields").replaceChildren();
  $("question-submit").hidden = true;
  $("question-submit").disabled = true;
  setQuestionStatus("Loading question…");
  if (!dialog.open) dialog.showModal();

  try {
    const response = await fetch(questionEndpoint(sessionId, formId), { cache: "no-store" });
    const payload = await response.json();
    if (request !== questionRequest) return;
    if (!response.ok) throw new Error(payload.error || "Could not load this question.");
    let form = payload;
    while (form && form.data && typeof form.data === "object") form = form.data;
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
    const firstControl = $("question-fields").querySelector(
      ".question-field:not([hidden]) .answer-card, .question-field:not([hidden]) input"
    );
    if (firstControl) firstControl.focus();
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
  if (!activeQuestion) return;
  const form = $("question-form");
  if (!form.reportValidity()) return;

  for (const field of activeQuestion.fields || []) {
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

  setQuestionInteractive(true);
  setQuestionStatus("Submitting answer…");
  try {
    const response = await fetch(`${questionEndpoint(activeQuestion.sessionId, activeQuestion.formId)}/reply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ answer }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "OpenCode could not accept this answer.");
    setQuestionStatus("Answer submitted. OpenCode confirmed the reply.");
    $("question-title").textContent = "Question answered";
    $("question-fields").replaceChildren();
    $("question-submit").hidden = true;
    activeQuestion = null;
    window.setTimeout(() => {
      if ($("question-dialog").open) $("question-dialog").close();
    }, 900);
  } catch (error) {
    setQuestionStatus(error.message || "Could not submit this answer.", true);
    $("question-submit").disabled = false;
    updateQuestionVisibility();
  }
}

async function submitQuestion(event) {
  event.preventDefault();
  await submitCurrentQuestion();
}

function closeQuestion() {
  questionRequest += 1;
  activeQuestion = null;
  $("question-submit").hidden = true;
  $("question-dialog").close();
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
  { key: "hw", card: "card-hw", toggle: "hw-toggle", body: "hw-body", summary: "hw-summary" },
  { key: "llm", card: "card-llm", toggle: "llm-toggle", body: "llm-body", summary: "llm-summary" },
];

const cardState = { run: null, hw: true, llm: true };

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
}

function toggleCard(key) {
  const expanded = cardState[key] !== false;
  cardState[key] = !expanded;
  saveCardState();
  applyCardState();
}

function handleCardClick(event, cfg) {
  if (event.defaultPrevented) return;
  const nested = event.target.closest("a, input, select, textarea, label, [role='button']");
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

/* ---------- main loop ---------- */

function render(summary) {
  const hw = summary.hardware || {};
  const llm = summary.llamacpp || {};
  const oc = summary.opencode || {};

  syncCardRun(summary);
  setPill("pill-opencode", !!oc.connected, "OpenCode");
  setPill("pill-llama", !!llm.connected, "llama.cpp");

  renderHardware(hw);
  renderLlama(llm);
  renderSessions(oc);
  renderNotifications(summary.notifications);
  processAttentionAlerts(summary.notifications);
}

async function tick() {
  try {
    const resp = await fetch("/api/summary", { cache: "no-store" });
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

tick();
setInterval(tick, POLL_MS);
setInterval(updateClock, 1000);
$("question-sound").addEventListener("click", () => toggleSoundPreference("question"));
$("completion-sound").addEventListener("click", () => toggleSoundPreference("completion"));
initializeSoundPreferences();
initializeSavedAlerts();
initializeCollapsibleCards();
$("notes").addEventListener("click", (event) => {
  const item = event.target.closest("li[data-session-id]");
  if (item) openQuestion(item.dataset.sessionId, item.dataset.formId);
});
$("notes").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const item = event.target.closest("li[data-session-id]");
  if (!item) return;
  event.preventDefault();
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
  } else if (event.key === "Enter" && card.classList.contains("toggle")) {
    event.preventDefault();
    submitCurrentQuestion();
  }
});
$("question-form").addEventListener("submit", submitQuestion);
$("question-close").addEventListener("click", closeQuestion);
$("question-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  closeQuestion();
});
