"""小红书独立会话；先建立原生浏览器人工基线，再验收网页适配。"""
import json
from urllib.parse import urlsplit

from .models import WorkerError
from .runtime import Session


class XhsSession(Session):
    platform = "xhs"
    cookie_origin = "https://www.xiaohongshu.com"
    session_cookie_names = ("web_session",)

    def any_params(self, request):
        u = urlsplit(request.url)
        if u.hostname == "edith.xiaohongshu.com" and u.path.startswith("/api/sns/web/") and "/search/" in u.path:
            return {}
        return self.content_params(request)

    def content_params(self, request):
        u = urlsplit(request.url)
        if u.hostname != "edith.xiaohongshu.com":
            return None
        if u.path not in ("/api/sns/web/v1/search/notes", "/api/sns/web/v1/feed", "/api/sns/web/v2/comment/page"):
            return None
        try:
            body = json.loads(request.post_data or "{}")
            page = body.get("page", 1)
        except (ValueError, TypeError, AttributeError):
            page = 1
        return {"offset": ["0" if page == 1 else "1"]}

    async def search(self, req):
        raise WorkerError("parse", "小红书网页适配尚未验收，自动搜索未启用")

    async def observe(self, req):
        raise WorkerError("parse", "小红书先进行人工基线，不使用抖音响应协议")
