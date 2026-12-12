"""站点文本配置（`data/text/<key>.json`）的读写与列表

真源不是库表，是 `lobeai/data/text/` 下的一堆 json 文件，结构：

```json
{"key": "fakaUrl", "label": "发卡网址", "content": "https://..."}
```

消费方（只读，且**不带鉴权**）：
- 门户 / 聊天站：`home-front/src/api/siteLinks.js` → `GET /api/text/{key}`
- 后台：本模块的 `list_texts()` → `GET /api/admin/text/list`

为什么单独一个文件：lobeai 是门户/注册/额度的唯一入口（AGENTS.md 红线），改动一律收在
新文件里，主程序只留几行调用。决策见 `deploy/decisions/decisions.md` D-120。

设计要点（不是风格，是踩过的坑）：

1. **`RESERVED_KEYS` 不进文本表**：`imageProfitMargin` / `transitMarkup` 存的是
   `{"margin": 0.2}`（数值配置，有百分数换算和 05:00 定时任务写 new-api GroupRatio 的联动），
   `colaChannelGroups` 是结构化表格，`profitMargin` 已随 D-104 下线（仅为挡住同名 key 与残留文件
   保留在名单里）。它们各自有专门页面，一旦被当纯文本覆盖，定时任务会解析失败 → 定价不更新。
   所以列表排除它们，`create_text()` 也拒绝用这些 key 新建。
2. **`label` 兼容老文件**：存量文件只有 `{key, content}`，没有 `label`。读的时候回落到
   `DEFAULT_LABELS`，再回落到 key 本身；写的时候**保留已有 label**（老页面
   `POST /api/admin/text` 不带 label，不能把它清空）。
3. **不做删除**：删文件会让 `GET /api/text/{key}` 返回「文本不存在」→ 门户按钮直接消失，
   半夜手滑就是线上事故。要下线请人工 `rm`。
4. 新增的 key **没有自动消费方**：前台读到它之前必须改前端代码，表里靠提示文案说明。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Optional

# `lobeai/data/text/`，与 lobeai_main.py 同级目录
TEXT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "text")

# key 只允许字母开头 + 字母数字下划线：既防路径穿越（../），也保证能当 URL 片段用
KEY_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")

# 老 key 的显示名兜底（文件里没有 label 时用）
DEFAULT_LABELS = {
    "fakaUrl": "发卡网址",
    "tbUrl": "淘宝链接",
    "xianyuUrl": "闲鱼链接",
}
# 已知的默认 key：即使文件还不存在（比如 xianyuUrl 从没保存过）也要在列表里露出来，
# 否则后台看不到「还有个没配的项」
DEFAULT_ORDER = ["fakaUrl", "tbUrl", "xianyuUrl"]

# 由专门页面/定时任务管理的 key，不进「文本配置」表，也不允许从这张表新建
RESERVED_KEYS = {
    # 2026-12-12：该配置项已从后台删除（D-104 openrouter 原价 改卖官网价，无消费者）。
    # 仍列在这里是为了：① 不让人用同名 key 建一个“文本配置”；② 藏掉 A 端可能残留的
    # data/text/profitMargin.json（否则它会以未命名行出现在配置管理表里）。
    "profitMargin": "已下线（D-104 openrouter 原价 改卖官网价），A 端 data/text/profitMargin.json 可删",
    "imageProfitMargin": "图片渠道期望利润率（数值配置，api渠道管理 → 图片渠道利润率）",
    "transitMarkup": "中转加价率（数值配置，api渠道管理 → 中转加价率）",
    "colaChannelGroups": "可乐渠道映射（结构化表格，api渠道管理 → 可乐渠道映射）",
}


def is_valid_key(key: str) -> bool:
    return bool(KEY_PATTERN.match(key or ""))


def _path(key: str) -> str:
    return os.path.join(TEXT_DIR, f"{key}.json")


def _read_file(key: str) -> Optional[dict]:
    path = _path(key)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        # 坏文件不该让整个列表接口 500：当作「存在但读不出内容」
        return None


def _content_as_text(raw) -> str:
    """content 可能是字符串，也可能是对象（历史写法），统一转成文本框里能看的样子"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return json.dumps(raw, ensure_ascii=False)
    except Exception:
        return str(raw)


def _updated_at(key: str) -> Optional[str]:
    path = _path(key)
    if not os.path.exists(path):
        return None
    try:
        ts = os.path.getmtime(path)
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except Exception:
        return None


def get_text(key: str) -> dict:
    """公开读（与 `GET /api/text/{key}` 同一口径，缺文件时 content 为空）"""
    data = _read_file(key) or {}
    return {
        "key": key,
        "label": data.get("label") or DEFAULT_LABELS.get(key) or key,
        "content": _content_as_text(data.get("content")),
        "updated_at": _updated_at(key),
    }


def list_texts() -> dict:
    """管理员列表：目录里的文本配置 ∪ DEFAULT_LABELS，排除 RESERVED_KEYS"""
    items: dict[str, dict] = {}

    if os.path.isdir(TEXT_DIR):
        for name in os.listdir(TEXT_DIR):
            if not name.endswith(".json"):
                continue
            key = name[: -len(".json")]
            # 下划线开头的是元数据/备份文件，不当作配置项
            if key.startswith("_") or key in RESERVED_KEYS:
                continue
            items[key] = get_text(key)

    # 已知但文件还不存在的 key 也要列出来（内容为空，等着配）
    for key, label in DEFAULT_LABELS.items():
        if key in RESERVED_KEYS or key in items:
            continue
        items[key] = {
            "key": key,
            "label": label,
            "content": "",
            "updated_at": None,
        }

    def sort_key(item: dict):
        key = item["key"]
        if key in DEFAULT_ORDER:
            return (0, DEFAULT_ORDER.index(key), "")
        return (1, 0, key.lower())

    return {
        "items": sorted(items.values(), key=sort_key),
        "reserved": [{"key": k, "hint": v} for k, v in RESERVED_KEYS.items()],
    }


def save_text(key: str, content: str, label: Optional[str] = None) -> dict:
    """整份覆盖写入（管理员）。label 为 None 时保留文件里已有的 label。"""
    if not is_valid_key(key):
        raise ValueError("key 只能包含字母、数字、下划线，且以字母开头")

    existing = _read_file(key) or {}
    final_label = (label or "").strip() or existing.get("label") or DEFAULT_LABELS.get(key) or key

    os.makedirs(TEXT_DIR, exist_ok=True)
    payload = {"key": key, "label": final_label, "content": content}
    tmp_path = _path(key) + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, _path(key))

    return {"key": key, "label": final_label, "updated_at": _updated_at(key)}


def create_text(key: str, content: str, label: Optional[str] = None) -> dict:
    """新建一个文本配置。已存在则报错（改名/覆盖走 save_text）。"""
    if not is_valid_key(key):
        raise ValueError("key 只能包含字母、数字、下划线，且以字母开头")
    if key in RESERVED_KEYS:
        raise ValueError(f"该 key 由专门页面管理：{RESERVED_KEYS[key]}")
    if os.path.exists(_path(key)):
        raise ValueError("该 key 已存在，请直接编辑")
    return save_text(key, content, label)
