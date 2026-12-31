# 更新日志

本项目采用四段版本号：`主.次.修订.构建`，与 `config.VERSION`、`version_info.txt`、Git tag 保持一致。

## v1.0.7.6 (2026-12-31)

### 修复

- **H8 全插件下发修复**：`business/boo_program.py` 按 HDPlayer 各插件 `UpdateJsonNode` 参考实现补齐 `.boo` → PlayTask JSON 字段映射（Image/Video/Text/Clock/Calendar/Timer/Weather/Sensor/Neon/EWatch/Office/QrCode/AnimationText/Html/HdmiIn/DynamicData 等），控件内容写入中间 XML 的 `mContentJson` 后复用 `build_playtask` 产出最终 JSON；素材仅下发协议实际引用的文件（时钟/天气/日历/传感器/计时等制作机预览缓存不再误传），表格（Office）页图按实际内容 md5 命名上传；修复 H8 下发节目后控件缺失、素材不全。
- **Linux 节目插件支持面与精确拒绝提示**：`business/linux_program_service.py` 按常规系列设备插件目录支持面校验节目插件，不支持的插件（如 LiveStream/Web/HDMI IN/Button 等）逐项给出节目/区域/控件/插件与原因（缺失对应 `.so` 等），在解析阶段直接拒绝下发，避免设备静默丢弃控件；未知插件同样明确拒绝并提示需真机确认。
- **回读等待适配固件重启**：`business/protocol_program_service.py` 回读重试由 3×0.4s 调整为 45×1.0s，覆盖 H8 等 Android 机型协议下发 kSuccess 后自行重启播放器/系统的 20~40 秒不可达窗口；设备已在线但内容校验不一致时 3 次快速失败，不再空等；修复已成功下发被误报「回读失败」。
- **Linux 截图片机适配（10001 HSDKProtocol GetScreenshot2）**：新增 `service/screenshot_service.py`，按 HDPlayer `ScreenShotTran`/`HSDKProtocol` 同链路完成 0x2001/0x2002 版本协商、GetIFVersion 取 guid、GetScreenshot2 分片重组与 base64 图片解码；`business/screenshot_service.py` 按 `device_info.json` 的 `截图能力` 字段（android/linux/none）统一判定链路与支持面，Linux 常规系列（C08L/C16L/D16/D36/Q910）支持协议截图且不回落 adb，A7/A8 等未启用机型给出明确原因。
- **截图协议直连**：`ui/serial_query_manager.py` 将 `screenshot` 加入 Linux 协议直连类型，Linux 截图派发前不再 SSH 预检、不再白开一次 SSH；删除 `ui/control_panel.py` 写死的截图支持机型清单及判定函数，统一改用 `business/screenshot_service.py` 单源能力函数；通信管理弹窗/日志/按钮文案将「10001（Android 设备）」更新为同时涵盖 Linux 截图（GetScreenshot2）的事实口径。
- **回归用例**：补充/更新截图能力单源、Linux 截图免 SSH 预检、通信管理 10001 文案、Linux 协议截图与插件校验/回读重试用例。

### 部署 / 工具

- 新增 `deploy/publish_download_site.py` 与 `tests/test_download_site.py`：生成浅紫主题下载主页、`/installers/` 文件页与 `latest.json`（含历史版本来源清单 `deploy/history_sources.json`），原子上传并全链路 HTTP 校验；nginx 8082 增加主页、`latest.json` 与 `/installers/`、`/patches/` 目录浏览映射（配置不含版本号）。

## v1.0.7.5 (2026-12-25)

### 界面变更

