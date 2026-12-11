(function () {
  var root = document.documentElement;
  var btn = document.getElementById('themebtn');
  function paint() { if (btn) btn.textContent = root.dataset.theme === 'dark' ? 'Light' : 'Dark'; }
  paint();
  if (btn) btn.addEventListener('click', function () {
    root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('zs-theme', root.dataset.theme); } catch (e) {}
    paint();
  });

  // info (i) popovers
  var box = null, owner = null;
  function close() { if (box) { box.remove(); box = null; owner = null; } }
  function open(el) {
    close();
    box = document.createElement('div');
    box.className = 'tipbox';
    box.setAttribute('role', 'tooltip');
    box.textContent = el.getAttribute('data-tip');
    document.body.appendChild(box);
    owner = el;
    var r = el.getBoundingClientRect(), bw = box.offsetWidth, bh = box.offsetHeight;
    var left = Math.min(Math.max(8, r.left + r.width / 2 - bw / 2), window.innerWidth - bw - 8);
    var top = r.bottom + 8;
    if (top + bh > window.innerHeight - 8) top = Math.max(8, r.top - bh - 8);
    box.style.left = left + 'px';
    box.style.top = top + 'px';
  }
  document.addEventListener('click', function (e) {
    var el = e.target.closest ? e.target.closest('.info') : null;
    if (el) { e.preventDefault(); e.stopPropagation(); if (owner === el) close(); else open(el); }
    else if (!(box && box.contains(e.target))) close();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') close();
    if ((e.key === 'Enter' || e.key === ' ') && e.target.classList && e.target.classList.contains('info')) { e.preventDefault(); e.target.click(); }
  });
  window.addEventListener('scroll', close, true);
  window.addEventListener('resize', close);

  // settings: show only the fields of the chosen backend
  var be = document.getElementById('backend-select');
  if (be) {
    var sync = function () {
      var v = be.value;
      var a = document.getElementById('smtp-box'), b = document.getElementById('outlook-box'), g = document.getElementById('graph-box');
      if (a) a.hidden = v !== 'smtp';
      if (b) b.hidden = v !== 'outlook';
      if (g) g.hidden = v !== 'graph';
    };
    be.addEventListener('change', sync); sync();
  }

  // customer form: own-schedule fields only for "Own daily schedule"
  var sm = document.querySelectorAll('input[name=sched_mode]');
  if (sm.length) {
    var ss = function () {
      var v = document.querySelector('input[name=sched_mode]:checked').value;
      document.querySelectorAll('[data-sched]').forEach(function (e) { e.hidden = e.getAttribute('data-sched') !== v; });
    };
    sm.forEach(function (r) { r.addEventListener('change', ss); }); ss();
  }

  // schedule: show only the fields of the chosen mode
  var kinds = document.querySelectorAll('input[name=schedule_kind]');
  if (kinds.length) {
    var ks = function () {
      var v = document.querySelector('input[name=schedule_kind]:checked').value;
      document.querySelectorAll('[data-kind]').forEach(function (e) { e.hidden = e.getAttribute('data-kind') !== v; });
    };
    kinds.forEach(function (r) { r.addEventListener('change', ks); }); ks();
  }
})();
