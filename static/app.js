(function () {
  "use strict";

  const VNC_URL = "/novnc/vnc.html?autoconnect=true&resize=scale&path=ws/vnc";
  const STATUS_LABEL = {
    connected: "połączono",
    needs_login: "wymagane logowanie",
    error: "błąd — ponawiam",
    none: "brak sesji",
  };
  const HINTS = {
    lidl:
      "Zaloguj się w oknie przeglądarki poniżej (telefon/hasło lub kod z SMS). " +
      "Jeśli pojawi się ekran zgody na regulamin — zaakceptuj. Sesja zapisze się sama po przekierowaniu.",
    biedronka:
      "Wpisz numer telefonu i kod SMS w oknie przeglądarki poniżej. " +
      "Jeśli pojawi się weryfikacja Cloudflare — przejdź ją. Sesja zapisze się sama po przekierowaniu.",
  };

  const state = {
    data: null,
    busy: null,
    vncProvider: null,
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
      "<div><dt>Ostatnie odświeżenie</dt><dd>" + escapeHtml(formatTime(item.last_refresh_at)) + "</dd></div>" +
      "<div><dt>Ostatnia zmiana</dt><dd>" + escapeHtml(formatTime(item.updated_at)) + "</dd></div>" +
      "</dl>" +
      error +
      '<div class="actions">' +
      '<button class="btn primary" type="button" data-action="login" data-provider="' + escapeHtml(item.key) + '"' +
      (disabled ? " disabled" : "") + ">" + escapeHtml(loginLabel) + "</button>" +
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

  function renderLogin() {
    const login = state.data && state.data.login;
    const panel = document.getElementById("login-panel");
    const frame = document.getElementById("vnc-frame");
    const newTab = document.getElementById("vnc-new");
    const cancelButton = document.getElementById("cancel-login");

    if (login && login.status === "running") {
      panel.classList.remove("hidden");
      document.getElementById("login-title").textContent = "Logowanie — " + login.title;
      document.getElementById("login-status").textContent = login.message || "";
      document.getElementById("login-hint").textContent = HINTS[login.provider] || "";
      cancelButton.disabled = Boolean(state.busy);
      cancelButton.textContent = state.busy === "cancel" ? "Anuluję…" : "Anuluj logowanie";
      if (state.vncProvider !== login.provider) {
        state.vncProvider = login.provider;
        frame.src = "about:blank";
        const providerNow = login.provider;
        setTimeout(function () {
          if (state.vncProvider === providerNow) {
            frame.src = VNC_URL;
          }
        }, 100);
      }
      newTab.href = VNC_URL;
    } else {
      panel.classList.add("hidden");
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
        "Telegram aktywny: /status, /login lidl, /login biedronka, /sprawdz, /wyloguj, /anuluj.";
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

  async function api(url, method) {
    const response = await fetch(url, {
      method: method || "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    });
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
      schedulePoll(running ? 2000 : 5000);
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

  function init() {
    document.getElementById("providers").addEventListener("click", function (event) {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      handleAction(button.dataset.action, button.dataset.provider);
    });
    document.getElementById("cancel-login").addEventListener("click", cancelLogin);
    refreshStatus();
  }

  init();
})();
