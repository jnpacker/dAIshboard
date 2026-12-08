/* Agent & Inference Dashboard — frontend.
 * Polls /api/summary every 2s and renders hardware, llama.cpp,
 * OpenCode sessions, and notifications. Vanilla JS, no dependencies.
 */

"use strict";

const POLL_MS = 2000;
const ALERT_PREFERENCE_KEY = "agent-dashboard.alerts-enabled";

let lastFetchOk = 0;
let backendOnline = true;
let alertsEnabled = false;
let alertAudio = null;
let attentionAlertsInitialized = false;
const seenAttentionNotes = new Set();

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

function renderHardware(hw) {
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
      return `
        <li class="${status}">
          <div class="line1">
            <span class="sdot"></span>
            <span class="status">${status.charAt(0).toUpperCase() + status.slice(1)}</span>
            <span class="agent">${esc(s.agent || "")}</span>
            <span class="model">${esc(s.model || "")}</span>
            <span class="ago">${ago(s.updated)}</span>
          </div>
          <div class="title" title="${esc(s.title)}">${esc(s.title)}</div>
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
    return;
  }
  el.innerHTML = items
    .map((n) => {
      const icon = NOTE_ICONS[n.kind] || "·";
      const meta = [n.detail, ago(n.ts)].filter(Boolean).map(esc).join(" · ");
      return `
        <li class="${esc(n.kind)}">
          <span class="icon">${icon}</span>
          <div style="min-width:0">
            <div class="ntext">${esc(n.text)}</div>
            ${meta ? `<div class="nmeta">${meta}</div>` : ""}
          </div>
        </li>`;
    })
    .join("");
}

function isAttentionNote(note) {
  return (note.kind === "question" && note.text === "Question needs response")
    || (note.kind === "ok" && note.text === "Session completed");
}

function attentionNoteKey(note) {
  return note.event_id || [note.ts, note.kind, note.text, note.detail].join("|");
}

function playCompletionChime() {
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

function alertForCompletedSession(note) {
  if (!alertsEnabled) return;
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
    notification.onclick = () => window.focus();
  } catch (err) {
    // The spoken alert still helps if the browser blocks desktop notifications.
  }

  if ("speechSynthesis" in window && "SpeechSynthesisUtterance" in window) {
    const utterance = new SpeechSynthesisUtterance("Huh?");
    utterance.rate = 0.9;
    utterance.pitch = 1.2;
    utterance.volume = 0.8;
    utterance.onerror = () => playCompletionChime();
    window.speechSynthesis.speak(utterance);
  } else {
    playCompletionChime();
  }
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

function setAlertButton(label, title, disabled = false) {
  const button = $("session-alerts");
  button.textContent = label;
  button.title = title;
  button.disabled = disabled;
  button.setAttribute("aria-pressed", String(alertsEnabled));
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

  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!savedPreference || !("Notification" in window) || !AudioContextClass) return;
  if (Notification.permission !== "granted") {
    if (Notification.permission === "denied") {
      setAlertButton("Alerts blocked", "Allow notifications for this site in browser settings", true);
    }
    return;
  }

  alertsEnabled = true;
  alertAudio = new AudioContextClass();
  setAlertButton("Alerts on", "Click to turn off question and session completion notifications and sounds");
  // A browser may require a fresh user gesture to resume audio after reload.
  alertAudio.resume().catch(() => {
    if (alertsEnabled) {
      setAlertButton(
        "Alerts on",
        "Notifications are restored. If sounds are blocked, turn alerts off and re-enable them to activate audio.",
      );
    }
  });
}

async function toggleSessionAlerts() {
  if (alertsEnabled) {
    alertsEnabled = false;
    saveAlertPreference(false);
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    if (alertAudio) {
      alertAudio.close();
      alertAudio = null;
    }
    setAlertButton("Enable alerts", "Enable beaver notifications and sounds for questions and completed sessions");
    return;
  }

  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!("Notification" in window) || !AudioContextClass) {
    setAlertButton("Alerts unsupported", "This browser does not support desktop notifications or audio alerts", true);
    return;
  }

  try {
    // Start both permission-gated actions directly from the button click.
    const permissionPromise = Notification.permission === "default"
      ? Notification.requestPermission()
      : Promise.resolve(Notification.permission);
    alertAudio = new AudioContextClass();
    const resumePromise = alertAudio.resume();
    const permission = await permissionPromise;
    await resumePromise;
    if (permission !== "granted") {
      alertAudio.close();
      alertAudio = null;
      setAlertButton("Alerts blocked", "Allow notifications for this site in your browser settings", true);
      return;
    }
    alertsEnabled = true;
    saveAlertPreference(true);
    setAlertButton("Alerts on", "Click to turn off question and session completion notifications and sounds");
  } catch (err) {
    if (alertAudio) {
      alertAudio.close();
      alertAudio = null;
    }
    setAlertButton("Enable alerts", "Could not enable alerts; check browser notification and audio permissions");
  }
}

/* ---------- main loop ---------- */

function render(summary) {
  const hw = summary.hardware || {};
  const llm = summary.llamacpp || {};
  const oc = summary.opencode || {};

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
$("session-alerts").addEventListener("click", toggleSessionAlerts);
initializeSavedAlerts();
