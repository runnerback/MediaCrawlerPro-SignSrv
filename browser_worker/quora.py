"""Quora 原生网页 SSR 数据解析。只读网页已返回的数据，不重放内部 GraphQL。

结构依据：2026-11-17 搜索／回答页面，2026-11-26 Space 文章详情。
只解析指定页面查询的 JSON 字符串，不执行网页脚本，不把搜索预览当详情。
"""
import json
import re
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from .models import WorkerError

ADAPTER_VERSION = "quora-web-v1"
MAX_HTML_BYTES = 10 * 1024 * 1024
PUSH = re.compile(r'\.push\(("(?:\\.|[^"\\])*")\)')


def canonical_url(value):
    """仅支持 HTTPS 的单条回答／文章，不接受问题集合、任意端口或外站。"""
    try:
        u = urlsplit(value)
        host = (u.hostname or "").lower()
        if host in ("quora.com", "m.quora.com"):
            host = "www.quora.com"
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443):
            raise ValueError()
        if host != "www.quora.com" and not host.endswith(".quora.com"):
            raise ValueError()
        if host in ("help.quora.com", "business.quora.com", "advertising.quora.com"):
            raise ValueError()
        path = u.path.rstrip("/")
        if re.search(r"[\\\s\x00-\x1f]", path) or re.search(r"%(?:2f|5c|00|2e)", path, re.I):
            raise ValueError()
        parts = path.strip("/").split("/")
        answer = len(parts) == 3 and parts[1] == "answer"
        post = len(parts) == 3 and parts[0] == "profile"
        if not all(parts) or any(x in (".", "..") for x in parts):
            raise ValueError()
        if not (host == "www.quora.com" and (answer or post) or host != "www.quora.com" and len(parts) == 1):
            raise ValueError()
        path = quote(unicodedata.normalize("NFC", unquote(path)), safe="/-._~")
        return urlunsplit(("https", host, path, "", ""))
    except (ValueError, TypeError):
        raise WorkerError("unsupported", "需要 Quora 单条回答或文章链接，不支持问题集合、个人主页或外站") from None


class _Scripts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.inside = False
        self.parts = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.inside, self.parts = True, []

    def handle_data(self, data):
        if self.inside:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.inside:
            self.scripts.append("".join(self.parts))
            self.inside = False


def page_data(html, root_key, *, include_space_post=False):
    if len(html.encode()) > MAX_HTML_BYTES:
        raise WorkerError("parse", "Quora 页面超过解析大小上限")
    parser = _Scripts()
    parser.feed(html)
    found = []
    for script in parser.scripts:
        if "ansFrontendGlobals.data.inlineQueryResults.results" not in script:
            continue
        for match in PUSH.finditer(script):
            try:
                payload = json.loads(json.loads(match[1]))
            except (ValueError, TypeError):
                raise WorkerError("parse", "Quora 页面查询 JSON 无法解析") from None
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                continue
            roots = [data]
            if include_space_post and isinstance(data.get("tribeItem"), dict):
                roots.append(data["tribeItem"])
            for root in roots:
                if root_key not in root:
                    continue
                if payload.get("errors"):
                    raise WorkerError("parse", "Quora 页面查询包含错误，未使用残缺正文")
                found.append(root[root_key])
    if len(found) != 1:
        raise WorkerError("parse", "Quora 页面缺少唯一的目标查询，可能尚未加载或结构变化")
    return found[0]


def qtext(value):
    """Quora 富文本 sections/spans；仅保存明确文本和官方 CDN 配图。"""
    try:
        doc = json.loads(value) if isinstance(value, str) else value
        if not isinstance(doc, dict) or not isinstance(doc.get("sections"), list):
            raise ValueError()
        lines, images = [], []
        for section in doc["sections"]:
            spans = section["spans"]
            if not isinstance(spans, list):
                raise ValueError()
            text = []
            for span in spans:
                if not isinstance(span.get("text", ""), str):
                    raise ValueError()
                m = span.get("modifiers") or {}
                if m.get("is_deleted"):
                    continue
                text.append(span.get("text", ""))
                image = m.get("master_url") or m.get("image")
                if image:
                    u = urlsplit(image)
                    if u.scheme == "https" and (u.hostname or "").endswith(".quoracdn.net") and not u.username and not u.password and u.port in (None, 443):
                        images.append(image)
            line = "".join(text).strip()
            if line:
                lines.append(line)
        return "\n\n".join(lines), list(dict.fromkeys(images))[:20]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise WorkerError("parse", "Quora 正文富文本结构不完整") from None


