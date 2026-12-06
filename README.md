# htian89 的 MoviePilot 插件

**Emby 影视防重播**支持为多个 Emby 用户分别限制电影和单集重播。可按播放进度或已看状态累计完成次数，达到设定次数后立即或延迟屏蔽，并可开启消息通知。[插件配置说明](plugins.v3/embywatchonce/README.md)

## 在 MoviePilot V3 中安装

1. 打开「插件 → 插件市场设置」，将下面的地址追加到现有市场源。

   ```text
   https://github.com/htian89/MoviePilot-Plugins/
   ```

2. 保存并刷新市场，搜索 **Emby 影视防重播**，点击安装。
3. 在插件配置里依次选择 Emby 服务器和账号，设置完成条件、次数和延迟，并按说明配置各账号的屏蔽标签和 Emby Webhook。
