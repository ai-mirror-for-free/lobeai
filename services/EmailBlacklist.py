"""永久黑名单闸门（`audit.email_blacklist`，claude_agent 库的 audit schema）

决策与理由见 `deploy/decisions/decisions.md` D-075。要点：

- 销号（user-cleanup 技能 `purge_user.py --execute`）成功后写一行，**永不删除、
  无解封路径**（没有 active 列、没有 unban 接口、后台页面也没有按钮）；
- 本模块是 lobeai 侧的三道闸门之一：`/api/send-verification-code`、`/api/register`、
  `/api/health`；claude_agent 登录侧另有同名判断（防绕开门户直打 new-api 注册）。

设计取舍（不是风格，是必需的）：

1. **每次调用新建连接**：注册/发码 QPS 极低，换来没有跨线程共享连接的坑
   （FastAPI 同步端点跑在线程池，psycopg2 连接非线程安全）。
2. **超时 3s**（不是 8s）：黑名单是单行索引查询，正常 <1ms；慢到 3s 说明库已经不对劲，
   不该拖着注册接口。
3. **fail-open，但要区分失败类型**（D-075 Q18）：
   - 命中 / 未命中 → 正常返回；
   - 连不上库（基础设施类）→ 放行 + ERROR；
   - 表不存在 / 权限错（结构类）→ 放行 + CRITICAL，`health()` 暴露 `table_missing`。
   理由：`claude_agent` 与原 `oneapi` 同 PG 实例，PG 挂了注册本来就会失败（new-api
   写不进 `oneapi.users`），所以「连不上」不构成新的故障面；真正要防的是
   「DDL 没跑 / 表被删」时闸门**静默失效**（注册一切正常，黑名单形同虚设）。

安全约定：不向调用方返回 `reason`，也不在用户可见文案里提原因——避免攻击者据此
调整策略，也避免人身攻击类理由外泄。
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import psycopg2
import psycopg2.extras

from tools.ConfigManager import get_config, get_env
from tools.password_encryption import get_decrypted_password

DB_SCHEMA = "audit"
# 结构类错误（表/schema 不存在、权限不足）：不是基础设施抖动，必须显式告警
STRUCTURAL_PGCODES = {"42P01", "3F000", "42501"}
_QUERY_TIMEOUT_MS = 3000

# 独立日志文件（不用 lobeai 的 LoggerManager）：后者是单例 "AppLogger"，不管传什么
# log_file 实际都写进第一个实例的文件（见 tools/NotifySend.py 同类说明），
# 而闸门的拦截/失效记录是安全审计项，必须能按文件 grep（D-075 复查指标）。
_LOG_DIR = Path(__file__).resolve().parents[1] / "logs"


def _build_logger() -> logging.Logger:
    log = logging.getLogger("email_blacklist")
    if not log.handlers:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(_LOG_DIR / "email_blacklist.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


logger = _build_logger()

# 结构类告警节流：1 小时最多推一次 gotify（D-075 Q18）
_ALERT_INTERVAL_SECS = 3600
_alert_lock = threading.Lock()
_alert_state = {"last": 0.0}

# /health 会被监控高频轮询，给 30s 缓存，避免每次都新建连接
_HEALTH_TTL_SECS = 30
_health_state: Dict[str, Any] = {"ts": 0.0, "val": None}


def _notify_structural(message: str) -> None:
    """结构类错误（表缺失 / 权限不足）推 gotify，1 小时最多一次。

    失败静默：告警送不出去不能反过来影响注册；错误本身已在 email_blacklist.log。
    """
    now = time.time()
    with _alert_lock:
        if now - _alert_state["last"] < _ALERT_INTERVAL_SECS:
            return
        _alert_state["last"] = now
    try:
        from tools.NotifySend import send  # noqa: PLC0415
        send("lobeai 黑名单闸门异常", message, 8, "email_blacklist")
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[blacklist] gotify notify failed: {exc}")


def email_canon(email: str) -> Optional[str]:
    """仅 gmail 归一（去 +tag / 去点 / googlemail→gmail），其余域名返回 None。

    与 `purge_user.py::email_canon`、`claude_agent/db/users.py::_email_canon`
    保持同一规则：gmail 别名规则官方保证，不会误杀；QQ/163/企业邮规则不统一，不归一。
    """
    e = (email or "").strip().lower()
    if "@" not in e:
        return None
    local, _, domain = e.partition("@")
    if domain not in ("gmail.com", "googlemail.com"):
        return None
    local = local.strip().split("+", 1)[0].replace(".", "")
    return f"{local}@gmail.com" if local else None


def _conn_params() -> Dict[str, Any]:
    """复用 database.*（同 PG 实例）只换 db_name。"""
    return {
        "host": get_config("database.host", "localhost"),
        "port": get_config("database.port", 2543),
        "user": get_env("DB_USERNAME") or get_config("database.username", "postgres"),
        "password": get_decrypted_password("DB_PASSWORD_ENCRYPTED"),
        "dbname": get_config("blacklist.db_name", "claude_agent"),
        "connect_timeout": 3,
        "options": f"-c statement_timeout={_QUERY_TIMEOUT_MS}",
    }


@contextlib.contextmanager
def blacklist_cursor() -> Iterator[psycopg2.extras.RealDictCursor]:
    """with blacklist_cursor() as cur: ...（只读；异常直接抛出，由调用方判类型）"""
    conn = psycopg2.connect(**_conn_params())
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


def _is_structural(exc: Exception) -> bool:
    return getattr(exc, "pgcode", None) in STRUCTURAL_PGCODES


def check_email(email: str) -> str:
    """黑名单查询。返回状态机之一：

    - ``"banned"``      命中（原文或 gmail 归一后命中）
    - ``"ok"``          未命中
    - ``"table_missing"``audit 表/schema 不存在或无权访问（结构类，需告警）
    - ``"unavailable"`` 连不上/超时（基础设施类，放行）
    """
    e = (email or "").strip().lower()
    if "@" not in e:
        return "ok"
    try:
        with blacklist_cursor() as cur:
            cur.execute(
                "SELECT 1 FROM audit.email_blacklist"
                " WHERE lower(email) = %s"
                "    OR (email_canon IS NOT NULL AND email_canon = %s)"
                " LIMIT 1",
                (e, email_canon(e)),
            )
            return "banned" if cur.fetchone() else "ok"
    except Exception as exc:  # noqa: BLE001
        if _is_structural(exc):
            msg = (
                f"audit.email_blacklist 不可读（DDL 见 docs/schema.sql 第 15 段），"
                f"当前黑名单 fail-open 放行中。email={e} err={exc}"
            )
            logger.error(f"[blacklist] STRUCTURAL table_missing email={e}: {exc}")
            _notify_structural(msg)
            return "table_missing"
        logger.error(f"[blacklist] unavailable email={e}: {exc}")
        return "unavailable"


def is_banned(email: str) -> bool:
    """闸门用布尔便捷入口（结构类/连不上都 fail-open 返回 False）。"""
    return check_email(email) == "banned"


def health() -> str:
    """健康检查：``ok`` / ``table_missing`` / ``conn_error``（供 /api/health 暴露）。"""
    now = time.time()
    cached = _health_state.get("val")
    if cached is not None and now - _health_state["ts"] < _HEALTH_TTL_SECS:
        return str(cached)
    try:
        with blacklist_cursor() as cur:
            cur.execute("SELECT 1 FROM audit.email_blacklist LIMIT 1")
            cur.fetchall()
        val = "ok"
    except Exception as exc:  # noqa: BLE001
        val = "table_missing" if _is_structural(exc) else "conn_error"
    _health_state["ts"] = now
    _health_state["val"] = val
    return val


# ────────────────────── 管理后台「统计 → 销号与黑名单」 ──────────────────────

def admin_overview(limit: int = 200) -> Dict[str, Any]:
    """后台页面数据源：一致性自检 + 两张只读列表（D-075 Q19/Q20）。

    自检三项（任一异常页面顶部标红）：
      1. table            闸门是否在位（audit 两表可读）；
      2. unfinished       account_purges 里 status <> 'done' 的行数（含 pending/failed/partial）；
      3. unlinked         status='done' 但没写进黑名单的行数（销号漏拉黑，最危险的 bug）。
                         自动销号的 `reason='inactive'` 行排除在外（D-094 故意不拉黑）。

    列表只给摘要；login_ips / devices 明细随行返回，前端放展开抽屉
    （敏感证据不铺列表——Q20）。
    """
    with blacklist_cursor() as cur:
        cur.execute("SELECT 1 FROM audit.email_blacklist LIMIT 1")
        cur.fetchall()

        cur.execute("SELECT count(*) AS n FROM audit.account_purges")
        purge_count = int(cur.fetchone()["n"])

        cur.execute("SELECT count(*) AS n FROM audit.email_blacklist")
        blacklist_count = int(cur.fetchone()["n"])

        cur.execute(
            "SELECT count(*) AS n FROM audit.account_purges"
            " WHERE status <> 'done'"
        )
        unfinished = int(cur.fetchone()["n"])

        cur.execute(
            "SELECT count(*) AS n FROM audit.account_purges p"
            " WHERE p.status = 'done'"
            # backfill 行当时没有黑名单表（也不追溯拉黑，见 D-075 Q6），不算漏拉黑
            "   AND coalesce(p.script_version, '') <> 'backfill'"
            # D-094：inactive（超期未激活的静默账号自动销号）**故意不写黑名单**，
            # 不算漏拉黑；不加这条每天会自动把 unlinked 抬起来，告警就废了。
            "   AND coalesce(p.reason, '') <> 'inactive'"
            "   AND NOT EXISTS (SELECT 1 FROM audit.email_blacklist b"
            "                    WHERE b.source_purge_id = p.id)"
        )
        unlinked = int(cur.fetchone()["n"])

        cur.execute(
            "SELECT id, email, reason, status, preserve_b_logs,"
            "       b_remain_quota, b_used_quota, recharge_quota,"
            "       conversations, messages,"
            "       login_ips, devices,"
            "       operator, authorized_by, started_at, finished_at"
            "  FROM audit.account_purges"
            " ORDER BY started_at DESC, id DESC LIMIT %s",
            (int(limit),),
        )
        purges: List[Dict[str, Any]] = [dict(r) for r in cur.fetchall()]

        cur.execute(
            "SELECT id, email, reason, detail, source_purge_id,"
            "       login_ips_or_null AS login_ips, created_by, created_at"
            "  FROM (SELECT id, email, reason, detail, source_purge_id,"
            "               (evidence -> 'login_ips') AS login_ips_or_null,"
            "               created_by, created_at"
            "          FROM audit.email_blacklist) t"
            " ORDER BY created_at DESC, id DESC LIMIT %s",
            (int(limit),),
        )
        blacklist: List[Dict[str, Any]] = [dict(r) for r in cur.fetchall()]

    return {
        "checks": {
            "table": "ok",
            "purge_count": purge_count,
            "blacklist_count": blacklist_count,
            "unfinished": unfinished,
            "unlinked": unlinked,
        },
        "purges": _jsonable(purges),
        "blacklist": _jsonable(blacklist),
    }


def _jsonable(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """timestamptz / Decimal → JSON 友好（FastAPI 能直接序列化 datetime，但
    Decimal 和 jsonb 里的纯值保持原样更省事）。"""
    import datetime as _dt
    from decimal import Decimal

    out: List[Dict[str, Any]] = []
    for row in rows:
        item: Dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, _dt.datetime):
                item[k] = v.isoformat()
            elif isinstance(v, Decimal):
                item[k] = float(v)
            else:
                item[k] = v
        out.append(item)
    return out
