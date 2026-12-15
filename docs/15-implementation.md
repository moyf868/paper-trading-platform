# 实际代码与开发验证

[返回总览](../README.md) · [确认规则](10-review-and-decisions.md) · [PM 上线关卡](12-portfolio-margin.md)

2026年12月8日更新 · 当前是 **v0.1 开发版**。服务器已接入真实 Alpha / 永续行情，默认采用[全班固定 PM 课程规则](23-fixed-course-pm.md)，不需要 Binance 凭证。实际逐产品覆盖与验收记录见该文档。

服务器调试版已部署，最新访问入口与验收见 [20 服务器部署](20-server-deployment.md)。下面的 8000 地址与开发文件指原本机环境。

## 直接查看代码版

| 入口 | 地址 |
|---|---|
| 学生 | [http://127.0.0.1:8000/student](http://127.0.0.1:8000/student) |
| 教师 | [http://127.0.0.1:8000/teacher](http://127.0.0.1:8000/teacher) |
| 运行状态 | [就绪检查](http://127.0.0.1:8000/health/ready) |
| 接口结构 | [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) |

双击 [start-backend.cmd](../start-backend.cmd) 启动真实行情本地环境；使用 [开发账号文件](../private/sandbox-login.json) 中既有 `@example.test` 身份。文件名沿用之前的名称，当前独立库只复用登录身份，不复制合成行情和账本。45 名真实学生未导入；凭证文件不会由 HTTP 服务公开。

学生端和教师端分别登录，角色会话独立；同一浏览器的两个标签页可同时查看真实行情。默认深色，可切换浅色。网页 / API 同一路径已有受控测试；真实 Alpha 网页会话提交与教师同步也已成功，API 实测遭遇异常盘口而停服。没有人为延迟。[具体证据与边界](18-pm-alpha-execution.md#实际验证与当前运行状态)

原来无需登录的 [8765 视觉演示](14-shared-demo.md) 保留用于审阅，是另一份独立数据。它不会和 8000 开发数据库混用。

## 本轮实现到哪里

| 模块 | 已有代码 | 尚未完成的上线项 |
|---|---|---|
| 数据中心 | 真实全量 USDT 币池发现、定时 1h 成交/标记 K 线、断点/缺口补采、独立市场状态、Alpha 观察原件、单份盘口、压缩证据与 SHA-256；完整清单才发布 | 本机受出口网络影响；服务器已接通两市场，退市历史、数据修订、跨进程 IP 请求权重与长期容量需补全 |
| 信号中心 | 严格 JSON、Decimal 权重、完整目标、账号权限、10 秒间隔、幂等、唯一序号、数据库待办、网页/API 同一处理路径 | 策略/规则版本的管理员登记、完整拒绝审计、课程级历史过滤接口尚未完成 |
| 模拟执行 | Decimal 60 位、全成或零成交、单边证据、虚拟深度消费、成本与现金、资金费事件、小时重建；新增官方 BSC 费率、PM 保证金/抵押/风险分级、债务与利息事件 | 其他 Alpha 网络及特殊永续费率待核验；普通 PM 的持续调度、自动兑换和清算见固定课程文档 |
| 身份与页面 | 邮箱＋密钥、哈希存储、HttpOnly 会话、CSRF、API Bearer、学生隔离、教师汇总/个人历史、主题切换 | 正式管理员与学生导入、密钥轮换 UI、逐人邮件、浏览器视觉与无障碍验收尚未完成 |
| 可靠性 | SQL 唯一约束、服务状态锁、任务代次与工作者 fence、账本追加写触发器、证据哈希、重启后不重采已领取旧任务 | PostgreSQL 实机并发、进程强杀与联合备份恢复、长时间全币池容量和告警未验收 |

沙盒的永续权益参考使用合成中间价，并在每笔结果标出 `sandbox_fixture_only_not_pm`。正式 PM 没完成以前，代码层拒绝启用 live 交易；设置环境变量或调用恢复接口都不能绕过。抵押阶梯算术函数已经有测试，不等于整个 PM 引擎完成。

## 已确认参数

| 项目 | 正式规则 |
|---|---|
| 本金 | 每人 **10,000 USDT**，两个市场共用 |
| 范围 | 所有 `TRADING` 的 Alpha USDT 现货，以及 `TRADING + PERPETUAL + USDT 保证金` 的 USDⓈ-M 产品 |
| 延迟 | **0 人为延迟**；记录真实请求、返回和入账时点 |
| 手续费 | 使用对应市场的实际 API / 官方费表，保留来源、适用产品和版本；缺失不得按 5 bps 或 0 代填 |
| 完整目标 | 每条含当前完整币池；实际只为非零目标或已有持仓的产品请求盘口 |
| 请求边界 | 当前实现 2 MB、20,000 行；超限明确拒绝，不截断币池。上线按实际产品数验证 |

60 分钟最大有效期、75 分钟最大研究年龄、30 秒原计划期限、5 秒盘口有效期是本版的工程保护参数，会随契约返回。它们不是额外模拟延迟，也不是滑点保护；目标服务器联调后再固化版本。过期任务零成交，不为同一产品重取盘口。

## 手续费有一个需要正确落账的区别

USDⓈ-M 采用官网公开普通用户费率快照，市价使用 taker；无需管理员 Binance 凭证。费率来源、适用范围及未完成项见 [公共规则架构](22-public-rules-architecture.md)。

Alpha 盘口费率按网络区分，费用从收到的资产扣除。已按官方公告加入 BSC 0.01% 费率、链/合约身份和版本证据；其他网络没有猜测默认费率，产品显示待核验。不能套用普通 Spot 或即时 Swap 的 gas 模型。[本轮费率映射](18-pm-alpha-execution.md#官方费率怎样映射)

这意味着“成交数量”和“净增加持仓”可能不同。买 500 枚、从收到代币扣费后，净增加会小于 500。后续数量差额按交易步长向零取整，保留并显示碎币残差；不凑大单、不自动换币，也不把整笔订单说成部分成交。

## 代码和运行命令

| 代码 | 职责 |
|---|---|
| [market.py](../paper/market.py)、[live_collector.py](../paper/live_collector.py) | 外部只读适配、真实小时采集与共享研究清单 |
| [protocol.py](../paper/protocol.py)、[api.py](../paper/api.py) | 信号协议、身份与 HTTP |
| [domain.py](../paper/domain.py)、[service.py](../paper/service.py) | 纯计算、事务、任务及账本 |
| [storage.py](../paper/storage.py) | 数据模型、v1 建库、不可变记录、证据存储 |
| [web/portal.js](../web/portal.js) | 两个角色的真实 API 客户端；不在浏览器生成账本 |
| [tests](../tests/) | 领域、接口、并发、行情适配与故障测试 |

新机器使用 Python 3.12，在项目目录执行：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.lock
.venv\Scripts\python.exe -m paper.cli init
.venv\Scripts\python.exe -m paper.cli serve --port 8000
```

采集进程在另一终端启动 `python -m paper.cli collector`。本机已有开发身份时可以直接用 `live-local` 同时启动 API 和采集；部署流程与身份边界见 [17](17-live-binance.md)。显式 `sandbox` 命令仅供隔离测试。

测试与证据检查：

```powershell
.venv\Scripts\python.exe -m pytest -q
$env:PAPER_MODE = 'live'
.venv\Scripts\python.exe -m paper.cli verify-evidence
```

当前 `data/live.db` 保存本地真实环境数据库，`data/live-evidence/` 保存压缩原件；旧沙盒数据保留在独立路径。请求拒绝或故障不会退回浏览器本地账本；老师不能直接改余额。`private/`、`data/`、服务代码都不作为静态目录公开。

## 部署骨架与验收范围

提供 [Dockerfile](../Dockerfile)、[compose.yaml](../compose.yaml)、[环境变量样例](../.env.example) 与锁定依赖。正式 `.env` 使用 PostgreSQL URL、实际域名和只读采集凭证；数据库密码在两处保持一致。compose 不公开 PostgreSQL，API 先绑定服务器回环地址，由 HTTPS 反向代理转发。

首次部署的建库步骤为 `docker compose run --rm api python -m paper.cli init`。目前 schema v1 增加独立行情索引表，已有账本表不改写；升级前仍需备份，尚无经过生产验证的升级/回滚体系。目前使用开发账户调试；正式 50 人发布仍需容量和恢复验收。

目前共 77 项测试通过，见 [最新测试报告](../qa/pm-alpha-tests.xml)。自动测试使用 SQLite 和受控 HTTP 输入；真实 Alpha 的本轮验证另见 [成交验收记录](18-pm-alpha-execution.md#实际验证与当前运行状态)。50 人同时提交仅验证接收层；PostgreSQL、Docker 构建、全币池生产容量和服务器恢复尚未实测。

开发无需你再选择核心交易规则。公网 IP HTTPS 已部署；备份恢复目标、正式身份导入与发布范围仍须上线前确定。无需 Binance 凭证。真实行情压力与联合恢复属于工程验收。真实学生密钥没有导入或发送。


2026年12月7日更新：两个客户端已加入[数据中心与行情/盘口图表](16-data-center-ui.md)。本轮实际浏览器检查范围和截图以该页为准；上文早期版本“未做浏览器检查”的记录不代表本轮新增页面的验证状态。
