"""MoviePilot 配置表单。Emby 账号和标签按当前选择即时更新。"""

import json
from collections.abc import Callable
from urllib.parse import urlencode, urlsplit, urlunsplit


def emby_web_app(config: dict) -> str:
    """生成浏览器可访问的 Web 入口，保留反代路径，剔除连接凭据。"""
    for key in ("play_host", "host"):
        address = config.get(key)
        if not isinstance(address, str):
            continue
        address = address.strip()
        if not address or "\\" in address:
            continue
        try:
            url = urlsplit(address if "://" in address else "http://" + address)
            host, port = url.hostname, url.port
        except ValueError:
            continue
        if url.scheme not in ("http", "https") or not host or any(c.isspace() for c in host):
            continue
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        path = url.path.rstrip("/")
        if not path.endswith("/web/index.html"):
            path += "/index.html" if path.endswith("/web") else "/web/index.html"
        return urlunsplit((url.scheme, authority, path, "", ""))
    return ""


# FormRender 将事件处理器作为 JavaScript 执行。复制状态只属于当前弹框。
_COPY_TAG = """async event => {
    const dialog = event.currentTarget.closest('[data-tag-row]').querySelector('dialog');
    const tag = dialog.querySelector('code');
    const status = document.createTextNode('正在复制屏蔽标签…');
    dialog.querySelector('[role="status"]').replaceChildren(status);
    dialog.showModal();
    try {
        await navigator.clipboard.writeText(tag.textContent);
    } catch {
        if (!dialog.open || !status.isConnected) return;
        // 局域网 HTTP 页面通常没有 Clipboard API，可直接复制弹框中选中的标签。
        const selection = window.getSelection();
        selection.selectAllChildren(tag);
        let copied = false;
        try { copied = document.execCommand('copy'); } catch {}
        if (!copied) {
            status.data = '请手动复制下方屏蔽标签';
            return;
        }
        selection.removeAllRanges();
    }
    status.data = '屏蔽标签已复制';
}"""


def _tag_row(account: dict, web_app: str, tag_for_user: Callable[[str], str]) -> dict:
    value = account["value"]
    uid = value.rpartition("|")[2]
    title = account["title"]
    tag = tag_for_user(uid)
    if web_app:
        params = {"userId": uid, "tab": "parentalcontrol"}
        if account.get("serverId"):
            params["serverId"] = account["serverId"]
        href = f"{web_app}#!/users/user?{urlencode(params)}"
        destination = {
            "component": "a", "props": {
                "href": href, "target": "_blank", "rel": "noopener noreferrer",
                "aria-label": f"打开家长控制页面（{title}，新标签页）",
                "class": "d-block rounded-lg px-3 py-2 text-primary text-decoration-none",
                "style": {"border": "1px solid currentColor", "outlineOffset": "2px"},
            },
            "content": [
                {"component": "span", "props": {"class": "d-block font-weight-bold"}, "text": "打开家长控制页面 ↗"},
                {"component": "span", "props": {
                    "class": "d-block mt-1 text-body-2 text-decoration-underline",
                    "style": {"textUnderlineOffset": "0.15em"},
                }, "text": href},
            ],
        }
    else:
        destination = {"component": "p", "text": "此服务器没有可用地址，请从 Emby 控制台进入该账号的家长控制。"}
    controls = {
        "component": "div", "props": {"class": "d-flex align-center ga-2"},
        "content": [
            {"component": "VTextField", "props": {
                "label": f"屏蔽标签 · {title}", "model-value": tag,
                "readonly": True, "hide-details": True, "mobile-layout": False, "style": {"minWidth": "0"},
            }},
            {"component": "VBtn", "text": "复制", "binding": {"action": "copyTag"}, "props": {
                "type": "button", "variant": "tonal", "color": "primary", "class": "flex-shrink-0",
                "aria-label": f"复制 {title} 的屏蔽标签", "aria-haspopup": "dialog", "onClick": _COPY_TAG,
            }},
        ],
    }
    dialog = {
        "component": "dialog", "props": {
            "aria-label": f"{title} 的屏蔽标签", "class": "bg-surface rounded-lg elevation-12 pa-5",
            "style": {"margin": "auto", "width": "min(28rem, calc(100% - 2rem))", "border": "0", "overflowWrap": "anywhere"},
            "onKeydown": "event => { if (event.key === 'Escape') event.stopPropagation(); }",
        },
        "content": [
            {"component": "h4", "props": {"role": "status", "class": "text-h6"}, "text": "正在复制屏蔽标签…"},
            {"component": "p", "props": {"class": "mt-2"}, "text": f"请将屏蔽标签添加到「{title}」的 Emby 家长控制页面。"},
            {"component": "code", "props": {"class": "d-block my-3", "style": {"userSelect": "all"}}, "text": tag},
            destination,
            {"component": "div", "props": {"class": "d-flex justify-end mt-4"}, "content": [
                {"component": "VBtn", "text": "关闭", "binding": {"action": "closeDialog"}, "props": {
                    "type": "button", "variant": "text", "onClick": "event => event.currentTarget.closest('dialog').close()",
                }},
            ]},
        ],
    }
    return {
        "component": "div", "binding": {"show": "account", "account": value}, "props": {
            "data-tag-row": "",
            "v-show": f"Array.isArray(target) && target.includes({json.dumps(value, ensure_ascii=False)})",
        },
        "content": [controls, dialog],
    }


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


_MULTIPLE = {"multiple": True, "chips": True, "closable-chips": True, "clearable": True, "mobile-layout": False}


