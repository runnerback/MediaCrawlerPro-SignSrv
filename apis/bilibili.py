# -*- coding: utf-8 -*-
import logging

from tenacity import RetryError

from apis.base_handler import TornadoBaseReqHandler
from constant import BILIBILI_DEFAULT_SIGN_SERVER
from constant.error_code import ApiCode
from logic.bilibili.bilibili_logic import BilibiliSignLogic
from params.bilibili_sign import BilibliSignRequest, BilibliSignResponse

logger = logging.getLogger(__name__)
bilibili_sign_logic = BilibiliSignLogic(BILIBILI_DEFAULT_SIGN_SERVER)


class BilibiliSignHandler(TornadoBaseReqHandler):
    request_model = BilibliSignRequest

    async def post(self):
        """
        处理bilibili签名请求
        :return:
        """
        try:
            req: BilibliSignRequest = self.parse_params()
            if not req:
                return

            response: BilibliSignResponse = await bilibili_sign_logic.sign(req)
            self.return_ok(data=response, msg="success")

        except RetryError as e:
            logger.error("bilibli sign error, error: %s", e.last_attempt.exception())
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="douyin sign error",
                                          extra={"error": repr(e.last_attempt.exception())})

        except Exception as e:
            logger.error("bilibli sign unkown error, error: %s", e)
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="douyin sign error", extra={"error": repr(e)})
