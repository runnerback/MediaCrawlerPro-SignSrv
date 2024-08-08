# -*- coding: utf-8 -*-
from abc import ABC, abstractmethod
from typing import Optional, Dict

from constant import XHS_PLAYWRIGHT_SIGN, XHS_JAVASCRIPT_SIGN
from params.xiaohongshu_sign import XhsSignResponse, XhsSignRequest


class AbstractXhsSign(ABC):
    @abstractmethod
    async def sign(self, req_data: XhsSignRequest) -> XhsSignResponse:
        raise NotImplementedError


class XhsPlaywrightSign(AbstractXhsSign):
    def __init__(self):
        pass

    async def sign(self, req_data: XhsSignRequest) -> XhsSignResponse:
        pass

class XhsJavascriptSign(AbstractXhsSign):
    def __init__(self):
        pass

    async def sign(self, req_data: XhsSignRequest) -> XhsSignResponse:
        pass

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
        return await self.sign_server.sign(req_data)
