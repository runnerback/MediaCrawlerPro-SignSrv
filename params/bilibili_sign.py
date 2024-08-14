# -*- coding: utf-8 -*-
from typing import Dict, Optional

from pydantic import BaseModel, Field


class BilibliSignRequest(BaseModel):
    req_data: Dict = Field(..., title="req_data", description="json格式的请求参数")
    cookies: str = Field(..., title="cookis", description="登录成功的cookis")


class BilibliSignResponse(BaseModel):
    wts: str = Field(..., title="wts", description="wts")
    w_rid: str = Field(..., title="w_rid", description="w_rid")
