import json
import os
from typing import AsyncIterator

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from services.NewAPIClient import NewAPIClient
from tools.AdminTokenManager import verify_token
from tools.ConfigManager import get_env
from tools.SharedAdminSession import get_admin_client as get_shared_admin_client
from tools.password_encryption import get_decrypted_password

# NewAPI 管理员 role 值
ADMIN_ROLE = 100


def _check_admin_credentials(username, password) -> bool:
    """本地比对管理员账密

    管理员标识同时接受 username 或 email（分别取 NEWAPI_USER / ADMIN_USERNAME
    / ADMIN_EMAIL），密码统一用解密后的 NEWAPI_PASSWORD_ENCRYPTED 比对。
    本地比对即完成身份校验，不向 new-api 发起登录，不产生任何 new-api 会话。
    """
    if not username or not password:
        return False
    try:
        expected_names = {
            get_env("NEWAPI_USER", ""),
            get_env("ADMIN_USERNAME", ""),
            get_env("ADMIN_EMAIL", ""),
        }
        expected_names.discard("")
        expected_pass = get_decrypted_password("NEWAPI_PASSWORD_ENCRYPTED")
    except Exception:
        return False
    return username in expected_names and password == expected_pass


def _extract_bearer_token(request: Request) -> str:
    """从 Authorization: Bearer <token> 头提取 token，无则返回空串"""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[len("Bearer "):].strip()
    return ""


async def _extract_body_json(request: Request) -> dict:
    """读取请求体 JSON（幂等，失败返回空 dict）"""
    try:
        raw = await request.body()
        if not raw:
            return {}
        return json.loads(raw) if isinstance(raw, (bytes, str)) else {}
    except Exception:
        return {}


async def require_admin_only(request: Request) -> None:
    """FastAPI 依赖：**只校验管理员身份**，不建立 new-api 会话

    给「纯本地数据」的只读管理接口用（如文本配置列表 D-120）：这类接口不需要 new-api
    管理员会话，new-api 限流/宕机时后台也不该跟着一屏报错。
    凭证口径与 get_admin_client 完全一致（Bearer token / body.token / 账密）。
    """
    body = await _extract_body_json(request)
    token = _extract_bearer_token(request) or body.get("token") or ""
    if token:
        entry = await run_in_threadpool(verify_token, token)
        if entry is None:
            raise HTTPException(status_code=401, detail="token invalid or expired")
    elif not _check_admin_credentials(body.get("username"), body.get("password")):
        raise HTTPException(status_code=401, detail="管理员认证失败")


async def get_admin_client(request: Request) -> AsyncIterator[NewAPIClient]:
    """FastAPI 依赖：验证管理员身份并返回共享管理员会话

    凭证优先级（三选一）：
      1. Authorization: Bearer <token> 头
      2. 请求体 token 字段
      3. 请求体 username/password（账密兼容，本地比对）

    认证通过后返回 SharedAdminSession 的全局共享客户端（不登出，
    生命周期与进程一致），保证 new-api 上管理员活跃会话恒为 1。

    注意：本依赖只接收 Starlette Request，手动解析 body，避免与端点自身
    的 body 模型（如 UsageSummaryRequest）在 FastAPI 解析时冲突。
    """
    body = await _extract_body_json(request)
    token = _extract_bearer_token(request) or body.get("token") or ""
    if token:
        entry = await run_in_threadpool(verify_token, token)
        if entry is None:
            raise HTTPException(status_code=401, detail="token invalid or expired")
    elif not _check_admin_credentials(body.get("username"), body.get("password")):
        raise HTTPException(status_code=401, detail="管理员认证失败")

    try:
        client = await run_in_threadpool(get_shared_admin_client)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=f"管理员会话不可用: {e}")

    yield client
