# 成交与账本入口

[返回总览](../README.md)

Alpha 现货和 USDT 永续统一以 **[模拟执行设计](09-simulated-execution.md)** 为准。

**每个产品订单只有一份执行盘口：同一份用于目标数量换算、成交试算与事后复核。信号中心不抓、不另存盘口。**

```mermaid
flowchart LR
    A[信号中心保存目标] --> B[数据中心取一份执行盘口]
    B --> C[同份盘口换算数量并试算]
    C --> D[数据中心保存单边证据]
    D --> E[全量入账 或零成交原因]
```

买单保存 ask、卖单保存 bid；参考中间价只用这份盘口的买一和卖一。一个信号涉及多个产品时，各产品用自己的市场盘口；同一产品没有“接收时一份、执行时一份”。

| 要回答的问题 | 入口 |
|---|---|
| 目标换成多少买卖量 | [数量换算](09-simulated-execution.md#quantity) |
| 盘口、市价与整笔失败 | [逐档成交](09-simulated-execution.md#fills) · [失败结果](09-simulated-execution.md#failure) |
| 钱、仓位与成本怎么变 | [统一账户账本](09-simulated-execution.md#ledger) |
| 资金费和每小时盈亏 | [资金费](09-simulated-execution.md#funding) · [小时快照](09-simulated-execution.md#hourly-pnl) |
| 怎样复核与恢复 | [保存规则](09-simulated-execution.md#persistence) · [可靠性](11-reliability-and-recovery.md) |

统一权益为一份现金加现货市值与永续未实现盈亏；债务与利息按实际子账归集。手续费与已实现收益不能重复计入。
