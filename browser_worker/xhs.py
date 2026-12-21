"""小红书网页协议：只解析浏览器自行产生的请求 / 响应，不计算签名。"""
import json
import re
from urllib.parse import parse_qs, urlsplit

from .models import WorkerError

ADAPTER_VERSION = "xhs-web-search-20261124.1"
SEARCH_ENDPOINTS = {
    ("so.xiaohongshu.com", "/api/sns/web/v2/search/notes"),
    ("edith.xiaohongshu.com", "/api/sns/web/v1/search/notes"),
}
API_HOSTS = {"so.xiaohongshu.com", "edith.xiaohongshu.com"}
DETAIL_PATH = "/api/sns/web/v1/feed"
COMMENT_PATH = "/api/sns/web/v2/comment/page"
FILTER_LABELS = {0: "不限", 1: "一天内", 7: "一周内", 180: "半年内"}
NOTE_ID = re.compile(r"^[a-f0-9]{24}$")


def body_of(request):
    try:
        data = json.loads(request.post_data or "{}")
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def is_search(request):
    u = urlsplit(request.url)
    return (u.hostname, u.path) in SEARCH_ENDPOINTS


def is_detail_page(request):
    u = urlsplit(request.url)
    return u.hostname == "www.xiaohongshu.com" and re.fullmatch(r"/explore/[a-f0-9]{24}/?", u.path) is not None


def content_params(request):
    u = urlsplit(request.url)
    if not (is_search(request) or is_detail_page(request) or (u.hostname in API_HOSTS and u.path in (DETAIL_PATH, COMMENT_PATH))):
        return None
    body = body_of(request) or {}
    query = parse_qs(u.query)
    later = body.get("page", 1) != 1 or bool(query.get("cursor", [""])[0])
    return {"offset": ["1" if later else "0"]}


def any_params(request):
    u = urlsplit(request.url)
    if u.hostname in API_HOSTS and "/search/" in u.path:
        return {}
    return content_params(request)


def matches(request, query, days, *, latest=False):
    if not is_search(request):
        return False
    body = body_of(request)
    if not body or body.get("keyword") != query or body.get("page") != 1 or body.get("page_size") != 20:
        return False
    if body.get("note_type", 0) != 0:
        return False
    filters = body.get("filters", [])
    if not isinstance(filters, list):
        return False
    selected = {}
    for f in filters:
        if not isinstance(f, dict) or f.get("type") in selected or not isinstance(f.get("tags"), list):
            return False
        selected[f.get("type")] = f["tags"]
    # v1/v2 可能通过顶层 sort 或 filters.sort_type 表达排序。
    order = body.get("sort", "general")
    tags = selected.get("sort_type", ["general"])
    if order not in ("general", "time_descending") or tags not in (["general"], ["time_descending"]):
        return False
    return ((order == "time_descending" or tags == ["time_descending"]) == latest
            and selected.get("filter_note_time", ["不限"]) == [FILTER_LABELS[days]]
            and all(selected.get(k, ["不限"]) == ["不限"] for k in
                    ("filter_note_type", "filter_note_range", "filter_pos_distance")))


def payload_of(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, TypeError) as error:
        raise WorkerError("parse", "小红书网页响应不是完整 JSON") from error
    if not isinstance(value, dict):
        raise WorkerError("parse", "小红书网页响应结构异常")
    code = value.get("code")
    message = str(value.get("msg", ""))
    refusal = {"platform_refusal": {"api_code": code if type(code) is int else None}}
    if code == -100 or re.search(r"未登录|登录已过期|请先登录", message):
        raise WorkerError("login", "小红书接口明确要求重新登录", fault=refusal)
    if code in (300012, 300013, 300015, 461, 471) or re.search(r"验证码|访问频次|滑块|风控", message):
        raise WorkerError("risk", "小红书网页要求验证或限制访问", fault=refusal)
    if code == -510001:
        raise WorkerError("unsupported", "小红书笔记当前不可见")
    if value.get("success") is not True or code != 0 or not isinstance(value.get("data"), dict):
        raise WorkerError("parse", "小红书网页返回未识别的状态或结构")
    return value["data"]


def _value(data, snake, camel=None, default=None):
    return data.get(snake, data.get(camel, default) if camel else default)


def _object(value):
    if not isinstance(value, dict):
        raise WorkerError("parse", "小红书笔记字段结构异常")
    return value


