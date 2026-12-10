"""用户 new-api scoped access token（`nap_`）的签发与存储（D-097）。

为什么需要
----------
api-console 要**代用户**管理 API key，但 new-api 没有「管理员代建 token」的接口
（`AddToken` 取的是 `c.GetInt("id")`，即当前登录用户）。三条路里只有一条干净：

1. 存用户密码 —— 红线，不做；
2. 拿管理员身份改别人的 token —— new-api 没有这种接口；
3. **new-api 原生的 scoped personal access token**（`nap_` 前缀，`/api/user/access_tokens`）
   —— 用户在注册/登录那一刻密码就在手里，顺手换一个永久令牌，我们加密存起来。

实测链路（2026-12-10，本地 new-api-dev `v1.0.0-rc.51`，与线上镜像同版本）
--------------------------------------------------------------------
    POST /api/user/login  {username: <email>, password}            → data.access_token + cookie
    POST /api/verify      {method: password, scope: "access_token.generate",
                           context: {scopes, expires_at}, password} → data.proof_token（一次性）
    POST /api/user/access_tokens  {name, scopes, expires_at: 0}
         header `X-Security-Proof: <proof_token>`                    → data.token = nap_…
    之后：`Authorization: Bearer nap_…` + `New-Api-User: <uid>` 即可调 /api/token/*

细节坑（都实测过，别改）：
* proof 字段名是 **`proof_token`**（不是 `proof`），且**一次性消费**，一次 verify 只能签一次；
* verify 的 `context` 必须与签发时的 `{scopes, expires_at}` **逐字一致**（scopes 排序去重后比较），
  否则 `SECURITY_PROOF_CONTEXT_MISMATCH`；
* 登录支持 **email 或 username**（`DB.Where("username = ? OR email = ?")`），我们用 email 登录；
* `expires_at: 0` = 永久，最短有效期是 1 小时（`accessTokenMinLifetimeSecs`）；
* 单用户最多 20 个 access token（`AccessTokenMaxPerUser`），所以重签前先清旧的；
* 普通用户（role=1）可以授 `api_key:*` / `profile:read` / `usage:read` / `wallet:read`
  （这 6 个是 `AccessTokenGroupPersonal`，`minRole=RoleCommonUser`）。

约束
----
* **绝不保存用户密码**；令牌在 new-api 侧只存 SHA-256，我们存的密文是可撤销的副本。
* 签发失败**绝不能阻塞登录/注册**：返回 None，调用方降级为「接入未就绪」。
* 每用户一行有效令牌（`email` 唯一索引）；重签覆盖，并把 `revoked_at` 清空。
"""
from __future__ import annotations

import json

import requests

from tools.ConfigManager import get_config
from tools.DbScript import NewApiDatabaseManager
from tools.LoggerManager import LoggerManager
from tools.password_encryption import decrypt_password, encrypt_password

logger = LoggerManager(log_file="napi_credentials.log")

# 门户代用户操作用的权限：只管 key、看自己资料/用量/余额，动不了钱、管不了别人
PORTAL_SCOPES = [
    "api_key:read",
    "api_key:write",
    "api_key:reveal",
    "profile:read",
    "usage:read",
    "wallet:read",
]

# 我们签发的令牌统一前缀，重签时按这个前缀清理旧令牌，避免撞 20 个上限
TOKEN_NAME_PREFIX = "portal-"

HTTP_TIMEOUT = 15


def _base_url() -> str:
    return str(get_config("newapi.url", "http://127.0.0.1:25142")).rstrip("/")


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    # 代码服务器/WSL 里有全局代理，内网地址必须绕开，否则 requests 会去走代理超时
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    return s


class CredentialError(Exception):
    """签发/查询凭据失败（调用方应降级，不要把它抛给用户）"""


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _db() -> NewApiDatabaseManager:
    return NewApiDatabaseManager()


def _table_exists(db: NewApiDatabaseManager) -> bool:
    rows = db.execute_query(
        "SELECT 1 FROM information_schema.tables WHERE table_name = 'user_napi_credentials'"
    )
    return bool(rows)


# --------------------------------------------------------------------------- 对外接口


def get_credential(email: str) -> dict | None:
    """取该用户**有效**的接入凭据（令牌已解密）。

    返回 `{"email", "napi_user_id", "token", "scopes", "expires_at"}`，没有则 None。
    表不存在 / DB 抖动都返回 None（fail-open，让登录与门户不受影响）。
    """
    email = _norm_email(email)
    if not email:
        return None
    db = _db()
    if not _table_exists(db):
        return None
    rows = db.execute_query(
        "SELECT napi_user_id, token_enc, scopes, expires_at FROM user_napi_credentials "
        "WHERE email = %s AND revoked_at IS NULL",
        (email,),
    )
    if not rows:
        return None
    napi_user_id, token_enc, scopes, expires_at = rows[0]
    try:
        token = decrypt_password(token_enc)
    except Exception as e:  # 密钥轮换 / 密文损坏
        logger.error(f"[api-console] op=credential.decrypt email={email} ok=0 err={e}")
        return None
    try:
        scopes_list = json.loads(scopes) if isinstance(scopes, str) else (scopes or [])
    except Exception:
        scopes_list = []
    return {
        "email": email,
        "napi_user_id": int(napi_user_id),
        "token": token,
        "scopes": scopes_list,
        "expires_at": int(expires_at or 0),
    }


