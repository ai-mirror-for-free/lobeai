"""
平台级套餐用量统计（管理员 /api/admin/usage-summary 用，只读）

统计全部套餐的累计充值 + 累计消耗，统一人民币口径。

数据源：
- api 套餐:         server a new api oneapi.tokens WHERE group IN (销售分组)
                     充值 = Σ(remain_quota+used_quota)，消耗 = Σ used_quota
                     （销售分组 = UserUsableGroups 除 default 外，当前是
                     `openrouter 原价` / `中转低价`，运行时从库读，新增分组自动生效）
- claude code 套餐: server_b /billing/consumption（HTTP 直连，同一 SQL 出
                     充值/消耗，排除表邮箱剔除）

口径设计（两个套餐统一）：
- 充值与消耗同源同表（tokens）同时间桶（created_time），单桶「消耗 ≤ 充值」
  数学上恒成立（同批 token 的 used ≤ remain+used），不受 logs 表清理、
  删除 token、以及续费累加不改 created_time 的影响。
- 分桶：month → YYYY-MM；week → 自然周周一 YYYY-MM-DD。

取整：充值/消耗统一 round 2 位小数；单次请求内汇率取一次（rate 参数透传），
避免分桶与汇总因汇率取值时机不同而产生不一致。

granularity:
  - ''      只返回累计（summary + by_plan）
  - month   额外返回按自然月分桶（YYYY-MM）
  - week    额外返回按自然周分桶（YYYY-MM-DD）

api 套餐口径（2026-11-25 起，见 decisions.md D-035；2026-12-06 D-074 修正）：
  - **只展示，不计入合计**：api 行仍出现在 by_plan（数据源 A 端 oneapi.tokens
    的销售分组，Σ(remain+used) / Σ used），但 summary 与 by_week/by_month 分桶
    **不含 api**。
  - **只算「已售出」的 key**（D-074）：WHERE 增加 `used_quota > 0`。
    批量建出来还没卖掉的库存 key（`used_quota = 0`）不计入充值 —— 实测 2026-12-06
    线上 32 个 key 中 29 个是预售库存，占 api 面值 88%（¥6,424 / ¥7,260），
    不剔除的话 api 行等于把「仓库里的货」当收入。库存明细见
    `services/ApiKeyPresaleStats.py`（后台「激活码统计 → api 统计」tab）。
    已知偏差：卖出去但客户一次没用过的 key 无法与库存区分，会被少算。
  - 已删除（`deleted_at IS NOT NULL`）的 key 不算：删 key = 作废，不进收入口径。
  - 分组口径（2026-12，见 D-064）：从写死的 `group='api'` 改成「销售分组集合」
    （`UserUsableGroups` 除 `default`，当前 `openrouter 原价` + `中转低价`）。
    new-api 侧把 `api` 分组拆成两个真分组后，单串硬编码会让统计直接归零。
  - 理由：api 套餐 token 全部挂在管理员账号（批量建 key 机制），无法区分
    「自用测试」与「卖给客户」，且与激活码（claude code 专属）口径无关；
    计入合计会让「充值 vs 激活码充值」永远差一笔 api 金额。
  - by_plan 行结构（D-036）：claude code = 激活码核销口径；另有一行
    「其他来源（直充/返利/扣减）」= tokens 口径 − 激活码口径（一个总数，
    不再分期）。两者相加 = tokens 真实口径，也就是 summary 的合计。
  - 恢复方式：把 `_api_stats(...)` 调用改回 `(db, granularity)` 并把 api 加回
    summary 求和与 merged 合成（git 历史里有两处唯一入口）。

分桶口径（D-036，2026-11-25）：
  - **充值只有一列，按激活码核销时间（`used_at`）分桶**。旧实现按 token
    `created_time` 分桶是错的：续费不改 `created_time`，老用户在任意时间续的
    额度都会被算到“首次建 token”那一周；区间视图下这部分直接落在区间外
    （实测 08-24 起的区间里充值 ¥42,416 vs 激活码 ¥50,171，差 ¥7,755）。
  - **消耗按 token `created_time` 分桶**（≈ 用户首次激活/注册时间）：实测
    594 个有 token 的用户中仅 10 个“注册周 ≠ token 周”，涉及消耗 0.95%，
    故不为此引入 per-email 跨库接口；B 端 `logs` 已被清理，也无法回溯。
  - 字段兼容：桶里 `recharged` 与 `recharged_by_activation_code` 现在同值，
    旧前端仍可正常渲染（前端已去掉重复的「充值」列）。

激活码口径（by_week/by_month 每桶的 recharged_by_activation_code）：
  - 数据源：server a `lobeai` 库的 activation_codes（lobeai 自建表，D-111 起与
    new-api 的 oneapi 库解耦，独立连接只读直查）
  - 口径：used_at 非空（已核销）的码，按面值 quota 折算人民币，按 used_at
    所在自然周/自然月分桶；与本请求其它字段共用同一汇率。
  - 排除表与 claude code 充值口径一致（同一批内部/测试邮箱两边同时剔除）。
  - 注意：该字段与 recharged（tokens 按 created_time 分桶）是两个独立口径，
    续费累加不改 tokens.created_time，两者可能落在不同桶，因此不参与
    recharged 求和，仅作为「激活码核销金额」对照值。
  - **只统计 `plan_level = 'claude code'`**（D-074）：同一张 activation_codes 表
    还存图片站积分码（`plan_level='image'`，`quota` 字段承载的是**积分数量**而不是
    额度），不过滤会被当额度折算污染激活码金额。图片码本轮不参与任何统计。
  - 该口径**不校验 B 端 token 是否还存在**（跨库校验需要 server_b 新增接口，
    2026-11-25 评估后放弃）：已注销账号的残留码行由 user-cleanup 技能负责
    整行删除（见 .agents/skills/user-cleanup/references/pitfalls.md §1b）。
  - 取整：与 recharged 同风格 —— 每桶先按 quota 求和，再折算人民币并
    四舍五入到整元（整元取整后求和）。

D-112（2026-12-13）口径变更 —— 赠送码与 api 合并：
  - api 与 claude code 都按「激活码核销额」算充值（api 不再用 tokens 面值口径，
    因为它已改成「买激活码 → 进钱包 → 自助建 key」，面值口径会把库存当收入）；
    两者都计入 summary 合计，消耗也不再分产品形态（B 端 + A 端相加）。
  - `is_gift = true` 的赠送码不计营收：单列一行「赠送总额（不计营收）」，
    不进 summary；它确实进了用户额度，所以「其他来源」反算时要把它从 tokens
    口径里减掉，否则赠送会被算成「其他来源」凭空抬高合计。
    summary.total_recharged = tokens 口径合计 − 赠送额。
  - 分桶（by_week/by_month）的 recharged 列只含售卖激活码，不含赠送；
    赠送只给总额，不分桶。
  - 撤销（refund/reset）不回溯 used_at，所以「累计赠送」= 历史核销面额，
    会包含已撤销的赠送（与营收口径对称，D-112 讨论结论）。

排除表：data/excluded_emails.json，{"emails": [...]}，仅限 claude code 套餐统计。

扣除：claude code 累计充值需剔除邀请返利的假收入（claude_agent.invite_rewards.reward_quota），
按 quota 原值扣除后再换算人民币，分桶维度同样按 invite_rewards.created_at 分桶扣除；
避免 invite bonus 计入平台真实充值流水。
"""
import json
from pathlib import Path

