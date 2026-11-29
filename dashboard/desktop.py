"""Run the Regalia dashboard as a native desktop window.

This wraps the EXACT Flask app from app.py in an OS webview (EdgeWebView2 /
Chromium on Windows) instead of a browser tab. Nothing about the web stack
changes, so anything served by Flask — today's task dashboard, and the future
web-search / agent views — renders here identically. The Windows shell adds
minimal custom window controls; external links open in the system browser.

Run:  python desktop.py   (or double-click desktop.bat)
"""

from __future__ import annotations

import multiprocessing

# Frozen builds: a dependency's multiprocessing helper (resource tracker)
# re-runs this binary with `-c ...`. Without this call that child boots a full
# second window, which starts its own helper, and so on. Must run first.
multiprocessing.freeze_support()

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


def _run_frozen_mail_mcp_entrypoint() -> None:
    """Run the bundled mailbox MCP server when this executable is its launcher."""
    if not (getattr(sys, "frozen", False) and sys.argv[1:] == ["--mail-mcp"]):
        return

    # Imported only in MCP mode so a normal desktop launch does not initialize
    # the server or its optional SDK. PyInstaller includes it as a hidden import.
    from mail_mcp import mcp

    mcp.run()
    raise SystemExit(0)


_run_frozen_mail_mcp_entrypoint()


# Dirs user-installed CLIs (claude, codex, gemini) commonly live in. Appended
# only when they exist, as a fallback if the login shell can't be read.
_MAC_FALLBACK_BIN_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
_PATH_MARK = "__REGALIA_PATH__"


