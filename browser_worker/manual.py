"""人工基线：普通 Chrome、原专用 profile、固定 NAS，不加载 Playwright。

仅供 Ubuntu 本机运维；运行期间持有与 worker 相同的互斥锁。
不提供搜索 API、不自动输入、不设置观察窗口，也不修改浏览器指纹。
"""
import argparse
import fcntl
import os
import signal
from pathlib import Path

from .models import configured_proxy
from .native import launch


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--inspect", action="store_true", help="仅开放本机调试端口，仍不执行自动搜索")
    args = parser.parse_args()
    root = Path(os.environ.get("BROWSER_WORKER_DATA", "/var/lib/mediacrawler-browser/dy"))
    if not (root / "profile").is_dir():
        raise RuntimeError("人工基线要求保留的专用 profile，不自动创建或复制日常资料")
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = launch(root, configured_proxy(), inspect=args.inspect)

        def stop(signum, frame):
            if child.poll() is None:
                child.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        print("普通 Chrome 人工基线已启动；无自动搜索、无请求拦截，固定 NAS。", flush=True)
        raise SystemExit(child.wait())


if __name__ == "__main__":
    main()
