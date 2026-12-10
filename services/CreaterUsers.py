"""
自动创建用户服务

1. 接收用户信息作为入参
2. 在 NewAPI 中注册用户账号
3. 在 users_center 表中初始化一行（plan_level="default"，仅作历史占位字段）。
   - 默认 / vip / svip 套餐已下线，本字段不再参与任何业务判断。
   - Claude Code 激活码由 server_b 侧独立委派处理，不在 users_center 写记录。

注意：当前服务不直接创建 NewAPI token，所有 key 一律通过激活码分配。
"""

import json
from datetime import datetime
from tools.LoggerManager import LoggerManager
from tools.DbScript import NewApiDatabaseManager
from services.NewAPIClient import NewAPIClient

newapidata = NewApiDatabaseManager()
newapiclient = NewAPIClient()
logger = LoggerManager(log_file="user_manager.log")


def main_register_user(
    username: str, password: str, email: str, verification_code: str
):
    """注册新用户。

    2026-12（D-098）起邀请码系统已彻底下线：本函数不再接受、不再校验邀请码，
    也不再写 `invite_bindings`。`RegisterRequest.aff_code` 字段仅为兼容旧前端
    缓存 JS 而保留，传了也被忽略。
    """
    # 永久黑名单闸门 #2（D-075，权威拦截点）：销号过的邮箱禁止再次注册，
    # 含 gmail 别名归一（a.b+c@gmail.com 与 ab@gmail.com 视为同一人）。
    # 放这里而不是路由层：任何将来新增的注册入口都会经过此函数。
    from services.EmailBlacklist import check_email as _blacklist_check
    if _blacklist_check(email) == "banned":
        logger.warning(f"[blacklist] register rejected email={email} username={username}")
        return {
            "success": False,
            "message": "该邮箱已被限制注册，如有疑问请联系客服",
        }

    # NewAPI 注册（不再透传 aff_code：D-098 后新用户不建立任何邀请关系）
    try:
        newapiclient.register(
            username, password, email, verification_code
        )
        logger.info(f"新用户已创建: 用户名:{username}, 邮箱:{email}")
    except RuntimeError as e:
        logger.error(f"用户名已经存在: {e}, 请更换用户名")
        return {
            "success": False,
            "message": "用户名或邮箱已存在，请更换后重试",
        }

    # 检查是否为忘记密码恢复（users_center 中是否已有该邮箱记录）
    newapidata.connect()
    existing = newapidata.execute_query(
        "SELECT token, plan_level FROM users_center WHERE email = %s", (email,)
    )
    newapidata.disconnect()

    if existing:
        # 忘记密码恢复：仅复用已有记录，不重复插入
        logger.info(f"用户 {username} 为忘记密码恢复，复用已有记录: {email}")
        return {
            "success": True,
            "message": "密码已恢复，欢迎回来",
            "data": {
                "username": username,
                "password": password,
                "email": email,
            },
        }

    # 新用户：仅在 users_center 初始化一行
    # - plan_level = "default" （历史占位字段，套餐已下线，不再参与判断）
    # - token 必须写 NULL 而非空串：token 列有唯一约束，空串会被已有空串行卡死
    newapidata.connect()
    init_ok = newapidata.execute_command(
        "INSERT INTO users_center (name, email, plan_level, plan_price, days_left, quota_left, recharge, token) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (username, email, "default", 0, 0, 0, 0, None),
    )
    newapidata.disconnect()
    if init_ok:
        logger.info(
            f"用户 {username} 已在 users_center 初始化: plan_level=default (历史占位)"
        )
    else:
        logger.error(
            f"用户 {username} users_center 初始化失败，请人工检查 users_center 表"
        )

    return {
        "success": True,
        "message": "用户已创建成功, 请使用 Claude Code 激活码激活",
        "data": {
            "username": username,
            "password": password,
            "email": email,
            "verification_code": verification_code,
        },
    }
