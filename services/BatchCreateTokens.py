import time

import requests  # 2026-07-31：捕获 NewAPIClient.create_token 抛的 HTTPError

from services.TokenGroups import list_sale_groups, slug_for_group
from tools.GetNewestRate import get_usd_cny_rate
from tools.LoggerManager import LoggerManager
from services.NewAPIClient import NewAPIClient, TokenConfig

logger = LoggerManager(log_file="batch_create_tokens.log")

# 对外统一 base_url（2026-12 起不再有 image 套餐/图片域名；图片站本身也已在 2026-12 下线，D-090）
API_BASE_URL = "https://api.chat-keeper.com"


def batch_create_tokens(
    n: int,
    group: str,
    price: float,
    admin_client: NewAPIClient,
) -> list | dict:
    """
    批量创建 NewAPI 令牌

    Args:
        n: 创建令牌数量
        group: 目标分组（A 端 new-api `UserUsableGroups` 里除 default 外的组，
               如 `openrouter 原价` / `中转低价`）。分组决定 key 能用哪些模型、什么倍率。
        price: 总价（人民币，额度计算时通过汇率转为美元）
        admin_client: 已认证的 NewAPIClient 实例（由 Depends 注入）

    Returns:
        成功时返回纯列表，每项为格式化消息字符串
        失败时返回 {"status": False, "error": "..."}
        部分失败时返回 {"status": "partial", "tokens": [...], "errors": [...]}

    历史：套餐（data/api.json 的 chat/image）2026-12 取消 —— 它只剩「token 命名」
    和「image 套餐换 base_url」两个作用，而分组本来就决定了模型范围与倍率。
    现在 token 命名用 `batch-<分组 slug>-<ts>-<i>`，base_url 固定 api.chat-keeper.com。
    """
    # ---------------------------------------------------------------
    # Step 1: 校验分组（真源 = new-api UserUsableGroups，剔除 default）
    # ---------------------------------------------------------------
    groups = list_sale_groups()
    if not groups:
        logger.error("读取销售分组失败（A 端 oneapi.options 不可用或为空）")
        return {"status": False, "error": "读取销售分组失败，请检查 A 端 new-api 分组配置"}

    if group not in {g["key"] for g in groups}:
        valid_keys = [g["key"] for g in groups]
        logger.error(f"无效的分组: {group}，有效值为: {valid_keys}")
        return {
            "status": False,
            "error": f"无效的分组: {group}，有效值为: {', '.join(valid_keys)}",
        }

    # ---------------------------------------------------------------
    # Step 2: 获取汇率并计算额度
    # ---------------------------------------------------------------
    rate, local = get_usd_cny_rate()
    if not local:
        logger.warning("汇率获取失败，使用缓存汇率")

    # price 为人民币总价，price / rate 将人民币转为美元，再乘系数得到额度
    remain_quota = int(price / rate * 500000)

    group_slug = slug_for_group(group)

    # ---------------------------------------------------------------
    # Step 3: 循环创建 n 个令牌（永不过期）
    # ---------------------------------------------------------------
    created_tokens = []
    errors = []
    timestamp = int(time.time())

    for i in range(1, n + 1):
        token_name = f"batch-{group_slug}-{timestamp}-{i}"
        try:
            token_data = admin_client.create_token(
                TokenConfig(
                    name=token_name,
                    remain_quota=remain_quota,
                    expired_time=-1,           # 永不过期
                    unlimited_quota=False,
                    model_limits_enabled=False,  # 不限制模型：分组里有什么模型就能用什么
                    model_limits="",
                    group=group,
                )
            )
            token_key = token_data.get("key")
            if not token_key or token_key == "***":
                raise RuntimeError("无法获取有效的 token key")

            formatted = (
                f"欢迎使用您在chat-keeper购买api\n"
                f"base_url: {API_BASE_URL}\n"
                f"api_key为{token_key}  \n"
                f"您购买的分组为{group}\n"
                f"价格为{price}元\n"
                f"请前往 https://www.chat-keeper.com/experience 查询用量和测试key的有效性。\n"
            )
            created_tokens.append(formatted)
            logger.info(f"已创建令牌 #{i}: {token_name} (group={group})")

        except (RuntimeError, requests.exceptions.HTTPError) as e:
            error_msg = f"创建令牌 #{i} ({token_name}) 失败: {e}"
            logger.error(error_msg)
            errors.append(error_msg)
            # 继续创建剩余令牌，不中断批次
            continue

    # ---------------------------------------------------------------
    # Step 5: 组装返回结果
    # ---------------------------------------------------------------
    if errors:
        # 部分或全部失败
        if not created_tokens:
            return {"status": False, "error": "所有令牌创建失败", "details": errors}
        return {"status": "partial", "tokens": created_tokens, "errors": errors}

    # 全部成功，返回纯列表
    return created_tokens
