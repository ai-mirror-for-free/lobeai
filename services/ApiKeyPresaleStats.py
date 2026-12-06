"""
A 端 api key（new-api 销售分组令牌）按面额聚合统计（只读）

用途：管理后台「激活码统计」页 →「api 统计」tab（`GET /api/admin/api-keys/stats`）。
回答两个问题：库里还压着多少没卖出去的库存 key、各面额分别多少个。

口径（2026-12-06 定，见 deploy/decisions/decisions.md D-074）：
- 数据源：A 端 oneapi.tokens，销售分组（`UserUsableGroups` 除 `default`，
  运行时从库读，与 services/UsageSummary._api_stats() 同一真源）。
- **面额**：BatchCreateTokens 按「单个 key 的价格」换算额度
  （`remain_quota = int(price / rate * 500000)`），所以 `(remain_quota + used_quota)`
  反算人民币就是该 key 的售价，不需要额外字段（表里也没存过 price）。
- **已售出 = `used_quota > 0`；预售未售出 = `used_quota = 0`**。
  用户判定（2026-12-06）：不对外提供免费模型，没被扣过额度的 key 就是批量预建、
  还没卖掉的库存。**不用 `accessed_time` 辅助判断**，也不用批次推断。
- **与 usage-summary 的 api 行严格同源**（同分组、同 `deleted_at IS NULL`、
  同 `used_quota > 0`）：那边只把「已售出」计入充值，所以
  `summary.sold_rmb` == usage-summary 页 api 行的累计充值。
- **已删除的 key 不算**（`deleted_at IS NOT NULL` 排除）：用户判定删 key = 作废，
  不进收入口径（历史上被删的 10 个已用 key ≈ ¥186 因此不计）。
- 已知偏差：卖出去了、但客户一次都没用过的 key 会被算成「预售未售出」
  （与库存 key 在库里完全无法区分）。接受该偏差。
"""
from tools.LoggerManager import LoggerManager
from tools.DbScript import NewApiDatabaseManager
from tools.GetNewestRate import get_usd_cny_rate
from services.UpdateUserQuotaRequest import _quota_to_rmb, QUOTA_TO_USD
from services.TokenGroups import list_sale_groups

logger = LoggerManager(log_file="api_key_stats.log")


def _empty(rate: float | None, groups: list) -> dict:
    return {
        "rate": rate,
        "groups": groups,
        "stats": [],
        "summary": {
            "total": 0,
            "sold": 0,
            "presale": 0,
            "sold_rmb": 0.0,
            "presale_rmb": 0.0,
            "sold_quota": 0,
            "presale_quota": 0,
            "used_quota": 0,
        },
    }


def get_api_key_stats() -> dict:
    """api key 按面额聚合（分组 × 面额 ¥ × 总数/已售出/预售未售出）

    返回:
        {
          "rate": 6.74,                       # 本次请求使用的 USD→CNY 汇率
          "groups": ["中转低价"],              # 参与统计的销售分组
          "stats": [                          # 每行 = 一个分组 × 一个面额
            {"group", "rmb", "quota", "total", "sold", "presale"}
            | rmb 面额(整元)，quota 该面额的额度(同面额内取均值取整，
              与激活码统计页「额度」列同风格)，presale = total - sold
          ],
          "summary": {total, sold, presale, sold_rmb, presale_rmb,
                      sold_quota, presale_quota, used_quota}
        }
    失败抛异常（由路由转 500），不返回半真半假的数据。
    """
    rate = None
    try:
        rate, _ = get_usd_cny_rate()
    except Exception as e:
        logger.warning(f"[api-key-stats] 汇率读取失败，使用兜底: {e}")

    groups: list = []
    try:
        groups = [g["key"] for g in list_sale_groups()]
    except Exception as e:
        logger.error(f"[api-key-stats] 读取销售分组失败: {e}")

    if not groups:
        logger.error("[api-key-stats] 无销售分组，返回空结果")
        return _empty(rate, [])

    where = '"group" = ANY(%s) AND deleted_at IS NULL'

    db = NewApiDatabaseManager()
    db.connect()
    try:
        rows = db.execute_query(
            f"""
            SELECT "group",
                   round((remain_quota + used_quota) * %s / {QUOTA_TO_USD}) AS rmb,
                   round(avg(remain_quota + used_quota)) AS quota,
                   count(*) AS total,
                   count(*) FILTER (WHERE used_quota > 0) AS sold
            FROM tokens
            WHERE {where}
            GROUP BY 1, 2
            ORDER BY 2, 1
            """,
            (float(rate or 0), groups),
        ) or []
        totals = db.execute_query(
            f"""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE used_quota > 0) AS sold,
                   COALESCE(sum(remain_quota + used_quota)
                            FILTER (WHERE used_quota > 0), 0) AS sold_quota,
                   COALESCE(sum(remain_quota + used_quota)
                            FILTER (WHERE used_quota = 0), 0) AS presale_quota,
                   COALESCE(sum(used_quota), 0) AS used_quota
            FROM tokens
            WHERE {where}
            """,
            (groups,),
        ) or []
    finally:
        db.disconnect()

    stats = []
    for r in rows:
        total = int(r[3] or 0)
        sold = int(r[4] or 0)
        stats.append({
            "group": str(r[0]),
            "rmb": int(r[1] or 0),
            "quota": int(r[2] or 0),
            "total": total,
            "sold": sold,
            "presale": total - sold,
        })

    t = totals[0] if totals else (0, 0, 0, 0, 0)
    total = int(t[0] or 0)
    sold = int(t[1] or 0)
    sold_rmb = round(_quota_to_rmb(int(t[2] or 0), rate))
    presale_rmb = round(_quota_to_rmb(int(t[3] or 0), rate))
    summary = {
        "total": total,
        "sold": sold,
        "presale": total - sold,
        "sold_rmb": sold_rmb,
        "presale_rmb": presale_rmb,
        "sold_quota": int(t[2] or 0),
        "presale_quota": int(t[3] or 0),
        "used_quota": int(t[4] or 0),
    }

    logger.info(
        f"[api-key-stats] ok rate={rate} groups={groups} rows={len(stats)} "
        f"total={summary['total']} sold={summary['sold']} "
        f"sold_rmb={sold_rmb} presale={summary['presale']} "
        f"presale_rmb={presale_rmb}"
    )
    return {
        "rate": rate,
        "groups": groups,
        "stats": stats,
        "summary": summary,
    }
