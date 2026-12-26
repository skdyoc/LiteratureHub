"""Smoke test for the Windows build: run the exe the way a user would, in a
scratch copy, and stop it again. Nothing here touches a real library.

    python packaging/smoke_test.py dist\\LiteratureHub\\LiteratureHub.exe [--port 8799]

Checked: --selftest passes; the first run creates config\\config.local.json
next to the exe; the service answers on the configured port (/api/v1/health,
public version axes); the removed HTML frontend is not served or bundled;
papers can be imported and found again through the Bearer-authenticated v1
API (word search and Chinese substring search); a second launch
(--no-browser) only reports "already running"; a restart still sees the data;
nothing is written into _internal.

The service is stopped by its own PID. POST /api/shutdown is deliberately
never called: it kills every Chrome/Edge whose command line contains a
dedicated profile - including one that may be open on the machine running
this test.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PAPERS = {
    "2023_Test_catalyst_low_temperature": (
        "# Experimental study of a test catalyst\n\n"
        "Abstract. The zymurgy of the boundary layer was measured in a low "
        "speed tunnel at several angles of attack.\n\n"
        "# 1 Introduction\n\nIntro.\n"),
    "2025_中文测试_数据压缩": (
        "# 数据压缩算法性能研究\n\n"
        "摘要:本文对一种通用数据压缩算法的性能进行了数值模拟,分析了不同负载下的"
        "吞吐特性。\n\n"
        "## 1 引言\n\n正文。\n"),
}


def http(method: str, url: str, body=None, timeout: float = 30, headers=None):
    """-> (status, bytes). Never goes through a proxy: this is loopback."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def items(raw: bytes) -> list:
    v = json.loads(raw)
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        for key in ("papers", "items", "results"):
            if isinstance(v.get(key), list):
                return v[key]
    return []


def make_papers(root: Path) -> None:
    for name, md in PAPERS.items():
        d = root / name
        (d / "images").mkdir(parents=True)
        (d / "full.md").write_text(md, encoding="utf-8")
        (d / "paper.pdf").write_bytes(b"%PDF-1.4 smoke-" + b"x" * 200)
        (d / "images" / "aaa.jpg").write_bytes(b"\xff\xd8 fakejpg")
        (d / "layout.json").write_text('{"pages": []}', encoding="utf-8")


