"""公告管理（home-admin「公告设置」多条 CRUD）—— 决策 D-087

真源：A 端 new-api `console_setting.announcements`（JSON 数组字符串），
写入走 `PUT /api/option/`（RootAuth，复用 SharedAdminSession 的管理员会话）。

为什么在 lobeai：
  home-admin 的后端本来就只有 lobeai；它已持有 new-api 管理员会话，
  读写 options 是既有能力（建用户/建 key 同一条链路）。
  用户侧的「读 + 已读」在 claude_agent（哪里能验用户身份就在哪里读）。

校验与 new-api 侧 `setting/console_setting/validation.go::validateAnnouncements`
保持一致（最多 100 条 / content 必填 / publishDate 必填且 RFC3339 / type 白名单），
避免"前端存进去了、回到 new-api 页面保存时才报错"。
"""
import json
import logging
from datetime import datetime

logger = logging.getLogger("lobeai.announcements")

ANNOUNCEMENTS_KEY = "console_setting.announcements"
ENABLED_KEY = "console_setting.announcements_enabled"
MAX_ITEMS = 100
MAX_CONTENT_CHARS = 500   # 与 new-api validation.go 一致
MAX_EXTRA_CHARS = 100
VALID_TYPES = ("default", "ongoing", "success", "warning", "error")


class AnnouncementValidationError(ValueError):
    """请求内容不合法（返回给前端 400）"""


def _get_options_map(client) -> dict:
    resp = client.session.get(f"{client.base_url}/api/option/", timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"读取 new-api 配置失败: {data.get('message', '未知错误')}")
    rows = data.get("data") or []
    return {row.get("key"): row.get("value") for row in rows if isinstance(row, dict)}


def _put_option(client, key: str, value: str) -> None:
    resp = client.session.put(
        f"{client.base_url}/api/option/",
        json={"key": key, "value": value},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"写入 new-api 配置失败: {data.get('message', '未知错误')}")


def _parse_items(raw: str) -> list:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("announcements 不是合法 JSON，按空列表处理")
        return []
    return parsed if isinstance(parsed, list) else []


def _normalize_item(item) -> dict:
    """单条公告 → 只保留 new-api 认识的字段（id/content/publishDate/type/extra）"""
    if not isinstance(item, dict):
        raise AnnouncementValidationError("公告条目必须是对象")
    content = str(item.get("content") or "")
    if not content.strip():
        raise AnnouncementValidationError("公告正文不能为空")
    # 与 new-api validateAnnouncements 同口径（超出会被 new-api 拒绝，提前拦更友好）
    if len(content) > MAX_CONTENT_CHARS:
        raise AnnouncementValidationError(f"公告正文不能超过 {MAX_CONTENT_CHARS} 字")
    publish_date = str(item.get("publishDate") or "")
    if not publish_date:
        raise AnnouncementValidationError("发布时间不能为空")
    try:
        # new-api 用 time.RFC3339 校验；Python 侧先归一成 UTC 带 Z 的写法
        dt = datetime.fromisoformat(publish_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("naive datetime")
        publish_date = dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, ValueError) as e:
        raise AnnouncementValidationError(f"发布时间格式不合法（需 RFC3339）: {e}") from e
    extra = str(item.get("extra") or "")
    if len(extra) > MAX_EXTRA_CHARS:
        raise AnnouncementValidationError(f"补充说明不能超过 {MAX_EXTRA_CHARS} 字")
    ann_type = str(item.get("type") or "default")
    if ann_type not in VALID_TYPES:
        raise AnnouncementValidationError(f"公告类型不合法: {ann_type}")
    try:
        ann_id = int(item.get("id") or 0)
    except (TypeError, ValueError):
        raise AnnouncementValidationError("公告 id 必须是整数")
    return {
        "id": ann_id,
        "content": content,
        "publishDate": publish_date,
        "type": ann_type,
        "extra": extra,
    }


def _normalize_items(items) -> list:
    if not isinstance(items, list):
        raise AnnouncementValidationError("items 必须是数组")
    if len(items) > MAX_ITEMS:
        raise AnnouncementValidationError(f"公告不能超过 {MAX_ITEMS} 条")
    normalized = [_normalize_item(i) for i in items]
    # id 去重（new-api 后台自己也是按 id 编辑/删除）；缺 id 的补成 max+1
    seen = set()
    next_id = max([i["id"] for i in normalized] or [0]) + 1
    for item in normalized:
        if not item["id"] or item["id"] in seen:
            item["id"] = next_id
            next_id += 1
        seen.add(item["id"])
    # 与 new-api 展示顺序一致：按发布时间倒序
    normalized.sort(key=lambda i: i["publishDate"], reverse=True)
    return normalized


def get_announcements(client) -> dict:
    """返回 {enabled, items}（原样透出，不改写运营填写的内容）"""
    options = _get_options_map(client)
    items = _parse_items(options.get(ANNOUNCEMENTS_KEY, ""))
    enabled_raw = str(options.get(ENABLED_KEY, "true")).strip().lower()
    return {"enabled": enabled_raw not in ("false", "0", ""), "items": items}


def save_announcements(client, items, enabled=None) -> dict:
    """整体覆盖写入（多条 CRUD 语义：前端标题栏「保存全部」即调用本函数）。

    注意：先写 announcements、再写 enabled —— 顺序反了会出现
    「开关已开但列表还是旧的」的中间态（缓存/重试窗口内可见）。
    """
    normalized = _normalize_items(items)
    _put_option(client, ANNOUNCEMENTS_KEY, json.dumps(normalized, ensure_ascii=False))
    if enabled is not None:
        _put_option(client, ENABLED_KEY, "true" if enabled else "false")
    logger.info(
        f"[announcements] saved items={len(normalized)} enabled={enabled} "
        f"ids={[i['id'] for i in normalized][:20]}"
    )
    return {"enabled": enabled, "items": normalized}
