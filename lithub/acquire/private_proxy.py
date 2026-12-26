"""Private Clash subscriptions. Requests only receives a loopback HTTP endpoint."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

from ..core import libraries

_ENTROPY = b"LiteratureHub/private-proxy/v1"


def subscription_path():
    return libraries.home() / "secrets" / "proxy-subscription.dpapi"


def parse(raw):
    import yaml
    try:
        data = yaml.safe_load(raw.decode("utf-8-sig"))
        nodes = data["proxies"]
        if not isinstance(nodes, list) or not nodes:
            raise ValueError
        names = set()
        for node in nodes:
            if not node["server"] or not 1 <= int(node["port"]) <= 65535:
                raise ValueError
            if node.get("type") == "vless" and not node.get("uuid"):
                raise ValueError
            if not node["name"] or node["name"] in names:
                raise ValueError
            names.add(node["name"])
        groups = data["proxy-groups"]
        if not groups or not data["rules"]:
            raise ValueError
        targets = names | {g["name"] for g in groups} | {"DIRECT", "REJECT"}
        for group in groups:
            if not group.get("proxies") or not set(group["proxies"]) <= targets:
                raise ValueError
        # Never import controller settings, TUN, DNS listeners, providers or scripts.
        return {k: data[k] for k in ("mode", "ipv6", "proxies", "proxy-groups", "rules") if k in data}
    except (yaml.YAMLError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise RuntimeError("订阅解析失败，请检查节点、策略组和规则。") from None


def install(raw):
    from ..auth.dpapi import protect, unprotect
    data = parse(raw)
    encrypted = protect(raw, entropy=_ENTROPY)
    if unprotect(encrypted, entropy=_ENTROPY) != raw:
        raise RuntimeError("本机代理配置加密校验失败。")
    target = subscription_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        out.write(encrypted)
    try:
        os.replace(out.name, target)
    finally:
        Path(out.name).unlink(missing_ok=True)
    return len(data["proxies"])


def load():
    from ..auth.dpapi import unprotect
    try:
        raw = unprotect(subscription_path().read_bytes(), entropy=_ENTROPY)
    except Exception:
        raise RuntimeError("本机订阅不存在或无法解密，请使用原 Windows 账户重新导入。") from None
    return parse(raw)


def executable():
    candidates = []
    if os.environ.get("MIHOMO_EXE"):
        candidates.append(Path(os.environ["MIHOMO_EXE"]))
    if os.environ.get("ProgramFiles"):
        candidates.append(Path(os.environ["ProgramFiles"]) / "Clash Verge" / "verge-mihomo.exe")
    for exe in candidates:
        if exe.is_absolute() and exe.is_file():
            return exe
    raise RuntimeError("未找到 Clash Verge 内核，可用 MIHOMO_EXE 指定本机 Mihomo。")


def _listening(pid, port):
    import psutil
    try:
        proc = psutil.Process(pid)
        connections = getattr(proc, "net_connections", None) or proc.connections
        return any(c.status == psutil.CONN_LISTEN and c.laddr.port == port
                   and c.laddr.ip == "127.0.0.1" for c in connections(kind="tcp4"))
    except psutil.Error:
        return False


def close(slot):
    owned = slot.pop("owned_mihomo", None)
    if owned:
        proc, folder = owned
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            folder.cleanup()


def start(data, slot, timeout):
    """One private core per batch, no reuse of a random process on the configured port."""
    import yaml
    exe = executable()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = dict(data, **{"mixed-port": port, "bind-address": "127.0.0.1",
                          "allow-lan": False, "log-level": "silent"})
    parent = subscription_path().parent
    parent.mkdir(parents=True, exist_ok=True)
    folder = tempfile.TemporaryDirectory(dir=parent, prefix="session-")
    directory = Path(folder.name)
    path = directory / "config.yaml"
    try:
        if os.environ.get("APPDATA"):
            country = (Path(os.environ["APPDATA"]) / "io.github.clash-verge-rev.clash-verge-rev"
                       / "Country.mmdb")
            if country.is_file():
                shutil.copyfile(country, directory / "Country.mmdb")
        path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        proc = subprocess.Popen([str(exe), "-d", str(directory), "-f", str(path)],
                                cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        slot["owned_mihomo"] = (proc, folder)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and proc.poll() is None:
            if _listening(proc.pid, port):
                path.unlink()
                return {"name": "本机订阅", "host": "127.0.0.1", "port": port, "type": "http"}
            time.sleep(0.1)
        raise RuntimeError("订阅代理启动失败或超时，请检查内核和规则。未改用直连。")
    except Exception:
        if "owned_mihomo" in slot:
            close(slot)
        else:
            folder.cleanup()
        raise


def manager(ctx, slot, yaml_path, trust):
    """Explicit subscription or legacy HTTP YAML. Never hand VLESS to requests."""
    from ..connectors.literature_downloader.proxy_manager import ProxyManager
    import yaml
    if ctx.option("private_vpn"):
        data = load()
    else:
        try:
            raw = Path(yaml_path).read_bytes()
            data = yaml.safe_load(raw.decode("utf-8-sig"))
            nodes = data["proxies"]
            if not nodes:
                raise ValueError
            plain = all(n.get("type", "http") in {"http", "https", "socks5", "socks5h"} for n in nodes)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError, RecursionError):
            raise RuntimeError("无法读取代理列表，请检查 YAML 文件。") from None
        if plain:
            pm = ProxyManager.from_yaml(str(yaml_path))
            if not pm.proxies:
                raise RuntimeError("代理列表中没有可用地址。")
            pm.trust_env = trust
            return pm
        data = parse(raw)
    if not ctx.option("vpn_autostart"):
        raise RuntimeError("订阅需要 Mihomo。自动启动已关闭，可改用固定代理地址。")
    entry = start(data, slot, int(ctx.option("vpn_start_timeout")))
    return ProxyManager(default_proxies=[entry], trust_env=trust)
