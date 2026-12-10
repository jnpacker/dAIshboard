/* Agent & Inference Dashboard — sign-in gate.
 *
 * Runs before the dashboard: when /api/auth/status reports no valid
 * session, this shows the first-run setup screen or the password prompt
 * and gets out of the way (leaving the dashboard to app.js) once the
 * browser is signed in. No secrets live here — the server stores only a
 * one-way hash of the password, and sign-in lasts 8 hours.
 *
 * Wrapped in an IIFE so its helpers never collide with app.js, which
 * shares the global scope when both scripts load.
 */

(function () {
  "use strict";

  const STATUS_ENDPOINT = "/api/auth/status";
  const SETUP_ENDPOINT = "/api/auth/setup";
  const LOGIN_ENDPOINT = "/api/auth/login";
  const THEME_PREFERENCE_KEY = "agent-dashboard.theme";
  const THEMES = new Set([
    "green", "amber", "black", "dark-grey", "lavender", "mint", "rose", "sky",
  ]);

  const $ = (id) => document.getElementById(id);

  const gate = $("auth-gate");
  const setupForm = $("auth-setup-form");
  const loginForm = $("auth-login-form");
  const lockedPanel = $("auth-locked");
  const themeSelect = $("auth-theme-select");
  let pendingTheme = "green";

  function applyTheme(theme) {
    const selectedTheme = THEMES.has(theme) ? theme : "green";
    document.documentElement.dataset.theme = selectedTheme;
    return selectedTheme;
  }

  function initializeGateTheme() {
    try {
      const savedTheme = window.localStorage.getItem(THEME_PREFERENCE_KEY);
      if (THEMES.has(savedTheme)) pendingTheme = savedTheme;
    } catch (err) {
      // Keep the default theme when browser storage is unavailable.
    }
    themeSelect.value = applyTheme(pendingTheme);
    themeSelect.addEventListener("change", () => {
      pendingTheme = applyTheme(themeSelect.value);
      themeSelect.value = pendingTheme;
    });
  }

  function persistThemePreference() {
    try {
      window.localStorage.setItem(THEME_PREFERENCE_KEY, pendingTheme);
    } catch (err) {
      // The selected theme still applies to this page when storage is unavailable.
    }
  }

  function showPanel(which) {
    gate.hidden = false;
    setupForm.hidden = which !== "setup";
    loginForm.hidden = which !== "login";
    lockedPanel.hidden = which !== "locked";
  }

  function setError(id, message) {
    $(id).textContent = message;
  }

  /* Sign-in POSTs carry no cookie requirements; the server answers with
   * {ok} plus a session cookie on success, or {error} plus attempts_left
   * / locked details on failure. */
  async function postJson(url, payload) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    let data = {};
    try {
      data = await response.json();
    } catch (err) {
      // Non-JSON body: fall through with the status alone.
    }
    return { response, data };
  }

  async function submitForm(form, endpoint, errorId, buildPayload) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      setError(errorId, "");
      let payload;
      try {
        payload = buildPayload();
      } catch (err) {
        setError(errorId, err.message);
        return;
      }
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      let message = "";
      try {
        const { response, data } = await postJson(endpoint, payload);
        if (response.ok) {
          persistThemePreference();
          window.location.reload(); // signed in: the dashboard takes over
          return;
        }
        if (data && data.locked) {
          showPanel("locked"); // five strikes until a restart
          return;
        }
        message = (data && data.error) || `Request failed (HTTP ${response.status}).`;
      } catch (err) {
        message = "Could not reach the dashboard. Try again.";
      }
      setError(errorId, message);
      button.disabled = false;
    });
  }

  submitForm(setupForm, SETUP_ENDPOINT, "auth-setup-error", () => {
    const password = $("auth-new-password").value;
    if (password !== $("auth-confirm-password").value) {
      throw new Error("The two passwords do not match.");
    }
    return { password };
  });

  submitForm(loginForm, LOGIN_ENDPOINT, "auth-login-error", () => ({
    password: $("auth-password").value,
  }));

  initializeGateTheme();

  (async function init() {
    try {
      const response = await fetch(STATUS_ENDPOINT, { cache: "no-store" });
      const status = await response.json();
      if (status.locked) {
        showPanel("locked");
        return;
      }
      if (!status.configured) {
        showPanel("setup");
        $("auth-new-password").focus();
        return;
      }
      if (!status.authenticated) {
        showPanel("login");
        $("auth-password").focus();
        return;
      }
      // Signed in: hide the gate and let app.js run the dashboard.
      gate.hidden = true;
    } catch (err) {
      // Status unreachable: keep the gate visible with a hint to reload.
      if (!gate.hidden) {
        showPanel("login");
        setError("auth-login-error", "Could not reach the dashboard — reload once it is running.");
      }
    }
  })();
})();
