# 设备监控系统 (Log Monitor)

基于 **PySide6 6.8（Qt 6）** 的专业设备监控桌面应用程序，支持设备发现、SSH/ADB 连接、实时监控、数据记录、异常告警和屏幕截图等完整功能。

## 🚀 核心功能

### 1. 设备自动发现与管理
- **智能设备发现**：自动调用DeviceId.exe扫描网络设备
- **多设备类型支持**：支持A-B-C-D-H、A3L、A4L、A5L、A6L、B6L、B8L、C08L、C16H、C16L、C16、D16、H4K、H6、H8等多种设备类型
- **设备信息完善**：自动获取设备MAC地址、设备名称等详细信息

### 2. 实时监控与数据采集
- **时间同步监控**：实时监控设备时间与本地时间差异，支持阈值告警
- **运行状态监控**：监控设备运行时长、启动时间、启动次数等关键指标
- **自定义监控项**：可选择监控时间、启动状态、启动次数等不同维度

### 3. 数据记录与导出
- **多格式日志**：自动生成cardtime.log、uptime.log、startcount.log、comprehensive.log等日志文件，存储在output/logs目录
- **Excel导出**：监控结果自动导出为Excel表格，支持追加模式和自动列宽调整，存储在output/excel目录
- **错误日志**：自动记录设备异常到device_error.txt，支持自动打开查看

### 4. 智能错误处理
- **密码认证优化**：密码认证失败时显示友好提示"设备通信异常: 密码认证失败，请检查设备密码配置"
- **错误类型识别**：自动识别时间同步异常、启动次数异常、设备离线、通信超时、认证失败等错误类型
- **重试机制**：关键操作支持3次重试，提高操作成功率
- **设备授权处理**：遇到"device unauthorized"错误时，自动通过SSH执行命令重启ADB服务，解决授权问题

### 5. 用户友好界面
- **现代化UI**：基于 PySide6 6.8（Qt 6）的现代化图形界面
- **实时状态显示**：状态栏实时显示监控状态和设备数量
- **彩色日志**：正常消息(黑色)、警告消息(黄色)、错误消息(红色)
- **批量操作**：支持设备多选、全选、批量查询和监控
- **屏幕截图**：支持 Android 机型（协议 `ReadBack ScreenShot`）与 Linux 常规系列（协议 `GetScreenshot2`，TCP 10001）屏幕截图，可在监控时自动截图或手动触发截图；支持面由 `device_info.json` 的 `截图能力` 字段统一维护

### 6. 自动截图功能
- **支持的设备类型**：按 `device_info.json` 的 `截图能力` 字段判定（Android 协议截图 / Linux 常规系列协议截图 / 未启用）
- **截图保存路径**：存储在output/screenshot目录，按设备ID分类
- **自动与手动模式**：监控时自动截图或手动触发截图
- **授权问题处理**：Android 协议不可用时回落 adb 截屏并自动解决设备未授权问题

## 📦 项目结构