def _list(value):
    if not isinstance(value, list):
        raise WorkerError("parse", "小红书笔记列表结构异常")
    return value


def clean_note(note, *, detail=False, media_only=False):
    if not isinstance(note, dict) or note.get("type") not in ("normal", "video"):
        raise WorkerError("parse", "小红书笔记类型或结构异常")
    user = _object(note.get("user") or {})
    info = _object(_value(note, "interact_info", "interactInfo", {}) or {})
    out = {"type": note["type"], "user": {k: user.get(k, "") for k in ("nickname", "nick_name")},
           "interact_info": {k: _value(info, k, camel, "0") for k, camel in
                             (("liked_count", "likedCount"), ("comment_count", "commentCount"),
                              ("collected_count", "collectedCount"))}}
    if not detail:
        out.update(display_title=str(note.get("display_title") or "")[:1000],
                   corner_tag_info=[{"type": x.get("type"), "text": str(x.get("text") or "")[:100]}
                                    for x in _list(note.get("corner_tag_info") or []) if isinstance(x, dict) and x.get("type") == "publish_time"])
        return out
    out.update(title=str(note.get("title") or "")[:1000], desc=str(note.get("desc") or ""),
               time=note.get("time", 0), note_id=_value(note, "note_id", "noteId", ""))
    if not NOTE_ID.fullmatch(str(out["note_id"])) or not isinstance(out["time"], (int, float)) or out["time"] <= 0 or not isinstance(note.get("desc"), str):
        raise WorkerError("parse", "小红书详情仍是占位数据或字段不完整")
    out["image_list"] = [{"url": x.get("url", ""), "url_default": _value(x, "url_default", "urlDefault", "")}
                         for x in _list(_value(note, "image_list", "imageList", []) or [])[:50 if media_only else 9] if isinstance(x, dict)]
    video = _object(note.get("video") or {})
    streams = _object(_object(video.get("media") or {}).get("stream") or {})
    out["video"] = {"capa": {"duration": _object(video.get("capa") or {}).get("duration", 0)},
                    "media": {"stream": {k: [{field: _value(x, field, camel) for field, camel in
                                              (("master_url", "masterUrl"), ("audio_codec", "audioCodec"), ("size", "size"))}
                                             for x in rows if isinstance(x, dict)]
                                         for k, rows in streams.items() if isinstance(rows, list)}}}
    return out


def parse_search(raw, limit=20):
    payload = payload_of(raw)
    if not isinstance(payload.get("items"), list):
        raise WorkerError("parse", "小红书搜索缺少 items 列表")
    rows, seen = [], set()
    skipped_cards = {}
    for item in payload["items"]:
        if not isinstance(item, dict):
            raise WorkerError("parse", "小红书搜索条目结构异常")
        kind = item.get("model_type")
        if not isinstance(kind, str) or not kind.strip():
            raise WorkerError("parse", "小红书搜索条目缺少有效的 model_type")
        if kind != "note":
            # 搜索只消费笔记，新增的展示卡无需逐个适配。诊断只保留固定类别的数量。
            category = kind if kind in ("hot_query", "live_v2") else "other"
            skipped_cards[category] = skipped_cards.get(category, 0) + 1
            continue
        if not isinstance(item.get("id"), str) or not NOTE_ID.fullmatch(item["id"]):
            raise WorkerError("parse", "小红书搜索笔记的 id 格式异常")
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        rows.append({"id": item["id"], "model_type": "note", "xsec_token": str(item.get("xsec_token") or ""),
                     "note_card": clean_note(item.get("note_card"))})
    return {"status_code": 0, "data": rows[:limit], "has_more": bool(payload.get("has_more")),
            "frames": 1, "adapter_version": ADAPTER_VERSION, "skipped_cards": skipped_cards}


def parse_detail(raw, note_id):
    payload = payload_of(raw)
    for item in _list(payload.get("items")):
        item = _object(item)
        note = _object(item.get("note_card", {}))
        if item.get("id") == note_id and note.get("note_id") == note_id:
            return clean_note(note, detail=True)
    raise WorkerError("parse", "小红书详情响应与请求笔记不匹配")


def clean_comments(rows):
    return [{"content": str(x.get("content") or ""), "like_count": _value(x, "like_count", "likeCount", "0"),
             "user_info": {"nickname": _object(_value(x, "user_info", "userInfo", {}) or {}).get("nickname", "")}}
            for x in _list(rows)[:20] if isinstance(x, dict)]
