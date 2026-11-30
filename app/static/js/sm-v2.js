/* Sparksmetrics v2 pages (home, CRO, analytics): inline YouTube, sticky CTA, section + FAQ events. */
(function () {
  var page = window.SM_V2_PAGE || "page";
  function ga(name, data) {
    try { if (window.SmAnalytics) window.SmAnalytics.push(name, Object.assign({ page_type: page }, data || {})); } catch (e) {}
  }

  // YouTube cards: thumbnail until clicked, then play inline
  document.querySelectorAll("[data-yt]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (btn.querySelector("iframe")) return;
      var id = btn.getAttribute("data-yt");
      var f = document.createElement("iframe");
      f.src = "https://www.youtube-nocookie.com/embed/" + id + "?autoplay=1&rel=0&modestbranding=1&playsinline=1";
      f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
      f.allowFullscreen = true;
      f.title = btn.getAttribute("aria-label") || "YouTube video";
      btn.appendChild(f);
      var play = btn.querySelector(".fr-yt-play"); if (play) play.remove();
      ga("video_start", { video_provider: "youtube", video_id: id });
    });
  });

  document.querySelectorAll(".fr-faq details").forEach(function (d) {
    d.addEventListener("toggle", function () {
      if (d.open) ga("faq_open", { click_text: ((d.querySelector("summary") || d).firstChild.textContent || "").trim().slice(0, 120) });
    });
  });

  if (!("IntersectionObserver" in window)) return;

  var seen = {};
  var io = new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      var id = en.target.getAttribute("data-section");
      if (en.isIntersecting && !seen[id]) { seen[id] = true; ga("section_view", { section_id: id }); }
    });
  }, { threshold: 0.4 });
  document.querySelectorAll("[data-section]").forEach(function (el) { io.observe(el); });

  // Sticky CTA: on once the hero button has scrolled away, off while the final CTA is on screen
  var bar = document.getElementById("fr-sticky");
  var heroCta = document.querySelector(".fr-hero-cta");
  var finalCta = document.querySelector(".fr-final");
  if (!bar) return;
  var heroGone = false, finalOn = false, shownOnce = false;
  function update() {
    var on = heroGone && !finalOn;
    bar.classList.toggle("is-on", on);
    bar.setAttribute("aria-hidden", on ? "false" : "true");
    document.body.classList.toggle("fr-sticky-on", on);
    if (on && !shownOnce) { shownOnce = true; ga("sticky_cta_view"); }
  }
  if (heroCta) {
    new IntersectionObserver(function (es) {
      heroGone = !es[0].isIntersecting && es[0].boundingClientRect.top < 0;
      update();
    }).observe(heroCta);
  } else {
    // Pages without a hero button: show the pill once the visitor has scrolled a bit
    window.addEventListener("scroll", function () { var g = window.scrollY > 600; if (g !== heroGone) { heroGone = g; update(); } }, { passive: true });
  }
  if (finalCta) {
    new IntersectionObserver(function (es) { finalOn = es[0].isIntersecting; update(); }, { threshold: 0.05 }).observe(finalCta);
  }
})();