```
log_monitor/
├── service/                       # 服务层 - 基础工具服务
│   ├── tool_service.py           # 工具门面：命令执行、SSH、设备密码、ADB 委托
│   ├── adb_service.py            # ADB 操作：连接、推送、拉取、MD5、权限
│   ├── adb_device_manager.py     # ADB 状态管理：分类、缓存、连接池、批量开启
│   ├── device_utils.py           # 共享工具：命令执行、MD5、设备分类、ADB_CMD 解析
│   ├── device_cache.py           # 设备信息本地缓存（7 天 TTL + 启动清理）
│   ├── path_setup.py             # 启动时把 tools/bin 注入当前进程 PATH
│   ├── protocol/                 # MagicPlayer 协议：找卡应答、设备信息查询
│   ├── transports.py             # 传输层抽象：ADB / SSH 可替换实现
│   ├── linux_version.py          # Linux 机型版本文件读取
│   ├── logging_service.py        # 统一日志：文件轮转 + 开发态控制台
│   ├── data_processing_service.py # 数据处理：运行时间解析、错误消息格式化
│   └── file_service.py           # 文件服务：日志读写、错误记录、数据持久化
├── business/                     # 业务层 - 核心业务逻辑
│   ├── device_monitor_service.py # 设备监控业务：状态检查、错误检测、校时、节目发送
│   ├── device_log_service.py     # 开关机计数、日志清理与导出
│   ├── screenshot_service.py     # 屏幕截图
│   └── query_dispatcher.py       # 查询/操作策略分发表
├── ui/                           # 视图层 - 用户界面组件
│   ├── main_window.py            # 主窗口：组装视图与信号路由
│   ├── device_refresh_controller.py # 设备刷新控制器（发现即补全）
│   ├── reflash_device_threadpool.py # 设备信息补全线程池
│   ├── workers/                  # 找卡/后台心跳 worker
│   ├── error_log_manager.py      # 错误分类、落盘与查看
│   ├── excel_exporter.py         # 监控结果 Excel 导出
│   ├── query_result_presenter.py # 查询结果与汇总展示
│   ├── dialogs/                  # 确认对话框（开关机初始化、发送节目）
│   ├── device_list_view.py       # 设备列表视图：设备展示和选择
│   ├── control_panel.py          # 控制面板：监控设置和设备类型选择
│   ├── result_display_view.py    # 结果显示视图：彩色日志显示
│   ├── monitor_thread.py         # 监控线程：后台监控任务
│   ├── serial_query_manager.py   # 串行/并行查询管理器
│   └── base_window.py            # 基础窗口类
├── tools/                         # 工具脚本和配置文件
│   ├── bin/                      # adb.exe / AdbWinApi.dll / AdbWinUsbApi.dll 等随包工具
│   ├── boot_counter.sh           # 开关机计数器脚本
│   ├── getdeviceinfo.sh          # 设备信息获取脚本
│   ├── init.huidu.rc             # 初始化配置文件
│   ├── init.rk356x.rc            # 初始化配置文件
│   ├── ntpdate                   # 时间同步工具
│   └── run.sh                    # 运行脚本
├── output/                        # 输出目录
│   ├── logs/                     # 日志文件目录
│   ├── excel/                    # Excel文件目录
│   ├── screenshot/               # 截图文件目录
│   └── device_info_cache.json    # 设备信息缓存（自动生成，可删除）
├── config.py                     # 配置文件：路径、阈值、设备类型配置
├── device_config.py              # 设备型号配置加载（device_info.json）
├── data_models.py                # 数据模型：DeviceState / MonitorConfig / OperationResult
├── main.py                       # 应用程序入口
├── requirements.txt              # Python 运行依赖
├── requirements-dev.txt          # 测试与静态检查依赖
├── package.bat                   # Windows 一键打包脚本
├── log_monitor.spec              # PyInstaller 打包配置（唯一真源）
├── tests/                        # pytest 单元测试
├── .github/workflows/            # CI：pytest + pylint + release
├── CHANGELOG.md                  # 版本变更记录
└── README.md                     # 项目说明文档
```

## 🛠️ 技术架构

### 三层架构设计
1. **服务层(Service)**：提供基础工具能力，与系统命令和外部工具交互
2. **业务层(Business)**：实现核心监控逻辑和数据处理
3. **视图层(UI)**：提供用户界面和交互控制

### 多线程设计
- **主线程**：UI渲染和用户交互
- **监控线程**：后台设备监控任务
- **查询管理器**：ADB 设备并行、SSH 设备串行，避免连接冲突

### 错误处理机制
- 结构化错误信息（`OperationResult`）
- 错误类型自动识别
- 错误日志自动记录和查看
- 统一日志文件 `output/logs/app.log`（5 MB × 3 轮转）

### 工程化与发布
```bash
python -m pytest tests -q                  # 单元测试
python tools/build_release.py --check-only # 版本一致性校验
python tools/build_release.py              # 打包 + SHA256 + zip
```

