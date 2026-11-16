"""单平台单会话，固定 NAS 出网；登录态、预算及暂停状态持久化。"""
import asyncio
import fcntl
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import VERSION
from .douyin import FILTER_LABELS, matches, parse_response, any_search_params, content_search_params
from .models import WorkerError, validate_nas_proxy


class Session:
    def __init__(self, root: Path, *, nas_proxy, channel="chrome", headless=False, daily_limit=40, window_limit=12):
        self.nas_proxy = validate_nas_proxy(nas_proxy)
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
        self.state.update(paused=True, reason="进程启动，等待人工登录确认")
        self.save()
        self.channel, self.headless = channel, headless
        self.daily_limit, self.window_limit = daily_limit, window_limit
        self.context = self.page = self.playwright = None
        self.busy = False
        self.active = False
        self.route_error = None

    def save(self):
        temp = self.file.with_suffix(".tmp")
        temp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.chmod(temp, 0o600)
        temp.replace(self.file)

    def pause(self, reason):
        self.state.update(paused=True, reason=reason)
        self.save()

    def status(self):
        return {"version": VERSION, "platform": "dy", "browser_open": self.context is not None,
                "paused": self.state["paused"], "reason": self.state["reason"], "busy": self.busy,
                "network": {"mode": "nas", "proxy_server": self.nas_proxy},
                "requests_today": self.today_count(), "daily_limit": self.daily_limit,
                "aux_requests_last_24h": len(self.state.get("aux_hits", [])),
                "window_limit": self.window_limit, "window_seconds": 600,
                "diagnostic": self.state.get("diagnostic", {})}

    def phase(self, name):
        self.state.setdefault("diagnostic", {})["phase"] = name

    def response_seen(self, response):
        if self.active and response.request.resource_type == "document":
            u = urlsplit(response.url)
            documents = self.state.setdefault("diagnostic", {}).setdefault("documents", [])
            if len(documents) < 20:
                documents.append({"host": u.hostname, "status": response.status})
        if self.active and any_search_params(response.url) is not None:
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

    def consume(self):
        now = time.time()
        self.state["hits"] = [t for t in self.state["hits"] if t > now - 86400]
        if self.today_count() >= self.daily_limit or sum(t > now - 600 for t in self.state["hits"]) >= self.window_limit:
            raise WorkerError("rate", "浏览器搜索请求预算已用完")
        self.state["hits"].append(now)
        self.save()  # 出网前持久化，失败请求也计数

    async def route(self, route):
        p = content_search_params(route.request.url)
        if p is None and any_search_params(route.request.url) is not None:
            # 热搜 / 输入建议是网页初始化依赖，暂停采集时也不拦截，避免制造“网络问题”。
            now = time.time()
            self.state["aux_hits"] = [t for t in self.state.get("aux_hits", []) if t > now - 86400] + [now]
            self.save()
        if p is not None:
            # 手动登录阶段和翻页均不允许后台发起搜索。
            if not self.active or p.get("offset", ["0"]) != ["0"]:
                if self.active:
                    self.state.setdefault("diagnostic", {}).setdefault("blocked_searches", []).append(
                        {"path": urlsplit(route.request.url).path, "reason": "nonzero_offset"})
                await route.abort()
                return
            try:
                self.consume()
                d = self.state.setdefault("diagnostic", {})
                d["search_requests"] = d.get("search_requests", 0) + 1
            except WorkerError as e:
                self.route_error = e
                await route.abort()
                return
        await route.continue_()

    async def close_browser(self):
        if self.context:
            context, self.context, self.page = self.context, None, None
            await context.close()
        if self.playwright:
            driver, self.playwright = self.playwright, None
            await driver.stop()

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
                    search_inputs: document.querySelectorAll('input[data-e2e="searchbar-input"]').length,
                    input_matches: [...document.querySelectorAll('input[data-e2e="searchbar-input"]')].some(e=>e.value===query),
                    video_links: document.querySelectorAll('a[href*="/video/"]').length,
                    visible_filter: [...document.querySelectorAll('span,button,div')].some(e=>e.textContent==='筛选'&&e.getBoundingClientRect().width>0)
                })""", query))
        self.state["diagnostic"]["pages"] = pages

    async def open(self):
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        self.busy = True
        try:
            self.pause("等待人工登录或验证，并确认恢复")
            if self.context and self.page and not self.page.is_closed():
                return {**self.status(), "busy": False}
            await self.close_browser()
            from playwright.async_api import async_playwright
            self.playwright = await async_playwright().start()
            self.context = await self.playwright.chromium.launch_persistent_context(
                str(self.root / "profile"), channel=self.channel, headless=self.headless,
                proxy={"server": self.nas_proxy}, viewport={"width": 1440, "height": 1000}, chromium_sandbox=True,
                service_workers="block",  # 防止 SW 请求绕过预算和到期检查
            )
            await self.context.route("**/*", self.route)
            self.context.on("response", self.response_seen)
            self.context.on("requestfailed", self.request_failed)
            self.page = await self.context.new_page()
            for old in self.context.pages:
                if old != self.page:
                    await old.close()
            await self.page.goto("https://www.douyin.com/jingxuan", wait_until="domcontentloaded", timeout=30000)
            self.state.setdefault("diagnostic", {})["inputs"] = await self.page.locator("input").evaluate_all(
                "els => els.map(e => ({placeholder:e.getAttribute('placeholder'), e2e:e.getAttribute('data-e2e'), type:e.type, react_events:Object.keys(e).filter(k=>k.startsWith('__reactProps$')).flatMap(k=>Object.keys(e[k]).filter(n=>n.startsWith('on')))}))")
            self.save()
            return {**self.status(), "busy": False}
        except BaseException:
            await self.close_browser()
            raise
        finally:
            self.busy = False

    async def resume(self):
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        if not self.context or not self.page or self.page.is_closed():
            raise WorkerError("login", "请先打开专用浏览器")
        # 这里只验证会话存在；cookie 存在不是登录有效的证明，真实搜索仍检查拒绝响应。
        cookies = await self.context.cookies("https://www.douyin.com")
        if not any(c["name"] in ("sessionid", "sessionid_ss") and c["value"] for c in cookies):
            raise WorkerError("login", "专用浏览器还没有登录会话")
        self.state.update(paused=False, reason="人工确认已完成；待真实请求验证")
        self.save()
        return self.status()

    async def capture(self, action, query, days, timeout_ms=30000):
        # 页面可能打开结果页新标签，捕获整个专用 context 的响应。
        async with self.context.expect_event("response", predicate=lambda r: matches(r.url, query, days), timeout=timeout_ms) as pending:
            await action()
        response = await pending.value
        self.page = response.frame.page
        if response.status in (401, 403, 412, 429):
            raise WorkerError("login" if response.status == 401 else "risk", "抖音拒绝浏览器搜索，请人工检查")
        if response.status != 200:
            raise WorkerError("network", "抖音搜索 HTTP 响应异常")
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
            await self.page.goto("https://www.douyin.com/jingxuan", wait_until="domcontentloaded", timeout=15000)
        self.phase("wait_search_input")
        await self.page.wait_for_function("""() => {
            const e=document.querySelector('input[data-e2e="searchbar-input"]');
            return e && Object.keys(e).some(k=>k.startsWith('__reactProps$') && typeof e[k].onChange==='function');
        }""", timeout=10000)
        return self.page.locator('input[data-e2e="searchbar-input"]')

    async def observe(self, req):
        """人工搜索对照：60 秒窗口，只监听，不操作页面；结束后保持暂停。"""
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        if not self.context or not self.page or self.page.is_closed():
            raise WorkerError("login", "请先打开专用浏览器")
        self.busy, self.active, self.route_error = True, True, None
        self.state["diagnostic"] = {"phase": "manual_observation", "search_requests": 0}
        async def no_action():
            pass
        try:
            result = await self.capture(no_action, req.query, req.publish_days, timeout_ms=60000)
            self.phase("manual_complete")
            return result
        except WorkerError as e:
            self.pause(e.message)
            raise
        except asyncio.CancelledError:
            await self.close_browser()
            raise
        except Exception as e:
            raise self.route_error or WorkerError("network", "人工观察窗口内未捕获目标搜索响应") from e
        finally:
            self.active, self.busy = False, False
            self.pause("人工对照结束，保持暂停，等待确认下一步")

    async def search(self, req):
        if self.busy:
            raise WorkerError("gap", "浏览器正在执行任务")
        if self.state["paused"]:
            raise WorkerError("login", "浏览器会话已暂停，需要人工确认恢复")
        if not self.context or not self.page or self.page.is_closed():
            self.pause("浏览器会话已关闭，请重新准备会话")
            raise WorkerError("login", "浏览器会话已关闭，请重新准备会话")
        now = time.time()
        self.state["requests"] = [r for r in self.state["requests"] if r[1] > now - 86400]
        if any(r[0] == req.request_id for r in self.state["requests"]):
            raise WorkerError("gap", "这个请求已执行或中断，不重复发送")
        if now - self.state.get("last_started", 0) < 25:
            raise WorkerError("gap", "浏览器搜索间隔未到")
        self.state["requests"].append([req.request_id, now])
        self.state["last_started"] = now
        self.state["diagnostic"] = {"phase": "navigate", "search_requests": 0}
        self.save()
        self.busy, self.active, self.route_error = True, True, None
        try:
            async with asyncio.timeout(38):
                # 通过页面搜索框提交，不直接跳结果 URL（后者可能是服务端首屏渲染）。
                search_input = await self.search_input()
                await search_input.fill(req.query, timeout=5000)
                self.phase("submit_search")
                result = await self.capture(lambda: search_input.press("Enter"), req.query, 0)
                if req.publish_days:
                    self.phase("open_filter")
                    await self.page.get_by_text("筛选", exact=True).click(timeout=5000)
                    self.phase("select_filter")
                    result = await self.capture(
                        lambda: self.page.get_by_text(FILTER_LABELS[req.publish_days], exact=True).click(timeout=5000),
                        req.query, req.publish_days,
                    )
                if self.route_error:
                    raise self.route_error
                result["data"] = result["data"][:req.limit]
                self.phase("complete")
                self.save()
                return result
        except WorkerError as e:
            if e.kind in ("risk", "login", "parse"):
                self.pause(e.message)
            raise
        except asyncio.CancelledError:
            self.pause("调用方取消或断开，任务已停止")
            await self.close_browser()
            raise
        except Exception as e:
            self.state["diagnostic"]["exception"] = type(e).__name__
            phase = self.state["diagnostic"].get("phase", "unknown")
            try:
                verification = await asyncio.wait_for(self.visible_verification(), 1)
            except asyncio.TimeoutError:
                verification = False
            try:
                await asyncio.wait_for(self.page_diagnostic(req.query), 1)
            except Exception:
                self.state["diagnostic"]["page_inspection"] = "unavailable"
            error = (WorkerError("risk", "专用浏览器出现验证界面，请人工处理") if verification else
                     self.route_error or WorkerError("network", f"浏览器操作失败（{phase}），请检查会话"))
            self.pause(error.message)
            # 暂停搜索并在 finally 停止页面加载，保留窗口供人工观察；断连取消仍关闭浏览器。
            raise error from e
        finally:
            self.active, self.busy = False, False
            # 停止页面后续加载，避免超时、解析失败后继续出网；验证页保留给人工。
            if self.page and not self.page.is_closed():
                try:
                    await self.page.evaluate("window.stop()")
                except Exception:
                    self.pause("浏览器已断开")

    async def close(self):
        await self.close_browser()
        self.lockfile.close()
