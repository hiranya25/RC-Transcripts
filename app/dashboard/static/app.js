/* calltx dashboard — minimal JS: notifications bell, confirmations, bulk ticking. */
(function () {
  "use strict";

  var POLL_MS = 30000;
  var csrfMeta = document.querySelector('meta[name="csrf-token"]');
  var csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";

  function post(url) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken, "Accept": "application/json", "Content-Type": "application/json" },
      body: "{}"
    }).then(function (r) {
      if (r.status === 401) { window.location.reload(); }
      return r.json();
    });
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = text; }
    return node;
  }

  // ---------------------------------------------------------------- bell ----
  var bell = document.getElementById("bell");
  if (bell) {
    var panel = document.getElementById("notif-panel");
    var list = document.getElementById("notif-list");
    var countEl = document.getElementById("bell-count");
    var readAllBtn = document.getElementById("notif-read-all");
    var summaryUrl = bell.getAttribute("data-summary-url");
    var readAllUrl = bell.getAttribute("data-read-all-url");

    var setCount = function (n) {
      countEl.textContent = n > 99 ? "99+" : String(n);
      countEl.classList.toggle("is-zero", !n);
      bell.setAttribute("title", n ? n + " unread notification" + (n === 1 ? "" : "s") : "Notifications");
    };

    var render = function (items) {
      list.textContent = "";
      if (!items.length) {
        list.appendChild(el("li", "muted notif-empty", "No notifications."));
        return;
      }
      items.forEach(function (n) {
        var li = el("li", (n.read ? "" : "unread") + (n.resolved ? " resolved" : ""));
        var top = el("div", "notif-item-top");
        top.appendChild(el("span", "lvl lvl-" + n.level, n.level));
        top.appendChild(el("span", "notif-item-msg", n.message));
        li.appendChild(top);
        var meta = el("div", "notif-item-meta");
        meta.appendChild(el("span", null, (n.count > 1 ? "×" + n.count + " · " : "") + n.last_seen_display));
        if (n.resolved) { meta.appendChild(el("span", null, "resolved")); }
        if (n.call_url) {
          var a = el("a", null, "view call");
          a.href = n.call_url;
          meta.appendChild(a);
        }
        if (!n.read) {
          var btn = el("button", "link-btn", "mark read");
          btn.type = "button";
          btn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            post(summaryUrl.replace(/summary$/, n.id + "/read")).then(function (res) {
              if (res && res.ok) { setCount(res.unread); refresh(); }
            });
          });
          meta.appendChild(btn);
        }
        li.appendChild(meta);
        list.appendChild(li);
      });
    };

    var refresh = function () {
      return fetch(summaryUrl, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) {
          if (r.status === 401) { window.location.reload(); return null; }
          return r.ok ? r.json() : null;
        })
        .then(function (data) {
          if (!data) { return; }
          setCount(data.unread);
          if (!panel.hidden) { render(data.items); }
          else { bell._items = data.items; }
        })
        .catch(function () { /* offline — try again next tick */ });
    };

    var open = function () {
      panel.hidden = false;
      bell.setAttribute("aria-expanded", "true");
      if (bell._items) { render(bell._items); }
      refresh();
    };
    var close = function () {
      panel.hidden = true;
      bell.setAttribute("aria-expanded", "false");
    };

    bell.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (panel.hidden) { open(); } else { close(); }
    });
    panel.addEventListener("click", function (ev) { ev.stopPropagation(); });
    document.addEventListener("click", function () { if (!panel.hidden) { close(); } });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !panel.hidden) { close(); bell.focus(); }
    });
    readAllBtn.addEventListener("click", function () {
      post(readAllUrl).then(function (res) { if (res && res.ok) { setCount(0); refresh(); } });
    });
    var closeBtn = document.getElementById("notif-close");
    if (closeBtn) { closeBtn.addEventListener("click", function () { close(); bell.focus(); }); }

    if (window.location.hash === "#notifications") { open(); }
    refresh();
    setInterval(refresh, POLL_MS);
  }

  // ------------------------------------------------------- confirmations ----
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      if (!window.confirm(form.getAttribute("data-confirm"))) { ev.preventDefault(); }
    });
  });

  // ---------------------------------------------- auto-submitting selects ----
  document.querySelectorAll("select[data-autosubmit]").forEach(function (sel) {
    sel.addEventListener("change", function () { sel.form.submit(); });
  });

  // ------------------------------------------------------ bulk ticking ----
  var bulkBtn = document.getElementById("bulk-btn");
  if (bulkBtn) {
    var boxes = Array.prototype.slice.call(document.querySelectorAll(".row-check"));
    var all = document.getElementById("check-all");
    var label = bulkBtn.getAttribute("data-label");
    var update = function () {
      var n = boxes.filter(function (b) { return b.checked; }).length;
      bulkBtn.disabled = n === 0;
      bulkBtn.textContent = n ? label + " (" + n + ")" : label;
      if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
    };
    boxes.forEach(function (b) { b.addEventListener("change", update); });
    if (all) {
      all.disabled = boxes.length === 0;
      all.addEventListener("change", function () {
        boxes.forEach(function (b) { b.checked = all.checked; });
        update();
      });
    }
    update();
  }
})();