## 📋 系统要求

### 运行环境（发布包）
- **操作系统**：Windows 10 1809 及以上 / Windows 11，**64 位**
- 无需安装 Python、Qt 或 adb；发布包自带 Python 3.11 与 Qt 6 运行时
- 网络连通（与被监控设备同一网段，或可达 `UDP 9527` / `TCP 10001` / `22` / `5555`）

### 开发环境
- **Python 3.11.9**（与发布构建、CI 同版本）
- **PySide6 6.8.3**（Qt 6）
- 建议使用仓库内虚拟环境 `D:\log_monitor\20261019\.venv`

### 运行时依赖
```bash
# 核心 Python 包（见 requirements.txt）
PySide6==6.8.3   # 图形界面框架（Qt 6）
openpyxl==3.1.2  # Excel 文件操作（直写，不依赖 pandas）
paramiko==3.5.1  # SSH（不可用时自动回退 plink）
cryptography>=3.3 # 协议加密通道（AES-128-CBC）

# 内置工具（位于 tools/bin，随发布包一起分发）
DeviceId.exe     # 设备发现工具（DeviceId.exe 回退通道）
adb.exe          # Android 调试桥（程序固定使用随包这一份）
AdbWinApi.dll / AdbWinUsbApi.dll  # adb 依赖库
plink.exe / pscp.exe              # SSH 连接与文件传输
```

## 🚀 快速开始

### 方式一：源码运行（开发模式）
```bash
# 1. 进入项目目录
cd D:\log_monitor\20261019

# 2. 使用仓库自带虚拟环境（Python 3.11.9 + PySide6 6.8.3）
.venv\Scripts\python.exe main.py

# 或自行创建环境后安装依赖
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 方式二：打包分发（生产环境）
```bash
# 一键打包 + 版本校验 + 发布包（推荐）
.venv\Scripts\python.exe tools\build_release.py

# 或仅调用 PyInstaller（产物在 dist/log_monitor.exe）
.venv\Scripts\python.exe -m pip install pyinstaller
.venv\Scripts\python.exe -m PyInstaller log_monitor.spec
```

### 方式三：解压即用（发布包）
1. 解压 `log_monitor_<版本>_win64.zip`（**保留 `tools/` 目录**）
2. 双击 `log_monitor.exe` 启动
3. 首次启动会在 `output/` 下生成日志与设备信息缓存

## 📊 使用指南

### 基本操作流程
1. **启动应用**：运行log_monitor.exe或python main.py
2. **选择设备类型**：从下拉框选择要监控的设备类型
3. **刷新设备列表**：点击"刷新设备列表"扫描网络设备
4. **选择设备**：在设备列表中选择要监控的设备（支持多选）
5. **设置监控选项**：选择要监控的项目（时间、启动状态、启动次数）
6. **开始监控**：设置监控间隔，点击"开始监控"
7. **查看结果**：在结果显示区域查看实时监控数据

### 监控配置选项
- **时间监控**：监控设备时间同步状态，时间差阈值可在config.py中配置
- **启动状态监控**：监控设备运行时长和启动时间
- **启动次数监控**：监控设备启动次数（部分设备类型不支持）
- **获取运行画面**：监控时自动对支持的设备进行屏幕截图
- **监控间隔**：可设置10-3600秒的监控频率
- **清除历史数据**：勾选后会清除之前的监控数据和日志文件

### 监控摘要
- **设备状态统计**：显示总设备数、在线设备数、离线设备数、错误设备数
- **时间异常设备**：列举时间差较大的设备及其偏差值
- **截图失败设备**：列举截图失败的设备
- **数据获取失败设备**：列举设备时间、启动时间、启动次数获取失败的设备

### 错误处理
- **密码认证失败**：自动优化提示信息，建议检查设备密码配置
- **设备离线**：自动检测并记录离线设备
- **通信异常**：支持重试机制，提高操作成功率
- **错误查看**：错误日志自动保存到device_error.txt，并可自动打开查看
- **设备授权处理**：遇到"device unauthorized"错误时，自动通过SSH执行命令重启ADB服务

### 屏幕截图功能
- **支持的设备类型**：H6、H8、H4K、B6L、B8L、A4L、A5L、A6L、C16H
- **截图保存路径**：
  - 主目录：`./output/screenshot`
  - 子目录：`./output/screenshot/设备ID`
  - 文件名格式：`设备ID_yyyy_MM_dd_hh_mm_ss.jpg`
- **使用方法**：
  - 监控时截图：在监控控制区域勾选"获取运行画面"选项
  - 手动截图：在查询/控制区域点击"截图"按钮
- **错误提示**：对于不支持的设备，会显示统一的错误提示："设备XX不支持通过adb截图"
- **授权问题处理**：自动解决设备未授权问题，提高截图成功率

## 📁 文件说明

### 配置文件 (config.py)
- `get_base_dir(dev_type)`：获取设备类型对应的日志目录
- `time_diff_threshold`：启动时间误差阈值（默认120秒）
- `daily_time_diff_threshold`：设备时间日均误差阈值（默认3秒）
- `error_log_file`：错误日志文件路径

### 数据文件
- `device_monitoring_data.json`：设备监控数据持久化存储
- `device_error.txt`：设备错误日志记录
- `output/device_info_cache.json`：设备信息本地缓存（按设备 ID 保存 MAC/设备名/版本/ADB 状态，
  **不含密码**；带 `added_at` / `last_seen_at` 时间；7 天未成功查询会在下次启动时自动清理）
- `output/logs/目录`：包含cardtime.log、uptime.log、startcount.log、comprehensive.log等日志文件
- `output/excel/目录`：存储监控结果的Excel文件
- `output/screenshot/目录`：按设备ID分类的截图文件

## 🔧 打包部署

### 自动打包（推荐）
```bash
# 版本校验 → PyInstaller → release/ 运行时资源 → SHA256SUMS.txt → zip
python tools/build_release.py

