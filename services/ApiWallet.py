"""API 钱包（D-097）—— api-console 概览页与门户个人中心共用。

两个口径，别混：

| 指标 | 来源 | 说明 |
|---|---|---|
| 账户余额 `quota` | A 端 new-api `users.quota` | 走 `/api/user/self`（用户的 `nap_` 令牌），单位 quota（500000 = 1 USD） |
| 累计充值 | A 端 `oneapi.activation_codes` | `plan_level='api'` 且 `used_by = email` 的 `quota` 求和 |

为什么不复用 `services/UpdateUserQuotaRequest.py`：那是**Claude Code** 那条线（B 端 `server_b`
balance），数据源在 B 端、口径是 `Claude Code - <email>` 这一把 key。API 这条线的钱在
A 端 `users.quota`，两套池子互不相通（D-097「明确不做」第一条）。
"""
from __future__ import annotations

# 2026-12-13（D-111）：累计充值求和读 lobeai 库的 activation_codes
from tools.DbScript import ActivationDatabaseManager
from tools.GetNewestRate import get_usd_cny_rate
from tools.LoggerManager import LoggerManager

from services import ApiKeyProxy

logger = LoggerManager(log_file="api_wallet.log")

QUOTA_TO_USD = 500000.0


def get_wallet(email: str) -> dict:
    """返回 API 钱包快照（best-effort，任何一侧失败都不抛，字段给 0）。

    `{"quota", "quota_usd", "quota_cny", "used_usd", "recharged_cny", "rate"}`
    """
    out = {
        "quota": 0,
        "quota_usd": 0.0,
        "quota_cny": 0.0,
        "used_usd": 0.0,
        "recharged_cny": 0.0,
        "rate": None,
    }
    try:
        rate, _ = get_usd_cny_rate()
    except Exception:
        rate = None
    out["rate"] = rate

    # 余额 / 已用：new-api 侧（用户自己的令牌）
    try:
        data = ApiKeyProxy.self_info(email).get("data") or {}
        quota = int(data.get("quota") or 0)
        used = int(used_quota_default(data))
        out["quota"] = quota
        out["quota_usd"] = round(quota / QUOTA_TO_USD, 4)
        out["used_usd"] = round(used / QUOTA_TO_USD, 4)
        if rate:
            out["quota_cny"] = round(quota / QUOTA_TO_USD * rate, 2)
    except Exception as e:
        logger.warning(f"[api-wallet] balance email={email} ok=0 err={e}")

    # 累计充值：API 套餐激活码（只算 api 这一种）
    try:
        db = ActivationDatabaseManager()
        rows = db.execute_query(
            "SELECT COALESCE(sum(quota), 0) FROM activation_codes "
            "WHERE plan_level = 'api' AND used_at IS NOT NULL AND lower(used_by) = lower(%s)",
            (email,),
        )
        total_quota = int(rows[0][0] or 0) if rows else 0
        if rate:
            out["recharged_cny"] = round(total_quota / QUOTA_TO_USD * rate, 2)
    except Exception as e:
        logger.warning(f"[api-wallet] recharged email={email} ok=0 err={e}")

    return out


def used_quota_default(data: dict) -> int:
    """兼容不同版本的字段名（`used_quota` / `usedQuota`）。"""
    return int(data.get("used_quota") or data.get("usedQuota") or 0)
