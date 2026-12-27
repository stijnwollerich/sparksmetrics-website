/* Sparksmetrics booking widget (replaces Calendly).
 *
 * Inline:  <div data-sm-booking data-type="strategy|walkthrough" data-source="apply"
 *               data-name="" data-email="" data-website=""></div>   (auto-mounted)
 * Script:  SmBooking.mount(el, { type, source, name, email, website, formId, formName, leadType,
 *                                 rescheduleToken, onBooked })
 * Modal:   SmBooking.open({ ...same options })
 *
 * Talks to /api/booking/slots and /api/booking/book (or /api/booking/<token>/reschedule).
 * On a booking it fires SmAnalytics.scheduleBooked (GA4 "schedule", Meta Schedule) and a
 * "sm-booking:booked" DOM event on the container.
 */
(function (global) {
  "use strict";

  var DOW = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
  var userTz = (function () {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Amsterdam"; } catch (e) { return "Europe/Amsterdam"; }
  })();

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  var userLocale = (navigator.languages && navigator.languages[0]) || navigator.language || "en-US";
  function fmt(d, o) {
    // Dates in English words (the site is English); clock times in the visitor's own format (24h or AM/PM).
    var isTime = o && o.hour && !o.month;
    try { return d.toLocaleString(isTime ? userLocale : "en-US", Object.assign({ timeZone: userTz }, o)); } catch (e) { return d.toString(); }
  }
  function localDayKey(d) {
    // YYYY-MM-DD in the visitor's time zone
    var p = {};
    try {
      new Intl.DateTimeFormat("en-CA", { timeZone: userTz, year: "numeric", month: "2-digit", day: "2-digit" })
        .formatToParts(d).forEach(function (x) { p[x.type] = x.value; });
      return p.year + "-" + p.month + "-" + p.day;
    } catch (e) {
      return d.toISOString().slice(0, 10);
    }
  }
  function uuid() {
    return global.crypto && crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2);
  }
  function track(name, data) {
    try { if (global.SmAnalytics && global.SmAnalytics[name]) global.SmAnalytics[name](data); } catch (e) {}
  }

  function readDataset(host) {
    var d = host.dataset || {};
    var o = {};
    ["type", "source", "name", "email", "website", "formId", "formName", "leadType", "rescheduleToken"].forEach(function (k) {
      if (d[k]) o[k] = d[k];
    });
    return o;
  }

  function mount(host, options) {
    if (!host || host.__smBooking) return host && host.__smBooking;
    var opts = Object.assign(
      { type: "call", source: global.location ? global.location.pathname : "", name: "", email: "", website: "" },
      readDataset(host),
      options || {}
    );
    opts.formId = opts.formId || global.smScheduleFormId || "sm-booking";
    opts.formName = opts.formName || global.smScheduleFormName || "Booking";
    opts.leadType = opts.leadType || global.smScheduleLeadType || "booking";

    var state = { data: null, byDay: {}, month: null, day: null, slot: null };
    host.classList.add("smb");
    if (opts.flat || host.hasAttribute("data-flat")) host.classList.add("smb-flat");
    host.innerHTML = "";

    var head = el("div", "smb-head");
    var body = el("div", "smb-body");
    host.appendChild(head);
    host.appendChild(body);

    function renderHead() {
      head.innerHTML = "";
      var t = el("p", "smb-title", (state.data && state.data.title) || "Book a call");
      var meta = el("p", "smb-meta");
      meta.innerHTML =
        '<span class="smb-ico" aria-hidden="true">&#9719;</span> ' + ((state.data && state.data.duration) || 30) + " min" +
        ' <span class="smb-dot">&middot;</span> <span class="smb-ico" aria-hidden="true">&#9654;</span> Google Meet' +
        ' <span class="smb-dot">&middot;</span> Free';
      head.appendChild(t);
      head.appendChild(meta);
    }

    function loading() {
      body.innerHTML = "";
      var l = el("div", "smb-loading");
      l.appendChild(el("span", "smb-spinner"));
      l.appendChild(el("span", null, "Loading open times…"));
      body.appendChild(l);
    }

    function errorBox(msg, retry) {
      body.innerHTML = "";
      var b = el("div", "smb-error");
      b.appendChild(el("p", null, msg));
      if (retry) {
        var btn = el("button", "smb-btn smb-btn-ghost", "Try again");
        btn.type = "button";
        btn.onclick = retry;
        b.appendChild(btn);
      }
      var mail = el("p", "smb-small");
      mail.innerHTML = 'Or email <a href="mailto:stijn@sparksmetrics.com">stijn@sparksmetrics.com</a> and I\'ll find a time with you.';
      b.appendChild(mail);
      body.appendChild(b);
    }

    function load() {
      loading();
      fetch("/api/booking/slots?type=" + encodeURIComponent(opts.type), { headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data || data.error) throw new Error((data && data.error) || "Could not load times.");
          state.data = data;
          state.byDay = {};
          Object.keys(data.days || {}).forEach(function (k) {
            data.days[k].forEach(function (iso) {
              var d = new Date(iso);
              var key = localDayKey(d);
              (state.byDay[key] = state.byDay[key] || []).push(d);
            });
          });
          var keys = Object.keys(state.byDay).sort();
          if (keys.length) {
            var first = keys[0].split("-");
            state.month = new Date(Number(first[0]), Number(first[1]) - 1, 1);
            state.day = keys[0];
          } else {
            var now = new Date();
            state.month = new Date(now.getFullYear(), now.getMonth(), 1);
          }
          renderHead();
          renderPicker();
          track("scheduleOpen", { form_id: opts.formId, form_name: opts.formName, lead_type: opts.leadType, schedule_action: "view" });
        })
        .catch(function (e) { errorBox(e.message || "Could not load times.", load); });
    }

    function renderPicker() {
      body.innerHTML = "";
      var keys = Object.keys(state.byDay).sort();
      if (!keys.length) {
        errorBox("No open times in the next few weeks.", null);
        return;
      }
      var wrap = el("div", "smb-pick");
      var cal = el("div", "smb-cal");
      var times = el("div", "smb-times");
      wrap.appendChild(cal);
      wrap.appendChild(times);
      body.appendChild(wrap);
      var tzNote = el("p", "smb-tz", "Times are in your time zone: " + userTz.replace(/_/g, " "));
      body.appendChild(tzNote);

      // Month header
      var mh = el("div", "smb-cal-head");
      var prev = el("button", "smb-nav", "‹");
      var next = el("button", "smb-nav", "›");
      prev.type = next.type = "button";
      prev.setAttribute("aria-label", "Previous month");
      next.setAttribute("aria-label", "Next month");
      var label = el("span", "smb-month", fmt(state.month, { month: "long", year: "numeric", timeZone: undefined }));
      var firstKey = keys[0], lastKey = keys[keys.length - 1];
      var mKey = state.month.getFullYear() + "-" + String(state.month.getMonth() + 1).padStart(2, "0");
      prev.disabled = mKey <= firstKey.slice(0, 7);
      next.disabled = mKey >= lastKey.slice(0, 7);
      prev.onclick = function () { state.month = new Date(state.month.getFullYear(), state.month.getMonth() - 1, 1); renderPicker(); };
      next.onclick = function () { state.month = new Date(state.month.getFullYear(), state.month.getMonth() + 1, 1); renderPicker(); };
      mh.appendChild(prev);
      mh.appendChild(label);
      mh.appendChild(next);
      cal.appendChild(mh);

      var grid = el("div", "smb-grid");
      DOW.forEach(function (d) { grid.appendChild(el("span", "smb-dow", d)); });
      var y = state.month.getFullYear(), m = state.month.getMonth();
      var offset = (new Date(y, m, 1).getDay() + 6) % 7;
      for (var i = 0; i < offset; i++) grid.appendChild(el("span", "smb-blank"));
      var daysInMonth = new Date(y, m + 1, 0).getDate();
      for (var d = 1; d <= daysInMonth; d++) {
        var key = y + "-" + String(m + 1).padStart(2, "0") + "-" + String(d).padStart(2, "0");
        var b = el("button", "smb-day", String(d));
        b.type = "button";
        if (state.byDay[key]) {
          b.classList.add("is-open");
          if (key === state.day) b.classList.add("is-on");
          (function (k) { b.onclick = function () { state.day = k; renderPicker(); }; })(key);
        } else {
          b.disabled = true;
        }
        grid.appendChild(b);
      }
      cal.appendChild(grid);

      // Times for the chosen day
      var slots = state.byDay[state.day] || [];
      var dayDate = slots[0] || null;
      times.appendChild(el("p", "smb-times-head", dayDate ? fmt(dayDate, { weekday: "long", month: "long", day: "numeric" }) : "Pick a day"));
      var list = el("div", "smb-times-list");
      slots.forEach(function (s) {
        var t = el("button", "smb-time", fmt(s, { hour: "numeric", minute: "2-digit" }));
        t.type = "button";
        t.onclick = function () {
          state.slot = s;
          track("scheduleOpen", { form_id: opts.formId, form_name: opts.formName, lead_type: opts.leadType, schedule_action: "time_selected" });
          renderConfirm();
        };
        list.appendChild(t);
      });
      times.appendChild(list);
    }

    function renderConfirm() {
      body.innerHTML = "";
      var box = el("div", "smb-confirm");
      var back = el("button", "smb-back", "← Other time");
      back.type = "button";
      back.onclick = renderPicker;
      box.appendChild(back);
      var when = el("p", "smb-when");
      when.innerHTML = "<b>" + fmt(state.slot, { weekday: "long", month: "long", day: "numeric" }) + "</b>, " +
        fmt(state.slot, { hour: "numeric", minute: "2-digit" }) + " (" + userTz.replace(/_/g, " ") + ")";
      box.appendChild(when);

      var form = el("form", "smb-form");
      form.noValidate = true;
      var reschedule = !!opts.rescheduleToken;
      function field(id, label, type, value, required, textarea) {
        var w = el("label", "smb-field");
        w.appendChild(el("span", null, label + (required ? "" : "")));
        var input = el(textarea ? "textarea" : "input");
        if (!textarea) input.type = type;
        input.name = id;
        input.value = value || "";
        if (textarea) input.rows = 3;
        w.appendChild(input);
        form.appendChild(w);
        return input;
      }
      var nameI, emailI, siteI, noteI;
      if (!reschedule) {
        nameI = field("name", "Your name", "text", opts.name, true);
        nameI.autocomplete = "name";
        emailI = field("email", "Email", "email", opts.email, true);
        emailI.autocomplete = "email";
        if (!opts.website) {
          siteI = field("website", "Your store (optional)", "text", "", false);
          siteI.inputMode = "url";
          siteI.placeholder = "yourstore.com";
        }
        noteI = field("note", (state.data && state.data.question) || "Anything that will help me prepare? (optional)", "text", "", false, true);
      }
      var err = el("p", "smb-err");
      err.hidden = true;
      form.appendChild(err);
      var submit = el("button", "smb-btn", reschedule ? "Move my call to this time" : "Confirm my free call");
      submit.type = "submit";
      form.appendChild(submit);
      if (!reschedule) form.appendChild(el("p", "smb-small", "You'll get a calendar invite with the Google Meet link right away."));
      box.appendChild(form);
      body.appendChild(box);
      bringIntoView();
      if (nameI && !nameI.value) nameI.focus({ preventScroll: true });

      form.onsubmit = function (e) {
        e.preventDefault();
        err.hidden = true;
        var payload = { type: opts.type, start: state.slot.toISOString(), source: opts.source, page: global.location.href, event_id: uuid(), tz: userTz };
        if (!reschedule) {
          payload.name = nameI.value.trim();
          payload.email = emailI.value.trim();
          payload.website = siteI ? siteI.value.trim() : opts.website;
          payload.note = noteI.value.trim();
          if (!payload.name) { err.textContent = "Please add your name."; err.hidden = false; return; }
          if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(payload.email)) { err.textContent = "Please add a valid email."; err.hidden = false; return; }
        }
        submit.disabled = true;
        submit.textContent = reschedule ? "Moving…" : "Booking…";
        var url = reschedule ? "/api/booking/" + encodeURIComponent(opts.rescheduleToken) + "/reschedule" : "/api/booking/book";
        fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (!res.success) throw new Error(res.error || "Something went wrong. Please try again.");
            if (!reschedule) {
              track("scheduleBooked", { form_id: opts.formId, form_name: opts.formName, lead_type: opts.leadType, event_id: payload.event_id });
            }
            renderDone(res, payload, reschedule);
            try { host.dispatchEvent(new CustomEvent("sm-booking:booked", { bubbles: true, detail: res })); } catch (e2) {}
            if (typeof opts.onBooked === "function") opts.onBooked(res);
          })
          .catch(function (ex) {
            err.textContent = ex.message;
            err.hidden = false;
            submit.disabled = false;
            submit.textContent = reschedule ? "Move my call to this time" : "Confirm my free call";
            if (/isn't available|just took/.test(ex.message)) load();
          });
      };
    }

    function renderDone(res, payload, reschedule) {
      head.innerHTML = "";
      body.innerHTML = "";
      var d = el("div", "smb-done");
      d.appendChild(el("div", "smb-check", "✓"));
      d.appendChild(el("p", "smb-title", reschedule ? "Your call is moved" : "You're booked!"));
      var when = el("p", "smb-when");
      when.innerHTML = "<b>" + fmt(state.slot, { weekday: "long", month: "long", day: "numeric" }) + "</b>, " +
        fmt(state.slot, { hour: "numeric", minute: "2-digit" }) + " (" + userTz.replace(/_/g, " ") + ")";
      d.appendChild(when);
      d.appendChild(el("p", "smb-small",
        reschedule ? "An updated calendar invite is on its way." :
        "A calendar invite with the Google Meet link is on its way to " + payload.email + "."));
      if (res.manage_url) {
        var a = el("a", "smb-link", "Need to reschedule or cancel?");
        a.href = res.manage_url;
        d.appendChild(a);
      }
      body.appendChild(d);
      bringIntoView();
    }

    // After a step change the widget can be scrolled away (long time lists on phones): show its top.
    function bringIntoView() {
      try {
        var r = host.getBoundingClientRect();
        if (r.top < 0 || r.top > window.innerHeight * 0.6) host.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (e) {}
    }

    renderHead();
    load();
    var api = { reload: load, options: opts };
    host.__smBooking = api;
    return api;
  }

  // The modal shell alone (overlay, panel, close button): pages that need a step before the calendar fill `host` themselves.
  function shell() {
    var overlay = el("div", "smb-modal");
    var panel = el("div", "smb-modal-panel");
    var close = el("button", "smb-modal-close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    var host = el("div");
    panel.appendChild(close);
    panel.appendChild(host);
    overlay.appendChild(panel);
    document.body.appendChild(overlay);
    document.documentElement.classList.add("smb-lock");
    function shut() {
      overlay.remove();
      document.documentElement.classList.remove("smb-lock");
      document.removeEventListener("keydown", onKey);
    }
    function onKey(e) { if (e.key === "Escape") shut(); }
    close.onclick = shut;
    overlay.addEventListener("click", function (e) { if (e.target === overlay) shut(); });
    document.addEventListener("keydown", onKey);
    return { close: shut, host: host, panel: panel };
  }

  function open(options) {
    var sh = shell();
    mount(sh.host, options);
    return { close: sh.close };
  }

  // Swap a (former Calendly) iframe for the widget, in place. Safe to call more than once.
  function replaceIframe(iframe, options) {
    if (!iframe) return null;
    var holder = iframe.__smBookingHolder;
    if (!holder) {
      holder = document.createElement("div");
      holder.className = "smb-holder";
      iframe.parentNode.insertBefore(holder, iframe);
      iframe.style.display = "none";
      iframe.__smBookingHolder = holder;
    }
    return mount(holder, Object.assign({ flat: true }, options || {}));
  }

  function autoMount() {
    document.querySelectorAll("[data-sm-booking]").forEach(function (n) {
      if (n.getAttribute("data-sm-booking") !== "manual") mount(n);
    });
  }

  global.SmBooking = { mount: mount, open: open, shell: shell, replaceIframe: replaceIframe };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", autoMount);
  else autoMount();
})(window);
