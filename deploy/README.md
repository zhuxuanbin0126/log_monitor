# log_monitor 内部分发与在线更新服务（192.168.1.23）

服务器端目录 `/data/dept/testwork/log_monitor`，`xuanbin` 身份（无 root、无 sudo）。
只读 feed 服务监听 **8082**（8080 属 SerialAdbVueUpdate、8081 属 Asynchronous_Tool，不动）。

## 1. 服务器目录

```
/data/dept/testwork/log_monitor/
├── bin/         feed_server.py / manifest_gen.py / publish_release.sh / verify_feed.sh / rollback.sh / feed_watchdog.sh
├── feed/        manifest.json（当前版本清单）、changes_<ver>.json（增量清单）、releases.json（历史版本索引）
├── releases/    <version>/ 每个版本的完整文件树（历史版本永久保留，回滚不删）
├── patches/     <base>__<version>.zip 只含 added+changed 文件的增量包
├── installers/  各版本安装包（setup.exe / 绿色版 zip）；历史版本归档在 <版本>/ 子目录、既有原始产物保留顶层；latest/ 为指向当前版本的固定入口软链
├── site/        对外下载主页静态宿主：index.html、latest.json、installers_site/index.html（deploy/publish_download_site.py 生成）
├── source/      log_monitor.git —— bare git 仓库，项目源码存档（main + tags，经 git push 更新）
├── state/       current / previous 当前版本与回滚目标
├── logs/        publish.log / feed.log / feed_server.pid
└── temp/        发布暂存（发布或失败后清空）
```

## 2. nginx 下载与 feed 服务（8082）

- **nginx 8082 只读站点**：`bin/nginx-log-monitor.conf`，以 **xuanbin 身份**直接运行 `/usr/sbin/nginx -c <conf>`，
  **不需要 sudo**（服务器无 root 账号、Linger=no）。监听 `0.0.0.0:8082`，仅放行 `127.0.0.1` 与 `192.168.0.0/16`，
  提供下载主页 `/`、机读清单 `/latest.json`、`/installers/`（生成页 + 子目录 autoindex）、`/patches/`（autoindex 目录浏览）、
  `feed/ releases/` 只读直链；`site/ source/ bin/ state/ logs/ temp/` 与点路径一律 404。
- 常驻：xuanbin 的 crontab 每分钟调用 `bin/feed_watchdog.sh`（开机自启 + 崩溃 1 分钟内拉起），PID 写 `logs/nginx.pid`。
- 启动/恢复：`bash /data/dept/testwork/log_monitor/bin/feed_watchdog.sh`；停服：`kill $(cat logs/nginx.pid)` 并删除 crontab 行。
- 健康检查（Windows 本机）：
  ```powershell
  curl.exe -sS -D- -o NUL http://192.168.1.23:8082/feed/manifest.json          # 200 + Accept-Ranges: bytes (Server: nginx)
  curl.exe -sS -D- -o NUL -H "Range: bytes=0-99" http://192.168.1.23:8082/feed/manifest.json   # 206 + Content-Range
  ```
- 对外下载入口（2026-12-29 新增，**复用本项目现有 8082 站点与端口**，未新开端口、未覆盖 Asynchronous_Tool 的 8085；
  服务器 8080/8081/8085/8090 已被其他项目占用，8082 本来就是本项目专用站点）：
  - **下载主页（浅紫主题）**：`http://192.168.1.23:8082/`（左侧版本导航 + 下载总览/全部文件/版本详情/增量包/SHA256 指南）
  - **安装包与版本文件页**：`http://192.168.1.23:8082/installers/`（生成页，默认展示全部版本文件表，可切版本）
  - **增量包目录浏览**：`http://192.168.1.23:8082/patches/`（nginx autoindex；`/installers/latest/` 等子目录亦可浏览）
  - **机读清单 `latest.json`**：`http://192.168.1.23:8082/latest.json`（字段结构与 Asynchronous_Tool 8085 对齐）
  - 生成/发布脚本与以后发版步骤见第 9 节；nginx 配置不含版本号，发版无需改配置。