def ensure_credential(email: str, password: str) -> dict | None:
    """确保该用户有一份可用的接入凭据；已有有效令牌直接返回，否则现签。

    **调用时机：注册/登录成功那一刻**（密码在手）。失败只记日志、返回 None，不抛异常。
    """
    email = _norm_email(email)
    if not email or not password:
        return None
    existing = get_credential(email)
    if existing and verify_alive(existing["token"], existing["napi_user_id"]):
        return existing
    try:
        return _issue(email, password)
    except CredentialError as e:
        logger.warning(f"[api-console] op=credential.issue email={email} ok=0 err={e}")
        return None
    except Exception as e:  # 兜底：任何异常都不许冒到登录流程
        logger.error(f"[api-console] op=credential.issue email={email} ok=0 err={e!r}")
        return None


def mark_revoked(email: str, reason: str = "revoked") -> None:
    """把该用户凭据标记作废（用户在原生后台撤销、或我们探测到 401）。"""
    email = _norm_email(email)
    db = _db()
    if not _table_exists(db):
        return
    db.execute_command(
        "UPDATE user_napi_credentials SET revoked_at = now() WHERE email = %s AND revoked_at IS NULL",
        (email,),
    )
    logger.info(f"[api-console] op=credential.mark_revoked email={email} reason={reason}")


def verify_alive(token: str, napi_user_id: int) -> bool:
    """用令牌打一次 `/api/user/self`，判断它还活着（用户在原生后台撤销后会 401/403）。"""
    if not token:
        return False
    try:
        r = _new_session().get(
            f"{_base_url()}/api/user/self",
            headers={"Authorization": f"Bearer {token}", "New-Api-User": str(napi_user_id)},
            timeout=HTTP_TIMEOUT,
        )
        return r.status_code == 200 and bool((r.json() or {}).get("success"))
    except Exception:
        # 网络问题不等于令牌失效，返回 True 避免误判；真正失效在调用转发时按 401 处理
        return True


def touch(email: str) -> None:
    """记录最近使用时间（best-effort，失败不影响主流程）。"""
    email = _norm_email(email)
    try:
        db = _db()
        if _table_exists(db):
            db.execute_command(
                "UPDATE user_napi_credentials SET last_used_at = now() WHERE email = %s", (email,)
            )
    except Exception:
        pass


# --------------------------------------------------------------------------- 签发实现


def _issue(email: str, password: str) -> dict:
    """登录 → 取 proof → 签永久 access token → 加密入库。任何一步失败抛 CredentialError。"""
    base = _base_url()
    s = _new_session()

    # 1) 登录（email 可直接作为 username）
    r = s.post(f"{base}/api/user/login", json={"username": email, "password": password}, timeout=HTTP_TIMEOUT)
    body = _json(r)
    if r.status_code == 429:
        raise CredentialError("login rate limited (429)")
    if not body.get("success"):
        raise CredentialError(f"login failed: {str(body.get('message'))[:120]}")
    data = body.get("data") or {}
    login_token = data.get("access_token") or ""
    user = data.get("user") or {}
    uid = int(user.get("id") or 0)
    if not login_token or not uid:
        raise CredentialError("login response missing access_token/user.id")
    s.headers.update({"Authorization": f"Bearer {login_token}", "New-Api-User": str(uid)})

    # 2) 清掉我们以前签过的旧令牌（重签不累积，20 个上限）
    try:
        items = (_json(s.get(f"{base}/api/user/access_tokens", timeout=HTTP_TIMEOUT)).get("data") or {}).get("items") or []
        for it in items:
            if str(it.get("name") or "").startswith(TOKEN_NAME_PREFIX):
                s.delete(f"{base}/api/user/access_tokens/{it['id']}", timeout=HTTP_TIMEOUT)
    except Exception as e:
        logger.warning(f"[api-console] op=credential.purge_old email={email} warn={e}")

    # 3) password proof（context 必须与后面请求逐字一致）
    context = {"scopes": PORTAL_SCOPES, "expires_at": 0}
    v = _json(
        s.post(
            f"{base}/api/verify",
            json={"method": "password", "scope": "access_token.generate", "context": context, "password": password},
            timeout=HTTP_TIMEOUT,
        )
    )
    proof = (v.get("data") or {}).get("proof_token")
    if not v.get("success") or not proof:
        raise CredentialError(f"verify failed: {str(v.get('message'))[:120]}")

    # 4) 签发（永久）
    c = _json(
        s.post(
            f"{base}/api/user/access_tokens",
            json={"name": f"{TOKEN_NAME_PREFIX}api-console", "scopes": PORTAL_SCOPES, "expires_at": 0},
            headers={"X-Security-Proof": proof},
            timeout=HTTP_TIMEOUT,
        )
    )
    raw = (c.get("data") or {}).get("token")
    if not c.get("success") or not raw:
        raise CredentialError(f"create access token failed: {str(c.get('message'))[:120]}")

    # 5) 入库（email 唯一：重签覆盖并复活）
    db = _db()
    if not _table_exists(db):
        raise CredentialError("table user_napi_credentials missing（先执行 DDL，见 deploy/sql）")
    db.execute_command(
        "INSERT INTO user_napi_credentials (email, napi_user_id, token_enc, scopes, expires_at, revoked_at) "
        "VALUES (%s, %s, %s, %s, %s, NULL) "
        "ON CONFLICT (email) DO UPDATE SET napi_user_id = EXCLUDED.napi_user_id, "
        "token_enc = EXCLUDED.token_enc, scopes = EXCLUDED.scopes, "
        "expires_at = EXCLUDED.expires_at, revoked_at = NULL, created_at = now()",
        (email, uid, encrypt_password(raw), json.dumps(PORTAL_SCOPES), 0),
    )
    logger.info(f"[api-console] op=credential.issue email={email} uid={uid} ok=1 scopes={len(PORTAL_SCOPES)}")
    return {"email": email, "napi_user_id": uid, "token": raw, "scopes": list(PORTAL_SCOPES), "expires_at": 0}


def _json(resp: requests.Response) -> dict:
    try:
        return resp.json() or {}
    except Exception:
        return {}
