"""api-console 后端接口（D-097）—— 挂在 lobeai 上，路径 `/api/v2/*`。

为什么放 lobeai 而不是新服务：它已经是门户后端（用户、激活码、new-api 管理凭据都在
这里），多起一个服务就多一份部署/日志/证书/监控。新功能收敛在本文件，`lobeai_main.py`
只加一行注册，符合「lobeai 尽量小范围修改」。

鉴权链路（不复用 new-api 会话，也不引入 JWT 密钥耦合）
------------------------------------------------------
api-console 用门户账号登录 → claude_agent `/api/v1/auth/login` 发 JWT →
请求本文件时带 `Authorization: Bearer <jwt>` → 本文件把它转给 claude_agent
`GET /api/v1/auth/me` 换取 email（结果按 token 缓存 60s）。

这样 lobeai 不需要知道 JWT 的 SECRET_KEY（少一处密钥同步），代价是首跳多 1~2ms
（同机 127.0.0.1），之后命中缓存。

错误码约定（前端按 code 分支，不要看 message）
--------------------------------------------
    credential_missing  该用户还没有接入凭据（没登录过 / 签发失败 / 表未建）→ 提示「重新登录授权」
    credential_revoked  令牌被用户在原生后台撤销 → 同上
    upstream_unreachable new-api 不可达 → 提示「服务暂时不可用」
    unauthorized         JWT 无效/过期 → 跳登录
"""
from __future__ import annotations

import time

import requests
from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel

from services import ApiKeyProxy, ApiStats, ApiWallet
from services.NApiCredentials import CredentialError, ensure_credential
from tools.ConfigManager import get_config
from tools.LoggerManager import LoggerManager

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型提示用，避免循环导入
    from fastapi import FastAPI

logger = LoggerManager(log_file="api_console.log")


def _get(url: str, *, headers: dict | None = None, timeout: float = 8):
    """不走环境代理。requests 的 proxies={None} 过不了类型检查。"""
    session = requests.Session()
    session.trust_env = False
    return session.get(url, headers=headers, timeout=timeout)

# claude_agent 是用户身份真源（它签发门户 JWT）
CLAUDE_AGENT_URL = str(get_config("claude_agent.url", "http://127.0.0.1:25145")).rstrip("/")

# 不展示给用户的分组（new-api 的内部默认组）
HIDDEN_GROUPS = {"default"}

# token → (email, 过期时间戳)；60s 足够挡住页面连续请求，又不至于让人等太久
_EMAIL_CACHE: dict[str, tuple[str, float]] = {}
_CACHE_TTL = 60.0


def _bearer(req: Request) -> str:
    raw = str(req.headers.get("authorization") or "").strip()
    if not raw.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "missing token"})
    return raw[7:].strip()


def _email_from_token(token: str) -> str:
    now = time.time()
    hit = _EMAIL_CACHE.get(token)
    if hit and hit[1] > now:
        return hit[0]
    try:
        r = _get(
            f"{CLAUDE_AGENT_URL}/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=8,
        )
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail={"code": "upstream_unreachable", "message": str(e)[:120]})
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "invalid token"})
    body = r.json() if r.content else {}
    email = str((body or {}).get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "token has no email"})
    _EMAIL_CACHE[token] = (email, now + _CACHE_TTL)
    if len(_EMAIL_CACHE) > 5000:  # 简单防爆，不做 LRU
        _EMAIL_CACHE.clear()
    return email


def current_email(request: Request) -> str:
    """FastAPI 依赖：Bearer JWT → email"""
    return _email_from_token(_bearer(request))


def _wrap(fn, *args, **kwargs):
    """把转发层异常翻译成稳定的 HTTP 错误码。"""
    try:
        return fn(*args, **kwargs)
    except ApiKeyProxy.CredentialMissing:
        raise HTTPException(status_code=409, detail={"code": "credential_missing", "message": "请重新登录以开通 API 接入"})
    except ApiKeyProxy.CredentialRevoked:
        raise HTTPException(status_code=403, detail={"code": "credential_revoked", "message": "接入令牌已失效，请重新登录授权"})
    except ApiKeyProxy.UpstreamError as e:
        raise HTTPException(status_code=502, detail={"code": "upstream_unreachable", "message": str(e)[:160]})


# --------------------------------------------------------------------- 请求体


