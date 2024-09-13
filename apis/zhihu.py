# -*- coding: utf-8 -*-
import logging

from tenacity import RetryError

from apis.base_handler import TornadoBaseReqHandler
from constant import ZHIHU_DEFAULT_SIGN_SERVER
from constant.error_code import ApiCode
from logic.zhihu import ZhihuSignLogic
from params.zhihu_sign import ZhihuSignRequest, ZhihuSignResponse

logger = logging.getLogger(__name__)
zhihu_sign_logic = ZhihuSignLogic(ZHIHU_DEFAULT_SIGN_SERVER)


class ZhihuSignHandler(TornadoBaseReqHandler):
    request_model = ZhihuSignRequest

    async def post(self):
        """
        处理zhihu签名请求
        :return:
        """
        try:
            req: ZhihuSignRequest = self.parse_params()
            if not req:
                return

            response: ZhihuSignResponse = await zhihu_sign_logic.sign(req)
            self.return_ok(data=response, msg="success")

        except RetryError as e:
            logger.error("zhihu sign error, error: %s", e.last_attempt.exception())
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="zhihu sign error",
                                          extra={"error": repr(e.last_attempt.exception())})

        except Exception as e:
            logger.error("zhihu sign unkown error, error: %s", e)
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="zhihu sign error", extra={"error": repr(e)})
