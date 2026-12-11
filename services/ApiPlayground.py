"""游乐场代理（M4）：用用户自己的 API key 转发到 new-api。

为什么不让浏览器直连 `api.chat-keeper.com`：
1. 跨域要放行 CORS，且 key 明文会出现在页面的网络面板里；
2. 这里先按 `key_id` 校验归属（reveal 只能取到自己名下的 key），明文只在服务端内存过一遍。

对话与绘图共用一个端点，差异只在 `extra_body.google.image_config`
（new-api `relaykit/relayconvert/internal/oai_chat/to_gemini_chat_req.go:121`
只在收到 `extra_body.google.image_config` 时才会把 `aspect_ratio` / `image_size`
拼进 Gemini 的 `generationConfig.imageConfig`）。

⚠️ 生图还依赖 new-api 的 `gemini.supported_imagine_models` 里包含模型名，
否则 new-api 不会加 `responseModalities: ["TEXT","IMAGE"]`，Gemini 只回文字。
默认列表只含 `gemini-*-image`，不含 `nano-banana-*`（见 D-099）。
"""

from __future__ import annotations

import json
from typing import Any, Optional

import requests
from fastapi import Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from services.ApiConsoleRoutes import _wrap, current_email
from services.ApiKeyProxy import reveal_key
from tools.ConfigManager import get_config

# 上游读超时给足：生图 + 长回答都可能跑几分钟
_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 600
_PROXIES = {"http": None, "https": None}

# 能看到「上游原始响应体」的账号（仅管理员，便于排障）。
# 普通用户只拿到干净的 message —— 上游 body 里有渠道 id、号池信息这类内部细节，
# 无差别暴露等于把供应商链路公告给终端用户。
# 配置：config.yaml `api_console.debug_emails: [...]`，没配就用下面的默认值。
_DEFAULT_DEBUG_EMAILS = ["yf13755921935@gmail.com"]


def _can_see_raw(email: str) -> bool:
    emails = get_config("api_console.debug_emails", _DEFAULT_DEBUG_EMAILS) or []
    try:
        return email.strip().lower() in {str(e).strip().lower() for e in emails}
    except TypeError:
        return False


def _upstream_detail(text: str, email: str, status: int) -> dict:
    """把上游错误体整理成前端能直接显示的 detail。

    new-api 的错误是 OpenAI 风格 `{"error": {"message": ...}}`，
    **不是** `{"code": ..., "message": ...}`。只按后者取会导致前端永远显示
    「请求失败（503）」——用户截图里就是这个现象。
    """
    try:
        body = json.loads(text)
    except ValueError:
        body = None

    message = ""
    code = "upstream_error"
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or "")
            code = str(err.get("code") or err.get("type") or code)
        elif isinstance(err, str):
            message = err
        if not message:
            message = str(body.get("message") or "")
            code = str(body.get("code") or code)
    if not message:
        message = (text or "").strip()[:500] or f"上游返回 {status}"

    detail: dict[str, Any] = {"code": code, "message": message, "upstream_status": status}
    if _can_see_raw(email):
        # 管理员限定：附原始响应体（前端折叠展示），排障时不用再翻 nginx/new-api 日志
        detail["raw"] = (text or "")[:4000]
    return detail


class ChatMessage(BaseModel):
    role: str
    # 多模态内容：字符串（纯文本）或 OpenAI 的 content 数组（含 image_url）
    content: Any


class PlaygroundChatRequest(BaseModel):
    key_id: int
    model: str
    messages: list[ChatMessage]
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: bool = True
    # 绘图参数（仅 Gemini 图片模型有意义）
    aspect_ratio: Optional[str] = None
    image_size: Optional[str] = None


def _upstream_base() -> str:
    return str(get_config("newapi.url", "http://127.0.0.1:25142")).rstrip("/")


def _plain_key(email: str, key_id: int) -> str:
    """取明文 key 并补 `sk-` 前缀（new-api 的 reveal 接口返回的是裸 key）。"""
    data = _wrap(reveal_key, email, key_id)
    raw = (data.get("data") or {}).get("key") or ""
    if not raw:
        raise HTTPException(status_code=404, detail={"code": "key_not_found", "message": "密钥不存在"})
    return raw if raw.startswith("sk-") else f"sk-{raw}"


def _build_body(payload: PlaygroundChatRequest) -> dict:
    body: dict[str, Any] = {
        "model": payload.model,
        "messages": [m.model_dump() for m in payload.messages],
        "stream": bool(payload.stream),
    }
    if payload.temperature is not None:
        body["temperature"] = payload.temperature
    if payload.max_tokens:
        body["max_tokens"] = int(payload.max_tokens)
    image_config: dict[str, str] = {}
    if payload.aspect_ratio:
        image_config["aspect_ratio"] = payload.aspect_ratio
    if payload.image_size:
        image_config["image_size"] = payload.image_size
    if image_config:
        body["extra_body"] = {"google": {"image_config": image_config}}
    return body


def _stream_chunks(resp: requests.Response):
    """透传上游 SSE。

    生图时正文里的 `data:image/...;base64,...` 有几 MB，移动弱网收不全 →
    交给 PlaygroundImages 按行改写为 R2 URL（D-119）。开关关闭 / 上传失败都原样透传。
    委派放在这里而不是另一处是为了让 `playground_chat` 保持零改动（可控回滚：
    把 `api_console.image_offload.enabled` 设为 false 即回到旧行为）。
    """
    from services.PlaygroundImages import enabled as _img_offload_enabled, rewrite_stream

    if _img_offload_enabled():
        yield from rewrite_stream(resp)
        return

    try:
        for chunk in resp.iter_content(chunk_size=2048):
            if chunk:
                yield chunk
    finally:
        resp.close()


def register_playground_routes(app) -> None:
    @app.post("/api/v2/playground/chat")
    def playground_chat(payload: PlaygroundChatRequest, email: str = Depends(current_email)):
        """转发到 new-api `/v1/chat/completions`，流式原样回吐（SSE 由前端解析）。"""
        key = _plain_key(email, payload.key_id)
        url = f"{_upstream_base()}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if payload.stream else "application/json",
        }

        if not payload.stream:
            try:
                r = requests.post(
                    url, json=_build_body(payload), headers=headers,
                    timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT), proxies=_PROXIES,
                )
            except Exception as e:  # noqa: BLE001 - 上游不可达统一 502
                raise HTTPException(status_code=502, detail={"code": "upstream_unreachable", "message": str(e)[:160]})
            if r.status_code >= 400:
                raise HTTPException(
                    status_code=r.status_code,
                    detail=_upstream_detail(r.text, email, r.status_code),
                )
            try:
                return r.json()
            except ValueError:
                raise HTTPException(status_code=502, detail={"code": "bad_upstream_response", "message": r.text[:200]})

        try:
            resp = requests.post(
                url, json=_build_body(payload), headers=headers, stream=True,
                timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT), proxies=_PROXIES,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail={"code": "upstream_unreachable", "message": str(e)[:160]})

        if resp.status_code >= 400:
            # 上游错误直接回吐 JSON，前端当普通错误提示，不走 SSE 解析
            text = resp.text[:4000]
            resp.close()
            raise HTTPException(
                status_code=resp.status_code,
                detail=_upstream_detail(text, email, resp.status_code),
            )

        return StreamingResponse(
            _stream_chunks(resp),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # nginx / CDN 不要缓冲，否则流式变一次性
                "Connection": "keep-alive",
            },
        )