class KeyCreateRequest(BaseModel):
    name: str
    group: str = ""
    # 编辑时前端回传原状态（1 启用 / 2 禁用）；新建默认启用
    status: int = 1
    unlimited_quota: bool = True
    remain_quota: int = 0
    expired_time: int = -1
    model_limits_enabled: bool = False
    model_limits: str = ""
    allow_ips: str = ""
    cross_group_retry: bool = False


class KeyStatusRequest(BaseModel):
    """切换启用/禁用：1 = 启用，2 = 禁用"""
    status: int


class AuthorizeRequest(BaseModel):
    """开通/重签接入凭据。密码只在这一次请求里出现，不落库、不写日志。"""
    password: str


# --------------------------------------------------------------------- 路由


def register_api_console_routes(app: "FastAPI") -> None:
    """在 lobeai 上挂 `/api/v2/*`（D-097）。"""

    @app.post("/api/v2/credential/authorize")
    def authorize(payload: AuthorizeRequest, email: str = Depends(current_email)):
        """开通 API 接入（签发 `nap_` 令牌）。

        调用时机：主站 / Claude 网页登录成功后，由 claude_agent 带着本次密码调一次
        （D-149）。API 站不再收密码。**密码不落库**（只用于向 new-api 换令牌）。
        """
        return _authorize(email, payload.password)

    @app.get("/api/v2/account/overview")
    def account_overview(email: str = Depends(current_email)):
        """概览：钱包 + 可选分组 + 凭据状态（api-console 首屏与门户个人中心共用）。"""
        wallet = ApiWallet.get_wallet(email)
        groups = _visible_groups(email)
        return {
            "success": True,
            "data": {
                "email": email,
                "wallet": wallet,
                "groups": groups,
                "credential_ok": bool(ApiKeyProxy_has_credential(email)),
            },
        }

    @app.get("/api/v2/account/stats")
    def account_stats(days: int = Query(7, ge=1, le=30), email: str = Depends(current_email)):
        """概览页用量统计（日序列 + 近 24h + 累计）。

        数据来自 new-api 用户自己的 `/api/data/self`、`/api/log/self/stat`，
        用 `usage:read` scope 的令牌调用（见 ApiStats 模块注释）。
        """
        return {"success": True, "data": _wrap(ApiStats.get_stats, email, days)}

    @app.get("/api/v2/account/model-usage")
    def account_model_usage(
        start: int | None = Query(None), end: int | None = Query(None), email: str = Depends(current_email)
    ):
        """数据看板：模型维度用量（每行 = 模型 × 时间桶）。

        时间范围由前端传（1/7/14/29 天快捷档或自定义），后端只做 30 天上限收敛。
        """
        return {"success": True, "data": _wrap(ApiStats.get_model_usage, email, start, end)}

    @app.get("/api/v2/announcements")
    def announcements(limit: int = Query(6, ge=1, le=20), email: str = Depends(current_email)):
        """平台公告（new-api `/api/status` 的 announcements 字段）。"""
        return {"success": True, "data": _wrap(ApiStats.get_announcements, email, limit)}

    @app.get("/api/v2/groups")
    def groups(email: str = Depends(current_email)):
        """可选分组（已过滤 `default`）。用户建 key 时从这里取选项。

        没有接入凭据时返回 409 `credential_missing`，不能伪装成空列表
        （否则前端分组下拉是空的，用户以为没有分组）。
        """
        raw = _wrap(ApiKeyProxy.list_groups, email).get("data") or {}
        if not isinstance(raw, dict):
            raw = {}
        return {"success": True, "data": {k: v for k, v in raw.items() if k not in HIDDEN_GROUPS}}

    @app.get("/api/v2/keys")
    def list_keys(page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200), email: str = Depends(current_email)):
        return _wrap(ApiKeyProxy.list_keys, email, page, size)

    @app.post("/api/v2/keys")
    def create_key(payload: KeyCreateRequest, email: str = Depends(current_email)):
        body = payload.model_dump()
        # 建 key 时若没选分组，不猜：直接拒绝，避免落到 new-api 的默认分组
        if not str(body.get("group") or "").strip():
            raise HTTPException(status_code=400, detail={"code": "group_required", "message": "请选择分组"})
        return _wrap(ApiKeyProxy.create_key, email, body)

    @app.put("/api/v2/keys/{key_id}")
    def update_key(key_id: int, payload: KeyCreateRequest, email: str = Depends(current_email)):
        body = payload.model_dump()
        body["id"] = key_id
        return _wrap(ApiKeyProxy.update_key, email, body)

    @app.put("/api/v2/keys/{key_id}/status")
    def set_key_status(key_id: int, payload: KeyStatusRequest, email: str = Depends(current_email)):
        if payload.status not in (1, 2):
            raise HTTPException(status_code=400, detail={"code": "bad_status", "message": "status 只能是 1（启用）或 2（禁用）"})
        return _wrap(ApiKeyProxy.set_key_status, email, key_id, payload.status)

    @app.delete("/api/v2/keys/{key_id}")
    def delete_key(key_id: int, email: str = Depends(current_email)):
        return _wrap(ApiKeyProxy.delete_key, email, key_id)

    @app.post("/api/v2/keys/{key_id}/reveal")
    def reveal_key(key_id: int, email: str = Depends(current_email)):
        """返回明文 key（`data.key` 无 `sk-` 前缀，前端展示时自行补）。"""
        return _wrap(ApiKeyProxy.reveal_key, email, key_id)

    @app.get("/api/v2/logs")
    def logs(
        page: int = Query(1, ge=1),
        size: int = Query(50, ge=1, le=100),
        type: int | None = Query(None),
        start: int | None = Query(None),
        end: int | None = Query(None),
        model: str = Query(""),
        token: str = Query(""),
        group: str = Query(""),
        email: str = Depends(current_email),
    ):
        """用量日志：时间范围 / 模型 / 令牌 / 分组 筛选（参数与 new-api 同名）。"""
        return _wrap(
            ApiKeyProxy.list_logs,
            email,
            page,
            size,
            type,
            start,
            end,
            model,
            token,
            group,
        )

    @app.get("/api/v2/logs/stat")
    def logs_stat(
        type: int = Query(2),
        start: int | None = Query(None),
        end: int | None = Query(None),
        email: str = Depends(current_email),
    ):
        """时间范围内的用量 / RPM / TPM 汇总（日志页顶部 chips）。"""
        return _wrap(ApiKeyProxy.self_stat, email, type, start, end)

    @app.get("/api/v2/keys/today-usage")
    def keys_today_usage(email: str = Depends(current_email)):
        """密钥页「今日净消耗」列：按 token_id 聚合今天的日志消耗。

        单独一个端点（不在列表响应里串行调），失败时前端只是该列显示 —。
        """
        return {"success": True, "data": _wrap(ApiKeyProxy.today_usage_by_key, email)}

    @app.get("/api/v2/pricing")
    def pricing():
        """模型广场数据（公开接口，与门户 `/models` 同源）。

        直连 new-api `GET /api/pricing`；这里不缓存，new-api 自己有缓存。
        """
        base = str(get_config("newapi.url", "http://127.0.0.1:25142")).rstrip("/")
        try:
            r = _get(f"{base}/api/pricing", timeout=10)
            return r.json()
        except Exception as e:
            raise HTTPException(status_code=502, detail={"code": "upstream_unreachable", "message": str(e)[:160]})


