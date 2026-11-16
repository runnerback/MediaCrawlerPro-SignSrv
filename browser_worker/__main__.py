"""python -m browser_worker；仅绑定回环，不与 signsrv 共用配置和启动生命周期。"""
import asyncio
import hmac
import json
import logging
import os
import signal
from pathlib import Path

import tornado.httpserver
import tornado.web
from pydantic import ValidationError

from .models import ObserveRequest, ResumeRequest, SearchRequest, SessionRequest, WorkerError
from .runtime import Session


class Handler(tornado.web.RequestHandler):
    task = None

    def prepare(self):
        self.set_header("Cache-Control", "no-store")
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        token = self.settings["token"]
        if not hmac.compare_digest(self.request.headers.get("Authorization", ""), f"Bearer {token}"):
            raise tornado.web.HTTPError(401)

    def on_connection_close(self):
        if self.task and not self.task.done():
            self.task.cancel()

    async def get(self, action):
        if action != "status":
            raise tornado.web.HTTPError(404)
        self.write(self.settings["session"].status())

    async def post(self, action):
        session = self.settings["session"]
        try:
            body = json.loads(self.request.body)
            if action == "session/open":
                SessionRequest.model_validate(body)
                coro = session.open()
            elif action == "session/resume":
                ResumeRequest.model_validate(body)
                coro = session.resume()
            elif action == "search":
                req = SearchRequest.model_validate(body)
                coro = session.search(req)
            elif action == "session/observe":
                req = ObserveRequest.model_validate(body)
                coro = session.observe(req)
            else:
                raise tornado.web.HTTPError(404)
            self.task = asyncio.create_task(coro)
            result = await self.task
            self.write({"ok": True, "result": result})
        except (ValueError, ValidationError):
            self.set_status(400)
            self.write({"ok": False, "kind": "parse", "error": "请求参数不合法"})
        except WorkerError as e:
            self.write({"ok": False, "kind": e.kind, "error": e.message})
        except asyncio.CancelledError:
            return
        except tornado.web.HTTPError:
            raise
        except Exception:
            # Playwright 的异常经常包含完整 URL / 请求参数，不记录原文。
            session.pause("浏览器运行异常，请人工检查")
            self.set_status(503)
            self.write({"ok": False, "kind": "network", "error": "浏览器运行异常"})


def application(session, token):
    return tornado.web.Application([(r"/browser/v1/(.*)", Handler)], session=session, token=token)


async def main():
    os.umask(0o077)
    token = os.environ.get("BROWSER_WORKER_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("BROWSER_WORKER_TOKEN 至少 32 位")
    session = Session(Path(os.environ.get("BROWSER_WORKER_DATA", "/var/lib/mediacrawler-browser/dy")),
                      nas_proxy=os.environ.get("BROWSER_NAS_PROXY_URL", ""),
                      channel=os.environ.get("BROWSER_CHANNEL", "chrome"))
    server = tornado.httpserver.HTTPServer(application(session, token), max_body_size=16 * 1024)
    server.listen(int(os.environ.get("BROWSER_WORKER_PORT", "8992")), address="127.0.0.1")
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        server.stop()
        await server.close_all_connections()
        await session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