# 只校验版本一致性
python tools/build_release.py --check-only

# 跳过 zip（仅生成 release 目录）
python tools/build_release.py --no-zip
```

### 手动打包
```bash
pip install pyinstaller
pyinstaller log_monitor.spec
```

### 发布包内容
`release/` 目录包含：
- `log_monitor.exe`：主应用程序
- `tools/bin/`：DeviceId.exe、adb.exe、plink.exe、pscp.exe、HPassword.exe、HSDKCmd.exe 及 DLL
- `tools/`：设备端脚本（boot_counter.sh、ntpdate、init.*.rc 等）
- `device_info.json`：设备型号配置
- `README.md`、`用户手册.md`、`用户手册.pdf`、`CHANGELOG.md`
- `发布说明_V<版本号>.md`：当前版本的发布说明（功能、性能、修复、升级须知）
- `SHA256SUMS.txt`：逐文件 SHA256 校验清单
- `log_monitor_<版本>_win64.zip`：完整发布压缩包

## 🐛 常见问题

### Q1: 程序无法启动
**A**: 确保 `tools/bin` 目录完整（adb.exe、AdbWinApi.dll、AdbWinUsbApi.dll、DeviceId.exe 等），且与主程序同级。

### Q2: 设备列表为空
**A**: 检查DeviceId.exe是否能正常运行，网络连接是否正常，设备是否在线

### Q3: SSH连接失败
**A**: 检查设备密码配置，确保plink.exe可用，网络连接是否正常

### Q4: 监控数据不更新
**A**: 检查设备网络连接，尝试调整监控间隔，确保设备密码正确

### Q5: Excel导出失败
**A**: 确保有写入权限，检查 openpyxl 是否随包正常（Excel 由 openpyxl 直写，不依赖 pandas），确保output/excel目录存在

### Q6: 截图失败
**A**: 检查设备是否支持截图（仅支持H6、H8、H4K、B6L、B8L、A4L、A5L、A6L、C16H），确保adb.exe和相关DLL文件存在

### Q7: 设备未授权错误
**A**: 程序会自动处理此问题，通过SSH执行命令重启ADB服务，无需手动干预

### Q8: 机器上装了 scrcpy / Android Studio，adb 版本冲突怎么办
**A**: 程序所有 adb 调用都固定使用随包的 `tools/bin/adb.exe`，不受系统 PATH 影响；
若该文件缺失，启动日志会告警并回退系统 `adb`，请补齐 `tools/bin`（含
`AdbWinApi.dll`、`AdbWinUsbApi.dll`）。启动时还会把 `tools/bin` 前置到
**当前进程**的 PATH（不写注册表、不改系统环境变量，只对本程序生效）。

### Q9: 设备列表里显示的信息是旧值 / 设备离线
**A**: 命中本地缓存（`output/device_info_cache.json`）时会先显示上次成功查询的信息，
随后由真实查询覆盖；设备离线时可能持续显示旧值。记录超过 7 天未成功查询会在下次启动时
被自动清理。需要强制重取可删除该缓存文件后重启程序。

## 📝 更新日志

### v1.0.7.6 (当前版本)
- ✅ **H8 全插件下发修复**：`.boo` 节目按 HDPlayer 各插件 `UpdateJsonNode` 参考实现补齐 PlayTask JSON 字段映射（Image/Video/Text/Clock/Calendar/Timer/Weather/Sensor/Neon/EWatch/Office/QrCode/AnimationText/Html/HdmiIn/DynamicData 等），控件内容写入 `mContentJson` 后复用 `build_playtask`；素材仅下发协议实际引用的文件，预览缓存不再误传，表格页图按实际内容 md5 命名上传
- ✅ **Linux 节目插件支持面与精确拒绝提示**：按常规系列设备插件目录支持面校验节目插件，不支持的插件（LiveStream/Web/HDMI IN/Button 等）逐项给出节目/区域/控件/插件与原因并在解析阶段拒绝下发，避免设备静默丢弃控件
- ✅ **回读等待适配固件重启**：协议发送节目回读重试由 3×0.4s 调整为 45×1.0s，覆盖 H8 等 Android 机型下发成功后自行重启的 20~40 秒不可达窗口；设备在线但校验不一致时 3 次快速失败，修复已成功下发误报「回读失败」
- ✅ **Linux 截图片机适配（10001 HSDKProtocol GetScreenshot2）**：新增 Linux 常规系列协议截图链路（0x2001/0x2002 协商 → GetIFVersion → GetScreenshot2 分片重组 → base64 图片解码）；截图能力统一由 `device_info.json` 的 `截图能力` 字段（android/linux/none）判定，C08L/C16L/D16/D36/Q910 等 Linux 机型支持截图且不回落 adb，A7/A8 等明确提示未启用
- ✅ **截图协议直连与单一来源**：Linux 截图加入协议直连类型，派发前不再 SSH 预检；删除 `ui/control_panel.py` 写死机型清单，统一改用 `business/screenshot_service.py` 能力函数；通信管理 10001 文案更新为同时涵盖 Android 设备与 Linux 截图

### v1.0.7.5
- ✅ **修复设备型号筛选变更闪退**：刷新控制器引入代次隔离与扫描单飞，每次筛选/刷新/取消递增代次，旧代次的扫描线程与信息补全结果一律丢弃，不再回写新表；旧线程/补全池等真正退出后再释放，杜绝 `QThread: Destroyed while thread is still running`；连续输入 300ms 合并为一次新扫描，扫描期间禁用刷新/查询/监控入口但筛选框可编辑
- ✅ **旧代次结果回写与并发收尾**：扫描线程、补全任务、后台心跳绑定代次校验，停止/重启瞬间的过期结果直接丢弃；补全重试在停止后立即让出；UDP 找卡 `select` 单次等待 0.1s 提升取消响应；查询/批量任务期间暂停后台心跳
- ✅ **关窗线程收尾**：关窗时先等待查询、异步刷新、首次检查、批量开关 ADB/SSH、协议发送、节目导出、清理历史、截图预览、节目解析、协议探测与更新检查线程真正退出，再关闭共享 SSH 连接池；`deleteLater` 改在线程退出后的 `finished` 回调中执行
- ✅ **运维服务单行布局**：ADB 与 SSH 同排并列（开启 → 时长 → 关闭紧邻），按钮与时长输入框等宽对齐，标签精简为 `ADB:`/`SSH:`，1280 宽度不裁切
- ✅ **设备列表列「全部显示」**：新增「全部显示」复选框，一键勾选/取消全部可选列（含网络 ADB、有线 ADB、SSH），逐列勾选与全选框自动同步，打开 SSH 列时触发状态回读
- ✅ **日志统一时间戳与耗时**：所有日志行默认带 `[YYYY-MM-DD HH:MM:SS]` 时间戳（多行消息逐行加前缀）；查询/首检/监控/批量开关 ADB·SSH/协议发送/节目导出逐台日志与汇总均带单台耗时、总耗时与失败设备原因
- ✅ **批量任务进度提示**：状态栏统一显示「任务：<名称> x/y」，首次检查、查询全部、监控每轮、批量开关 ADB/SSH、协议发送节目、节目导出均单调递增上报进度，结束汇总成功/失败/离线台数与耗时

### v1.0.7.4
- ✅ **任务按钮移至顶部工具条**：`中断任务`、`继续执行上一个任务`、`清理历史数据` 移到顶部第一行（设备类型 → 刷新设备列表 → 通信管理 → 当前设备数 → 任务按钮），删除空「任务控制」分组，控制面板更矮、设备列表区域更高；按钮使能与状态联动不变
- ✅ **控制面板分组与样式统一**：查询/节目/设置/运维服务两列分组（左：查询、节目；右：设置、运维服务）；ADB/SSH 时长输入框与开关按钮等宽对齐；危险操作统一红色边框
- ✅ **查询勾选合并到第一排**：监控控制「查询间隔」后同一行排布四个监控勾选项与「截图存储位置」
- ✅ **Q910 归入 Linux 常规系列**：Q910 为 C36 定制版，同等支持 TCP 9527 SDK 1.0 协议能力与播放器启动次数，不再单独按「仅 SSH」禁用
- ✅ **刷新日志拆两条带时间戳**：「设备发现完成：发现 X 台，入队 Y 台，过滤 Z 台」与「设备列表信息加载完成：入表 N 台，总耗时 …」，过滤明细仍单独告警

### v1.0.7.2
- ✅ **Linux SDK 1.0 协议接入**：TCP 9527 两级握手 + AES 受保护通道；Linux 常规系列主版本/设备名/MAC/时间走协议读取（不可用回落 SSH），Linux 校时 `SetTimeInfo` 优先，Linux SSH 状态查询与开关走 `GetSshEnable`/`SetSshEnable`
- ✅ **Linux 协议发送节目与 SSH 导入/导出**：`.boo`/`project.tar.gz` 解析与素材 md5 校验 → SDK1 文件更新上传 → `GetAllProgram`/`GetScreenInfo`/`GetPlayStatus` 回读校验；协议不可用时 SSH/SFTP 兜底导入，节目导出走 SSH/SFTP
- ✅ **Linux 节目包解析**：支持 Android `PlayTask/`+`Resource/` 与 Linux `.boo`+素材包，解析对话框展示节目/素材清单
- ✅ **节目导出与截图预览**：新增「导出节目」（落盘 `<设备ID>/project.tar.gz` 并解析）与「预览截图」（有存档直接显示，无存档协议抓一张）
- ✅ **Android / Linux 统一 SSH 开关与 SSH 状态列**：按设备类型自动路由协议（Android 10001 / Linux 9527；Q910 为 C36 定制版，按 Linux 常规系列同等支持）；设备列表新增「SSH」状态列
- ✅ **通信管理弹窗**：监听 9527/10001 开关、心跳周期（1~300 秒，默认 5 秒）、手动找卡偏好，保存即生效并落盘 `output/comm_settings.json`
- ✅ **批量开关 ADB 与时长设置**：Android 批量开/关 ADB，ADB/SSH 时长按秒输入（0 表示不自动关闭）
- ✅ **Linux 播放器启动次数**：SSH 执行 `runBoxPlayer.sh --start_count`
- ✅ **查询结果导出**：最近一次「查询全部信息」自动/手动导出 xlsx
- ✅ **布局重构与空白修复**：控制面板按「查询/节目/设置/运维服务/任务控制」两列分组，顶部工具条左对齐、监控控制单行排布，窄窗口不裁切、不留大片空白
- ✅ **帮助菜单改为启动自动检查更新**：移除手动「检查更新」入口，启动后自动检查并后台下载，失败不打扰
- ✅ **找卡过滤与收包改进**：型号合并 `device_info.json`（新增 B8H、D36 等）；UDP 静默窗口/最短扫描 8 秒、一次排空收包，后台心跳默认 5 秒、8 轮未应答才判离线
- ✅ **校时默认禁用设备自动校时**：`Set Time` 默认 `sync=none`
- ✅ **查询/监控调度**：首次检查并发可中断、派发前 TCP 探测与 SSH 预检、汇总单列「离线未完成」
- ✅ 更新应用成功/失败均写入 `update` 日志

### v1.0.7.1
- ✅ 新增客户端在线/增量更新器（`business/update/`）：启动检查并下载变化文件、Range 断点续传、sha256 校验、journal 回滚，重启软件生效；菜单「帮助 → 检查更新...」可手动检查
- ✅ 新增 Inno Setup 薄外壳安装版（`installer/`）：`%LOCALAPPDATA%\Programs\log_monitor` 用户级安装，含开始菜单/桌面快捷方式与卸载项，卸载按选择保留或删除运行数据
- ✅ 服务端 feed 与 nginx 下载链接：`http://192.168.1.23:8082/feed/manifest.json`、安装版与 zip 直链

