from contextvars import ContextVar

from pkg.playwright.bilibili_manager import BilibiliPlaywrightManager
from pkg.playwright.douyin_manager import DouYinPlaywrightManager
from pkg.playwright.xhs_manager import XhsPlaywrightManager

request_id_var: ContextVar = ContextVar("request_id")
xhs_manager_ctx_var: ContextVar[XhsPlaywrightManager] = ContextVar("xhs_manager_ctx_var")
dy_manager_ctx_var: ContextVar[DouYinPlaywrightManager] = ContextVar("dy_manager_ctx_var")
bilibili_manager_ctx_var: ContextVar[BilibiliPlaywrightManager] = ContextVar("bilibili_manager_ctx_var")