def iso_time(value):
    # 网页 creationTime / updatedTime 是微秒；不能将问题时间或抓取时间补作发布日期。
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return ""
    try:
        return datetime.fromtimestamp(value / 1_000_000, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def clean_entity(entity, *, detail=False):
    if not isinstance(entity, dict) or entity.get("__typename") not in ("Answer", "Post"):
        raise WorkerError("parse", "Quora 内容类型异常")
    if entity.get("isDeleted") or entity.get("isVisibleToViewer") is False:
        raise WorkerError("unavailable", "Quora 内容已删除或当前账号不可见")
    if entity.get("viewerHasAccess") is not True:
        raise WorkerError("restricted", "Quora 内容受限或需订阅，未把预览当作完整正文")
    kind = "answer" if entity["__typename"] == "Answer" else "article"
    source_id = entity.get("aid" if kind == "answer" else "pid")
    if not isinstance(source_id, int) or source_id <= 0:
        raise WorkerError("parse", "Quora 内容缺少稳定标识")
    url = canonical_url(urljoin("https://www.quora.com", entity.get("url") or ""))
    body, images = qtext(entity.get("content"))
    if not body.strip():
        raise WorkerError("parse", "Quora 正文为空，未生成报告")
    question = entity.get("question") or {}
    title_value = question.get("title") if kind == "answer" else entity.get("title")
    title = qtext(title_value)[0] if title_value else body.splitlines()[0]
    author = entity.get("author") or {}
    names = author.get("names") or []
    name = names[0] if names else {}
    author_text = " ".join(str(name.get(k) or "") for k in ("givenName", "familyName")).strip()
    return {"id": f"{kind}-{source_id}", "source_id": str(source_id), "source_kind": kind,
            "url": url, "title": title, "author": author_text,
            "created_at": iso_time(entity.get("creationTime")), "updated_at": iso_time(entity.get("updatedTime")),
            "question_id": str(question.get("qid") or ""), "body": body, "images": images,
            "body_complete": detail, "language": "", "stats": {
                "like": int(entity.get("numUpvotes") or 0), "comment": int(entity.get("numDisplayComments") or 0),
                "view": int(entity.get("numViews") or 0)}}


def parse_search(html, limit, *, latest=False):
    connection = page_data(html, "searchConnection")
    if not isinstance(connection, dict) or not isinstance(connection.get("edges"), list):
        raise WorkerError("parse", "Quora 搜索结果结构异常")
    rows, seen = [], set()
    for edge in connection["edges"]:
        node = edge.get("node") or {}
        entity = node.get("previewAnswer") or node.get("answer") or node.get("post")
        if not entity:
            continue  # 只返回具体回答／文章，不将无回答问题、用户、话题当内容。
        try:
            row = clean_entity(entity)
        except WorkerError as error:
            if error.kind in ("restricted", "unavailable", "unsupported"):
                continue
            raise
        if row["id"] not in seen:
            seen.add(row["id"])
            # 搜索只提供线索，不携带可被误用的完整正文。
            row["excerpt"] = row.pop("body")[:600]
            row.pop("images")
            rows.append(row)
    if latest:
        # Only the initial searchConnection is available. Rank before applying the caller's limit.
        rows.sort(key=lambda row: row["created_at"], reverse=True)
    return {"status_code": 0, "data": rows[:limit], "has_more": bool((connection.get("pageInfo") or {}).get("hasNextPage")),
            "adapter_version": ADAPTER_VERSION, "coverage": "first_page"}


def parse_detail(html, requested_url):
    wanted = canonical_url(requested_url)
    target = urlsplit(wanted)
    space_post = target.hostname != "www.quora.com"
    key = "answer" if "/answer/" in target.path else "post"
    entity = page_data(html, key, include_space_post=space_post)
    if space_post and (not isinstance(entity, dict) or entity.get("__typename") != "Post"):
        raise WorkerError("parse", "Quora Space 页面缺少目标文章")
    row = clean_entity(entity, detail=True)
    if row["url"] != wanted:
        raise WorkerError("parse", "Quora 返回内容与请求链接不一致")
    return {"content": row, "adapter_version": ADAPTER_VERSION}
