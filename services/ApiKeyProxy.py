"""api-console → new-api 的转发层（D-097）。

该模块只做一件事：拿该用户的 `nap_` 接入凭据（`services/NApiCredentials.py`），
把 api-console 的请求转发到 new-api 的 `/api/token/*` `/api/log/self` 等接口，
并把 new-api 的响应原样带回来。

为什么不自己读写 oneapi 库
--------------------------
写 `tokens` 表看起来更快，但会绕过 new-api 的缓存失效、审计日志（`logs` 表）、
`max_user_tokens` 上限与字段校验，后续升级对不上账。**一律走 HTTP 接口**。

权限边界（scope 在令牌里写死，不是这里控制的）
---------------------------------------------
    api_key:read    列 key / 详情 / 自动分组
    api_key:write   建 / 改 / 删 key
    api_key:reveal  取明文 key（`POST /api/token/:id/key`）
    profile:read    账户资料与可用分组
    usage:read      用量日志
    wallet:read     余额
没有 `wallet:write`（不能充值/转账），没有 `user:*`（动不了别人）。
"""
from __future__ import annotations

import requests

from services.NApiCredentials import CredentialError, get_credential, mark_revoked, touch
from tools.ConfigManager import get_config
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="api_key_proxy.log")

HTTP_TIMEOUT = 20

# 今日消耗统计最多拉多少页日志（1 页 100 条），防止某天大流量把接口拖死
PAGE_LIMIT = 10


class CredentialMissing(Exception):
    """该用户还没有接入凭据（没在门户登录过 / 签发失败 / 表未建）"""


class CredentialRevoked(Exception):
    """令牌已被用户在原生后台撤销，需要重新授权"""


class UpstreamError(Exception):
    """new-api 不可达或返回非 2xx"""


def _base_url() -> str:
    return str(get_config("newapi.url", "http://127.0.0.1:25142")).rstrip("/")


def _credential(email: str) -> dict:
    cred = get_credential(email)
    if not cred:
        raise CredentialMissing(f"no credential for {email}")
    return cred