- **运维服务单行布局**：ADB 与 SSH 合并到同一行，组内按「开启 → 时长 → 关闭」紧邻排布，四个按钮与两个时长输入框等宽对齐，标签精简为 `ADB:`/`SSH:`；1280 宽度下不裁切、不换行。
- **设备列表列「全部显示」**：列显示区新增「全部显示」复选框，一键勾选/取消全部可选列（含网络 ADB、有线 ADB、SSH）；逐列勾选状态与全选框自动同步，打开 SSH 列时触发状态回读。
- **日志统一时间戳与耗时**：日志行默认带 `[YYYY-MM-DD HH:MM:SS]` 时间戳（多行消息逐行加前缀）；查询、首次检查、监控、批量开关 ADB/SSH、协议发送节目、节目导出逐台日志与汇总均带单台耗时与总耗时，失败设备列出 ID 与原因。
- **批量任务进度提示**：状态栏统一显示「任务：<名称> x/y」；首次检查、查询全部、监控每轮、批量开关 ADB/SSH、协议发送节目、节目导出均单调递增上报进度，结束汇总成功/失败/离线台数与耗时。

### 修复

- **设备型号筛选变更闪退**：设备刷新控制器引入代次（generation）隔离与扫描单飞——每次刷新/筛选变更/取消都递增代次，旧代次的扫描线程与信息补全结果一律丢弃，不再回写新筛选的设备表；旧线程/补全池由控制器持有到真正退出后再释放，避免 `QThread: Destroyed while thread is still running`；连续输入筛选条件 300ms 合并为一次新扫描，扫描期间禁用刷新/查询/监控入口但筛选框保持可编辑。
- **旧代次结果回写与并发收尾**：扫描线程、补全任务与后台心跳绑定代次校验，停止/重启瞬间的过期探测结果直接丢弃；补全重试在停止后立即让出；UDP 找卡 `select` 单次等待降至 0.1s 提升取消响应；查询/批量任务期间暂停后台心跳。
- **关窗线程收尾**：关闭窗口时先等待查询线程、异步刷新线程、首次检查、批量开关 ADB/SSH、协议发送节目、节目导出、清理历史数据、截图预览、节目解析、协议探测与更新检查线程真正退出，再关闭共享 SSH 连接池；`deleteLater` 改在线程真正退出后的 built-in `finished` 回调中于主线程执行，避免关窗/切换筛选时残留线程导致崩溃。

## v1.0.7.4 (2026-12-25)

### 变更

- **Q910 归入 Linux 常规系列**：Q910 为 C36 定制版，与其它 Linux 常规系列（C08L/C16L/D16/D36）同等支持 TCP 9527 SDK 1.0 协议能力（设备信息/时间/SSH 开关/协议发送节目/SSH 状态回读/播放器启动次数），不再按「仅 SSH」单独禁用并提示人工操作。
- **刷新日志拆两条带时间戳**：找卡阶段完成输出「设备发现完成：发现 X 台，入队 Y 台，过滤 Z 台」，设备信息加载完成输出「设备列表信息加载完成：入表 N 台，总耗时 …」，两条均带时间戳并保留过滤明细告警。
- **任务按钮移至顶部工具条**：`中断任务`、`继续执行上一个任务`、`清理历史数据` 移到顶部第一行，顺序为 `设备类型 → 刷新设备列表 → 通信管理 → 当前设备数 → 任务按钮…`，末尾留 stretch；删除清空后的「任务控制」分组，控制面板高度降低，设备列表区域更高；按钮使能与状态联动保持不变。
- **控制面板分组与样式统一**：保留「查询 / 节目 / 设置 / 运维服务」四组两列布局（左：查询、节目；右：设置、运维服务）；ADB/SSH 时长输入框与开关按钮等宽、标签对齐；危险操作统一红色边框样式。
- **查询勾选合并到第一排**：监控控制的「查询间隔」后同一行排布监控设备时间/启动时间/播放器启动次数/获取运行画面与截图存储位置，去掉空行。

### 修复

- 顶部工具条在 1280 宽度下不裁切、不换行错位；设备数标签变长（增减提示）时不挤压任务按钮。

## v1.0.7.2 (2026-12-25)

### 新增

