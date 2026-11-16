"""使用系统 Chrome；只设置专用目录、NAS 和可选的本机调试端口。"""
import asyncio
import os
import shutil
import socket
import subprocess
from pathlib import Path

import httpx

from .models import WorkerError, validate_nas_proxy

CDP_PORT = 8993
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"


def launch(root: Path, nas_proxy: str, *, inspect=False, start_blank=False):
    proxy = validate_nas_proxy(nas_proxy)
    executable = shutil.which("google-chrome")
    if not executable:
        raise RuntimeError("未找到系统 Google Chrome")
    if inspect:
        # 避免误接入其它浏览器；不接受调用方传入任意调试地址。
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", CDP_PORT))
    allowed = {"HOME", "USER", "LOGNAME", "PATH", "DISPLAY", "WAYLAND_DISPLAY",
               "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG"}
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LC_")}
    command = [executable, f"--user-data-dir={root / 'profile'}", f"--proxy-server={proxy}"]
    if inspect:
        command += [f"--remote-debugging-port={CDP_PORT}", "--remote-debugging-address=127.0.0.1"]
    command += ["--new-window", "about:blank" if start_blank else "https://www.douyin.com/jingxuan"]
    return subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def wait_ready(process, timeout=10):
    """只探测本机调试服务；Chrome 首次启动提示由用户完成，不自动接受。"""
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            if process.poll() is not None:
                raise WorkerError("network", "专用 Chrome 启动进程已退出")
            try:
                response = await client.get(CDP_URL + "/json/version")
                if response.status_code == 200 and response.json().get("webSocketDebuggerUrl"):
                    return True
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.25)
    return False