# --------------------------------------------------------------------- 内部


def _visible_groups(email: str) -> dict:
    """可用分组去掉 `default`（new-api 会把用户自己的组强制补回列表，这里做展示层过滤）。"""
    try:
        raw = _wrap(ApiKeyProxy.list_groups, email).get("data") or {}
    except HTTPException:
        return {}
    return {k: v for k, v in raw.items() if k not in HIDDEN_GROUPS}


def ApiKeyProxy_has_credential(email: str) -> bool:  # noqa: N802 - 保持与 has_ 命名一致的语感
    from services.NApiCredentials import get_credential

    return get_credential(email) is not None


def _authorize(email: str, password: str) -> dict:
    """签发/续签接入凭据。密码只用一次，不落库、不写日志（日志只记 email 与结果）。"""
    try:
        cred = ensure_credential(email, password)
    except CredentialError as e:
        logger.warning(f"[api-console] op=credential.authorize email={email} ok=0 err={e}")
        return {"success": False, "message": str(e)}
    except Exception as e:
        logger.error(f"[api-console] op=credential.authorize email={email} ok=0 err={e!r}")
        return {"success": False, "message": "internal error"}
    if not cred:
        return {"success": False, "message": "授权失败，请确认密码正确后重试"}
    return {"success": True, "data": {"credential_ok": True, "napi_user_id": cred["napi_user_id"]}}
