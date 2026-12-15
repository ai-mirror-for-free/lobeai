"""
激活码兑换服务 —— 两条产品线（D-097）

- plan_level == "claude code" → ClaudeCodeActivation：B 端建/累加
  名为 "Claude Code - {email}" 的 token（容器里 claude code 用它消费）
- plan_level == "api"         → ApiPlanRecharge：A 端 `users.quota`（用户钱包）
  加额度，之后用户在 api-console 自助建 key、或用游乐场消费
- 其他 plan_level（历史 image / default / vip / svip）→ 明确拒绝，且不消耗激活码
  （图片站 plan_level="image" 已于 2026-12 下线，见 D-090）

两条线互不相通：Claude Code 的钱在 B 端 token，API 的钱在 A 端钱包（D-097「明确不做」）。

成功才标记激活码为已使用；任一步骤失败激活码保持未用状态。
"""
from tools.LoggerManager import LoggerManager
from tools.ActivationCodeManager import ActivationCodeManager

logger = LoggerManager(log_file="activation_code.log")

# API 套餐（钱进 A 端钱包，D-097）
API_PLAN_LEVEL = "api"


def _redeem_claude(
    code_id: str,
    code: str,
    email: str,
    password: str,
    quota: int,
) -> dict:
    """
    兑换 claude_code 激活码（走 ClaudeCodeActivation）
    """
    from services.ClaudeCodeActivation import (
        CLAUDE_PLAN_LEVEL,
        redeem_claude_token_after_validation,
    )
    try:
        return redeem_claude_token_after_validation(
            code_id=code_id,
            code=code,
            email=email,
            password=password,
            quota=quota,
        )
    except Exception as e:
        logger.error(f"[claude_code] 兑换异常: {e}, email={email}")
        return {"status": False, "message": f"兑换异常: {e}"}


def _redeem_api(code_id: str, email: str, quota: int) -> dict:
    """兑换 API 套餐激活码：A 端 `users.quota` 加额度（D-097）。"""
    from services.ApiPlanRecharge import RechargeError, recharge_api_wallet

    try:
        result = recharge_api_wallet(email, quota)
    except RechargeError as e:
        logger.error(f"[api] 钱包入账失败: {e}, email={email}, code_id={code_id}")
        return {"status": False, "message": f"钱包入账失败：{e}"}
    except Exception as e:
        logger.error(f"[api] 兑换异常: {e!r}, email={email}, code_id={code_id}")
        return {"status": False, "message": f"兑换异常: {e}"}

    from tools.GetNewestRate import get_usd_cny_rate

    try:
        rate, _ = get_usd_cny_rate()
        rmb = round(quota / 500000.0 * rate, 2)
    except Exception:
        rmb = None
    # 固定两位小数：round(10.0, 2) 仍是 10.0，直接 f-string 会显示「¥10.0」
    tip = f"（约 ¥{rmb:.2f}）" if rmb is not None else ""
    return {
        "status": True,
        "message": f"已充值到 API 钱包{tip}，请到 API 控制台创建密钥后使用",
        "data": {"quota": result.get("quota_added"), "user_id": result.get("user_id")},
    }


def random_activation_code(
    code: str,
    username: str,
    email: str,
    password: str,
) -> dict:
    """
    兑换激活码

    流程:
    1. random_code 验证激活码 + 查库确认未使用 (不标记已用)
    2. 只认 plan_level == "claude code" 或 "api"，其他类型（含已下线的 image）直接拒绝
    3. 兑换成功后标记激活码为已使用（used_at/used_by，不删行）
    4. 邀请返利：已下线（D-098），兑换不再触发任何返利

    Args:
        code: 激活码
        username: 用户名（Claude Code 流程忽略）
        email: 用户邮箱（同时用于 token name 唯一标识）
        password: 用户密码

    Returns:
        兑换结果
    """
    manager = ActivationCodeManager()
    from services.ClaudeCodeActivation import CLAUDE_PLAN_LEVEL

    # 1) 验证激活码（不标记已使用）
    success, message, plan_info = manager.random_code(code, used_by=email)
    if not success:
        logger.warning(f"激活码验证失败: {message}, email={email}")
        return {"status": False, "message": message}

    plan_level = plan_info["plan_level"]
    code_id = plan_info["code_id"]
    days = plan_info.get("days", 0)
    quota = int(plan_info.get("quota", 0) or 0)

    # 2) 只认两种 plan_level，其余（含已下线的 image）显式拒绝（不消耗激活码）
    if plan_level not in (CLAUDE_PLAN_LEVEL, API_PLAN_LEVEL):
        logger.warning(
            f"激活码 plan_level={plan_level} 已下线，拒绝兑换 code_id={code_id}, email={email}"
        )
        return {
            "status": False,
            "message": "该激活码对应的套餐已下线，请联系客服更换",
        }

    if quota <= 0:
        logger.error(f"[{plan_level}] 激活码 quota 无效: {quota}, email={email}")
        return {"status": False, "message": "激活码额度无效"}

    if plan_level == API_PLAN_LEVEL:
        routed = _redeem_api(code_id=code_id, email=email, quota=quota)
    else:
        routed = _redeem_claude(
            code_id=code_id,
            code=code,
            email=email,
            password=password,
            quota=quota,
        )

    if not routed.get("status"):
        # 子流程失败 → 激活码保持未用状态
        return routed

    # 3) 仅在子流程全部成功后，才标记激活码为已使用
    manager.mark_as_used(code_id, used_by=email)

    # 3.2) 邀请返利已彻底下线（D-098）：兑换激活码不再给邀请人返任何额度。
    #      历史 invite_rewards 记录与已发返利保留不动（泼出去的水），
    #      但本文件不再读写 invite_*，也不再有 reward_inviter_via_server_b 调用。

    # 4) 组装响应（透传子流程字段）
    return {
        "status": True,
        "message": routed.get("message", "激活成功"),
        "plan_info": {
            "plan_level": plan_level,
            # D-112：赠送码兑换仍然正常发额度，只是不计入营收统计
            "is_gift": bool(plan_info.get("is_gift")),
            "token_key": routed.get("token_key"),
            "name": routed.get("name"),
            "group": routed.get("group"),
            "model_limits": routed.get("model_limits"),
            "expired_time": routed.get("expired_time"),
            "quota_added": routed.get("quota_added"),
            "quota_total": routed.get("quota_total"),
        },
    }
