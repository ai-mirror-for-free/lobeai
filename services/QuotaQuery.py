"""
额度查询服务
根据用户 token (sk-xxx) 查询剩余人民币余额
"""
from tools.DbScript import NewApiDatabaseManager
from tools.GetNewestRate import get_usd_cny_rate
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="quota_query.log")

MIN_TOKEN_LEN = 10   # 库里 key 恒为 48 位，这里只做明显垃圾输入的兜底
MAX_TOKEN_LEN = 128  # 防御超长输入（原实现没有上限，会把整段 JSON 塞进 SQL 参数）


def normalize_token(raw: str) -> str:
    """把用户粘贴的 Key 归一成 new-api `tokens.key` 的形态（48 位、无 `sk-` 前缀）。

    为什么需要：库里 `tokens.key` 是 48 位、**不带** `sk-`、大小写敏感，而用户
    从 Claude Code 配置 / curl 示例里复制时多半带着 `sk-`，门户输入框占位符
    历史上也写着「sk-...」。原实现 `WHERE key = %s` 精确匹配 → 带前缀必然查不到，
    线上 `/api/quota` 历史响应里 45 字节的「未找到该 token」出现 188 次，是最高频
    的失败形态（2026-12-04 用户报障回溯）。

    只剥前缀和首尾空白，**不做大小写归一**（库里 key 区分大小写）。
    """
    token = (raw or "").strip()
    if token[:3].lower() == "sk-":
        token = token[3:].strip()
    return token


def _fail(message: str) -> dict:
    """失败响应。

    `message` 供前端直接给用户看（home-front `checkQuota` 优先读它）；
    `error` 保留是历史字段，老前端缓存（index.html 未刷新）仍读它。
    """
    return {"status": False, "message": message, "error": message}


def query_quota(token_key: str) -> dict:
    """
    根据 token key 查询人民币余额

    Args:
        token_key: 用户令牌 (sk-xxx / 48 位裸 key 均可)

    Returns:
        {"status": True, "balance": "10.00", "unlimited": False}
    """
    token_key = normalize_token(token_key)

    if len(token_key) < MIN_TOKEN_LEN or len(token_key) > MAX_TOKEN_LEN:
        logger.info(
            f"[quota] 非法 key 长度: len={len(token_key)} prefix={token_key[:6]}"
        )
        return _fail("Key 格式不正确：请粘贴完整 Key（48 位字符），不要带多余空格")

    db = NewApiDatabaseManager()
    try:
        db.connect()
        if not db.conn:
            return _fail("查询服务暂时不可用，请稍后重试")

        result = db.execute_query(
            "SELECT remain_quota, unlimited_quota, name, status "
            "FROM tokens WHERE key = %s",
            (token_key,)
        )
        db.disconnect()

        if not result:
            # 前端 bug 曾把这条原因吞成「查询失败」，这里落一条日志便于以后核对
            logger.info(
                f"[quota] 未找到 key: len={len(token_key)} prefix={token_key[:6]}"
            )
            return _fail(
                "未找到该 Key：请确认已复制完整且不带 sk- 前缀；"
                "若这是 Claude Code 的 Key，请到「个人中心」查额度"
            )

        row = result[0]
        remain_quota = row[0]
        unlimited = row[1]

        # 检查状态
        status_code = row[3]
        if status_code == 2:
            logger.info(f"[quota] key 已禁用: prefix={token_key[:6]}")
            return _fail("该 Key 已被禁用，请联系客服")
        if status_code == 3:
            logger.info(f"[quota] key 已过期: prefix={token_key[:6]}")
            return _fail("该 Key 已过期，请重新获取")

        if unlimited:
            return {"status": True, "balance": "无限制", "unlimited": True}

        # 获取汇率，将额度转为人民币
        rate, _ = get_usd_cny_rate()
        balance_rmb = remain_quota / 500000 * rate

        return {
            "status": True,
            "balance": f"{balance_rmb:.2f}",
            "balance_raw": round(balance_rmb, 2),
            "unlimited": False,
        }

    except Exception as e:
        logger.error(f"查询额度失败: {e}")
        return _fail("查询失败，请稍后重试，或联系客服")
    finally:
        try:
            db.disconnect()
        except:
            pass
