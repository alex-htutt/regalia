"""Launch the packaged desktop app, rebuilding it first if the source moved on.

The desktop shortcut runs this (`pythonw launch.py`) instead of the exe, so a
relaunch never opens a build older than the code beside it:

  1. If any bundled source (top-level .py, templates/, static/, Assets/, the
     spec, requirements) is newer than dist/Regalia.exe, rebuild. The build runs
     in a visible console so a multi-minute wait shows progress.
  2. The build goes to build/launch-dist/, then replaces dist/Regalia.exe by
     rename. Windows lets a running exe be renamed, so an open Regalia window
     doesn't block the update; the old binary is left as Regalia.exe.old, which
     the app's own updater deletes on its next launch (updater._cleanup_old_backup).
  3. Start dist/Regalia.exe detached.

A failed build asks before opening the previous binary. `python launch.py
--force` rebuilds even when nothing changed.

macOS works the same way against dist/Regalia.app. Set it up once per Mac:

  venv/bin/python launch.py --install-mac-launcher

That writes ~/Applications/Regalia Launcher.app (outside the vault, so it
doesn't sync), which you pin to the Dock. A stale build opens Terminal for the
rebuild, which then opens the new app; the replaced bundle is kept as
build/Regalia.app.old until the next rebuild.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

MAC = sys.platform == "darwin"
HERE = Path(__file__).resolve().parent
EXE = HERE / "dist" / "Regalia.exe"
APP = HERE / "dist" / "Regalia.app"
# What the staleness check compares against: the binary inside the bundle on
# macOS, since a directory's mtime doesn't track its contents.
BUILT = APP / "Contents" / "MacOS" / "Regalia" if MAC else EXE
STAGE = HERE / "build" / "launch-dist"
LAUNCHER = Path.home() / "Applications" / "Regalia Launcher.app"
WATCHED_DIRS = ("templates", "static", "Assets")
WATCHED_FILES = ("regalia.spec", "requirements.txt", "requirements-dev.txt")


def _newest_source() -> float:
    files = [p for p in HERE.glob("*.py")]
    files += [HERE / name for name in WATCHED_FILES]
    for folder in WATCHED_DIRS:
        files += [p for p in (HERE / folder).rglob("*") if "__pycache__" not in p.parts]
    return max((p.stat().st_mtime for p in files if p.is_file()), default=0.0)


def is_stale() -> bool:
    return not BUILT.exists() or _newest_source() > BUILT.stat().st_mtime


def _ask(text: str) -> bool:
    import ctypes
    MB_YESNO, MB_ICONWARNING, IDYES = 0x04, 0x30, 6
    return ctypes.windll.user32.MessageBoxW(None, text, "Regalia", MB_YESNO | MB_ICONWARNING) == IDYES


def _applescript_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _console_python() -> str:
    # pythonw has no console to show the build in; use its python.exe sibling.
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")
    return str(console if console.exists() else exe)


def build_in_console() -> bool:
    """Run `launch.py --build` in a new console window and wait for it."""
    proc = subprocess.run(
        [_console_python(), str(HERE / "launch.py"), "--build"],
        cwd=str(HERE), creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
    return proc.returncode == 0


def build_in_terminal() -> None:
    """macOS: run `launch.py --build --open` in a new Terminal window.

    Terminal can't be waited on, so that window finishes the job: it opens the
    new app on success, or offers the previous build on failure.
    """
    cmd = " ".join(shlex.quote(a) for a in
                   (sys.executable, str(HERE / "launch.py"), "--build", "--open"))
    script = (f'tell application "Terminal"\n'
              f'  activate\n'
              f'  do script {_applescript_str(f"cd {shlex.quote(str(HERE))} && {cmd}; exit")}\n'
              f'end tell')
    subprocess.run(["osascript", "-e", script], check=False)


def build() -> int:
    """The console half: pip (only if requirements changed), PyInstaller, swap."""
    print("Regalia changed since the last build. Rebuilding...\n", flush=True)
    reqs_changed = not BUILT.exists() or any(
        (HERE / name).stat().st_mtime > BUILT.stat().st_mtime
        for name in ("requirements.txt", "requirements-dev.txt") if (HERE / name).exists()
    )
    steps = []
    if reqs_changed:
        steps.append([sys.executable, "-m", "pip", "install", "-r", "requirements.txt",
                      "-r", "requirements-dev.txt"])
    steps.append([sys.executable, "-m", "PyInstaller", "--noconfirm",
                  "--distpath", str(STAGE), "regalia.spec"])
    for argv in steps:
        if subprocess.run(argv, cwd=str(HERE)).returncode:
            if MAC:
                if BUILT.exists() and input("\nBuild failed (see above). "
                                            "Open the previous build? [y/N] ").strip().lower() == "y":
                    launch()
                return 1
            input("\nBuild failed (see above). Press Enter to close this window.")
            return 1
    if MAC:
        _swap_mac()
    else:
        _swap(STAGE / "Regalia.exe")
    return 0


def _swap_mac() -> None:
    """Move the staged bundle and binary into dist/. A running app keeps
    working after its bundle is moved, so an open window doesn't block this."""
    backup = HERE / "build" / "Regalia.app.old"
    if backup.exists():
        shutil.rmtree(backup)
    if APP.exists():
        APP.rename(backup)
    APP.parent.mkdir(exist_ok=True)
    (STAGE / "Regalia.app").rename(APP)
    if (STAGE / "Regalia").exists():
        (STAGE / "Regalia").replace(HERE / "dist" / "Regalia")
    print("\nBuilt → dist/Regalia.app", flush=True)