def _login_shell_path(timeout: float = 3.0) -> str | None:
    """PATH as the user's login shell sets it, or None if it can't be read."""
    import subprocess

    shell = os.environ.get("SHELL") or "/bin/zsh"
    try:
        out = subprocess.run(
            [shell, "-ilc", f"printf '{_PATH_MARK}%s{_PATH_MARK}' \"$PATH\""],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    parts = out.split(_PATH_MARK)
    return parts[1] if len(parts) >= 3 and parts[1] else None


def _merged_path(current: str, login: str | None, fallbacks: list[str]) -> str:
    """Login-shell entries first, then the current ones, then fallbacks; deduped."""
    seen: dict[str, None] = {}
    for chunk in (login or "", current):
        for entry in chunk.split(os.pathsep):
            if entry:
                seen.setdefault(entry, None)
    for entry in fallbacks:
        seen.setdefault(entry, None)
    return os.pathsep.join(seen)


def _repair_macos_path() -> None:
    """Give a Finder/Dock-launched app the PATH the user's terminal has.

    macOS starts GUI apps with only /usr/bin:/bin:/usr/sbin:/sbin, so the
    account CLI tiers (looked up with shutil.which) can't find claude/codex in
    ~/.local/bin or Homebrew. Windows and Linux launches are left untouched.
    """
    if sys.platform != "darwin":
        return
    fallbacks = [d for d in (os.path.expanduser(p) for p in _MAC_FALLBACK_BIN_DIRS) if os.path.isdir(d)]
    os.environ["PATH"] = _merged_path(os.environ.get("PATH", ""), _login_shell_path(), fallbacks)

try:
    import webview  # pywebview
except ImportError:  # pragma: no cover - guidance path
    raise SystemExit(
        "pywebview isn't installed. Run `pip install -r requirements.txt` "
        "(or `pip install pywebview`) and try again.\n"
        "You can still use the browser version any time with `python app.py`."
    )

# `app` is imported inside _serve(), not here: importing it (Flask, the router,
# every backend module) takes seconds — longer from a onefile exe — and doing it
# up front kept the window from appearing at all until it finished. Now the
# window opens at once on _SPLASH_HTML and switches to the app when it's up.

HOST = "127.0.0.1"
WINDOW_TITLE = "Regalia"

# Injected after the page loads: route external links to the system browser via
# the exposed js_api, keeping in-window navigation for localhost. Future
# web-search results (and the markdown links in twin chat) flow through here.
_INTERCEPT_JS = r"""
document.addEventListener('click', function (e) {
  var a = e.target.closest && e.target.closest('a[href]');
  if (!a) return;
  var href = a.getAttribute('href') || '';
  var external = (/^https?:\/\//i.test(href) && !href.startsWith(location.origin)) || /^regalia-code:\/\//i.test(href);
  if (external && window.pywebview && window.pywebview.api) {
    e.preventDefault();
    window.pywebview.api.open_external(href);
  }
}, true);
"""


# Injected after the page loads: paint the native title bar in the page's own
# colors (--bg for the bar and border, --faint for the caption text) and
# repaint whenever the theme flips, so the window chrome reads as part of the
# app instead of a gray strip above it. The border stays native; the Windows
# caption buttons are drawn by desktop-window.js.
_FRAME_SYNC_JS = r"""
(function () {
  if (window.__regaliaFrame || !(window.pywebview && window.pywebview.api && window.pywebview.api.set_frame)) return;
  window.__regaliaFrame = true;
  var last = '';
  function sync() {
    var css = getComputedStyle(document.documentElement);
    var bg = css.getPropertyValue('--bg').trim() || getComputedStyle(document.body).backgroundColor;
    var fg = css.getPropertyValue('--faint').trim() || getComputedStyle(document.body).color;
    var dark = document.documentElement.dataset.theme !== 'light';
    var key = bg + '|' + fg + '|' + dark;
    if (key === last) return;
    last = key;
    window.pywebview.api.set_frame(bg, fg, dark);
  }
  new MutationObserver(sync).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'style', 'class'] });
  sync();
})();
"""

# DwmSetWindowAttribute ids (Windows 11 22000+ for the colors; dark mode back to Windows 10 20H1).
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36


def _colorref(css: str) -> int | None:
    """'#rrggbb', '#rgb' or 'rgb(r, g, b)' → a Win32 COLORREF (0x00BBGGRR)."""
    value = (css or "").strip().lower()
    rgb = None
    if value.startswith("#"):
        hex_ = value[1:]
        if len(hex_) == 3:
            hex_ = "".join(c * 2 for c in hex_)
        if len(hex_) in (6, 8):
            try:
                rgb = tuple(int(hex_[i:i + 2], 16) for i in (0, 2, 4))
            except ValueError:
                rgb = None
    elif value.startswith("rgb"):
        parts = value[value.find("(") + 1:value.rfind(")")].replace("/", " ").replace(",", " ").split()
        try:
            rgb = tuple(max(0, min(255, round(float(p)))) for p in parts[:3])
        except ValueError:
            rgb = None
    if not rgb or len(rgb) != 3:
        return None
    r, g, b = rgb
    return r | (g << 8) | (b << 16)


def _set_frame_colors(window, bg: str, fg: str, dark: bool) -> None:
    """Paint the native title bar (Windows only; a no-op elsewhere or on failure)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        from System import Action  # type: ignore
        native = window.native
    except Exception:
        return
    bg_ref, fg_ref = _colorref(bg), _colorref(fg)

    def apply():
        hwnd = wintypes.HWND(int(native.Handle.ToInt64()))
        dwm = ctypes.windll.dwmapi

        def put(attribute: int, value: int) -> None:
            data = ctypes.c_int(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data))

        put(_DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if dark else 0)
        if bg_ref is not None:
            put(_DWMWA_CAPTION_COLOR, bg_ref)
            put(_DWMWA_BORDER_COLOR, bg_ref)
        if fg_ref is not None:
            put(_DWMWA_TEXT_COLOR, fg_ref)

    try:
        # The Form's handle is UI-thread-affine; the js_api runs on a worker thread.
        native.Invoke(Action(apply))
    except Exception:
        pass


# The window whose frame set_frame paints. Kept off _Api: pywebview walks every
# attribute of the js_api object to expose it, and would recurse into window.native.
_frame_window: list = []
_frame_state = {"maximized": False}


def _on_native_ui(window, callback):
    """Run a WinForms operation on its owning UI thread."""
    from System import Action  # type: ignore
    result = []
    window.native.Invoke(Action(lambda: result.append(callback(window.native))))
    return result[0] if result else None


def _prepare_maximize(window) -> None:
    if sys.platform != "win32":
        return
    from System.Windows.Forms import Screen  # type: ignore
    _on_native_ui(window, lambda native: setattr(native, "MaximizedBounds", Screen.FromControl(native).WorkingArea))


# The subclass callback must outlive the window, or Windows calls freed memory.
_frame_subclass: list = []


def _client_covers_frame(hwnd) -> None:
    """Answer WM_NCCALCSIZE with 'the whole window is client area'. Without a
    caption, Windows paints WS_THICKFRAME's sizing border as a visible gray band
    on the left, right and bottom; the page draws its own resize grips instead
    (desktop-window.js), while the style bit keeps snapping and the native
    resize loop those grips start."""
    import ctypes
    from ctypes import wintypes

    comctl32 = ctypes.windll.comctl32
    proc_type = ctypes.WINFUNCTYPE(wintypes.LPARAM, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                   wintypes.LPARAM, ctypes.c_size_t, ctypes.c_size_t)
    comctl32.DefSubclassProc.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    comctl32.DefSubclassProc.restype = wintypes.LPARAM
    comctl32.SetWindowSubclass.argtypes = (wintypes.HWND, proc_type, ctypes.c_size_t, ctypes.c_size_t)
    comctl32.SetWindowSubclass.restype = wintypes.BOOL

    def proc(h, msg, wparam, lparam, _id, _data):
        if msg == 0x0083 and wparam:  # WM_NCCALCSIZE: keep the proposed rect as the client rect
            return 0
        return comctl32.DefSubclassProc(h, msg, wparam, lparam)

    callback = proc_type(proc)
    _frame_subclass[:] = [callback]
    comctl32.SetWindowSubclass(hwnd, callback, 1, 0)


def _configure_custom_frame(window) -> None:
    """Hide OS captions while retaining native sizing, snapping and system commands."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    def configure(native):
        hwnd = wintypes.HWND(int(native.Handle.ToInt64()))
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(hwnd, -16)
        # No WS_CAPTION; keep THICKFRAME, SYSMENU, MAXIMIZEBOX and MINIMIZEBOX.
        style = (style & ~0x00C00000) | 0x00040000 | 0x00080000 | 0x00010000 | 0x00020000
        user32.SetWindowLongW(hwnd, -16, style)
        _client_covers_frame(hwnd)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0027)  # FRAMECHANGED, no move/size/z-order

    _on_native_ui(window, configure)
    _prepare_maximize(window)


