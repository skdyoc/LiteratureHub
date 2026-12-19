"""Round trip for the Windows installer: silent install into a scratch folder,
check what it set up, use the installed app, uninstall, check what is left.

    python packaging\\installer_test.py dist\\LiteratureHub-Setup-1.1.0.exe

This REALLY installs - for the current user only, so there is no administrator
prompt - and uninstalls again. While it runs, "LiteratureHub" shows up in the
Start Menu and in "Apps & features"; both are gone afterwards.

The uninstaller is expected to KEEP config\\ and data\\ (they belong to the
user), so the scratch folder is removed by this script at the end.

Windows only. Needs packaging\\smoke_test.py next to it.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP_KEY = "{B7E4D1A2-3C5F-4E6B-9A8D-1F0E2C3B4A59}_is1"      # AppId in installer.iss
UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


def registered() -> list[str]:
    import winreg
    found = []
    for hive, name in ((winreg.HKEY_CURRENT_USER, "HKCU"),
                       (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
        try:
            with winreg.OpenKey(hive, UNINSTALL + "\\" + APP_KEY):
                found.append(name)
        except OSError:
            pass
    return found


def start_menu_entry() -> Path | None:
    base = os.environ.get("APPDATA")
    if not base:
        return None
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" \
        / "LiteratureHub" / "LiteratureHub.lnk"


def desktop_entry() -> Path | None:
    for base in (os.environ.get("USERPROFILE"), ):
        if base:
            return Path(base) / "Desktop" / "LiteratureHub.lnk"
    return None


def wait_until_gone(path: Path, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not path.exists():
            return True
        time.sleep(1)
    return not path.exists()


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("setup", type=Path, help="dist/LiteratureHub-Setup-<version>.exe")
    ap.add_argument("--port", type=int, default=8799, help="port for the app smoke test")
    a = ap.parse_args(argv)

    if os.name != "nt":
        print("Windows only")
        return 2
    setup = a.setup.resolve()
    if not setup.is_file():
        print(f"not a file: {setup}")
        return 2
    if registered():
        print("LiteratureHub is already installed for this user - "
              "uninstall it first, this test needs a clean machine.")
        return 2

    scratch = Path(tempfile.mkdtemp(prefix="literaturehub-install-"))
    app = scratch / setup.stem / "LiteratureHub"     # the install folder
    exe = app / "LiteratureHub.exe"
    failed: list[str] = []

    def check(ok: bool, what: str, detail: str = "") -> None:
        print(f"  [{'ok  ' if ok else 'FAIL'}] {what}"
              + (f"   <- {detail}" if not ok and detail else ""))
        if not ok:
            failed.append(what)

    log = scratch / "install.log"
    try:
        print(f"install folder: {app}\n")
        print("1. silent install")
        r = subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES",
                            "/NORESTART", f"/DIR={app}", f"/LOG={log}"],
                           timeout=600)
        check(r.returncode == 0, "installer exits with code 0", f"exit {r.returncode}")
        check(exe.is_file() and (app / "_internal" / "python312.dll").is_file(),
              "LiteratureHub.exe and its runtime are installed")
        check((app / "LICENSE").is_file(), "the MIT license file is installed")
        check(start_menu_entry() is not None and start_menu_entry().is_file(),
              "Start Menu entry created")
        check(not desktop_entry() or not desktop_entry().exists(),
              "no desktop icon unless asked for (the task is unchecked by default)")
        check(bool(registered()), "listed in Apps & features", f"keys: {registered()}")
        if failed:
            tail = log.read_text(encoding="utf-8", errors="replace")[-1500:] if log.is_file() else ""
            print(tail)

        print("\n2. the installed app")
        if not failed:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import smoke_test
            if smoke_test.main([str(exe), "--port", str(a.port)]):
                failed.append("smoke test on the installed app")
            # the smoke test works on a scratch copy; run the installed copy in
            # place once, so that there IS user data for the uninstaller to keep
            r = subprocess.run([str(exe), "--selftest"], capture_output=True,
                               cwd=str(app), timeout=300)
            check(r.returncode == 0, "the installed copy runs in place")
            check((app / "config" / "config.local.json").is_file()
                  and (app / "data" / "library.db").is_file(),
                  "using it created config\\ and data\\ in the install folder")

        print("\n3. silent uninstall")
        un = app / "unins000.exe"
        check(un.is_file(), "uninstaller is in place")
        if un.is_file():
            subprocess.run([str(un), "/VERYSILENT", "/SUPPRESSMSGBOXES",
                            "/NORESTART"], timeout=600)
            gone = wait_until_gone(un, 120)
            check(gone, "uninstaller finished")
            check(not exe.exists() and not (app / "_internal").exists(),
                  "program files removed")
            check(bool(registered()) is False, "no longer listed in Apps & features")
            check(start_menu_entry() is None or not start_menu_entry().exists(),
                  "Start Menu entry removed")
            kept = sorted(p.relative_to(app).as_posix() for p in app.rglob("*")
                          if p.is_file())
            check("config/config.local.json" in kept
                  and "data/library.db" in kept,
                  "the user's config and data are kept (by design)",
                  f"left: {kept[:8]}")
            print(f"     left behind on purpose: {kept[:6]}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if registered():                 # never leave a half-installed app behind
            print("WARNING: LiteratureHub is still registered - uninstall it by hand")

    print(f"\n{'FAILED: ' + '; '.join(failed) if failed else 'all checks passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