- 下载直链（feed 当前发布物 `1.0.7.6`；旧版本文件继续保留在 `installers/` 便于回滚）：
  - **最新安装版（推荐，固定入口）**：`http://192.168.1.23:8082/installers/latest/setup.exe`（当前指向 `log_monitor-1.0.7.6-setup.exe`）
  - **最新绿色版 ZIP（固定入口）**：`http://192.168.1.23:8082/installers/latest/log_monitor_win64.zip`（当前指向 `log_monitor_1.0.7.6_win64.zip`）
  - 版本化直链：`http://192.168.1.23:8082/installers/log_monitor-1.0.7.6-setup.exe`、`http://192.168.1.23:8082/installers/log_monitor_1.0.7.6_win64.zip`
  - 增量包：`http://192.168.1.23:8082/patches/1.0.7.5__1.0.7.6.zip`（另提供 `1.0.7.1__1.0.7.6.zip`、`1.0.7.2__1.0.7.6.zip`、`1.0.7.4__1.0.7.6.zip`）
- 「最新」下载路径维护：`installers/latest/` 是普通目录，内含两个软链 `setup.exe`、`log_monitor_win64.zip`，分别指向 `../log_monitor-<ver>-setup.exe` 与 `../log_monitor_<ver>_win64.zip`。
  nginx 配置只映射 `installers/` 目录，**不含版本号**；`deploy/publish_to_server.py` 发布时自动 `ln -sfn` 重指这两个软链，`rollback.sh` 回滚 feed 时按目标版本同名安装包同步重指。
  **以后发版无需修改 nginx 配置，也不用改任何硬编码版本号**：按第 4 节执行 `build_release.py` → `build_installer.py` → `publish_to_server.py --setup-exe ...`（务必带 `--setup-exe`；未带时脚本会移除 `latest/setup.exe`，避免指向旧版）。
  手动回滚下载入口示例（旧版本文件仍在 `installers/` 时）：
  ```bash
  ssh xuanbin@192.168.1.23 "ln -sfn ../log_monitor-1.0.7.4-setup.exe /data/dept/testwork/log_monitor/installers/latest/setup.exe && ln -sfn ../log_monitor_1.0.7.4_win64.zip /data/dept/testwork/log_monitor/installers/latest/log_monitor_win64.zip"
  ```
- 可选升级为系统级 root nginx（需要你在终端执行 sudo）：把 `bin/nginx-log-monitor.conf` 的 server 段拷进
  `/etc/nginx/conf.d/log-monitor-feed.conf`，先停掉 xuanbin 的 nginx 并删除 crontab 行，再 `sudo nginx -t && sudo nginx -s reload`。

## 3. 在线 / 增量更新契约

| 用途 | URL |
|---|---|
| 当前清单 | `http://192.168.1.23:8082/feed/manifest.json` |
| 增量清单 | `http://192.168.1.23:8082/feed/changes_<version>.json` |
| 版本文件 | `http://192.168.1.23:8082/releases/<version>/<path>` |
| 增量包 | `http://192.168.1.23:8082/patches/<base>__<version>.zip` |
| 历史版本索引 | `http://192.168.1.23:8082/feed/releases.json` |
| 基线安装包 | `http://192.168.1.23:8082/installers/log_monitor_<version>_win64.zip` |
| 最新安装版 | `http://192.168.1.23:8082/installers/latest/setup.exe` |
| 最新绿色版 | `http://192.168.1.23:8082/installers/latest/log_monitor_win64.zip` |

- `manifest.json`：`schema:1, app:"log_monitor", version, generated_at, file_count, files[{path,size,sha256}], patch?`。
- 客户端增量流程：读 manifest → 与本地文件 size/sha256 比对（或读 `changes_<version>.json` 的 added/changed/removed）→ 只下载变化文件 → 校验 sha256 → 重启时应用。
- 只读服务只放行 `feed/ releases/ patches/ installers/` 四个顶层目录；`source/ bin/ state/ logs/ temp/` 与目录列表一律 404。
- 支持 `HEAD`、`Range`（206/416）；可选 `--token-file` 启用 `X-Feed-Token`（当前未启用，与参考项目 8081 现状一致）。
- 客户端自 1.0.7.1 起已接入 `business/update/` 更新器（1.0.7.2 起启动自动检查并后台下载，重启应用生效）：
  发布新版本并翻转 `feed/manifest.json` 后，旧客户端下次启动自动检查并升级。

