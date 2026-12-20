(function () {
  "use strict";

  var root = document.getElementById("hmApp");
  if (!root) return;
  var dataUrl = root.getAttribute("data-api-url");
  if (!dataUrl) return;

  var activeCategory = "ALL";
  var activeBdayTab = "today";
  var lastPayload = null;
  var lastFetchedAt = 0;

  var alertsEl = document.getElementById("hmAlerts");
  var notifCountEl = document.getElementById("hmNotifCount");
  var notifTabsEl = document.getElementById("hmNotifTabs");
  var notifBodyEl = document.getElementById("hmNotifBody");
  var bdayCountEl = document.getElementById("hmBdayCount");
  var bdayTabsEl = document.getElementById("hmBdayTabs");
  var bdayBodyEl = document.getElementById("hmBdayBody");
  var noticesSectionEl = document.getElementById("hmNoticesSection");
  var noticesGridEl = document.getElementById("hmNoticesGrid");
  var refreshBtns = document.querySelectorAll(".js-hm-refresh");

  var modal = document.getElementById("hmNotifModal");
  var mTitle = document.getElementById("hmNotifModalTitle");
  var mMeta = document.getElementById("hmNotifModalMeta");
  var mBody = document.getElementById("hmNotifModalBody");
  var mPdf = document.getElementById("hmNotifModalPdf");
  var mLink = document.getElementById("hmNotifModalLink");

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function closeModal() { modal.classList.remove("is-open"); }
  document.getElementById("hmNotifModalClose").addEventListener("click", closeModal);
  document.getElementById("hmNotifModalCloseBtn").addEventListener("click", closeModal);
  modal.addEventListener("click", function (ev) { if (ev.target === modal) closeModal(); });
  document.addEventListener("keydown", function (ev) { if (ev.key === "Escape") closeModal(); });

  function openDetail(item) {
    mTitle.textContent = item.title || "Notification";
    mMeta.textContent = (item.category_display || "") + (item.date_display ? " \u00b7 " + item.date_display : "");
    mBody.textContent = item.body || item.summary || "";
    if (item.pdf_url) {
      mPdf.href = item.pdf_url;
      mPdf.classList.remove("is-hidden");
    } else {
      mPdf.classList.add("is-hidden");
    }
    if (item.external_url) {
      mLink.href = item.external_url;
      mLink.classList.remove("is-hidden");
    } else {
      mLink.classList.add("is-hidden");
    }
    modal.classList.add("is-open");
  }

  function renderAlerts(payload) {
    alertsEl.innerHTML = "";
    if (payload.urgent_notification) {
      var u = payload.urgent_notification;
      var box = el("div", "hm-alert hm-alert-urgent hm-fade-in");
      var left = el("div");
      left.appendChild(el("div", "hm-alert-title", (u.category_display || "Urgent") + ": " + (u.title || "")));
      if (u.summary) left.appendChild(el("div", "hm-alert-sub", u.summary));
      box.appendChild(left);
      if (u.pdf_url) {
        var aPdf = el("a", "hm-alert-link", "Download PDF");
        aPdf.href = u.pdf_url; aPdf.target = "_blank"; aPdf.rel = "noopener";
        box.appendChild(aPdf);
      } else if (u.external_url) {
        var aUrl = el("a", "hm-alert-link", "Open Link");
        aUrl.href = u.external_url; aUrl.target = "_blank"; aUrl.rel = "noopener noreferrer";
        box.appendChild(aUrl);
      }
      alertsEl.appendChild(box);
    }
    if (payload.subscription_warning) {
      var sw = payload.subscription_warning;
      var sbox = el("div", "hm-alert hm-alert-warning hm-fade-in");
      sbox.appendChild(el("div", "hm-alert-title", sw.title + (sw.message ? ": " + sw.message : "")));
      if (sw.billing_url) {
        var bill = el("a", "hm-alert-link", "View Billing");
        bill.href = sw.billing_url;
        sbox.appendChild(bill);
      }
      alertsEl.appendChild(sbox);
    }
  }

  function renderNotifications(payload) {
    var items = payload.notifications || [];
    var tabs = payload.category_tabs || [];
    notifCountEl.textContent = items.length + " Active";

    var validCodes = tabs.map(function (t) { return t.code; });
    if (validCodes.indexOf(activeCategory) === -1) activeCategory = "ALL";

    notifTabsEl.innerHTML = "";
    if (tabs.length > 2) {
      notifTabsEl.classList.remove("is-hidden");
      tabs.forEach(function (t) {
        var btn = el("button", "hm-chip" + (t.code === activeCategory ? " is-active" : ""), t.label);
        btn.type = "button";
        btn.addEventListener("click", function () {
          activeCategory = t.code;
          renderNotifications(lastPayload);
        });
        notifTabsEl.appendChild(btn);
      });
    } else {
      notifTabsEl.classList.add("is-hidden");
    }

    notifBodyEl.innerHTML = "";
    var visible = activeCategory === "ALL"
      ? items
      : items.filter(function (n) { return n.category === activeCategory; });

    if (!visible.length) {
      notifBodyEl.appendChild(el("div", "hm-empty", "No official notifications or circulars published right now."));
      return;
    }

    var list = el("div", "hm-notif-list hm-fade-in");
    visible.forEach(function (note) {
      var cls = "hm-notif-item";
      if (note.priority === "URGENT") cls += " is-urgent";
      else if (note.is_pinned) cls += " is-pinned";
      var card = el("article", cls);

      var top = el("div", "hm-notif-top");
      var badges = el("div", "hm-badge-group");
      badges.appendChild(el("span", "hm-badge hm-cat-" + note.category, note.category_display));
      if (note.priority === "URGENT") badges.appendChild(el("span", "hm-badge hm-prio-URGENT", "Urgent"));
      else if (note.priority === "IMPORTANT") badges.appendChild(el("span", "hm-badge hm-prio-IMPORTANT", "Important"));
      if (note.is_pinned) badges.appendChild(el("span", "hm-badge hm-pin-badge", "Pinned"));
      top.appendChild(badges);
      top.appendChild(el("span", "hm-notif-date", note.date_display || ""));
      card.appendChild(top);

      card.appendChild(el("h3", "hm-notif-title", note.title));
      var preview = note.summary || (note.body ? note.body.slice(0, 160) : "");
      if (preview) card.appendChild(el("p", "hm-notif-summary", preview));

      if (note.body || note.pdf_url || note.external_url) {
        var acts = el("div", "hm-notif-actions");
        if (note.body) {
          var rd = el("button", "hm-act-btn", "Read Details");
          rd.type = "button";
          rd.addEventListener("click", function () { openDetail(note); });
          acts.appendChild(rd);
        }
        if (note.pdf_url) {
          var pdf = el("a", "hm-act-btn hm-act-pdf", "Download PDF");
          pdf.href = note.pdf_url; pdf.target = "_blank"; pdf.rel = "noopener";
          acts.appendChild(pdf);
        }
        if (note.external_url) {
          var lnk = el("a", "hm-act-btn hm-act-link", "Open Link");
          lnk.href = note.external_url; lnk.target = "_blank"; lnk.rel = "noopener noreferrer";
          acts.appendChild(lnk);
        }
        card.appendChild(acts);
      }
      list.appendChild(card);
    });
    notifBodyEl.appendChild(list);
  }

  function renderBirthdays(payload) {
    var bd = payload.birthdays || { today: [], tomorrow: [], upcoming: [], total_week: 0 };
    bdayCountEl.textContent = bd.total_week + " in 7 Days";

    bdayTabsEl.innerHTML = "";
    [
      { key: "today", label: "Today (" + bd.today.length + ")" },
      { key: "tomorrow", label: "Tomorrow (" + bd.tomorrow.length + ")" },
      { key: "upcoming", label: "Upcoming (" + bd.upcoming.length + ")" }
    ].forEach(function (t) {
      var btn = el("button", "hm-chip hm-chip-pink" + (activeBdayTab === t.key ? " is-active" : ""), t.label);
      btn.type = "button";
      btn.addEventListener("click", function () {
        activeBdayTab = t.key;
        renderBirthdays(lastPayload);
      });
      bdayTabsEl.appendChild(btn);
    });

    bdayBodyEl.innerHTML = "";
    var rows = bd[activeBdayTab] || [];
    if (!rows.length) {
      var msg = activeBdayTab === "today"
        ? "No student birthdays today."
        : (activeBdayTab === "tomorrow" ? "No student birthdays tomorrow." : "No other birthdays in the next 7 days.");
      bdayBodyEl.appendChild(el("div", "hm-empty", msg));
      return;
    }

    var list = el("div", "hm-bday-list hm-fade-in");
    rows.forEach(function (st) {
      var row = el("div", "hm-bday-item" + (st.days_away === 0 ? " is-today" : ""));
      var av = el("div", "hm-avatar");
      if (st.photo_url) {
        var img = document.createElement("img");
        img.src = st.photo_url;
        img.alt = st.name || "";
        img.loading = "lazy";
        av.appendChild(img);
      } else {
        av.textContent = st.initials || "S";
      }
      row.appendChild(av);

      var info = el("div", "hm-bday-info");
      info.appendChild(el("div", "hm-bday-name", st.name));
      info.appendChild(el("div", "hm-bday-class", st.class_division));
      row.appendChild(info);

      var right = el("div", "hm-bday-right");
      var dateLabel = st.days_away === 0
        ? "Today \u00b7 " + st.date_display
        : (st.days_away === 1 ? "Tomorrow \u00b7 " + st.date_display : st.date_display);
      right.appendChild(el("span", "hm-bday-date", dateLabel));
      if (st.age_turning) right.appendChild(el("div", "hm-bday-age", "Turns " + st.age_turning));
      row.appendChild(right);

      list.appendChild(row);
    });
    bdayBodyEl.appendChild(list);
  }

  function renderNotices(payload) {
    var items = payload.school_notices || [];
    if (!items.length) {
      noticesSectionEl.classList.add("is-hidden");
      return;
    }
    noticesGridEl.innerHTML = "";
    items.forEach(function (sn) {
      var card = el("div", "hm-notice-mini hm-fade-in");
      card.appendChild(el("h6", "", sn.title));
      card.appendChild(el("p", "", sn.message));
      card.appendChild(el("small", "", sn.category_display + " \u00b7 " + sn.date_display));
      noticesGridEl.appendChild(card);
    });
    noticesSectionEl.classList.remove("is-hidden");
  }

  function setSpinning(spinning) {
    refreshBtns.forEach(function (btn) {
      btn.classList.toggle("is-spinning", spinning);
      btn.disabled = spinning;
    });
  }

  function fetchData(forceRefresh) {
    setSpinning(true);
    var url = forceRefresh ? dataUrl + "?refresh=1" : dataUrl;
    fetch(url, {
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" }
    })
      .then(function (resp) {
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        return resp.json();
      })
      .then(function (payload) {
        lastPayload = payload;
        lastFetchedAt = Date.now();
        renderAlerts(payload);
        renderNotifications(payload);
        renderBirthdays(payload);
        renderNotices(payload);
      })
      .catch(function () {
        if (!lastPayload) {
          notifBodyEl.innerHTML = "";
          notifBodyEl.appendChild(el("div", "hm-empty", "Could not load notifications right now. Click Refresh to try again."));
          bdayBodyEl.innerHTML = "";
          bdayBodyEl.appendChild(el("div", "hm-empty", "Could not load birthdays right now. Click Refresh to try again."));
        }
      })
      .finally(function () { setSpinning(false); });
  }

  refreshBtns.forEach(function (btn) {
    btn.addEventListener("click", function () { fetchData(true); });
  });

  // Load immediately in background on mount
  fetchData(false);

  // Silent background refresh when user switches back after 2+ minutes
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && Date.now() - lastFetchedAt > 120000) {
      fetchData(false);
    }
  });
})();
