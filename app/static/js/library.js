/* Free Library login forms ([data-library-form]): POST /library/request-link, then "check your inbox". */
(function () {
  function done(form, email, link) {
    var box = document.createElement('div');
    box.className = 'vp-done';
    box.setAttribute('role', 'status');
    box.innerHTML = '<strong>Check your inbox</strong>We sent a login link to <b></b>. Click it and you’re in (on this device, for a year). Nothing there in a minute? Check spam.';
    box.querySelector('b').textContent = email;
    if (link) { var a = document.createElement('a'); a.href = link; a.textContent = ' Local test: open the link'; box.appendChild(a); }
    form.replaceWith(box);
  }
  document.querySelectorAll('[data-library-form]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var err = form.querySelector('.vp-form-error');
      var btn = form.querySelector('button');
      var fd = new FormData(form);
      var body = {
        fname: fd.get('fname'), email: fd.get('email'), company: fd.get('company'),
        next: form.getAttribute('data-next') || location.pathname,
        src: form.getAttribute('data-src') || '',
        form_page_url: location.href
      };
      if (err) err.textContent = '';
      btn.disabled = true;
      fetch('/library/request-link', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
        .then(function (r) { return r.json().catch(function () { return { success: false }; }); })
        .then(function (j) {
          if (!j.success) { btn.disabled = false; if (err) err.textContent = j.error || 'Something went wrong. Please try again.'; return; }
          if (window.gtag) gtag('event', 'generate_lead', { form_id: 'library-login', lead_source: body.src || 'library' });
          done(form, body.email, j.link);
        })
        .catch(function () { btn.disabled = false; if (err) err.textContent = 'Network error. Please try again.'; });
    });
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-copy]');
    if (!b) return;
    var pre = b.parentNode.querySelector('pre');
    if (!pre || !navigator.clipboard) return;
    navigator.clipboard.writeText(pre.textContent).then(function () { var t = b.textContent; b.textContent = 'Copied'; setTimeout(function () { b.textContent = t; }, 1500); });
  });
})();