class Service:
    """The exe as a background process, with its output drained continuously
    (a full pipe would block the server's own logging)."""

    def __init__(self, exe: Path):
        self.exe = exe
        self.proc = None
        self.log: list[str] = []
        self._lock = threading.Lock()

    def _drain(self, stream) -> None:
        for line in iter(stream.readline, b""):
            with self._lock:
                self.log.append(line.decode("utf-8", "replace").rstrip())

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [str(self.exe), "--no-browser"], cwd=str(self.exe.parent),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)
        threading.Thread(target=self._drain, args=(self.proc.stdout,),
                         daemon=True).start()

    def wait_ready(self, base: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                return False          # it died: do not sit out the timeout
            try:
                if http("GET", f"{base}/api/v1/health", timeout=2)[0] == 200:
                    return True
            except OSError:
                pass
            time.sleep(0.5)
        return False

    def tail(self, n: int = 12) -> str:
        with self._lock:
            return "\n".join(self.log[-n:])

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()          # this PID only - see the module docstring
            self.proc.wait(timeout=30)
        time.sleep(1.0)               # let Windows release the port


def owner_token(app_root: Path) -> str:
    """Read the desktop_owner token from the DPAPI credential file (same user)."""
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from lithub.auth.owner import load_owner_credentials
    return load_owner_credentials(app_root).token("desktop_owner")


def tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                  if p.is_file())


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("exe", type=Path, help="dist/LiteratureHub/LiteratureHub.exe")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--keep", action="store_true",
                    help="keep the scratch folder for a look around")
    a = ap.parse_args(argv)

    exe = a.exe.resolve()
    if not exe.is_file() or exe.suffix.lower() != ".exe":
        print(f"not an exe: {exe}")
        return 2

    scratch = Path(tempfile.mkdtemp(prefix="literaturehub-smoke-"))
    app = scratch / exe.parent.name
    app.mkdir()
    for name in ("LiteratureHub.exe", "lithub.exe"):
        shutil.copy2(exe.parent / name, app / name)
    shutil.copytree(exe.parent / "_internal", app / "_internal")
    exe = app / "lithub.exe"
    internal = app / "_internal"
    base = f"http://127.0.0.1:{a.port}"
    failed: list[str] = []

    def check(ok: bool, what: str, detail: str = "") -> None:
        print(f"  [{'ok  ' if ok else 'FAIL'}] {what}"
              + (f"   <- {detail}" if not ok and detail else ""))
        if not ok:
            failed.append(what)

    try:
        print(f"scratch copy: {app}\n")
        print("1. self-test (this is also the first run)")
        r = subprocess.run([str(exe), "--selftest"], capture_output=True,
                           cwd=str(app), timeout=300)
        out = r.stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            print("     " + line)
        check(r.returncode == 0 and "all checks passed" in out,
              "--selftest passes", f"exit code {r.returncode}")
        local = app / "config" / "config.local.json"
        check(local.is_file(),
              "first run created config/config.local.json next to the exe")
        # _internal/config/config.example.json is the shipped template and belongs
        # there; what must never appear inside the bundle is anything user-made
        check(not (internal / "config" / "config.local.json").exists()
              and not (internal / "data").exists(),
              "nothing user-made was written into _internal")

        print("\n2. normal start, on the port this test owns")
        cfg = json.loads(local.read_text(encoding="utf-8"))
        cfg.setdefault("app", {})["port"] = a.port
        local.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        papers = scratch / "papers"
        make_papers(papers)
        internal_before = tree(internal)

        svc = Service(exe)
        svc.start()
        ready = svc.wait_ready(base, 120)
        check(ready, f"service answers on {base}/", svc.tail())
        try:
            if ready:
                status, raw = http("GET", f"{base}/api/v1/version")
                ver = json.loads(raw) if status == 200 else {}
                check(status == 200 and all(k in ver for k in
                                            ("product", "api", "schema", "config", "protocol")),
                      "/api/v1/version reports the version axes", raw[:200])
                status, raw = http("GET", f"{base}/")
                check(status == 404, "/ no longer serves an HTML page",
                      f"status {status}")
                check(not (app / "web").exists() and not (internal / "web").exists(),
                      "no HTML frontend is bundled")
                tok = owner_token(app)
                auth = {"Authorization": f"Bearer {tok}"}
                status, raw = http("GET", f"{base}/api/v1/stats")
                check(status == 401 and b"auth_required" in raw,
                      "protected API requires a Bearer token", raw[:200])
                status, raw = http("POST", f"{base}/api/v1/import",
                                   {"root": str(papers), "enrich": False},
                                   timeout=180, headers=auth)
                check(status == 200, "importing a folder of papers", raw[:300])
                status, raw = http("GET", f"{base}/api/v1/stats", headers=auth)
                stats = json.loads(raw)
                check(status == 200 and stats.get("papers") == len(PAPERS),
                      "both papers are in the database", raw[:200])
                status, raw = http("GET", f"{base}/api/v1/papers?query=zymurgy",
                                   headers=auth)
                check(status == 200 and items(raw), "word search finds the paper")
                # a substring cut out of the middle of a phrase: this is what the
                # trigram tokenizer is for (no word boundaries in Chinese)
                status, raw = http("GET", f"{base}/api/v1/papers?query="
                                   + urllib.parse.quote("据压缩") + "&mode=substring",
                                   headers=auth)
                check(status == 200 and items(raw),
                      "Chinese substring search finds the paper", raw[:200])
                status, raw = http("GET", f"{base}/api/stats", headers=auth)
                check(status == 200 and json.loads(raw).get("papers") == len(PAPERS),
                      "legacy /api compatibility still answers")
                check((app / "data" / "library.db").is_file()
                      and any((app / "data" / "library").glob("*")),
                      "database and managed copies live next to the exe")

                again = subprocess.run([str(exe), "--no-browser"],
                                       capture_output=True, cwd=str(app),
                                       timeout=120)
                check(again.returncode == 0
                      and b"already running" in again.stdout,
                      "a second launch only reports 'already running' and exits",
                      again.stdout.decode("utf-8", "replace")[-300:])
        finally:
            svc.stop()

        print("\n3. restart: the data is still there")
        svc = Service(exe)
        svc.start()
        ready = svc.wait_ready(base, 120)
        check(ready, "service starts again", svc.tail())
        try:
            if ready:
                tok2 = owner_token(app)
                status, raw = http("GET", f"{base}/api/v1/stats",
                                   headers={"Authorization": f"Bearer {tok2}"})
                check(status == 200 and json.loads(raw).get("papers") == len(PAPERS),
                      "the papers survived the restart")
        finally:
            svc.stop()

        check(tree(internal) == internal_before,
              "_internal is byte-for-byte the same after all of that")
    finally:
        if a.keep:
            print(f"\nscratch folder kept: {scratch}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)

    print(f"\n{'FAILED: ' + '; '.join(failed) if failed else 'all checks passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