from tools.LoggerManager import LoggerManager
from tools.DbScript import NewApiDatabaseManager, ActivationDatabaseManager
from tools.GetNewestRate import get_usd_cny_rate
from services.UpdateUserQuotaRequest import _quota_to_rmb
from services.ClaudeCodeActivation import _server_b_url, _cf_access_headers

logger = LoggerManager(log_file="usage_summary.log")

EXCLUDED_FILE = Path(__file__).resolve().parent.parent / "data" / "excluded_emails.json"

# 套餐类型
API = "api"
CLAUDE_CODE = "claude code"
OTHER_SOURCE = "其他来源（直充/返利/扣减）"
# D-112：赠送总额单独一行，不计入 summary 合计（前端置灰展示）
GIFT_SOURCE = "赠送总额（不计营收）"


def _get_agent_db():
    """claude_agent 库（存放 invite_rewards），ENV=dev 时走 127.0.0.1:2544"""
    import os
    from tools.DbScript import DatabaseManager
    if os.getenv("ENV") == "dev":
        return DatabaseManager(db_name="claude_agent", db_host="127.0.0.1", db_port="2544")
    return DatabaseManager(db_name="claude_agent")


def _query_invite_fake(granularity: str, excluded: list = None) -> tuple[int, dict]:
    """查询邀请返利的假收入（quota 单位）

    Returns: (total_fake_quota, {bucket: fake_quota})
    失败返回 (0, {})，不影响主统计。
    """
    total = 0
    buckets: dict[str, float] = {}
    db = _get_agent_db()
    try:
        db.connect()
        if not db.conn:
            return 0, {}
        with db.conn.cursor() as cur:
            where = ""
            params = []
            if excluded:
                placeholders = ",".join(["%s"] * len(excluded))
                where = f" WHERE inviter_email NOT IN ({placeholders})"
                params = list(excluded)
            cur.execute(f"SELECT COALESCE(SUM(reward_quota),0) FROM invite_rewards{where}", params)
            row = cur.fetchone()
            total = int(row[0] or 0) if row else 0
            if granularity in ("month", "week"):
                if granularity == "month":
                    expr = "to_char(date_trunc('month', created_at), 'YYYY-MM')"
                else:
                    expr = "to_char(date_trunc('week', created_at), 'YYYY-MM-DD')"
                cur.execute(f"SELECT {expr}, COALESCE(SUM(reward_quota),0) FROM invite_rewards{where} GROUP BY 1 ORDER BY 1", params)
                for bk, quota in cur.fetchall():
                    buckets[str(bk)] = float(int(quota or 0))
    except Exception as e:
        logger.warning(f"[usage-summary] 邀请假收入查询失败: {e}")
        try:
            if db.conn:
                db.conn.rollback()
        except Exception:
            pass
        return 0, {}
    finally:
        try:
            db.disconnect()
        except Exception:
            pass
    return total, buckets


