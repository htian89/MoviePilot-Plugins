"""MoviePilot 配置表单。Emby 账号和标签按当前选择即时更新。"""

import json
from collections.abc import Callable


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
    multiple = {"multiple": True, "chips": True, "closable-chips": True, "clearable": True}
    tag_fields = [
        {
            "component": "VTextField",
            "props": {
                "label": f"屏蔽标签 · {account['title']}",
                "model-value": tag_for_user(value.rpartition("|")[2]),
                "readonly": True,
                "hide-details": True,
                "class": "my-2",
                "v-show": f"Array.isArray(target) && target.includes({json.dumps(value, ensure_ascii=False)})",
            },
        }
        for value, account in accounts.items()
    ]
    fields = [
        {"component": "VSwitch", "props": {"model": "enabled", "label": "启用影视防重播"}},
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
                "label": "要限制的 Emby 用户（可多选）",
                "items": user_items,
                "disabled": "{{ !Array.isArray(servers) || !servers.length }}",
                "no-data-text": "所选服务器没有可用用户",
                **multiple,
            },
        },
        {
            "component": "VAlert",
            "props": {
                "type": "info",
                "variant": "tonal",
                "title": "为所选用户配置 Emby 家长控制",
                "v-show": "Array.isArray(target) && target.length > 0",
            },
            "text": "用管理员账号打开下方对应的 Emby 服务器，进入「控制台 → 用户 → 对应账号 → 家长控制」。"
            "在「标签限制模式」选择「屏蔽带有这些标签的项目」，添加该账号下方的完整标签并保存。"
            "每个账号分别设置。如果标签列表里还没有这个标签，可先在该用户已看完的一部电影或一集的「编辑元数据 → 标签」中添加它。",
        },
        *tag_fields,
        {
            "component": "VSelect",
            "props": {
                "model": "completion_mode",
                "label": "观看完成条件",
                "items": [
                    {"title": "Emby 已看状态", "value": "watched"},
                    {"title": "播放进度达到指定百分比", "value": "progress"},
                ],
            },
        },
        {
            "component": "VTextField",
            "props": {
                "model": "progress_percent", "label": "完成进度（%）", "type": "number",
                "min": 1, "max": 100, "step": "any", "v-show": "completion_mode === 'progress'",
                "hint": "停止播放时判定，Emby 已标记为已看按 100% 计算。", "persistent-hint": True,
            },
        },
        {
            "component": "VTextField",
            "props": {
                "model": "required_plays", "label": "打标所需的完成次数", "type": "number",
                "min": 1, "step": 1, "hint": "每个账号分别累计每部电影、每一集的完成次数。",
                "persistent-hint": True,
            },
        },
        {
            "component": "VTextField",
            "props": {
                "model": "delay_minutes",
                "label": "延迟标记（分钟）",
                "type": "number",
                "min": 0,
                "step": "any",
                "hint": "达到所需完成次数后开始计时。0 表示立即标记，延迟期间可以重播。",
                "persistent-hint": True,
            },
        },
        {
            "component": "VSwitch",
            "props": {
                "model": "notify", "label": "发送消息通知",
                "hint": "打标成功或从记录中恢复播放成功时发送通知。", "persistent-hint": True,
            },
        },
        {
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "title": "Emby Webhook 通知设置"},
            "text": "在 Emby 通知中启用「播放停止」，如需识别手动标为已看，还需勾选「项目标记为已看」（item.markplayed）。"
            "选中要限制的电影库和剧集库，使用含 data 字段的表单，"
            "地址为 MoviePilot 后端 /api/v1/webhook/?token=API_TOKEN&source=媒体服务器名。",
        },
    ]
    if unavailable:
        fields.append(
            {
                "component": "VAlert",
                "props": {"type": "warning", "text": "无法读取这些服务器的用户列表：" + "、".join(unavailable)},
            }
        )
    return [{"component": "VForm", "content": fields}], {
        "enabled": False, "servers": legacy_servers, "target": [], "delay_minutes": 0, "notify": False,
        "completion_mode": "watched", "progress_percent": 90, "required_plays": 1,
    }