### v1.0.7.0
- ✅ 界面框架 PyQt5 5.15 → **PySide6 6.8（Qt 6）** 迁移，界面与 QSS 保持原样；运行环境统一为 Python 3.11.9 + PySide6 6.8.3
- ✅ adb 调用固定走随包 `tools/bin/adb.exe`（源码/打包两种形态自动识别），不再被系统 PATH 中其它 adb 抢占；路径含空格自动加引号，子进程隐藏控制台
- ✅ 启动时把 `tools/bin` 注入**当前进程** PATH（不写注册表、不广播环境变更、已有则零动作，仅记一行 app.log）
- ✅ 新增设备信息本地缓存（`output/device_info_cache.json`）：带 `added_at` / `last_seen_at`，7 天未成功查询在启动后台静默清理
- ✅ 设备信息补全提速：缓存命中提交即上表（离线桩实测首屏 1290~1308ms → 50~53ms）、adb 回落连接复用、队列即时补位、重试改两档分级
- ✅ 新增回归测试覆盖：adb 解析、进程内 PATH、缓存时间字段与 7 天边界、补全流水线

### v1.0.6.3
- ✅ 修复 Android 设备「开关机次数」恒为 0：`/data` 下计数器文件为 root `0600`，`adb shell` 无读权限 → adb 命令公共出口遇 `Permission denied` 自动 `adb root` 后重跑（真机 A5L-A00-A1102 由 0 修正为 1）
- ✅ 计数口径修正：「文件不存在」= 合法 0，「文件存在但读不到」= 判失败，不再把「没读到」显示成 0
- ✅ 新增 4 个回归用例覆盖上述两条

