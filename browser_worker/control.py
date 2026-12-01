"""Ubuntu 本机运维入口：status / open / resume / probe。只读环境中的 token，不输出代理凭证。"""
import argparse
import asyncio
import json
import os
import uuid

import httpx


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["status", "open", "resume", "probe", "observe", "diagnose"])
    parser.add_argument("--query", default="智驾 发布会")
    parser.add_argument("--days", type=int, choices=[0, 1, 7, 180], default=7)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore-on-success", dest="restore", action="store_true", help="诊断通过后确认恢复")
    mode.add_argument("--probe-only", dest="restore", action="store_false", help="仅检查，保留暂停")
    parser.set_defaults(restore=None)
    parser.add_argument("--platform", choices=["dy", "xhs", "quora"], default=os.getenv("BROWSER_WORKER_PLATFORM", "dy"))
    args = parser.parse_args()
    token = os.environ["BROWSER_WORKER_TOKEN"]
    if args.platform == "quora" and args.action == "observe":
        parser.error("Quora 使用网页 SSR，不支持旧响应观察模式")
    if args.action == "diagnose" and args.platform not in ("dy", "quora"):
        parser.error("一次性诊断仅用于抖音或 Quora")
    if args.restore is not None and args.action != "diagnose":
        parser.error("恢复选项仅用于 diagnose")
    port = {"dy": 8992, "xhs": 8994, "quora": 8996}[args.platform]
    base = f"http://127.0.0.1:{port}/browser/v1"
    async with httpx.AsyncClient(timeout=180 if args.action == "diagnose" else 65 if args.action == "observe" else 45, trust_env=False) as c:
        headers = {"Authorization": f"Bearer {token}"}
        if args.action == "status":
            r = await c.get(base + "/status", headers=headers)
        elif args.action == "resume":
            # 只供人工完成登录/验证后运行，不在自动任务中调用。
            r = await c.post(base + "/session/resume", headers=headers, json={"platform": args.platform, "confirmed": True})
        elif args.action == "diagnose":
            body = {"platform": args.platform, "confirmed": True,
                    "request_id": uuid.uuid4().hex, "query": args.query, "publish_days": 7, "limit": 5}
            if args.restore is not None:
                body["restore_on_success"] = args.restore
            r = await c.post(base + "/session/diagnose", headers=headers, json=body)
        else:
            body = {"platform": args.platform}
            path = "/session/open"
            if args.action in ("probe", "observe"):
                path = "/search" if args.action == "probe" else "/session/observe"
                body.update(request_id=uuid.uuid4().hex, query=args.query, publish_days=args.days, limit=20)
                if args.action == "observe":
                    body["confirmed"] = True
            r = await c.post(base + path, headers=headers, json=body)
        if r.status_code != 200:
            raise RuntimeError(f"浏览器执行服务 HTTP {r.status_code}")
        result = r.json()
        if args.action in ("probe", "observe") and result.get("ok"):
            out = result["result"]
            # 探针只显示数量与协议版本，不将内容 / 身份信息写进终端日志。
            result = {"ok": True, "count": len(out["data"]), "frames": out.get("frames"),
                      "adapter_version": out["adapter_version"], "has_more": out["has_more"]}
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
