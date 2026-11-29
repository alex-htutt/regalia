/* Desktop-only chrome, injected into both the splash and the dashboard. */
(() => {
  function mount() {
    if (document.getElementById('regalia-window-bar') || !window.pywebview?.api?.window_action) return;
    const style = document.createElement('style');
    style.textContent = `
      html.regalia-desktop body { box-sizing: border-box; padding-top: 32px; }
      html.regalia-desktop header#dashboard { top: 32px; }
      html.regalia-desktop .sidebar { top: calc(var(--header-height, 64px) + 32px); height: calc(100vh - var(--header-height, 64px) - 32px); }
      #regalia-window-bar { position: fixed; inset: 0 0 auto; height: 32px; z-index: 2147483600; display: flex; align-items: stretch; background: var(--bg); color: var(--muted); border-bottom: 1px solid var(--border); font: 11px var(--font-sans, 'Segoe UI', sans-serif); user-select: none; }
      .regalia-window-drag { flex: 1; min-width: 0; display: flex; align-items: center; padding-left: 14px; cursor: default; }
      .regalia-window-buttons { display: flex; flex: 0 0 auto; }
      .regalia-window-button { display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 32px; border: 0; border-radius: 0; padding: 0; background: transparent; color: inherit; cursor: pointer; }
      .regalia-window-button:hover { background: var(--elevated, var(--surface)); color: var(--text); }
      .regalia-window-button:focus-visible { outline: 2px solid var(--amber-fg, currentColor); outline-offset: -4px; }
      .regalia-window-button svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.25; stroke-linecap: round; stroke-linejoin: round; }
      .regalia-window-resize { position: fixed; z-index: 2147483601; }
      .regalia-window-resize[data-edge="n"] { top: 0; left: 6px; right: 6px; height: 4px; cursor: ns-resize; }
      .regalia-window-resize[data-edge="s"] { bottom: 0; left: 6px; right: 6px; height: 4px; cursor: ns-resize; }
      .regalia-window-resize[data-edge="w"] { top: 6px; bottom: 6px; left: 0; width: 4px; cursor: ew-resize; }
      .regalia-window-resize[data-edge="e"] { top: 6px; bottom: 6px; right: 0; width: 4px; cursor: ew-resize; }
      .regalia-window-resize[data-edge="nw"], .regalia-window-resize[data-edge="se"] { width: 6px; height: 6px; cursor: nwse-resize; }
      .regalia-window-resize[data-edge="ne"], .regalia-window-resize[data-edge="sw"] { width: 6px; height: 6px; cursor: nesw-resize; }
      .regalia-window-resize[data-edge="nw"] { top: 0; left: 0; }
      .regalia-window-resize[data-edge="ne"] { top: 0; right: 0; }
      .regalia-window-resize[data-edge="sw"] { bottom: 0; left: 0; }
      .regalia-window-resize[data-edge="se"] { bottom: 0; right: 0; }
      html.regalia-window-maximized .regalia-window-resize { display: none; }
    `;
    document.head.appendChild(style);
    document.documentElement.classList.add('regalia-desktop');
    const bar = document.createElement('div'); bar.id = 'regalia-window-bar';
    const drag = document.createElement('div'); drag.className = 'regalia-window-drag'; drag.textContent = 'Regalia';
    const controls = document.createElement('div'); controls.className = 'regalia-window-buttons';
    controls.setAttribute('role', 'toolbar'); controls.setAttribute('aria-label', 'Window controls');
    const paths = {
      minimize: 'M4 8h8', maximize: 'M3 6V3h3m4 0h3v3m0 4v3h-3m-4 0H3v-3',
      restore: 'M6 3h7v7M3 6h7v7H3z', close: 'm4 4 8 8m0-8-8 8',
    };
    const buttons = {};
    for (const [action, label] of [['minimize', 'Minimize'], ['toggle_maximize', 'Maximize'], ['close', 'Close']]) {
      const button = document.createElement('button'); button.type = 'button'; button.className = 'regalia-window-button';
      button.dataset.windowAction = action; button.title = label; button.setAttribute('aria-label', label);
      button.innerHTML = `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="${paths[action === 'toggle_maximize' ? 'maximize' : action]}"/></svg>`;
      button.addEventListener('click', () => act(action));
      buttons[action] = button; controls.appendChild(button);
    }
    function act(action) {
      Promise.resolve(window.pywebview.api.window_action(action)).then(window.__regaliaWindowState)
        .catch(error => console.warn('Regalia window action failed:', error));
    }
    window.__regaliaWindowState = state => {
      if (!state) return;
      const maximized = Boolean(state.maximized), button = buttons.toggle_maximize;
      document.documentElement.classList.toggle('regalia-window-maximized', maximized);
      button.title = maximized ? 'Restore' : 'Maximize'; button.setAttribute('aria-label', button.title);
      button.querySelector('path').setAttribute('d', paths[maximized ? 'restore' : 'maximize']);
    };
    drag.addEventListener('mousedown', event => {
      if (event.button === 0 && event.detail < 2) { event.preventDefault(); window.pywebview.api.begin_window_drag(); }
    });
    drag.addEventListener('dblclick', () => act('toggle_maximize'));
    bar.append(drag, controls); document.body.prepend(bar);
    for (const edge of ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw']) {
      const grip = document.createElement('div'); grip.className = 'regalia-window-resize'; grip.dataset.edge = edge;
      grip.setAttribute('aria-hidden', 'true');
      grip.addEventListener('mousedown', event => {
        if (event.button === 0) { event.preventDefault(); window.pywebview.api.begin_window_resize(edge); }
      });
      document.body.appendChild(grip);
    }
    Promise.resolve(window.pywebview.api.window_state()).then(window.__regaliaWindowState);
  }
  mount();
  window.addEventListener('pywebviewready', mount, { once: true });
})();
