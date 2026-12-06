"""MoviePilot 配置表单。Emby 账号和标签按当前选择即时更新。"""

import json
from collections.abc import Callable


def _section(title: str, *children: dict) -> dict:
    return {
        "component": "section",
        "props": {"aria-label": title, "class": "d-flex flex-column ga-5 border-t pt-4"},
        "content": [
            {"component": "h3", "props": {"class": "text-subtitle-1 font-weight-bold"}, "text": title},
            *children,
        ],
    }


def _field_row(*fields: dict) -> dict:
    # 插件弹窗可能比视口窄；按可用宽度切换列数，隐藏进度字段时自动收起空列。
    return {
        "component": "div",
        "props": {
            "class": "ga-5",
            "style": {
                "display": "grid",
                "gridTemplateColumns": "repeat(auto-fit, minmax(min(100%, 18rem), 1fr))",
                "alignItems": "start",
            },
        },
        "content": list(fields),
    }


def _setup_guide(title: str, *steps: str) -> dict:
    return {
        "component": "details",
        "props": {"class": "border rounded-lg px-3 text-break"},
        "content": [
            {
                "component": "summary",
                "props": {"class": "py-3 text-body-2 font-weight-medium", "style": {"cursor": "pointer"}},
                "text": title,
            },
            {
                "component": "ol",
                "props": {"class": "ps-5 pb-3 d-flex flex-column ga-2 text-body-2"},
                "content": [{"component": "li", "text": step} for step in steps],
            },
        ],
    }


