"""按需打开原生 Chrome；健康查询不启动，平台暂停不因重建而解除。"""
import asyncio
import time

from . import native
from .models import WorkerError

START_TIMEOUT = 30
START_RETRY_GAP = 60
# 仅迁移旧版本写出的生命周期原因；未知 session、取消和平台拒绝必须保留。
LEGACY_IDLE_REASONS = {
    "进程启动，等待专用浏览器会话确认",
    "专用 Chrome 已关闭或连接断开，请重新打开专用会话",
    "小红书专用 Chrome 已关闭或连接断开，请重新打开专用会话",
    "Quora 专用 Chrome 已关闭或连接断开",
}


class BrowserLifecycle:
    def lifecycle_status(self):
        failure = self.state.get("start_failure", {})
        retry = max(0, int(failure.get("retry_at", 0) - time.time()))
        state = "starting" if self.starting else "unavailable" if retry else "idle" if failure else "ready" if self.browser_alive() else "idle"
        return {"mode": "on_demand", "state": state, "retry_after_sec": retry,
                "last_start_error": failure.get("error", ""), "login_checked": state == "ready" and not self.state.get("paused")}

    def check_start_backoff(self):
        if self.state.get("start_failure", {}).get("retry_at", 0) > time.time():
            raise WorkerError("session", self.state["start_failure"]["error"] + "；稍后任务可重试启动")

    async def wait_login_ready(self):
        # 页面状态由各平台覆写等待；登录判断本身不主动调用平台 API。
        return await self.login_state()

    async def load_homepage(self):
        await self.page.goto(native.PLATFORMS[self.platform][1], wait_until="domcontentloaded", timeout=15000)

    async def activate_page(self):
        """恢复最小化窗口并激活工作页；不切换为 headless、不改变页面指纹。"""
        cdp = await self.context.new_cdp_session(self.page)
        try:
            window = await cdp.send("Browser.getWindowForTarget")
            if window["bounds"]["windowState"] == "minimized":
                await cdp.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": "normal"}})
            await self.page.bring_to_front()
        finally:
            await cdp.detach()

    async def connect_browser(self):
        """由持有 busy 的调用者执行一次；复用原 profile 和现有进程（若工作标签被关）。"""
        if self.native_process is None or self.native_process.poll() is not None or (self.browser is not None and not self.browser.is_connected()):
            await self.close_browser()
            self.native_process = native.launch(self.root, self.nas_proxy, inspect=True, start_blank=True, platform=self.platform)
        if not await native.wait_ready(self.native_process, platform=self.platform):
            raise WorkerError("session", "专用 Chrome 调试端口未就绪，请检查 Ubuntu 桌面或首次启动提示")
        if self.browser is None or not self.browser.is_connected():
            if self.playwright:
                await self.playwright.stop()
            from playwright.async_api import async_playwright
            self.playwright = await async_playwright().start()
            self.browser = await self.playwright.chromium.connect_over_cdp(native.cdp_url(self.platform), timeout=5000)
            self.context = self.browser.contexts[0]
            self.context.on("request", self.request_seen)
            self.context.on("response", self.response_seen)
            self.context.on("requestfailed", self.request_failed)
        self.page = await self.context.new_page()
        if self.platform == "dy":
            from .douyin_recovery import MANUAL_FILTER_LISTENER
            await self.page.add_init_script(MANUAL_FILTER_LISTENER)
        for old in self.context.pages:
            if old != self.page:
                await old.close()
        await native.verify_protocol_guard(self.page)
        self.protocol_guard_verified = True
        await self.load_homepage()

    async def start_browser(self, *, automatic):
        self.starting = True
        self.phase("starting_browser")
        try:
            async with asyncio.timeout(START_TIMEOUT):
                await self.connect_browser()
                await self.activate_page()
                await self.wait_login_ready()
                # 启动页的后台请求也可能触发平台拒绝，不能被登录成功覆盖。
                if automatic:
                    self.check_paused()
                if self.budget_error:
                    raise self.budget_error
            self.state.pop("start_failure", None)
            self.save()
        except asyncio.CancelledError:
            raise
        except WorkerError as error:
            if error.kind in ("login", "risk", "denied", "parse"):
                self.pause(error.message, error.kind)
            else:
                self.state["start_failure"] = {"error": error.message, "retry_at": time.time() + START_RETRY_GAP}
                self.save()
            raise
        except Exception as error:
            message = f"专用 Chrome 启动失败（{type(error).__name__}），请检查桌面会话、调试端口及页面加载"
            self.state["start_failure"] = {"error": message, "retry_at": time.time() + START_RETRY_GAP}
            self.save()
            raise WorkerError("session", message) from error
        finally:
            self.starting = False

    async def ensure_browser(self):
        # run_action 已占有 busy 并检查暂停、预算和间隔；并发调用不再启动第二个 Chrome。
        if not self.browser_alive() or self.state.get("start_failure"):
            self.check_start_backoff()
            await self.start_browser(automatic=True)
        else:
            async with asyncio.timeout(5):
                await self.activate_page()

    async def open(self):
        """人工运维开窗可用于登录 / 验证；不清除任何已有暂停原因。"""
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务")
        self.busy = True
        self.budget_error = None
        try:
            if not self.browser_alive():
                await self.start_browser(automatic=False)
            else:
                await self.activate_page()
            return {**self.status(), "busy": False}
        except asyncio.CancelledError:
            await self.close_browser()
            raise
        finally:
            self.busy = False
