"""Quora 独立原生 Chrome：固定 NAS，网页 SSR 搜索与单条正文，禁止内部接口重放。"""
import asyncio
import json
import re
import time
from urllib.parse import urlencode, urlsplit, parse_qs

from . import quora
from .models import WorkerError
from .runtime import Session

PAGE_STATE = """() => ({
    logged_in: window.ansFrontendGlobals?.settings?.isLoggedIn,
    login_wall: document.title === 'Sign in to continue - Quora',
    title: document.title,
    ready: document.readyState
})"""


class QuoraSession(Session):
    platform = "quora"
    cookie_origin = "https://www.quora.com"

    def __init__(self, *args, **kwargs):
        # 初始运行容量，不宣称平台安全阈值；按实际内容文档和 GraphQL 请求记账。
        kwargs.setdefault("daily_limit", 100)
        kwargs.setdefault("window_limit", 60)
        super().__init__(*args, **kwargs)
        self.read_lock = asyncio.Lock()
        self.read_queued = 0

    def status(self):
        result = super().status()
        result["capabilities"] = {"browser_read": True, "browser_search": True, "pagination": False}
        result["queued_reads"] = self.read_queued
        result["recent_refusals"] = self.state.get("quora_refusals", [])
        return result

    @staticmethod
    def _request_type(request):
        u = urlsplit(request.url)
        if not (u.hostname == "quora.com" or (u.hostname or "").endswith(".quora.com")):
            return None
        if request.resource_type == "document":
            if u.path == "/search":
                return "search", "content"
            try:
                quora.canonical_url(request.url)
                return "read", "content"
            except WorkerError:
                return "read", "bootstrap"
        if u.path.startswith("/graphql/"):
            try:
                name = json.loads(request.post_data or "{}").get("queryName", "")
            except (ValueError, AttributeError):
                name = ""
            if name in ("SiteSearchBarQuery", "facebookAutoLogin_Query", "AskQuestionStepQuery"):
                return "search", "bootstrap"
            return ("search" if "Search" in name else "read"), "content"
        return None

    def any_params(self, request):
        return {} if self._request_type(request) is not None else None

    def content_params(self, request):
        info = self._request_type(request)
        return {} if info and info[1] == "content" else None

    def request_operation(self, request):
        return (self._request_type(request) or ("read", "bootstrap"))[0]

    def response_seen(self, response):
        super().response_seen(response)
        # 登录墙的文档 403 由 navigate 结合页面识别。后续拒绝单独留证，不能仅凭 403 宣称验证码。
        if "/graphql/" in urlsplit(response.url).path and self.any_params(response.request) is not None:
            challenged = response.headers.get("cf-mitigated") == "challenge"
            kind = "login" if response.status == 401 else "risk" if challenged or response.status == 429 else "denied" if response.status == 403 else None
            if kind:
                try:
                    payload = json.loads(response.request.post_data or "{}")
                    name = payload.get("queryName", "") if isinstance(payload, dict) else ""
                except ValueError:
                    name = ""
                name = name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,120}", name) else "unknown"
                operation, category = self._request_type(response.request)
                record = {"at": time.time(), "path": urlsplit(response.url).path, "status": response.status,
                          "query_name": name, "operation": operation, "category": category,
                          "active": self.active, "cf_challenge": challenged, "kind": kind}
                self.state["quora_refusals"] = (self.state.get("quora_refusals", []) + [record])[-10:]
                detail = "平台明确要求验证" if challenged else "平台请求频率限制" if response.status == 429 else "登录请求被拒绝" if kind == "login" else "尚未确认验证码或拒绝原因"
                self.budget_error = WorkerError(kind, f"Quora 请求被拒绝（HTTP {response.status}；{name}）；{detail}")
                self.pause(self.budget_error.message, kind)

    async def visible_verification(self):
        if not self.context:
            return False
        for page in self.context.pages:
            if await page.locator('iframe[src*="challenges.cloudflare.com"], iframe[src*="captcha"], #challenge-running, #challenge-stage').evaluate_all(
                "els=>els.some(e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>20&&r.height>20&&s.display!=='none'&&s.visibility!=='hidden'})"):
                self.page = page
                return True
        return False

    async def login_state(self):
        if not self.browser_alive():
            raise WorkerError("session", "Quora 专用 Chrome 已关闭或连接断开")
        host = urlsplit(self.page.url).hostname or ""
        if host != "quora.com" and not host.endswith(".quora.com"):
            raise WorkerError("session", "Quora 专用窗口已离开平台，请检查专用会话")
        state = await self.page.evaluate(PAGE_STATE)
        if await self.visible_verification():
            raise WorkerError("risk", "Quora 出现平台验证，请在专用窗口人工处理")
        if state.get("login_wall") or state.get("logged_in") is False:
            raise WorkerError("login", "Quora 要求登录，请在 Quora 专用窗口完成；CookieBridge 不恢复此会话")
        if state.get("logged_in") is not True:
            raise WorkerError("parse", "Quora 网页登录状态尚未就绪或结构变化")
        return {"logged_in": True, "source": "rendered_page"}

    async def navigate(self, url):
        self.phase("navigate_content")
        response = await self.page.goto(url, wait_until="domcontentloaded", timeout=24000)
        state = await self.page.evaluate(PAGE_STATE)
        # NAS 上实测登录墙返回 403；必须先认登录原因，不能统一称为风控。
        if state.get("login_wall") or state.get("logged_in") is False:
            raise WorkerError("login", "Quora 当前网络要求登录，请在专用 Chrome 完成登录")
        if await self.visible_verification():
            raise WorkerError("risk", "Quora 出现验证界面，请人工处理")
        status = response.status if response else 0
        if status in (403, 429):
            kind = "risk" if status == 429 or response.headers.get("cf-mitigated") == "challenge" else "denied"
            raise WorkerError(kind, f"Quora 拒绝页面请求（HTTP {status}）；" + ("平台限流或验证" if kind == "risk" else "尚未确认验证码或拒绝原因"))
        if status == 401:
            raise WorkerError("login", "Quora 登录已失效")
        if status in (404, 410):
            raise WorkerError("unavailable", "Quora 这条回答或文章已不存在")
        if status != 200:
            raise WorkerError("network", f"Quora 页面 HTTP {status}")
        await self.page.wait_for_function("() => typeof window.ansFrontendGlobals?.settings?.isLoggedIn === 'boolean'", timeout=5000)
        await self.login_state()
        return await self.page.content()

    async def load_homepage(self):
        # 首页 403 也保留拒绝 / 登录墙分类，冷启动不绕过原有保护。
        await self.navigate("https://www.quora.com/")

    async def wait_login_ready(self):
        await self.page.wait_for_function("() => typeof window.ansFrontendGlobals?.settings?.isLoggedIn === 'boolean'", timeout=8000)
        return await self.login_state()

    async def perform_search(self, req):
        await self.login_state()
        # URL 来自实际点击搜索／Past week；由普通浏览器导航，服务端正常返回 SSR。
        # 大于一周用首屏相关性结果，再由 Python 按回答创建时间严格过滤。
        params = {"q": req.query}
        if req.publish_days and req.publish_days <= 7:
            params["time"] = "week"
        html = await self.navigate("https://www.quora.com/search?" + urlencode(params))
        actual = urlsplit(self.page.url)
        if actual.path != "/search" or parse_qs(actual.query).get("q") != [req.query]:
            raise WorkerError("parse", "Quora 搜索页面与请求关键词不一致")
        self.phase("parse_search")
        return quora.parse_search(html, req.limit)

    async def search(self, req):
        return await self.run_action(req, lambda: self.perform_search(req), reserve=8, operation="search")

    async def perform_read(self, req):
        await self.login_state()
        html = await self.navigate(req.url)
        self.phase("parse_content")
        result = quora.parse_detail(html, req.url)
        result["content"]["language"] = await self.page.locator("html").get_attribute("lang") or ""
        return result

    async def read(self, req):
        if not req.wait:
            return await self.run_action(req, lambda: self.perform_read(req), reserve=8, operation="read")
        self.read_queued += 1
        acquired = False
        try:
            try:
                async with asyncio.timeout(60):
                    await self.read_lock.acquire()
                    acquired = True
                    while True:
                        self.check_paused(required=8, operation="read")
                        self.check_budget(8)
                        left = self.action_gap - (time.time() - self.state.get("last_started", 0))
                        if not self.busy and left <= 0:
                            break
                        await asyncio.sleep(0.25)
            except TimeoutError:
                raise WorkerError("gap", "Quora 报告读取排队超过 60 秒") from None
            return await self.run_action(req, lambda: self.perform_read(req), reserve=8, operation="read")
        finally:
            if acquired:
                self.read_lock.release()
            self.read_queued -= 1

    async def page_diagnostic(self, query):
        self.state["diagnostic"]["page"] = {"host": urlsplit(self.page.url).hostname,
                                              "search_page": urlsplit(self.page.url).path == "/search"}

    async def observe(self, req):
        raise WorkerError("unsupported", "Quora 使用网页 SSR，不支持旧响应观察模式")
