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
├── installers/  各版本安装包（setup.exe / 绿色版 zip）；latest/ 为指向当前版本的固定入口软链
├── source/      log_monitor.git —— bare git 仓库，项目源码存档（main + tags，经 git push 更新）
├── state/       current / previous 当前版本与回滚目标
├── logs/        publish.log / feed.log / feed_server.pid
└── temp/        发布暂存（发布或失败后清空）
```

## 2. nginx 下载与 feed 服务（8082）

- **nginx 8082 只读站点**：`bin/nginx-log-monitor.conf`，以 **xuanbin 身份**直接运行 `/usr/sbin/nginx -c <conf>`，
  **不需要 sudo**（服务器无 root 账号、Linger=no）。监听 `0.0.0.0:8082`，仅放行 `127.0.0.1` 与 `192.168.0.0/16`，
  不列目录，仅服务 `feed/ releases/ patches/ installers/`，`source/ bin/ state/ logs/ temp/` 与点路径一律 404。
- 常驻：xuanbin 的 crontab 每分钟调用 `bin/feed_watchdog.sh`（开机自启 + 崩溃 1 分钟内拉起），PID 写 `logs/nginx.pid`。
- 启动/恢复：`bash /data/dept/testwork/log_monitor/bin/feed_watchdog.sh`；停服：`kill $(cat logs/nginx.pid)` 并删除 crontab 行。
- 健康检查（Windows 本机）：
  ```powershell
  curl.exe -sS -D- -o NUL http://192.168.1.23:8082/feed/manifest.json          # 200 + Accept-Ranges: bytes (Server: nginx)
  curl.exe -sS -D- -o NUL -H "Range: bytes=0-99" http://192.168.1.23:8082/feed/manifest.json   # 206 + Content-Range
  ```
- 下载直链（feed 当前发布物 `1.0.7.5`；旧版本文件继续保留在 `installers/` 便于回滚）：
  - **最新安装版（推荐，固定入口）**：`http://192.168.1.23:8082/installers/latest/setup.exe`（当前指向 `log_monitor-1.0.7.5-setup.exe`）
  - **最新绿色版 ZIP（固定入口）**：`http://192.168.1.23:8082/installers/latest/log_monitor_win64.zip`（当前指向 `log_monitor_1.0.7.5_win64.zip`）
  - 版本化直链：`http://192.168.1.23:8082/installers/log_monitor-1.0.7.5-setup.exe`、`http://192.168.1.23:8082/installers/log_monitor_1.0.7.5_win64.zip`
  - 增量包：`http://192.168.1.23:8082/patches/1.0.7.4__1.0.7.5.zip`（另提供 `1.0.7.1__1.0.7.5.zip`、`1.0.7.2__1.0.7.5.zip`）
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
  用 `deploy/server/manifest_gen.py <release树> <ver> <临时manifest> --root <临时目录> --base <旧版本> --base-manifest <基线清单> --changes <临时changes> --patch --patch-dir <输出目录> --patch-rel patches/<旧版本>__<ver>.zip` 生成增量包，再上传到服务端 `patches/`（1.0.7.5 已补 `1.0.7.1__1.0.7.5.zip`、`1.0.7.2__1.0.7.5.zip`；主基线 `1.0.7.4__1.0.7.5.zip` 随发布自动生成）。
- 首次发布/同版重发：`--base none` 或 `--base <更早版本>`（自动 base == 本次版本会直接报错）。
- 当前状态（2026-12-25）：`state/current=1.0.7.5`、`state/previous=1.0.7.4`，`releases/` 保留 `1.0.7.0`、`1.0.7.1`、`1.0.7.4`、`1.0.7.5`；`installers/` 同时保留各版本安装包，`latest/` 指向 `1.0.7.5`。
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
  源码存档已推送 `main` 与全部本地 tag（`v1.0.7.5` 已重指到 1.0.7.5 修复提交并三端强制更新）。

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
  .venv\Scripts\python.exe installer\build_installer.py   # 产物 temp_work\_installer_out\log_monitor-1.0.7.5-setup.exe
  ```
  用户级安装到 `%LOCALAPPDATA%\Programs\log_monitor`（保证程序目录可写以支撑增量更新），含开始菜单/桌面快捷方式与卸载项；
  卸载仅按可执行文件路径归属停止本安装目录进程，并询问是否删除 `output/` 等运行数据（`/DELETEDATA=1` 强制删、`/KEEPDATA=1` 强制保留）。
- 发布时带安装版：`python deploy/publish_to_server.py --setup-exe temp_work\_installer_out\log_monitor-1.0.7.5-setup.exe`。

## 8. 已验证 / 未覆盖

已验证（2026-12-25，1.0.7.5 发布时实测）：

- 构建与干净目录自检：`build_release.py --check-only` 在 `PYTHONIOENCODING=cp1252` 下正常输出 `[ok] 版本一致: 1.0.7.5`（exit 0）；`release/SHA256SUMS.txt` 42 个文件校验通过，zip 43 条目与清单一致；`log_monitor.exe` 与 `setup.exe` 文件属性版本 1.0.7.5；随包 `tools/bin/adb.exe` 可执行；干净目录启动等待 16 秒（自动更新检查执行完成）后关窗，`output/logs/app.log` 无 Traceback。
- 发布与增量：`state/current=1.0.7.5`、`state/previous=1.0.7.4`，`feed/releases.json` 含 4 个版本；`verify_feed.sh` 通过（43 文件 size/sha256 全部一致）；`changes_1.0.7.5.json` 以 1.0.7.4 为基线（+2 ~7 -1，download_count=9）；三份增量包 `1.0.7.1/1.0.7.2/1.0.7.4__1.0.7.5.zip` HTTP 下载大小与 sha256 均与本地生成一致。
- 真实升级 E2E（1.0.7.4 → 1.0.7.5）：旧版 exe 自动检查并下载 `changes_1.0.7.5.json` 列出的 9 个变化文件到 `.update_state/stage/1.0.7.5`；重启应用后 `state.json` 版本 1.0.7.5、exe 版本 1.0.7.5；再次启动标题 `设备监控系统 V1.0.7.5`，43 个清单文件 size/sha256 全部一致，自动检查日志显示「当前版本 1.0.7.5 已是最新」，`app.log` 无 Traceback。
- nginx 8082：配置不含版本号；`nginx -t` 通过后 reload，master PID 不变、连续 54 次 HTTP 请求全部 200 无中断；`/feed/manifest.json`、`/feed/changes_1.0.7.5.json`、`/feed/releases.json`、`/releases/1.0.7.5/<path>` 43 文件、3 个增量包、`/installers/latest/setup.exe` 与 `/installers/latest/log_monitor_win64.zip` 逐个大小与 sha256 一致。
- pytest：`621 passed, 1 skipped`（含新增 CI 非 UTF-8 控制台输出与更新检查线程关窗生命周期回归）；pylint errors-only 通过。
- 三端推送：`main` 与 `v1.0.7.5` 已推送 GitHub、Gitee、192.168.1.23 bare 仓并经 `ls-remote` 核对一致。
- watchdog：nginx 进程由 crontab `* * * * * /data/dept/testwork/log_monitor/bin/feed_watchdog.sh >/dev/null 2>&1` 保活。

未覆盖：

- 默认未启用 manifest 签名与 token（内网使用）；需要验签时生成 Ed25519 密钥对、服务端 `--sign` 并在客户端配置 `public_key_path`。
- 运行中的 exe 替换需重启软件；未做热替换。
