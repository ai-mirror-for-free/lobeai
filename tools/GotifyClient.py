"""GotifyClient — gotify 推送的底层实现（与工单解耦，D-092）

来历
----
原 `tools/TicketNotifier.py` 里混了两件事：① 通用「读配置 + 解密 token + 重试推送」，
② 工单专用消息格式（notify_new_ticket / notify_user_reply）。工单系统 2026-12 下线后，
① 被 `tools/NotifySend.py`（A 端脚本统一推送入口）继续使用，故抽到这里，② 随工单删除。

调用方（只允许这两类）
----------------------
  - `tools/NotifySend.py`：A 端脚本/定时任务的统一 CLI 入口（scripts/claude_status_watch.py
    走它；lobeai/services/EmailBlacklist.py 直接 import 它的 send()）。
**不要**在业务代码里各自 requests.post 打 gotify：凭据解密、重试、超时口径必须只有一处。

与 new-api 的 gotify 无关
------------------------
new-api 的 `service/user_notify.go` 是**终端用户自己填**的 gotify 地址/token（额度提醒），
两套配置、两套代码，本模块不涉及。

配置（config.yaml → gotify 段）
------------------------------
  enabled:  唯一门禁（D-073 后工单开关已删，通知只认这个）
  url:      A 端 127.0.0.1:25800
  app_token: Fernet 密文，密钥由 tools/password_encryption.py 统一取
             （真源 /etc/claude-agent/encryption.key，不读 ENCRYPTION_KEY 环境变量）
`.env` 的 `GOTIFY_APP_TOKEN_ENCRYPTED` / `GOTIFY_APP_TOKEN` 仅作老部署兼容。

priority 约定：0 静音 / 5 正常 / 8 高 / 10 最高（gotify 原生 0-10）。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

from tools.ConfigManager import get_config, get_env
from tools.password_encryption import decrypt_password, get_decrypted_password

# 独立日志文件：不用 lobeai 的 LoggerManager（单例 "AppLogger"，不管传什么 log_file
# 实际都写进第一个实例的文件）。gotify 通道健康要能单独 grep。
LOG_DIR = Path(__file__).resolve().parents[1] / "logs"
LOG_FILE = LOG_DIR / "gotify.log"


def _build_logger() -> logging.Logger:
    log = logging.getLogger("gotify_client")
    if not log.handlers:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


logger = _build_logger()

TIMEOUT = (6, 12)
ATTEMPTS = 2

_TOKEN_CACHE: dict = {}


def enabled() -> bool:
    """gotify 总开关（唯一门禁）。"""
    return bool(get_config("gotify.enabled", False))


def base_url() -> str:
    return (get_config("gotify.url") or "http://127.0.0.1:25800").rstrip("/")


def app_token() -> str:
    """取 app token（先解 config 里的密文，再退回 .env 兼容方式）。"""
    raw = get_config("gotify.app_token", "") or ""
    if raw and _TOKEN_CACHE.get("raw") == raw:
        return _TOKEN_CACHE.get("token", "")
    token = ""
    if raw:
        try:
            token = decrypt_password(raw)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[gotify] app_token 解密失败: {e}")
    if not token:
        # 老部署兼容：.env 里的密文 / 明文
        try:
            token = get_decrypted_password("GOTIFY_APP_TOKEN_ENCRYPTED")
        except Exception:  # noqa: BLE001
            token = get_env("GOTIFY_APP_TOKEN", "") or ""
    _TOKEN_CACHE["raw"] = raw
    _TOKEN_CACHE["token"] = token
    return token


def send(
    title: str, message: str, priority: int = 5, source: str = "gotify"
) -> tuple[bool, str, str]:
    """推一条消息。

    返回 (ok, err_kind, err_msg)：
      ok=True                      送达，err_kind=""
      ok=False, err_kind="config"  gotify.enabled=false / 取不到 token / 配置错（调用方应报"配置问题"）
      ok=False, err_kind="network" 网络或 HTTP 非 2xx（已重试）
    """
    if not enabled():
        return False, "config", "gotify.enabled=false：配置里关闭了 gotify"

    token = app_token()
    if not token:
        return False, "config", "取不到 gotify.app_token（解密失败或未配置）"

    payload = {"title": title, "message": message, "priority": priority}
    last_err = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            resp = requests.post(
                f"{base_url()}/message",
                headers={"X-Gotify-Key": token},
                json=payload,
                timeout=TIMEOUT,
            )
            if resp.status_code < 300:
                logger.info(
                    f"[gotify] sent source={source} priority={priority} title={title}"
                )
                return True, "", ""
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        logger.warning(f"[gotify] 第 {attempt}/{ATTEMPTS} 次失败 source={source}: {last_err}")
        if attempt < ATTEMPTS:
            time.sleep(1)
    logger.error(f"[gotify] 推送失败 source={source}: {last_err}")
    return False, "network", last_err