## 4. 发布新版本（版本发放）

> **发版只需改哪一处**：只改 `config.py` 的 `VERSION` 与 `version_info.txt` 的 `filevers/prodvers/FileVersion/ProductVersion`（两处必须一致，`build_release.py --check-only` 与 pytest 会拦截不一致）；**不需要改 nginx 配置或任何下载直链**——`installers/latest/` 两个固定入口由发布/回滚脚本自动 `ln -sfn` 重指。

```powershell
# 1) 改版本：config.py 的 VERSION 与 version_info.txt 同步，然后校验
.venv\Scripts\python.exe tools\build_release.py --check-only
# 2) 重新构建 release/（exe + 文档 + tools + SHA256SUMS.txt + zip）
.venv\Scripts\python.exe tools\build_release.py
# 3) 构建安装版（输出 temp_work\_installer_out\log_monitor-<ver>-setup.exe）
.venv\Scripts\python.exe installer\build_installer.py
# 4) 发布到 192.168.1.23（自动取服务器 state/current 作基线 -> 生成 changes + patch -> 上传 zip/setup -> 更新 latest 软链 -> verify_feed -> HTTP 核对）
.venv\Scripts\python.exe deploy\publish_to_server.py --dry-run   # 先看清单
.venv\Scripts\python.exe deploy\publish_to_server.py
```

- 脚本：`deploy/publish_to_server.py`。上传 `release/`（自动排除 `__pycache__`、`*.pyc`、根下 `setup.exe`/`CHECKSUMS.txt`），
  顶层 zip 去 `installers/`，安装版 `--setup-exe` 缺省自动取 `temp_work/_installer_out/log_monitor-<version>-setup.exe`；
  调服务端 `bin/publish_release.sh <ver> <incoming> --base <state/current> --patch`；
  更新 `installers/latest/` 软链后调 `verify_feed.sh` 并用 HTTP 核对 manifest 的 version 与文件集。
- 下载直链写法：固定入口只写 `.../installers/latest/setup.exe` 与 `.../installers/latest/log_monitor_win64.zip`（不带版本号，发版自动指到最新；旧版本安装包保留在 `installers/log_monitor-<ver>-setup.exe`、`installers/log_monitor_<ver>_win64.zip` 供版本化直链/回滚）；feed 清单固定 `.../feed/manifest.json`、`.../feed/changes_<ver>.json`、`.../feed/releases.json`，版本文件 `.../releases/<ver>/<path>`，增量包 `.../patches/<base>__<ver>.zip`。
- 多基线增量包：默认只按 `state/current` 生成一套 `changes_<ver>.json` 与 `patches/<base>__<ver>.zip`；需要覆盖更早基线时，
  用 `deploy/server/manifest_gen.py <release树> <ver> <临时manifest> --root <临时目录> --base <旧版本> --base-manifest <基线清单> --changes <临时changes> --patch --patch-dir <输出目录> --patch-rel patches/<旧版本>__<ver>.zip` 生成增量包，再上传到服务端 `patches/`（1.0.7.6 按基线 `1.0.7.1`、`1.0.7.2`、`1.0.7.4`、`1.0.7.5` 各生成一份；主基线 `1.0.7.5__1.0.7.6.zip` 随发布自动生成）。
- 首次发布/同版重发：`--base none` 或 `--base <更早版本>`（自动 base == 本次版本会直接报错）。
- 当前状态（2026-12-31）：`state/current=1.0.7.6`、`state/previous=1.0.7.5`，`releases/` 保留 `1.0.7.0`、`1.0.7.1`、`1.0.7.4`、`1.0.7.5`、`1.0.7.6`；`installers/` 同时保留各版本安装包，`latest/` 指向 `1.0.7.6`。
- 回滚（只改 feed 指针，不删 releases；同时把 `installers/latest/` 软链重指到目标版本的同名安装包，目标缺失则移除对应软链；回滚后请再跑 verify）：
  ```powershell
  ssh xuanbin@192.168.1.23 "bash /data/dept/testwork/log_monitor/bin/rollback.sh 1.0.7.4"
  ssh xuanbin@192.168.1.23 "bash /data/dept/testwork/log_monitor/bin/verify_feed.sh"
  ```
