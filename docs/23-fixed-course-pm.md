# 全班统一的固定 PM 课程规则

[返回总览](../README.md) · [保证金计算](12-portfolio-margin.md) · [公共来源架构](22-public-rules-architecture.md)

当前采用 `hkquant-pm-20261208-v2`（保留 v1 历史版本）：从官网匿名取得公开快照，固定为课程配置，所有学生使用相同费率、利率、抵押阶梯和风险限额。**不需要 Binance API 密钥，也不读取任何人的真实账户。** 这是公开规则支持的课程模拟模型，不声称复制交易所内部保险基金或 ADL。

```mermaid
flowchart LR
  P[官方公开参数快照] --> V[固定课程版本\n全班相同]
  M[实时盘口 / 指数 / 标记价] --> E[模拟成交与风险检查]
  V --> E
  F[真实历史资金费事件] --> L[本地账本\n费用 / 仓位 / 盈亏]
  E --> L
  L --> S[学生自己 / 教师全班]
```

| 固定项目 | 本课程数值 / 范围 | 官方来源 |
|---|---|---|
| 普通用户档位 | VIP 0，不计 BNB 折扣 | [公开费表](https://www.binance.com/en/vip-institutional-services?tab=holder) |
| USDT 永续课程手续费 | 币种、指数、盘前统一市价 taker **0.05%**；maker 0.02% 仅作为来源记录 | 同上 |
| Alpha BSC 手续费 | **0.01%**，按收到的资产扣费 | [官方公告](https://www.binance.com/en/support/announcement/detail/c58cbaf282ac45819f470176bdc17f3b) |
| 普通 PM 抵押阶梯 | **526 种资产**；例如 USDT 抵押率 **99.99%** | [普通 PM 公开表](https://www.binance.com/bapi/margin/v1/public/margin/portfolio/retail-tiered-collateral-rate) |
| Alpha 抵押身份 | 688 条链与合约记录，85 条完成合格资产映射；只认官方身份、明确上市映射与 1:1 单位 | [公开代币表](https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list) |
| USDT 负余额日利率 | **0.0096% / 日**，UTC 00:00 对超出免息额度的余额计息 | [VIP 0 公共利率表](https://www.binance.com/bapi/margin/v1/friendly/margin/vip/spec/list-all) |
| 免息 / 最大负余额 | **1,000 / 5,000,000 USDT**；最大负余额不等于授信额度，开仓仍须满足保证金 | [公开负余额表](https://www.binance.com/bapi/margin/v1/friendly/margin/portfolio/negative-balance-interest-threshold) |
| 保证金档位 | 939 个 USDT 合约历史与当前条目；每个产品保留全部阶梯 | [公共档位表](https://www.binance.com/bapi/futures/v1/friendly/future/common/brackets) |
| 自动兑换 | 每 10 分钟检查超额负余额；优先高抵押率资产，偿还到限额的 90% | [官方负余额说明](https://www.binance.com/en/support/faq/detail/c1df531bb7c44ea2a10919a74fd84f5e) |

“固定”表示持续采用这次观察值，不会每小时跟随官网改参数，也不把它标成当日交易所实际利率。原始采集时间与课程生效时间分别保存；v1 从 **2026-12-08 00:18:47.837（北京时间）**起适用；v2 从 **01:20:24.739** 起把统一课程费率扩展至 `COIN / INDEX / PREMARKET`，不倒填旧结算日。配置见 [course-pm.json](../config/course-pm.json)，逐项原件、解析值、来源和 SHA-256 在 [course-pm-snapshots](../config/course-pm-snapshots)。部分原件是注明范围的官方字段摘录，不是完整网页归档。

| 持续更新的数据 | 处理方式 |
|---|---|
| 产品状态、交易数量限制与清算费字段 | 仍读取公开 exchangeInfo；退市产品不假装继续可交易 |
| 1h 成交 / 标记价 K 线 | 每小时归档，供当前估值与历史成绩复核 |
| 执行盘口 | 每个产品一次请求，同份换算和逐档成交，保存成交方向原档位与对侧最佳价 |
| PM 美元指数 / 永续标记价 | 执行与风险检查时获取；最多允许 60 秒 / 15 秒，USDT 不写死为 1 美元 |
| 资金费 | 采用公开 API 实际结算事件，不使用固定预测费率或 K 线推算 |

## 成交、清算与覆盖边界

学生市价订单仍是单产品全成或零成交，深度不足返回失败。系统清算按真实可见盘口 IOC 成交，剩余仓位持续检查、再次取盘口；不在看不到的档位编造价格。清算后的负余额继续留在账本并按课程规则计息；已无可执行抵押物时，该账户拒绝新目标，其他账户继续正常交易。系统不模拟保险基金赔付、不抹掉债务。平台行情故障时依旧全站停服，包含系统风险订单。

币池继续发现全部 Alpha USDT 与 USDT 永续，**实际可提交范围由逐产品输入状态决定**：当前 Alpha 只覆盖已验证 BSC 费率；v2 已将 INDEX、PREMARKET 纳入统一课程费率，覆盖 ALLUSDT、BTCDOMUSDT、PREDICTUSDT；这是明确的课程适用范围，不宣称逐账户实际手续费相同。快照外新合约等待新增档位版本；新 Alpha 身份不在固定课程抵押名单内时抵押贡献为零，但仍计入总资产。这是统一课程名单规则，不能解释为该资产在交易所永久不合格。

## 审阅与更新

师生的「数据中心 → 官方公共规则」展示同一课程版、采集时间、数值、来源与哈希；个人成交盘口权限不变。每次执行证据保存课程版本、规则证据引用和动态价格原件，教师可追溯到具体成交。

发布新版本时追加有生效时间的 profile，保留旧快照与账本；历史利息按当时课程版重建，不用新利率改旧事实。普通行情采集、`public-rules-refresh` 和单项导入均不能偷偷覆盖固定课程参数。维护者修改配置后必须重新校验哈希、测试并部署。默认配置与固定 Alpha 费表也相互校验版本。

验证分为确定性测试、服务器真实接口与实际页面检查，结果见 [课程 PM 验收记录](../qa/course-pm-acceptance.json)。短时开平仓只能验证真实成交链路；资金费跨结算、利息、自动兑换和清算的事件边界由控制输入测试覆盖，不把它们说成已经在真实市场触发。


## v1 服务器结果（历史记录）

本地及服务器各 **107 项测试通过**。网页会话开仓 BTC 永续 0.01 BTC，API 平仓；两笔均真实盘口模拟完成，教师持仓、历史和盘口与学生一致，其他学生读取该盘口返回 404。测试账户 DEV002 已恢复原来的关闭新提交状态，已平仓，记录继续保留。真实学生未导入或发送密钥。

本次发现 Alpha 291 个、永续 522 个；输入就绪分别 **236 / 519**。其余 Alpha 缺少对应网络费率，3 个特殊永续未套用普通费表。最终部署 `20261207T165131Z`；交易验证在其前一版完成，后一版只修复刷新错误提示和利率标题，重启后再核对账本保持一致。

[真实开平仓](../qa/course-pm-acceptance.json) · [部署与重启核对](../qa/course-pm-deployment-status.json) · [服务器公共输入检查](../qa/course-pm-server-check.json) · [本地测试](../qa/course-pm-full-tests.xml) · [服务器测试](../qa/deployment/server-course-pm-tests.xml) · [学生规则页](../qa/course-pm-student.jpg) · [教师成交盘口](../qa/course-pm-teacher-book.jpg)


## v2：补齐 3 个产品的课程费率范围

原限制来自代码只匹配 `underlyingType=COIN`。官方 exchangeInfo 实测：ALLUSDT、BTCDOMUSDT 为 `INDEX`，PREDICTUSDT 为 `PREMARKET`，三者均为 `TRADING / PERPETUAL / USDT`。本次按已确认的统一课程参数扩展费率范围，不要求额外私有接口。

| 产品 | 类型 | 处理 |
|---|---|---|
| ALLUSDT | 综合指数 | 统一课程 taker 0.05%；读取本产品盘口、标记价和保证金档位 |
| BTCDOMUSDT | 比特币主导指数 | 同上 |
| PREDICTUSDT | 盘前 | 同上；资金费继续读取实际结算事件，不能套固定 8 小时周期 |

依据：[公开 exchangeInfo](https://fapi.binance.com/fapi/v1/exchangeInfo)、[PREDICT 官方说明](https://www.binance.com/en/support/announcement/detail/5ef55cf8358e4a48b2512a156e89c8e5)。官方费率观察原件不改写；课程 fee_scope、版本与实际产品类型另随成交证据保存。后续新币仍须有完整盘口、小时数据和档位，不能以统一手续费掩盖缺失数据。

[本次真实开平仓验收](../qa/special-perpetuals-acceptance.json) · [本地 111 项测试](../qa/course-pm-scope-tests.xml) · [服务器测试](../qa/deployment/server-course-pm-scope-tests.xml)

2026-12-08 服务器版本 `20261207T172140Z` 已部署，111 项测试通过；三个产品的网页会话开仓与 API 平仓全部完成，师生账本及盘口一致、其他学生无法读取，当前永续 **522/522** 就绪。DEV002 已平仓并恢复原提交权限，原有 BTC 验收记录保留。

教师端已实际点击查看本次三产品平仓结果：[页面截图](../qa/special-perpetuals-teacher.jpg)。
