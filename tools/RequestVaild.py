from pydantic import BaseModel, EmailStr, Field
from typing import Optional


# ==================== 请求模型 ====================

class SendVerificationCodeRequest(BaseModel):
    """发送邮箱验证码请求"""
    email: EmailStr


class RegisterRequest(BaseModel):
    """用户注册请求"""
    username: str
    password: str
    email: EmailStr
    verification_code: str
    aff_code: Optional[str] = None


class UpdateUserQuotaRequest(BaseModel):
    """查询并更新用户额度请求"""
    username: str
    email: EmailStr


class RandomActivationCodeRequest(BaseModel):
    """激活码兑换请求（统一入口，套餐码/claude code 共用）

    claude code 流程忽略 username 字段（按 email 唯一定位 token），
    调用方可传 username=email 或任意值，接口层不校验其与 token 关系。
    """
    code: str
    username: str
    email: str
    password: str


class GenerateActivationCodesRequest(BaseModel):
    """批量生成激活码请求（仅管理员）"""
    username: Optional[str] = None  # 管理员用户名
    password: Optional[str] = None  # 管理员密码
    tasks: list[list] = []  # 格式: [["claude code", 0, count, price], ...]


class AdminAuthRequest(BaseModel):
    """管理员认证请求（通用）"""
    username: Optional[str] = None   # 管理员用户名（方式二账密兼容）
    password: Optional[str] = None   # 管理员密码（方式二账密兼容）
    token: Optional[str] = None      # lobeai 登录接口签发的 token（方式一）


class AdminLoginRequest(BaseModel):
    """管理员登录请求（换取 token）"""
    username: str  # 管理员用户名
    password: str  # 管理员密码


class ActivationCodeStatsRequest(BaseModel):
    """激活码统计查询请求"""
    username: Optional[str] = None
    password: Optional[str] = None


class ResetPasswordRequest(BaseModel):
    """重置密码请求（忘记密码后删除账号）"""
    username: str
    email: EmailStr


class AdminTextUpdateRequest(BaseModel):
    """管理员更新文本请求"""
    username: Optional[str] = None
    password: Optional[str] = None
    key: str  # 文本的 key
    content: str  # 文本内容


class BatchCreateTokensRequest(BaseModel):
    """批量创建 NewAPI 令牌请求（仅管理员）

    2026-12 起「套餐」概念取消：直接选目标分组（A 端 new-api
    `UserUsableGroups` 除 default 外的组），分组决定可用模型与倍率。
    """
    username: Optional[str] = None
    password: Optional[str] = None
    n: int = Field(..., gt=0, le=100)           # 创建数量
    group: str                                  # 目标分组，如 "openrouter 原价" / "中转低价"
    price: float = Field(..., gt=0)             # 总价（人民币，额度计算时会转换为美元）


class QuotaQueryRequest(BaseModel):
    """额度查询请求"""
    token: str  # 用户 token (sk-xxx)


class UsageSummaryRequest(BaseModel):
    """平台套餐用量统计请求（仅管理员）"""
    username: Optional[str] = None
    password: Optional[str] = None
    granularity: str = ""  # 分桶粒度: ""(只累计) | "month" | "week"


class ExperienceRequest(BaseModel):
    """体验接口请求"""
    key: str    # 用户 API key (sk-xxx)
    model: str  # 模型名称
    text: str   # 用户输入的文本


class ExperienceModelsRequest(BaseModel):
    """体验中心模型列表请求（按 key 收敛）"""
    token: str  # 用户 API key (sk-xxx)
class InviteInfoRequest(BaseModel):
    """邀请信息查询请求"""
    email: EmailStr

class InviteCodeRequest(BaseModel):
    """查询用户邀请码（已废弃，请用 /api/invite/info）"""
    email: EmailStr

class InviteRewardsRequest(BaseModel):
    """查询用户累计返利（已废弃，请用 /api/invite/info）"""
    email: EmailStr


class InviteStatsRequest(BaseModel):
    """邀请统计 + 套利排查请求（仅管理员）"""
    include_excluded: bool = False  # 是否包含排除名单（测试号等）的绑定


class ActivationCodeLookupRequest(BaseModel):
    """激活码反查使用邮箱请求（仅管理员）

    只读：按激活码解出 code_id → 查 A 端 activation_codes.used_by。
    """
    username: Optional[str] = None
    password: Optional[str] = None
    token: Optional[str] = None
    code: str  # 激活码原文（base64(payload).base64(HMAC)）


class ActivationCodeRevokeRequest(BaseModel):
    """激活码额度清零 / 退回请求（仅管理员）

    mode="reset"  清零该邮箱对应 key 的全部剩余额度（remain_quota=0）
    mode="refund" 只退回该激活码的面额（最多扣到 0）
    dry_run=True  只预览不写库
    """
    username: Optional[str] = None
    password: Optional[str] = None
    token: Optional[str] = None
    code: str
    mode: str  # reset | refund
    dry_run: bool = False
    reason: str = ""


class AdminAnnouncementsRequest(BaseModel):
    """公告整体保存（多条增删改一次提交）

    真源是 A 端 new-api `console_setting.announcements`，本接口整体覆盖写入。
    enabled=None 表示不动总开关（只改列表）。
    """
    items: list[dict] = []
    enabled: Optional[bool] = None
