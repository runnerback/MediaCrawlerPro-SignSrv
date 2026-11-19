"""只在提交新任务前检查本机容量。状态查询和已经运行的任务不受影响。"""
import math
import os
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from .models import WorkerError


def check_memory():
    minimum_mb = int(os.getenv("BROWSER_MIN_AVAILABLE_MB", "1536"))
    if not minimum_mb or not Path("/proc/meminfo").exists():
        return
    with open("/proc/meminfo") as stream:
        for line in stream:
            if line.startswith("MemAvailable:"):
                if int(line.split()[1]) < minimum_mb * 1024:
                    raise WorkerError("local_resource", "Ubuntu 可用内存不足，暂缓派发新的浏览器任务",
                                      fault={"cause": "memory", "retry_at": time.time() + 60})
                return


def remote_rate(headers):
    now = time.time()
    raw = headers.get("retry-after", "")
    fault = {"cause": "remote_rate", "http_status": 429}
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(raw)
            seconds = math.ceil((date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp() - now)
        except (TypeError, ValueError, OverflowError, IndexError):
            seconds = 0
    if seconds > 0 and seconds <= 2**32:
        fault["retry_at"] = now + seconds
    return WorkerError("remote_rate", "平台返回 HTTP 429，会话已暂停；请核查限流条件", fault=fault)
