"""单平台单会话，固定 NAS 出网；登录态、预算及暂停状态持久化。"""
import asyncio
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import VERSION, native
from .douyin import FILTER_LABELS, matches, parse_response, any_search_params, content_search_params, search_params
from .models import WorkerError, validate_nas_proxy
from .capacity import check_memory, remote_rate
from .accounting import Accounting
from .lifecycle import BrowserLifecycle, LEGACY_IDLE_REASONS
from .douyin_recovery import DouyinRecovery


class Session(DouyinRecovery, BrowserLifecycle, Accounting):
    action_gap = 25
    platform = "dy"
    cookie_origin = "https://www.douyin.com"
    session_cookie_names = ("sessionid", "sessionid_ss")

    def __init__(self, root: Path, *, nas_proxy, daily_limit=None, window_limit=None):
        self.nas_proxy = validate_nas_proxy(nas_proxy)
        self.dy_search_hint = None
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        self.lockfile = (root / "worker.lock").open("a")
        try:
            fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lockfile.close()
            raise
        self.file = root / "state.json"
        self.state = json.loads(self.file.read_text()) if self.file.exists() else {"hits": [], "requests": []}
        self.state.setdefault("operations", {})
        # 旧版已能明确归类的搜索控件故障迁到操作层；风险、登录及未知暂停原样保留。
        if self.state.get("paused") and self.state.get("reason_kind") == "ui":
            phase = self.state.get("diagnostic", {}).get("phase")
            if phase in ("wait_search_input", "fill_search_input", "open_filter", "select_filter", "submit_search"):
                self.state["operations"]["search"] = {"paused": True, "kind": "ui", "error": self.state.get("reason", ""), "at": time.time()}
                self.state.update(paused=False, reason_kind="", reason="旧搜索控件故障已隔离")
        if self.state.get("paused"):
            self.state.setdefault("reason_kind", "session")
            if self.platform == "dy" and self.state.get("reason") == "人工对照结束，保持暂停，等待确认下一步":
                self.state["dy_manual_hold"] = True
        if not self.state.get("paused") or (self.state.get("reason_kind") == "session" and self.state.get("reason") in LEGACY_IDLE_REASONS):
            self.state.update(paused=False, reason_kind="", reason="浏览器按需启动，等待任务")
        if self.state.get("paused"):
            self.state.setdefault("first_fault", {"kind": self.state.get("reason_kind", "session"),
                "error": self.state.get("reason", ""), "source": "legacy_unknown", "operation": None, "at": None})
        self.save()
        # 当前 9 个抖音 / 11 个小红书关键词，兼顾完整监控、手动复测及报告读取。
        # 这里只限制请求容量；搜索节奏、动作间隔和平台验证暂停分别保持。
        self.daily_limit = daily_limit if daily_limit is not None else 160
        self.window_limit = window_limit if window_limit is not None else (32 if self.platform == "dy" else 24)
        self.context = self.page = self.playwright = None
        self.browser = self.native_process = None
        self.busy = False
        self.active = False
        self.budget_error = None
        self.protocol_guard_verified = False
        self.active_operation = None
        self.starting = False

    def save(self):
        temp = self.file.with_suffix(".tmp")
        temp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.chmod(temp, 0o600)
        temp.replace(self.file)

    def pause(self, reason, kind="session", operation=None, *, source="browser", evidence=None):
        if self.platform == "dy" and source == "manual":
            self.state["dy_manual_hold"] = True
        # 后台请求超出本地预算不能覆盖登录／验证等会话暂停，否则窗口到期会误恢复。
        if kind in ("rate", "quota") and self.state.get("paused") and self.state.get("reason_kind") not in ("rate", "quota"):
            return
        if operation and kind not in ("login", "risk", "denied", "remote_rate", "session", "rate", "quota"):
            self.state["operations"][operation] = {"paused": True, "kind": kind, "error": reason, "at": time.time()}
            self.save()
            return
        if not self.state.get("paused") or not self.state.get("first_fault"):
            # 已有旧暂停的时间、通道不能补造。
            existing = self.state.get("paused")
            observed_at = time.time()
            if evidence and evidence.get("initial") and not evidence.get("platform_refusal"):
                observed_at = evidence["initial"]["at"]
            self.state["first_fault"] = {
                "kind": self.state.get("reason_kind", "session") if existing else kind,
                "error": self.state.get("reason", "") if existing else reason,
                "source": "legacy_unknown" if existing else source,
                "operation": None if existing else (operation or self.active_operation),
                "at": None if existing else observed_at,
                **({"login_evidence": evidence} if evidence and not existing else {}),
            }
        self.state["fault_generation"] = self.state.get("fault_generation", 0) + 1
        self.state["fault_changed_at"] = time.time()
        self.state.update(paused=True, reason=reason, reason_kind=kind)
        self.save()

    def pause_error(self, error, operation=None):
        self.pause(error.message, error.kind, operation=operation)

    def record_remote_wait(self, fault):
        until = (fault or {}).get("retry_at", 0)
        if until > self.state.get("remote_wait_until", 0):
            self.state["remote_wait_until"] = until
            self.save()

    def check_remote_wait(self):
        until = self.state.get("remote_wait_until", 0)
        if until > time.time():
            raise WorkerError("remote_rate", "平台要求的 Retry-After 等待尚未结束", blocked=True,
                              fault={"cause": "remote_rate", "retry_at": until})

    def browser_alive(self):
        return bool(self.browser and self.browser.is_connected() and self.context
                    and self.page and not self.page.is_closed()
                    and self.native_process and self.native_process.poll() is None)

    def check_operation_paused(self, operation):
        fault = self.state["operations"].get(operation, {})
        if fault.get("paused"):
            raise WorkerError(fault["kind"], fault["error"], blocked=True, fault=fault)

    def check_paused(self, required=0, operation=None):
        if operation:
            self.check_paused(required)
            self.check_operation_paused(operation)
            return
        if not self.state["paused"]:
            return
        kind = self.state.get("reason_kind", "session")
        if kind in ("rate", "quota"):
            # 本地预算是有期限的等待；不要求重新登录，不清空请求记录。
            self.check_budget(required)
            self.state.update(paused=False, reason_kind="", reason="本地预算窗口已恢复")
            self.save()
            return
        raise WorkerError(kind, self.state["reason"], blocked=True, fault=self.state.get("first_fault"))

    async def login_state(self):
        if not self.browser_alive():
            raise WorkerError("session", "专用 Chrome 已关闭或连接断开，请重新打开专用会话")
        if await self.visible_verification():
            raise WorkerError("risk", "专用浏览器出现验证界面，请人工处理")
        cookies = await self.context.cookies(self.cookie_origin)
        if not any(c["name"] in self.session_cookie_names and c["value"] for c in cookies):
            raise WorkerError("login", "专用浏览器没有登录会话，请在专用窗口登录")
        return {"logged_in": True, "source": "dedicated_browser_session"}

    async def health(self, operation=None):
        self.check_paused(operation=operation)
        if self.busy:
            raise WorkerError("gap", "专用浏览器正在执行任务")
        if not self.browser_alive() or self.state.get("start_failure"):
            self.check_start_backoff()
            return {"logged_in": None, "source": "not_checked_browser_idle", **self.status()}
        try:
            login = await self.login_state()
        except WorkerError as e:
            if e.kind in ("login", "risk", "session"):
                self.pause_error(e, operation)
            raise
        return {**login, **self.status()}

    def operation_status(self, operation):
        try:
            self.check_paused(operation=operation)
            if not self.browser_alive() or self.state.get("start_failure"):
                self.check_start_backoff()
            self.check_budget(1)
        except WorkerError as e:
            return {"ok": False, "kind": e.kind, "error": e.message,
                    "blocked": e.blocked, "fault": e.fault,
                    "scope": "session" if e.kind in ("login", "risk", "denied", "remote_rate", "session", "rate", "quota") else operation}
        return {"ok": True, "kind": "", "error": "", "scope": operation,
                "state": self.lifecycle_status()["state"]}

    async def consume_http(self, req):
        # 同一事件循环内检查 + 扣账，无 await；拒绝重复票据以免调用方重发平台请求。
        self.check_paused(operation=req.operation)
        return self.charge_http_request(req)

    def charge_http_request(self, req):
        # HTTP 详情使用自己的 CookieBridge 登录态；正常关窗不启动 Chrome。
        # 登录 / 风控 / 未确认会话暂停仍由上面的 check_paused 统一保护。
        self.check_budget(1 if req.category in ("content", "health") else 0)
        now = time.time()
        ids = self.state["http_requests"] = [r for r in self.state.get("http_requests", []) if r[1] > now - 86400]
        if any(r[0] == req.request_id for r in ids):
            raise WorkerError("gap", "请求票据已使用，不重复发送")
        ids.append([req.request_id, now])
        self.charge("http", req.operation, req.category)
        return {"accepted": True}

    async def external_fault(self, req):
        # 兼容旧调用方：已有暂停不能被 HTTP 保护通知改写。
        if self.state.get("paused") and self.state.get("reason_kind") not in ("rate", "quota"):
            return self.status()
        reason = {"login": "HTTP 通道登录失效，请检查 CookieBridge，并确认专用会话",
                  "risk": "HTTP 通道要求验证，所有通道暂停；不换通道重试",
                  "session": "HTTP 调用方报告会话不可用"}[req.kind]
        if req.kind == "risk" and req.cause == "verify_check":
            reason = "抖音 HTTP 通道要求人工验证"
        self.pause(reason, req.kind, operation=req.operation, source="http")
        return self.status()

    def status(self):
        return {"version": VERSION, "platform": self.platform, "browser_open": self.browser_alive(),
                "capabilities": {"browser_read": self.platform == "xhs" or os.getenv("BROWSER_DY_DETAIL_CANDIDATE") == "1"},
                "browser_mode": "native_cdp", "request_interception": False,
                "lifecycle": self.lifecycle_status(),
                "external_protocol_guard": "verified" if self.protocol_guard_verified else "not_verified",
                "native_running": self.native_process is not None and self.native_process.poll() is None,
                "manual_search_blocked": False,
                "paused": self.state["paused"], "reason": self.state["reason"], "reason_kind": self.state.get("reason_kind", "session"), "busy": self.busy,
                "network": {"mode": "nas", "proxy_server": self.nas_proxy},
                "requests_today": self.today_count(), "daily_limit": self.daily_limit,
                "aux_requests_last_24h": len(self.state.get("aux_hits", [])),
                "window_limit": self.window_limit, "window_seconds": 600,
                "requests_window": sum(t > time.time() - 600 for t in self.state["hits"]),
                "operations": {op: self.operation_status(op) for op in ("search", "read")},
                "budget": self.costs(),
                "diagnostic": self.state.get("diagnostic", {}),
                "first_fault": self.state.get("first_fault") if self.state.get("paused") else None,
                "fault_generation": self.state.get("fault_generation", 0),
                "fault_changed_at": self.state.get("fault_changed_at") if self.state["paused"] else None,
                "recovery": self.state.get("dy_diagnosis") if self.platform == "dy" else None}

    def phase(self, name):
        diagnostic = self.state.setdefault("diagnostic", {})
        diagnostic["phase"] = name
        diagnostic.setdefault("phase_times", {})[name] = time.time()

    def any_params(self, request):
        return any_search_params(request.url)

    def content_params(self, request):
        from .douyin_detail import content_params
        detail = content_params(request.url)
        if detail is not None:
            return detail
        return content_search_params(request.url)

    def request_operation(self, request):
        return "search" if any_search_params(request.url) is not None else "read"

    def response_seen(self, response):
        if self.platform == "dy" and self.state.get("paused") and search_params(response.url) is not None:
            refused = response.status in (401, 403, 412, 429) or response.headers.get("cf-mitigated") == "challenge"
            if refused and self.page and response.request.frame == self.page.main_frame:
                self.dy_search_hint = None
                kind = {401: "login", 403: "denied", 429: "remote_rate"}.get(response.status, "risk")
                error = remote_rate(response.headers) if kind == "remote_rate" else WorkerError(kind, "抖音搜索收到新的拒绝或验证")
                if self.busy:
                    self.budget_error = error
                self.pause(error.message, error.kind, operation="search")
                if error.kind == "remote_rate":
                    self.record_remote_wait(error.fault)
        if not self.busy and self._dy_search_fault() and search_params(response.url) is not None:
            first = self.state["first_fault"]
            if first.get("at"):
                asyncio.create_task(self.observe_manual_result(response, self.state["fault_generation"], first["at"]))
        if self.active and response.request.resource_type == "document":
            u = urlsplit(response.url)
            documents = self.state.setdefault("diagnostic", {}).setdefault("documents", [])
            if len(documents) < 20:
                documents.append({"host": u.hostname, "status": response.status})
        if self.active and self.any_params(response.request) is not None:
            d = self.state.setdefault("diagnostic", {})
            d.setdefault("search_responses", []).append({"path": urlsplit(response.url).path, "status": response.status})

    def request_failed(self, request):
        if self.active:
            # 浏览器 failure 通常是 net::ERR_*，只允许此类代码进入诊断。
            import re
            code = re.search(r"net::ERR_[A-Z_]+", request.failure or "")
            failures = self.state.setdefault("diagnostic", {}).setdefault("network_errors", [])
            if len(failures) < 20:
                failures.append({"host": urlsplit(request.url).hostname, "type": request.resource_type,
                                 "error": code.group() if code else "request_failed"})

    def today_count(self):
        tz = timezone(timedelta(hours=8))
        day = datetime.now(tz).date()
        return sum(datetime.fromtimestamp(t, tz).date() == day for t in self.state["hits"])

    def check_budget(self, required=1):
        now = time.time()
        self.state["hits"] = [t for t in self.state["hits"] if t > now - 86400]
        daily = self.today_count()
        window = sum(t > now - 600 for t in self.state["hits"])
        if daily + required > self.daily_limit:
            midnight = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            raise WorkerError("quota", f"专用浏览器本地日预算不足（已用 {daily}/{self.daily_limit}，本次预留 {required}），次日额度恢复后再执行", fault={"cause": "local_budget", "retry_at": midnight.timestamp()})
        if window + required > self.window_limit:
            hits = sorted(t for t in self.state["hits"] if t > now - 600)
            due = hits[min(len(hits), window + required - self.window_limit) - 1] + 600 if hits else now + 600
            raise WorkerError("rate", f"专用浏览器本地滚动预算不足（10 分钟已用 {window}/{self.window_limit}，本次预留 {required}），等待窗口释放后再执行", fault={"cause": "local_budget", "retry_at": due})

    def request_seen(self, request):
        """被动记账，不 abort / route，不改变缓存或 Service Worker。

        人工搜索、网页预取、失败请求均计数；预算约束后续自动动作，不能撤回已发出的请求。
        """
        p = self.content_params(request)
        now = time.time()
        if p is None and self.any_params(request) is not None:
            self.charge("browser", self.request_operation(request), "auxiliary")
        if p is not None:
            self.charge("browser", self.request_operation(request))
            if self.active:
                d = self.state.setdefault("diagnostic", {})
                d["search_requests"] = d.get("search_requests", 0) + 1
                if p.get("offset", ["0"]) != ["0"]:
                    d["page_prefetch_requests"] = d.get("page_prefetch_requests", 0) + 1
            try:
                self.check_budget(required=0)
            except WorkerError as e:
                if not self.budget_error or self.budget_error.kind not in ("login", "risk", "denied", "remote_rate", "session"):
                    self.budget_error = e
                self.pause(e.message, e.kind)
            self.save()

    async def close_browser(self):
        self.protocol_guard_verified = False
        self.context = self.page = None
        if self.browser:
            browser, self.browser = self.browser, None
            try:
                cdp = await asyncio.wait_for(browser.new_browser_cdp_session(), 2)
                await asyncio.wait_for(cdp.send("Browser.close"), 2)
            except Exception:
                pass
        if self.playwright:
            driver, self.playwright = self.playwright, None
            try:
                await asyncio.wait_for(driver.stop(), 3)
            except Exception:
                pass
        if self.native_process:
            process, self.native_process = self.native_process, None
            try:
                await asyncio.to_thread(process.wait, timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait, timeout=2)

    async def visible_verification(self):
        """只识别可见验证容器，不求解或点击；隐藏的 SDK 预加载不算验证。"""
        if not self.context:
            return False
        for page in self.context.pages:
            try:
                visible = await page.locator('[id*="captcha"], [class*="captcha_verify"], iframe[src*="captcha"]').evaluate_all(
                    "els => els.some(e => {const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>20&&r.height>20&&s.visibility!=='hidden'&&s.display!=='none'})")
                if visible:
                    self.page = page
                    return True
            except Exception:
                continue
        return False

    async def page_diagnostic(self, query):
        """故障现场只保留结构与布尔值，不记录输入值、cookies、签名 URL 或正文。"""
        pages = []
        if self.context:
            for page in self.context.pages:
                if page.is_closed():
                    continue
                u = urlsplit(page.url)
                item = {"host": u.hostname, "search_page": "/search/" in u.path}
                pages.append(item)
                item.update(await page.evaluate("""query => ({
                    ready: document.readyState,
                    visibility: document.visibilityState,
                    focused: document.hasFocus(),
                    search_inputs: document.querySelectorAll('input[data-e2e="searchbar-input"]').length,
                    hydrated_input: [...document.querySelectorAll('input[data-e2e="searchbar-input"]')].some(e=>Object.keys(e).some(k=>k.startsWith('__reactProps$')&&typeof e[k].onChange==='function')),
                    input_matches: [...document.querySelectorAll('input[data-e2e="searchbar-input"]')].some(e=>e.value===query),
                    video_links: document.querySelectorAll('a[href*="/video/"]').length,
                    visible_filter: [...document.querySelectorAll('span,button,div')].some(e=>e.textContent==='筛选'&&e.getBoundingClientRect().width>0)
                })""", query))
        self.state["diagnostic"]["pages"] = pages

    async def resume(self, operation=None):
        self.check_remote_wait()
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        await self.login_state()
        if operation:
            self.check_paused()
            self.state["operations"].pop(operation, None)
        else:
            self.state["last_fault"] = self.state.pop("first_fault", None)
            self.state.pop("dy_manual_hold", None)
            self.state.update(paused=False, reason_kind="", reason="会话已确认；操作暂停需分别确认恢复")
        self.save()
        return self.status()

    async def capture(self, action, query, days, timeout_ms=30000, *, latest=False):
        # 页面可能打开结果页新标签，捕获整个专用 context 的响应。
        started = time.time()
        origin = self.page
        async with self.context.expect_event("response", predicate=lambda r: matches(r.url, query, days, latest=latest), timeout=timeout_ms) as pending:
            await action()
            self.phase("wait_search_response")
        response = await pending.value
        page = response.frame.page
        if response.headers.get("cf-mitigated") == "challenge":
            raise WorkerError("risk", "抖音搜索返回验证页面，请人工检查")
        if response.status == 429 and response.headers.get("cf-mitigated") != "challenge":
            raise remote_rate(response.headers)
        if response.status == 403 and response.headers.get("cf-mitigated") != "challenge":
            raise WorkerError("denied", "抖音网页拒绝请求（HTTP 403），原因待核查")
        if response.status in (401, 403, 412, 429):
            raise WorkerError("login" if response.status == 401 else "risk", "抖音拒绝浏览器搜索，请人工检查")
        if response.status != 200:
            raise WorkerError("network", "抖音搜索 HTTP 响应异常")
        if self.platform == "dy" and self.state.get("dy_diagnosis", {}).get("status") == "running":
            if (response.frame != page.main_frame or not await self._fresh_response(response, started)
                    or (page != origin and await page.opener() != origin)):
                raise WorkerError("gap", "本次诊断未取得原工作页发起的新鲜响应，保持暂停", blocked=True)
        self.page = page
        raw = await response.body()
        self.state["diagnostic"]["response"] = {"bytes": len(raw), "content_type": response.headers.get("content-type", "")}
        if len(raw) > 10 * 1024 * 1024:
            raise WorkerError("parse", "抖音搜索响应超过大小上限")
        try:
            return parse_response(raw, 20)
        except WorkerError as e:
            if e.kind == "parse":
                # 仅保留最近一次解析故障，私有诊断文件不随代码同步，不记录 headers/cookies。
                path = self.root / "last-parse-response.bin"
                path.write_bytes(raw)
                path.chmod(0o600)
            raise

    async def search_input(self):
        """SSR 输入框出现不等于 React 已绑定事件；过早 fill 会在 hydration 时被清空。"""
        if urlsplit(self.page.url).path.rstrip("/") != "/jingxuan":
            self.phase("navigate_home")
            await self.page.goto("https://www.douyin.com/jingxuan", wait_until="domcontentloaded", timeout=15000)
        self.phase("wait_search_input")
        await self.page.wait_for_function("""() => {
            const e=document.querySelector('input[data-e2e="searchbar-input"]');
            return e && Object.keys(e).some(k=>k.startsWith('__reactProps$') && typeof e[k].onChange==='function');
        }""", timeout=10000, polling=100)
        return self.page.locator('input[data-e2e="searchbar-input"]')

    async def observe(self, req):
        """人工搜索对照：60 秒窗口，只监听，不操作页面；结束后保持暂停。"""
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        if not self.context or not self.page or self.page.is_closed():
            raise WorkerError("login", "请先打开专用浏览器")
        self.busy, self.active, self.budget_error = True, True, None
        self.state["diagnostic"] = {"phase": "manual_observation", "search_requests": 0}
        async def no_action():
            pass
        try:
            result = await self.capture(no_action, req.query, req.publish_days, timeout_ms=60000)
            self.phase("manual_complete")
            return result
        except WorkerError as e:
            self.pause(e.message, e.kind)
            raise
        except asyncio.CancelledError:
            self.pause("人工观察已取消；浏览器仍可正常人工使用")
            raise
        except Exception as e:
            raise WorkerError("network", "人工观察窗口内未捕获目标搜索响应；浏览器未被拦截") from e
        finally:
            self.active, self.busy = False, False
            self.pause("人工对照结束，保持暂停，等待确认下一步", source="manual")

    async def perform_search(self, req):
        # 通过页面搜索框提交，不直接跳结果 URL（后者可能是服务端首屏渲染）。
        search_input = await self.search_input()
        self.phase("fill_search_input")
        await search_input.fill(req.query, timeout=5000)
        self.phase("submit_search")
        result = await self.capture(lambda: self.page.get_by_role("button", name="搜索", exact=True).click(delay=100, timeout=5000), req.query, 0)
        if req.latest or req.publish_days:
            if self.budget_error:
                raise self.budget_error
            self.check_budget(required=2)
            self.phase("open_filter")
            await self.page.mouse.move(0, 0)
            await self.page.get_by_text("筛选", exact=True).hover(timeout=5000)
            # 只切换一次首屏。按最新发布检索时，时间窗口由调用方按发布日期复核。
            option = self.page.get_by_text("最新发布" if req.latest else FILTER_LABELS[req.publish_days], exact=True)
            await option.wait_for(state="visible", timeout=5000)
            self.phase("select_filter")
            result = await self.capture(
                lambda: option.click(timeout=5000), req.query, 0 if req.latest else req.publish_days, latest=req.latest,
            )
        return result

    async def search(self, req):
        if self.platform == "dy" and not req.latest and self.can_verify_dy_business_search(req):
            result = await self.verify_dy_business_search(req)
        else:
            reserve = (6 if self.platform == "dy" else 4) if req.publish_days or req.latest else 2
            result = await self.run_action(req, lambda: self.perform_search(req), reserve=reserve)
        result["data"] = result["data"][:req.limit]
        return result

    async def action_auth_error(self):
        try:
            if await asyncio.wait_for(self.visible_verification(), 1):
                return WorkerError("risk", "专用浏览器出现验证界面，请人工处理")
        except asyncio.TimeoutError:
            pass
        return None

    async def run_action(self, req, action, *, reserve, operation="search", check_access=None):
        check = check_access or self.check_paused
        if self.busy:
            raise WorkerError("gap", "浏览器正在执行任务")
        check(required=reserve, operation=operation)
        # 原生页面实测每屏会预取一页：首屏预留 2 次；筛选小红书预留 4 次，抖音加额外余量预留 6 次。
        # 这是动作前的保守检查；实际请求仍由 request_seen 被动逐条记账。
        self.check_budget(required=reserve)
        check_memory()
        now = time.time()
        self.state["requests"] = [r for r in self.state["requests"] if r[1] > now - 86400]
        if any(r[0] == req.request_id for r in self.state["requests"]):
            raise WorkerError("gap", "这个请求已执行或中断，不重复发送")
        if now - self.state.get("last_started", 0) < self.action_gap:
            raise WorkerError("gap", "浏览器动作间隔未到（搜索或详情读取），请等待后再执行")
        self.state["requests"].append([req.request_id, now])
        self.state["last_started"] = now
        self.state["diagnostic"] = {"phase": "navigate", "search_requests": 0}
        self.save()
        self.busy, self.active, self.budget_error = True, True, None
        self.active_operation = operation
        try:
            # 原窗口复核的调用方已核对窗口身份，不能在它消失后拉起新窗口。
            if check_access is None:
                await self.ensure_browser()
            check(required=reserve, operation=operation)
            self.check_budget(required=reserve)
            async with asyncio.timeout(38):
                result = await action()
                if self.budget_error:
                    raise self.budget_error
                self.phase("complete")
                self.save()
                return result
        except WorkerError as e:
            if e.kind in ("risk", "denied", "remote_rate", "login", "parse", "ui", "network"):
                self.pause_error(e, operation)
                if e.kind == "remote_rate":
                    self.record_remote_wait(e.fault)
                if e.kind == "remote_rate" and e.fault and self.state.get("first_fault", {}).get("kind") == e.kind:
                    self.state["first_fault"].update(e.fault)
                    self.save()
            elif e.kind == "session" and self.browser_alive() and not self.state.get("start_failure"):
                self.pause(e.message, e.kind)
            raise
        except asyncio.CancelledError:
            self.pause("调用方取消或断开，任务已停止")
            await self.close_browser()
            raise
        except Exception as e:
            self.state["diagnostic"]["exception"] = type(e).__name__
            phase = self.state["diagnostic"].get("phase", "unknown")
            auth_error = await self.action_auth_error()
            try:
                await asyncio.wait_for(self.page_diagnostic(getattr(req, "query", "")), 1)
            except Exception:
                self.state["diagnostic"]["page_inspection"] = "unavailable"
            error = auth_error or self.budget_error or WorkerError(
                "ui" if phase in ("wait_search_input", "fill_search_input", "open_filter", "select_filter", "submit_search") else "network",
                f"专用浏览器操作失败（{phase}，{type(e).__name__}），请检查页面控件或遮挡")
            if not self.browser_alive() and error.kind not in ("risk", "denied", "remote_rate", "login"):
                # 本次请求可能已发送，明确失败且不重放；下一条新任务才重建。
                error = WorkerError("session", "任务途中专用 Chrome 已关闭或断开，本次中止；下次任务按需打开")
            else:
                self.pause_error(error, operation)
            # 只暂停自动任务，保留页面供人工观察；断连取消自动任务仍关闭专用浏览器。
            raise error from e
        finally:
            self.active, self.busy = False, False
            self.active_operation = None

    async def read(self, req):
        from .douyin_detail import perform_read
        if os.getenv("BROWSER_DY_DETAIL_CANDIDATE") != "1":
            raise WorkerError("unsupported", "抖音浏览器详情候选未启用")
        return await self.run_action(req, lambda: perform_read(self, req), reserve=4, operation="read")

    async def close(self):
        await self.close_browser()
        self.lockfile.close()
