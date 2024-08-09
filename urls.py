# -*- coding: utf-8 -*-
from apis.xiaohongshu import XhsSignHandler, XhsUpdateSignBrowserCookies

url_handlers = [
    (r"/signsrv/v1/xhs/sign", XhsSignHandler),
    (r"/signsrv/v1/xhs/update_browser_cookies", XhsUpdateSignBrowserCookies),
]