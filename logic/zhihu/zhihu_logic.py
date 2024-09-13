# -*- coding: utf-8 -*-

from abc import ABC, abstractmethod

import execjs
from tenacity import RetryError, retry, stop_after_attempt, wait_fixed

from constant import ZHIHU_JAVASCRIPT_SIGN
from params.zhihu_sign import ZhihuSignRequest, ZhihuSignResponse


class AbstractZhihuSign(ABC):
    @abstractmethod
    async def sign(self, req_data: ZhihuSignRequest) -> ZhihuSignResponse:
        raise NotImplementedError


class ZhihuJavascriptSign(AbstractZhihuSign):
    def __init__(self):
        self.xhs_sign_obj = execjs.compile(open('pkg/js/zhihu.js', encoding='utf-8').read())

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(0.5))
    async def sign(self, req: ZhihuSignRequest) -> ZhihuSignResponse:
        """
        zhihu请求签名, js纯算版本
        :param req:
        :return:
        """
        sign_reslut = self.xhs_sign_obj.call("get_sign", req.uri, req.cookies)
        return ZhihuSignResponse(
            x_zst_81=sign_reslut.get("x-zst-81"),
            x_zse_96=sign_reslut.get("x-zse-96"),
        )


class ZhihuSignFactory:
    @staticmethod
    def get_sign(sign_type: str) -> AbstractZhihuSign:
        if sign_type == ZHIHU_JAVASCRIPT_SIGN:
            return ZhihuJavascriptSign()
        else:
            raise NotImplementedError


class ZhihuSignLogic:
    def __init__(self, sign_type: str):
        """
        初始化
        :param sign_type:
        """
        self.sign_server = ZhihuSignFactory.get_sign(sign_type)

    async def sign(self, req_data: ZhihuSignRequest) -> ZhihuSignResponse:
        """
        签名
        :param req_data:
        :return:
        """
        try:
            return await self.sign_server.sign(req_data)
        except RetryError:
            return await self.sign_server.sign(req_data)
