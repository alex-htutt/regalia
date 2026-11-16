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

A failed build asks before opening the previous binary. Windows only, like
autostart.py. `python launch.py --force` rebuilds even when nothing changed.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXE = HERE / "dist" / "Regalia.exe"
STAGE = HERE / "build" / "launch-dist"
WATCHED_DIRS = ("templates", "static", "Assets")
WATCHED_FILES = ("regalia.spec", "requirements.txt", "requirements-dev.txt")


def _newest_source() -> float:
    files = [p for p in HERE.glob("*.py")]
    files += [HERE / name for name in WATCHED_FILES]
    for folder in WATCHED_DIRS:
        files += [p for p in (HERE / folder).rglob("*") if "__pycache__" not in p.parts]
    return max((p.stat().st_mtime for p in files if p.is_file()), default=0.0)


def is_stale() -> bool:
    return not EXE.exists() or _newest_source() > EXE.stat().st_mtime


def _ask(text: str) -> bool:
    MB_YESNO, MB_ICONWARNING, IDYES = 0x04, 0x30, 6
    return ctypes.windll.user32.MessageBoxW(None, text, "Regalia", MB_YESNO | MB_ICONWARNING) == IDYES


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


def build() -> int:
    """The console half: pip (only if requirements changed), PyInstaller, swap."""
    print("Regalia changed since the last build. Rebuilding...\n", flush=True)
    reqs_changed = not EXE.exists() or any(
        (HERE / name).stat().st_mtime > EXE.stat().st_mtime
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
            input("\nBuild failed (see above). Press Enter to close this window.")
            return 1
    _swap(STAGE / "Regalia.exe")
    return 0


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
    subprocess.Popen(
        [str(EXE)], cwd=str(EXE.parent), close_fds=True,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def main(argv: list[str]) -> int:
    if "--build" in argv:
        return build()
    if "--force" in argv or is_stale():
        if not build_in_console():
            if not EXE.exists() or not _ask("The Regalia build failed. Open the previous build?"):
                return 1
    launch()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