- **Linux SDK 1.0 协议接入**（`service/protocol/linux_sdk1.py`）：TCP 9527 两级握手 + 内容通道 XML，新增 AES 受保护通道；Linux 常规系列（C08L/C16L/D16/D36，Q910 为 C36 定制版同等支持）主版本、设备名、MAC 改由协议读取（`GetDeviceInfo`/`GetDeviceName`/`GetEth0Info`，不可用时回落 SSH）；Linux 设备时间/校时优先走协议（`GetTimeInfo`/`SetTimeInfo`，回读校验未生效时回落 SSH `date -s`）；新增 Linux 协议 SSH 状态查询与开关（`GetSshEnable`/`SetSshEnable`）。
- **Linux 协议发送节目与 SSH 导入/导出**（`business/linux_program_service.py`、`service/protocol/linux_sdk1_program.py`）：解析 `.boo` / `project.tar.gz` 节目工程 → 校验 `__FileList__` 素材存在且 md5 一致 → 生成 `<md5>.<ext>` 素材与 `<md5>.boo` → 走 SDK 1.0 文件更新协议上传 → `GetAllProgram`/`GetScreenInfo`/`GetPlayStatus` 回读校验；协议不可用时按工厂流程走 SSH/SFTP 兜底导入；节目导出走 SSH/SFTP 拉回 `project.tar.gz`。
- **Linux 节目包解析**（`business/program_package.py`）：支持 Android `PlayTask/`+`Resource/` 包与 Linux `.boo`+`<md5>.<ext>` 包解析（只用标准库，按阶段报错）；节目解析对话框展示结构化节目/素材清单。
- **节目导出与截图预览**：新增「导出节目」按钮（后台 worker，按设备落盘 `<导出目录>/<设备ID>/project.tar.gz` 并解析）；新增「预览截图」（有存档直接显示，无存档协议抓一张，一次一台）。
- **Android / Linux 统一 SSH 开关与 SSH 状态列**：开启/关闭 SSH 按设备类型自动分流（Android MagicPlayer `Set Development` TCP 10001，Linux SDK 1.0 `SetSshEnable` TCP 9527，含 Q910 按 Linux 常规系列同等支持）；设备列表新增「SSH」状态列，后台回读 `sshEnable`/`GetSshEnable`，通信管理关闭通道或协议不可达显示「未知」。
- **通信管理弹窗**（`ui/dialogs/comm_manager_dialog.py`、`service/comm_settings.py`）：可配置监听 9527（Linux）/10001（Android）开关、后台心跳周期（1~300 秒，默认 5 秒）与手动找卡偏好；保存落盘 `output/comm_settings.json` 并立即生效（对应通道关闭后任务入口给出禁用原因）。
- **批量开关 ADB 与时长设置**：Android 批量开启/关闭 ADB 走协议 `Set Development`，选择资格校验要求全部为 Android；支持 ADB 时长（秒，0 表示不自动关闭，N>0 临时 N 秒）与 SSH 时长（Android/Linux 统一口径）；worker 逐台容错。
- **查询结果导出**：最近一次「查询全部信息」自动/手动导出 xlsx（默认 `output/excel`，可另选路径）。
- **Linux 播放器启动次数**：经 SSH 执行设备端 `runBoxPlayer.sh --start_count` 读取（`service/ssh_service.py`），支持 Android 与 Linux 常规系列（含 Q910）。

### 改进 / 修复

