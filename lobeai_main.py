import requests
from fastapi import FastAPI, Depends, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from services.NewAPIClient import NewAPIClient
from tools.LoggerManager import LoggerManager
from tools.RequestVaild import *
from tools.VerifyAdmin import get_admin_client, _check_admin_credentials
from tools.AdminTokenManager import issue_token, TOKEN_TTL, verify_token

# 初始化 FastAPI 应用
app = FastAPI(title="LobeAI API", version="1.0.0")
loggre = LoggerManager()

# ==================== 中间件 ====================

# 原 ProtectionMiddleware（任意 404 即封该 IP 1 小时）已于 2026-12-04 移除：
# A 端 UFW 只放行 Cloudflare 回源网段访问 80/443，IP+端口直连与扫描已进不来；
# 而这层会把正常用户的误点/失效链接放大成「整站 API 挂 1 小时」（见 decisions D-070）。

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# ==================== API 端点 ====================


@app.post("/api/reset-password")
async def reset_password(request: ResetPasswordRequest, req: Request):
    """
    忘记密码后重置账号

    校验用户名+邮箱后，从 NewAPI 数据库中删除用户。
    IP 限流：每小时 3 次失败尝试，超限封禁 1 天。
    """
    from services.ResetPassword import reset_password as do_reset

    return do_reset(request.username, request.email, req)


@app.post("/api/send-verification-code")
async def send_verification_code(request: SendVerificationCodeRequest):
    """
    1. 发送邮箱验证码
    Args:
        request: 包含邮箱地址的请求体
    """
    from services.ResendDeliveryChecker import (
        is_known_bounced,
        check_email_delivery,
        mark_bounced,
    )

    email = request.email

    # 永久黑名单闸门 #1（D-075）：销号过的邮箱连验证码都不发——
    # 一是省邮件额度，二是不给攻击者「邮箱还能收码」的暗示。
    from services.EmailBlacklist import check_email as _blacklist_check
    if _blacklist_check(email) == "banned":
        loggre.warning(f"[blacklist] send-verification-code blocked email={email}")
        # 文案与注册/登录一致，不透露原因（避免据此调整策略）
        return {"message": "该邮箱已被限制注册，如有疑问请联系客服"}

    if is_known_bounced(email):
        loggre.warning(f"该邮箱此前已确认退信，拒绝发送: {email}")
        return {"message": "发送失败: 该邮箱不存在或无法接收邮件，请检查邮箱地址"}

    new_api_client = NewAPIClient()
    try:
        new_api_client.send_verification_code(email)
        # 轮询 Resend 投递状态：硬退信（550 邮箱不存在）同步反馈给用户
        delivery = check_email_delivery(email)
        if delivery == "bounced":
            mark_bounced(email)
            loggre.warning(f"验证码投递硬退信（邮箱可能不存在）: {email}")
            return {"message": "发送失败: 该邮箱不存在或无法接收邮件，请检查邮箱地址"}
        loggre.info("验证码已发送，请检查邮箱")
        return {"message": "验证码已发送，请检查邮箱"}
    except (RuntimeError, requests.exceptions.HTTPError) as e:
        loggre.error(f"发送失败: {e}")
        return {"message": f"发送发送失败: {e}"}


@app.post("/api/register")
async def register_user(request: RegisterRequest):
    """
    2. 用户注册

    Args:
        request: 包含注册信息的请求体

    Returns:
        注册成功消息和用户信息
    """
    from services.CreaterUsers import main_register_user

    result = main_register_user(
        username=request.username,
        password=request.password,
        email=request.email,
        verification_code=request.verification_code,
        aff_code=request.aff_code,
    )
    # 业务拒绝（邀请码不符合条件/用户名已存在等）返回 400，
    # 前端对 4xx 有现成的错误展示逻辑，避免 200+success:false 被误当成功
    if isinstance(result, dict) and result.get("success") is False:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=400, content=result)
    return result


