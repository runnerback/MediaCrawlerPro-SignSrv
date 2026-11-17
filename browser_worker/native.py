"""系统 Chrome、专用目录和固定 NAS；在独立 profile 内拒绝外部应用协议。"""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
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
    if not isinstance(prefs, dict) or not isinstance(prefs.get("policy", {}), dict) or not isinstance(prefs.get("translate", {}), dict):
        raise WorkerError("parse", "专用浏览器配置结构异常")
    policy = prefs.setdefault("policy", {})
    translate = prefs.setdefault("translate", {})
    if all(policy.get(k) == v for k, v in PROTOCOL_GUARD.items()) and translate.get("enabled") is False:
        return
    backup = root / "protocol-guard-backup.json"
    if not backup.exists():
        with backup.open("x", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump({k: {"present": k in policy, "value": policy.get(k)}
                       for k in PROTOCOL_GUARD}, file, ensure_ascii=False)
    policy.update(PROTOCOL_GUARD)
    translate_backup = root / "translate-backup.json"
    if not translate_backup.exists():
        with translate_backup.open("x", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump({"present": "enabled" in translate, "value": translate.get("enabled")}, file)
    translate["enabled"] = False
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


def desktop_environment():
    """重启 / 重新登录后读取同一用户当前桌面地址，不复用过期的 Xauthority 路径。"""
    allowed = {"HOME", "USER", "LOGNAME", "PATH", "DISPLAY", "WAYLAND_DISPLAY",
               "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG"}
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LC_")}
    if sys.platform != "linux":
        return env
    runtime = Path(f"/run/user/{os.getuid()}")
    if not (runtime / "bus").exists():
        raise WorkerError("session", "Ubuntu 桌面用户尚未登录，专用 Chrome 无法启动")
    # 仅查询桌面环境时指定 bus；Chrome 保留原密钥环环境，避免改变 Cookie 加密来源。
    query_env = {**env, "XDG_RUNTIME_DIR": str(runtime), "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
    try:
        result = subprocess.run(["systemctl", "--user", "show-environment"], env=query_env,
                                capture_output=True, text=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise WorkerError("session", "无法读取 Ubuntu 当前桌面会话，请检查桌面登录状态") from error
    current = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    # 不把原先 X11 启动的 Chrome 切换为 Wayland，只更新原有显示协议的地址。
    for key in ("DISPLAY", "XAUTHORITY", *(("WAYLAND_DISPLAY",) if "WAYLAND_DISPLAY" in env else ())):
        env.pop(key, None)
        if current.get(key):
            env[key] = current[key]
    if not env.get("DISPLAY") or not env.get("XAUTHORITY") or not Path(env["XAUTHORITY"]).is_file():
        raise WorkerError("session", "Ubuntu 图形桌面尚未就绪，等待桌面登录后再执行任务")
    env["XDG_RUNTIME_DIR"] = str(runtime)
    return env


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
    env = desktop_environment()
    prepare_profile(root)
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