- **布局重构与空白修复**：控制面板按「查询 / 节目 / 设置 / 运维服务 / 任务控制」分组两列布局；顶部「刷新列表—通信管理—设备数」左对齐顺序排布；监控控制查询间隔后单行排布勾选项，窄窗口不裁切、组内不再留大片空白。
- **启动自动检查更新**：移除「帮助 → 检查更新...」手动菜单入口，改为程序启动后自动检查并后台下载（静默执行，失败仅记日志不打扰）。
- **找卡过滤与收包改进**：支持型号合并 `device_info.json` 全部型号（新增 B8H、D36 等）；UDP 探测周期重发、静默窗口/最短扫描延长到 8 秒、加大接收缓冲并一次排空收包，适配设备应答延迟与节流（4~13 秒）；后台心跳默认 5 秒、单轮探测 4 秒、连续 8 轮未应答才判离线，减少表格抖动。
- **校时默认禁用设备自动校时**：`Set Time` 默认 `sync=none`（不再下发 `auto`），以本机时钟为准且校时后不被设备端 NTP/GPS 覆盖。
- **查询/监控调度**：开始监控前的首次检查改为并发执行且可中断（`MonitorFirstCheckWorker`）；任务派发前做秒级 TCP 探测并做 SSH 预检（Linux 仅 :22，Android 依赖 SSH 的任务协议临时开启），离线设备跳过并在汇总中单列「离线未完成」；「查询全部信息」保留开关机/网络计数数值列供导出统计。
- **更新应用日志**：`main.py` 应用待安装更新成功/失败均写入 `update` 日志，不再静默忽略失败。

## v1.0.7.1 (2026-12-22)

### 新增

- 客户端在线/增量更新器（`business/update/`）：读取 `feed/manifest.json` 与 `feed/changes_<version>.json`，仅下载变化文件，支持 Range 断点续传、重试、sha256 校验、磁盘预检、journal 应用/失败回滚、异常中断恢复、可选 Ed25519 验签与 `X-Feed-Token`；启动后台检查与「帮助 → 检查更新...」入口。
- Inno Setup 薄外壳安装版（`installer/log_monitor.iss`、`installer/build_installer.py`）：用户级安装到 `%LOCALAPPDATA%\Programs\log_monitor`，保证程序目录可写以支持增量更新；卸载时按路径归属停止本安装目录进程，并询问是否保留运行数据。
- 服务端发布脚本与 nginx 下载直链：`deploy/publish_to_server.py` 发布版本并生成实现增量所需的 `changes`/`patches`；nginx 8082 提供 `feed/`、`releases/`、`patches/`、`installers/` 只读下载。

### 修复

- 更新应用时使用 journal + 备份确保中途失败可回滚，避免半包替换导致程序不可启动。

### 已知限制

- 运行中 `log_monitor.exe` 的替换在下次启动最早处完成，因此更新需重启软件生效；不支持热替换。
- 默认未启用 manifest 签名与 token（内网使用），可在 `.update_state/update-settings.json` 配置公钥/token 后启用。

## v1.0.7.0 (2026-11-13)

### 变更

- **界面框架 PyQt5 5.15 → PySide6 6.8（Qt 6）迁移**：`QApplication`/信号槽/`Qt` 枚举
  按 Qt6 口径适配，QSS 与界面布局保持不变；`requirements.txt` 与 `.venv`
  统一为 Python 3.11.9 + PySide6 6.8.3。

### 新增

- **adb 调用来源固定**：`service/device_utils.py` 新增 `ADB_CMD`，所有 adb 调用
  一律解析到程序自身目录下的 `tools/bin/adb.exe`（源码运行与 PyInstaller 打包后的
  可执行目录两种形态自动区分），不再依赖系统 PATH；路径含空格时自动加引号，
  子进程统一 `CREATE_NO_WINDOW` 隐藏控制台。找不到随包 adb 时回退系统 `adb`，
  并在启动日志中告警（`adb_resolution_status`）。
- **进程内 PATH 补充**（兼容补充，非 adb 调用依赖）：启动时在守护线程里把
  `tools/bin` 前置到**当前进程** `os.environ['PATH']`；不写注册表、不广播环境变更、
  不改系统/用户环境变量，已有则零动作，仅记一行 app.log。
- **设备信息本地缓存**（`output/device_info_cache.json`）：按设备 ID 缓存 MAC、
  设备名、系统类型、版本、ADB 状态等展示字段（不含密码），带
  `added_at` / `last_seen_at` 时间字段；读命中以 `last_seen_at` 7 天为界，
  换 IP 视为未命中。启动后台静默清理 7 天未成功查询的记录，原子回写，
  无记录可清不写盘。