def _account_rule_card(account: dict, libraries: list[dict] | None) -> dict:
    key = json.dumps(account["value"], ensure_ascii=False)
    rule = f"model.account_rules?.[{key}]"

    def value_of(field: str) -> str:
        fallback = "[]" if field == "libraries" else f"model.{field}"
        return f"({rule}?.{field} ?? {fallback})"

    def field(component: str, name: str, props: dict) -> dict:
        # 两种渲染器共享字段定义。FormRender 通过事件写入嵌套键，Vue 使用 binding 定位字段。
        new_value = "Array.isArray(value) ? value : []" if name == "libraries" else "value"
        binding = {"account": account["value"], "field": name}
        if name == "progress_percent":
            binding["show"] = "progress"
            props["v-show"] = f"{value_of('completion_mode')} === 'progress'"
        return {
            "component": component, "binding": binding,
            "props": {
                "mobile-layout": False, **props,
                "model-value": "{{ " + value_of(name) + " }}",
                "onUpdate:modelValue": (
                    f"value => {{ model.account_rules ??= {{}}; "
                    f"model.account_rules[{key}] = {{ ...{rule}, {name}: {new_value} }}; }}"
                ),
            },
        }

    library_hint = "留空表示此账号所在服务器的全部媒体库。"
    if libraries is None:
        library_hint = "暂时无法读取媒体库列表。已选媒体库可按 ID 移除。" + library_hint
    library_select = field("VSelect", "libraries", {
        "label": "适用媒体库", "items": libraries or [], **_MULTIPLE,
        "hint": library_hint, "persistent-hint": True, "no-data-text": "没有可选媒体库",
    })
    completion_fields = _field_row(
        field("VSelect", "completion_mode", {
            "label": "播放完成条件",
            "items": [
                {"title": "Emby 标记为已看", "value": "watched"},
                {"title": "达到指定播放进度", "value": "progress"},
            ],
        }),
        field("VTextField", "progress_percent", {
            "label": "最低播放进度（%）", "type": "number", "min": 1, "max": 100, "step": "any",
            "hint": "停止播放时检查进度。Emby 已标记为已看的条目按 100% 计算。", "persistent-hint": True,
        }),
    )
    limit_fields = _field_row(
        field("VTextField", "required_plays", {
            "label": "允许播放次数", "type": "number", "min": 1, "step": 1,
            "hint": "同一部电影或同一集达到播放完成条件，计 1 次。", "persistent-hint": True,
        }),
        field("VTextField", "delay_minutes", {
            "label": "屏蔽延迟（分钟）", "type": "number", "min": 0, "step": "any",
            "hint": "用完允许次数后开始计时。填 0 立即屏蔽，延迟期间仍可播放。", "persistent-hint": True,
        }),
    )
    return {
        "component": "fieldset", "binding": {"show": "account", "account": account["value"]},
        "props": {
            "class": "border rounded-lg px-3 pb-4",
            "v-show": f"Array.isArray(target) && target.includes({key})",
        },
        "content": [
            {"component": "legend", "props": {"class": "px-1 text-subtitle-2 text-break"}, "text": account["title"]},
            {"component": "div", "props": {"class": "d-flex flex-column ga-5 pt-3"},
             "content": [library_select, completion_fields, limit_fields]},
        ],
    }


def configuration_form(
    server_pages: dict[str, str], accounts: dict, unavailable: list[str], legacy_servers: list[str],
    tag_for_user: Callable[[str], str], *, libraries: dict[str, list[dict] | None] | None = None,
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
    tag_fields = [
        _tag_row(account, server_pages.get(account["server"], ""), tag_for_user)
        for account in accounts.values()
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
                "model": "enabled", "label": "启用插件",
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
            "component": "VSelect", "binding": {"field": "servers"},
            "props": {
                "model-value": "{{ servers }}",
                "onUpdate:modelValue": server_change,
                "label": "Emby 服务器（可多选）",
                "items": list(server_pages),
                **_MULTIPLE,
            },
        },
        {
            "component": "VSelect", "binding": {"field": "target", "options": list(accounts.values())},
            "props": {
                "model": "target",
                "label": "限制重播的账号（可多选）",
                "items": user_items,
                "disabled": "{{ !Array.isArray(servers) || !servers.length }}",
                "no-data-text": "所选服务器没有可用账号",
                **_MULTIPLE,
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

    tag_guide = _setup_guide(
        "设置账号屏蔽标签",
        "点击对应账号屏蔽标签右侧的「复制」，再点击弹框中的「打开家长控制页面」，使用 Emby 管理员账号登录。",
        "在「标签限制模式」选择「屏蔽带有这些标签的项目」，粘贴该账号的屏蔽标签并保存。",
        "如果列表中找不到标签，可先在该账号已看完的电影或单集的「编辑元数据 → 标签」中添加。",
    )
    tag_guide["binding"] = {"show": "targets"}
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
    empty_rules = {
        "component": "p", "binding": {"show": "noTargets"},
        "props": {"class": "text-body-2", "v-show": "!Array.isArray(target) || !target.length"},
        "text": "选择账号后，可分别设置播放规则和适用媒体库。",
    }
    library_options = libraries or {}
    rule_cards = [_account_rule_card(a, library_options.get(a["server"])) for a in accounts.values()]
    fields = [
        switches,
        scope,
        _section("播放规则", empty_rules, *rule_cards),
        _section("Emby 端设置", tag_guide, webhook_guide, *tag_fields),
    ]
    return [{"component": "VForm", "props": {"class": "d-flex flex-column ga-5"}, "content": fields}], {
        "enabled": False, "servers": legacy_servers, "target": [], "delay_minutes": 0, "notify": False,
        "completion_mode": "watched", "progress_percent": 90, "required_plays": 1, "account_rules": {},
    }
