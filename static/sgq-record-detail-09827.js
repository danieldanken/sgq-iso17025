/* SGQIA v0.9.8.27 — navegação progressiva da ficha de Registros. */
(function () {
  'use strict';
  function install() {
    const root = document.querySelector('[data-sgqrd]');
    if (!root) return;
    const controls = Array.from(root.querySelectorAll('[data-sgqrd-target]'));
    const panes = Array.from(root.querySelectorAll('[data-sgqrd-pane]'));
    if (!controls.length || !panes.length) return;
    const valid = new Set(panes.map(el => el.getAttribute('data-sgqrd-pane')));
    function findPane(hash) {
      let id;
      try { id = decodeURIComponent((hash || '').replace(/^#/, '')); }
      catch (_) { return 'evidence'; }
      if (valid.has(id)) return id;
      // Supports direct links to anchors inside each panel.
      const node = id ? document.getElementById(id) : null;
      return node && node.closest('[data-sgqrd-pane]') ? node.closest('[data-sgqrd-pane]').getAttribute('data-sgqrd-pane') : 'evidence';
    }
    function activate(name) {
      if (!valid.has(name)) name = 'evidence';
      for (const pane of panes) pane.hidden = pane.getAttribute('data-sgqrd-pane') !== name;
      for (const link of controls) {
        const active = link.getAttribute('data-sgqrd-target') === name;
        if (active) link.setAttribute('aria-current', 'location');
        else link.removeAttribute('aria-current');
      }
    }
    for (const link of controls) link.addEventListener('click', function (event) {
      const name = link.getAttribute('data-sgqrd-target');
      if (!valid.has(name)) return;
      event.preventDefault();
      if (location.hash !== '#' + name) history.pushState(null, '', '#' + name);
      activate(name);
      root.querySelector('.sgqrd-actions').scrollIntoView({block:'start'});
    });
    for (const jump of root.querySelectorAll('[data-sgqrd-jump]')) jump.addEventListener('click', function (event) {
      const name = jump.getAttribute('data-sgqrd-jump');
      if (!valid.has(name)) return;
      event.preventDefault();
      if (location.hash !== '#' + name) history.pushState(null,'','#' + name);
      activate(name);
      document.getElementById(name).scrollIntoView({block:'start'});
    });
    window.addEventListener('hashchange', () => activate(findPane(location.hash)));
    window.addEventListener('popstate', () => activate(findPane(location.hash)));
    // Progressive enhancement: without JavaScript all panels and their forms remain visible.
    root.classList.add('sgqrd-enhanced');
    activate(findPane(location.hash));
    if (location.hash && valid.has(findPane(location.hash))) {
      const initial = document.getElementById(location.hash.slice(1));
      if (initial) initial.scrollIntoView({block:'start'});
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
  else install();
})();