def configuration_form(
    servers: list[str], accounts: dict, unavailable: list[str], legacy_servers: list[str],
    tag_for_user: Callable[[str], str],
) -> tuple[list[dict], dict]:
    # FormRender 在当前表单模型上求值；服务器名和用户名一律作为 JSON 数据嵌入。
    options = json.dumps(list(accounts.values()), ensure_ascii=False)
    user_items = (
        "{{ " + options + ".filter(item => Array.isArray(servers) && servers.includes(item.server)"
        " && (!item.savedOnly || (Array.isArray(target) && target.includes(item.value)))) }}"
    )
    server_change = """selected => {
        model.servers = Array.isArray(selected) ? selected : [];
        model.target = (Array.isArray(model.target) ? model.target : []).filter(value =>
            typeof value === 'string' && model.servers.includes(value.slice(0, value.lastIndexOf('|')))
        );
    }"""
    multiple = {"multiple": True, "chips": True, "closable-chips": True, "clearable": True, "mobile-layout": False}
    tag_fields = [
        {
            "component": "VTextField",
            "props": {
                "label": f"屏蔽标签 · {account['title']}",
                "model-value": tag_for_user(value.rpartition("|")[2]),
                "readonly": True,
                "hide-details": True,
                "mobile-layout": False,
                "v-show": f"Array.isArray(target) && target.includes({json.dumps(value, ensure_ascii=False)})",
            },
        }
        for value, account in accounts.items()
    ]
    switches = {
        "component": "VRow",
        "props": {
            "no-gutters": True,
            "style": {
                "display": "grid",
                "gridTemplateColumns": "repeat(2, minmax(0, 1fr))",
                "columnGap": "12px",
                "alignItems": "start",
            },
        },
        "content": [
            {"component": "VSwitch", "props": {
                "model": "enabled", "label": "启用影视防重播",
                "mobile-layout": False, "density": "comfortable", "hide-details": True,
            }},
            {"component": "VSwitch", "props": {
                "model": "notify", "label": "发送消息通知",
                "mobile-layout": False, "density": "comfortable",
                "hint": "屏蔽或恢复播放后通知。", "persistent-hint": True,
            }},
        ],
    }
    account_fields = _field_row(
        {
            "component": "VSelect",
            "props": {
                "model-value": "{{ servers }}",
                "onUpdate:modelValue": server_change,
                "label": "Emby 服务器（可多选）",
                "items": servers,
                **multiple,
            },
        },
        {
            "component": "VSelect",
            "props": {
                "model": "target",
                "label": "限制重播的账号（可多选）",
                "items": user_items,
                "disabled": "{{ !Array.isArray(servers) || !servers.length }}",
                "no-data-text": "所选服务器没有可用账号",
                **multiple,
            },
        },
    )
    scope = _section("适用账号", account_fields)
    if unavailable:
        scope["content"].append({
            "component": "VAlert",
            "props": {"type": "warning", "variant": "tonal", "density": "compact",
                      "style": {"overflowWrap": "anywhere"}},
            "text": "无法读取以下服务器的账号列表：" + "、".join(unavailable),
        })

    completion_fields = _field_row(
        {
            "component": "VSelect",
            "props": {
                "model": "completion_mode",
                "label": "播放完成条件",
                "mobile-layout": False,
                "items": [
                    {"title": "Emby 标记为已看", "value": "watched"},
                    {"title": "达到指定播放进度", "value": "progress"},
                ],
            },
        },
        {
            "component": "VTextField",
            "props": {
                "model": "progress_percent", "label": "最低播放进度（%）", "type": "number", "mobile-layout": False,
                "min": 1, "max": 100, "step": "any", "v-show": "completion_mode === 'progress'",
                "hint": "停止播放时检查进度。Emby 已标记为已看的条目按 100% 计算。", "persistent-hint": True,
            },
        },
    )
    limit_fields = _field_row(
        {
            "component": "VTextField",
            "props": {
                "model": "required_plays", "label": "允许播放次数", "type": "number", "mobile-layout": False,
                "min": 1, "step": 1, "hint": "每个账号单独计数。同一部电影或同一集达到播放完成条件，计 1 次。",
                "persistent-hint": True,
            },
        },
        {
            "component": "VTextField",
            "props": {
                "model": "delay_minutes",
                "label": "屏蔽延迟（分钟）",
                "type": "number", "mobile-layout": False,
                "min": 0,
                "step": "any",
                "hint": "用完允许次数后开始计时。填 0 立即屏蔽，延迟期间仍可播放。",
                "persistent-hint": True,
            },
        },
    )
    tag_guide = _setup_guide(
        "设置账号屏蔽标签",
        "用管理员账号进入对应 Emby 服务器的「控制台 → 用户 → 对应账号 → 家长控制」。",
        "在「标签限制模式」选择「屏蔽带有这些标签的项目」，复制下方该账号的完整标签，添加后保存。",
        "如果列表中找不到标签，可先在该账号已看完的电影或单集的「编辑元数据 → 标签」中添加。",
    )
    tag_guide["props"]["v-show"] = "Array.isArray(target) && target.length > 0"
    webhook_guide = _setup_guide(
        "配置 Emby 播放通知（Webhook）",
        "在 Emby 通知中启用「播放停止」，勾选对应的账号、电影库和剧集库。",
        "如需在手动标记已看时计数，再勾选「项目标记为已看」（item.markplayed）。",
        "选择含 data 字段的表单（multipart/form-data）。将下方路径加在 MoviePilot 后端地址后，"
        "并填入 MoviePilot API 令牌和对应的媒体服务器名称。",
    )
    webhook_guide["content"].append({
        "component": "code", "props": {"class": "d-block mb-3 pa-2 bg-surface-variant rounded text-body-2"},
        "text": "/api/v1/webhook/?token=API_TOKEN&source=媒体服务器名",
    })
    fields = [
        switches,
        scope,
        _section("播放规则", completion_fields, limit_fields),
        _section("Emby 端设置", tag_guide, webhook_guide, *tag_fields),
    ]
    return [{"component": "VForm", "props": {"class": "d-flex flex-column ga-5"}, "content": fields}], {
        "enabled": False, "servers": legacy_servers, "target": [], "delay_minutes": 0, "notify": False,
        "completion_mode": "watched", "progress_percent": 90, "required_plays": 1,
    }