@app.post("/api/random-activation-code")
async def random_activation_code(request: RandomActivationCodeRequest):
    """
    激活码兑换接口（仅 Claude Code）

    - "claude code"  → 创建/累加 NewAPI token "Claude Code - {email}"
                        (三模型白名单, 永不过期, group="claude code")
                        key 存在则累加 remain_quota，不换 key
    - 其他 plan_level（如历史 default/vip/svip）→ 明确拒绝，且不消耗激活码
    """
    from services.RandomActivationCode import random_activation_code

    return random_activation_code(
        code=request.code,
        username=request.username,
        email=request.email,
        password=request.password,
    )



# ==================== 管理员接口 ====================


@app.post("/api/admin/login")
async def admin_login(request: AdminLoginRequest):
    """
    【管理员】登录换取 lobeai token

    账密本地比对（NEWAPI_USER + 解密密码），不向 new-api 发起登录，
    因此不产生任何 new-api 会话。token 有效期 24 小时。
    """
    import time

    if not _check_admin_credentials(request.username, request.password):
        raise HTTPException(status_code=401, detail="登录失败")

    token = issue_token(request.username)
    return {
        "success": True,
        "data": {
            "token": token,
            "token_type": "Bearer",
            "expires_at": int(time.time()) + TOKEN_TTL,
            "expires_in": TOKEN_TTL,
        },
    }


@app.post("/api/admin/verify")
async def admin_verify(request: dict):
    """
    【内部】校验管理员 token 是否有效（img-keeper 等兄弟服务复用 ais 登录态）

    为什么需要：管理后台已并入 home-admin（admin.chat-keeper.com），登录态由本服务
    签发且只存在进程内存里（不是 JWT，无法共享密钥验签），兄弟服务只能回调这里确认。
    只回答"这个 token 是不是有效管理员"，不返回任何业务数据。

    调用方：img-keeper `middle.js` 的 adminFromLobeai（同机 127.0.0.1，结果缓存 60s）。
    """
    info = verify_token(str((request or {}).get("token") or ""))
    if not info:
        return {"valid": False}
    return {"valid": True, "username": info.get("username"), "expires_at": info.get("expires_at")}


@app.post("/api/admin/image-plans")
async def admin_image_plans():
    """
    【管理员】图片站套餐列表（透传 img-keeper `/internal/plans`）

    home-admin 生成 image 激活码时选套餐用；套餐真源在 img-keeper 的 plans 表，
    这里只做透传，避免在 lobeai 再维护一份价格。
    """
    from services.ImageCreditGrant import fetch_image_plans, ImageGrantError

    try:
        return {"success": True, "data": fetch_image_plans()}
    except ImageGrantError as e:
        return {"success": False, "message": str(e), "data": []}


@app.post("/api/admin/generate-activation-codes")
async def generate_activation_codes(
    request: GenerateActivationCodesRequest,
    admin_client: NewAPIClient = Depends(get_admin_client)
):
    """
    【管理员】批量生成 Claude Code 激活码接口
    tasks: 格式为 [["claude code", 0, count, price], ...]，price 为人民币
    """
    from services.GenerateActivationCodes import batch_generate_activation_codes

    return batch_generate_activation_codes(
        tasks=request.tasks
    )


