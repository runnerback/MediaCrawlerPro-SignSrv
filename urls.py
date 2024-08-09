# -*- coding: utf-8 -*-
from apis.xiaohongshu import XhsSignHandler, XhsUpdateSignBrowserCookies

url_handlers = [
    (r"/xhs/sign", XhsSignHandler),
    (r"/xhs/update_browser_cookies", XhsUpdateSignBrowserCookies),
]