- 发布脚本改动 `deploy/server/*` 后同步到服务器 `bin/`（`rollback.sh` 等与发布/回滚/nginx 相关脚本需保持一致）。
- nginx 配置不硬编码版本号，只映射 `installers/` 目录；`installers/latest/` 的两个软链由发布/回滚脚本维护；改配置后 `nginx -t -c <conf>` 再 `/usr/sbin/nginx -c <conf> -s reload`（reload 不中断服务）。

## 5. 源码存档与三端推送

- 源码存档：`/data/dept/testwork/log_monitor/source/log_monitor.git`（bare）。本地 remote `server` 指向它：
  `ssh://xuanbin@192.168.1.23/data/dept/testwork/log_monitor/source/log_monitor.git`。
- 三端推送：`github`、`gitee`、`server` 三个 remote 的 pushurl 都配成同一组三个地址
  （GitHub → Gitee → 192.168.1.23）。因此任意一种推送都会三端一起更新：
  ```powershell
  git push                 # 推送当前分支到 github + gitee + server
  git push github main     # 同上；git push gitee main / git push server main 同效
  git push --tags          # 标签同样三端更新
  git push --dry-run       # 干跑核对：三端各一条 Everything up-to-date
  ```
- 认证：专用 ed25519 密钥 `C:\Users\Administrator\.ssh\log_monitor_release_ed25519`（私钥只在本机，禁止入库/提交）；
  公钥在服务器 `xuanbin` 的 `~/.ssh/authorized_keys`（注释 `log-monitor-release`）；
  本机 `~/.ssh/config` 的 `Host 192.168.1.23` 段指定 User xuanbin 与该 IdentityFile。
- 注意：push 只带已提交历史；当前 deploy/ 下的脚本与测试需按正常流程 commit 后才会进入 server 源码存档。
  源码存档已推送 `main` 与全部本地 tag（当前版本 tag `v1.0.7.6` 已三端推送并经 `ls-remote` 核对一致）。

## 6. 首次部署 / 恢复

服务器 `bin/` 下的脚本源文件在本目录 `deploy/server/`，修改后重新上传并执行：
```bash
# 以 xuanbin 上传 deploy/server/* 到 /data/dept/testwork/log_monitor/bin/ 后：
bash /data/dept/testwork/log_monitor/bin/bootstrap_server.sh   # 建目录/初始化 bare 仓/写 crontab/拉起 feed
```
- 若换机或密钥丢失：重新 `ssh-keygen -t ed25519 -N '' -f ~/.ssh/log_monitor_release_ed25519 -C log-monitor-release`，
  把 `.pub` 追加到 xuanbin 的 `~/.ssh/authorized_keys`，并保留本机 `~/.ssh/config` 的 Host 段。
- 服务器 **不要** 手动改 `state/current`、`feed/manifest.json`；一律走 publish / rollback 脚本。

## 7. 客户端更新器与安装/卸载

- 客户端模块 `business/update/`（零 Qt、仅标准库 + 已有 cryptography）：启动检查并后台下载变化文件、Range 断点续传、
  sha256 校验、磁盘预检、journal 应用与失败回滚、异常中断恢复、可选 Ed25519 验签与 `X-Feed-Token`；
  1.0.7.2 起移除「帮助 → 检查更新...」手动入口，改为启动后自动检查并后台下载（失败静默）。更新在下次启动最早处（`main.py` 调 `apply_pending_update`）应用，重启生效。
