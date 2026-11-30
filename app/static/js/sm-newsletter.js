/* CRO newsletter popup. Shows once a visitor is engaged (half the page read, 35s on the page,
   or leaving on desktop), never twice in a session, not for 14 days after a close, never after a signup. */
(function () {
  var pop = document.getElementById("nl-pop");
  if (!pop) return;
  var form = document.getElementById("nl-form");
  var errEl = document.getElementById("nl-error");
  var KEY_DONE = "sm_nl_done", KEY_CLOSED = "sm_nl_closed", KEY_SEEN = "sm_nl_seen";
  var COOLDOWN = 14 * 24 * 3600 * 1000, MIN_TIME = 12000, TIMER = 35000;
  var start = Date.now(), shown = false;

  function get(store, k) { try { return window[store].getItem(k); } catch (e) { return null; } }
  function set(store, k, v) { try { window[store].setItem(k, v); } catch (e) {} }
  function ga(name, data) {
    try { if (window.SmAnalytics) window.SmAnalytics.push(name, Object.assign({ form_id: "newsletter-form", lead_type: "newsletter" }, data || {})); } catch (e) {}
  }

  function blocked() {
    if (get("localStorage", KEY_DONE)) return true;
    var closed = parseInt(get("localStorage", KEY_CLOSED) || "0", 10);
    if (closed && Date.now() - closed < COOLDOWN) return true;
    if (get("sessionStorage", KEY_SEEN)) return true;
    return false;
  }
  function otherModalOpen() {
    var sched = document.getElementById("schedule-modal");
    if (sched && !sched.classList.contains("hidden")) return true;
    var lead = document.getElementById("lead-modal");
    if (lead && !lead.classList.contains("hidden")) return true;
    return !!document.querySelector(".smb-modal");
  }

  function show(trigger) {
    if (shown || blocked() || otherModalOpen() || Date.now() - start < MIN_TIME) return;
    shown = true;
    set("sessionStorage", KEY_SEEN, "1");
    pop.hidden = false;
    pop.setAttribute("aria-hidden", "false");
    requestAnimationFrame(function () { pop.classList.add("is-on"); });
    document.documentElement.classList.add("nl-lock");
    ga("newsletter_popup_view", { trigger: trigger });
    cleanup();
  }
  function hide(reason) {
    pop.classList.remove("is-on");
    pop.setAttribute("aria-hidden", "true");
    document.documentElement.classList.remove("nl-lock");
    setTimeout(function () { pop.hidden = true; }, 250);
    if (reason === "close") { set("localStorage", KEY_CLOSED, String(Date.now())); ga("newsletter_popup_close"); }
  }

  pop.addEventListener("click", function (e) {
    if (e.target.closest("[data-nl-close]")) hide("close");
    else if (e.target.closest("[data-nl-close-after]")) hide("cta");
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && shown && !pop.hidden) hide("close"); });

  // Triggers
  function onScroll() {
    var h = document.documentElement.scrollHeight - window.innerHeight;
    if (h > 0 && window.scrollY / h >= 0.5) show("scroll");
  }
  function onLeave(e) { if (!e.relatedTarget && e.clientY <= 0) show("exit"); }
  var timer = setTimeout(function () { show("time"); }, TIMER);
  function cleanup() {
    clearTimeout(timer);
    window.removeEventListener("scroll", onScroll);
    document.removeEventListener("mouseout", onLeave);
  }
  if (blocked()) return;
  window.addEventListener("scroll", onScroll, { passive: true });
  if (window.matchMedia("(pointer:fine)").matches) document.addEventListener("mouseout", onLeave);

  // Submit
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var fname = form.fname.value.trim(), email = form.email.value.trim();
    errEl.textContent = "";
    if (!fname) { errEl.textContent = "Please add your first name."; form.fname.focus(); return; }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) { errEl.textContent = "Please enter a valid email."; form.email.focus(); return; }
    var btn = form.querySelector("button[type=submit]");
    btn.disabled = true; btn.textContent = "Signing you up…";
    fetch("/newsletter/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
      body: JSON.stringify({ fname: fname, email: email, company: form.company.value, form_page_url: location.href })
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok || !res.d.success) throw new Error((res.d && res.d.error) || "Something went wrong");
        set("localStorage", KEY_DONE, "1");
        form.hidden = true;
        document.getElementById("nl-done-name").textContent = ", " + fname;
        document.getElementById("nl-done").hidden = false;
        ga("generate_lead", { form_name: "CRO Newsletter (popup)" });
      })
      .catch(function (err) {
        errEl.textContent = err.message || "Something went wrong. Please try again.";
        btn.disabled = false; btn.textContent = "Send me the newsletter";
      });
  });
})();