def _load_excluded_emails() -> list:
    """读取排除表（data/excluded_emails.json），返回小写邮箱列表；缺失/损坏 → []"""
    try:
        if EXCLUDED_FILE.exists():
            data = json.loads(EXCLUDED_FILE.read_text(encoding="utf-8"))
            emails = data.get("emails") or []
            return [str(e).strip().lower() for e in emails if str(e).strip()]
    except Exception as e:
        logger.error(f"[usage-summary] 排除表读取失败: {e}")
    return []


def _query_total(db, sql: str, params: tuple = ()) -> int:
    """执行单值聚合查询，返回 int（失败 0，不抛）"""
    rows = db.execute_query(sql, params)
    if rows and rows[0] and rows[0][0] is not None:
        return int(rows[0][0])
    return 0


def _query_buckets(db, sql: str, params: tuple = ()) -> dict:
    """执行 bucket 聚合查询，返回 {bucket_key: quota}"""
    rows = db.execute_query(sql, params) or []
    return {str(r[0]): int(r[1]) for r in rows}


def _sale_groups() -> list[str]:
    """当前销售分组 key 列表（UserUsableGroups 除 default）

    读不到/为空时返回 []，调用方应给出 0 值而不是猜一个分组名。
    """
    from services.TokenGroups import list_sale_groups

    try:
        return [g["key"] for g in list_sale_groups()]
    except Exception as e:
        logger.error(f"[usage-summary] 读取销售分组失败: {e}")
        return []


