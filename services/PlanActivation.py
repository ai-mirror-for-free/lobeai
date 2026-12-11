"""判断用户开通过哪些产品线（D-097）—— **以激活码为准**。

两条产品线互不相通，开通状态也各自独立：

| 产品线 | 判定依据 | 开通后能用什么 |
|---|---|---|
| Claude 网页镜像 | 有一条 `plan_level='claude code'` 且已使用的激活码 | 「开始聊天」→ claude.chat-keeper.com |
| API 接口 | 有一条 `plan_level='api'` 且已使用的激活码 | 「API 管理」→ api.chat-keeper.com |

为什么只看激活码、不看余额：用户可能余额耗尽但仍在有效期内（或者反过来，手工加过额度但从没买过套餐）。
个人中心要回答的是"这个人买过这条产品线吗"，激活码是唯一可信的购买凭证。

历史遗留：`plan_level='image'`（图片站，2026-12 下线，D-090）不参与判定。
"""
from __future__ import annotations

# 2026-12-13（D-111）：activation_codes 已迁到 lobeai 库
from tools.DbScript import ActivationDatabaseManager
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="plan_activation.log")

CLAUDE_PLAN = "claude code"
API_PLAN = "api"


def activated_plans(email: str) -> dict:
    """返回 `{"claude": bool, "api": bool}`；查询失败一律返回 False（fail-closed）。"""
    out = {"claude": False, "api": False}
    email = (email or "").strip()
    if not email:
        return out
    try:
        db = ActivationDatabaseManager()
        rows = db.execute_query(
            "SELECT DISTINCT plan_level FROM activation_codes "
            "WHERE used_at IS NOT NULL AND lower(used_by) = lower(%s)",
            (email,),
        )
    except Exception as e:
        logger.warning(f"[plan-activation] query email={email} ok=0 err={e}")
        return out

    levels = {str(r[0]) for r in (rows or [])}
    out["claude"] = CLAUDE_PLAN in levels
    out["api"] = API_PLAN in levels
    return out
