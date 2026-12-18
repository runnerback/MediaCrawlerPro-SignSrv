"""浏览器响应协议适配。签名、UA、请求参数由实际网页生成。"""
import json
from urllib.parse import parse_qs, urlsplit

from .models import WorkerError

PATHS = {"/aweme/v1/web/general/search/stream/", "/aweme/v1/web/general/search/single/"}
AUXILIARY_SEARCH_PATHS = {"/aweme/v1/web/hot/search/list/", "/aweme/v1/web/search/sug/"}
FILTER_LABELS = {1: "一天内", 7: "一周内", 180: "半年内"}
ADAPTER_VERSION = "dy-web-search-20261116.2"


def search_params(url):
    u = urlsplit(url)
    return parse_qs(u.query) if u.hostname == "www.douyin.com" and u.path in PATHS else None


def any_search_params(url):
    u = urlsplit(url)
    return parse_qs(u.query) if u.hostname == "www.douyin.com" and u.path.startswith("/aweme/v1/web/") and "/search/" in u.path else None


def content_search_params(url):
    return None if urlsplit(url).path in AUXILIARY_SEARCH_PATHS else any_search_params(url)


def matches(url, query, days, *, latest=False):
    p = search_params(url)
    if p is None or p.get("keyword") != [query] or p.get("offset", ["0"]) != ["0"]:
        return False
    try:
        selected = json.loads(p.get("filter_selected", ["{}"])[0])
        return int(selected.get("publish_time", 0)) == days and int(selected.get("sort_type", 0)) == (2 if latest else 0)
    except (ValueError, TypeError, AttributeError):
        return False


def decode_frames(raw: bytes):
    """浏览器已解 HTTP 分块，正文是连续 JSON；也兼容 cURL --raw 的分块样本。"""
    try:
        if raw.lstrip().startswith(b"{"):
            text, frames, pos = raw.decode("utf-8"), [], 0
            decoder = json.JSONDecoder()
            while pos < len(text):
                if text[pos].isspace():
                    pos += 1
                    continue
                frame, pos = decoder.raw_decode(text, pos)
                frames.append(frame)
        else:
            frames, pos = [], 0
            while True:
                end = raw.index(b"\n", pos)
                size = int(raw[pos:end].strip(), 16)
                pos = end + 1
                if size == 0:
                    if raw[pos:].strip():
                        raise ValueError("trailing bytes")
                    break
                payload = raw[pos:pos + size]
                boundary = pos + size
                ending = 2 if raw[boundary:boundary + 2] == b"\r\n" else 1
                if len(payload) != size or raw[boundary:boundary + ending] not in (b"\r\n", b"\n"):
                    raise ValueError("truncated frame")
                frames.append(json.loads(payload))
                pos = boundary + ending
        if not frames or not all(isinstance(f, dict) for f in frames):
            raise ValueError("invalid frames")
        return frames
    except (ValueError, UnicodeError) as e:
        raise WorkerError("parse", "抖音搜索响应帧不完整或协议变化") from e


def parse_response(raw: bytes, limit: int):
    frames = decode_frames(raw)
    data_frames = []
    for frame in frames:
        if (frame.get("search_nil_info") or {}).get("search_nil_type") == "verify_check":
            raise WorkerError("risk", "抖音搜索要求人工验证")
        if frame.get("status_code") == 8:
            raise WorkerError("login", "抖音登录失效")
        if frame.get("status_code") not in (None, 0):
            raise WorkerError("risk", "抖音拒绝搜索请求")
        if "data" in frame:
            if not isinstance(frame["data"], list) or frame.get("ops"):
                raise WorkerError("parse", "抖音搜索数据结构或增量操作变化")
            data_frames.append(frame)
    if not data_frames:
        raise WorkerError("parse", "抖音响应没有搜索结果结构")
    if any("result_status" in f for f in data_frames) and data_frames[-1].get("result_status") != 4:
        raise WorkerError("parse", "抖音搜索流未结束")
    # 只取 aweme_info，去重；不把推荐子卡片当关键词命中。发布时间仍由业务层最终过滤。
    videos = {}
    for frame in data_frames:
        for row in frame["data"]:
            if not isinstance(row, dict) or row.get("ops"):
                raise WorkerError("parse", "抖音结果卡片操作变化")
            a = row.get("aweme_info")
            if not a or not a.get("aweme_id"):
                continue
            videos[str(a["aweme_id"])] = {"aweme_info": {
                "aweme_id": str(a["aweme_id"]), "desc": a.get("desc", ""),
                "create_time": a.get("create_time"),
                "author": {"nickname": (a.get("author") or {}).get("nickname", "")},
                "video": {"duration": (a.get("video") or {}).get("duration", 0)},
                "statistics": {k: (a.get("statistics") or {}).get(k) for k in ("digg_count", "comment_count", "collect_count")},
            }}
    return {"status_code": 0, "data": list(videos.values())[:limit], "has_more": bool(data_frames[-1].get("has_more")),
            "adapter_version": ADAPTER_VERSION, "frames": len(data_frames), "pagination": "disabled"}