### v1.0.6.2
- ✅ 修复 Linux 机型（C08L / C16L / D16 / D36 / Q910）「主版本」恒为 N/A：改由 SSH 读设备端 `/root/Box/version/version`（真机实测 C16L 取到 7.11.34.0 / 7.10.62.3）
- ✅ Linux 机型跳过 OTA 版本查询（该类型无 OTA 版本，固定显示 N/A），不再白跑一次 SSH
- ✅ 新增 `service/linux_version.py` 与单测 `tests/test_linux_version.py`
- ✅ 工程垃圾清理：`upx/` 打包工具链不再入库，`.gitignore` 增补 `upx/`；本地清理各类缓存与构建产物

### v1.0.6.1
- ✅ 修复工具路径分隔符写死反斜杠的问题（Linux/macOS 上路径失效，CI ubuntu runner 4 个用例失败）
- ✅ 新增 1.0.6.1 发布说明文档，随发布包分发

### v1.0.6.0
- ✅ 设备发现迁移到 UDP 9527 找卡 + MagicPlayer 协议取数，支持发现即补全与后台心跳
- ✅ 任务可控：新增「中断任务」与「继续执行上一个任务」，进度与耗时并入状态栏
- ✅ 并发提升：滑动窗口调度 + 分池并发（协议 16 / adb-SSH 4 / Linux SSH 4 / 截图 16）
- ✅ 离线设备快速跳过与自动补跑，汇总单列「离线未完成」
- ✅ 手动找卡支持单 IP / 区间 / CIDR / 组合，改为使能开关
- ✅ 移除 pandas/numpy，Excel 导出改 openpyxl 直写，打包体积约 32MB
- ✅ 新增 ADB 状态列，展示设备 ADB 开启情况
- ✅ Android 设备 ADB 自动开启，开启后自动回读 MAC/设备名/系统/版本信息
- ✅ 查询流程支持 ADB 并行处理，并新增设备级状态信号
- ✅ 服务层拆分：ADBService / DeviceUtils / ADBDeviceManager / ScreenshotService / DeviceLogService
- ✅ 引入数据模型（OperationResult / DeviceState / MonitorConfig / QueryType）与统一重试装饰器
- ✅ 回补 requirements.txt，统一工程配置与版本号
- ✅ 清理入库的构建产物与运行数据，修正 .gitignore 规则

