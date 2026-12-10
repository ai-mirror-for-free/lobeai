"""api-console「概览」页的用量统计与公告（D-097 后续）。

数据全部来自 new-api 的**用户自己**接口，用我们已经持有的 `nap_` scoped token 调：

  GET /api/data/self?start_timestamp&end_timestamp   → quota_data（按天/按模型聚合）
  GET /api/log/self/stat?type=2                      → 近 24h 汇总 {quota, rpm, tpm}
  GET /api/status                                    → announcements（免认证）

为什么不直接查库：A 端 new-api 与 lobeai 共用 oneapi 库，但配额聚合逻辑
（按用户、按天、按模型去重）在 new-api 侧维护，读它自己的接口比复制一份 SQL 稳。

失败一律 fail-soft：统计拿不到就给空序列，不让概览页整页报错。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import logging
import time

from services import ApiKeyProxy

logger = logging.getLogger(__name__)

# 趋势图默认看 7 天；new-api 侧对普通用户有 log_max_range_days 限制，超了会报错，这里自己收敛
DEFAULT_DAYS = 7
MAX_DAYS = 30

# quota 最小单位换算：1 USD = 500000 quota（与 new-api QuotaPerUnit 一致）
QUOTA_TO_USD = 500000


def _day_key(ts: int) -> str:
    """时间戳 → 本地日期字符串 YYYY-MM-DD。"""
    return _dt.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")


def _day_buckets(days: int) -> list[str]:
    today = _dt.date.today()
    return [(today - _dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]


def _sum_up(rows: list[dict], buckets: list[str], key: str) -> list[float]:
    """把 new-api 的按天行聚到固定日期桶上（缺的补 0）。"""
    acc: dict[str, float] = {b: 0.0 for b in buckets}
    for r in rows:
        created = r.get("created_at")
        if not created:
            continue
        try:
            day = _day_key(int(created))
        except (TypeError, ValueError):
            continue
        if day in acc:
            acc[day] += float(r.get(key) or 0)
    return [acc[b] for b in buckets]


def get_stats(email: str, days: int = DEFAULT_DAYS) -> dict:
    """概览页用量统计：日序列 + 近 24h + 全部累计。

    返回结构（前端直接画图）：
      {
        "days": 7,
        "buckets": ["2026-12-04", ...],
        "quota":  [0, 0, 10, ...],      # 每天消耗（quota，前端按汇率换 ¥）
        "count":  [0, 0, 1, ...],       # 每天请求次数
        "last24h": {"quota": 1534, "count": 3},
        "total":   {"quota": 2000, "count": 12},
        "quota_to_usd": 500000
      }
    """
    days = max(1, min(int(days or DEFAULT_DAYS), MAX_DAYS))
    buckets = _day_buckets(days)
    out = {
        "days": days,
        "buckets": buckets,
        "quota": [0.0] * days,
        "count": [0.0] * days,
        "last24h": {"quota": 0, "count": 0},
        "total": {"quota": 0, "count": 0},
        "quota_to_usd": QUOTA_TO_USD,
    }

    now = int(time.time())
    start = now - days * 86400

    # 日序列：取整段区间的 quota_data
    try:
        resp = ApiKeyProxy.call_raw(
            email,
            "GET",
            "/api/data/self",
            params={"start_timestamp": start, "end_timestamp": now},
        )
        rows = resp.get("data") or []
        if isinstance(rows, list):
            out["quota"] = _sum_up(rows, buckets, "quota")
            out["count"] = _sum_up(rows, buckets, "count")
            out["total"] = {
                "quota": int(sum(float(r.get("quota") or 0) for r in rows if isinstance(r, dict))),
                "count": int(sum(float(r.get("count") or 0) for r in rows if isinstance(r, dict))),
            }
    except Exception as e:  # noqa: BLE001 - 统计失败不影响页面其他部分
        logger.warning(f"[api-stats] op=data.self email={email} ok=0 err={e}")

    # 近 24h 汇总
    try:
        resp = ApiKeyProxy.call_raw(
            email,
            "GET",
            "/api/log/self/stat",
            params={"type": 2, "start_timestamp": now - 86400, "end_timestamp": now},
        )
        data = resp.get("data") or {}
        out["last24h"] = {
            "quota": int(data.get("quota") or 0),
            "count": int(out["count"][-1] if out["count"] else 0),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[api-stats] op=log.stat email={email} ok=0 err={e}")

    # 近 24h 的「请求次数」：quota_data 只有按天粒度，取今天的次数近似
    out["last24h"]["count"] = int(out["count"][-1]) if out["count"] else 0
    return out


def get_model_usage(email: str, start: int | None = None, end: int | None = None) -> dict:
    """数据看板：模型维度用量（透传 new-api `/api/data/self` 的 `quota_data` 行）。

    一行 = (模型 × 时间桶)，桶大小由 new-api 的 `data_export_default_time` 决定
    （本项目线上/本地都是 `hour`，即整点对齐；配成 `day` 就落在 0 点）。
    **前端不做粒度换算**：服务端给什么桶就按什么桶画，half-hour/day 都能自适应。

    为什么透传而不是在 Python 里聚合：同一批行要喂四张图（堆叠柱 / 堆叠面积 /
    平滑趋势 / 环形占比 / 排行），前端聚一次到处复用；后端再拆一遍纯属重复劳动。

    注意：`quota_data` 表里同一个小时可能有多行（`data_export_interval` 定时 flush，
    每批一行），所以这里必须按 (model, ts) 再合并一次，否则前端会画重影。
    """
    now = int(time.time())
    end = int(end or now)
    start = int(start or (end - 86400))
    if start >= end:
        raise ValueError("invalid time range")
    # 与 new-api 的 log_max_range_days 对齐，超了就往前收，不报错（避免用户自定义范围时白屏）
    if end - start > MAX_DAYS * 86400:
        start = end - MAX_DAYS * 86400
    # 未来的结束时间没有意义，夹到 now
    end = min(end, now)

    resp = ApiKeyProxy.call_raw(
        email,
        "GET",
        "/api/data/self",
        params={"start_timestamp": start, "end_timestamp": end},
    )
    rows = resp.get("data") or []
    if not isinstance(rows, list):
        rows = []

    merged: dict[tuple[str, int], dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            ts = int(r.get("created_at") or 0)
        except (TypeError, ValueError):
            continue
        if not ts:
            continue
        model = str(r.get("model_name") or "unknown")
        key = (model, ts)
        acc = merged.get(key)
        if acc is None:
            acc = merged[key] = {"model": model, "ts": ts, "count": 0, "quota": 0, "tokens": 0}
        acc["count"] += int(float(r.get("count") or 0))
        acc["quota"] += int(float(r.get("quota") or 0))
        acc["tokens"] += int(float(r.get("token_used") or 0))

    items = sorted(merged.values(), key=lambda x: (x["ts"], x["model"]))
    return {
        "start": start,
        "end": end,
        "items": items,
        "quota_to_usd": QUOTA_TO_USD,
    }


def get_announcements(email: str, limit: int = 6) -> list[dict]:
    """平台公告（取自 new-api `/api/status` 的 `announcements`），失败返回空列表。"""
    try:
        resp = ApiKeyProxy.call_raw(email, "GET", "/api/status")
        data = resp.get("data") or {}
        items = data.get("announcements") or []
        if not isinstance(items, list):
            return []
        out = []
        for it in items[:limit]:
            if not isinstance(it, dict):
                continue
            ann_id = it.get("id")
            raw_content = it.get("content") or ""
            publish_date = it.get("publishDate") or ""
            out.append(
                {
                    "id": ann_id,
                    "content": raw_content,
                    "type": it.get("type") or "info",
                    "publishDate": publish_date,
                    # 与 claude_agent `api/v1/notice.py:_item_from_raw` **逐字一致**的 hash：
                    # md5(f"{id}|{原始 content}|{publishDate}")。
                    # 前端拿它拼门户深链 `/?notice=<hash>`，直接打开那条公告的详情弹窗。
                    "hash": hashlib.md5(
                        f"{ann_id}|{raw_content}|{publish_date}".encode("utf-8")
                    ).hexdigest(),
                }
            )
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[api-stats] op=announcements email={email} ok=0 err={e}")
        return []