- 本地配置 `.update_state/update-settings.json`（属禁覆盖层），环境变量前缀 `LOG_MONITOR_UPDATE_*`。
- 安装版 `installer/build_installer.py` + `installer/log_monitor.iss`（Inno Setup 6）：
  ```powershell
  .venv\Scripts\python.exe installer\build_installer.py   # 产物 temp_work\_installer_out\log_monitor-1.0.7.6-setup.exe
  ```
  用户级安装到 `%LOCALAPPDATA%\Programs\log_monitor`（保证程序目录可写以支撑增量更新），含开始菜单/桌面快捷方式与卸载项；
  卸载仅按可执行文件路径归属停止本安装目录进程，并询问是否删除 `output/` 等运行数据（`/DELETEDATA=1` 强制删、`/KEEPDATA=1` 强制保留）。
- 发布时带安装版：`python deploy/publish_to_server.py --setup-exe temp_work\_installer_out\log_monitor-1.0.7.6-setup.exe`。

## 8. 已验证 / 未覆盖

已验证（2026-12-31，1.0.7.6 发布前门禁）：

- 本地门禁：`compileall` 通过；`pytest tests` 654 passed, 1 skipped；`pylint --errors-only` 通过（exit 0）；`tools\build_release.py --check-only` 输出 `[ok] 版本一致: 1.0.7.6`。
- 三处截图收口：Linux 截图加入 `LINUX_PROTOCOL_ONLY_TYPES`（派发前不再 SSH 预检）；删除 `ui/control_panel.py` 写死的截图支持机型清单及判定函数，统一改用 `business/screenshot_service.py` 能力函数；通信管理弹窗/日志/面板文案更新为「10001（Android 设备 / Linux 截图）」事实口径。
- 工作区纳入本版：H8 全插件下发修复、Linux 节目插件支持面与精确拒绝提示、节目回读等待适配固件重启（45×1.0s）、Linux 截图片机协议链路（TCP 10001 HSDKProtocol GetScreenshot2）与 `device_info.json` 截图能力字段；下载主页生成脚本 `deploy/publish_download_site.py`、`deploy/history_sources.json` 与 `deploy/server/nginx-log-monitor.conf` 更新。

已验证（2026-12-25，1.0.7.5 发布时实测，作为历史记录保留）：

- 构建与干净目录自检：`build_release.py --check-only` 在 `PYTHONIOENCODING=cp1252` 下正常输出 `[ok] 版本一致: 1.0.7.5`（exit 0）；`release/SHA256SUMS.txt` 42 个文件校验通过，zip 43 条目与清单一致；`log_monitor.exe` 与 `setup.exe` 文件属性版本 1.0.7.5；随包 `tools/bin/adb.exe` 可执行；干净目录启动等待 16 秒（自动更新检查执行完成）后关窗，`output/logs/app.log` 无 Traceback。
- 发布与增量：`state/current=1.0.7.5`、`state/previous=1.0.7.4`，`feed/releases.json` 含 4 个版本；`verify_feed.sh` 通过（43 文件 size/sha256 全部一致）；`changes_1.0.7.5.json` 以 1.0.7.4 为基线（+2 ~7 -1，download_count=9）；三份增量包 `1.0.7.1/1.0.7.2/1.0.7.4__1.0.7.5.zip` HTTP 下载大小与 sha256 均与本地生成一致。
- 真实升级 E2E（1.0.7.4 → 1.0.7.5）：旧版 exe 自动检查并下载 `changes_1.0.7.5.json` 列出的 9 个变化文件到 `.update_state/stage/1.0.7.5`；重启应用后 `state.json` 版本 1.0.7.5、exe 版本 1.0.7.5；再次启动标题 `设备监控系统 V1.0.7.5`，43 个清单文件 size/sha256 全部一致，自动检查日志显示「当前版本 1.0.7.5 已是最新」，`app.log` 无 Traceback。
- nginx 8082：配置不含版本号；`nginx -t` 通过后 reload，master PID 不变、连续 54 次 HTTP 请求全部 200 无中断；`/feed/manifest.json`、`/feed/changes_1.0.7.5.json`、`/feed/releases.json`、`/releases/1.0.7.5/<path>` 43 文件、3 个增量包、`/installers/latest/setup.exe` 与 `/installers/latest/log_monitor_win64.zip` 逐个大小与 sha256 一致。
- 下载主页与 latest.json（2026-12-29）：`deploy/publish_download_site.py` 全链路 HTTP 实测 22 条链接 / 15 个文件 0 错误（状态码、大小、SHA256 与本地/服务器/页面/latest.json 一致，Range 206）；nginx `-t` 通过后 reload master PID 不变、期间 8082 与 8085 连续请求均 100% 成功；1280/1920 宽度无横向溢出与裁切；详见第 9 节与 `deploy/evidence/`。
- pytest：`629 passed, 1 skipped`（含新增下载主页/历史版本清单与页面回归）；pylint errors-only 通过。
- 三端推送：`main` 与 `v1.0.7.5` 已推送 GitHub、Gitee、192.168.1.23 bare 仓并经 `ls-remote` 核对一致。
- watchdog：nginx 进程由 crontab `* * * * * /data/dept/testwork/log_monitor/bin/feed_watchdog.sh >/dev/null 2>&1` 保活。

