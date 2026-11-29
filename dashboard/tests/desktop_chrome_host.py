"""Exercise the real WinForms/WebView2 caption in a disposable window.

Run from dashboard: py -3 tests/desktop_chrome_host.py
No vault, server, microphone, account, or user settings are opened.
"""
import json
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop
import webview


def main():
    if sys.platform != "win32":
        raise SystemExit("This host check needs Windows/WebView2.")
    output = Path(__file__).resolve().parents[2] / "output" / "desktop-chrome-qa"
    output.mkdir(parents=True, exist_ok=True)
    report = {"passed": False, "checks": []}
    loaded = threading.Event()
    window = webview.create_window("Regalia caption test", html=desktop._splash_html("Caption check"),
                                   js_api=desktop._Api(), width=1000, height=680,
                                   min_size=(900, 600), frameless=True, easy_drag=False)
    desktop._bind_frame_window(window)
    window.events.shown += lambda: desktop._configure_custom_frame(window)

    def on_loaded():
        window.evaluate_js(desktop._desktop_chrome_js())
        loaded.set()

    window.events.loaded += on_loaded

    def state():
        return desktop._on_native_ui(window, lambda native: str(native.WindowState))

    def wait_state(expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if state() == expected:
                return
            time.sleep(.05)
        raise AssertionError(f"Expected {expected}, got {state()}")

    def capture(name):
        from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
        from System.IO import FileStream, FileMode
        stream = FileStream(str(output / name), FileMode.Create)
        try:
            task = desktop._on_native_ui(window, lambda native: native.browser.webview.CoreWebView2.CapturePreviewAsync(
                CoreWebView2CapturePreviewImageFormat.Png, stream))
            assert task.Wait(10000), "Screenshot timed out"
        finally:
            stream.Close()

    def exercise():
        try:
            assert loaded.wait(20), "WebView did not load"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if window.evaluate_js("document.querySelectorAll('.regalia-window-button').length") == 3:
                    break
                time.sleep(.05)
            assert window.evaluate_js("document.querySelectorAll('.regalia-window-button svg').length") == 3
            import ctypes
            from ctypes import wintypes
            style = desktop._on_native_ui(window, lambda native: ctypes.windll.user32.GetWindowLongW(
                wintypes.HWND(int(native.Handle.ToInt64())), -16))
            assert not (style & 0x00C00000), "Native caption is still present"
            assert style & 0x00040000, "Native resizing is missing"
            assert style & 0x00080000, "Native system commands are missing"
            report["checks"].append("custom SVG controls; native caption removed; sizing retained")
            capture("dark.png")
            window.evaluate_js("document.querySelector('[data-window-action=toggle_maximize]').click()")
            wait_state("Maximized")
            from System.Windows.Forms import Screen

            def content_fits_work_area(native):
                area = Screen.FromControl(native).WorkingArea
                point = native.PointToScreen(native.ClientRectangle.Location)
                return point.X >= area.Left and point.Y >= area.Top and \
                    point.X + native.ClientSize.Width <= area.Right and point.Y + native.ClientSize.Height <= area.Bottom

            assert desktop._on_native_ui(window, content_fits_work_area), "Maximized content covers the taskbar or leaves the screen"
            assert window.evaluate_js("document.querySelector('[data-window-action=toggle_maximize]').getAttribute('aria-label')") == "Restore"
            window.evaluate_js("document.querySelector('[data-window-action=toggle_maximize]').click()")
            wait_state("Normal")
            report["checks"].append("maximize and restore through actual webview bridge")
            window.evaluate_js("document.querySelector('[data-window-action=minimize]').click()")
            wait_state("Minimized")
            window.restore()
            wait_state("Normal")
            report["checks"].append("minimize and taskbar-style restore")
            window.resize(1100, 720)
            assert window.width == 1100
            report["checks"].append("resize")
            window.evaluate_js("document.documentElement.style.cssText='--bg:#fff;--text:#000;--muted:#666;--border:#ddd;--elevated:#eee';")
            capture("light.png")
            report["passed"] = True
        except Exception as error:
            report["error"] = repr(error)
        finally:
            desktop._Api().window_action("close")

    webview.start(exercise, private_mode=True)
    report["checks"].append("close")
    (output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
