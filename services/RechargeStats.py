"""
RechargeStats — 按 key 统计累计充值用户（/api/admin/recharge-stats 用，只读）

口径（2026-12-03 定，见 deploy/decisions/decisions.md D-056）：
- **累计充值 = B 端 tokens 的 remain_quota + used_quota**，即每个
  `Claude Code - <email>` key 的全部入账额度。这与 new-api 后台「令牌」页
  显示的「剩余额度 + 已用额度」完全一致，也是用户侧 UpdateUserQuotaRequest
  展示「累计充值」的同一口径（total_quota = remain + used）。
- **不按激活码口径**：activation_codes 只覆盖买码来的额度，直充/邀请返利/
  手工加额度都不在表里（实测单用户可差 ¥680+，且差额账号正是内部测试号），
  作为「累计充值」会给客服用错数。

数据源：B 端 server_b `GET /billing/tokens-recharge`（A 端禁止直连 B 端库/
new-api，见 AGENTS.md 服务设计第 1 条）。现网约 665 个 key。

分档：THRESHOLDS 是业务指定档位（元，严格大于），改档位必须同步
decisions.md —— 这是硬编码魔数，不从 config 读，避免"线上阈值无人知道"。
档位是累加的：>4000 的用户同时出现在 >400 表里。

排除：data/excluded_emails.json（与 usage-summary / invite-stats 同一份），
内部/测试邮箱不参与统计，返回值里带 excluded_count 供页面提示。

汇率：优先 A 端 oneapi options.USDExchangeRate（与余额展示同源），
500000 quota = 1 USD；单次请求内只取一次汇率，档位判定用未取整金额。
"""
from datetime import datetime, timezone

import requests

from tools.LoggerManager import LoggerManager
from tools.GetNewestRate import get_usd_cny_rate
from services.UsageSummary import _load_excluded_emails
from services.UpdateUserQuotaRequest import _quota_to_rmb, QUOTA_TO_USD
from services.ClaudeCodeActivation import _server_b_url, _cf_access_headers

logger = LoggerManager(log_file="recharge_stats.log")

# 业务指定档位（人民币元，严格大于）；改这里必须同步 decisions.md
THRESHOLDS = (4000, 400)

KEY_PREFIX = "Claude Code - "


def _fetch_tokens() -> list:
    """调 server_b 取全量 key 额度；失败抛异常"""
    url = _server_b_url() + "/billing/tokens-recharge"
    resp = requests.get(url, timeout=20, headers=_cf_access_headers())
    resp.raise_for_status()
    data = resp.json()
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data.get("tokens") or []


def _to_iso(ts: int) -> str:
    """unix 秒 → UTC ISO（前端本地化展示）"""
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except Exception:
        return ""


def _public(entry: dict) -> dict:
    """剥掉内部排序字段，返回给前端"""
    return {
        "email": entry["email"],
        "total_rmb": entry["total_rmb"],
        "balance_rmb": entry["balance_rmb"],
        "key_count": entry["key_count"],
        "first_created_at": _to_iso(entry["first_created_ts"]),
        "last_used_at": _to_iso(entry["last_accessed_ts"]),
        "status": entry["status"],
    }


def get_recharge_stats() -> dict:
    """充值用户统计主入口（/api/admin/recharge-stats 调用）

    Returns:
        {status, rate, excluded_count,
         summary:{token_count,user_count,total_rmb,top_rmb},
         tiers:[{threshold,label,count,total_rmb,users}],
         users:[全量，按累计充值降序]}
    """
    excluded = set(_load_excluded_emails())

    try:
        tokens = _fetch_tokens()
    except Exception as e:
        logger.error(f"[recharge-stats] server_b /billing/tokens-recharge 失败: {e}")
        return {"status": False, "message": f"获取 B 端 Key 额度失败: {e}"}

    rate = None
    try:
        rate, _ = get_usd_cny_rate()
    except Exception as e:
        logger.warning(f"[recharge-stats] 汇率读取失败（按 0 计）: {e}")

    # 按邮箱聚合：正常一邮箱一 key；万一有多行则相加，避免同一用户出现两行
    users: dict = {}
    excluded_count = 0
    for t in tokens:
        email = (t.get("email") or "").strip().lower()
        if not email:
            continue
        if email in excluded:
            excluded_count += 1
            continue
        entry = users.get(email)
        if entry is None:
            entry = users[email] = {
                "email": email,
                "total_quota": 0,
                "remain_quota": 0,
                "used_quota": 0,
                "key_count": 0,
                "first_created_ts": 0,
                "last_accessed_ts": 0,
                "status": None,
            }
        entry["total_quota"] += int(t.get("total_quota") or 0)
        entry["remain_quota"] += int(t.get("remain_quota") or 0)
        entry["used_quota"] += int(t.get("used_quota") or 0)
        entry["key_count"] += 1
        created = int(t.get("created_time") or 0)
        if created and (not entry["first_created_ts"] or created < entry["first_created_ts"]):
            entry["first_created_ts"] = created
        # 多 key 时取最近一次使用（new-api tokens.accessed_time，扣额度即刷新）
        accessed = int(t.get("accessed_time") or 0)
        if accessed > entry["last_accessed_ts"]:
            entry["last_accessed_ts"] = accessed
        status = int(t.get("status") or 0)
        # 多 key 时取最"差"状态（1=启用），页面据此提示异常
        entry["status"] = status if entry["status"] is None else min(entry["status"], status)

    rows = []
    for entry in users.values():
        quota = entry["total_quota"]
        # 未取整金额用于档位判定，取整后用于展示（与 usage-summary 同风格）
        entry["_raw_rmb"] = (float(quota) / QUOTA_TO_USD * rate) if rate else 0.0
        entry["total_rmb"] = _quota_to_rmb(quota, rate)
        entry["balance_rmb"] = _quota_to_rmb(entry["remain_quota"], rate)
        rows.append(entry)

    rows.sort(key=lambda r: r["_raw_rmb"], reverse=True)

    tiers = []
    for threshold in THRESHOLDS:
        matched = [r for r in rows if r["_raw_rmb"] > threshold]
        tiers.append(
            {
                "threshold": threshold,
                "label": f"累计充值 > ¥{threshold}",
                "count": len(matched),
                "total_rmb": round(sum(r["total_rmb"] for r in matched), 2),
                "users": [_public(r) for r in matched],
            }
        )

    summary = {
        "token_count": len(tokens),
        "user_count": len(rows),
        "total_rmb": round(sum(r["total_rmb"] for r in rows), 2),
        "top_rmb": rows[0]["total_rmb"] if rows else 0.0,
    }
    logger.info(
        f"[recharge-stats] ok tokens={len(tokens)} users={len(rows)} "
        f"excluded={excluded_count} rate={rate} "
        + " ".join(f">{t['threshold']}={t['count']}" for t in tiers)
    )
    return {
        "status": True,
        "rate": rate,
        "excluded_count": excluded_count,
        "summary": summary,
        "tiers": tiers,
        "users": [_public(r) for r in rows],
    }
