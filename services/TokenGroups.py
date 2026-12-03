"""A 端 new-api 分组（销售分组）读取 —— 唯一真源。

背景（2026-12 起）
------------------
历史上管理后台建 key 时选的是「套餐」（`lobeai/data/api.json` 的 chat/image key），
后端再把套餐硬编码映射成 `group="api"`。2026-12 new-api 侧把 `api` 分组拆成
`openrouter 原价` / `中转低价` 两个真分组后，「套餐」这层概念失去意义 ——
分组就是分组：建 key 时选哪个分组，key 的能力与倍率就由该分组决定
（渠道挂在分组上：`#9 OpenRouter → openrouter 原价`、`#34 code28.ccwu.cc → 中转低价`）。

因此本模块直接从 A 端 oneapi 库读 `options.UserUsableGroups`（new-api 面板里
「用户可用分组」的真源），剔除 `default`（普通用户分组，不对外售卖）后即为
可售卖分组列表。新增分组只需在 new-api 面板加，**本仓不改代码**。

token 命名为什么要 slug
-----------------------
分组名是中文/带空格（`openrouter 原价`、`中转低价`），而 token 名会进
`batch-<slug>-<ts>-<i>` 并出现在日志、后台列表、客户交付文案里。中文名直接拼进去
既难看又不好 grep，所以走 `SLUG_MAP` 显式映射（新增中文分组记得在这里加一条），
映射不到时退化成 ASCII 化结果，再兜底 `group`。
"""
from __future__ import annotations

import json
import re

from tools.DbScript import NewApiDatabaseManager
from tools.LoggerManager import LoggerManager

logger = LoggerManager(log_file="token_groups.log")

# 不对外售卖的分组（普通用户分组）
EXCLUDED_GROUPS = {"default"}

# 中文/带空格分组名 → token 名 slug（新增分组若含非 ASCII 字符，在这里补一条）
SLUG_MAP = {
    "openrouter 原价": "openrouter-orig",
    "中转低价": "relay-low",
}


def slug_for_group(group: str) -> str:
    """分组名 → ASCII slug（用于 token 命名），必返回非空字符串。"""
    slug = SLUG_MAP.get(group)
    if not slug:
        slug = re.sub(r"[^a-z0-9]+", "-", (group or "").lower()).strip("-")
    return slug or "group"


def _parse_json(raw, default):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else default
    except Exception:
        return default


def list_sale_groups() -> list[dict]:
    """返回可售卖分组：`[{key, label, ratio, slug}]`（按 key 排序）。

    读库失败或无分组时返回 `[]`（调用方负责降级/报错，不静默造分组）。
    """
    db = NewApiDatabaseManager()
    try:
        db.connect()
        if not db.conn:
            logger.error("[token-groups] A 端 oneapi 库连接失败")
            return []
        rows = db.execute_query(
            "SELECT key, value FROM options "
            "WHERE key IN ('UserUsableGroups', 'GroupRatio')"
        ) or []
    except Exception as e:
        logger.error(f"[token-groups] 读取分组失败: {e}")
        return []
    finally:
        try:
            db.disconnect()
        except Exception:
            pass

    opts = {str(r[0]): r[1] for r in rows}
    usable = _parse_json(opts.get("UserUsableGroups"), {})
    ratios = _parse_json(opts.get("GroupRatio"), {})

    groups: list[dict] = []
    for key in usable:
        if key in EXCLUDED_GROUPS:
            continue
        label = usable.get(key) or ""
        ratio = ratios.get(key)
        try:
            ratio = float(ratio) if ratio is not None else None
        except (TypeError, ValueError):
            ratio = None
        groups.append(
            {
                "key": key,
                "label": label if isinstance(label, str) else str(label),
                "ratio": ratio,
                "slug": slug_for_group(key),
            }
        )
    groups.sort(key=lambda g: g["key"])
    logger.info(
        "[token-groups] 销售分组: " + ", ".join(f"{g['key']}({g['slug']})" for g in groups)
    )
    return groups


def is_sale_group(group: str) -> bool:
    """分组是否在可售卖列表内。"""
    return any(g["key"] == group for g in list_sale_groups())
