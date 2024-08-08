from contextvars import ContextVar
from pkg.playwright.xhs_manager import XhsPlaywrightManager
from pkg.playwright.douyin_manager import DouYinPlaywrightManager

request_id_var: ContextVar = ContextVar("request_id")
xhs_manager_ctx_var: ContextVar[XhsPlaywrightManager] = ContextVar("xhs_manager_ctx_var")
dy_manager_ctx_var: ContextVar[DouYinPlaywrightManager] = ContextVar("dy_manager_ctx_var")
