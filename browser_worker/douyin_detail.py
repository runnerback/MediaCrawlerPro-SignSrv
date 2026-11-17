"""默认关闭的抖音详情候选：只导航网页、监听网页自身响应，不重放 API 或自动换通道。"""
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .models import WorkerError

DETAIL_PATH = "/aweme/v1/web/aweme/detail/"


def content_params(url):
    u = urlsplit(url)
    if u.hostname == "www.douyin.com" and (u.path == DETAIL_PATH or u.path.startswith("/aweme/v1/web/comment/") or re.fullmatch(r"/video/[0-9]{10,24}/?", u.path)):
        return parse_qs(u.query)
    return None


def matches(url, aweme_id):
    u = urlsplit(url)
    return u.hostname == "www.douyin.com" and u.path == DETAIL_PATH and parse_qs(u.query).get("aweme_id") == [aweme_id]


def parse_detail(raw, aweme_id):
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError()
        status = payload.get("status_code")
        if status == 8:
            raise WorkerError("login", "抖音详情要求登录")
        if (payload.get("search_nil_info") or {}).get("search_nil_type") == "verify_check" or status not in (0, None):
            raise WorkerError("risk", "抖音详情拒绝请求或要求验证")
        a = payload.get("aweme_detail")
        if not isinstance(a, dict) or str(a.get("aweme_id")) != aweme_id or not isinstance(a.get("desc"), str) or not a.get("create_time"):
            raise ValueError()
        video = a.get("video") or {}
        urls = (video.get("play_addr") or {}).get("url_list") or []
        # 主播放地址；不把无音轨分片或 blob: 当成报告可下载视频。
        url = next((u for u in urls if isinstance(u, str) and urlsplit(u).scheme in ("https", "http") and urlsplit(u).hostname), "")
        if not url:
            raise WorkerError("parse", "抖音浏览器详情没有完整视频播放地址；候选不转用 HTTP 通道")
        return {"aweme_id": aweme_id, "desc": a["desc"], "create_time": a["create_time"],
                "nickname": (a.get("author") or {}).get("nickname", ""),
                "statistics": {k: (a.get("statistics") or {}).get(k) for k in ("digg_count", "comment_count", "collect_count")},
                "duration_ms": video.get("duration", 0), "video_url": url}
    except (ValueError, TypeError, AttributeError, KeyError) as e:
        raise WorkerError("parse", "抖音浏览器详情结构不完整或内容 ID 不匹配") from e


def browser_rss_kib(process):
    """Linux Chrome 进程树 RSS 快照，含共享页重复计数；不是峰值或独占内存。"""
    if not process or not Path("/proc").is_dir():
        return None
    try:
        pending, seen, total = [process.pid], set(), 0
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            path = Path("/proc") / str(pid)
            try:
                lines = (path / "status").read_text().splitlines()
                total += int(next(s.split()[1] for s in lines if s.startswith("VmRSS:")))
                pending.extend(int(p) for p in (path / "task" / str(pid) / "children").read_text().split())
            except (FileNotFoundError, ProcessLookupError):
                continue
        return total
    except (OSError, ValueError, StopIteration):
        return None


async def perform_read(session, req):
    await session.login_state()
    before = browser_rss_kib(session.native_process)
    start = time.monotonic()
    session.phase("open_video")
    async with session.context.expect_event("response", predicate=lambda r: matches(r.url, req.aweme_id), timeout=30000) as pending:
        response = await session.page.goto(f"https://www.douyin.com/video/{req.aweme_id}", wait_until="domcontentloaded", timeout=20000)
        if response and response.status in (401, 403, 412, 429):
            raise WorkerError("login" if response.status == 401 else "risk", "抖音详情页拒绝访问")
    session.phase("read_video")
    response = await pending.value
    if response.status in (401, 403, 412, 429):
        raise WorkerError("login" if response.status == 401 else "risk", "抖音详情响应拒绝访问")
    if response.status != 200:
        raise WorkerError("network", "抖音详情响应 HTTP 异常")
    raw = await response.body()
    if len(raw) > 10 * 1024 * 1024:
        raise WorkerError("parse", "抖音详情响应超过大小上限")
    detail = parse_detail(raw, req.aweme_id)
    await session.login_state()
    return {"detail": detail, "candidate": True, "adapter_version": "dy-browser-detail-20261117.1",
            "metrics": {"elapsed_ms": round((time.monotonic() - start) * 1000),
                        "rss_before_kib": before, "rss_after_kib": browser_rss_kib(session.native_process),
                        "memory_measure": "process_tree_rss_snapshot"}}
