# 多RSS自定义订阅

**本插件仅供个人使用，不建议安装。**

为每个 RSS 分别设置刷新周期、关键词、下载器和保存目录。插件将匹配的条目直接提交给 qBittorrent 或 Transmission，并在详情页提供下载历史。

## 安装与更新

在 MoviePilot V3「插件 → 插件市场设置」中添加市场源 `https://github.com/htian89/MoviePilot-Plugins/`，保存并刷新市场。搜索 **多RSS自定义订阅**，选择 htian89 的版本并安装。首次安装默认关闭，需要先配置 RSS，再启用自动下载。

从本地版 `1.0.0` 迁移时，在该插件的来源选择中指定上述市场。市场版沿用插件 ID `CustomRssSubscribe`，可直接读取原有配置和历史数据库。

## 每个 RSS 独立配置

在“RSS配置”文本框填写 JSON 数组，可配置任意多条。下载器填写配置页显示的**已启用下载器名称**，区分同类下载器的多个实例。以下仅为示例，不会自动填入配置：

```json
[
  {
    "id": "tv",
    "name": "电视剧",
    "url": "https://example.org/tv/rss?passkey=替换为实际值",
    "enabled": true,
    "interval_minutes": 15,
    "whitelist": ["1080p", "2160p"],
    "blacklist": ["CAM", "抢先版"],
    "downloader": "qBittorrent实例名称",
    "save_path": "/downloads/tv",
    "tags": "rss,tv",
    "category": "tv",
    "proxy": false
  },
  {
    "id": "movies",
    "name": "电影",
    "url": "https://example.org/movies/rss",
    "enabled": true,
    "interval_minutes": 60,
    "whitelist": ["BluRay"],
    "blacklist": [],
    "downloader": "Transmission实例名称",
    "save_path": "/downloads/movies",
    "tags": "rss",
    "category": "",
    "proxy": false
  }
]
```

| 字段 | 说明 |
| --- | --- |
| `id` | 可选的稳定订阅标识，不能重复；省略时从 RSS URL 派生。历史筛选使用它。 |
| `name` | 订阅名称，供历史和任务展示。 |
| `url` | RSS 的 HTTP/HTTPS 链接，保留签名和 passkey。 |
| `enabled` | 该 RSS 的开关；还须启用插件总开关。 |
| `interval_minutes` | 独立刷新周期，整数分钟，默认 30，范围 1～525600。 |
| `whitelist` | 白名单关键词数组，或按行分隔的文本；为空时不限制。 |
| `blacklist` | 黑名单关键词数组，或按行分隔的文本；为空时不排除。 |
| `downloader` | 必填，MoviePilot 中已配置并启用的下载器实例名称。 |
| `save_path` | 必填，MoviePilot 侧的绝对下载目录，沿用系统的下载器路径映射。 |
| `tags` | qB 标签，可为逗号分隔文本或数组；Transmission 通过宿主模块传递标签。 |
| `category` | qB 分类名称，应先在 qB 中建立；Transmission 忽略此字段。 |
| `proxy` | 是否使用 MoviePilot 的代理获取 RSS 和种子，默认关闭。 |

匹配标题和去除 HTML 后的描述，忽略大小写，使用**字面关键词**，不是正则表达式。白名单任一词命中即可；黑名单任一词命中就排除，优先于白名单。多个 RSS 互不共用过滤或下载配置。无效 JSON 或字段会使该次配置不启动下载任务，并在表单显示错误。

启用后按各自周期刷新，首次刷新会处理 RSS 当前所有符合规则且未处理的条目。优先使用条目的 enclosure 下载链接，否则使用 link；支持 HTTP/HTTPS 种子和常见 BTIH 磁力链接。下载器目前支持 qBittorrent、Transmission。qB 新任务显式关闭**该任务**的自动种子管理，分别设置路径、标签、分类；不会修改下载器全局开关。下载器已有相同 hash 时不修改已有任务的路径、标签或分类。

## 去重与数据库

历史保存在插件数据目录的 `history.sqlite3` 中。默认容器路径为 `/config/plugins/CustomRssSubscribe/history.sqlite3`。

数据库启用 WAL 和完整同步，刷新任务在联系下载器之前先提交唯一链接占位。同一插件实例内所有 RSS 按完整下载链接全局去重，不按标题去重，不删除或重排带签名的查询参数。标题相同、链接不同的条目仍会分别处理；下载器已有相同 hash 时直接确认已有任务。

历史永久保存，不随插件热加载或 MoviePilot 重启清空。记录包括 RSS、标题、完整链接、下载器、配置路径、标签、分类、任务哈希、状态、时间和尝试次数。

| 状态 | 后续行为 |
| --- | --- |
| `success` 已下载 | 下载器确认任务已接受后记录；以后自动跳过。这里表示提交成功，不表示文件已经下载完成。 |
| `failed` 明确失败 | 下载前校验失败或服务端明确拒绝，下次刷新可以重试。 |
| `submitting` 处理中或中断 | 已持久化占位；重启后不盲目重复发送。 |
| `uncertain` 结果待确认 | 网络异常、确认超时或提交后数据库故障等，可能已经接受，禁止自动重发。 |

`submitting` 或 `uncertain` 需先核对下载器实际任务，再人工决定如何处理；本版没有自动删除去重记录的按钮。历史查询不修改记录，也不会重新触发下载。历史包含完整签名链接，只对管理员开放。

## 查询历史

在插件详情页查看历史表。在插件配置中设置历史关键词、状态、RSS id、页码和每页条数，保存后详情页按条件显示；搜索覆盖标题、完整链接和 RSS 名称。每页最多 200 条。

也可使用 MoviePilot 的管理员 JWT 或 `X-API-KEY` 请求头访问：

```text
GET /api/v1/plugin/CustomRssSubscribe/history?search=1080p&status=success&page=1&page_size=50
GET /api/v1/plugin/CustomRssSubscribe/history?feed_id=tv&page=2&page_size=25
POST /api/v1/plugin/CustomRssSubscribe/run?feed_id=tv
```

手动刷新同样要求总开关及该 RSS 已启用，不指定 `feed_id` 时刷新所有启用的 RSS。未认证用户不能查询历史或触发下载。API 凭据不要放到 URL 或公开日志中。
