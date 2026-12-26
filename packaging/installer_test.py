"""Windows install / use / uninstall / reinstall check in a private profile.

Requires a machine without an existing installation. Does not start a browser.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

from smoke_test import make_papers

APP_KEY = "{B7E4D1A2-3C5F-4E6B-9A8D-1F0E2C3B4A59}_is1"
UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


def registered():
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, UNINSTALL + "\\" + APP_KEY, 0, winreg.KEY_READ | view):
                    return True
            except FileNotFoundError:
                continue
    return False


def check(ok, message):
    if not ok:
        raise RuntimeError(message)
    print(f"[ok] {message}", flush=True)


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def check_gui(exe, port, key, options, cli):
    # Only ever terminate the process created here. A global shutdown could
    # close an unrelated browser profile.
    proc = subprocess.Popen([exe], **options)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            con = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                con.request("GET", "/api/v1/health")
                info = json.loads(con.getresponse().read())
                check(info["root_key"] == key and info["service"] == "LiteratureHub"
                      and info["boot_id"], "desktop started service for the selected library")
                break
            except OSError:
                time.sleep(.25)
            finally:
                con.close()
        else:
            raise RuntimeError(f"desktop failed to start, exit={proc.poll()}")
        time.sleep(2)
        check(proc.poll() is None, "desktop stays open")
        cli("import", str(options["cwd"] / "papers"), "--no-enrich")
        check(cli("search")["total"] == 2, "authenticated CLI import while desktop is running")
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("setup", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    setup = args.setup.resolve()
    if os.name != "nt" or not setup.is_file() or registered():
        parser.error("Needs Windows, an installer and no existing LiteratureHub installation")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", args.port))
        port = sock.getsockname()[1]
    scratch = Path(tempfile.mkdtemp(prefix="LH setup ")).resolve()
    print(f"Scratch: {scratch}", flush=True)
    app, profile, root = scratch / "App", scratch / "profile", scratch / "我的论文"
    home = profile / "LiteratureHub"
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("PYTHON", "LITHUB_", "QT_", "CONDA", "VIRTUAL_ENV"))}
    win = Path(os.environ["SystemRoot"])
    env.update(LOCALAPPDATA=str(profile), PATH=f"{win / 'System32'};{win}",
               QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
    options = dict(cwd=scratch, env=env, creationflags=subprocess.CREATE_NO_WINDOW)

    def cli(*cmd):
        result = subprocess.run([app / "lithub.exe", *cmd, "--json"], capture_output=True,
                                timeout=120, **options)
        if result.returncode:
            raise RuntimeError((cmd, result.returncode, result.stdout[-800:], result.stderr[-800:]))
        obj = json.loads(result.stdout)
        if cmd[0] == "version":
            valid = obj.get("product") == setup.stem.removeprefix("LiteratureHub-Setup-") and obj.get("schema") == 2
        else:
            valid = obj.get("ok") is True
        check(valid, f"installed CLI {cmd[0]} returns one successful JSON document")
        return obj

    key = hashlib.sha256(str(root).casefold().encode("utf-8")).hexdigest()
    cfg = home / "profiles" / key / "config" / "config.local.json"
    db = root / "data" / "library.db"
    un = app / "unins000.exe"
    flags = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    make_papers(scratch / "papers")
    for n in (1, 2):
        print(f"Install cycle {n}", flush=True)
        check(not registered(), "no existing installation")
        try:
            subprocess.run([setup, *flags, "/NOICONS", "/NOCLOSEAPPLICATIONS",
                            f"/DIR={app}", f"/LOG={scratch / f'setup-{n}.log'}"],
                           check=True, timeout=300, **options)
            check(registered() and all((app / f).is_file() for f in
                  ("LiteratureHub.exe", "lithub.exe", "installed.flag", "LICENSE", un.name)),
                  "registered with both binaries and installed marker")
            if n == 1:
                # Reproduce the exact files written when a user selects a new library.
                write(root / "library.json", {"format": 1, "library_id": uuid.uuid4().hex,
                      "name": root.name, "database": "data/library.db"})
                write(home / "selection.json", {"root": str(root)})
                write(cfg, {"app": {"manage_files": "copy", "open_last_library": True, "port": port}})
            cli("version")
            cli("selftest")
            if n == 1:
                seed = scratch / "seed"
                seed.mkdir()
                next((scratch / "papers").iterdir()).rename(seed / "first")
                cli("import", str(seed), "--no-enrich")
                check(cli("search")["total"] == 1, "one document imported offline")
                check_gui(app / "LiteratureHub.exe", port, key, options, cli)
            check(cli("search")["total"] == 2, "two papers accessible")
            check(not any((app / x).exists() for x in ("data", "config", "secrets")),
                  "program folder has no library or private credentials")
            before = hashlib.sha256(db.read_bytes()).digest()
        finally:
            if un.is_file():
                subprocess.run([un, *flags], check=True, timeout=300, **options)
                deadline = time.monotonic() + 90
                while (un.exists() or registered()) and time.monotonic() < deadline:
                    time.sleep(.5)
                check(not registered() and not un.exists() and not (app / "_internal").exists(),
                      "uninstaller removed runtime and registration")
        check(cfg.is_file() and hashlib.sha256(db.read_bytes()).digest() == before,
              "uninstall preserved the profile and exact database bytes")
    shutil.rmtree(scratch)
    print("all checks passed")


if __name__ == "__main__":
    main()
