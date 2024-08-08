# -*- coding: utf-8 -*-
import logging

from tenacity import RetryError

from apis.base_handler import TornadoBaseReqHandler
from constant import XHS_DEFAULT_SIGN_SERVER
from constant.error_code import ApiCode
from logic.xhs import XhsSignLogic
from params.xiaohongshu_sign import XhsSignRequest, XhsSignResponse

logger = logging.getLogger(__name__)


class XhsSignHandler(TornadoBaseReqHandler):
    request_model = XhsSignRequest
    xhs_sign_logic = XhsSignLogic(XHS_DEFAULT_SIGN_SERVER)

    async def post(self):
        """
        处理xhs签名请求
        :return:
        """
        try:
            req: XhsSignRequest = self.parse_params()
            response: XhsSignResponse = await self.xhs_sign_logic.sign(req)
            self.return_ok(data=response, msg="success")

        except RetryError as e:
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="xhs sign error", extra={"error": repr(e.last_attempt.exception())})

        except Exception as e:
            logger.error("xhs sign unkown error, error: %s", e)
            return self.return_error_info(ApiCode.EXCEPTION, errmsg="xhs sign error", extra={"error": repr(e)})
