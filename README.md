# htian89 的 MoviePilot 插件

**通用视频剧集整理**可将课程、讲座和个人视频整理成 Emby 剧集，先预览分组与编号，再生成视频、分集 NFO 和图片。[插件使用说明](plugins.v3/localseriesorganizer/README.md)

**Emby 播放时段控制**可为每个 Emby 用户按分钟设置每周播放时间。支持在半小时网格上拖选，点击双色格可微调起止时间。MoviePilot 按北京时间启用和禁用受管账号。[使用说明](plugins.v3/embyaccessschedule/README.md)

**Emby 影视防重播**支持为多个 Emby 用户分别限制电影和单集重播。可按播放进度或已看状态累计完成次数，达到设定次数后立即或延迟屏蔽，并可开启消息通知。[插件配置说明](plugins.v3/embywatchonce/README.md)

**多源 RSS 自动下载**　定时读取多个 RSS 源，按关键词筛选条目并提交到指定的 qBittorrent 或 Transmission 下载器。每条订阅可单独设置分类和标签，同一种子跨订阅只下载一次。[插件配置说明](plugins.v3/customrsssubscribe/README.md)

**下载器分类管理**为各 qBittorrent 实例分别配置电影、电视剧和音乐的下载目录，预填分类，支持添加自定义子分类并预览同步差异。[插件配置说明](plugins.v3/downloadercategorymanager/README.md)

## 在 MoviePilot V3 中安装

1. 打开「插件 → 插件市场设置」，将下面的地址追加到现有市场源。

   ```text
   https://github.com/htian89/MoviePilot-Plugins/
   ```

2. 保存并刷新市场，搜索所需插件的名称，点击安装。
3. 使用「多源 RSS 自动下载」时，填写 RSS 配置并启用自动下载。使用 Emby 影视防重播时，依次选择 Emby 服务器和账号，设置完成条件、次数和延迟，并按说明配置各账号的屏蔽标签和 Emby Webhook。
