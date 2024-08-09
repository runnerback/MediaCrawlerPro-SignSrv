# -*- coding: utf-8 -*-
import json
from abc import ABC, abstractmethod
from typing import Dict

import execjs
from playwright.async_api import Page
from tenacity import RetryError, retry, stop_after_attempt, wait_fixed

import config
from constant import XHS_JAVASCRIPT_SIGN, XHS_PLAYWRIGHT_SIGN
from context_vars import xhs_manager_ctx_var
from params.xiaohongshu_sign import XhsSignRequest, XhsSignResponse
from pkg import utils
from pkg.playwright.xhs_manager import XhsPlaywrightManager

from .help import sign as xhs_local_js_sign


class AbstractXhsSign(ABC):
    @abstractmethod
    async def sign(self, req_data: XhsSignRequest, force_init: bool = False) -> XhsSignResponse:
        raise NotImplementedError


class XhsPlaywrightSign(AbstractXhsSign):
    def __init__(self):
        pass

    @staticmethod
    def _get_a1_params(cookies_str: str) -> str:
        """
        获取a1参数
        :param cookies_str:
        :return:
        """
        return utils.convert_str_cookie_to_dict(cookies_str).get("a1", "")

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(0.5))
    async def sign(self, req: XhsSignRequest, force_init: bool = False) -> XhsSignResponse:
        """
        xhs请求签名, 如果发生异常默认重试3次，每次间隔500ms
        :param req:
        :param force_init: 是否强制初始化浏览器上下文
        :return:
        """
        xhs_browser_manager: XhsPlaywrightManager = xhs_manager_ctx_var.get()
        if force_init:
            await xhs_browser_manager.reload_page()
        page_obj: Page = xhs_browser_manager.context_page

        if req.data:
            req.data = json.loads(req.data)

        encrypt_params = await page_obj.evaluate("([url, data]) => window._webmsxyw(url,data)", [req.uri, req.data])
        local_storage = await page_obj.evaluate("() => window.localStorage")
        sign_result: Dict = xhs_local_js_sign(
            a1=self._get_a1_params(config.xhs_fixed_cookie),
            b1=local_storage.get("b1", ""),
            x_s=encrypt_params.get("X-s", ""),
            x_t=str(encrypt_params.get("X-t", ""))
        )
        return XhsSignResponse(
            x_s=sign_result.get("x-s"),
            x_t=sign_result.get("x-t"),
            x_s_common=sign_result.get("x-s-common"),
            x_b3_traceid=sign_result.get("x-b3-traceid")
        )


class XhsJavascriptSign(AbstractXhsSign):
    def __init__(self):
        self.xhs_sign_obj = execjs.compile(open('pkg/js/xhs.js', encoding='utf-8').read())

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(0.5))
    async def sign(self, req: XhsSignRequest, force_init: bool = False) -> XhsSignResponse:
        """
        xhs请求签名, js补环境版本
        :param req:
        :param force_init:
        :return:
        """
        sign_reslut = self.xhs_sign_obj.call('sign', req.uri, req.data, req.cookies)
        return XhsSignResponse(
            x_s=sign_reslut.get("x-s"),
            x_t=sign_reslut.get("x-t"),
            x_s_common=sign_reslut.get("x-s-common"),
            x_b3_traceid=sign_reslut.get("x-b3-traceid")
        )



class XhsSignFactory:
    @staticmethod
    def get_sign(sign_type: str) -> AbstractXhsSign:
        if sign_type == XHS_PLAYWRIGHT_SIGN:
            return XhsPlaywrightSign()
        elif sign_type == XHS_JAVASCRIPT_SIGN:
            return XhsJavascriptSign()
        else:
            raise NotImplementedError


class XhsSignLogic:
    def __init__(self, sign_type: str):
        """
        初始化
        :param sign_type:
        """
        self.sign_server = XhsSignFactory.get_sign(sign_type)

    async def sign(self, req_data: XhsSignRequest) -> XhsSignResponse:
        """
        签名
        :param req_data:
        :return:
        """
        try:
            return await self.sign_server.sign(req_data)
        except RetryError:
            return await self.sign_server.sign(req_data, force_init=True)
