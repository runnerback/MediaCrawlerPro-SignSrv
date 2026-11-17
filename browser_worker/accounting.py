"""请求成本台账；content / health 共用额度，辅助请求单列，不把动作数当 HTTP 数。"""
import time
from datetime import datetime, timezone, timedelta

TZ = timezone(timedelta(hours=8))


class Accounting:
    def charge(self, channel, operation, category="content"):
        now = time.time()
        rows = self.state["costs"] = [r for r in self.state.get("costs", []) if r["at"] > now - 86400]
        rows.append({"at": now, "channel": channel, "operation": operation, "category": category})
        key = "hits" if category in ("content", "health") else "aux_hits"
        self.state[key] = [t for t in self.state.get(key, []) if t > now - 86400] + [now]
        self.save()

    def costs(self):
        now = time.time()
        day = datetime.fromtimestamp(now, TZ).date()
        today = lambda t: datetime.fromtimestamp(t, TZ).date() == day
        rows = [r for r in self.state.get("costs", []) if r["at"] > now - 86400 and today(r["at"])]
        channels = {}
        for r in rows:
            group = channels.setdefault(r["channel"], {"total": 0, "budgeted": 0, "operations": {}, "categories": {}})
            group["total"] += 1
            group["budgeted"] += r["category"] in ("content", "health")
            for key, value in (("operations", r["operation"]), ("categories", r["category"])):
                group[key][value] = group[key].get(value, 0) + 1
        used = self.today_count()
        known = sum(c["budgeted"] for c in channels.values())
        # 旧版只有时间戳。保留全部额度，不猜测旧请求属于搜索还是详情。
        legacy = max(0, used - known)
        return {"unit": "request_attempt", "day_timezone": "+08:00", "used": used,
                "limit": self.daily_limit, "window_used": sum(t > now - 600 for t in self.state["hits"]),
                "window_limit": self.window_limit, "window_seconds": 600,
                "channels": channels, "legacy_unattributed": legacy,
                "coverage": "content_and_login_checks", "auxiliary_in_limit": False,
                "excluded": ["static_assets", "media_downloads", "telemetry", "unobserved_endpoints"],
                "http_counting": "charged_before_dispatch_no_refund", "browser_counting": "observed_requests_including_prefetch_and_failures"}
