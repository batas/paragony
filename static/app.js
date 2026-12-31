(function () {
  "use strict";

  const VNC_URL = "/novnc/vnc.html?autoconnect=true&resize=scale&path=ws/vnc";
  const STATUS_LABEL = {
    connected: "połączono",
    needs_login: "wymagane logowanie",
    error: "błąd — ponawiam",
    none: "brak sesji",
  };
  const FIELD_DEFS = {
    identifier: {
      label: "E-mail lub numer telefonu",
      type: "text",
      placeholder: "np. 600 700 800 lub e-mail",
      autocomplete: "username",
      inputmode: "text",
    },
    phone: {
      label: "Numer telefonu",
      type: "tel",
      placeholder: "np. 600 700 800",
      autocomplete: "tel",
      inputmode: "tel",
    },
    password: {
      label: "Hasło",
      type: "password",
      placeholder: "Hasło do konta",
      autocomplete: "current-password",
    },
    code: {
      label: "Kod z SMS",
      type: "text",
      placeholder: "np. 123456",
      autocomplete: "one-time-code",
      inputmode: "numeric",
    },
  };

  const state = {
    data: null,
    busy: null,
    vncProvider: null,
    vncMode: "auto",
    formKey: null,
    remember: {},
    loginStartedAt: null,
    finishedSeen: null,
    initialLoaded: false,
    pollTimer: null,
    toastTimer: null,
  };

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatTime(ts) {
    if (!ts) return "—";
    try {
      return new Date(ts * 1000).toLocaleString("pl-PL", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch (e) {
      return "—";
    }
  }

  function formatExpires(seconds) {
    if (seconds == null) return "—";
    if (seconds <= 0) return "wygasł";
    if (seconds >= 3600) return "za " + (seconds / 3600).toFixed(1).replace(".", ",") + " godz.";
    return "za " + Math.max(1, Math.ceil(seconds / 60)) + " min";
  }

  function showToast(message, tone) {
    const toast = document.getElementById("toast");
    toast.textContent = message;
    toast.className = "toast" + (tone ? " " + tone : "");
    toast.classList.remove("hidden");
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => toast.classList.add("hidden"), 6000);
  }

  function providerCard(item) {
    const status = item.status || "none";
    const label = STATUS_LABEL[status] || status;
    const profileLabel =
      item.profile && item.profile.label
        ? item.profile.label
        : item.connected
        ? "Konto połączone"
        : "—";
    const loginRunning = Boolean(state.data && state.data.login && state.data.login.status === "running");
    const disabled = Boolean(state.busy) || loginRunning;
    const loginLabel = item.connected || status === "needs_login" ? "Zaloguj ponownie" : "Zaloguj";
    const hasSession = status !== "none";
    const error =
      status !== "connected" && item.last_error
        ? '<p class="provider-error">' + escapeHtml(item.last_error) + "</p>"
        : "";
    const markClass = item.key === "lidl" ? "lidl" : "biedronka";
    const markText = item.key === "lidl" ? "L" : "B";
    const receipt =
      state.data && state.data.receipts && state.data.receipts.providers
        ? state.data.receipts.providers[item.key]
        : null;
    const receiptCount = receipt ? receipt.count : 0;
    const receiptPending = receipt ? receipt.pending_delivery : 0;
    const webhookConfigured = Boolean(
      state.data && state.data.receipts && state.data.receipts.webhook_configured
    );
    const receiptSummary =
      String(receiptCount) + " szt." +
      (receiptPending && webhookConfigured ? " · " + receiptPending + " do n8n" : "");
    const receiptError =
      receipt && receipt.last_error
        ? '<p class="provider-error">Paragony: ' + escapeHtml(receipt.last_error) + "</p>"
        : "";
    return (
      '<article class="card provider-card" data-provider-card="' + escapeHtml(item.key) + '">' +
      '<div class="provider-head">' +
      '<div class="provider-brand">' +
      '<span class="mark ' + markClass + '">' + markText + "</span>" +
      "<div><h2>" + escapeHtml(item.title) + "</h2>" +
      '<span class="pill ' + escapeHtml(status) + '"><span class="dot"></span>' + escapeHtml(label) + "</span>" +
      "</div></div></div>" +
      '<dl class="meta">' +
      "<div><dt>Konto</dt><dd>" + escapeHtml(profileLabel) + "</dd></div>" +
      "<div><dt>Token</dt><dd>" +
      escapeHtml(item.connected ? formatExpires(item.expires_in) : "—") +
      "</dd></div>" +
      "<div><dt>Paragony</dt><dd>" + escapeHtml(receiptSummary) + "</dd></div>" +
      "<div><dt>Sync paragonów</dt><dd>" +
      escapeHtml(formatTime(receipt ? receipt.last_success_at : null)) +
      "</dd></div>" +
      "<div><dt>Ostatnie odświeżenie</dt><dd>" + escapeHtml(formatTime(item.last_refresh_at)) + "</dd></div>" +
      "<div><dt>Ostatnia zmiana</dt><dd>" + escapeHtml(formatTime(item.updated_at)) + "</dd></div>" +
      "</dl>" +
      error +
      receiptError +
      '<div class="actions">' +
      '<button class="btn primary" type="button" data-action="login" data-provider="' + escapeHtml(item.key) + '"' +
      (disabled ? " disabled" : "") + ">" + escapeHtml(loginLabel) + "</button>" +
      '<button class="btn" type="button" data-action="sync" data-provider="' + escapeHtml(item.key) + '"' +
      (disabled || !item.connected ? " disabled" : "") + ">" +
      (state.busy === "sync:" + item.key ? "Pobieram…" : "Pobierz paragony") +
      "</button>" +
      '<button class="btn" type="button" data-action="check" data-provider="' + escapeHtml(item.key) + '"' +
      (disabled || !hasSession ? " disabled" : "") + ">" +
      (state.busy === "check:" + item.key ? "Sprawdzam…" : "Sprawdź sesję") +
      "</button>" +
      '<button class="btn danger-ghost" type="button" data-action="logout" data-provider="' + escapeHtml(item.key) + '"' +
      (disabled || !hasSession ? " disabled" : "") + ">Wyloguj</button>" +
      "</div></article>"
    );
  }

  function renderProviders() {
    const container = document.getElementById("providers");
    const providers = state.data && state.data.providers ? state.data.providers : [];
    container.innerHTML = providers.map(providerCard).join("");
  }

  function fieldHtml(name) {
    const def = FIELD_DEFS[name] || { label: name, type: "text", placeholder: "", autocomplete: "off" };
    const remember = name === "password" || name === "code" ? "" : state.remember[name] || "";
    const attrs = [
      'id="login-field-' + escapeHtml(name) + '"',
      'name="' + escapeHtml(name) + '"',
      'type="' + escapeHtml(def.type || "text") + '"',
      'placeholder="' + escapeHtml(def.placeholder || "") + '"',
      'autocomplete="' + escapeHtml(def.autocomplete || "off") + '"',
    ];
    if (def.inputmode) attrs.push('inputmode="' + escapeHtml(def.inputmode) + '"');
    if (name === "code") attrs.push('maxlength="8"');
    attrs.push('value="' + escapeHtml(remember) + '"');
    attrs.push("required");
    return (
      '<div class="field">' +
      '<label for="login-field-' + escapeHtml(name) + '">' + escapeHtml(def.label) + "</label>" +
      "<input " + attrs.join(" ") + ">" +
      "</div>"
    );
  }

  function renderLogin() {
    const login = state.data && state.data.login;
    const panel = document.getElementById("login-panel");
    const frame = document.getElementById("vnc-frame");
    const newTab = document.getElementById("vnc-new");
    const cancelButton = document.getElementById("cancel-login");
    const form = document.getElementById("login-form");
    const fieldsBox = document.getElementById("login-fields");
    const errorBox = document.getElementById("login-error");
    const working = document.getElementById("login-working");
    const hint = document.getElementById("login-hint");
    const vncBox = document.getElementById("vnc-box");
    const toggleVnc = document.getElementById("toggle-vnc");

    if (login && login.status === "running") {
      panel.classList.remove("hidden");
      if (state.loginStartedAt !== login.started_at) {
        state.loginStartedAt = login.started_at;
        state.formKey = null;
        state.remember = {};
        state.vncMode = "auto";
      }
      document.getElementById("login-title").textContent = "Logowanie — " + login.title;
      document.getElementById("login-status").textContent = login.message || "";
      cancelButton.disabled = Boolean(state.busy);
      cancelButton.textContent = state.busy === "cancel" ? "Anuluję…" : "Anuluj logowanie";

      const fields = Array.isArray(login.fields) ? login.fields : [];
      const showForm = fields.length > 0;
      form.classList.toggle("hidden", !showForm);
      if (showForm) {
        const key = login.started_at + "|" + login.step + "|" + fields.join(",");
        if (state.formKey !== key) {
          state.formKey = key;
          fieldsBox.innerHTML = fields.map(fieldHtml).join("");
          const firstInput = fieldsBox.querySelector("input");
          if (firstInput) firstInput.focus();
        }
      } else {
        state.formKey = null;
      }
      errorBox.textContent = login.error || "";
      errorBox.classList.toggle("hidden", !login.error);
      const showWorking = login.step === "starting" || login.step === "working";
      working.classList.toggle("hidden", !showWorking);

      const isManual = Boolean(login.manual || login.step === "manual");
      hint.classList.toggle("hidden", !isManual);
      hint.textContent = isManual
        ? "Dokończ logowanie w oknie przeglądarki poniżej — sesja zapisze się automatycznie po przekierowaniu."
        : "";

      const showVnc = state.vncMode === "show" || (state.vncMode === "auto" && isManual);
      vncBox.classList.toggle("hidden", !showVnc);
      toggleVnc.textContent = showVnc ? "Ukryj okno przeglądarki" : "Pokaż okno przeglądarki (awaryjnie)";
      if (showVnc) {
        if (state.vncProvider !== login.provider) {
          state.vncProvider = login.provider;
          frame.src = "about:blank";
          const providerNow = login.provider;
          setTimeout(function () {
            if (state.vncProvider === providerNow && state.data && state.data.login &&
                (state.vncMode === "show" || (state.vncMode === "auto" && (state.data.login.manual || state.data.login.step === "manual")))) {
              frame.src = VNC_URL;
            }
          }, 100);
        }
        newTab.href = VNC_URL;
      } else if (state.vncProvider !== null) {
        state.vncProvider = null;
        frame.src = "about:blank";
      }
    } else {
      panel.classList.add("hidden");
      state.formKey = null;
      state.loginStartedAt = null;
      state.vncMode = "auto";
      if (state.vncProvider !== null) {
        state.vncProvider = null;
        frame.src = "about:blank";
      }
    }
  }

  function renderTelegram() {
    const info = document.getElementById("telegram-info");
    if (state.data && state.data.telegram) {
      info.textContent =
        "Telegram aktywny: /status, /login lidl, /login biedronka, /paragony, /sprawdz, /wyloguj, /anuluj.";
    } else {
      info.textContent = "Telegram nie jest skonfigurowany (brak TELEGRAM_BOT_TOKEN).";
    }
  }

  function applyData(data) {
    state.data = data;
    const login = data.login;
    if (login && login.finished_at) {
      if (!state.initialLoaded) {
        state.finishedSeen = login.finished_at;
      } else if (state.finishedSeen !== login.finished_at) {
        state.finishedSeen = login.finished_at;
        if (login.status === "success") {
          showToast(login.message || "Zalogowano.", "success");
        } else if (login.status === "failed") {
          showToast(login.message || "Logowanie nie powiodło się.", "error");
        }
      }
    } else if (login && login.status === "running") {
      state.finishedSeen = null;
    }
    renderProviders();
    renderLogin();
    renderTelegram();
    state.initialLoaded = true;
  }

  async function api(url, body) {
    const options = {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    };
    if (body !== undefined) options.body = JSON.stringify(body);
    const response = await fetch(url, options);
    if (response.status === 401) {
      window.location.href = "/login";
      throw new Error("unauthorized");
    }
    let data = null;
    try {
      data = await response.json();
    } catch (e) {
      data = null;
    }
    return { response: response, data: data };
  }

  function schedulePoll(delay) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(refreshStatus, delay);
  }

  async function refreshStatus() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    try {
      const response = await fetch("/api/status", { credentials: "same-origin" });
      if (response.status === 401) {
        window.location.href = "/login";
        return;
      }
      if (!response.ok) throw new Error("HTTP " + response.status);
      const data = await response.json();
      applyData(data);
      const running = data.login && data.login.status === "running";
      schedulePoll(running ? 1500 : 5000);
    } catch (e) {
      schedulePoll(5000);
    }
  }

  async function handleAction(action, provider) {
    if (state.busy) return;
    if (action === "logout") {
      const title = state.data
        ? (state.data.providers.find(function (p) { return p.key === provider; }) || {}).title || provider
        : provider;
      if (!window.confirm("Usunąć lokalną sesję " + title + "?")) return;
    }
    state.busy = action + ":" + provider;
    renderProviders();
    renderLogin();
    try {
      if (action === "login") {
        const result = await api("/api/" + encodeURIComponent(provider) + "/login");
        if (!result.data || !result.data.ok) {
          showToast((result.data && result.data.error) || "Nie udało się uruchomić logowania.", "error");
        }
      } else if (action === "check") {
        const result = await api("/api/" + encodeURIComponent(provider) + "/check");
        if (result.data && result.data.ok) {
          showToast(result.data.message || "Sesja aktywna.", "success");
        } else {
          showToast((result.data && result.data.error) || "Sesja nieaktywna.", "error");
        }
      } else if (action === "sync") {
        const result = await api("/api/" + encodeURIComponent(provider) + "/receipts/sync");
        if (result.data && result.data.ok) {
          let message = "Pobrano " + (result.data.new || 0) + " nowych paragonów.";
          const delivery = result.data.delivery || {};
          if (delivery.enabled) {
            message += " Do n8n: " + (delivery.delivered || 0) + ".";
            if (delivery.failed) message += " Błędy: " + delivery.failed + ".";
          }
          if (result.data.warning) message += " " + result.data.warning;
          showToast(message, result.data.warning ? "error" : "success");
        } else {
          showToast((result.data && result.data.error) || "Nie udało się pobrać paragonów.", "error");
        }
      } else if (action === "logout") {
        const result = await api("/api/" + encodeURIComponent(provider) + "/logout");
        if (result.data && result.data.ok) {
          showToast("Usunięto lokalną sesję.", "success");
        }
      }
    } catch (e) {
      if (e && e.message !== "unauthorized") {
        showToast("Błąd połączenia z serwerem.", "error");
      }
    } finally {
      state.busy = null;
      await refreshStatus();
    }
  }

  async function submitLogin(event) {
    event.preventDefault();
    if (state.busy) return;
    const login = state.data && state.data.login;
    if (!login || login.status !== "running") return;
    const fields = Array.isArray(login.fields) ? login.fields : [];
    if (!fields.length) return;
    const payload = {};
    for (const name of fields) {
      const input = document.getElementById("login-field-" + name);
      const value = input ? input.value : "";
      payload[name] = value;
      if (name !== "password" && name !== "code") state.remember[name] = value;
    }
    state.busy = "login-input";
    const button = document.getElementById("login-submit");
    button.disabled = true;
    button.textContent = "Sprawdzam…";
    for (const name of ["password", "code"]) {
      const sensitive = document.getElementById("login-field-" + name);
      if (sensitive) sensitive.value = "";
    }
    try {
      const result = await api("/api/" + encodeURIComponent(login.provider) + "/login/input", payload);
      if (!result.data || !result.data.ok) {
        showToast((result.data && result.data.error) || "Nie udało się wysłać danych.", "error");
      }
    } catch (e) {
      if (e && e.message !== "unauthorized") {
        showToast("Błąd połączenia z serwerem.", "error");
      }
    } finally {
      state.busy = null;
      const btn = document.getElementById("login-submit");
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Dalej";
      }
      await refreshStatus();
    }
  }

  async function cancelLogin() {
    if (state.busy) return;
    state.busy = "cancel";
    renderLogin();
    try {
      await api("/api/login/cancel");
    } catch (e) {
      // ignore, refresh below reports state
    } finally {
      state.busy = null;
      await refreshStatus();
    }
  }

  function toggleVnc() {
    const login = state.data && state.data.login;
    if (!login || login.status !== "running") return;
    const isManual = Boolean(login.manual || login.step === "manual");
    const visible = state.vncMode === "show" || (state.vncMode === "auto" && isManual);
    state.vncMode = visible ? "hide" : "show";
    renderLogin();
  }

  function init() {
    document.getElementById("providers").addEventListener("click", function (event) {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      handleAction(button.dataset.action, button.dataset.provider);
    });
    document.getElementById("cancel-login").addEventListener("click", cancelLogin);
    document.getElementById("toggle-vnc").addEventListener("click", toggleVnc);
    document.getElementById("login-form").addEventListener("submit", submitLogin);
    refreshStatus();
  }

  init();
})();
