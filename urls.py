# -*- coding: utf-8 -*-
from apis.base_handler import PongHandler
from apis.bilibili import BilibiliSignHandler
from apis.douyin import DouyinSignHandler
from apis.xiaohongshu import XhsSignHandler, XhsUpdateSignBrowserCookies

url_handlers = [
    # pong api
    (r"/signsrv/pong", PongHandler),

    # xhs sign server api
    (r"/signsrv/v1/xhs/sign", XhsSignHandler),
    (r"/signsrv/v1/xhs/update_browser_cookies", XhsUpdateSignBrowserCookies),

    # douyin sign server api
    (r"/signsrv/v1/douyin/sign", DouyinSignHandler),

    # bilibili sign server api
    (r"/signsrv/v1/bilibili/sign", BilibiliSignHandler),
]