def _begin_native_window_action(window, hit_test: int) -> None:
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    def begin(native):
        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(int(native.Handle.ToInt64()))
        user32.ReleaseCapture()
        user32.SendMessageW(hwnd, 0x00A1, hit_test, 0)  # WM_NCLBUTTONDOWN

    _on_native_ui(window, begin)


def _bind_frame_window(window) -> None:
    _frame_window[:] = [window]
    _frame_state["maximized"] = False

    def changed(maximized):
        _frame_state["maximized"] = maximized
        try:
            window.evaluate_js("window.__regaliaWindowState && window.__regaliaWindowState(" +
                               ('{"maximized":true}' if maximized else '{"maximized":false}') + ");")
        except Exception:
            pass  # No document during the splash-to-dashboard handoff or close.

    window.events.maximized += lambda: changed(True)
    window.events.restored += lambda: changed(False)


def _desktop_chrome_js() -> str:
    return (Path(__file__).parent / "static" / "desktop-window.js").read_text(encoding="utf-8")


class _Api:
    """Bridge exposed to the page as window.pywebview.api."""

    def set_frame(self, bg: str, fg: str, dark: bool) -> None:
        if _frame_window and isinstance(bg, str) and isinstance(fg, str):
            _set_frame_colors(_frame_window[0], bg, fg, bool(dark))

    def window_state(self) -> dict:
        return dict(_frame_state)

    def window_action(self, action: str) -> dict:
        if action not in ("minimize", "toggle_maximize", "close"):
            raise ValueError("Unknown window action.")
        if not _frame_window:
            return self.window_state()
        window = _frame_window[0]
        if action == "minimize":
            window.minimize()
        elif action == "close":
            window.destroy()
        elif _frame_state["maximized"]:
            window.restore()
            _frame_state["maximized"] = False
        else:
            _prepare_maximize(window)
            window.maximize()
            _frame_state["maximized"] = True
        return self.window_state()

    def begin_window_drag(self) -> None:
        if _frame_window:
            _begin_native_window_action(_frame_window[0], 2)  # HTCAPTION: native drag/snap loop

    def begin_window_resize(self, edge: str) -> None:
        edges = {"w": 10, "e": 11, "n": 12, "nw": 13, "ne": 14, "s": 15, "sw": 16, "se": 17}
        if edge not in edges:
            raise ValueError("Unknown window edge.")
        if _frame_window and not _frame_state["maximized"]:
            _begin_native_window_action(_frame_window[0], edges[edge])

    def open_external(self, url: str) -> None:
        # regalia-code:// is the editor's own protocol (Open in Regalia Code);
        # the OS hands it to the installed editor. No other scheme passes.
        if isinstance(url, str) and url.startswith(("http://", "https://", "regalia-code://")):
            webbrowser.open(url)