def _call(email: str, method: str, path: str, *, params=None, body=None) -> dict:
    """转发一次请求，返回 new-api 的 JSON 体。"""
    cred = _credential(email)
    s = requests.Session()
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cred['token']}",
        "New-Api-User": str(cred["napi_user_id"]),
    }
    url = f"{_base_url()}{path}"
    try:
        resp = s.request(method, url, headers=headers, params=params, json=body, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        logger.warning(f"[api-console] op={method} {path} email={email} ok=0 err=unreachable {e}")
        raise UpstreamError(f"new-api unreachable: {e}") from e

    if resp.status_code in (401, 403):
        # 令牌被撤销 / 过期：标记作废，前端提示重新授权
        mark_revoked(email, reason=f"upstream_{resp.status_code}")
        logger.warning(f"[api-console] op={method} {path} email={email} ok=0 err=credential_revoked")
        raise CredentialRevoked(f"credential revoked ({resp.status_code})")

    try:
        data = resp.json() or {}
    except Exception:
        raise UpstreamError(f"non-json response ({resp.status_code})")

    if resp.status_code >= 400 or data.get("success") is False:
        logger.info(
            f"[api-console] op={method} {path} email={email} ok=0 status={resp.status_code} "
            f"msg={str(data.get('message'))[:120]}"
        )
    else:
        touch(email)
        logger.info(f"[api-console] op={method} {path} email={email} ok=1 status={resp.status_code}")
    return data


# ------------------------------------------------------------------ key 管理


def list_keys(email: str, page: int = 1, size: int = 20) -> dict:
    """`GET /api/token/` —— 只返回该用户自己的 key。"""
    return _call(email, "GET", "/api/token/", params={"p": page, "size": size})


def create_key(email: str, payload: dict) -> dict:
    """`POST /api/token/` —— payload 由前端给，字段与 new-api 一致。

    关键字段：`name` / `group` / `unlimited_quota` / `remain_quota`（quota 单位）/
    `expired_time`（-1 永久）/ `model_limits_enabled` + `model_limits` / `allow_ips`。
    """
    return _call(email, "POST", "/api/token/", body=payload)


def update_key(email: str, payload: dict) -> dict:
    """`PUT /api/token/` —— 全字段更新（名称/分组/额度/过期/限制/IP）。"""
    return _call(email, "PUT", "/api/token/", body=payload)


def set_key_status(email: str, token_id: int, status: int) -> dict:
    """只改启用状态（new-api 的 `?status_only=true` 分支）。

    单独开一个端点而不是复用 update_key：全量更新要带齐所有字段，
    前端只想切个开关时传全量容易把别的字段覆盖成空（历史上踩过同类问题）。
    1 = 启用，2 = 禁用（new-api `common.TokenStatusEnabled/Disabled`）。
    """
    return _call(
        email, "PUT", "/api/token/", params={"status_only": "true"},
        body={"id": int(token_id), "status": int(status)},
    )


def delete_key(email: str, token_id: int) -> dict:
    return _call(email, "DELETE", f"/api/token/{int(token_id)}")


def reveal_key(email: str, token_id: int) -> dict:
    """取明文 key。返回体里是 `data.key`（**无 `sk-` 前缀**，前端展示时要补）。"""
    return _call(email, "POST", f"/api/token/{int(token_id)}/key")


def auto_groups(email: str) -> dict:
    return _call(email, "GET", "/api/token/auto-groups")


# ------------------------------------------------------------------ 账户 / 用量


def self_info(email: str) -> dict:
    """`GET /api/user/self` —— quota / used_quota / group。"""
    return _call(email, "GET", "/api/user/self")


def list_groups(email: str) -> dict:
    """`GET /api/user/self/groups` —— 该用户**可用**分组与倍率。

    注意 new-api 会把用户自己的 `user_group` 强制补回列表（`service/group.go`），
    所以 `default` 一定会出现；"过滤 default" 是展示层的事（api-console 前端 + 这里）。
    """
    return _call(email, "GET", "/api/user/self/groups")


def list_logs(
    email: str,
    page: int = 1,
    size: int = 50,
    log_type: int | None = None,
    start: int | None = None,
    end: int | None = None,
    model_name: str = "",
    token_name: str = "",
    group: str = "",
) -> dict:
    """`GET /api/log/self` —— 用量日志（支持时间范围 / 模型 / 令牌 / 分组筛选）。

    参数名与 new-api 一致：`p`、`page_size`、`type`、`start_timestamp`、`end_timestamp`、
    `model_name`、`token_name`、`group`（见 controller/log.go:logFilterFromQuery）。
    """
    params: dict = {"p": page, "page_size": size}
    if log_type:
        params["type"] = log_type
    if start:
        params["start_timestamp"] = start
    if end:
        params["end_timestamp"] = end
    if model_name:
        params["model_name"] = model_name
    if token_name:
        params["token_name"] = token_name
    if group:
        params["group"] = group
    return _call(email, "GET", "/api/log/self", params=params)


def self_stat(
    email: str, log_type: int | None = 2, start: int | None = None, end: int | None = None
) -> dict:
    """`GET /api/log/self/stat` —— 时间范围内的用量/RPM/TPM 汇总。"""
    params: dict = {}
    if log_type:
        params["type"] = log_type
    if start:
        params["start_timestamp"] = start
    if end:
        params["end_timestamp"] = end
    return _call(email, "GET", "/api/log/self/stat", params=params)


def today_usage_by_key(email: str) -> dict:
    """今天每个 key 的消耗（quota），按 token_id 聚合。

    数据源 `GET /api/log/self?type=2&start_timestamp=今天0点`，日志里带 `token_id`。
    分页拉到最后（上限 PAGE_LIMIT 页，防止某天大流量把接口拖死），超过则按已拉到的部分统计。
    """
    import time as _time

    now = int(_time.time())
    midnight = int(_time.mktime(_time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1)))
    agg: dict[int, int] = {}
    size = 100
    for page in range(1, PAGE_LIMIT + 1):
        resp = _call(
            email,
            "GET",
            "/api/log/self",
            params={
                "p": page,
                "size": size,
                "type": 2,
                "start_timestamp": midnight,
                "end_timestamp": now,
            },
        )
        items = ((resp or {}).get("data") or {}).get("items") or []
        if not isinstance(items, list) or not items:
            break
        for it in items:
            if not isinstance(it, dict):
                continue
            tid = it.get("token_id")
            if not tid:
                continue
            agg[int(tid)] = agg.get(int(tid), 0) + int(it.get("quota") or 0)
        if len(items) < size:
            break
    return {"midnight": midnight, "by_token": agg}


def call_raw(email: str, method: str, path: str, *, params=None, body=None) -> dict:
    """原样转发一次 new-api 请求（统计类接口用：/api/data/self、/api/status 等）。

    与上面那些具名函数等价，只是路径由调用方决定，避免为每个只读统计接口加一个包装。
    """
    return _call(email, method, path, params=params, body=body)


__all__ = [
    "CredentialMissing",
    "CredentialRevoked",
    "UpstreamError",
    "auto_groups",
    "create_key",
    "delete_key",
    "list_groups",
    "list_keys",
    "list_logs",
    "reveal_key",
    "self_info",
    "self_stat",
    "call_raw",
    "today_usage_by_key",
    "update_key",
]
