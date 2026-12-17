"""图片工作站任务化（D-125）：服务端跑完生图 → 落 R2 → 记任务行 → 前端轮询领图。

## 为什么要任务化

改造前 api-console 的 `/studio` 是浏览器直读 SSE：**关标签页 / 刷新 / 点停止 = 浏览器
abort fetch**，lobeai 的 `StreamingResponse` 随之取消，上游图片既没进 R2 也没留记录 ——
而 new-api 已经按次扣了钱（本地实测：中断后 `logs` 仍记 `quota=90000`）。
即「钱付了、图没了、还没法申诉」。

任务化后链路倒过来：HTTP 请求只负责**建一行任务**（毫秒级返回），真正的上游调用跑在
本进程的线程池里，与浏览器连接彻底解耦：

    POST /api/v2/studio/tasks ──→ 插行(pending) ──→ 线程池
                                        │              └─ 调 new-api Chat 或 Images
                                        │                   └─ base64 → claude_agent → R2
    前端每 2s 轮询 GET /tasks ──────────┘                   └─ 写回 image_urls / status

关页面、切路由、手机切 App 都不影响出图；下次进站一拉列表就把后台跑完的图捞回来
（R2 生命周期仍是 1 天，D-119 不动；任务行留 7 天后由启动清理删掉）。

## base64 不落盘（硬约束）

参考图与生成图的 base64 **只存在于 worker 的内存变量**里，上传 R2 后立即被下一次读
循环覆盖。库表只存 URL / R2 key / 提示词 / 入参快照 —— 不存 base64、不存参考图、
不存明文 key、不存上游原始响应体（`error_message` 落库前会把 `data:image/...;base64,`
之后整段截掉，防止上游把图塞进错误体）。

## 为什么线程池而不是队列/独立服务

lobeai 是单进程 FastAPI，生图一天几十次，`ThreadPoolExecutor(4)` 足够；多起一个 worker
进程要多一份 systemd/日志/监控。代价：**lobeai 重启会丢在跑的任务** → 启动时把
`pending/running` 统一标 `failed/interrupted`（见 `_reset_stale`），不谎报成功。
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Iterator, Optional

import psycopg2
import psycopg2.extras
import requests
from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel

from services.ApiConsoleRoutes import _wrap, current_email
from services.ApiKeyProxy import reveal_key
from tools.ConfigManager import get_config
from tools.LoggerManager import LoggerManager
from tools.password_encryption import get_decrypted_password

if TYPE_CHECKING:  # 仅类型提示用，避免循环导入
    from fastapi import FastAPI

logger = LoggerManager(log_file="api_console.log")

_PROXIES = {"http": None, "https": None}
# 单张图至少 64 个 base64 字符才认（与 PlaygroundImages 同口径，避免误伤小字段）
_IMG_RE = re.compile(r"data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=]{64,})")
_TEXT_CAP = 600          # 只留一点点上游文字用于失败文案
_ERROR_MAX = 300         # error_message 落库长度上限
_PROMPT_MAX = 4000
_DELETE_BATCH = 200       # 与 claude_agent internal 接口的单次上限对齐
_MODES = ("generate", "edit")


# --------------------------------------------------------------- 配置（魔数集中）

def _cfg_int(key: str, default: int) -> int:
    raw = get_config(f"api_console.studio.{key}", default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _max_running_per_user() -> int:
    """单用户同时在跑的任务上限，默认 **1**（一人一条线程，避免单人把池子占满）。

    超出直接 429、不排队：排队会掩盖上游慢，也会让用户以为「点了没反应」。
    """
    return max(1, _cfg_int("max_running_per_user", 1))


def _max_workers() -> int:
    return max(1, _cfg_int("max_workers", 4))


def _task_timeout() -> int:
    """单任务总超时（秒），与 ApiPlayground 的 read timeout 对齐。"""
    return max(30, _cfg_int("task_timeout_seconds", 600))


def _keep_days() -> int:
    """任务行保留天数（R2 图仍是 1 天生命周期，过期后前端显示「已过期」）。"""
    return max(1, _cfg_int("keep_days", 7))


# --------------------------------------------------------------- 数据库（lobeai 库）

def _conn_params() -> dict[str, Any]:
    """复用 database.* 的连接参数，只换库名（同 PG 实例，与 activation_db 一致）。"""
    return {
        "host": get_config("database.host", "localhost"),
        "port": get_config("database.port", 2543),
        "user": get_config("database.username", "postgres"),
        "password": get_decrypted_password("DB_PASSWORD_ENCRYPTED"),
        "dbname": get_config("activation_db.db_name", "lobeai"),
        "connect_timeout": 5,
    }


def _conn():
    return psycopg2.connect(**_conn_params())


def _db_ready() -> bool:
    """表是否存在（未建表时接口要给明确提示，而不是 500 堆栈）。"""
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('api_image_tasks') IS NOT NULL")
            return bool(cur.fetchone()[0])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[studio] db check fail: {type(e).__name__}: {e}")
        return False


# --------------------------------------------------------------- 并发闸门

_lock = threading.Lock()
_running: dict[str, int] = {}   # email → 正在跑的任务数（单进程内存，够用）
_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _pool_get() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            workers = _max_workers()
            _pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="studio-img")
            logger.info(f"[studio] worker pool started workers={workers}")
        return _pool


def _acquire(email: str) -> bool:
    limit = _max_running_per_user()
    with _lock:
        cur = _running.get(email, 0)
        if cur >= limit:
            return False
        _running[email] = cur + 1
    return True


def _release(email: str) -> None:
    with _lock:
        cur = _running.get(email, 0) - 1
        if cur <= 0:
            _running.pop(email, None)
        else:
            _running[email] = cur


# --------------------------------------------------------------- 上游与 R2

def _upstream_base() -> str:
    return str(get_config("newapi.url", "http://127.0.0.1:25142")).rstrip("/")


def _agent_base() -> str:
    return str(get_config("api_console.image_offload.agent_url", "http://127.0.0.1:25145")).rstrip("/")


def _internal_token() -> str:
    from services.PlaygroundImages import internal_token

    return internal_token()


def _offload(data_url: str, attempts: int = 2) -> Optional[dict[str, Any]]:
    """base64 图 → R2。返回 `{url, key}`；失败返回 None（**不降级保留 base64**）。

    与 PlaygroundImages 的差别：那边失败可以退回 base64 透传给浏览器，这里不行 ——
    任务化之后 base64 一旦回退就会落库/落响应，违背「不落盘」约束。
    """
    try:
        token = _internal_token()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[studio] no internal token: {type(e).__name__}: {e}")
        return None

    last = ""
    for i in range(attempts):
        try:
            r = requests.post(
                f"{_agent_base()}/api/v1/internal/playground-image",
                json={"data_url": data_url},
                headers={"X-Internal-Token": token},
                timeout=(5, 120),
                proxies=_PROXIES,
            )
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        else:
            if r.status_code == 200:
                try:
                    body = r.json() or {}
                except ValueError:
                    body = {}
                url = str(body.get("url") or "")
                if url:
                    logger.info(f"[studio] offload ok key={body.get('key')!r} bytes={body.get('bytes')}")
                    return {"url": url, "key": str(body.get("key") or "")}
            last = f"status={r.status_code} body={r.text[:160]!r}"
        if i + 1 < attempts:
            time.sleep(0.8)
    logger.warning(f"[studio] offload fail: {last}")
    return None


def _delete_objects(keys: list[str]) -> int:
    """删任务对应的 R2 对象（D-125：用户删历史时连图一起删，不做假删除）。

    **best-effort**：S3 删除失败只记日志，不阻断删行 —— 留下孤儿对象也只是多占 1 天
    （R2 生命周期会收拾），而卡住删行会让用户看着删不掉。
    """
    keys = [k for k in dict.fromkeys(keys) if k]
    if not keys:
        return 0
    try:
        token = _internal_token()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[studio] delete skipped, no internal token: {type(e).__name__}: {e}")
        return 0

    total = 0
    for i in range(0, len(keys), _DELETE_BATCH):
        chunk = keys[i : i + _DELETE_BATCH]
        try:
            r = requests.request(
                "DELETE",
                f"{_agent_base()}/api/v1/internal/playground-image",
                json={"keys": chunk},
                headers={"X-Internal-Token": token},
                timeout=(5, 30),
                proxies=_PROXIES,
            )
            if r.status_code == 200:
                total += int((r.json() or {}).get("deleted") or 0)
            else:
                logger.warning(f"[studio] delete rejected status={r.status_code} body={r.text[:160]!r}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[studio] delete request fail: {type(e).__name__}: {e}")
    logger.info(f"[studio] delete objects requested={len(keys)} deleted={total}")
    return total


def _scrub(text: str) -> str:
    """落库/回前端前的兜底：截掉任何 base64 图片段，再截长度。"""
    if not text:
        return ""
    text = _IMG_RE.sub("[图片已略]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:_ERROR_MAX]


def _plain_key(email: str, key_id: int) -> str:
    """取明文 key 并补 `sk-`（new-api 的 reveal 返回裸 key；漏了这一步上游回 401）。"""
    data = _wrap(reveal_key, email, key_id) or {}
    raw = str((data.get("data") or {}).get("key") or "") if isinstance(data, dict) else ""
    if not raw:
        raise RuntimeError("key not found")
    return raw if raw.startswith("sk-") else f"sk-{raw}"


def _upstream_error_text(status: int, body: str) -> str:
    """上游错误 → 中文文案（原文只进日志，不糊到用户脸上）。"""
    detail = ""
    try:
        j = json.loads(body)
        e = j.get("error") if isinstance(j, dict) else None
        if isinstance(e, dict):
            detail = str(e.get("message") or "")
        elif isinstance(j, dict):
            detail = str(j.get("message") or "")
    except ValueError:
        detail = ""
    if status == 401:
        return "密钥无效或已被禁用，请到「API 密钥」页检查"
    if status in (402, 403):
        return "余额不足或该密钥无权使用这个模型"
    if status == 429:
        return "上游限流，请稍后再试"
    if status >= 500:
        return f"上游服务异常（{status}），请稍后再试"
    return _scrub(detail or f"上游返回 {status}")


_GPT_SIZES = {"1:1": "1024x1024", "3:2": "1536x1024", "2:3": "1024x1536"}


def _is_gpt_image(model: str) -> bool:
    return model.strip().lower().startswith("gpt-image-")


def _reference(value: str) -> tuple[str, bytes, str]:
    header, _, encoded = value.partition(",")
    mime = header.removeprefix("data:").removesuffix(";base64")
    if header == f"data:{mime};base64" and mime in ("image/png", "image/jpeg", "image/webp"):
        try:
            raw = base64.b64decode(encoded, validate=True)
            if raw:
                return ("reference." + mime.split("/")[1], raw, mime)
        except (ValueError, binascii.Error):
            pass
    raise HTTPException(status_code=422, detail={"code": "bad_reference",
        "message": "请上传 PNG、JPEG 或 WebP 参考图"})


def _image_result(item: dict, deadline: float) -> str:
    raw = item.get("b64_json")
    if not raw:
        url = item.get("url")
        # 只下载已实测的供应商 HTTPS 地址，不携带用户凭据，不跟随跳转。
        if not isinstance(url, str) or not url.startswith("https://oss-us.dimenoss.com/"):
            raise ValueError("未识别的上游图片地址")
        data = bytearray()
        try:
            with requests.get(url, stream=True, allow_redirects=False,
                              timeout=(10, max(1, deadline - time.time()))) as download:
                if download.status_code != 200:
                    raise ValueError(f"图片下载失败（{download.status_code}）")
                for chunk in download.iter_content(65536):
                    if time.time() > deadline:
                        raise TimeoutError("task timeout")
                    data.extend(chunk)
                    if len(data) > 24 * 1024 * 1024:  # 转存端限制 32 MiB base64
                        raise ValueError("上游图片超过转存限制")
        except requests.RequestException:
            raise ValueError("上游图片下载失败") from None
        raw = base64.b64encode(data).decode("ascii")
    for prefix, mime in (("iVBORw0KGgo", "png"), ("/9j/", "jpeg"), ("UklGR", "webp")):
        if isinstance(raw, str) and raw.startswith(prefix):
            return f"data:image/{mime};base64,{raw}"
    raise ValueError("无法识别上游图片格式")


def _build_body(model: str, prompt: str, ratio: str, size: str, ref_image: str) -> dict[str, Any]:
    if _is_gpt_image(model):
        return {"model": model, "prompt": prompt, "n": 1, "size": _GPT_SIZES[ratio]}
    content: Any = prompt
    if ref_image:
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": ref_image}},
        ]
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": True,
    }
    image_config: dict[str, str] = {}
    if ratio:
        image_config["aspect_ratio"] = ratio
    if size:
        image_config["image_size"] = size
    if image_config:
        body["extra_body"] = {"google": {"image_config": image_config}}
    return body


def _iter_lines(resp: requests.Response, deadline: float) -> Iterator[bytes]:
    """按行缓冲（base64 会跨 TCP chunk，按块切会把图截断）。"""
    buf = bytearray()
    for chunk in resp.iter_content(chunk_size=8192):
        if time.time() > deadline:
            raise TimeoutError("task timeout")
        if not chunk:
            continue
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                break
            line = bytes(buf[: idx + 1])
            del buf[: idx + 1]
            yield line
    if buf:
        yield bytes(buf)


# --------------------------------------------------------------- 任务执行


def _mark(task_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = %s" for k in fields)
    params = list(fields.values()) + [task_id]
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE api_image_tasks SET {cols} WHERE id::text = %s", params)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[studio] update fail id={task_id}: {type(e).__name__}: {e}")


def _run_task(task_id: str, email: str, key_id: int, model: str, prompt: str,
              ratio: str, size: str, ref_image: str) -> None:
    """线程池里跑的实际工作：读上游流 → 逐张传 R2 → 写回结果。"""
    deadline = time.time() + _task_timeout()
    # 一接手就标 running：上游首字可能要 40~60s，这段时间必须让用户看到「生成中」
    # 而不是「排队中」（前者代表我们已经接手，后者会让用户以为没人管）。
    _mark(task_id, status="running", started_at=datetime.now(timezone.utc))
    urls: list[dict[str, str]] = []
    text_bits: list[str] = []
    err_code: Optional[str] = None
    err_msg = ""

    try:
        key = _plain_key(email, key_id)
        images = _is_gpt_image(model)
        body = _build_body(model, prompt, ratio, size, ref_image)
        path = "/v1/images/generations" if images else "/v1/chat/completions"
        params = {"json": body}
        if images and ref_image:
            path = "/v1/images/edits"
            params = {"data": body, "files": {"image": _reference(ref_image)}}
        logger.info(f"[studio] dispatch id={task_id} path={path}")
        resp = requests.post(
            f"{_upstream_base()}{path}",
            **params,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json" if images else "text/event-stream",
            },
            stream=True,
            timeout=(10, _task_timeout()),
            proxies=_PROXIES,
        )
        if resp.status_code >= 400:
            body = resp.text[:2000]
            resp.close()
            err_code = "upstream_error"
            err_msg = _upstream_error_text(resp.status_code, body)
            logger.warning(f"[studio] upstream {resp.status_code} id={task_id}: {body[:200]}")
        elif images:
            with resp:
                payload = bytearray()
                for chunk in resp.iter_content(65536):
                    if time.time() > deadline:
                        raise TimeoutError("task timeout")
                    payload.extend(chunk)
                result = json.loads(payload)
                del payload
            if not isinstance(result, dict) or result.get("error"):
                err_code, err_msg = "upstream_error", "上游未返回有效的图片结果"
            else:
                for item in result.get("data") or []:
                    if not isinstance(item, dict):
                        continue
                    if time.time() > deadline:
                        raise TimeoutError("task timeout")
                    try:
                        got = _offload(_image_result(item, deadline))
                    except ValueError as exc:
                        err_code, err_msg = "upstream_error", str(exc)
                        break
                    if not got:
                        err_code, err_msg = "s3_upload_failed", "图片转存失败，请重试"
                        break
                    urls.append(got)
                    _mark(task_id, image_urls=json.dumps([u["url"] for u in urls]),
                          object_keys=json.dumps([u["key"] for u in urls if u["key"]]))
        else:
            for line in _iter_lines(resp, deadline):
                s = line.strip()
                if not s.startswith(b"data:"):
                    continue
                raw = s[5:].strip()
                if raw == b"[DONE]":
                    break
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                # new-api 中途失败会推 `data: {"error": {...}}`：这种帧没有 choices，
                # 以前被当成空帧丢掉，用户只看到「上游没有返回图片」而真实原因（
                # 额度/渠道/内容拦截）全丢了。2026-12-14 线上 nano-banana-3 就是这么瞎的。
                err = frame.get("error") if isinstance(frame, dict) else None
                if err:
                    detail = err.get("message") if isinstance(err, dict) else err
                    err_code, err_msg = "upstream_error", _scrub(f"上游返回错误：{detail}")
                    logger.warning(f"[studio] stream error id={task_id}: {_scrub(str(detail))[:200]}")
                    break
                choice = (frame.get("choices") or [{}])[0] or {}
                text = str((choice.get("delta") or {}).get("content") or choice.get("message", {}).get("content") or "")
                if not text:
                    continue
                for m in _IMG_RE.finditer(text):
                    if time.time() > deadline:
                        raise TimeoutError("task timeout")
                    got = _offload(m.group(0))
                    if not got:
                        err_code, err_msg = "s3_upload_failed", "图片转存失败，请重试"
                        break
                    urls.append(got)
                    # 每张都写回：任务中途挂掉也能把已经到手的图交出去
                    _mark(task_id, image_urls=json.dumps([u["url"] for u in urls]))
                    _mark(task_id, object_keys=json.dumps([u["key"] for u in urls if u["key"]]))
                rest = _IMG_RE.sub("", text).strip()
                if rest and len("".join(text_bits)) < _TEXT_CAP:
                    text_bits.append(rest)
                if err_code:
                    break
            resp.close()
    except TimeoutError:
        err_code, err_msg = "task_timeout", f"超过 {_task_timeout()} 秒仍未完成"
    except Exception as e:  # noqa: BLE001 - 任何异常都要落成 failed，不能留 running
        err_code, err_msg = "internal_error", _scrub(f"{type(e).__name__}: {e}")

    now = datetime.now(timezone.utc)
    if urls and not err_code:
        _mark(task_id, status="succeeded", finished_at=now)
        logger.info(f"[studio] task ok id={task_id} images={len(urls)}")
    else:
        if not err_code:
            upstream_text = "".join(text_bits).strip()
            err_code = "no_image"
            err_msg = "上游没有返回图片" + (f"：{upstream_text}" if upstream_text else "")
        _mark(task_id, status="failed", error_code=err_code,
              error_message=_scrub(err_msg), finished_at=now)
        logger.warning(f"[studio] task fail id={task_id} code={err_code} msg={err_msg[:120]}")
    _release(email)


# --------------------------------------------------------------- 启动维护


def _reset_stale() -> None:
    """启动时把上次进程留下的 pending/running 标成 failed —— 不谎报成功。"""
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE api_image_tasks
                      SET status='failed', error_code='interrupted',
                          error_message='服务重启，任务被中断（上游可能已计费）',
                          finished_at=now()
                    WHERE status IN ('pending','running')"""
            )
            n = cur.rowcount
            cur.execute(
                "DELETE FROM api_image_tasks WHERE created_at < %s",
                (datetime.now(timezone.utc) - timedelta(days=_keep_days()),),
            )
            m = cur.rowcount
        if n or m:
            logger.info(f"[studio] startup cleanup: interrupted={n} expired_deleted={m}")
    except Exception as e:  # noqa: BLE001 - 表未建 / 库抖动都不该阻止 lobeai 启动
        logger.warning(f"[studio] startup cleanup skipped: {type(e).__name__}: {e}")


