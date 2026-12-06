# Emby 播放时段控制实施计划

设计见 [播放时段控制](../specs/2026-12-06-emby-access-schedule-design.md)。在 MoviePilot V3 增加独立插件 EmbyAccessSchedule，使用 Vue 3 编辑每周半小时时段，Python 服务按北京时间执行。

## 数据约定

配置包含 enabled 和 rules。每条规则含 server（MoviePilot 连接名）、server_id、user_id、name（显示名）及 week（周一到周日的七个字符串，每个为 48 位 0/1）。1 为允许。服务端读取实际身份并保留其他 Emby 策略。前端只获取用于选择账号的字段。

## 任务

- [x] 在 plugins.v3/embyaccessschedule/src 下实现 Config.vue、Page.vue 和网格组件。配置通过 initialConfig 的 accounts、rules、enabled、form_error 获取，账号选项与规则共用四个身份字段。鼠标和触屏滑动从初始格决定涂色，支持单格和键盘操作。用 Node 测试和浏览器验证快速滑动、越界、半小时边界和分账号保存。
- [x] 在同目录 backend.py 实现身份核对、按周计算、逐账号同步和持久化禁用归属。测试跨周、受管账号移除、连接离线、管理员手动停用和请求结果不明。
- [x] 在 __init__.py 接入 MoviePilot 调度、配置、账号发现和详情。详情页面通过受管理员保护的 status 接口读取 rows，每项含 server、name、state、next_change。登记 package.v3.json，打包 Vue 资源，编写使用说明。
- [x] 运行 Python、Node、浏览器和市场包检查，检查与仓库既有插件的兼容性。
