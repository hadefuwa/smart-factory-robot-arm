/* Smart Factory 2 – shared top bar (every page).
 * Theme toggle (same 'sf-template-theme' key as app-shell.js) and three live badges:
 * line state (OEE logger), backend reachability, last successful refresh.
 * Fires a 'sf2-theme' event on window when the theme changes.
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const LABEL = { running: 'Running', idle: 'Idle', fault: 'Fault', stopped: 'Stopped', offline: 'Offline' };
  const DOT = { running: 'ok', idle: 'warn', fault: 'bad' };

  function icon() {
    const el = $('sf2ThemeIcon');
    if (el) el.textContent = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light_mode' : 'dark_mode';
  }
  // Put the tabs on their own row (.sf2-wrap) when they don't all fit beside the logo and
  // badges. Measured from the tabs' own widths, so it works for any window size or tab count.
  function fitNav() {
    const bar = document.querySelector('.sf2-topbar');
    const nav = bar && bar.querySelector('.sf2-nav');
    if (!nav) return;
    const brand = bar.querySelector('.sf2-brand');
    const right = bar.querySelector('.sf2-right');
    const cs = getComputedStyle(bar);
    const gap = parseFloat(cs.columnGap) || 0;
    const tabGap = parseFloat(getComputedStyle(nav).columnGap) || 0;
    const tabs = Array.from(nav.children);
    const need = tabs.reduce((w, a) => w + a.offsetWidth, 0) + tabGap * Math.max(0, tabs.length - 1);
    const avail = bar.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight)
      - (brand ? brand.offsetWidth + gap : 0) - (right ? right.offsetWidth + gap : 0);
    bar.classList.toggle('sf2-wrap', need > avail + 1);
  }

  function init() {
    // app-shell.js reveals the staged page sections (.sf-stage-*) only when it finds the old
    // sidebar, which these pages no longer have – so reveal them here.
    document.body.classList.add('sf-stage-1-ready', 'sf-stage-2-ready', 'sf-stage-3-ready');
    fitNav();
    window.addEventListener('resize', fitNav);
    window.addEventListener('load', fitNav);                       // after web fonts / icons load
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitNav);
    const barEl = document.querySelector('.sf2-topbar');
    if (barEl && window.ResizeObserver) new ResizeObserver(fitNav).observe(barEl);
    icon();
    const btn = $('sf2ThemeBtn');
    if (btn) btn.addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('sf-template-theme', next);
      icon();
      window.dispatchEvent(new CustomEvent('sf2-theme', { detail: next }));
    });
    let fails = 0;
    const poll = async () => {
      if (!document.hidden) {
        try {
          const r = await fetch('/api/oee/summary?period=today', { cache: 'no-store' });
          if (!r.ok) throw new Error(r.status);
          const d = await r.json();
          fails = 0;
          const st = d.current_state || 'offline';
          $('sf2LineText').textContent = LABEL[st] || st;
          $('sf2LineDot').className = `sf2-dot ${DOT[st] || ''}`;
          $('sf2LinkText').textContent = 'Online';
          $('sf2LinkDot').className = 'sf2-dot ok';
          $('sf2Refresh').textContent = new Date().toLocaleTimeString();
        } catch (e) {
          fails += 1;
          if (fails >= 2) {
            $('sf2LinkText').textContent = 'Offline';
            $('sf2LinkDot').className = 'sf2-dot bad';
            $('sf2LineText').textContent = '—';
            $('sf2LineDot').className = 'sf2-dot';
          }
        }
      }
      fitNav();                     // badge text changes its width
      setTimeout(poll, 3000);
    };
    if ($('sf2LineText')) poll();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
