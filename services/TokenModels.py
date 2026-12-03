"""按用户 key 收敛可用模型（门户「体验中心」用）。

为什么不再用全局定价表
----------------------
体验中心原先把 `/api/pricing`（A 端 new-api 的全局定价列表）直接当模型下拉，
与用户手里的 key 无关：用户拿着 `openrouter 原价` 的 key 也能选到只有
`中转低价` 才有的模型，点了必然失败。

正解是让 new-api 自己回答「这个 key 能用什么模型」：`GET /v1/models` 走 TokenAuth，
返回的正是该 token 的 **分组（token.group）+ model_limits** 过滤、并且有定价配置的
模型（new-api `controller/model.go::ListModels`，分组取 token.group 优先）。
我们只做转发，不维护任何模型清单，新增分组/渠道天然生效。
"""
from __future__ import annotations

import requests

from tools.ConfigManager import get_env
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="token_models.log")

TIMEOUT = 15


def list_models_for_token(token: str) -> dict:
    """用用户 key 调 new-api `/v1/models`，返回该 key 实际可用的模型 id 列表。

    Returns:
        成功: {"status": True, "models": ["claude-sonnet-5.5", ...]}
        失败: {"status": False, "message": "…"}
    """
    token = (token or "").strip()
    if not token or len(token) < 10:
        return {"status": False, "message": "无效的 Key 格式"}

    base = str(get_env("NEWAPI_URL", "http://localhost:25142")).rstrip("/")
    url = f"{base}/v1/models"
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT,
        )
    except Exception as e:
        logger.error(f"[token-models] 请求失败: {e}")
        return {"status": False, "message": "模型列表查询失败，请稍后重试"}

    if resp.status_code == 401:
        return {"status": False, "message": "Key 无效或已被禁用"}
    if resp.status_code == 403:
        return {"status": False, "message": "该 Key 所属分组不可用，请联系客服"}

    try:
        data = resp.json()
    except Exception:
        logger.error(f"[token-models] 非 JSON 响应: status={resp.status_code}")
        return {"status": False, "message": "模型列表查询失败，请稍后重试"}

    if not resp.ok or (isinstance(data, dict) and data.get("success") is False):
        message = (data or {}).get("message") or (data or {}).get("error", {}).get("message")
        logger.warning(f"[token-models] new-api 返回错误: status={resp.status_code} msg={message}")
        return {"status": False, "message": message or "模型列表查询失败"}

    items = data.get("data") if isinstance(data, dict) else None
    models: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            model_id = item.get("id") or item.get("model_name")
        else:
            model_id = item
        if model_id:
            models.append(str(model_id))

    logger.info(f"[token-models] key 可用模型 {len(models)} 个")
    return {"status": True, "models": models}
