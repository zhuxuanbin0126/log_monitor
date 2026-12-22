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
├── installers/  基线全量安装包（当前 log_monitor_1.0.7.0_win64.zip）
├── source/      log_monitor.git —— bare git 仓库，项目源码存档（main + tags，经 git push 更新）
├── state/       current / previous 当前版本与回滚目标
├── logs/        publish.log / feed.log / feed_server.pid
└── temp/        发布暂存（发布或失败后清空）
```

## 2. feed 服务

- 进程：`/usr/bin/python3 bin/feed_server.py --root /data/dept/testwork/log_monitor --port 8082 --bind 0.0.0.0`
- 常驻：xuanbin 的 crontab 每分钟调用 `bin/feed_watchdog.sh`（开机自启 + 崩溃 1 分钟内拉起）。
  服务器 `Linger=no`，用户级 systemd 会在登录会话结束被回收，因此不用 `systemctl --user`；也未走 sudo。
- 健康检查（Windows 本机）：
  ```powershell
  curl.exe -sS -D- -o NUL http://192.168.1.23:8082/feed/manifest.json          # 200 + Accept-Ranges: bytes
  curl.exe -sS -D- -o NUL -H "Range: bytes=0-99" http://192.168.1.23:8082/feed/manifest.json   # 206 + Content-Range
  ```
- 停止/查看：`ssh xuanbin@192.168.1.23 "cat /data/dept/testwork/log_monitor/logs/feed_server.pid"`；
  杀该 PID 后 watchdog 会再拉起；要长期停服需先 `crontab -e` 删掉 feed_watchdog 行。
- 可选升级为 root 级 systemd：`deploy/server/log-monitor-feed.service`（命令见文件头注释；装完删掉 crontab 行）。

## 3. 在线 / 增量更新契约

| 用途 | URL |
|---|---|
| 当前清单 | `http://192.168.1.23:8082/feed/manifest.json` |
| 增量清单 | `http://192.168.1.23:8082/feed/changes_<version>.json` |
| 版本文件 | `http://192.168.1.23:8082/releases/<version>/<path>` |
| 增量包 | `http://192.168.1.23:8082/patches/<base>__<version>.zip` |
| 历史版本索引 | `http://192.168.1.23:8082/feed/releases.json` |
| 基线安装包 | `http://192.168.1.23:8082/installers/log_monitor_<version>_win64.zip` |

- `manifest.json`：`schema:1, app:"log_monitor", version, generated_at, file_count, files[{path,size,sha256}], patch?`。
- 客户端增量流程：读 manifest → 与本地文件 size/sha256 比对（或读 `changes_<version>.json` 的 added/changed/removed）→ 只下载变化文件 → 校验 sha256。
- 只读服务只放行 `feed/ releases/ patches/ installers/` 四个顶层目录；`source/ bin/ state/ logs/ temp/` 与目录列表一律 404。
- 支持 `HEAD`、`Range`（206/416）；可选 `--token-file` 启用 `X-Feed-Token`（当前未启用，与参考项目 8081 现状一致）。
- 当前 **log_monitor 客户端尚未接入更新器**：本部署提供在线/增量更新所需的服务端清单与文件分发；
  发布新版本不会自动让已分发客户端升级，客户端接入是后续独立工作。

## 4. 发布新版本（版本发放）

```powershell
# 1) 改版本：config.py 的 VERSION 与 version_info.txt 同步，然后校验
.venv\Scripts\python.exe tools\build_release.py --check-only
# 2) 重新构建 release/（exe + 文档 + tools + SHA256SUMS.txt + zip）
.venv\Scripts\python.exe tools\build_release.py
# 3) 发布到 192.168.1.23（自动取服务器 state/current 作基线 -> 生成 changes + patch -> verify_feed -> HTTP 核对）
.venv\Scripts\python.exe deploy\publish_to_server.py --dry-run   # 先看清单
.venv\Scripts\python.exe deploy\publish_to_server.py
```