def _api_stats(db, granularity: str) -> dict:
    """api 套餐：充值 = Σ(remain_quota+used_quota) tokens；消耗 = Σ used_quota tokens

    充值与消耗同源 tokens 表（口径对称，消耗 ≤ 充值，不受日志清理影响）。
    api 无累加充值（一次充值一个 token），created_time 即入账时间，
    分桶按 tokens.created_time（int64 秒）。

    分组口径（2026-12）：从 `group='api'` 改为「销售分组集合」—— new-api 侧把
    api 分组拆成 `openrouter 原价` / `中转低价`，单串硬编码会让统计直接归零。

    已售出口径（D-074，2026-12-06）：只算 `used_quota > 0` 的 key。批量建出来
    还没卖掉的库存 key（`used_quota = 0`）不计入充值，否则 api 行把「仓库里的货」
    当收入（实测占 api 面值 88%）。库存明细走 ApiKeyPresaleStats（后台 api 统计 tab）。
    """
    groups = _sale_groups()
    if not groups:
        logger.error("[usage-summary] 无销售分组，api 行按 0 输出")
        return {
            "total_recharged": 0,
            "total_consumed": 0,
            "recharged_buckets": {},
            "consumed_buckets": {},
            "groups": [],
        }

    # D-074：只统计「已售出」的 key（used_quota > 0）；批量预建未卖出的库存
    # key 不算充值（实测占 api 面值 88%），库存统计走 ApiKeyPresaleStats。
    where = '"group" = ANY(%s) AND deleted_at IS NULL AND used_quota > 0'
    params = (groups,)

    total_recharged = _query_total(
        db,
        "SELECT COALESCE(SUM(remain_quota + used_quota), 0) FROM tokens "
        f"WHERE {where}",
        params,
    )
    total_consumed = _query_total(
        db,
        f"SELECT COALESCE(SUM(used_quota), 0) FROM tokens WHERE {where}",
        params,
    )

    bucket_expr = None
    if granularity == "month":
        bucket_expr = "to_char(date_trunc('month', to_timestamp(created_time)), 'YYYY-MM')"
    elif granularity == "week":
        bucket_expr = (
            "to_char(date_trunc('week', to_timestamp(created_time)), 'YYYY-MM-DD')"
        )
    recharged_buckets = {}
    consumed_buckets = {}
    if bucket_expr:
        recharged_buckets = _query_buckets(
            db,
            f"SELECT {bucket_expr}, "
            f"COALESCE(SUM(remain_quota + used_quota), 0) FROM tokens "
            f"WHERE {where} GROUP BY 1 ORDER BY 1",
            params,
        )
        consumed_buckets = _query_buckets(
            db,
            f"SELECT {bucket_expr}, "
            f"COALESCE(SUM(used_quota), 0) FROM tokens "
            f"WHERE {where} GROUP BY 1 ORDER BY 1",
            params,
        )

    logger.info(
        f"[usage-summary] api 已售出口径 groups={groups} "
        f"recharged_quota={total_recharged} consumed_quota={total_consumed}"
    )
    return {
        "total_recharged": total_recharged,
        "total_consumed": total_consumed,
        "recharged_buckets": {k: float(v) for k, v in recharged_buckets.items()},
        "consumed_buckets": {k: float(v) for k, v in consumed_buckets.items()},
        "groups": groups,
    }


def _cc_stats(db, excluded: list, granularity: str) -> dict:
    """claude code 套餐：充值/消耗统一走 server_b tokens 表（同源对称）

    server_b /billing/consumption 一个 SQL 同时出充值(Σ remain+used)与
    消耗(Σ used)，分桶按 token created_time，与 api 套餐同口径，
    单桶消耗恒 ≤ 充值。排除表透传剔除。
    """
    total_recharged = 0
    total_consumed = 0
    recharged_buckets = {}
    consumed_buckets = {}
    try:
        import requests
        url = _server_b_url() + "/billing/consumption"
        params = {"granularity": granularity or "total", "start_ts": 0, "end_ts": 0}
        if excluded:
            params["exclude"] = ",".join(excluded)
        resp = requests.get(
            url, params=params, timeout=15, headers=_cf_access_headers()
        )
        resp.raise_for_status()
        data = resp.json()
        total_recharged = int(data.get("total_recharged") or 0)
        total_consumed = int(data.get("total_consumed") or 0)
        for b in data.get("buckets") or []:
            bk = str(b.get("bucket"))
            recharged_buckets[bk] = float(b.get("recharged") or 0)
            consumed_buckets[bk] = float(b.get("consumed") or 0)
    except Exception as e:
        logger.error(f"[usage-summary] server_b /billing/consumption 失败: {e}")

    return {
        "total_recharged": total_recharged,
        "total_consumed": total_consumed,
        "recharged_buckets": recharged_buckets,
        "consumed_buckets": consumed_buckets,
    }


