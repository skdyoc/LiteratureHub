"""Assemble a local release from a tagged tree. Never publish or execute a package."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def prepare(installer, destination):
    version = (ROOT / "packaging/VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
        raise ValueError("仅支持三段式版本号")
    tag = "refs/tags/v" + version
    if git("rev-parse", tag + "^{commit}") != git("rev-parse", "HEAD"):
        raise ValueError("版本标签与当前提交不一致")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("已跟踪的源码有改动，请先确认构建版本")
    if installer.name != f"LiteratureHub-Setup-{version}.exe" or not installer.is_file():
        raise ValueError("安装包文件名与版本不一致")
    destination.mkdir(parents=True, exist_ok=True)
    final = destination / version
    if final.exists():
        raise ValueError("版本目录已存在，请勿覆盖")
    sys.path.insert(0, str(ROOT))
    from lithub.services.updates import verify_installer

    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        work = Path(tmp) / version
        work.mkdir()
        target = work / installer.name
        shutil.copyfile(installer, target)
        git("archive", "--format=zip", "--prefix=LiteratureHub-" + version + "/",
            "--output=" + str(work / f"LiteratureHub-{version}-source.zip"), tag)
        for name in ("RELEASE_NOTES.md", "USER_GUIDE.md", "AUTOMATION.md"):
            (work / name).write_bytes(subprocess.check_output(
                ["git", "show", tag + ":" + name], cwd=ROOT))
        content = "".join(f"{sha(path)}  {path.name}\n" for path in sorted(work.iterdir()))
        (work / "SHA256SUMS").write_text(content, encoding="ascii", newline="\n")
        if verify_installer(target)["state"] != "same" or sha(target) != sha(installer):
            raise ValueError("安装包核对失败")
        work.rename(final)
    return final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(prepare(args.installer.resolve(), args.output.resolve()))
