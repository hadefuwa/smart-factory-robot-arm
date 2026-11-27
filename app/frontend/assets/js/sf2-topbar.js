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
  function init() {
    // app-shell.js reveals the staged page sections (.sf-stage-*) only when it finds the old
    // sidebar, which these pages no longer have – so reveal them here.
    document.body.classList.add('sf-stage-1-ready', 'sf-stage-2-ready', 'sf-stage-3-ready');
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
      setTimeout(poll, 3000);
    };
    if ($('sf2LineText')) poll();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