def _activation_code_recharged_buckets(db, granularity: str, rate: float | None = None,
                                       excluded: list | None = None) -> dict:
    """激活码核销金额分桶（人民币），返回 {bucket: {"total": rmb, "by_plan": {plan: rmb}}}

    D-121：GROUP BY 增加 plan_level，桶内按产品（claude code / api）拆分。
    `total` 仍按「桶内 quota 合计 → 折算 → 四舍五入整元」计算，与拆分前的单值
    完全相同（值不变，前端旧列零影响）；`by_plan` 各产品单独折算，两者之和与
    `total` 可能有 ±1~2 元取整差（round(a)+round(b) ≠ round(a+b)），这是预期。

    数据源：A 端 `lobeai` 库的 activation_codes（D-111 起从 oneapi 解耦，独立连接直查）。
    口径：used_at 非空 = 已核销，面值 quota 换算人民币；分桶按 used_at。

    - quota 是「卖码当日汇率」折算并固化的额度（500000 quota = 1 USD），
      这里用本轮统一汇率折算，与余额展示口径一致（<1% 误差，见
      docs/archive/debug/quota-rounding-20260819.md）。
    - 排除表（data/excluded_emails.json）与本请求的充值口径保持一致：
      同一批内部/测试邮箱在 tokens 侧被剔除后，激活码侧也必须剔除，否则
      两列差额会凭空多出这部分金额（2026-11-25 实测差 ¥2,299）。
    - 取整：与 recharged 同风格，每桶按 quota 求和后折算并四舍五入到整元。
    - 查询失败返回 {}，不影响主统计。
    """
    if granularity == "month":
        bucket_expr = "to_char(date_trunc('month', used_at), 'YYYY-MM')"
    elif granularity == "week":
        bucket_expr = "to_char(date_trunc('week', used_at), 'YYYY-MM-DD')"
    else:
        return {}

    # D-074：只统计 claude code 码；同表还有 plan_level='image' 的图片站积分码
    # （quota = 积分数量），不排除会被当额度折算污染金额。
    # D-112：api 码（plan_level='api'）也计入（api 营收已改为激活码核销口径）；
    # 赠送码（is_gift）不计入营收分桶，只在赠送总额里体现。
    # D-121：plan_level 参与分组，桶内拆 claude code / api 两列（total 口径不变）。
    where = (
        "used_at IS NOT NULL AND plan_level IN ('claude code', 'api') "
        "AND is_gift = false"
    )
    params: list = []
    if excluded:
        placeholders = ",".join(["%s"] * len(excluded))
        where += f" AND lower(used_by) NOT IN ({placeholders})"
        params = list(excluded)

    try:
        rows = db.execute_query(
            f"SELECT {bucket_expr} AS bucket, plan_level, COALESCE(SUM(quota), 0) "
            f"FROM activation_codes WHERE {where} GROUP BY 1, 2 ORDER BY 1, 2",
            params or None,
        ) or []
    except Exception as e:
        logger.error(f"[usage-summary] 激活码核销分桶查询失败: {e}")
        # 失败后必须 rollback：否则同一连接后续查询全部报
        # "current transaction is aborted"（本地缺表时踩过）
        try:
            if db.conn:
                db.conn.rollback()
        except Exception:
            pass
        return {}

    # 桶内先各自累加 quota，再折算：total 用「合计 quota」折算（= 拆分前的值），
    # by_plan 用「该产品 quota」折算。顺序反过来（先折算再求和）会让 total 与旧值
    # 产生取整漂移，破坏与历史分桶的可比性。
    quota_total: dict[str, int] = {}
    quota_by_plan: dict[str, dict[str, int]] = {}
    for bk, plan_level, quota in rows:
        bk = str(bk)
        plan = str(plan_level)
        q = int(quota or 0)
        quota_total[bk] = quota_total.get(bk, 0) + q
        per = quota_by_plan.setdefault(bk, {})
        per[plan] = per.get(plan, 0) + q

    buckets = {
        bk: {
            "total": int(round(_quota_to_rmb(total, rate))),
            "by_plan": {
                plan: int(round(_quota_to_rmb(q, rate)))
                for plan, q in quota_by_plan.get(bk, {}).items()
            },
        }
        for bk, total in quota_total.items()
    }
    logger.info(
        f"[usage-summary] 激活码核销分桶 granularity={granularity} "
        f"buckets={len(buckets)} rmb={sum(v['total'] for v in buckets.values())} "
        f"cc={sum(v['by_plan'].get(CLAUDE_CODE, 0) for v in buckets.values())} "
        f"api={sum(v['by_plan'].get(API, 0) for v in buckets.values())}"
    )
    return buckets


