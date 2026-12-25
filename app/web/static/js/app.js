/* Copify - live updates and UI helpers.
   All visible strings come from translated data attributes rendered by Jinja. */
(function () {
  "use strict";

  var root = document.documentElement;

  /* --------------------------------------------------------------- theming */
  function applyTheme(theme, persist) {
    var value = theme === "dark" ? "dark" : "light";
    root.setAttribute("data-theme", value);

    var buttons = document.querySelectorAll("[data-theme-set]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute("aria-pressed", buttons[i].getAttribute("data-theme-set") === value ? "true" : "false");
    }
    if (persist) {
      try { localStorage.setItem("copify-theme", value); } catch (e) { /* storage unavailable */ }
    }
  }

  function currentTheme() {
    return root.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function initTheme() {
    var stored = null;
    try { stored = localStorage.getItem("copify-theme"); } catch (e) { /* ignore */ }
    if (stored === "dark" || stored === "light") applyTheme(stored, false);
    else applyTheme(currentTheme(), false);

    var buttons = document.querySelectorAll("[data-theme-set]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener("click", function () {
        applyTheme(this.getAttribute("data-theme-set"), true);
      });
    }
  }
  initTheme();

  /* ------------------------------------------------------------------ toast */
  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box || !message) return;
    var el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, 5000);
  }

  function toastKey(key, kind, values) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var text = box.getAttribute("data-" + key) || "";
    if (values) {
      Object.keys(values).forEach(function (name) {
        text = text.split("{" + name + "}").join(values[name]);
      });
    }
    toast(text, kind);
  }

  /* ------------------------------------------------- password visibility */
  function initPasswordToggles() {
    var toggles = document.querySelectorAll("[data-password-toggle]");
    for (var i = 0; i < toggles.length; i++) {
      toggles[i].addEventListener("click", function () {
        var target = document.getElementById(this.getAttribute("data-password-toggle"));
        if (!target) return;
        var revealing = target.type === "password";
        target.type = revealing ? "text" : "password";
        this.textContent = this.getAttribute(revealing ? "data-hide" : "data-show") || "";
        this.setAttribute("aria-label", this.textContent);
      });
    }
  }

  /* --------------------------------------------------------- confirmations */
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var confirmMessage = form.getAttribute("data-confirm");
    if (confirmMessage && !window.confirm(confirmMessage)) {
      event.preventDefault();
    }
  });

  /* ------------------------------------------------------------ navigation */
  var menuToggle = document.getElementById("menu-toggle");
  if (menuToggle) {
    menuToggle.addEventListener("click", function () {
      var sidebar = document.getElementById("sidebar");
      if (sidebar) sidebar.classList.toggle("open");
    });
  }

  var flashes = document.querySelectorAll(".flash");
  for (var f = 0; f < flashes.length; f++) {
    (function (el) {
      setTimeout(function () {
        el.style.opacity = "0";
        el.style.transition = "opacity .5s";
      }, 6000);
    })(flashes[f]);
  }

  /* ------------------------------------------------------ live status chips */
  function setChip(id, text, state) {
    var chip = document.getElementById(id);
    if (!chip) return;
    chip.textContent = text || "";
    chip.className = "status-chip" + (state ? " " + state : "");
  }

  function formatTemplate(id, values) {
    var chip = document.getElementById(id);
    if (!chip) return "";
    var text = chip.getAttribute("data-template") || "";
    Object.keys(values).forEach(function (name) {
      text = text.split("{" + name + "}").join(values[name]);
    });
    return text;
  }

  function applyStatus(data) {
    var publishing = document.getElementById("chip-publishing");
    var telegram = document.getElementById("chip-telegram");

    if (publishing) {
      setChip("chip-publishing",
        publishing.getAttribute(data.publishing_enabled ? "data-on" : "data-off"),
        data.publishing_enabled ? "ok" : "bad");
    }
    if (telegram) {
      setChip("chip-telegram",
        telegram.getAttribute(data.telegram === "connected" ? "data-on" : "data-off"),
        data.telegram === "connected" ? "ok" : "bad");
    }

    var queue = data.queue || {};
    var pending = (queue.pending || 0) + (queue.processing || 0);
    setChip("chip-queue", formatTemplate("chip-queue", { pending: pending, dead: queue.dead || 0 }),
      (queue.dead || 0) > 0 ? "bad" : "ok");

    setChip("chip-review", formatTemplate("chip-review", { count: data.review_count || 0 }),
      data.review_count > 0 ? "bad" : "ok");

    var count = document.getElementById("nav-review-count");
    if (count) count.textContent = data.review_count > 0 ? String(data.review_count) : "";
  }

  function fetchStatus() {
    fetch("/api/status", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(applyStatus)
      .catch(function () { /* server briefly unavailable */ });
  }

  /* ------------------------------------------------------ live queue table */
  var queueBody = document.getElementById("queue-body");
  var queueUpdated = document.getElementById("queue-last-updated");
  var queueBusy = false;
  var lastQueueHtml = "";

  function refreshQueue() {
    if (!queueBody || queueBusy || document.hidden) return;
    // Keep a focused confirm/retry form intact while the operator is using it.
    var active = document.activeElement;
    if (active && queueBody.contains(active)) return;
    var url = queueBody.getAttribute("data-url") || "/queue/data";
    url += (url.indexOf("?") === -1 ? "?" : "&") + "_=" + Date.now();
    queueBusy = true;
    fetch(url, { credentials: "same-origin", headers: { "Accept": "text/html" } })
      .then(function (r) {
        if (!r.ok || r.redirected) throw new Error("http " + r.status);
        return r.text();
      })
      .then(function (html) {
        if (html !== lastQueueHtml) {
          lastQueueHtml = html;
          queueBody.textContent = "";
          queueBody.insertAdjacentHTML("beforeend", html);
        }
        if (queueUpdated) {
          queueUpdated.textContent = formatTemplate("queue-last-updated", {
            time: new Date().toLocaleTimeString()
          });
        }
      })
      .catch(function () { /* server briefly unavailable */ })
      .then(function () { queueBusy = false; });
  }

  if (queueBody) {
    setInterval(refreshQueue, 3000);
    refreshQueue();
  }

  function connectSSE() {
    if (window.EventSource === undefined) {
      setInterval(fetchStatus, 10000);
      return;
    }
    var source = new EventSource("/api/events");
    source.onopen = function () {
      var dot = document.getElementById("live-dot");
      if (dot) dot.classList.add("on");
    };
    source.onmessage = function (event) {
      var data;
      try { data = JSON.parse(event.data); } catch (e) { return; }
      if (data.type === "job_updated") {
        if (data.payload.status === "published") toastKey("published", "success");
        else if (data.payload.status === "failed") toastKey("failed", "error");
      } else if (data.type === "message_queued") {
        toastKey("queued", "success");
      } else if (data.type === "review_created") {
        toastKey("review", "");
      } else if (data.type === "source_updated") {
        if (data.payload.collected) toastKey("collected", "success", { count: data.payload.collected });
      }
      fetchStatus();
      refreshQueue();
    };
    source.onerror = function () {
      var dot = document.getElementById("live-dot");
      if (dot) dot.classList.remove("on");
    };
  }

  document.addEventListener("DOMContentLoaded", function () {
    initPasswordToggles();
    if (document.getElementById("chip-publishing")) {
      fetchStatus();
      connectSSE();
    }
  });
})();
