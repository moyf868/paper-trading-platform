# 课程模拟交易平台

**50 人 · 每人 10,000 USDT · 统一账户 · 信号间隔至少 10 秒**

![三模块与两个角色入口](assets/architecture.svg)

| 模块 | 做什么 | 细节 |
|---|---|---|
| 数据中心 | 两端查看最新数据、1h K 线、权限内执行盘口图 | [图表与使用](docs/16-data-center-ui.md) · [数据与留存](docs/07-data-center.md) |
| 信号中心 | 接收完整目标，校验、限频、去重 | [学生如何提交](docs/08-signal-center.md) |
| 模拟执行 | 按市价调仓，更新统一账户和小时盈亏 | [成交与记账](docs/09-simulated-execution.md) |

![执行流程：02 只取一份执行盘口，同份换算数量与试算成交](assets/execution-flow-single-book.svg)

| 已确定的运行规则 | 说明 |
|---|---|
| 一份本金 | 全部可交易 Alpha USDT 现货与 USDT 永续共用本金，合格资产按 PM 计抵押 |
| 市价成交 | 无滑点保护；单笔数量须全部满足，深度或资金不足则整笔失败 |
| 一份盘口 | 每产品执行时取一份，换算与成交复用；买单留 ask、卖单留 bid，信号中心不另存 |
| 故障停服 | 不接受操作、不成交、不自动减仓；修复后接收新目标 |

| 入口 | 主要功能 |
|---|---|
| **[公网学生端](https://43.246.198.211/student)** | 网页 / API 提交 → 自己的持仓盈亏 → 提交与成交历史 |
| **[公网教师端](https://43.246.198.211/teacher)** | 全班持仓汇总 → 点击学生 → 个人持仓与历史提交 |

[启动、开发账号与实现进度](docs/15-implementation.md) · [服务器与连接记录](docs/19-server-connection.md) · [两端功能](docs/13-portal-workflows.md) · [原视觉演示](docs/14-shared-demo.md)

[已确认决定与剩余配置](docs/10-review-and-decisions.md) · [保证金依据](docs/12-portfolio-margin.md) · [故障与恢复](docs/11-reliability-and-recovery.md) · [权限](docs/06-modules-and-permissions.md) · [视觉说明](docs/05-visual-design.md) · [交付验收](docs/03-delivery-plan.md)

**公开行情 + 全班固定课程规则 + 本地模拟账本，无需 Binance 密钥。** [统一费率、抵押与利率](docs/23-fixed-course-pm.md) · [公开数据来源](docs/22-public-rules-architecture.md) · [公网访问与运维](docs/20-server-deployment.md)。