### v1.0.3.0
- ✅ 设备自动发现和列表管理
- ✅ 多维度实时监控功能
- ✅ 智能错误处理和友好提示
- ✅ Excel数据导出功能
- ✅ 现代化图形界面
- ✅ 完整的打包部署方案
- ✅ 屏幕截图功能，支持对安卓设备进行屏幕截图
- ✅ 自动处理设备未授权问题
- ✅ 监控摘要功能，显示设备状态统计和异常设备列表
- ✅ 统一的输出目录结构，所有文件存储在output文件夹中

### 近期优化
- 密码认证失败提示优化
- 错误日志自动打开功能
- 红色错误消息显示
- 重试机制增强
- 时间差计算优化
- 新增屏幕截图功能，支持对安卓设备进行屏幕截图
- 支持监控时自动截图和手动触发截图
- 按设备ID和时间自动组织截图文件
- 自动处理设备未授权问题，提高截图成功率
- 监控摘要功能，显示设备状态统计和异常设备列表
- 统一的输出目录结构，所有文件存储在output文件夹中
- 修复Excel导出时目录不存在的问题
- 优化打包脚本，减小可执行文件体积

## 📞 技术支持

如遇问题，请检查：
1. 所有必需.exe文件是否齐全
2. 网络连接是否正常
3. 设备密码配置是否正确
4. 查看device_error.txt获取详细错误信息

## 📄 许可证

本项目为深圳市灰度科技股份有限公司内部资产，采用**公司内部使用许可（All Rights Reserved）**，仅授权公司内部人员按职务使用，不对外开源分发。

许可证全文见仓库根目录 [LICENSE](LICENSE)；第三方开源组件许可与声明见 [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES)。

---
**注意**：请确保遵守公司网络安全规定，合理使用设备监控功能。