- 脚本：`deploy/publish_to_server.py`。上传 `release/`（自动排除 `__pycache__`、`*.pyc`、顶层 zip），
  顶层 zip 去 `installers/`；调服务端 `bin/publish_release.sh <ver> <incoming> --base <state/current> --patch`；
  再调 `verify_feed.sh` 并用 HTTP 核对 manifest 的 version 与文件集。
- 首次发布/同版重发：`--base none` 或 `--base <更早版本>`（自动 base == 本次版本会直接报错）。
- 回滚（只改 feed 指针，不删 releases；回滚后请再跑 verify）：
  ```powershell
  ssh xuanbin@192.168.1.23 "bash /data/dept/testwork/log_monitor/bin/rollback.sh 1.0.7.0"
  ssh xuanbin@192.168.1.23 "bash /data/dept/testwork/log_monitor/bin/verify_feed.sh"
  ```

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
  首次存档已推送 `main`（f63b112）与全部本地 tag（stable-2026-10-19、v1.0.6.0/6.2/6.3）。

## 6. 首次部署 / 恢复

服务器 `bin/` 下的脚本源文件在本目录 `deploy/server/`，修改后重新上传并执行：
```bash
# 以 xuanbin 上传 deploy/server/* 到 /data/dept/testwork/log_monitor/bin/ 后：
bash /data/dept/testwork/log_monitor/bin/bootstrap_server.sh   # 建目录/初始化 bare 仓/写 crontab/拉起 feed
```
- 若换机或密钥丢失：重新 `ssh-keygen -t ed25519 -N '' -f ~/.ssh/log_monitor_release_ed25519 -C log-monitor-release`，
  把 `.pub` 追加到 xuanbin 的 `~/.ssh/authorized_keys`，并保留本机 `~/.ssh/config` 的 Host 段。
- 服务器 **不要** 手动改 `state/current`、`feed/manifest.json`；一律走 publish / rollback 脚本。

## 7. 已验证 / 未覆盖

已验证（2026-12-22）：

- `feed/manifest.json` HTTP 200、version=1.0.7.0、file_count=39；下载 README.md 的 sha256 与清单一致。
- Range：`bytes=0-99` → 206 + `Content-Range: bytes 0-99/6269`；越界 → 416；installer zip Range 206。
- 白名单：`/source/...`、`/bin/...`、`/state/current`、目录列表均 404。
- `verify_feed.sh`：`[verify] OK 版本 1.0.7.0：39 个文件 size/sha256 全部一致`；installer zip sha256 与本地一致。
- watchdog：杀死 feed_server 后手动触发 `bin/feed_watchdog.sh`，新 PID 拉起并恢复 `manifest_http=200`；crontab 行已写入。
- 增量/回滚 E2E（服务器临时 scratch root，已清理）：1.0.0 → 1.0.1 时 changes `+1 ~1 -1`、`download_count=2`、
  patch 仅含 added+changed；verify OK；rollback 1.0.1→1.0.0→1.0.1 两向均 OK 且 verify OK。
- 三端推送：`git push --dry-run main` 以及 `--dry-run github|gitee|server main` 均得到 3 条 `Everything up-to-date`。
- 源码存档：`git ls-remote server` 的 main = 本地 HEAD `f63b112`，4 个 tag 均已同步。
- 本地 pytest：`tests/test_release_feed_server.py` 3 passed（manifest/增量/patch、feed Range/白名单/token、发布脚本文件收集）。

未覆盖：

- 客户端更新器（log_monitor 内没有 update 模块）尚未实现；无自动升级。
- 生产仅发布基线 1.0.7.0，`patches/` 为空；增量包在下一个版本 `publish_to_server.py --patch` 时产生。
- 无 manifest 签名、无 token；无 root 级 systemd 单元（当前 cron watchdog）。