未覆盖：

- 默认未启用 manifest 签名与 token（内网使用）；需要验签时生成 Ed25519 密钥对、服务端 `--sign` 并在客户端配置 `public_key_path`。
- 运行中的 exe 替换需重启软件；未做热替换。

## 9. 对外下载主页与 latest.json（浅紫主题，2026-12-29）

- 实现：`deploy/publish_download_site.py`（仓内脚本，纳入版本管理；测试 `tests/test_download_site.py`）。
  生成并原子发布服务器 `ROOT/site/` 下 `index.html`、`installers_site/index.html`、`latest.json`；nginx 8082 配置
  `deploy/server/nginx-log-monitor.conf` 负责映射 `/`、`/index.html`、`/latest.json`、`/installers/`（生成页 + autoindex）
  与 `/patches/`（autoindex）。版式对齐 Asynchronous_Tool 8085（左侧固定导航 + 下载总览/全部文件表/各版本详情/增量包/SHA256 指南），
  主题色改浅紫（主色 `#7c5cc4`、品牌头 `#6f4fc4`、悬停/表头/按钮同色系，中文字体 Microsoft YaHei 正常渲染）。
- `latest.json` 字段结构与 Asynchronous_Tool 8085 一致：
  `schema / version / previous / generated_at / public_base / feed_base_url / installer / portable_zip / patch`，
  三个条目均含 `name / rel / url / size / size_mb / sha256`；当前 `public_base` 与 `feed_base_url` 均为 `http://192.168.1.23:8082`。
  另新增 `history` 历史版本数组（不影响当前版本字段语义）：每项含
  `version / date / tag / source / source_note / sources{installer,portable_zip} / installer / portable_zip / missing`，
  其中安装包/绿色包条目结构与当前版本一致（不存在时为 `null`，并在 `missing` 写明原因）。
- 历史版本来源标注：`deploy/history_sources.json`（只存版本号/tag/来源文案/缺失原因，不存哈希）；
  当前归档 7 个历史版本：1.0.6.0/1.0.6.2/1.0.6.3（按 tag 重编，非原始发布产物，无安装版）、
  1.0.7.0（原始产物服务器已有，无安装版）、1.0.7.1（原始产物服务器已有）、
  1.0.7.2（setup 为本地留存原始产物；绿色包按 tag v1.0.7.2 重编）、1.0.7.4（原始产物服务器已有）。
  历史产物在服务器 `installers/<版本>/`，本地副本镜像在 `temp_work/history_artifacts/installers/`（供脚本逐项核对）。
