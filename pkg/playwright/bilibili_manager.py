# -*- coding: utf-8 -*-
import asyncio
import logging
from typing import Optional

from playwright.async_api import Page, Playwright

import config
import constant
from pkg import utils
from pkg.playwright.manager import PlaywrightManager

logger = logging.getLogger(__name__)


class BilibiliPlaywrightManager(PlaywrightManager):
    def __init__(self, _async_playwright: Playwright):
        """
        Initialize
        :param _async_playwright:
        """
        super().__init__(constant.BILIBILI_PLATFORM_NAME, _async_playwright)
        self.context_page: Optional[Page] = None

    async def load_page(self):
        """
        Initialize the page
        :return:
        """
        await self.init_browser_context()
        await self.add_fixed_cookies()
        self.context_page = await self.browser_context.new_page()
        await self.context_page.goto(constant.BILIBILI_INDEX_URL)
        await asyncio.sleep(constant.PLAYWRIGHT_INDEX_LOAD_TIME)
        logger.info("[BilibiliPlaywrightManager.load_page] Bilibili浏览器启动成功，等待APP启动即可提供服务...")
    async def add_fixed_cookies(self):
        """
        Add fixed cookies
        :return:
        """
        for key, value in utils.convert_str_cookie_to_dict(config.bilibili_fixed_cookie).items():
            await self.browser_context.add_cookies([{
                'name': key,
                'value': value,
                'domain': ".bilibili.com",
                'path': "/"
            }])

    async def reload_page(self):
        """
        Reload the page
        :return:
        """
        await self.reload_browser_context()
        await self.load_page()