def _allow_local_microphone(window, origin: str) -> None:
    """Grant mic access to Regalia's own page, silently, for the voice agent.

    pywebview runs WebView2 in private mode, so a granted permission is never
    remembered: without this, hands-free listening would raise a permission
    prompt on every launch (including the unattended one at sign-in). Only
    the microphone, and only for our localhost origin — every other request
    falls through to WebView2's normal prompt. Best-effort: on a non-WebView2
    backend (macOS WKWebView, GTK) the page's own prompt still works.
    """
    try:
        from Microsoft.Web.WebView2.Core import (  # type: ignore
            CoreWebView2PermissionKind, CoreWebView2PermissionState,
        )
        from System import Action  # type: ignore
        native = window.native
        core_host = native.browser.webview
    except Exception:
        return

    def on_request(_sender, args):
        if (args.PermissionKind == CoreWebView2PermissionKind.Microphone
                and str(args.Uri).startswith(origin)):
            args.State = CoreWebView2PermissionState.Allow

    def attach():
        core_host.CoreWebView2.PermissionRequested += on_request

    # CoreWebView2 is UI-thread-affine; `loaded` fires on a worker thread.
    native.Invoke(Action(attach))
    window._regalia_mic_handler = on_request  # keep the delegate alive


def _free_port() -> int:
    """Grab an OS-assigned free port so two instances never collide."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


_SPLASH_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
  :root { --bg: %(bg)s; --text: %(text)s; --muted: %(faint)s; --faint: %(faint)s;
    --border: color-mix(in srgb, %(text)s 16%%, %(bg)s); --elevated: color-mix(in srgb, %(text)s 9%%, %(bg)s); }
  html, body { margin: 0; height: 100%%; background: %(bg)s; color: %(text)s;
    font-family: Inter, "Segoe UI", system-ui, sans-serif; }
  body { display: flex; align-items: center; justify-content: center; }
  .t { font-size: 40px; letter-spacing: -0.03em; }
  .t span { color: %(accent)s; }
  .s { margin-top: 10px; font: 11px ui-monospace, Consolas, monospace; color: %(faint)s;
    text-transform: uppercase; }
</style></head><body><div><div class="t">Regalia<span>.</span></div>
<div class="s">%(status)s</div></div></body></html>"""