def _activation_code_totals(db, excluded: list, rate: float | None = None) -> dict:
    """激活码已核销面额按 plan_level × is_gift 拆分（人民币，整元）

    D-112 口径：
      - 售卖码（is_gift=false） → 计入对应套餐的「累计充值」
      - 赠送码（is_gift=true）  → 单列「赠送总额（不计营收）」，不进合计
      - plan_level='image' 的图片站积分码不参与（已下线，quota 是积分不是额度）

    Returns:
        {
          "sale_by_plan": {"claude code": rmb, "api": rmb},
          "gift_by_plan": {"claude code": rmb, "api": rmb},
          "sale_total": rmb, "gift_total": rmb, "all_total": rmb,
        }
    失败返回全 0，不影响主统计。
    """
    empty = {
        "sale_by_plan": {},
        "gift_by_plan": {},
        "sale_total": 0,
        "gift_total": 0,
        "all_total": 0,
    }
    where = "used_at IS NOT NULL AND plan_level IN ('claude code', 'api')"
    params: list = []
    if excluded:
        placeholders = ",".join(["%s"] * len(excluded))
        where += f" AND lower(used_by) NOT IN ({placeholders})"
        params = list(excluded)
    try:
        rows = db.execute_query(
            f"SELECT plan_level, is_gift, COALESCE(SUM(quota), 0) "
            f"FROM activation_codes WHERE {where} GROUP BY 1, 2",
            params or None,
        ) or []
    except Exception as e:
        logger.error(f"[usage-summary] 激活码总额查询失败: {e}")
        try:
            if db.conn:
                db.conn.rollback()
        except Exception:
            pass
        return empty

    sale_quota: dict[str, int] = {}
    gift_quota: dict[str, int] = {}
    for plan_level, is_gift, quota in rows:
        target = gift_quota if is_gift else sale_quota
        key = str(plan_level)
        target[key] = target.get(key, 0) + int(quota or 0)

    def _rmb_map(m):
        return {k: int(round(_quota_to_rmb(v, rate))) for k, v in m.items()}

    sale_by_plan = _rmb_map(sale_quota)
    gift_by_plan = _rmb_map(gift_quota)
    sale_total = sum(sale_by_plan.values())
    gift_total = sum(gift_by_plan.values())
    logger.info(
        f"[usage-summary] 激活码面额 sale={sale_total}({sale_by_plan}) "
        f"gift={gift_total}({gift_by_plan})"
    )
    return {
        "sale_by_plan": sale_by_plan,
        "gift_by_plan": gift_by_plan,
        "sale_total": sale_total,
        "gift_total": gift_total,
        "all_total": sale_total + gift_total,
    }


