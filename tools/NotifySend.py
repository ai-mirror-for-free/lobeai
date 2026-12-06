#!/usr/bin/env python3
"""NotifySend.py — server a 上「脚本推 gotify」的统一入口（CLI）

定位
----
A 端任何定时任务 / 运维脚本要推 gotify，都走这个入口，**不要各自读 config、
各自解密 token、各自写重试**。当前调用方：
  - `scripts/claude_status_watch.py`（Claude 官方状态监控，source=claude_status_watch）
以后新增的脚本直接复用，契约只有「标题 + 正文 + 优先级」。

为什么不在 lobeai_main.py 开 HTTP 接口
------------------------------
lobeai 监听 0.0.0.0:25141 且对外有反代，内部接口必须再设计一套认证（等于又造一套
凭据）；而 A 端调用方与本服务同机，CLI 调用天然继承 root 权限边界，零端口、零认证、
零新增凭据。要远程调用时再考虑加 HTTP（届时认证单独设计）。

实现
----
直接复用工单通知的 `_base_url()` / `_token()`：url 读 lobeai/config/config.yaml 的
`gotify.url`，token 是其 `gotify.app_token` 的 Fernet 密文，密钥读
`/etc/claude-agent/encryption.key`（唯一真源，2026-11-30 D-052 起 env 已废弃，
线上脚本不必再 export）。

**不能直接用 TicketNotifier._send()**：它默认用于工单通知、消息格式与 target app 都是工单语义。
这里只认 `gotify.enabled`（D-073 后工单开关已删除，两边门禁一致，但仍不复用 _send 的格式），
且为 false 时**明确报错退出**
（不静默成功），避免"以为在监控、其实一条没推"。

用法
----
  # 推荐：JSON 走 stdin（中文/长文本不经命令行，不会被截断或转义错）
  echo '{"title":"[Claude 故障] claude.ai","message":"...","priority":8}' \
    | python3 /root/lobeai/tools/NotifySend.py --stdin --source claude_status_watch

  # 手工排障：直接给参数
  python3 tools/NotifySend.py --title "测试" --message "hello" --priority 5

  # 只看会发生什么（不发送、不校验 token）
  python3 tools/NotifySend.py --stdin --dry-run < payload.json

  # 自检（确认链路）
  echo '{"title":"[自检] NotifySend","message":"ok","priority":0}' \
    | python3 /root/lobeai/tools/NotifySend.py --stdin

参数
----
  --stdin           从 stdin 读一行 JSON：{"title","message","priority"}（可只给部分）
  --title/--message 与 --stdin 二选一
  --priority        0-10，默认 5（gotify：0 静音 / 5 正常 / 8 高 / 10 最高）
  --source          来源标记，只用于日志，默认 cli
  --dry-run         只打印将要发送的内容

退出码
------
  0 已送达 / 1 推送失败（网络、HTTP 非 2xx、重试后仍失败）
  2 参数或配置问题（缺字段、priority 越界、gotify.enabled=false、token 解不开）
stdout 成功只输出 `ok`；所有错误信息走 stderr（调用方按 rc 判断，日志里留 stderr 摘要）。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

# 直接运行 tools/NotifySend.py 时 sys.path[0] 是 tools/，需要补父目录才能 import tools.*
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402

from tools.ConfigManager import get_config  # noqa: E402
from tools.TicketNotifier import _base_url, _token  # noqa: E402

# 不用 lobeai 的 LoggerManager：它的 logger 是单例 "AppLogger"，不管传什么
# log_file，实际都写进第一个实例的文件（ticket.log），本入口需要独立审计日志。
LOG_DIR = Path(__file__).resolve().parents[1] / "logs"
LOG_FILE = LOG_DIR / "gotify_notify.log"


def _build_logger() -> logging.Logger:
    log = logging.getLogger("gotify_notify")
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


def _fail(message: str, code: int = 2) -> int:
    print(f"✗ {message}", file=sys.stderr)
    logger.error(f"[notify] {message}")
    return code


def _read_payload(args: argparse.Namespace) -> tuple[str, str, int]:
    data: dict = {}
    if args.stdin:
        raw = sys.stdin.read().strip()
        if not raw:
            raise ValueError("--stdin 给了，但 stdin 是空的")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"stdin 不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("stdin JSON 必须是对象")
    title = (args.title or data.get("title") or "").strip()
    message = (args.message or data.get("message") or "").strip()
    priority = args.priority if args.priority is not None else data.get("priority", 5)
    if not title:
        raise ValueError("缺少 title")
    if not message:
        raise ValueError("缺少 message")
    try:
        priority = int(priority)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"priority 必须是整数，收到 {priority!r}") from exc
    if not 0 <= priority <= 10:
        raise ValueError(f"priority 越界（0-10），收到 {priority}")
    return title, message, priority


def send(title: str, message: str, priority: int, source: str) -> int:
    if not get_config("gotify.enabled", False):
        return _fail("gotify.enabled=false：配置里关闭了 gotify，本次不发送（不会静默成功）")

    url = _base_url().rstrip("/")
    token = _token()
    if not token:
        return _fail("取不到 gotify.app_token（解密失败或未配置）")

    payload = {"title": title, "message": message, "priority": priority}
    last_err = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            resp = requests.post(
                f"{url}/message",
                headers={"X-Gotify-Key": token},
                json=payload,
                timeout=TIMEOUT,
            )
            if resp.status_code < 300:
                logger.info(f"[notify] sent source={source} priority={priority} title={title}")
                print("ok")
                return 0
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        logger.warning(f"[notify] 第 {attempt}/{ATTEMPTS} 次失败 source={source}: {last_err}")
        if attempt < ATTEMPTS:
            time.sleep(1)
    return _fail(f"推送失败（已重试 {ATTEMPTS} 次）：{last_err}", code=1)


def main() -> int:
    parser = argparse.ArgumentParser(description="server a 统一 gotify 推送入口")
    parser.add_argument("--stdin", action="store_true", help="从 stdin 读 JSON")
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--priority", type=int, default=None, help="0-10，默认 5")
    parser.add_argument("--source", default="cli", help="来源标记（只进日志）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不发送")
    args = parser.parse_args()

    try:
        title, message, priority = _read_payload(args)
    except ValueError as exc:
        return _fail(str(exc))

    if args.dry_run:
        print(f"url     = {_base_url()}")
        print(f"title   = {title}")
        print(f"message = {message[:200]}{'…' if len(message) > 200 else ''}")
        print(f"priority= {priority}  source={args.source}")
        return 0

    return send(title, message, priority, args.source)


if __name__ == "__main__":
    sys.exit(main())
