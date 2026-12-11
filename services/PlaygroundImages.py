"""体验中心（api-console Playground）生图 base64 → R2 转存，在 SSE 流内改写。

## 背景（D-119）

new-api 的 Gemini 适配器把生成的图片以
`![image](data:image/png;base64,<几 MB>)` 塞进 SSE delta。api-console 的「在线体验」
把这段流原样转给浏览器，于是：

- 几 MB 的 base64 走 SSE：不可缓存、不可断点续传、不能并行，移动网络抖一下就断流；
- `data:` URL 必须整块到齐浏览器才能解码显示，断了就是空白；
- 前端还得把这份 base64 存进 IndexedDB，移动端配额吃紧。

改法：这里按 SSE 行缓冲，把 `data:image/...;base64,...` 切出来，调本机
`POST /api/v1/internal/playground-image`（claude_agent）上传 R2，把正文里的
base64 换成 `https://s3.api-chatkeeper.com/...` 的 URL。浏览器只收几百字节，
图片由 CF 边缘缓存（已配 immutable）并支持并行/断点。

## 为什么改写放在 lobeai

api-console 的 `/api/v2/playground/chat` 本来就由 lobeai 透传（`services/ApiPlayground.py`
的 `_stream_chunks`），这是唯一能"服务端看到完整图片再决定给浏览器什么"的位置，
且不需要碰 new-api 源码（AGENTS 硬约束）。

## 降级

开关关闭 / 上传失败 / 上游格式变化 → **原样透传**，功能不受影响（只是又变成 base64）。
配置见 `config/config.yaml` 的 `api_console.image_offload`。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Iterator, Optional

import requests

from tools.ConfigManager import get_config

logger = logging.getLogger("playground_images")

# base64 段至少 64 字符才认为是图片（避免误伤小字段）；含 `/` `+` `=`
_IMG_RE = re.compile(r"data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=]{64,})")
_UPLOAD_TIMEOUT = (5, 120)  # 上传 10MB 到 R2 可能十几秒，读超时给足
_PROXIES = {"http": None, "https": None}


def enabled() -> bool:
    """`api_console.image_offload.enabled`（默认开）。"""
    flag = get_config("api_console.image_offload.enabled", True)
    if isinstance(flag, str):
        return flag.strip().lower() in ("1", "true", "yes", "on")
    return bool(flag)


def _agent_base() -> str:
    """claude_agent 的地址（同机 HTTP，可配置以便本地测试）。"""
    return str(get_config("api_console.image_offload.agent_url", "http://127.0.0.1:25145")).rstrip("/")


def internal_token() -> str:
    """服务间令牌，必须与 `claude_agent/api/v1/internal.py::internal_token()` 完全一致。

    两侧都用本机密钥文件现算（同一句 label），所以不需要新增任何密钥配置；
    改任一侧的 label 都会变成 403。
    """
    from tools.password_encryption import get_encryption_key

    key = (get_encryption_key() or "").encode("utf-8")
    return hmac.new(key, b"playground-image/internal", hashlib.sha256).hexdigest()


def _upload(data_url: str) -> Optional[str]:
    """上传一张图，返回 URL；失败返回 None（调用方保留 base64）。"""
    try:
        token = internal_token()
    except Exception as e:  # 密钥文件不可读：直接降级，不要每条流都抛栈
        logger.warning(f"[playground-img] no encryption key, skip offload: {e}")
        return None

    try:
        r = requests.post(
            f"{_agent_base()}/api/v1/internal/playground-image",
            json={"data_url": data_url},
            headers={"X-Internal-Token": token},
            timeout=_UPLOAD_TIMEOUT,
            proxies=_PROXIES,
        )
    except Exception as e:  # noqa: BLE001 - 网络/超时都降级
        logger.warning(f"[playground-img] upload request fail: {type(e).__name__}: {e}")
        return None

    if r.status_code != 200:
        logger.warning(
            f"[playground-img] upload rejected status={r.status_code} body={r.text[:200]!r}"
        )
        return None
    try:
        url = (r.json() or {}).get("url") or ""
    except ValueError:
        logger.warning(f"[playground-img] bad json from agent: {r.text[:200]!r}")
        return None
    if not url:
        return None
    logger.info(f"[playground-img] offloaded url={url}")
    return url


def _rewrite_line(line: bytes) -> bytes:
    """一行 SSE 里把 base64 图换成 URL。不是图片行 / 失败都原样返回。"""
    if b"base64," not in line:
        return line
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        return line

    def repl(m: re.Match) -> str:
        data_url = m.group(0)
        url = _upload(data_url)
        return url or data_url  # 失败保留 base64

    try:
        new_text = _IMG_RE.sub(repl, text)
    except Exception as e:  # noqa: BLE001 - 任何异常都不该打断流
        logger.warning(f"[playground-img] rewrite fail: {type(e).__name__}: {e}")
        return line
    return new_text.encode("utf-8") if new_text != text else line


def rewrite_stream(resp: requests.Response) -> Iterator[bytes]:
    """按行缓冲地透传上游 SSE，边透传边改写图片。

    必须**按行**而不是按 chunk：base64 会跨 chunk（上游 2KB 一块），
    按块替换会把图从中间截断，前端拿到坏 base64 反而更糟。
    """
    buf = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=2048):
            if not chunk:
                continue
            buf.extend(chunk)
            while True:
                idx = buf.find(b"\n")
                if idx < 0:
                    break
                line = bytes(buf[: idx + 1])
                del buf[: idx + 1]
                yield _rewrite_line(line)
        if buf:
            yield _rewrite_line(bytes(buf))
    finally:
        resp.close()