@app.post("/api/admin/batch-create-tokens")
async def batch_create_tokens(
    request: BatchCreateTokensRequest,
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】批量创建 NewAPI 令牌

    按目标分组（A 端 new-api `UserUsableGroups` 除 default 外的组）批量创建令牌，
    输入人民币价格，通过汇率转为美元后计算额度。

    Args:
        request: 包含数量、目标分组、价格的请求体
        admin_client: 自动注入的已认证管理员客户端
    """
    from services.BatchCreateTokens import batch_create_tokens as do_batch_create

    return do_batch_create(
        n=request.n,
        group=request.group,
        price=request.price,
        admin_client=admin_client,
    )


@app.get("/api/admin/token-groups")
async def token_groups(admin_client: NewAPIClient = Depends(get_admin_client)):
    """
    【管理员】可售卖分组列表（建 key 时的下拉来源）

    真源 = A 端 oneapi.options 的 UserUsableGroups（剔除 default），
    附带 GroupRatio 里的倍率便于后台展示。
    """
    from services.TokenGroups import list_sale_groups

    groups = list_sale_groups()
    if not groups:
        raise HTTPException(status_code=503, detail="读取销售分组失败")
    return {"status": True, "groups": groups}


@app.post("/api/admin/activation-codes/stats")
async def get_activation_codes_stats(
    request: ActivationCodeStatsRequest,
    admin_client: NewAPIClient = Depends(get_admin_client)
):
    """
    【管理员】查询激活码统计信息
    返回每种套餐(plan_level + days + 取整价格)的总数、已使用数量、剩余数量。
    汇率波动导致同一取整价格下原始 quota 有微小差异的多批激活码合并为一行,
    额度列显示该组内任意一个原始 quota。
    """
    from collections import defaultdict
    from tools.ActivationCodeManager import ActivationCodeManager
    from services.UpdateUserQuotaRequest import _quota_to_rmb

    manager = ActivationCodeManager()
    stats = manager.get_stats_by_plan()

    # 按取整后的面额重新分组: 同一 (plan_level, days, 取整价格) 视为同一批次
    groups = defaultdict(
        lambda: {"quota": None, "quota_rmb": 0, "total": 0, "used": 0, "available": 0}
    )
    for s in stats:
        rmb = round(_quota_to_rmb(s.get("quota")))
        g = groups[(s["plan_level"], s["days"], rmb)]
        g["quota_rmb"] = rmb
        if g["quota"] is None:
            g["quota"] = s["quota"]
        g["total"] += s["total"]
        g["used"] += s["used"]
        g["available"] += s["available"]

    merged_stats = [
        {
            "plan_level": k[0],
            "days": k[1],
            "quota": g["quota"] or 0,
            "quota_rmb": g["quota_rmb"],
            "total": g["total"],
            "used": g["used"],
            "available": g["available"],
        }
        for k, g in sorted(groups.items())
    ]

    # 计算汇总
    total_all = sum(s["total"] for s in merged_stats)
    used_all = sum(s["used"] for s in merged_stats)
    available_all = sum(s["available"] for s in merged_stats)

    return {
        "stats": merged_stats,
        "summary": {
            "total": total_all,
            "used": used_all,
            "available": available_all,
        }
    }


@app.get("/api/admin/api-keys/stats")
async def get_api_keys_stats(
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】api key 按面额统计（只读，后台「激活码统计 → api 统计」tab）

    口径（decisions.md D-074）：数据源 A 端 oneapi.tokens 销售分组；
    `used_quota > 0` = 已售出，`used_quota = 0` = 预售未售出库存；
    `deleted_at` 非空的不算。与 /api/admin/usage-summary 的 api 行同源
    （那边的累计充值 == 本接口 summary.sold_rmb）。
    """
    from services.ApiKeyPresaleStats import get_api_key_stats

    return get_api_key_stats()


@app.post("/api/admin/usage-summary")
async def usage_summary(
    request: UsageSummaryRequest,
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】平台套餐用量统计
    统计全部套餐(api / claude code)的累计充值 + 累计消耗，人民币口径。
    granularity: ""(只累计) | "month"(按自然月) | "week"(按自然周)
    """
    from services.UsageSummary import get_usage_summary

    return get_usage_summary(granularity=request.granularity)


@app.post("/api/admin/recharge-stats")
async def recharge_stats(
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】充值用户统计（按 key 累计充值分档，只读）

    累计充值 = B 端 tokens 每个 key 的 remain_quota + used_quota
    （等价 new-api 令牌页「剩余 + 已用」，也是用户侧展示的「累计充值」）。
    档位硬编码在 services/RechargeStats.THRESHOLDS（4000 / 400，严格大于），
    改档位同步 decisions.md D-056。排除表 data/excluded_emails.json 生效。
    """
    from services.RechargeStats import get_recharge_stats

    return get_recharge_stats()


@app.post("/api/admin/text")
async def update_text(
    request: AdminTextUpdateRequest,
    admin_client: NewAPIClient = Depends(get_admin_client)
):
    """
    【管理员】更新文本并保存到 data 目录
    """
    import json
    import os

    data_dir = os.path.join(os.path.dirname(__file__), "data", "text")
    os.makedirs(data_dir, exist_ok=True)
    file_path = os.path.join(data_dir, f"{request.key}.json")

    with open(file_path, "w", encoding="utf-8") as f:
        json.dump({"key": request.key, "content": request.content}, f, ensure_ascii=False, indent=2)

    loggre.info(f"文本已更新: {request.key}")
    return {"message": "文本已更新", "key": request.key}


@app.get("/api/text/{key}")
async def get_text(key: str):
    """
    获取文本内容（无需认证）
    """
    import json
    import os

    file_path = os.path.join(os.path.dirname(__file__), "data", "text", f"{key}.json")
    if not os.path.exists(file_path):
        return {"message": "文本不存在", "key": key}

    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    return data



# ==================== 公告管理（多条 CRUD，D-087）====================

@app.get("/api/admin/announcements")
async def admin_list_announcements(admin_client: NewAPIClient = Depends(get_admin_client)):
    """【管理员】读取 new-api 当前公告列表（真源，含排期中未发布的条目）"""
    from services.AnnouncementAdmin import get_announcements

    try:
        data = await run_in_threadpool(get_announcements, admin_client)
    except Exception as e:
        loggre.error(f"读取公告失败: {e}")
        raise HTTPException(status_code=502, detail=f"读取公告失败: {e}")
    return data


@app.post("/api/admin/announcements")
async def admin_save_announcements(
    request: AdminAnnouncementsRequest,
    admin_client: NewAPIClient = Depends(get_admin_client)
):
    """【管理员】整体保存公告列表 / 总开关（多条增删改一次提交）"""
    from services.AnnouncementAdmin import (
        AnnouncementValidationError, save_announcements,
    )

    try:
        data = await run_in_threadpool(
            save_announcements, admin_client, request.items, request.enabled
        )
    except AnnouncementValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        loggre.error(f"保存公告失败: {e}")
        raise HTTPException(status_code=502, detail=f"保存公告失败: {e}")
    return data


# ==================== 邀请系统 ====================

@app.post("/api/invite/info")
async def invite_info(request: InviteInfoRequest):
    """
    一站式邀请信息：邀请码 + 累计返利 + 邀请人数
    供前端“我的邀请”页一次性拉取
    """
    from services.InviteService import get_user_aff_code, get_invite_rewards_summary
    try:
        code = get_user_aff_code(request.email)
        rewards = get_invite_rewards_summary(request.email)
        return {"success": True, "data": {"email": request.email, "aff_code": code or "", **rewards}}
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.post("/api/admin/invite/stats")
async def invite_stats(
    request: InviteStatsRequest,
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】邀请统计 + 套利排查

    1. 被邀请人数 2. 累计返利 3. 邀请人与被邀请人登录 IP 交集 → 套利疑似，
    疑似者进一步查其 B 端 token 当前分组：group 不为 backup（高倍率组，
    用于抑制返利套现）→ 未处理套利用户。排除名单复用 data/excluded_emails.json。
    """
    from services.InviteStats import get_invite_stats

    return get_invite_stats(include_excluded=request.include_excluded)


# ==================== 激活码运维（管理员） ====================


@app.post("/api/admin/activation-code/lookup")
async def activation_code_lookup(
    request: ActivationCodeLookupRequest,
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】按激活码反查使用邮箱

    只读：激活码 → code_id → A 端 activation_codes.used_by
    （谁用了、什么时候用的、面额多少）。未使用的码返回 used=false。
    """
    from services.ActivationCodeRevoke import lookup_activation_code

    return lookup_activation_code(request.code)


@app.post("/api/admin/activation-code/revoke")
async def activation_code_revoke(
    request: ActivationCodeRevokeRequest,
    req: Request,
    admin_client: NewAPIClient = Depends(get_admin_client),
):
    """
    【管理员】按激活码清零 / 退回对应 key 的额度

    - mode=reset   清零该邮箱对应 key 的全部剩余额度（remain_quota=0）
    - mode=refund  只退回该激活码的面额（最多扣到 0；同一码只能退一次）
    - dry_run=true 只预览不写库

    只改 B 端 tokens.remain_quota（经 server_b /internal/quota/adjust），
    used_quota 保留、不禁用 key；操作写入 activation_code_revocations 审计表。
    """
    from services.ActivationCodeRevoke import revoke_activation_code

    auth = req.headers.get("Authorization", "")
    token = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
    entry = verify_token(token) if token else None
    operator = (entry or {}).get("username") or request.username or "unknown"

    return revoke_activation_code(
        code=request.code,
        mode=request.mode,
        operator=operator,
        reason=request.reason,
        dry_run=request.dry_run,
    )

# ==================== 额度查询 ====================

@app.post("/api/update-user-quota")
async def update_user_quota(request: UpdateUserQuotaRequest):
    """
    4. 查询并更新用户额度

    Args:
        request: 包含用户ID、操作类型、额度类型和数量的请求体

    Returns:
        查询结果或更新成功消息
    """
    from services.UpdateUserQuotaRequest import get_user_info

    return get_user_info(username=request.username, email=request.email)


# ==================== 额度查询 ====================


@app.post("/api/quota")
async def query_quota(request: QuotaQueryRequest):
    """
    额度查询接口
    输入用户 token (sk-xxx)，返回剩余额度信息
    """
    from services.QuotaQuery import query_quota as do_query
    return do_query(token_key=request.token)


# ==================== 体验接口 ====================


@app.post("/api/experience/models")
async def experience_models(request: ExperienceModelsRequest):
    """
    体验中心：按用户 key 收敛可用模型列表

    转发 new-api `GET /v1/models`（TokenAuth）：返回的就是该 token 的
    分组 + model_limits 过滤后的模型，不维护任何本地清单。
    """
    from services.TokenModels import list_models_for_token

    return list_models_for_token(request.token)


@app.post("/api/experience")
async def experience(request: ExperienceRequest):
    """
    体验接口
    输入用户 key、模型、文本，返回对话结果
    - 文本模型：返回对话内容
    - 图片模型：返回 base64 编码的图片
    """
    from services.ExperienceAPI import call_experience
    return call_experience(key=request.key, model=request.model, text=request.text)


# ==================== 健康检查 ====================


@app.get("/health")
async def health_check():
    """健康检查端点

    blacklist 字段（D-075）：ok / table_missing / conn_error。
    audit 表缺失时闸门是 fail-open 的（注册正常、黑名单形同虚设），
    所以必须在这里暴露状态，避免「以为在拦、其实没拦」。
    """
    from services.EmailBlacklist import health as _blacklist_health

    return {"status": "healthy", "blacklist": _blacklist_health()}


@app.get("/api/admin/account-purges")
async def admin_account_purges(limit: int = 200,
                             admin_client: NewAPIClient = Depends(get_admin_client)):
    """【管理员】销号审计 + 永久黑名单（home-admin「统计 → 销号与黑名单」）

    只读，无删除/解封入口（D-075 Q14：没有解封路径）。
    返回 checks（一致性自检）+ purges + blacklist；表缺失时返回 503，
    让页面直接显示红色而不是空白（403/503 区分清楚）。
    """
    from fastapi.responses import JSONResponse
    from services.EmailBlacklist import admin_overview, logger as bl_logger

    try:
        return admin_overview(limit=max(1, min(int(limit or 200), 1000)))
    except Exception as exc:  # noqa: BLE001
        bl_logger.error(f"[blacklist] admin_overview failed: {exc}")
        return JSONResponse(
            status_code=503,
            content={"error": "audit_tables_unavailable", "message": str(exc)[:300]},
        )


# ==================== Tavily key 池管理（独立模块，见 services/TavilyKeyAdmin.py）====================
# 管理员后台（home-admin）→ /api/admin/tavily/* → server_b /tavily/*
# key 真源在 B 端 claude_rag.tavily_keys；本层只做鉴权 + 转发，不落任何 key 明文。
from services.TavilyKeyAdmin import register_tavily_routes

register_tavily_routes(app)

# ==================== 工单 / 反馈（独立模块，见 services/TicketRoutes.py）====================
# 用户端 /api/tickets/*（门户 /feedback，需门户 access token）
# 管理端 /api/admin/tickets/*（home-admin，需 lobeai 管理员 token）
from services.TicketRoutes import register_ticket_routes

register_ticket_routes(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=25141)
