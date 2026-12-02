"""
img-keeper 图片积分发放 / 撤销（激活码 product=image 专用）

背景（D-047）：图片请求走不了 new-api（图像入站 DTO 丢 aspect_ratio / input_references），
所以图片钱包独立在 img-keeper。激活码仍由 lobeai 统一生成管理，但兑换时**不写 new-api
额度**，而是调 img-keeper 的内部接口给用户加积分。

接口（img-keeper `server/src/internal.js`）：
    GET  /api/v1/internal/plans
    POST /api/v1/internal/credits/grant    {code_id,email,credits,price_cents,plan_name}
    POST /api/v1/internal/credits/revoke   {code_id,credits,reason}

鉴权：`X-Internal-Token`（img-keeper 侧 INTERNAL_TOKEN，两边 .env 一致）+ 仅 loopback。

失败语义（fail-closed）：img-keeper 不可达 / 密钥不对 / 用户不存在 → 抛 ImageGrantError，
调用方**不消耗激活码**，用户稍后重试即可。
"""
import requests

from tools.ConfigManager import get_config, get_env
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="activation_code.log")

DEFAULT_BASE_URL = "http://127.0.0.1:4060"
TIMEOUT_SECONDS = 10


class ImageGrantError(Exception):
    """图片积分发放/撤销失败（调用方不得消耗激活码）"""


def _base_url() -> str:
    url = str(get_env("IMG_KEEPER_BASE_URL") or get_config("img_keeper.url", DEFAULT_BASE_URL) or "")
    return url.rstrip("/")


def _token() -> str:
    token = str(get_env("IMG_KEEPER_INTERNAL_TOKEN") or "").strip()
    if not token:
        raise ImageGrantError("未配置 IMG_KEEPER_INTERNAL_TOKEN（lobeai .env），无法调用 img-keeper")
    return token


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    url = _base_url() + path
    headers = {"X-Internal-Token": _token(), "Content-Type": "application/json"}
    try:
        response = requests.request(
            method, url, json=payload, headers=headers, timeout=TIMEOUT_SECONDS
        )
    except requests.RequestException as e:
        logger.error(f"[img_keeper] 请求失败 {method} {path}: {e}")
        raise ImageGrantError(f"图片服务不可用：{e}") from e

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code != 200 or body.get("code", 0) != 0:
        message = body.get("message") or f"HTTP {response.status_code}"
        logger.error(
            f"[img_keeper] 调用失败 {method} {path}: status={response.status_code} message={message}"
        )
        raise ImageGrantError(f"图片服务返回失败：{message}")

    return body.get("data") or {}


def fetch_image_plans() -> list:
    """拉取可选的积分面额档位（D-047 后无套餐表，档位来自 img-keeper system_settings）"""
    data = _request("GET", "/api/v1/internal/plans")
    return data if isinstance(data, list) else []


def grant_image_credits(
    code_id: str,
    email: str,
    credits: int,
    price_cents: int | None = None,
    plan_name: str = "",
) -> dict:
    """兑换加分（幂等：同一 code_id 重复调用只会加一次）"""
    if not code_id or not email or int(credits) <= 0:
        raise ImageGrantError("发放参数无效")
    data = _request(
        "POST",
        "/api/v1/internal/credits/grant",
        {
            "code_id": code_id,
            "email": email,
            "credits": int(credits),
            "price_cents": int(price_cents) if price_cents is not None else None,
            "plan_name": plan_name,
        },
    )
    logger.info(
        f"[img_keeper] grant code_id={code_id} email={email} credits={credits} "
        f"already={data.get('already_granted')} balance={data.get('balance')}"
    )
    return data


def revoke_image_credits(code_id: str, credits: int, reason: str = "") -> dict:
    """撤销扣回：img-keeper 侧扣 min(剩余积分, 面额)，差额记 shortfall"""
    if not code_id or int(credits) <= 0:
        raise ImageGrantError("撤销参数无效")
    data = _request(
        "POST",
        "/api/v1/internal/credits/revoke",
        {"code_id": code_id, "credits": int(credits), "reason": reason},
    )
    logger.info(
        f"[img_keeper] revoke code_id={code_id} credits={credits} "
        f"deducted={data.get('deducted')} shortfall={data.get('shortfall')} balance={data.get('balance')}"
    )
    return data
