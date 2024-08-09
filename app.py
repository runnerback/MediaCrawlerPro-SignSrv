# -*- coding: utf-8 -*-
import asyncio
import logging
import os
import sys

import tornado.web
from playwright.async_api import Playwright, async_playwright
from tornado.options import options

import config
import urls
from context_vars import (dy_manager_ctx_var, request_id_var,
                          xhs_manager_ctx_var)
from pkg.playwright.douyin_manager import DouYinPlaywrightManager
from pkg.playwright.xhs_manager import XhsPlaywrightManager

logger = logging.getLogger(__name__)


def register_all_handlers(all_handlers):
    """
    注册路由
    :param all_handlers:
    :return:
    """
    all_handlers += urls.url_handlers


class Application(tornado.web.Application):
    all_handlers = []

    def __init__(self):
        register_all_handlers(Application.all_handlers)
        settings = dict(
            template_path=os.path.join(os.path.dirname(__file__), "templates"),
            static_path=os.path.join(os.path.dirname(__file__), "static"),
            debug=config.IS_DEBUG,
            gzip=True,
            autoreload=False,
            user_cookie_name=config.user_cookie_name,
            login_url="/admin/login",
            xsrf_cookies=config.xsrf_cookies,
            cookie_secret=config.cookie_secret,
        )
        super(Application, self).__init__(Application.all_handlers, **settings)


class LoggerCustomFilter(logging.Filter):
    def filter(self, record):
        record.request_id = request_id_var.get("-")
        return True


async def app_init(playwright: Playwright):
    """
    程序启动前的初始化代码
    :return:
    """

    # 初始化logger，logger中包含了request id
    logging.basicConfig(
        datefmt='%Y-%m-%d %H:%M:%S',
        level=config.logger_level,
        format="%(asctime)s %(levelname)s %(filename)s:%(lineno)d req_id: %(request_id)s %(message)s",
    )
    log_filter = LoggerCustomFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(log_filter)

    # 将项目根目录添加到sys.path
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    sys.path.insert(0, project_root)

    await init_playwright_manager(playwright)


async def init_playwright_manager(playwright: Playwright):
    """
    初始化playwright manager
    :param playwright:
    :return:
    """
    logger.info("[init_playwright_manager] init playwright manager")
    xhs_playwright = XhsPlaywrightManager(playwright)
    douyin_playwright = DouYinPlaywrightManager(playwright)
    await asyncio.gather(xhs_playwright.load_page(), douyin_playwright.load_page())
    xhs_manager_ctx_var.set(xhs_playwright)
    dy_manager_ctx_var.set(douyin_playwright)


async def create_app():
    async with async_playwright() as playwright:
        logger.info("初始化前置依赖组件...")
        await app_init(playwright)

        # tornado的app实例化要放在Playwright的上下文中，不然浏览器对象会销毁关闭
        app = Application()
        app.listen(port=options.port)
        logger.info("app running at port %s", options.port)
        if config.IS_DEBUG:
            logger.info("app running in debug mode, debug url: http://localhost:%s", options.port)
        await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(create_app())