def _swap(new: Path) -> None:
    for old in EXE.parent.glob("Regalia.exe*.old"):
        try:
            old.unlink()
        except OSError:  # still running from an earlier swap; leave it
            pass
    if EXE.exists():
        backup = EXE.with_name("Regalia.exe.old")
        if backup.exists():
            backup = EXE.with_name(f"Regalia.exe.{int(time.time())}.old")
        EXE.replace(backup)
    new.replace(EXE)


def launch() -> None:
    if MAC:
        subprocess.run(["open", str(APP)], check=False)
        return
    subprocess.Popen(
        [str(EXE)], cwd=str(EXE.parent), close_fds=True,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def install_mac_launcher() -> int:
    """Write ~/Applications/Regalia Launcher.app, a small AppleScript applet
    that runs this file with this venv's Python. Rerun it if the vault or
    venv moves."""
    cmd = " ".join(shlex.quote(a) for a in (sys.executable, str(HERE / "launch.py")))
    LAUNCHER.parent.mkdir(exist_ok=True)
    if LAUNCHER.exists():
        shutil.rmtree(LAUNCHER)
    subprocess.run(["osacompile", "-o", str(LAUNCHER),
                    "-e", f"do shell script {_applescript_str(cmd)}"], check=True)
    icon = next((APP / "Contents" / "Resources").glob("*.icns"), None) if APP.exists() else None
    if icon:
        shutil.copy2(icon, LAUNCHER / "Contents" / "Resources" / "applet.icns")
        subprocess.run(["touch", str(LAUNCHER)], check=False)  # refresh the Finder icon
    print(f"Installed {LAUNCHER}\nOpen it once, then right-click its Dock icon → "
          "Options → Keep in Dock.")
    return 0


def main(argv: list[str]) -> int:
    if MAC and "--install-mac-launcher" in argv:
        return install_mac_launcher()
    if "--build" in argv:
        code = build()
        if MAC and code == 0 and "--open" in argv:
            launch()
        return code
    if MAC:
        if "--force" in argv or is_stale():
            build_in_terminal()
        else:
            launch()
        return 0
    if "--force" in argv or is_stale():
        if not build_in_console():
            if not EXE.exists() or not _ask("The Regalia build failed. Open the previous build?"):
                return 1
    launch()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
