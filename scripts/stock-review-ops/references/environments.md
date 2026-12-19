# 环境与判读

## 巡检报告

- 只读巡检复用现有 SSH 通道。resources 为约 0.5 秒的采样，host_cpu_pct 按整机计算，service_cpu_pct_of_core 以一个逻辑核为 100%，多核可超过 100%。service_mib 是 systemd 服务控制组内存，uptime_s 是本次启动时长，restarts 是 systemd 自动重启次数。短采样不能代表收盘峰值。
- units 返回当前状态、定时器下次触发和单次任务最近的结果。archive 是最近交易日期下编号最大的归档。last_failure_7d 仅从 7 天内最近 400 行采集日志中查找退出失败，按当次任务的归档编号读取错误。近期恢复后历史失败仍可显示。日志缺失、被轮换或没有匹配的失败时不能推断从未失败。未知原因保留 unclassified，避免直接输出日志或外部请求内容。
- backup 取文件名时间最新的 auto-*.sqlite3，可能来自迁移打包。按上海时间最近一次 22:30 判断新旧，5 分钟内未见新文件为 pending，之后缺失或过期为错误。current 表示新鲜度，需另外核对 integrity、changed_tables、备份任务时间与结果。完整性包括 SQLite 自检、外键、九表读取，差异按表列出。不要把新鲜副本当作定时触发证明。需要确认交易日两次采集与指定时刻备份时使用 day。
- 主服务、定时器、网页、数据库或备份硬错误输出 error 并非零退出。采集 partial、单次任务失败、备份后数据变化及可选指标缺失时查看 warnings。只要页面和定时器可用就不要因历史 partial 重启服务。

## 客户端

使用 Python 3.11+、OpenSSH 客户端及可信 SSH 主机配置。默认使用本机 ssh，Windows 可选 wsl 复用该发行版的 SSH 配置。建议在用户主目录的 `.config/stock-review-ops/config.json` 保存非敏感参数，命令行同名参数优先。不要在配置内保存密码、密钥或令牌。检查实际解释器的 Path.home()。未配置主机或端口时客户端拒绝连接。

| 字段 | 说明 |
|---|---|
| host、port | SSH 别名与服务在远端回环地址上的 HTTP 端口。SSH 连接端口由 OpenSSH 配置管理 |
| transport | 默认 ssh。Windows 复用 WSL 时设置 wsl，此时在 PowerShell 用 .ps1 入口直接启动 Linux Python |
| workspace | 含 daily_stock_analysis 的本地父目录。省略时在应用仓库根目录执行。发布和日检使用项目 .venv 或当前激活的虚拟环境 |
| build | 仅预演或发布需要，指向远端以 daily_stock_analysis 命名的构建目录 |
| linux_python | Windows WSL 桥接使用的 Linux 解释器绝对路径，默认 python3。日检和发布应使用项目虚拟环境，恢复需非 root 的 Python 3.12 虚拟环境 |
| reader | 可选的日检读取脚本文件名，默认为 day_reader.py，必须提前审核可信性 |

在技能目录下可以先用 `python scripts/ops.py status --host <别名> --port <HTTP端口>`。写入本机配置后可省略参数。Windows 脚本 check.ps1、release.ps1、restore-check.ps1 沿用原有选项，通过同一 Python 入口执行。命令行只接受 SSH 别名和校验过的端口，不传任意远端命令。换目标或传输方式必须重新预演。

## 服务端契约

- 适用既有 Linux 部署，要求 Python 3.11+、systemd、journalctl、上海时区。运行软链接 /opt/stock-review/current 与 previous，服务 stock-review.service，数据 /var/lib/stock-review。归档及练习使用九张 board_ 表。部署目录后缀可能沿用旧提交，以实际文件摘要为准。
- 采集定时器 stock-review-archive.timer 在北京时间周一至周五 16:40 和 21:40 触发，程序复核交易日。stock-review-backup.timer 每天 22:30 触发。单次任务 inactive 可正常。结合最近执行时间和 Result 判断。
- day 属于可选集成，需要工作区在 board-review-plan 下另备可信的读取脚本、n7_verify.py、n9_verify.py 和项目依赖。它将读取脚本发送至远端执行，沿用这些脚本的服务路径与端口约定，换环境先核验。副本只存 private-backups。未配置时可单独使用 status。
- 发布需要已安装 stock-review-pack 和 stock-review-deploy 管理脚本。仅覆盖已有目录 src、api、templates、tests、bot、data_provider、strategies 中允许的 py、html、css、js 增改。过滤存储模型和迁移目录。不处理删除、重命名和依赖升级。编码增量限制 4 MiB。检查范围外改动，确保受管树独立可用。
- 主服务和定时器需 active，采集备份空闲，离下次任务超过 10 分钟，数据盘至少剩余 512 MiB 加三倍主库大小。另核对构建与发布盘空间，不要同时手工部署。打包可能触发既有备份保留策略。
