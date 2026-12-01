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

from .models import ObserveRequest, ReadRequest, DyReadRequest, DyDiagnoseRequest, QuoraReadRequest, QuoraDiagnoseRequest, HealthRequest, CostRequest, FaultRequest, ResumeRequest, SearchRequest, SessionRequest, WorkerError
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
            def validate(model):
                req = model.model_validate(body)
                if req.platform != session.platform:
                    raise ValueError("请求平台与独立 worker 不匹配")
                return req
            if action == "session/open":
                validate(SessionRequest)
                coro = session.open()
            elif action == "session/resume":
                req = validate(ResumeRequest)
                coro = session.resume(operation=req.operation)
            elif action == "session/check-recovery" and session.platform == "quora":
                validate(SessionRequest)
                coro = session.check_recovery()
            elif action == "session/diagnose":
                req = validate(DyDiagnoseRequest if session.platform == "dy" else QuoraDiagnoseRequest)
                coro = session.diagnose(req)
            elif action == "search":
                req = validate(SearchRequest)
                coro = session.search(req)
            elif action == "read":
                req = validate({"xhs": ReadRequest, "dy": DyReadRequest, "quora": QuoraReadRequest}[session.platform])
                coro = session.read(req)
            elif action == "session/health":
                req = validate(HealthRequest)
                coro = session.health(operation=req.operation)
            elif action == "cost/consume":
                coro = session.consume_http(validate(CostRequest))
            elif action == "session/fault":
                coro = session.external_fault(validate(FaultRequest))
            elif action == "session/observe":
                req = validate(ObserveRequest)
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
            self.write({"ok": False, "kind": e.kind, "error": e.message, "blocked": e.blocked,
                        "fault": e.fault or session.state.get("first_fault")})
        except asyncio.CancelledError:
            return
        except tornado.web.HTTPError:
            raise
        except Exception:
            # Playwright 的异常经常包含完整 URL / 请求参数，不记录原文。
            session.pause("浏览器运行异常，请人工检查", "network")
            self.set_status(503)
            self.write({"ok": False, "kind": "network", "error": "浏览器运行异常"})


def application(session, token):
    return tornado.web.Application([(r"/browser/v1/(.*)", Handler)], session=session, token=token)


async def main():
    os.umask(0o077)
    token = os.environ.get("BROWSER_WORKER_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("BROWSER_WORKER_TOKEN 至少 32 位")
    platform = os.environ.get("BROWSER_WORKER_PLATFORM", "dy")
    if platform not in ("dy", "xhs", "quora"):
        raise RuntimeError("BROWSER_WORKER_PLATFORM 只能为 dy、xhs 或 quora")
    cls = Session
    if platform == "xhs":
        from .xhs_runtime import XhsSession
        cls = XhsSession
    elif platform == "quora":
        from .quora_runtime import QuoraSession
        cls = QuoraSession
    session = cls(Path(os.environ.get("BROWSER_WORKER_DATA", f"/var/lib/mediacrawler-browser/{platform}")),
                  nas_proxy=os.environ.get("BROWSER_NAS_PROXY_URL", ""))
    server = tornado.httpserver.HTTPServer(application(session, token), max_body_size=16 * 1024)
    server.listen(int(os.environ.get("BROWSER_WORKER_PORT", {"dy": "8992", "xhs": "8994", "quora": "8996"}[platform])), address="127.0.0.1")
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
