# Emby 影视防重播

让一个指定的 Emby 普通用户每部电影、每集电视剧各看一次。用户停止播放后，插件向 Emby 查询该用户对这部电影或这一集的“已看”状态。确认已看后，插件给该条目追加用户专属标签，由 Emby 家长控制限制重播。中途退出且仍为未看时可以续播，其他用户可以照常观看。

## 安装和配置

1. 在 MoviePilot V3 的「插件 → 插件市场设置」中添加市场源 `https://github.com/htian89/MoviePilot-Plugins/`，刷新后搜索并安装 **Emby 影视防重播**。
2. 确认 MoviePilot 的「媒体服务器」里已启用要使用的 Emby 连接。该连接的 API 密钥需要能列出用户、读取用户播放状态和修改条目标签。
3. 打开插件配置，在下拉框选择要限制的账号。选项中会显示完整标签，例如 `MP-WatchOnce-abc123`。复制该标签，启用插件并保存。
4. 在 Emby 管理后台打开「用户 → 该用户 → 家长控制」，选中屏蔽指定标签的模式，添加刚才复制的标签并保存。若界面要求选择已有标签，可先由管理员给一集已看完的剧集添加这个标签。已有其他家长控制条件时，确认命中该标签的条目会被屏蔽。
5. 在 Emby Premiere 的「通知」里将**播放停止**事件发送到 MoviePilot 的 Webhook。回调应覆盖目标用户以及要限制的电影库和剧集库。从 1.0.x 升级时可沿用原用户和屏蔽标签；如果回调原先只选了剧集库，把电影库也勾上。请求使用含 `data` 字段的表单（`multipart/form-data`），并包含用户和媒体条目信息。

回调地址示例（假设 MoviePilot 的媒体服务器配置名为 `Emby`）：

```text
http://MOVIEPILOT_HOST:3001/api/v1/webhook/?token=MOVIEPILOT_API_TOKEN&source=Emby
```

替换为 Emby 可访问的 MoviePilot 后端地址和 MoviePilot API 令牌。`source` 填写 MoviePilot 中配置的服务器名称，中文、空格等字符需要 URL 编码。

## 验证和解除

选一部未看过的电影或一集电视剧，用目标账号播放一小段后退出，确认可以续播。再用同一账号看完并结束播放，等 MoviePilot 日志出现“影视防重播已添加”后，刷新 Emby，确认该账号无法重播刚看完的内容，其他账号仍能观看。对于剧集，也可以确认下一集仍能播放。

插件从启用后收到的停止事件开始处理。关机或回调中断期间错过的事件不会补录。观看完成的判定沿用 Emby 的规则，可能在到达片尾时触发。已下载到设备的离线副本不受服务器标签控制。

如需解锁一部电影或一集电视剧，由管理员从对应条目的元数据中移除该用户的专属标签。若希望永久取消对该账号的限播，可停用插件并在该账号的家长控制里移除这条屏蔽规则。

[Emby 家长控制](https://emby.media/support/articles/Parental-Controls.html) · [Emby Webhook](https://emby.media/support/articles/Webhooks.html)