- 数据可信链路（全部现场计算，禁止手填）：
  1. 本地重算 `release/log_monitor_<ver>_win64.zip`、`temp_work/_installer_out/log_monitor-<ver>-setup.exe`、
     `temp_work/*/patches_out/*__<ver>.zip` 以及 `temp_work/history_artifacts/` 下全部历史产物的大小与 SHA256；
  2. SSH 读取服务器 `state/current|previous`、`feed/releases.json`、`installers/`（含 `<版本>/` 子目录）、`patches/`
     全部落盘文件的大小与 SHA256，与本地重算值逐项核对（缺失/不一致直接失败退出，不生成页面）；主基线增量包再与
     `feed/manifest.json` 的 `patch` 字段核对；
  3. 只列出服务器磁盘真实存在的产物并渲染页面与 `latest.json`（1.0.7.6 发版后自动列出 9 个版本：1.0.7.6 当前版 + 8 个历史版本
     的安装包/绿色包与全部 10 个增量包，历史版本永久保留入口）；
  4. tar 流原子上传服务器 `ROOT/site/`，纯静态替换，**无需 reload nginx**；
  5. 默认执行全链路 HTTP 校验：主页、`latest.json`、`/installers/`、`/patches/`、页面全部链接与 18 个版本化/历史文件
     + 2 个 `installers/latest/` 固定入口（共 20 个下载文件）逐个 GET，核对状态码 200、大小、SHA256 与本地文件、
     服务器落盘文件、页面展示值、`latest.json` 四处一致，并校验 Range 206 与目录浏览（`/installers/<版本>/`、
     `/installers/latest/`、`/patches/`）。
- 以后发版（按第 4 节完成 `build_release.py` → `build_installer.py` → `publish_to_server.py` 后，只改版本号即可重出页面与清单）：
  ```powershell
  .venv\Scripts\python.exe deploy\publish_download_site.py
  # 需要留存校验证据时：
  .venv\Scripts\python.exe deploy\publish_download_site.py --evidence-dir deploy\evidence
  # 仅本地预览渲染、不上传：
  .venv\Scripts\python.exe deploy\publish_download_site.py --skip-upload --output-dir temp_work\download_site
  ```
  - 版本号默认取 `config.py` 的 `VERSION`，并要求服务器 `state/current` 一致；`previous` 取服务器 `state/previous`；
    历史版本清单自动从服务器 `installers/`、`patches/` 与 `feed/releases.json` 发现；**发版无需改 nginx 配置，也不用手工改 HTML**。
  - 新增版本时在 `CHANGELOG.md` 补 `## v<ver> (YYYY-MM-DD)` 段落（页面用它生成发布日期与 Release notes；缺失时安全降级“暂未归档”）。
  - 如修改了 `deploy/server/nginx-log-monitor.conf`：上传到服务器 `ROOT/bin/nginx-log-monitor.conf` 后先
    `/usr/sbin/nginx -t -c /data/dept/testwork/log_monitor/bin/nginx-log-monitor.conf` 通过，再
    `/usr/sbin/nginx -c /data/dept/testwork/log_monitor/bin/nginx-log-monitor.conf -s reload`；不要改 pid 路径（看门狗按它保活）。
- 验收证据（2026-12-29，位于 `deploy/evidence/`）：
  - `history_inventory.json`（版本 × 来源清单：tag/GitHub/Gitee/服务器/本地盘点、逐版本原始产物或按 tag 重编标注、
    解包/SHA256SUMS/文件版本号校验、上传与服务器落盘重算哈希、feed/releases.json 新增前后、`state/current` 仍为 1.0.7.6 的哈希核对）。
  - `http_verification.json`（27 条页面链接 / 20 个下载文件逐个 HTTP 实测：18 个版本化/历史文件 + 2 个 latest 固定入口，
    状态码 200、大小与 SHA256 与本地/服务器/页面/latest.json（含 history 数组）四处一致，7 个目录浏览页 200，Range 206）；
    附带抓取结果 `served_index.html`、`served_latest.json`、`served_patches_index.html`。
  - `reload_verification.json`（`nginx -t` 通过后 reload：master PID 3862348 不变、worker 38679→160948；期间
    8082 连续 95 次请求 100% 成功、8085 连续 82 次请求 100% 成功；Asynchronous_Tool master 2880352 与 workers 3138177/3138178 不变）。
  - `layout_report.json` 与 `homepage_1280.png`、`homepage_1920.png`、`homepage_full_1280.png`、`homepage_full_1920.png`、
    `files_1280.png`、`files_1920.png`、`history_1280.png`、`history_1920.png`、`patches_1280.png`、`patches_1920.png`
    （1280/1920 宽度无横向溢出、无裁切，中文字体正常）。
  - 实测入口：主页 `http://192.168.1.23:8082/`、`latest.json`、安装包/绿色 zip、历史版本归档、6 个增量包、`/installers/`、`/patches/` 全部 200。
