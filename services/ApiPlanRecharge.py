"""API 套餐激活码入账（D-097）—— 钱进 A 端 new-api **用户钱包**（`users.quota`）。

与 Claude Code 那条线的区别（别混）：

| | Claude Code 套餐 | API 套餐（本文件） |
|---|---|---|
| 入账对象 | B 端 `tokens`（`Claude Code - <email>` 这把 key 的 `remain_quota`） | A 端 `users.quota`（用户自己的钱包） |
| 消费方式 | 容器里 claude code 用那把 key | 用户自建 key（`unlimited_quota=true` 时只扣钱包），或游乐场 |
| 代码 | `services/ClaudeCodeActivation.py` | 本文件 |

为什么用 `POST /api/user/manage` 而不是直接 UPDATE 库：
new-api 的 `manageUserQuota` 会写 `logs`（`LogTypeTopup`）做审计，并处理缓存；
直接改表会绕过审计，事后无法对账（D-097 复查指标要求"钱包入账可核算"）。
"""
from __future__ import annotations

from tools.DbScript import NewApiDatabaseManager
from tools.LoggerManager import LoggerManager
from tools.SharedAdminSession import get_admin_client

logger = LoggerManager(log_file="api_plan_recharge.log")

QUOTA_TO_USD = 500000.0


class RechargeError(Exception):
    """入账失败（调用方保持激活码未使用状态）"""


def find_user_id(email: str) -> int:
    """按 email（大小写不敏感）查 A 端 new-api 用户 id；查不到再按 username 兜底。

    为什么要有 username 兜底：new-api 的注册接口**只在开启邮箱验证时才写 email**
    （`controller/user.go:273-275` 的 `if common.EmailVerificationEnabled`）。线上开了所以
    都有 email；本地 dev 关着，测试用户的 email 会是空的，兜底能让本地也跑通。
    线上主键仍是 email —— 门户/登录都用 email 定位。
    """
    db = NewApiDatabaseManager()
    rows = db.execute_query(
        "SELECT id FROM users WHERE lower(email) = lower(%s) OR username = %s ORDER BY (lower(email) = lower(%s)) DESC LIMIT 1",
        (email, email, email),
    )
    return int(rows[0][0]) if rows else 0


def recharge_api_wallet(email: str, quota: int) -> dict:
    """给该用户的 API 钱包加额度（额度单位 = quota，500000 = 1 USD）。

    返回 `{"ok": True, "user_id", "quota_added"}`；失败抛 `RechargeError`。
    """
    quota = int(quota or 0)
    if quota <= 0:
        raise RechargeError(f"invalid quota: {quota}")

    user_id = find_user_id(email)
    if not user_id:
        raise RechargeError(f"new-api user not found for {email}")

    client = get_admin_client()
    resp = client.session.post(
        f"{client.base_url}/api/user/manage",
        json={"id": user_id, "action": "add_quota", "mode": "add", "value": quota},
        timeout=20,
    )
    try:
        body = resp.json() or {}
    except Exception:
        body = {}
    if resp.status_code != 200 or not body.get("success"):
        raise RechargeError(
            f"manage add_quota failed: status={resp.status_code} msg={str(body.get('message'))[:160]}"
        )

    logger.info(
        f"[api-recharge] email={email} uid={user_id} quota=+{quota} "
        f"(≈{round(quota / QUOTA_TO_USD, 2)} USD) ok=1"
    )
    return {"ok": True, "user_id": user_id, "quota_added": quota}