- **设备信息补全提速**：缓存命中在提交任务时即上表（已知设备毫秒级出信息，
  随后由真实查询覆盖）；Android 回落通道复用已建立的 adb 连接（去掉重复
  `connect` 与固定等待）；补全队列改为任务结束即时补位（去掉 100ms 定时器空等）；
  单台重试由固定 3 次改为「短超时首试 + 长超时兜底」两档。
- 回归测试：adb 解析、进程内 PATH 分支、缓存时间字段与 7 天清理边界、
  补全流水线（缓存先行 / 分级重试 / 失败保留缓存）、刷新控制器收尾闸门。

## v1.0.6.3 (2026-10-29)

### 修复

- Android 设备「开关机次数」恒为 0（真机 A5L-A00-A1102 实测）：`/data` 下的
  `swich_counter.csv` / `network_counter.csv` 由 root 创建且为 `0600`，而查询用的
  `adb shell` 是 `uid=2000(shell)` → `wc -l` 报 `Permission denied`、输出为空，
  最终被折算成 0。根因是**读数值的通道没有提权**（导出能成功是因为 `pull_file`
  内部先 `adb root`）。改为在 `ADBDeviceManager.execute_adb_command`（所有 adb 命令的
  公共出口）遇权限拒绝时自动 `adb root` + 重连 + 重跑一次；非权限类失败不触发提权。
- 计数口径：「文件不存在」= 合法 0，「**文件存在但读不到**」= 失败。
  `DeviceLogService.sum_switch_count` 的失败出口不再返回 `(0, 0, True)`，
  异常出口同样报失败并带原因，避免把「没读到」显示成「0 次」。

### 新增

- 回归测试：权限拒绝自动提权 / 非权限失败不提权（`tests/test_adb_device_manager.py`）
- 回归测试：文件缺失算合法 0 / 文件存在但读不到判失败（`tests/test_device_log_service.py`）

## v1.0.6.2 (2026-10-24)

### 修复

- Linux 机型（C08L / C16L / D16 / D36 / Q910）设备列表「主版本」恒为 N/A：
  `get_version_info` 的 Linux 分支原先执行的是 **Android 专用**命令
  （`getprop ro.build.version` / `dumpsys package cn.huidu.lcd.player`），
  在 Linux 设备上必然取不到值。改为经 SSH 读设备端发行版本文件
  `/root/Box/version/version`（真机实测 C16L 取到 `7.11.34.0` / `7.10.62.3`）。
  新增 `service/linux_version.py`（取数 + 纯函数解析，超时 10s 不拖慢刷新）。
- Linux 机型的 OTA 版本查询：已确认该类型设备**不存在 OTA 版本**，
  跳过查询并固定返回 `N/A`，不再白跑一次 SSH。

### 变更

- 工程垃圾清理：移除入库的 `upx/` 打包工具链（构建工具不入库，`.gitignore` 增加 `upx/`），
  本地清理 `__pycache__`、`.pytest_cache`、`.pytest_tmp`、`build/`、`temp_work/`、
  运行数据与截图/日志等构建产物（均为已被忽略的本地文件，不入库）
- 新增单测 `tests/test_linux_version.py`（版本文件解析、SSH 取数、超时上限、N/A 口径）

## v1.0.6.1 (2026-10-20)

### 修复

- 工具路径分隔符写死反斜杠：Linux/macOS 上路径被改成 `\home\...` 这种不存在的路径，
  导致「工具明明在却找不到」；GitHub Actions 的 ubuntu runner 上 4 个用例因此失败。
  `service/device_utils.py`（`get_tool_path` / `TOOLS_DIR`）与 `service/tool_service.py`
  （getdeviceinfo 脚本路径）统一改用 `os.path.normpath()`，跟随平台原生分隔符

### 新增

- `发布说明_V1.0.6.1.md`：版本发布说明（新增能力、性能实测、修复清单、行为变化、已知限制、校验指纹），
  随发布包一起分发（该文档自 v1.0.6.2 起更名为 `发布说明_V1.0.6.2.md`）
