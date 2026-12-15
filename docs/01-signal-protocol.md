# 信号协议入口

[返回总览](../README.md)

当前只按 **[信号中心 v3 设计](08-signal-center.md)** 实现。

| 需要查看 | 入口 |
|---|---|
| 学生提交字段 | [格式与身份](08-signal-center.md#format) |
| Alpha / 永续 / 未生成示例 | [完整 JSON](08-signal-center.md#examples) |
| 校验、重复与乱序 | [接收流程](08-signal-center.md#validation) · [去重](08-signal-center.md#dedup) |
| 回执与执行交接 | [回执](08-signal-center.md#receipts) · [任务交接](08-signal-center.md#handoff) |

当前是一人一个统一账户、跨市场完整目标；只使用 v3；API 已有开发实现，正式上线状态见[实现进度](15-implementation.md)。信号中心保存目标和待办，不采集盘口；模拟执行通过数据中心取得并复用单份执行盘口。
