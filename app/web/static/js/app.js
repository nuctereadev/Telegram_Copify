/* Copify - live updates + UI helpers */
(function () {
  "use strict";

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, 5000);
  }

  // Theme management
  function updateThemeIcon() {
    var c = document.documentElement.getAttribute('data-theme') || 'light';
    var i = document.getElementById('theme-icon');
    if (i) i.textContent = c === 'dark' ? 'L' : 'D';
  }
  function toggleTheme() {
    var h = document.documentElement;
    var c = h.getAttribute('data-theme') || 'light';
    var n = c === 'dark' ? 'light' : 'dark';
    h.setAttribute('data-theme', n);
    localStorage.setItem('copify-theme', n);
    updateThemeIcon();
  }
  // Apply saved theme immediately (before DOM ready)
  (function () {
    var t = localStorage.getItem('copify-theme');
    if (t) document.documentElement.setAttribute('data-theme', t);
  })();

  // Bind theme toggle button
  document.addEventListener('DOMContentLoaded', function () {
    var btn = document.getElementById('theme-toggle');
    if (btn) btn.addEventListener('click', toggleTheme);
    updateThemeIcon();
  });

  // Confirmation dialogs for destructive actions
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var confirmMessage = form.getAttribute("data-confirm");
    if (confirmMessage && !window.confirm(confirmMessage)) {
      event.preventDefault();
    }
  });

  var menuToggle = document.getElementById("menu-toggle");
  if (menuToggle) {
    menuToggle.addEventListener("click", function () {
      document.getElementById("sidebar").classList.toggle("open");
    });
  }

  // Auto-dismiss flash messages
  document.querySelectorAll(".flash").forEach(function (el) {
    setTimeout(function () { el.style.opacity = "0"; el.style.transition = "opacity .5s"; }, 6000);
  });

  function setChip(id, text, state) {
    var chip = document.getElementById(id);
    if (!chip) return;
    chip.textContent = text;
    chip.className = "status-chip" + (state ? " " + state : "");
  }

  function applyStatus(data) {
    setChip("chip-publishing", data.publishing_enabled ? "publishing: on" : "publishing: paused",
      data.publishing_enabled ? "ok" : "bad");
    setChip("chip-telegram", "telegram: " + data.telegram, data.telegram === "connected" ? "ok" : "bad");
    var pending = (data.queue.pending || 0) + (data.queue.processing || 0);
    setChip("chip-queue", "queue: " + pending + " / dead: " + (data.queue.dead || 0),
      (data.queue.dead || 0) > 0 ? "bad" : "ok");
    setChip("chip-review", "review: " + data.review_count, data.review_count > 0 ? "bad" : "");
    var navReview = document.getElementById("nav-review");
    if (navReview && data.review_count > 0) {
      navReview.setAttribute("data-count", " (" + data.review_count + ")");
      navReview.lastChild.textContent = "Review Center (" + data.review_count + ")";
    }
  }

  function fetchStatus() {
    fetch("/api/status", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(applyStatus)
      .catch(function () { /* server briefly unavailable */ });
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
        if (data.payload.status === "published") toast("Post published to a destination", "success");
        else if (data.payload.status === "failed") toast("A publishing job failed", "error");
      } else if (data.type === "message_queued") {
        toast("New post collected and queued", "success");
      } else if (data.type === "review_created") {
        toast("A post needs manual review", "");
      } else if (data.type === "source_updated") {
        if (data.payload.collected) toast("Collected " + data.payload.collected + " new post(s)", "success");
      }
      fetchStatus();
    };
    source.onerror = function () {
      var dot = document.getElementById("live-dot");
      if (dot) dot.classList.remove("on");
    };
  }

  document.addEventListener("DOMContentLoaded", function () {
    fetchStatus();
    connectSSE();
  });
})();