- 回归测试：工具路径必须能定位到真实文件且为当前平台原生分隔符
- 回归测试：当前版本必须存在对应发布说明文档

## v1.0.6.0 (2026-10-20)

### 新增

- ADB 状态列与 Android 设备网络 ADB 自动开启
- ADB 开启后自动回读 MAC / 设备名 / 系统 / 版本信息
- 查询流程支持 ADB 并行处理与设备级状态信号
- 监控“清除历史数据”选项（恢复历史交互入口）
- 统一日志服务：`output/logs/app.log` 轮转，替代服务层散落 `print`
- 设备传输层抽象 `IDeviceTransport`，ADB / SSH 可替换；SSH 优先使用 paramiko
- 任务控制：`中断任务`（查询/控制/清理/开 ADB/监控全覆盖）+ `继续执行上一个任务`（断点续跑，检查点落盘，重启后可续）
- 设备列表 ADB 拆分为「网络ADB / 有线ADB」两列
- 手动找卡改为使能开关（单 IP / 区间 / CIDR / 组合），格式错误回显完整范例
- Linux 设备校时改走 SSH 直设本机时间（`date -s` + `hwclock -w` + epoch 校验）
- 离线设备处理：派发前秒级 TCP 探测跳过、任务结束自动补跑、汇总单列「离线未完成」

### 变更

- `MainWindow` 拆分：错误日志、Excel 导出、设备刷新、查询结果展示独立为组件
- `device_config` 封装为 `DeviceConfigRepository`，支持显式 `reload()`
- 业务操作（初始化 / 校时 / 节目发送 / 截图）统一返回 `OperationResult`
- 查询策略分发表下沉到 `business/query_dispatcher.py`
- 串行查询的进度计数、CSV 写入增加线程锁
- 并发分池：协议池 16 / adb-SSH 池 4 / Linux SSH 池 4 / 截图 16，滑动窗口派发
- Linux 文件传输改 SFTP 复用连接；清空开关机、初始化、发送节目合并往返
- 日志逐行着色、关键节点带系统时间、汇总带耗时统计

### 修复

- `H16` 未纳入 Android 设备分类，导致其误走 SSH 回退
- 开关机初始化 chmod 误报 `device not found`（改走协议 exec 优先的统一命令通道）
- 并行任务下 `adb disconnect` 全局断连误伤其它设备
- 「无法获取」被误判为查询失败；Q910 未识别；心跳日志刷屏

### 工程化

- 新增 `tests/`（pytest）与 `.github/workflows/pytest.yml`、`pylint.yml`、`release.yml`
- 新增 `requirements-dev.txt`、`.pylintrc`
- 新增 `tools/build_release.py`：版本校验、打包、SHA256 清单、ZIP
- 删除失效的 `pyinstaller_spec.py`，以 `log_monitor.spec` 为唯一打包真源
- 删除已弃用的 `ui/query_thread.py`、`ui/reflash_device_thread.py`
- 仓库移除 `pyc`、exe 构建产物与运行数据，入库体积由约 116 MB 降至约 9.5 MB
- Excel 导出改 openpyxl 直写，移除 pandas/numpy；打包剔除 Qt 翻译、QML、opengl32sw 等无用资源（exe 约 32 MB）

## v1.0.5.0

- 引入 `data_models.py`（DeviceState / MonitorConfig / OperationResult / QueryType）
- 拆分 `ADBService`、`DeviceUtils`、`ADBDeviceManager`、`ScreenshotService`、`DeviceLogService`
- 确认对话框抽取到 `ui/dialogs/`
- 配置常量集中化与系统类型远程路径映射

## v1.0.4.0

- 新增 H16 / H20 设备支持
- 补充 `device_config.py` 与发布压缩包

## v1.0.3.0

- 引入 `SerialQueryManager` 串行查询与设备级状态
- 新增 `device_checker.py` 命令行体检工具
- 设备型号配置迁移到 `device_info.json`，新增型号无需改代码
