# 公网调试版：部署与验收

[返回总览](../README.md) · [SSH 连接记录](19-server-connection.md) · [PM 剩余工作](18-pm-alpha-execution.md)

2026-12-08：**服务器配置公网 IP + HTTPS，两市场使用真实行情。** 当前采用[全班固定 PM 课程配置](23-fixed-course-pm.md)，交易测试与覆盖范围单独记录。

## 从公网访问

| 入口 | 地址 |
|---|---|
| 学生 | [服务器学生端](https://43.246.198.211/student) |
| 教师 | [服务器教师端](https://43.246.198.211/teacher) |
| 运行状态 | [就绪检查](https://43.246.198.211/health/ready) |

访问以上地址不需要本机 SSH 隧道。旧 `127.0.0.1:18080` 仅保留维护转发；网页登录与 CSRF 已使用公网 HTTPS Origin，请从公网地址使用两端。

应用仅监听服务器 `127.0.0.1:18080`，Nginx 在 443 提供 HTTPS，80 转跳 HTTPS，并保留现有配置。IP 证书已正式签发，`hkquant-cert-renew.timer` 每四小时检查续期，续期演练成功。正式 50 人上线仍需数据库、容量与恢复验收。

## 调试登录

服务器独立生成了三名开发学生、教师和 admin。账号密钥已安全取回至 [private/server-debug-login.json](../private/server-debug-login.json)，不同于原来本机沙盒的密钥。学生用 `student1@example.test`，教师用 `teacher@example.test`；DEV001 已开放测试提交，DEV002/DEV003 默认关闭。页面不显示密钥，服务端按哈希验证。45 名真实学生未导入，也未发送邮件。

## 部署位置

| 项目 | 实际值 |
|---|---|
| 根目录 | `/home/ubuntu/paper-trading-platform` |
| 当前代码 | `releases/20261207T153052Z`；上一版本保留，可回滚 |
| Python | 独立 `venv`，Python 3.12.16；没有替换系统 Python 3.10 |
| 进程管理 | `hkquant-paper-debug.service`，systemd active + enabled，异常退出自动重启 |
| 数据库 | `data/live.db`，独立 SQLite 调试库 |
| 行情与执行原件 | `data/evidence` |
| 服务器调试凭证 | `private/sandbox-login.json`，权限 0600 |
| 服务用户 | `ubuntu`，非 root 运行 |
| 采集范围 | Alpha 与 USDT 永续；小时采集、PM 后台任务、执行工作线程和 API 在单服务中运行 |

安装记录在 `/home/ubuntu/paper-bootstrap-20261207.log`。基础部署包 SHA-256：`41c46d38ca5b642da39c1effd6dd0fe67b49354a95e408d52ed4d450ac14b205`。镜像打包规则也已补入 `config/alpha-fees.json`，但本次实际采用独立 Python 环境，未安装 Docker。

浏览器检查后额外部署一个显示修复：盘口卡片限制数字显示长度，避免完整 Decimal 滑点值撑破卡片；原始证据和计算精度不变。补丁文件 `web/data-center.js` SHA-256：`cceeedadf76771b799ad11f7b4a25569c67c8540dc25ca13508a60b7aa329739`。服务器保存了修改前文件 `qa/data-center.before-display-fix.js`。

## 首次部署验证（下列数量是当时快照）

| 检查 | 实际结果 |
|---|---|
| 服务器自动测试 | **77 项通过**，[XML 报告](../qa/deployment/server-tests.xml) |
| 全币池发现 | Alpha 291 个，USDT 永续 522 个，共 813 个 |
| 最新小时覆盖 | 检查时两市场均完整：291/291、522/522；累计保存 **20,320 个产品小时**，早期缺口仍如实保留 |
| 网页会话提交 | 真实盘口成交完成，[HTTP 会话实测](../qa/server-alpha-web-acceptance.json) |
| Bearer API 提交 | 真实盘口成交完成，[API 实测](../qa/server-alpha-api-acceptance.json) |
| 浏览器实际提交 | 在学生页面提交 3% Alpha 目标，信号 `DEV001-a070e5b2-b351-4e2b-8bd4-13a3a9c37e56` 为 completed |
| 教师端 | 实际登录、点击 DEV001、查看持仓、三条历史及成交盘口图，观察到网页提交后的同步结果 |
| 权限与去重 | 同 ID 重试返回原回执；其他学生不能读取该执行盘口；教师与学生查询结果一致 |
| 原件校验 | **20,329 个引用**通过 SHA-256 校验；只证明原件完整性，不代表备份恢复测试 |

[部署状态](../qa/server-deployment-status.json) · [完整验收摘要](../qa/server-deployment-acceptance.json) · [教师历史截图](../qa/server-teacher-history.jpg)

当前币池数量以页面为准，其余产品按缺失项限制提交。本轮新增资金费 / 利息调度与系统风险订单路径，并修复新标签页的 CSRF 恢复，现已替换为公共来源架构，本地及服务器各 **99 项测试通过**；实际部署验收见 [最新课程版本与验收](23-fixed-course-pm.md)。上述为公共来源架构版本的历史验收；最新固定 PM 课程版与永续开平仓验收见 [本次记录](../qa/course-pm-acceptance.json)。SQLite 调试成功不能替代 PostgreSQL、50 人容量和恢复验收。

## 运维与重启

登录服务器后：

```bash
systemctl status hkquant-paper-debug.service --no-pager
journalctl -u hkquant-paper-debug.service -n 100 --no-pager
sudo systemctl restart hkquant-paper-debug.service
```

重启不补做旧目标。可恢复的上游行情 `outage` 在真实快照新鲜且输入就绪后自动解除。失败后等 60 秒重试，连续 5 次失败才写入 `data/ops/market-fetch-alerts.json`，详见[行情重试与自动恢复](11-reliability-and-recovery.md#行情重试与自动恢复)。人工维护、异常盘口及账本或证据损坏仍须核对后由 admin 放行。不要删除数据库来清故障。

本轮后台安装、采集、API 和浏览器验证均已实际执行；没有部署或启动实盘下单功能。
