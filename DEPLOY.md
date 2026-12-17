# 稳定性限流部署记录

2026-12-16 北京时间 13:15:59，43.246.198.211 上的 hkquant-paper-debug.service 启动成功。服务为 active，主进程 PID 3148949，实际工作目录与新版本一致，启动后自动重启次数为 0。两次请求 http://127.0.0.1:18080/health/live 均返回 HTTP 200。无需回滚。

## 版本切换

- 原 WorkingDirectory 为 /home/ubuntu/paper-trading-platform/releases/20261215T163331Z，原启动时间为北京时间 2026-12-16 03:58:21。已核对 releases 列表，根目录无 current 或 active 链接。
- 新 WorkingDirectory 为 /home/ubuntu/paper-trading-platform/releases/20261216T131422Z。
- 复制旧版本后，从 paper-stability-limits-20261216T131422.tar.gz 仅上传 paper、web、tests、config 非快照文件、pyproject.toml、requirements.lock 和 README.md。原 course-pm-snapshots 经目录比对一致。保留 data、private 原共享目录链接，未上传数据、私有目录、环境文件或凭据。
- 停服后修改 /etc/systemd/system/hkquant-paper-debug.service 的 WorkingDirectory，执行 daemon-reload 并启动。若需回滚，可停服后将该项改回原目录，执行 daemon-reload 并启动，再检查健康状态和持仓。

## 服务器备份

两份文件权限均为 0400，旧备份保留。

- /home/ubuntu/paper-trading-platform/backups/release-20261215T163331Z-before-stability-limits-20261216T131531.tgz 已验证归档可读。
- /home/ubuntu/paper-trading-platform/backups/live-db-before-stability-limits-20261216T131531.db 由 sqlite3 只读打开源库后在线备份，quick_check 返回 ok，共 3 个账户。

## 账户核验

只读查询 data/live.db，结果见同目录 pre-deploy-positions.txt 和 post-deploy-positions.txt。两文件逐字节一致。持仓总条数与非零条数相同，三个账户的完整 state 字段均与热备一致。

| 账户 | 部署前持仓 | 部署后持仓 | 部署前后现金（相同） |
|---|---:|---:|---:|
| 学生一 DEV001 | 132 | 132 | 2680.083050710465 |
| 学生二 DEV002 | 123 | 123 | 9998.6699613586588347 |
| 学生三 DEV003 | 0 | 0 | 10000 |

新版本 paper/limits.py 与本地归档中对应文件的 SHA-256 一致。paper/limits.py 第 24 行含 READ_RATE_LIMIT，paper/service.py 第 261 行含 SIGNAL_HOURLY_LIMIT。未在生产触发限流、提交信号、清仓或手动修改账户数据。
