# 设备监控系统 1.0.7.6 版本说明（README）

| 项 | 值 |
|---|---|
| 版本号 | **1.0.7.6** |
| 发布时间 | 2026-12-31 |
| 前置版本 | 1.0.7.5（见 `README_1.0.7.5.md`、`发布说明_V1.0.7.5.md`） |

1.0.7.6 在 1.0.7.5 的基础上修复 H8 等 Android 机型的节目插件下发与回读等待问题，补齐 Linux 常规系列节目插件支持面校验与精确拒绝提示，新增 Linux 截图片机协议链路（10001 HSDKProtocol GetScreenshot2），并将截图支持面收口为单源配置。本轮重新打包 exe（安装版与绿色版），同步发布在线增量更新。

主要变更摘要：

- **H8 全插件下发修复**：`.boo` → PlayTask JSON 字段映射按 HDPlayer 各插件 `UpdateJsonNode` 参考实现补齐（Image/Video/Text/Clock/Calendar/Timer/Weather/Sensor/Neon/EWatch/Office/QrCode/AnimationText/Html/HdmiIn/DynamicData 等），控件内容写入中间 XML 的 `mContentJson` 后复用 `build_playtask`；素材仅下发协议实际引用的文件（预览缓存不再误传），表格页图按实际内容 md5 命名上传。
- **Linux 节目插件支持面与精确拒绝提示**：按常规系列设备插件目录支持面校验节目插件，不支持的插件逐项给出节目/区域/控件/插件与原因（如缺失对应 `.so`），解析阶段直接拒绝下发，避免设备静默丢弃控件；未知插件同样明确拒绝并提示需真机确认。
- **回读等待适配固件重启**：协议发送节目回读重试由 3×0.4s 调整为 45×1.0s，覆盖 H8 等 Android 机型下发 kSuccess 后自行重启播放器/系统的 20~40 秒不可达窗口；设备已在线但校验不一致时 3 次快速失败，不再空等。
- **Linux 截图片机适配（10001 HSDKProtocol GetScreenshot2）**：新增 `service/screenshot_service.py`（0x2001/0x2002 版本协商 → GetIFVersion 取 guid → GetScreenshot2 分片重组 → base64 图片解码）；截图能力统一由 `device_info.json` 的 `截图能力` 字段（android/linux/none）判定，C08L/C16L/D16/D36/Q910 等 Linux 常规系列支持协议截图且不回落 adb，A7/A8 等未启用机型给出明确原因。
- **截图协议直连与单源收口**：`SerialQueryManager` 将 `screenshot` 加入 Linux 协议直连类型，Linux 截图派发前不再 SSH 预检；删除 `ui/control_panel.py` 写死的截图支持机型清单及判定函数，统一改用 `business/screenshot_service.py` 能力函数；通信管理弹窗/日志/面板文案更新为「10001（Android 设备 / Linux 截图）」事实口径。
- **下载主页与发布工具**：新增 `deploy/publish_download_site.py` 与 `deploy/history_sources.json`（浅紫主题下载主页、`/installers/` 文件页与 `latest.json`，含历史版本来源标注），nginx 8082 增加主页与目录浏览映射，配置不含版本号。

详见 `发布说明_V1.0.7.6.md`、`CHANGELOG.md`、`deploy/README.md`。