def get_usage_summary(granularity: str = "") -> dict:
    """平台套餐用量汇总入口（/api/admin/usage-summary 调用）

    granularity: '' | 'month' | 'week'；'' 只返回累计。
    """
    granularity = (granularity or "").strip().lower()
    if granularity not in ("", "month", "week"):
        granularity = ""

    excluded = _load_excluded_emails()

    # 单次请求统一汇率，保证分桶与汇总口径一致
    rate = None
    try:
        rate, _ = get_usd_cny_rate()
    except Exception as e:
        logger.warning(f"[usage-summary] 汇率读取失败，使用兜底: {e}")

    # D-111：迁移后激活码表在 lobeai 库，与 tokens（oneapi）不同库，必须两条连接。
    # 一条连接跑跨库 SQL 会直接 relation does not exist，且失败会被下面的
    # try/except 当成「查询失败返回 0」吞掉，统计静默归零（所以显式分开）。
    db = NewApiDatabaseManager()
    db.connect()
    ac_db = ActivationDatabaseManager()
    ac_db.connect()
    try:
        # D-112：api 与 claude code 口径对齐，都按激活码核销额算充值；
        # api 的消耗分桶也需要（合并后「消耗」不再分产品形态），所以传 granularity。
        api = _api_stats(db, granularity)
        cc = _cc_stats(db, excluded, granularity)
        ac_buckets = _activation_code_recharged_buckets(ac_db, granularity, rate, excluded)
        ac = _activation_code_totals(ac_db, excluded, rate)
    except Exception as e:
        logger.error(f"[usage-summary] 查询失败: {e}")
        raise
    finally:
        db.disconnect()
        ac_db.disconnect()

    # 剔除邀请返利假收入（仅 claude code，quota 原值扣除）
    try:
        fake_total, fake_buckets = _query_invite_fake(granularity, excluded)
        if fake_total:
            cc["total_recharged"] = max(0, int(cc.get("total_recharged") or 0) - int(fake_total))
            # 分桶同样扣除，避免 month/week 维度仍含假收入
            if fake_buckets:
                for bk, fq in fake_buckets.items():
                    cur = float(cc.get("recharged_buckets", {}).get(bk) or 0)
                    cc["recharged_buckets"][bk] = max(0.0, cur - float(fq))
                    # 若该桶原本无充值但有假收入（极少，跨时区/延迟），仍置 0，不产生负桶
                # 对未出现在 fake_buckets 的桶不处理
            logger.info(f"[usage-summary] 已剔除邀请假收入 total_quota={fake_total} buckets={len(fake_buckets)}")
    except Exception as e:
        logger.warning(f"[usage-summary] 剔除邀请假收入失败（忽略）: {e}")

    # 取整规则：充值取整到整元后求和；消耗保留 2 位小数
    #
    # D-112（2026-12-13）口径变更：
    #   1. api 与 claude code 都按「激活码核销额」算充值（api 不再用 token 面值口径），
    #      两者都计入 summary 合计；
    #   2. 赠送码（is_gift）不计营收，单列一行；它确实进了用户额度，
    #      所以「其他来源」反算时必须把它从 tokens 口径里减掉，否则赠送会被
    #      当成「其他来源」凭空抬高合计（summary 合计 = tokens 口径 − 赠送额）。
    api_consumed_rmb = _quota_to_rmb(api["total_consumed"], rate)
    api_tokens_rmb = round(_quota_to_rmb(api["total_recharged"], rate))
    api_sale_rmb = ac["sale_by_plan"].get(API, 0)
    api_gift_rmb = ac["gift_by_plan"].get(API, 0)
    cc_consumed_rmb = _quota_to_rmb(cc["total_consumed"], rate)
    # tokens 口径全量（扣邀请返利/排除表后）——用于反算「其他来源」
    cc_tokens_rmb = round(_quota_to_rmb(cc["total_recharged"], rate))
    cc_sale_rmb = ac["sale_by_plan"].get(CLAUDE_CODE, 0)
    cc_gift_rmb = ac["gift_by_plan"].get(CLAUDE_CODE, 0)
    # 其他来源（历史直充/邀请返利/扣减）= tokens 口径 − 该产品激活码全部（含赠送）
    api_other_rmb = api_tokens_rmb - api_sale_rmb - api_gift_rmb
    cc_other_rmb = cc_tokens_rmb - cc_sale_rmb - cc_gift_rmb

    api_row = {
        "type": API,
        "total_recharged": api_sale_rmb,
        "total_consumed": api_consumed_rmb,
        # 本次统计覆盖的销售分组（2026-12 起可能不止一个，后台展示/排障用）
        "groups": api.get("groups", []),
    }

    # by_plan（D-112）：api / claude code / 赠送总额 / 其他来源，四行相加 =
    # summary 合计 + 赠送（赠送行标「不计营收」，前端置灰）
    by_plan = [
        api_row,
        {
            "type": CLAUDE_CODE,
            "total_recharged": cc_sale_rmb,
            "total_consumed": cc_consumed_rmb,
        },
        {
            "type": GIFT_SOURCE,
            "total_recharged": ac["gift_total"],
            "total_consumed": 0.0,
        },
        {
            "type": OTHER_SOURCE,
            "total_recharged": api_other_rmb + cc_other_rmb,
            "total_consumed": 0.0,
        },
    ]

    result = {
        "currency": "CNY",
        "summary": {
            # 合计 = 售卖激活码（api + claude code）+ 其他来源
            # = tokens 口径合计 − 赠送额；与分桶之和差一个「其他来源」（不分期）
            "total_recharged": round(ac["sale_total"] + api_other_rmb + cc_other_rmb),
            # D-112：消耗不再分产品形态，api + claude code 相加
            "total_consumed": round(cc_consumed_rmb + api_consumed_rmb, 2),
            # 赠送总额单独给（不计入上面的合计）
            "gift_recharged": ac["gift_total"],
        },
        "by_plan": by_plan,
    }

    # 合并分桶（D-036）：充值只按激活码核销时间 used_at（唯一有确切入账时间的来源）；
    # 消耗按 token 创建时间（≈ 用户首次激活/注册，实测与注册周仅 10/594 个不同、
    # 影响 0.95% 消耗额；B 端 logs 已清理，无法回溯真实消耗时间）。
    if granularity in ("month", "week"):
        merged = {}
        for bk, v in ac_buckets.items():
            m = merged.setdefault(bk, {"recharged": 0, "consumed": 0.0})
            rmb = int(v.get("total") or 0)
            m["recharged"] = rmb
            m["recharged_by_activation_code"] = rmb
            # D-121：桶内按产品拆分（只含售卖码核销，与 recharged 同口径同汇率）
            by_plan_ac = v.get("by_plan") or {}
            m["recharged_cc"] = int(by_plan_ac.get(CLAUDE_CODE, 0))
            m["recharged_api"] = int(by_plan_ac.get(API, 0))
        for bk, quota in cc["consumed_buckets"].items():
            m = merged.setdefault(bk, {"recharged": 0, "consumed": 0.0})
            m["consumed"] += _quota_to_rmb(quota, rate)
        # D-112：消耗合并产品形态 —— api 侧消耗也进同一列
        for bk, quota in (api.get("consumed_buckets") or {}).items():
            m = merged.setdefault(bk, {"recharged": 0, "consumed": 0.0})
            m["consumed"] += _quota_to_rmb(quota, rate)

        key = "by_month" if granularity == "month" else "by_week"
        result[key] = [
            {
                "bucket": bk,
                "recharged": v["recharged"],
                "consumed": round(v["consumed"], 2),
                "recharged_by_activation_code": int(
                    v.get("recharged_by_activation_code") or 0
                ),
                # D-121：分产品充值列（claude code / api 激活码核销额）
                "recharged_claude_code": int(v.get("recharged_cc") or 0),
                "recharged_api": int(v.get("recharged_api") or 0),
            }
            for bk, v in sorted(merged.items())
        ]

    logger.info(
        f"[usage-summary] ok granularity={granularity or '(total)'} "
        f"excluded={len(excluded)} "
        f"recharged={result['summary']['total_recharged']} "
        f"consumed={result['summary']['total_consumed']}"
    )
    return result
