"""仅接受有类型的动作，不提供任意 URL、JS 或 cookie 注入接口。"""
import os
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkerError(Exception):
    def __init__(self, kind: str, message: str, *, blocked=False, fault=None):
        super().__init__(message)
        self.kind, self.message = kind, message
        self.blocked, self.fault = blocked, fault


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def configured_proxy() -> str:
    return os.environ.get("OFFICE_HTTP_PROXY") or os.environ.get("BROWSER_NAS_PROXY_URL", "")


def validate_nas_proxy(value: str) -> str:
    p = urlsplit(value)
    if p.scheme != "http" or not p.hostname or not p.port or p.path not in ("", "/") or p.query or p.fragment or p.username or p.password:
        raise ValueError("需要固定 HTTP 代理。有上游凭据时使用宿主机的本地转发地址")
    return value.rstrip("/")


class SessionRequest(StrictModel):
    platform: Literal["dy", "xhs", "quora"] = "dy"


class ResumeRequest(SessionRequest):
    confirmed: Literal[True]
    operation: Literal["search", "read"] | None = None


class HealthRequest(SessionRequest):
    operation: Literal["search", "read"] | None = None


class CostRequest(SessionRequest):
    for_report: bool = False
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    operation: Literal["search", "read"]
    category: Literal["content", "health", "bootstrap", "redirect"] = "content"


class FaultRequest(SessionRequest):
    operation: Literal["search", "read"]
    kind: Literal["login", "risk", "session"]
    cause: Literal["verify_check"] | None = None
    # 不接受调用方异常原文，避免 Cookie / 签名 URL 落盘。


class DyReadRequest(SessionRequest):
    platform: Literal["dy"] = "dy"
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    aweme_id: str = Field(pattern=r"^[0-9]{10,24}$")


class SearchRequest(SessionRequest):
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    query: str = Field(min_length=1, max_length=100)
    publish_days: Literal[0, 1, 7, 180] = 0
    latest: bool = False
    allow_partial: bool = False
    limit: int = Field(default=20, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def clean_query(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("搜索词不能为空")
        return value


class ObserveRequest(SearchRequest):
    latest: Literal[False] = False
    confirmed: Literal[True]


class QuoraDiagnoseRequest(SearchRequest):
    latest: Literal[False] = False
    platform: Literal["quora"] = "quora"
    confirmed: Literal[True]
    publish_days: Literal[7] = 7
    limit: Literal[5] = 5
    restore_on_success: bool = False


class DyDiagnoseRequest(SearchRequest):
    latest: Literal[False] = False
    platform: Literal["dy"] = "dy"
    confirmed: Literal[True]
    publish_days: Literal[7] = 7
    restore_on_success: bool = True


class ReadRequest(StrictModel):
    media_only: bool = False
    platform: Literal["xhs"]
    for_report: bool = False
    wait: bool = False  # 报告制备可等浏览器空闲及动作间隔；问答不等。
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    note_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    xsec_token: str = Field(default="", max_length=2048)


class QuoraReadRequest(SessionRequest):
    platform: Literal["quora"] = "quora"
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    url: str = Field(min_length=20, max_length=1000)
    wait: bool = False

    @field_validator("url")
    @classmethod
    def content_url(cls, value):
        from .quora import canonical_url
        try:
            return canonical_url(value)
        except WorkerError as error:
            raise ValueError(error.message) from None