# --------------------------------------------------------------- 请求/响应模型


class TaskCreateRequest(BaseModel):
    key_id: int
    model: str
    prompt: str
    ratio: str = "1:1"
    size: str = "1K"
    mode: str = "generate"
    # 编辑模式的参考图（data url）；**不落库、不落 R2**，只在内存里转给上游
    ref_image: Optional[str] = None


def _row_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "status": row["status"],
        "model": row["model"],
        "prompt": row["prompt"],
        "ratio": row["ratio"],
        "size": row["size"],
        "mode": row["mode"],
        "images": row.get("image_urls") or [],
        "error": (
            {"code": row["error_code"], "message": row["error_message"]}
            if row.get("error_code")
            else None
        ),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "finished_at": row["finished_at"].isoformat() if row.get("finished_at") else None,
    }


# --------------------------------------------------------------- 路由


def register_studio_routes(app: "FastAPI") -> None:
    """在 lobeai 上挂 `/api/v2/studio/*`（D-125）。"""

    _reset_stale()

    @app.post("/api/v2/studio/tasks")
    def create_task(payload: TaskCreateRequest, email: str = Depends(current_email)):
        prompt = (payload.prompt or "").strip()
        if not prompt:
            raise HTTPException(status_code=422, detail={"code": "empty_prompt", "message": "提示词不能为空"})
        if len(prompt) > _PROMPT_MAX:
            raise HTTPException(status_code=422, detail={"code": "prompt_too_long", "message": f"提示词最多 {_PROMPT_MAX} 字"})
        if payload.mode not in _MODES:
            raise HTTPException(status_code=422, detail={"code": "bad_mode", "message": "mode 只能是 generate / edit"})
        ref_image = (payload.ref_image or "").strip()
        if _is_gpt_image(payload.model):
            if payload.mode == "generate":
                ref_image = ""
            elif ref_image:
                _reference(ref_image)
            if payload.ratio not in _GPT_SIZES or payload.size != "1K":
                raise HTTPException(status_code=422, detail={"code": "bad_image_size",
                    "message": "GPT Image 请选择 1K，比例限 1:1、3:2 或 2:3"})
        if payload.mode == "edit" and not ref_image:
            raise HTTPException(status_code=422, detail={"code": "ref_required", "message": "编辑模式需要一张参考图"})
        if not _db_ready():
            raise HTTPException(status_code=503, detail={"code": "table_missing", "message": "任务表未建，请联系管理员"})

        # 先校验 key 归属（reveal 只能取到自己名下的 key），坏 key 不要白建任务
        _wrap(reveal_key, email, payload.key_id)

        if not _acquire(email):
            limit = _max_running_per_user()
            message = (
                "同一时间只能生成 1 张，等这张完成再试"
                if limit == 1
                else f"你已有 {limit} 张图在生成，等一会儿再试"
            )
            raise HTTPException(
                status_code=429,
                detail={"code": "too_many_running", "message": message},
            )

        try:
            with _conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """INSERT INTO api_image_tasks
                           (email, key_id, model, prompt, ratio, size, mode)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       RETURNING *""",
                    (email, payload.key_id, payload.model, prompt,
                     payload.ratio or "1:1", payload.size or "1K", payload.mode),
                )
                row = cur.fetchone()
        except Exception:
            _release(email)
            raise

        task_id = str(row["id"])
        try:
            _pool_get().submit(
                _run_task, task_id, email, payload.key_id, payload.model, prompt,
                payload.ratio or "1:1", payload.size or "1K",
                ref_image if payload.mode == "edit" else "",
            )
        except Exception:
            _release(email)
            _mark(task_id, status="failed", error_code="internal_error",
                  error_message="任务排队失败", finished_at=datetime.now(timezone.utc))
            raise HTTPException(status_code=503, detail={"code": "internal_error", "message": "任务排队失败，请重试"})

        logger.info(f"[studio] task created id={task_id} email={email} model={payload.model} mode={payload.mode}")
        return _row_out(row)

    @app.get("/api/v2/studio/tasks")
    def list_tasks(email: str = Depends(current_email), limit: int = Query(24, ge=1, le=60)):
        if not _db_ready():
            raise HTTPException(status_code=503, detail={"code": "table_missing", "message": "任务表未建，请联系管理员"})
        with _conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT * FROM api_image_tasks
                    WHERE email = %s
                    ORDER BY created_at DESC
                    LIMIT %s""",
                (email, limit),
            )
            rows = cur.fetchall()
        return {"items": [_row_out(r) for r in rows]}

    @app.delete("/api/v2/studio/tasks/{task_id}")
    def delete_task(task_id: str, email: str = Depends(current_email)):
        """删一条历史（连 R2 图一起删）。正在跑的那张不允许删，避免出现「图还在传、行没了」的孤儿。"""
        if not _db_ready():
            raise HTTPException(status_code=503, detail={"code": "table_missing", "message": "任务表未建，请联系管理员"})
        with _conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT object_keys, status FROM api_image_tasks WHERE id::text = %s AND email = %s",
                (task_id, email),
            )
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "记录不存在"})
        if row["status"] in ("pending", "running"):
            raise HTTPException(
                status_code=409,
                detail={"code": "task_running", "message": "这张还在生成，等它结束再删"},
            )
        _delete_objects(list(row.get("object_keys") or []))
        with _conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM api_image_tasks WHERE id::text = %s AND email = %s", (task_id, email))
        logger.info(f"[studio] task deleted id={task_id} email={email}")
        return {"deleted": 1}

    @app.delete("/api/v2/studio/tasks")
    def clear_tasks(email: str = Depends(current_email)):
        """清空自己的历史（连 R2 图一起删）；正在生成的不动。"""
        if not _db_ready():
            raise HTTPException(status_code=503, detail={"code": "table_missing", "message": "任务表未建，请联系管理员"})
        with _conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT object_keys FROM api_image_tasks
                    WHERE email = %s AND status NOT IN ('pending','running')""",
                (email,),
            )
            rows = cur.fetchall()
        keys: list[str] = []
        for r in rows:
            keys.extend(list(r.get("object_keys") or []))
        _delete_objects(keys)
        with _conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM api_image_tasks WHERE email = %s AND status NOT IN ('pending','running')",
                (email,),
            )
            n = cur.rowcount
        logger.info(f"[studio] tasks cleared email={email} rows={n} objects={len(keys)}")
        return {"deleted": n}