def _splash_html(status: str = "Starting…") -> str:
    """The native first frame, shown before Flask exists. Matches the saved
    theme so the hand-off to the page's own loading screen doesn't flash."""
    try:
        import config  # light: stdlib + paths only
        cfg = config.load()
    except Exception:
        cfg = {}
    light = cfg.get("theme") == "light"
    return _SPLASH_HTML % {
        "bg": "#f6f5f2" if light else "#101010",
        "text": "#1a1a1a" if light else "#f3f3f3",
        "faint": "#8a8478" if light else "#6e6e6e",
        "accent": cfg.get("accent") or ("#a06a24" if light else "#e7c59a"),
        "status": status,
    }


_server_error: list[str] = []


def _serve(port: int) -> None:
    try:
        from app import app, VAULT_ROOT
        import dashboard_instances
        dashboard_instances.publish(f"http://{HOST}:{port}", VAULT_ROOT)
    except Exception as e:  # surfaced in the window instead of a silent hang
        _server_error.append(f"{type(e).__name__}: {e}")
        return
    # use_reloader=False: the reloader forks a second process, which would open
    # a duplicate window and orphan this server thread. threaded=True so API
    # calls the page makes don't block each other.
    app.run(host=HOST, port=port, debug=False, use_reloader=False, threaded=True)


def _boot(window, port: int, url: str) -> None:
    """Runs once the GUI is up: start the server, then hand the window over."""
    threading.Thread(target=_serve, args=(port,), daemon=True).start()
    if _wait_until_up(url, timeout=90.0):
        window.load_url(url)
    else:
        detail = _server_error[0] if _server_error else "the server didn't start in time"
        window.load_html(_splash_html(f"Couldn't start — {detail}"))


def _wait_until_up(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _server_error:
            return False
        try:
            urlopen(url, timeout=1)
            return True
        except (URLError, OSError):
            time.sleep(0.1)
    return False


def main() -> None:
    _repair_macos_path()
    # Chromium won't let a page speak (speechSynthesis) or start audio until the
    # user has clicked it. The voice agent answers hands-free — often right after
    # an unattended launch at sign-in — so lift that gate for this window only.
    # The env var *replaces* the creation-properties args pywebview sets, so its
    # own ElasticOverscroll flag is restated here to keep that behavior.
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--disable-features=ElasticOverscroll --autoplay-policy=no-user-gesture-required",
    )
    port = _free_port()
    url = f"http://{HOST}:{port}"

    api = _Api()
    window = webview.create_window(
        WINDOW_TITLE,
        html=_splash_html(),
        width=1280,
        height=860,
        min_size=(900, 600),
        text_select=True,
        js_api=api,
        frameless=sys.platform == "win32",
        easy_drag=False,
    )
    assert window is not None, "Failed to create webview window"
    _bind_frame_window(window)
    mic_granted = []

    def on_shown():
        _configure_custom_frame(window)
        # Match the splash before the page exists, so the bar never shows gray.
        light = False
        try:
            import config
            light = config.load().get("theme") == "light"
        except Exception:
            pass
        _set_frame_colors(window, "#f6f5f2" if light else "#101010", "#8a8478" if light else "#6e6e6e", not light)

    def on_loaded():
        if not mic_granted:
            mic_granted.append(True)
            _allow_local_microphone(window, url)
        window.evaluate_js(_INTERCEPT_JS)
        window.evaluate_js(_FRAME_SYNC_JS)
        if sys.platform == "win32":
            window.evaluate_js(_desktop_chrome_js())

    window.events.shown += on_shown
    window.events.loaded += on_loaded
    webview.start(_boot, (window, port, url))


if __name__ == "__main__":
    main()
