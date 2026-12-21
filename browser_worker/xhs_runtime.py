"""小红书原生 Chrome：网页搜索、筛选、详情与页面登录状态共用独立会话。"""
import asyncio
import re
import time
from urllib.parse import urlencode, urlsplit
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from . import native, xhs
from .capacity import remote_rate
from .models import WorkerError
from .runtime import Session
from .xhs_read_recovery import XhsReadRecovery
from .xhs_login import XhsLoginRecovery

READ_QUEUE_TIMEOUT = 60


class XhsSession(XhsLoginRecovery, XhsReadRecovery, Session):
    platform = "xhs"
    cookie_origin = "https://www.xiaohongshu.com"
    session_cookie_names = ("web_session",)

    def __init__(self, *args, **kwargs):
        self.response_tasks = set()
        self.read_lock = asyncio.Lock()
        self.read_queued = 0
        self.login_lock = asyncio.Lock()
        self.login_rechecking = False
        self.last_login_page = self.last_login_sample = None
        super().__init__(*args, **kwargs)
        self.migrate_read_timeout()

    def status(self):
        return {**super().status(), "queued_reads": self.read_queued}

    def any_params(self, request):
        return xhs.any_params(request)

    def content_params(self, request):
        return xhs.content_params(request)

    def request_operation(self, request):
        return "search" if xhs.is_search(request) or "/search/" in urlsplit(request.url).path else "read"

    def response_seen(self, response):
        super().response_seen(response)
        request = response.request
        rejected_page = (getattr(request, "resource_type", None) == "document"
                         and urlsplit(request.url).hostname == "www.xiaohongshu.com"
                         and self.page and request.frame == self.page.main_frame
                         and (response.status in (401, 403, 412, 429, 461, 471) or response.headers.get("cf-mitigated") == "challenge"))
        if rejected_page or self.content_params(request) is not None:
            task = asyncio.create_task(self.inspect_response(response))
            self.response_tasks.add(task)
            task.add_done_callback(self.response_tasks.discard)

    async def inspect_response(self, response):
        # 预取 / 评论拒绝也暂停后续任务；不主动补发请求。
        try:
            self.check_http(response)
            if xhs.is_detail_page(response.request):
                return  # SSR 详情计入预算；HTML 内的笔记和登录状态由 perform_read 检查。
            raw = await asyncio.wait_for(response.body(), 10)
            if len(raw) > 10 * 1024 * 1024:
                raise WorkerError("parse", "小红书响应超过大小上限")
            xhs.payload_of(raw)
        except WorkerError as error:
            if error.kind in ("login", "risk", "denied", "remote_rate", "parse"):
                if error.kind in ("login", "risk", "denied", "remote_rate") or self.active_operation == self.request_operation(response.request):
                    self.budget_error = error
                if error.kind == "remote_rate":
                    self.record_remote_wait(error.fault)
                refusal = (error.fault or {}).get("platform_refusal")
                if refusal:
                    refusal.setdefault("http_status", response.status)
                operation = self.request_operation(response.request) if getattr(response, "request", None) else self.active_operation
                self.pause_error(error, operation)
                first = self.state.get("first_fault")
                evidence = (error.fault or {}).get("login_evidence") or {}
                if refusal and first and evidence.get("platform_refusal") is refusal and self.browser_alive():
                    # 拒绝立即生效。原页仍可读时，补记此刻的页面信号，不保存 URL 或 Cookie。
                    try:
                        sample = await asyncio.wait_for(self.page_login_sample(self.page), 1)
                    except Exception:
                        return
                    if self.state.get("first_fault") is first:
                        evidence.setdefault("at_refusal", sample)
                        self.save()
        except (Exception, asyncio.CancelledError):
            return  # 不记录可能带 token 的异常原文。

    @staticmethod
    def check_http(response):
        refusal = {"platform_refusal": {"http_status": response.status}}
        if getattr(response, "headers", {}).get("cf-mitigated") == "challenge":
            refusal["platform_refusal"]["challenge"] = True
            raise WorkerError("risk", "小红书网页明确要求人工验证", fault=refusal)
        if response.status == 401:
            raise WorkerError("login", "小红书网页明确要求重新登录（HTTP 401）", fault=refusal)
        if response.status == 429:
            error = remote_rate(getattr(response, "headers", {}))
            error.fault.update(refusal)
            raise error
        if response.status == 403:
            raise WorkerError("denied", "小红书网页拒绝请求（HTTP 403），原因待核查", fault=refusal)
        if response.status in (412, 461, 471):
            raise WorkerError("risk", "小红书网页拒绝请求或要求人工验证", fault=refusal)
        if response.status != 200:
            raise WorkerError("network", "小红书网页响应 HTTP 异常")

    async def close_browser(self):
        tasks = list(self.response_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await super().close_browser()

    async def settle_responses(self):
        # 等已收到的预取 / 评论响应检查结束，避免主响应成功掩盖同时发生的拒绝。
        if self.response_tasks:
            await asyncio.gather(*list(self.response_tasks))
        if self.budget_error:
            raise self.budget_error

    async def wait_login_ready(self):
        try:
            await self.page.wait_for_function("() => {const v=window.__INITIAL_STATE__?.user?.loggedIn;return typeof(v?.__v_isRef?v.value:v)==='boolean'}", timeout=8000)
        except PlaywrightTimeoutError:
            pass  # 没有渲染登录标记也要取首次页面证据。
        return await self.login_state()

    async def visible_verification(self):
        if not self.context:
            return False
        for page in self.context.pages:
            if await page.locator('[id*="captcha"], [class*="captcha_verify"], iframe[src*="captcha"]').evaluate_all(
                    "els=>els.some(e=>{const r=e.getBoundingClientRect();return r.width>20&&r.height>20&&"
                    "e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})&&!e.closest('[aria-hidden=true]')})"):
                return True
        return False

    async def page_diagnostic(self, query):
        if self.page and not self.page.is_closed():
            self.state["diagnostic"]["page"] = await self.page.evaluate("""query=>({
                ready:document.readyState, cards:document.querySelectorAll('section.note-item').length,
                input_matches:[...document.querySelectorAll('input,textarea')].some(e=>e.value===query&&e.getBoundingClientRect().width>0),
                filters:[...document.querySelectorAll('.filter')].map(e=>({
                    visible:e.getBoundingClientRect().width>0, ai:e.classList.contains('ai-chat-filter'),
                    label_matches:e.textContent.trim()==='筛选'}))
            })""", query)

    async def capture(self, action, query, days, timeout_ms=30000, *, latest=False):
        async with self.context.expect_event("response", predicate=lambda r: xhs.matches(r.request, query, days, latest=latest), timeout=timeout_ms) as pending:
            await action()
            self.phase("wait_search_response")
        response = await pending.value
        self.page = response.frame.page
        self.check_http(response)
        raw = await response.body()
        self.state["diagnostic"]["response"] = {"bytes": len(raw), "content_type": response.headers.get("content-type", "")}
        if len(raw) > 10 * 1024 * 1024:
            raise WorkerError("parse", "小红书搜索响应超过大小上限")
        try:
            result = xhs.parse_search(raw)
            pages = self.state["diagnostic"].setdefault("search_pages", {})
            pages["latest" if latest else str(days)] = {"notes": len(result["data"]), "skipped_cards": result["skipped_cards"]}
            return result
        except WorkerError as error:
            refusal = (error.fault or {}).get("platform_refusal")
            if refusal:
                refusal.setdefault("http_status", response.status)
            if error.kind == "parse":
                path = self.root / "last-parse-response.bin"
                path.write_bytes(raw)
                path.chmod(0o600)
            raise

    def filter_trigger(self):
        # 真实页面有 .filter 与 .filter.ai-chat-filter 两种结构；按可见入口文字唯一定位。
        # 保留 strict 检查，重复 / 缺失 / 遮挡均报 UI 故障，不用 first() 掩盖歧义。
        return self.page.locator('.filter:visible').filter(has_text=re.compile(r"^筛选$"))

    async def perform_search(self, req):
        await self.login_state()
        if urlsplit(self.page.url).path != "/explore":
            await self.page.goto(native.PLATFORMS["xhs"][1], wait_until="domcontentloaded", timeout=15000)
        # 大屏为新 AI 搜索框，小屏为普通框；只操作已观察到的实际可见控件。
        field = self.page.locator('#search-input-in-feeds:visible, #search-input-ai:visible, #search-input:visible')
        await field.wait_for(state="visible", timeout=10000)
        await self.page.wait_for_function("() => {const v=window.__INITIAL_STATE__?.user?.loggedIn;return typeof(v?.__v_isRef?v.value:v)==='boolean'}", timeout=5000)
        await self.login_state()
        await field.fill(req.query, timeout=5000)
        self.phase("submit_search")
        result = await self.capture(lambda: field.press("Enter", timeout=5000), req.query, 0)
        if req.latest or req.publish_days:
            if self.budget_error:
                raise self.budget_error
            self.check_budget(required=2)
            self.phase("open_filter")
            try:
                await self.page.mouse.move(0, 0)
                await self.filter_trigger().hover(timeout=5000)
                label = "最新" if req.latest else xhs.FILTER_LABELS[req.publish_days]
                option = self.page.locator('.tags:not([aria-hidden="true"])').filter(has_text=re.compile("^" + re.escape(label) + "$"))
                self.phase("select_filter")
                result = await self.capture(lambda: option.click(delay=100, timeout=5000), req.query,
                                            0 if req.latest else req.publish_days, latest=req.latest)
                result["filter_applied"] = not req.latest
                await self.page.mouse.move(0, 0)
            except PlaywrightTimeoutError:
                phase = self.state["diagnostic"]["phase"]
                if phase in ("open_filter", "select_filter"):
                    self.state["diagnostic"]["first_page_candidates"] = len(result.get("data", []))
                if req.latest or not req.allow_partial or phase not in ("open_filter", "select_filter"):
                    raise
                await self.settle_responses()
                await self.login_state()
                self.check_paused()
                if self.budget_error:
                    raise self.budget_error
                self.pause(f"筛选控件超时（{phase}）", "ui", operation="search")
                result = {**result, "coverage": "first_page_only", "filter_applied": False}
        await self.settle_responses()
        return result

    async def read(self, req):
        if not req.wait:
            return await self.run_action(req, lambda: self.perform_read(req), reserve=4, operation="read")
        # 只等本地调度条件，不重复请求平台；风控、登录及预算失败仍立即返回。
        self.read_queued += 1
        acquired = False
        try:
            try:
                async with asyncio.timeout(READ_QUEUE_TIMEOUT):
                    await self.read_lock.acquire()
                    acquired = True
                    while True:
                        if self.report_may_recheck(req):
                            self.check_remote_wait()
                            self.check_operation_paused("read")
                        else:
                            self.check_paused(required=4, operation="read")
                        self.check_budget(required=4)
                        left = self.action_gap - (time.time() - self.state.get("last_started", 0))
                        if not self.busy and left <= 0:
                            break
                        await asyncio.sleep(min(0.25, left) if not self.busy and left > 0 else 0.25)
            except TimeoutError as e:
                raise WorkerError("gap", "小红书报告读取排队超过 60 秒，请稍后重试") from e
            if self.report_may_recheck(req):
                return await self.verify_report_read(req)
            # 等待预算与执行预算分开；进入 run_action 后沿用 38 秒上限及断连取消。
            return await self.run_action(req, lambda: self.perform_read(req), reserve=4, operation="read")
        finally:
            if acquired:
                self.read_lock.release()
            self.read_queued -= 1

    async def perform_read(self, req, *, login_checked=False):
        if not login_checked:
            await self.login_state()
        # 每篇进入自己的完整详情页，不依赖当前搜索卡片、残留详情弹层或点击位置。
        # 仍由原生网页发请求；只导航一次，不在超时后重复点击或换通道。
        self.phase("navigate_note")
        suffix = "?" + urlencode({"xsec_token": req.xsec_token, "xsec_source": "pc_search"}) if req.xsec_token else ""
        try:
            response = await self.page.goto(f"https://www.xiaohongshu.com/explore/{req.note_id}" + suffix,
                                           wait_until="domcontentloaded", timeout=20000)
        except PlaywrightTimeoutError as error:
            auth_error = await self.action_auth_error()
            if auth_error:
                raise auth_error
            if self.budget_error:
                raise self.budget_error
            try:
                await asyncio.wait_for(self.page_diagnostic(""), 1)
            except Exception:
                self.state["diagnostic"]["page_inspection"] = "unavailable"
            raise WorkerError("network", "小红书详情页面加载超时（navigate_note），将短暂退避后恢复尝试") from error
        if response:
            self.check_http(response)
        self.phase("read_note")
        # 网页先把搜索卡片放进详情 map（已有 noteId，但 time=0、正文/图片未加载）。
        # 不能只等 id 出现，否则会把占位卡当成一篇空正文成功返回。
        await self.page.wait_for_function("""id=>{const v=window.__INITIAL_STATE__?.note?.noteDetailMap;
            const m=v?.__v_isRef?v.value:v,n=m?.[id]?.note;
            return n?.noteId===id&&Number(n.time)>0&&typeof n.desc==='string';}""", arg=req.note_id, timeout=12000)
        await self.login_state()
        try:
            await self.page.wait_for_function("""id=>{const v=window.__INITIAL_STATE__?.note?.noteDetailMap;
                const m=v?.__v_isRef?v.value:v;return m?.[id]?.comments?.firstRequestFinish;}""", arg=req.note_id, timeout=2000)
        except PlaywrightTimeoutError:
            pass  # 不为评论追加请求；拒绝响应另由被动监听器处理。
        data = await self.page.evaluate("""id=>{const v=window.__INITIAL_STATE__?.note?.noteDetailMap;
            const m=v?.__v_isRef?v.value:v,n=m[id];return {note:n.note,comments:n.comments?.list||[]};}""", req.note_id)
        note = xhs.clean_note(data["note"], detail=True, media_only=req.media_only)
        if note["note_id"] != req.note_id:
            raise WorkerError("parse", "小红书页面笔记与请求不匹配")
        await self.settle_responses()
        return {"note": note, "comments": xhs.clean_comments(data["comments"]), "adapter_version": xhs.ADAPTER_VERSION}
