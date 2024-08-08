# -*- coding: utf-8 -*-
from apis.xiaohongshu import XhsSignHandler

url_handlers = [
    (r"/xhs/sign", XhsSignHandler),
]