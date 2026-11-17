"""系统 Chrome、专用目录和固定 NAS；在独立 profile 内拒绝外部应用协议。"""
import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import httpx

from .models import WorkerError, validate_nas_proxy

CDP_PORT = 8993
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
PLATFORMS = {
    "dy": (8993, "https://www.douyin.com/jingxuan"),
    "xhs": (8995, "https://www.xiaohongshu.com/explore"),
    "quora": (8997, "https://www.quora.com/"),
}


def cdp_url(platform="dy"):
    return f"http://127.0.0.1:{PLATFORMS[platform][0]}"


WEB_SCHEMES = ("http", "https", "about", "chrome", "chrome-untrusted",
               "chrome-extension", "chrome-search", "chrome-native", "devtools",
               "data", "blob", "javascript")
PROTOCOL_GUARD = {"url_blocklist": ["*"], "url_allowlist": [s + ":*" for s in WEB_SCHEMES]}


def prepare_profile(root: Path):
    """仅在 Chrome 退出时改专用 profile；不写整机企业策略或日常 Chrome。"""
    profile = root / "profile"
    lock = profile / "SingletonLock"
    if os.path.lexists(lock):
        try:
            pid = int(os.readlink(lock).rsplit("-", 1)[1])
            if pid <= 0:
                raise ValueError("invalid pid")
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        except (ValueError, OSError) as error:
            raise WorkerError("network", "无法确认专用 profile 已退出，拒绝修改") from error
        else:
            raise WorkerError("gap", "专用 profile 仍在使用，拒绝修改浏览器配置")
    directory = profile / "Default"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "Preferences"
    try:
        prefs = json.loads(path.read_text()) if path.exists() else {}
    except (ValueError, UnicodeError) as error:
        raise WorkerError("parse", "专用浏览器配置无法解析，未覆盖原文件") from error
    if not isinstance(prefs, dict) or not isinstance(prefs.get("policy", {}), dict):
        raise WorkerError("parse", "专用浏览器配置结构异常")
    policy = prefs.setdefault("policy", {})
    if all(policy.get(k) == v for k, v in PROTOCOL_GUARD.items()):
        return
    backup = root / "protocol-guard-backup.json"
    if not backup.exists():
        with backup.open("x", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump({k: {"present": k in policy, "value": policy.get(k)}
                       for k in PROTOCOL_GUARD}, file, ensure_ascii=False)
    policy.update(PROTOCOL_GUARD)
    temp = path.with_suffix(".guard-tmp")
    temp.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


async def verify_protocol_guard(page):
    """每次开窗先以无外部服务的自测协议验证生效，失败就拒绝启动。"""
    cdp = await page.context.new_cdp_session(page)
    try:
        result = await asyncio.wait_for(cdp.send("Page.navigate", {"url": "mediacrawler-guard-check://blocked"}), 5)
        if result.get("errorText") != "net::ERR_BLOCKED_BY_ADMINISTRATOR":
            raise WorkerError("network", "专用浏览器外部协议防护未生效，停止启动")
    finally:
        await cdp.detach()


def launch(root: Path, nas_proxy: str, *, inspect=False, start_blank=False, platform="dy"):
    proxy = validate_nas_proxy(nas_proxy)
    port, homepage = PLATFORMS[platform]
    executable = shutil.which("google-chrome")
    if not executable:
        raise RuntimeError("未找到系统 Google Chrome")
    if inspect:
        # 避免误接入其它浏览器；不接受调用方传入任意调试地址。
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
    prepare_profile(root)
    allowed = {"HOME", "USER", "LOGNAME", "PATH", "DISPLAY", "WAYLAND_DISPLAY",
               "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG"}
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LC_")}
    command = [executable, f"--user-data-dir={root / 'profile'}", f"--proxy-server={proxy}"]
    if inspect:
        command += [f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"]
    command += ["--new-window", "about:blank" if start_blank else homepage]
    return subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def wait_ready(process, timeout=10, *, platform="dy"):
    """只探测本机调试服务；Chrome 首次启动提示由用户完成，不自动接受。"""
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            if process.poll() is not None:
                raise WorkerError("network", "专用 Chrome 启动进程已退出")
            try:
                response = await client.get(cdp_url(platform) + "/json/version")
                if response.status_code == 200 and response.json().get("webSocketDebuggerUrl"):
                    return True
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.25)
    return False
